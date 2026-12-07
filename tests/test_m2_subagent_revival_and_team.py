"""M2-BE-1 / M2-BE-2 / M2-BE-3 单元测试：
1. 通用 Subagent 持久会话、取消输出截断（>10k 字完整读回）、跨任务归属拦截与单会话并发锁；
2. 主循环 `drive()` 并发派发多路 `send_message` 与 8 幕并发零脏写合入；
3. 分幕缓存哈希（改 1 幕其余缓存命中）+ 二遍 LUFS 滤镜 + 全量人声总线与 >3 段 BGM 侧链闪避。
"""

from __future__ import annotations

import asyncio
import time
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from clipwright.api import task as task_api
from clipwright.schema.scene_team import SceneReport, SceneTimelinePatch
from clipwright.services import agent_loop, scene_assembler, scene_subagent
from clipwright.services import subagent_session as ss
from clipwright.services.render import RenderService
from clipwright.tool import surface


async def test_generic_subagent_revival_untruncated_and_isolation(tmp_path):
    ws_root = str(tmp_path)
    long_research_output = "调研证据条目-" + ("A" * 10500) + "-END"

    # 1. 创建 research 子 Agent 并写入超过 10,000 字符的完整结果（绝不截断！）
    meta = ss.create_or_get_session(
        task_id="task_m2_1",
        kind="research",
        role="素材核查员",
        aliases=["research:fact_01"],
        tools=["read_file", "grep_workspace"],
        workspace_root=ws_root,
    )
    ss.record_turn(
        task_id="task_m2_1",
        subagent_id=meta.subagent_id,
        run_id="run_r1",
        user_prompt="核实 16 幕历史资料",
        assistant_output=long_research_output,
        state="idle",
        cost_usd=0.02,
        workspace_root=ws_root,
    )

    # 2. 主 Agent 获取全部信息：0 截断，且跨任务查询直接返回 None
    full = ss.get_subagent_full(
        "task_m2_1", "research:fact_01", include_messages=True, workspace_root=ws_root,
    )
    assert full is not None
    assert full["output_full"] == long_research_output
    assert full["output_full"].endswith("-END")
    assert full["messages_total"] == 2
    assert ss.get_subagent_full("task_other", meta.subagent_id, workspace_root=ws_root) is None

    # 3. 并发发两条 send_message 给同一个 subagent_id：单会话锁串行化不花文件，attempt 严格递增
    seen_history_lens: list[int] = []

    async def _exec(m, history, state, msg, atts):
        seen_history_lens.append(len(history))
        await asyncio.sleep(0.03)
        return {
            "status": "ok",
            "output": f"REVIVED({m.role}): {msg} | history={len(history)}",
            "cost_usd": 0.01,
            "state_patch": {"last_msg": msg},
        }

    r1, r2 = await asyncio.gather(
        ss.revive_and_send(
            task_id="task_m2_1",
            target_id=meta.subagent_id,
            message="补充核实第 8 幕引文",
            executor=_exec,
            workspace_root=ws_root,
        ),
        ss.revive_and_send(
            task_id="task_m2_1",
            target_id=meta.subagent_id,
            message="再核实第 15 幕热搜图",
            executor=_exec,
            workspace_root=ws_root,
        ),
    )
    assert sorted([r1["attempt"], r2["attempt"]]) == [2, 3]
    assert r1["run_id"] != r2["run_id"]
    # 第二次复活看到了第一次复活写入的新历史（2 → 4）
    assert sorted(seen_history_lens) == [2, 4]


async def test_agent_loop_parallel_send_message_and_scene_batch(tmp_path):
    ws_root = str(tmp_path)

    # 1. 8 幕并发团队，每幕独立持久会话 & 原子合入时间线零脏写
    scenes = [{"scene_id": f"A{i:02d}", "title": f"第{i}幕"} for i in range(1, 9)]

    async def _worker(sc, sa_id):
        await asyncio.sleep(0.02)
        sid = sc["scene_id"]
        idx = int(sid[1:]) - 1
        patch = SceneTimelinePatch(
            scene_id=sid,
            act_index=idx,
            title=sc["title"],
            start_sec=idx * 5.0,
            end_sec=(idx + 1) * 5.0,
            clips=[
                {
                    "id": f"clip_{sid}",
                    "kind": "video",
                    "track_id": "t_video",
                    "start_sec": idx * 5.0,
                    "duration_sec": 5.0,
                    "asset_id": f"asset_{sid}",
                }
            ],
            shot_count=2,
        )
        return SceneReport(
            scene_id=sid,
            subagent_id=sa_id,
            status="ready",
            summary=f"{sid} 完成",
            cost_usd=0.01,
            patch=patch,
        )

    t0 = time.monotonic()
    batch = await scene_subagent.run_scene_batch(
        task_id="task_team_8",
        scenes=scenes,
        mode="produce_scene",
        worker=_worker,
        max_concurrency=4,
        workspace_root=ws_root,
    )
    assert batch["completed"] == 8
    assert batch["failed"] == 0
    assert len(ss.list_subagents("task_team_8", workspace_root=ws_root)) == 8

    # 2. 验证 agent_loop.drive 并发派发发往 4 个不同 subagent_id 的 send_message
    calls_round = [
        SimpleNamespace(name="send_message", args={"subagent_id": f"scene:A0{i}", "message": "换图"})
        for i in range(1, 5)
    ]
    step = {"n": 0}

    async def _decide(_obs):
        step["n"] += 1
        if step["n"] == 1:
            return SimpleNamespace(calls=calls_round, text="")
        return SimpleNamespace(calls=[], text="done")

    async def _dispatch(c):
        await asyncio.sleep(0.05)
        return SimpleNamespace(kind="tool", name=c.name, ok=True, payload=c.args)

    t_loop = time.monotonic()
    exit_res = await agent_loop.drive(
        run_id="loop_p1",
        decide=_decide,
        dispatch=_dispatch,
        max_concurrency=4,
    )
    elapsed = time.monotonic() - t_loop
    assert exit_res.status == "ok"
    assert exit_res.actions == 4
    # 4 个 50ms 并发执行应远低于串行 200ms
    assert elapsed < 0.16, f"expected parallel execution, took {elapsed:.3f}s"

    # 3. 验证单幕增量合入不污染其余 7 幕
    patches = [SceneTimelinePatch.model_validate(r["patch"]) for r in batch["reports"]]
    tl_all = scene_subagent.merge_scene_patches_into_timeline({}, patches)
    assert len(tl_all["scenes"]) == 8
    assert len(tl_all["tracks"][0]["clips"]) == 8

    updated_a03 = patches[2].model_copy(
        update={"clips": [{**patches[2].clips[0], "asset_id": "asset_A03_NEW"}]}
    )
    tl_inc = scene_subagent.merge_scene_patches_into_timeline(tl_all, [updated_a03])
    clips_by_scene = {c["scene_id"]: c["asset_id"] for c in tl_inc["tracks"][0]["clips"]}
    assert clips_by_scene["A03"] == "asset_A03_NEW"
    assert clips_by_scene["A01"] == "asset_A01"
    assert clips_by_scene["A08"] == "asset_A08"


def test_scene_render_cache_and_two_pass_loudnorm(tmp_path):
    tl = {
        "width": 1920,
        "height": 1080,
        "fps": 30.0,
        "scenes": [
            {"scene_id": "A01", "act_index": 0, "title": "1", "start_sec": 0, "end_sec": 5},
            {"scene_id": "A02", "act_index": 1, "title": "2", "start_sec": 5, "end_sec": 10},
        ],
        "tracks": [
            {
                "id": "t_v",
                "clips": [
                    {"id": "c1", "scene_id": "A01", "track_id": "t_v", "start_sec": 0, "duration_sec": 5},
                    {"id": "c2", "scene_id": "A02", "track_id": "t_v", "start_sec": 5, "duration_sec": 5},
                ],
            }
        ],
    }
    plan1 = scene_assembler.plan_scene_renders(tl, workspace_root=tmp_path)
    assert len(plan1["dirty"]) == 2
    assert len(plan1["cached"]) == 0

    # 模拟 A01 已渲染落盘，A02 脏
    seg_a01 = tmp_path / plan1["dirty"][0]["segment_path"]
    seg_a01.parent.mkdir(parents=True, exist_ok=True)
    seg_a01.write_bytes(b"mp4bytes")

    plan2 = scene_assembler.plan_scene_renders(tl, workspace_root=tmp_path)
    assert [x["scene_id"] for x in plan2["cached"]] == ["A01"]
    assert [x["scene_id"] for x in plan2["dirty"]] == ["A02"]

    # 二遍 LUFS 解析与滤镜构造
    stderr = """
    [Parsed_loudnorm_0] {
      "input_i" : "-18.42",
      "input_tp" : "-2.10",
      "input_lra" : "6.80",
      "input_thresh" : "-28.90",
      "target_offset" : "0.35"
    }
    """
    stats = scene_assembler.parse_loudnorm_stats(stderr)
    assert stats is not None
    flt = scene_assembler.build_two_pass_loudnorm_filter(stats, target_lufs=-14.5)
    assert "linear=true" in flt
    assert "measured_I=-18.42" in flt
    assert "I=-14.5" in flt


async def test_mix_audio_voice_bus_and_all_chapter_bgms(tmp_path, monkeypatch):
    """验证 M2-BE-3：多人声合入 voice_bus + >3 段章节 BGM 全量侧链闪避（移除 [:3] 截断）。"""
    svc = RenderService()
    captured: list[list[str]] = []

    async def _fake_ff(args, **kwargs):
        captured.append(list(args))
        return SimpleNamespace(returncode=0, stderr=b"")

    monkeypatch.setattr(svc, "_ff", _fake_ff)
    monkeypatch.setattr("clipwright.services.render._is_valid_video", lambda _p: True)

    vfile = tmp_path / "base.mp4"
    vfile.write_bytes(b"v")
    segments = []
    for k in range(2):
        p = tmp_path / f"v{k}.wav"
        p.write_bytes(b"a")
        segments.append({
            "source_path": str(p),
            "start_sec": k * 5.0,
            "duration_sec": 4.0,
            "volume": 1.0,
            "is_voice": True,
            "audio_fade_in_sec": 0.0,
            "audio_fade_out_sec": 0.0,
        })
    for k in range(5):
        p = tmp_path / f"bgm{k}.wav"
        p.write_bytes(b"b")
        segments.append({
            "source_path": str(p),
            "start_sec": k * 10.0,
            "duration_sec": 9.0,
            "volume": 0.25,
            "is_bgm": True,
            "audio_fade_in_sec": 0.0,
            "audio_fade_out_sec": 0.0,
        })

    out = tmp_path / "out.mp4"
    await svc._mix_audio(str(vfile), segments, str(out))
    assert captured
    cmd = " ".join(captured[0])
    assert "[voice_bus]" in cmd
    assert "asplit=6[mixv][sc1][sc2][sc3][sc4][sc5]" in cmd
    assert cmd.count("sidechaincompress=") == 5


def test_task_subagent_rest_routes_and_surface_registry(tmp_path):
    # surface 工具面包含通用复活与全量查询工具
    assert surface.SEND_MESSAGE in surface.AGENT_TOOLS
    assert surface.GET_SUBAGENT in surface.AGENT_TOOLS
    assert surface.LIST_SUBAGENTS in surface.AGENT_TOOLS

    app = FastAPI()
    app.include_router(task_api.router)
    client = TestClient(app)

    meta = ss.create_or_get_session(
        task_id="task_rest_1",
        kind="scene",
        role="scene:A04",
        scene_id="A04",
        workspace_root=str(tmp_path),
    )
    ss.record_turn(
        task_id="task_rest_1",
        subagent_id=meta.subagent_id,
        run_id="run_a04_1",
        assistant_output="完整输出内容" * 400,
        state="idle",
        workspace_root=str(tmp_path),
    )
    # 指向 tmp_path
    task_api._task_workspace_root_orig = task_api._task_workspace_root
    try:
        task_api._task_workspace_root = lambda _tid: str(tmp_path)
        r_list = client.get("/api/task/task_rest_1/subagents")
        assert r_list.status_code == 200
        assert r_list.json()["count"] == 1

        r_get = client.get(f"/api/task/task_rest_1/subagents/{meta.subagent_id}?include_messages=true")
        assert r_get.status_code == 200
        assert len(r_get.json()["output_full"]) == len("完整输出内容" * 400)

        r_msg = client.post(
            f"/api/task/task_rest_1/subagents/{meta.subagent_id}/message",
            json={"message": "请替换第4幕封面图"},
        )
        assert r_msg.status_code == 200
        assert r_msg.json()["result"]["attempt"] == 2

        r_team = client.get("/api/task/task_rest_1/team")
        assert r_team.status_code == 200
        assert r_team.json()["total"] == 1
    finally:
        task_api._task_workspace_root = task_api._task_workspace_root_orig

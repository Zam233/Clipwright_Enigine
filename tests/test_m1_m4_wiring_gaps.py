"""M1-M4 后端缺口接线验证单测（覆盖 #1/#4/#5/#8/#9/#11/#12/#13）。"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

from fastapi import FastAPI
from fastapi.testclient import TestClient


def test_gap1_and_gap4_closeout_writes_scene_status_and_resolves_visual_comments(tmp_path: Path):
    from clipwright.schema.task import Task, TaskRequest
    from clipwright.schema.visual_comment import NormalizedBBox, VisualComment
    from clipwright.services.agent_kernel import AgentKernel
    from clipwright.services import subagent_session, task_events, visual_comment_service

    ws_root = tmp_path / "ws_gap14"
    ws_root.mkdir(parents=True, exist_ok=True)
    sid = "sess_gap14"
    tid = "task_gap14"

    # 1. 预置一条批注 + 一个已完成的 scene subagent
    vc = VisualComment(
        comment_id="vc_g1",
        project_id="",
        session_id=sid,
        time_sec=12.5,
        timecode="00:12.50",
        scene_id="A02",
        bbox=NormalizedBBox(x=0.1, y=0.2, w=0.3, h=0.3),
        comment="修掉多余的 \\n",
        status="resolving",
    )
    visual_comment_service.upsert_batch(sid, [vc])
    subagent_session.create_or_get_session(
        task_id=tid,
        subagent_id="sa_scene_a02",
        kind="scene",
        role="scene_producer",
        scene_id="A02",
        aliases=["scene:A02"],
        workspace_root=str(ws_root),
    )
    subagent_session.record_turn(
        task_id=tid,
        subagent_id="sa_scene_a02",
        run_id="run_a02_1",
        user_prompt="制作 A02 幕",
        assistant_output="A02 幕已完成制作",
        state="idle",
        workspace_root=str(ws_root),
    )

    task = Task(
        id=tid,
        session_id=sid,
        request=TaskRequest(
            topic="gap test",
            extra={
                "workspace_root": str(ws_root),
                "visual_comments": [vc.model_dump(mode="json")],
            },
        ),
    )
    kernel = AgentKernel()
    report = kernel._write_closeout_report(task, why="已修复 A02 引文卡", terminal_reason="achieved")

    # scene_status[] 写入 closeout report
    assert len(report["scene_status"]) == 1
    assert report["scene_status"][0]["scene_id"] == "A02"
    assert report["scene_status"][0]["done"] is True
    on_disk = json.loads((ws_root / "reports" / "agent-closeout.json").read_text(encoding="utf-8"))
    assert on_disk["scene_status"][0]["scene_id"] == "A02"

    # 批注状态已写回 resolved 且发出 visual_comment_status 事件
    saved_comments = visual_comment_service.list_comments(sid)
    assert any(c.comment_id == "vc_g1" and c.status == "resolved" for c in saved_comments)
    evs = task_events.events_since(tid, 0)
    assert any(e.type == "visual_comment_status" and e.detail.get("status") == "resolved" for e in evs)


def test_gap4_rerun_scene_endpoint(tmp_path: Path):
    from clipwright.api import task as task_api
    from clipwright.schema.task import Task, TaskRequest
    from clipwright.services import agent_kernel, subagent_session

    app = FastAPI()
    app.include_router(task_api.router)
    client = TestClient(app)

    tid = "task_rerun_s1"
    ws_root = tmp_path / "ws_rerun"
    ws_root.mkdir(parents=True, exist_ok=True)
    subagent_session.create_or_get_session(
        task_id=tid,
        subagent_id="sa_scene_a04",
        kind="scene",
        role="scene_producer",
        scene_id="A04",
        aliases=["scene:A04"],
        workspace_root=str(ws_root),
    )
    task_obj = Task(
        id=tid,
        request=TaskRequest(topic="rerun demo", extra={"workspace_root": str(ws_root)}),
    )
    agent_kernel._TASKS[tid] = task_obj
    try:
        r = client.post(f"/api/task/{tid}/scenes/A04/rerun", json={"instruction": "替换 A04 高清图"})
        assert r.status_code == 200
        body = r.json()
        assert body["scene_id"] == "A04"
        assert body["mode"] == "revive"
    finally:
        agent_kernel._TASKS.pop(tid, None)


def test_gap5_bgm_library_plugin_exposes_bgm_match():
    from pathlib import Path
    from clipwright.plugins.loader import PluginLoader

    loader = PluginLoader(Path("plugins"))
    plugin = loader.load("bgm_library")
    assert plugin is not None
    contribs = plugin.contributions()
    bgm_tools = [c.object for c in contribs if c.key == "tool:bgm_match"]
    assert len(bgm_tools) == 1
    res = asyncio.run(
        bgm_tools[0].execute(
            scenes=[
                {"scene_id": "A01", "title": "开场引入", "start_sec": 0.0},
                {"scene_id": "A02", "title": "核心反转高潮", "start_sec": 30.0},
            ],
            bgm_slots={"intro": "a.mp3", "climax": "b.mp3"},
            total_duration_sec=60.0,
        )
    )
    assert res.status == "success"
    assert res.output["assignments"]["A01"] == "intro"
    assert res.output["assignments"]["A02"] == "climax"


def test_gap8_ask_user_question_group_and_multi_select():
    from clipwright.services import ask_user

    q = ask_user.create(
        "task",
        "task_qgroup_1",
        question="开局核心偏好确认",
        multi_select=True,
        questions=[
            {
                "id": "voice",
                "question": "人声处理方式？",
                "options": [
                    {"id": "keep", "label": "保留原声"},
                    {"id": "dub", "label": "AI 配音"},
                ],
                "multi_select": False,
            },
            {
                "id": "elements",
                "question": "需要哪些视觉元素？",
                "options": [
                    {"id": "mg", "label": "信息图动效"},
                    {"id": "meme", "label": "梗图快切"},
                ],
                "multi_select": True,
            },
        ],
    )
    assert len(q["questions"]) == 2
    ans = ask_user.answer(
        q["question_id"],
        answers={"voice": ["keep"], "elements": ["mg", "meme"]},
    )
    assert ans["source"] == "user_batch"
    assert ans["answers"]["elements"] == ["mg", "meme"]


def test_gap9_stt_service_capability_routing_and_degradation(monkeypatch):
    from clipwright.services.stt import STTService
    from clipwright.tool import capabilities as caps

    svc = STTService()
    # 模拟未安装插件 → 返回 capability_missing=True
    monkeypatch.setattr(caps, "resolve", lambda cap_name: None)
    res_missing = asyncio.run(
        svc.align_and_proofread_segments(
            [{"start": 0.0, "end": 2.0, "text": "测试"}],
            reference_script="测试文案",
            task_id="task_stt_deg",
        )
    )
    assert res_missing["capability_missing"] is True
    assert "subtitle_align_missing" in res_missing["degradations"]


def test_gap11_gap12_gap13_mg_plugin_two_stage_visual_judge_and_assemble_sfx(tmp_path: Path):
    from clipwright.plugins.loader import PluginLoader
    from clipwright.tool.registry import ToolRegistry
    from clipwright.tool import surface

    loader = PluginLoader(Path("plugins"))
    mg_plugin = loader.load("mg_animations")
    assert mg_plugin is not None
    keys = [c.key for c in mg_plugin.contributions()]
    assert "tool:animation_plan" in keys
    assert "tool:animation_codegen" in keys

    # 注册 sfx_spotter 后调用 surface.execute("assemble_video") 自动产出 sfx cues
    sfx_plugin = loader.load("sfx_spotter")
    assert sfx_plugin is not None
    sfx_tool = sfx_plugin.contributions()[0].object
    ToolRegistry.register(sfx_tool)
    try:
        res = asyncio.run(
            surface.execute(
                "assemble_video",
                {
                    "workspace_root": str(tmp_path),
                    "scenes": [
                        {"scene_id": "A01", "title": "开场", "start_sec": 0.0},
                        {"scene_id": "A02", "title": "反转", "start_sec": 12.0},
                    ],
                    "clips": [
                        {"id": "c1", "scene_id": "A01", "start_sec": 0.0, "duration_sec": 5.0},
                        {"id": "c2", "scene_id": "A02", "start_sec": 12.0, "duration_sec": 5.0},
                    ],
                },
                pipeline_id="task_asm_sfx",
            )
        )
        assert res["status"] == "ok"
        assert res["output"]["sfx"]["cue_count"] >= 2
    finally:
        ToolRegistry.unregister(sfx_tool.name)

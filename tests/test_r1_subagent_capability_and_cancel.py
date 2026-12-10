"""R1-BE-1 单测：Subagent 能力矩阵、防越权/复活防提权、配额切分（扣 escrow）与并发 6 子协程级联取消。"""

from __future__ import annotations

import asyncio
import time
from types import SimpleNamespace

import pytest

from clipwright.schema.run import AgentResult, RunSpec
from clipwright.schema.scene_team import SceneReport
from clipwright.services import agent_run, capability_matrix, scene_subagent, subagent_policy as subagent_capability
from clipwright.services import subagent_session as ss


def test_tier_map_remains_empty_and_8_roles_declared() -> None:
    """不变量 #12：TIER_MAP 恒为空；8 类 Subagent 角色均已集中声明。"""
    assert capability_matrix.TIER_MAP == {}
    expected_roles = {
        "structure", "material", "edit", "animation",
        "audio", "quality", "research", "scene",
    }
    assert expected_roles.issubset(set(subagent_capability.ROLE_POLICIES.keys()))


def test_forbidden_tools_and_tier_and_revival_escalation_blocked() -> None:
    """硬拦截 forbidden_tools、dangerous 档工具与复活期白名单提权。"""
    with pytest.raises(subagent_capability.SubagentPermissionError) as exc1:
        subagent_capability.assert_tool_permitted("edit", "finish_task")
    assert exc1.value.reason == "forbidden_tool"

    dangerous_tool = SimpleNamespace(name="nuke_disk", permission_tier="dangerous", capability="danger")
    with pytest.raises(subagent_capability.SubagentPermissionError) as exc2:
        subagent_capability.assert_tool_permitted("scene:A01", "nuke_disk", tool_obj=dangerous_tool)
    assert exc2.value.reason == "dangerous_tier"

    # research 最高允许 read 档
    write_tool = SimpleNamespace(name="write_file", permission_tier="write_local", capability="workspace_write")
    with pytest.raises(subagent_capability.SubagentPermissionError):
        subagent_capability.assert_tool_permitted("research", "write_file", tool_obj=write_tool)

    # 复活期企图扩大初始工具白名单
    with pytest.raises(subagent_capability.SubagentPermissionError) as exc3:
        subagent_capability.assert_tool_permitted(
            "scene:A02",
            "web_search",
            initial_whitelist=["read_file", "media_probe"],
        )
    assert exc3.value.reason == "whitelist_escalation"

    # resolve_allowed_tools 按工具自声明属性过滤
    reg = {
        "read_file": SimpleNamespace(name="read_file", permission_tier="read", capability="workspace_read"),
        "finish_task": SimpleNamespace(name="finish_task", permission_tier="read", capability="control"),
        "danger_op": dangerous_tool,
    }
    filtered = subagent_capability.resolve_allowed_tools("scene", reg)
    assert filtered.allowed_tools == ["read_file"]
    assert filtered.rejected_tools["finish_task"] == "forbidden_tool"
    assert filtered.rejected_tools["danger_op"] == "dangerous_tier"


def test_allocate_child_quotas_excludes_quality_escrow_and_preserves_unbounded() -> None:
    """主预算扣除 quality escrow 后均分；无上限预算时不凭空造上限。"""
    quotas = subagent_capability.allocate_child_quotas(
        parent_remaining_budget=10.0,
        escrow_reserved=2.0,
        count=4,
        parent_max_rounds=40,
        parent_max_calls=80,
    )
    assert len(quotas) == 4
    assert pytest.approx(sum(q["budget_usd"] for q in quotas), rel=1e-5) == 8.0
    assert all(q["budget_usd"] == pytest.approx(2.0) for q in quotas)
    assert all(q["max_rounds"] == 10 and q["max_calls"] == 20 for q in quotas)

    unbounded = subagent_capability.allocate_child_quotas(
        parent_remaining_budget=None,
        escrow_reserved=0.0,
        count=3,
    )
    assert all(q["budget_usd"] is None for q in unbounded)


@pytest.mark.asyncio
async def test_revive_and_send_blocks_tool_escalation(tmp_path) -> None:
    ws = str(tmp_path)
    meta = ss.create_or_get_session(
        task_id="task_r1_rev",
        kind="scene",
        role="scene:A01",
        scene_id="A01",
        parent_run_id="run_root",
        team_id="team_01",
        quota={"budget_usd": 1.5, "max_rounds": 8},
        tools=["read_file", "media_probe"],
        workspace_root=ws,
    )
    assert meta.parent_run_id == "run_root"
    assert meta.team_id == "team_01"
    assert meta.quota["budget_usd"] == 1.5

    async def _exec(m, hist, st, body, atts):
        return {"status": "ok", "output": "done"}

    with pytest.raises(subagent_capability.SubagentPermissionError):
        await ss.revive_and_send(
            task_id="task_r1_rev",
            target_id=meta.subagent_id,
            message="请执行 shell",
            requested_tools=["run_shell"],
            executor=_exec,
            workspace_root=ws,
        )

    with pytest.raises(subagent_capability.SubagentPermissionError):
        await ss.revive_and_send(
            task_id="task_r1_rev",
            target_id=meta.subagent_id,
            message="请越权调用未授权工具",
            requested_tools=["web_images"],
            executor=_exec,
            workspace_root=ws,
        )


@pytest.mark.asyncio
async def test_cascade_cancel_6_concurrent_subagents_under_1s(tmp_path) -> None:
    """并发运行 6 个子协程（2 stage + 3 scene + 1 复活），触发父取消后 1s 内 100% 终止并落盘 cancelled。"""
    agent_run.reset()
    ws = str(tmp_path)
    tid = "task_r1_cascade"
    started_events: list[asyncio.Event] = [asyncio.Event() for _ in range(6)]
    cancelled_flags = [False] * 6

    async def _long_stage(idx: int, sub_id: str) -> None:
        ss.create_or_get_session(
            task_id=tid, kind="stage", role=f"stage_{idx}", stage="edit",
            subagent_id=sub_id, workspace_root=ws,
        )
        t = asyncio.current_task()
        assert t is not None
        agent_run.register_child_task(tid, t, run_id=f"run_stage_{idx}", subagent_id=sub_id, kind="stage", workspace_root=ws)
        started_events[idx].set()
        try:
            await asyncio.sleep(30.0)
        except asyncio.CancelledError:
            cancelled_flags[idx] = True
            raise
        finally:
            agent_run.unregister_child_task(tid, t)

    # 1. 启动 2 个 stage 子协程
    stage_tasks = [
        asyncio.create_task(_long_stage(0, "sa_stage_0")),
        asyncio.create_task(_long_stage(1, "sa_stage_1")),
    ]

    # 2. 启动 3 个 scene 团队子协程
    async def _scene_worker(sc: dict, sub_id: str) -> SceneReport:
        idx = 2 + int(sc["idx"])
        started_events[idx].set()
        try:
            await asyncio.sleep(30.0)
        except asyncio.CancelledError:
            cancelled_flags[idx] = True
            raise
        return SceneReport(scene_id=sc["scene_id"], status="ready")

    scene_batch_task = asyncio.create_task(
        scene_subagent.run_scene_batch(
            task_id=tid,
            scenes=[
                {"scene_id": "A01", "idx": 0},
                {"scene_id": "A02", "idx": 1},
                {"scene_id": "A03", "idx": 2},
            ],
            worker=_scene_worker,
            workspace_root=ws,
            parent_run_id="run_master",
            team_id="team_cascade",
            skip_completed_scenes=False,
        )
    )

    # 3. 启动 1 个复活子会话
    rev_meta = ss.create_or_get_session(
        task_id=tid, kind="research", role="researcher", subagent_id="sa_revive_5", workspace_root=ws,
    )

    async def _rev_exec(m, hist, st, body, atts):
        started_events[5].set()
        try:
            await asyncio.sleep(30.0)
        except asyncio.CancelledError:
            cancelled_flags[5] = True
            raise
        return {"status": "ok", "output": "never"}

    rev_task = asyncio.create_task(
        ss.revive_and_send(
            task_id=tid,
            target_id=rev_meta.subagent_id,
            message="继续深挖",
            executor=_rev_exec,
            workspace_root=ws,
        )
    )

    # 等待全部 6 个子协程进入运行态
    await asyncio.wait_for(asyncio.gather(*(e.wait() for e in started_events)), timeout=2.0)
    assert agent_run.active_child_count(tid) == 6

    # 触发父任务级联取消并计时
    t0 = time.monotonic()
    cancelled_ids = await agent_run.cancel_children(tid, timeout_sec=1.0)
    await asyncio.gather(*stage_tasks, scene_batch_task, rev_task, return_exceptions=True)
    elapsed = time.monotonic() - t0

    assert elapsed < 1.0
    assert len(cancelled_ids) >= 6
    assert all(cancelled_flags), f"仍有未取消协程: {cancelled_flags}"
    assert agent_run.active_child_count(tid) == 0

    # 全部子会话状态已落盘为 cancelled
    sessions = ss.list_subagents(tid, workspace_root=ws)
    assert len(sessions) == 6
    assert all(s["state"] == "cancelled" for s in sessions), [
        (s["subagent_id"], s["state"]) for s in sessions
    ]


def test_run_spec_and_agent_result_lineage_fields() -> None:
    spec = RunSpec(kind="scene", scene_id="A01", parent_run_id="run_0", team_id="team_x", quota={"budget_usd": 0.5})
    res = AgentResult(
        run_id="run_1", kind="scene", status="ok",
        parent_run_id=spec.parent_run_id, team_id=spec.team_id, quota=spec.quota, scene_id="A01",
    )
    assert res.parent_run_id == "run_0"
    assert res.team_id == "team_x"
    assert res.quota == {"budget_usd": 0.5}


@pytest.mark.asyncio
async def test_task_runs_api_projects_lineage_quota_and_needs(monkeypatch) -> None:
    """Gap 1 回归：GET /api/task/{task_id}/runs 列表投影必须透传 parent_run_id/team_id/scene_id/quota/needs_list。"""
    from clipwright.api import task as task_api

    monkeypatch.setattr(task_api, "_enforce_task_owner", lambda req, tid: None)
    agent_run.reset()
    res = AgentResult(
        run_id="run_child_a01",
        task_id="task_proj_1",
        kind="scene",
        role="scene:A01",
        scene_id="A01",
        parent_run_id="run_root_0",
        team_id="team_alpha",
        quota={"budget_usd": 1.25, "max_rounds": 6},
        status="needs",
        needs=[{"field": "candidate_clips", "why": "缺少候选素材"}],
    )
    agent_run._record(res)
    payload = await task_api.task_runs("task_proj_1", SimpleNamespace())
    assert payload["count"] == 1
    item = payload["items"][0]
    assert item["parent_run_id"] == "run_root_0"
    assert item["team_id"] == "team_alpha"
    assert item["scene_id"] == "A01"
    assert item["quota"] == {"budget_usd": 1.25, "max_rounds": 6}
    assert item["needs"] == 1
    assert item["needs_list"][0]["field"] == "candidate_clips"


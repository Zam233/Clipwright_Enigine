"""R1-BE-2 单测：三轨错误分流、分幕续跑自动跳过已 done 幕、Golden Harness --compare 离线报表。"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from clipwright.schema.scene_team import SceneReport
from clipwright.services import agent_loop, golden_harness, scene_subagent


def test_three_track_error_routing_transient_schema_and_hard_blocker() -> None:
    """轨道 A (429 退避不计 blocker)、轨道 B (Schema 1 次纠偏)、轨道 C (同指纹 3 轮 blocked)。"""
    router = agent_loop.ThreeTrackErrorRouter(
        max_transient_retries=3,
        base_backoff_sec=0.1,
        max_schema_self_heals=1,
        hard_blocker_threshold=3,
    )

    # Track A: 两次 429 瞬态错误，均返回 retry_transient 且 blocker_streak 为空
    d1 = router.handle_error(tool_name="llm", err=RuntimeError("HTTP 429 Too Many Requests"))
    d2 = router.handle_error(tool_name="llm", err=TimeoutError("upstream timed out"))
    assert d1["track"] == "transient" and d1["action"] == "retry_transient" and d1["blocker_streak"] == 0
    assert d2["track"] == "transient" and d2["action"] == "retry_transient"
    assert router.blocker_streak == {}
    assert not router.blocked

    # Track B: JSONDecodeError 触发 1 次就地纠偏
    json_err = json.JSONDecodeError("Unterminated string", "{", 1)
    d3 = router.handle_error(tool_name="delegate_agent", err=json_err)
    assert d3["track"] == "schema" and d3["action"] == "self_heal_schema"
    assert router.invalid_turns == 1

    # Track C: 同一硬阻断指纹连续 3 轮精准转 blocked 并填 blocked_reason
    for step in (1, 2):
        res = router.handle_error(
            tool_name="video_trim",
            err="PermissionDenied: workspace asset missing",
            args={"clip_id": "c1"},
        )
        assert res["track"] == "hard_blocker" and res["action"] == "record_blocker"
        assert res["streak"] == step
        assert not router.blocked

    res3 = router.handle_error(
        tool_name="video_trim",
        err="PermissionDenied: workspace asset missing",
        args={"clip_id": "c1"},
    )
    assert res3["action"] == "blocked"
    assert router.blocked is True
    assert "video_trim:" in router.blocked_reason


@pytest.mark.asyncio
async def test_resume_skips_completed_scenes_and_reruns_dirty_or_pending(tmp_path: Path) -> None:
    """续跑读取 reports/agent-closeout.json，100% 跳过已 done 且未标脏的幕。"""
    reports_dir = tmp_path / "reports"
    reports_dir.mkdir(parents=True, exist_ok=True)
    (reports_dir / "agent-closeout.json").write_text(
        json.dumps(
            {
                "scene_status": [
                    {"scene_id": "A01", "state": "idle", "done": True},
                    {"scene_id": "A02", "state": "idle", "done": True},
                    {"scene_id": "A03", "state": "failed", "done": False},
                    {"scene_id": "A04", "state": "cancelled", "done": False},
                ]
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    executed: list[str] = []

    async def _worker(sc: dict, sub_id: str) -> SceneReport:
        executed.append(sc["scene_id"])
        return SceneReport(scene_id=sc["scene_id"], status="ready", summary="ok", cost_usd=0.05)

    res = await scene_subagent.run_scene_batch(
        task_id="task_resume_skip",
        scenes=[
            {"scene_id": "A01", "title": "开场"},
            {"scene_id": "A02", "title": "铺垫"},
            {"scene_id": "A03", "title": "高潮"},
            {"scene_id": "A04", "title": "收尾"},
        ],
        worker=_worker,
        workspace_root=str(tmp_path),
        skip_completed_scenes=True,
        dirty_scene_ids={"A02"},  # A02 收到新批注需要重做，A01 保持跳过
    )
    assert executed == ["A02", "A03", "A04"]
    assert res["reused"] == 1
    assert res["reused_scene_ids"] == ["A01"]
    assert res["completed"] == 4
    assert res["failed"] == 0


def test_golden_harness_compare_markdown_and_cli_offline(tmp_path: Path) -> None:
    """Golden Harness 离线生成 A/B Markdown 对比报表，且不修改基线文件。"""
    prev_report = golden_harness.HarnessReport(
        runs=[
            golden_harness.TopicRun(
                topic_id="t1", category="knowledge", passed=True,
                terminal_reason="done", turns=18, invalid_turns=3,
                tool_failure_rate=0.15, cost_usd=0.40, first_pass_qa_rate=0.70, scene_count=6,
            ),
            golden_harness.TopicRun(
                topic_id="t2", category="vlog", passed=False,
                terminal_reason="capped", is_capped=True, turns=30, invalid_turns=5,
                tool_failure_rate=0.25, cost_usd=0.60, first_pass_qa_rate=0.50, scene_count=4,
            ),
        ]
    )
    curr_report = golden_harness.HarnessReport(
        runs=[
            golden_harness.TopicRun(
                topic_id="t1", category="knowledge", passed=True,
                terminal_reason="done", turns=12, invalid_turns=1,
                tool_failure_rate=0.05, cost_usd=0.28, first_pass_qa_rate=0.95, scene_count=6,
            ),
            golden_harness.TopicRun(
                topic_id="t2", category="vlog", passed=True,
                terminal_reason="done", is_capped=False, turns=16, invalid_turns=1,
                tool_failure_rate=0.05, cost_usd=0.32, first_pass_qa_rate=0.90, scene_count=4,
            ),
        ]
    )

    prev_file = tmp_path / "prev.json"
    curr_file = tmp_path / "curr.json"
    out_md = tmp_path / "compare.md"
    prev_raw = json.dumps(prev_report.to_public(), ensure_ascii=False, indent=2)
    prev_file.write_text(prev_raw, encoding="utf-8")
    curr_file.write_text(json.dumps(curr_report.to_public(), ensure_ascii=False, indent=2), encoding="utf-8")

    rc = golden_harness.main(["--compare", str(prev_file), "--curr", str(curr_file), "--out", str(out_md)])
    assert rc == 0
    md = out_md.read_text(encoding="utf-8")
    assert "# Golden Harness A/B 回归对比" in md
    assert "完成率（排除 capped）" in md
    assert "capped 占比" in md
    assert "平均无效轮次" in md
    assert "首轮过检率" in md
    assert "✅ 改善" in md
    # 绝不篡改基线文件
    assert prev_file.read_text(encoding="utf-8") == prev_raw

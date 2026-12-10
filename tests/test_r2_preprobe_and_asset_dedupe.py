"""R2-BE-2 单测：需求前置只读探测权限约束 + 8 幕并发跨幕素材去重原子认领。"""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace

import pytest

from clipwright.services import task_blackboard
from clipwright.services.requirements_service import run_readonly_preprobe


def test_readonly_preprobe_scans_workspace_and_blocks_non_read_tools(tmp_path: Path) -> None:
    """前置探测只能调用 read 档工具；自动扫描工作区 materials/ 并列出已有素材与缺口。"""
    mat_dir = tmp_path / "materials" / "video"
    mat_dir.mkdir(parents=True, exist_ok=True)
    (mat_dir / "intro.mp4").write_bytes(b"fake-mp4-bytes")
    (mat_dir / "broll.mp4").write_bytes(b"fake-broll-bytes")
    (mat_dir / "in_progress.mp4.part").write_bytes(b"partial")

    tools = [
        SimpleNamespace(name="list_dir", permission_tier="read"),
        SimpleNamespace(name="web_search", permission_tier="read"),
        SimpleNamespace(name="write_file", permission_tier="write_local"),
        SimpleNamespace(name="run_shell", permission_tier="dangerous"),
    ]
    res = run_readonly_preprobe(
        workspace_root=str(tmp_path),
        topic="AI 视频剪辑工作流",
        required_kinds=["video", "audio"],
        candidate_tools=tools,
    )
    assert res["counts_by_kind"]["video"] == 2
    assert res["counts_by_kind"]["audio"] == 0
    assert len(res["available_materials"]) == 2
    assert any("audio" in g for g in res["gaps"])
    assert res["allowed_probe_tools"] == ["list_dir", "web_search"]
    blocked_names = {b["tool"] for b in res["blocked_tools"]}
    assert blocked_names == {"write_file", "run_shell"}
    assert "intro.mp4" in res["summary"] or "视频 2" in res["summary"]


@pytest.mark.asyncio
async def test_concurrent_8_scenes_zero_duplicate_asset_claim() -> None:
    """8 幕并发竞争认领 10 个候选素材：零重复认领、零竞态脏写。"""
    tid = "task_r2_dedupe"
    task_blackboard.reset(tid)
    candidates = [{"sha256": f"sha_{i:02d}", "title": f"clip_{i}"} for i in range(10)]

    async def _claim_for_scene(idx: int) -> tuple[str, str, str | None]:
        await asyncio.sleep(0.001 * (idx % 3))
        picked, warning = task_blackboard.select_deduped_asset(
            tid, f"A{idx + 1:02d}", candidates
        )
        assert picked is not None
        return f"A{idx + 1:02d}", str(picked["sha256"]), warning

    results = await asyncio.gather(*(_claim_for_scene(i) for i in range(8)))
    picked_keys = [r[1] for r in results]
    warnings = [r[2] for r in results]
    # 8 个并发幕拿到 8 个互不相同的素材，且零降级告警
    assert len(set(picked_keys)) == 8
    assert all(w is None for w in warnings)
    assert len(task_blackboard.list_claimed_assets(tid)) == 8

    # 当第 9/10/11 幕在候选池耗尽时才允许降级复用并显式返回 warning
    small_pool = [{"sha256": "sha_00"}]
    reused, warn = task_blackboard.select_deduped_asset(tid, "A99", small_pool)
    assert reused is not None and reused["sha256"] == "sha_00"
    assert warn is not None and "降级复用" in warn

"""M2-05：时间轴网格两阶段 VLM 解读、格号反查防幻觉、隐私门控与 G4 门禁测试。"""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any

import pytest

from clipwright.agents.edit_agent import EditAgent
from clipwright.schema.edit_material import MaterialScopePolicy
from clipwright.services.timeline_grid import generate_video_timeline_grid
from clipwright.services.vision import VisionService
from clipwright.tool import register_builtin_tools
from clipwright.tool.video import resolve_ffmpeg
from clipwright.utils.timebase import seconds_to_ticks


def _make_three_phase_video(path: Path) -> Path:
    """生成 18s 三段合成视频：黑(0-6s) → 亮绿(6-12s 目标事件段) → 深蓝(12-18s)。"""
    ffmpeg = resolve_ffmpeg()
    cmd = [
        ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
        "-f", "lavfi", "-i", "color=c=black:s=480x270:d=6:r=24",
        "-f", "lavfi", "-i", "color=c=lime:s=480x270:d=6:r=24",
        "-f", "lavfi", "-i", "color=c=navy:s=480x270:d=6:r=24",
        "-filter_complex", "[0:v][1:v][2:v]concat=n=3:v=1:a=0[v]",
        "-map", "[v]", "-c:v", "libx264", "-pix_fmt", "yuv420p", "-preset", "ultrafast",
        str(path),
    ]
    res = subprocess.run(cmd, capture_output=True, text=True, check=False)
    assert res.returncode == 0, res.stderr
    return path


def _interval_iou(a: tuple[float, float], b: tuple[float, float]) -> float:
    inter = max(0.0, min(a[1], b[1]) - max(a[0], b[0]))
    union = max(a[1], b[1]) - min(a[0], b[0])
    return inter / union if union > 0 else 0.0


@pytest.mark.asyncio
async def test_gate_g4_two_stage_localization_iou(tmp_path: Path, monkeypatch):
    """G4 门禁：粗览网格 → 局部放大网格定位目标事件 [6.0, 12.0)，IoU >= 0.80。"""
    vid = _make_three_phase_video(tmp_path / "three_phase.mp4")

    # 阶段一：粗览网格（步长 3s → 6 格：0,3,6,9,12,15）
    coarse = await generate_video_timeline_grid(
        vid, interval_sec=3.0, cols=3, rows=2, cell_width=240, workspace_root=tmp_path,
    )
    svc = VisionService()

    async def _fake_overview(*, system_prompt: str, user_text: str, image_paths: list[str]) -> dict[str, Any]:
        assert image_paths and Path(image_paths[0]).is_file()
        assert "#03=00:06.0" in user_text
        return {
            "overall_arc": "0-6s黑屏开场，6-12s亮绿目标画面，12-18s深蓝收尾",
            "visual_style": "分段测试视频",
            "segments": [
                {"label": "黑屏开场", "cell_start": 1, "cell_end": 2, "summary": "纯黑", "subjects": []},
                {"label": "目标亮绿段", "cell_start": 3, "cell_end": 4, "summary": "目标事件", "subjects": ["green"]},
            ],
            "recommended_zoom_ranges": [
                {"cell_start": 3, "cell_end": 4, "reason": "精确定位亮绿段边界"},
            ],
            "black_or_unusable_cells": [1, 2],
        }

    monkeypatch.setattr(svc, "_call_multimodal_json", _fake_overview)
    overview = await svc.analyze_timeline_grid(coarse, focus="寻找目标亮绿事件段", mode="overview")
    assert overview.cloud_blocked is False
    assert len(overview.recommended_zoom_ranges) == 1
    zr = overview.recommended_zoom_ranges[0]
    assert zr["start_sec"] == 6.0
    assert zr["end_sec"] == 12.0

    # 阶段二：对推荐区间前后各扩 1s 做 1s 步长放大精查
    zoom_manifest = await generate_video_timeline_grid(
        vid,
        start_sec=max(0.0, zr["start_sec"] - 1.0),
        end_sec=min(coarse.duration_sec, zr["end_sec"] + 1.0),
        interval_sec=1.0,
        cols=4,
        rows=2,
        cell_width=240,
        workspace_root=tmp_path,
    )

    async def _fake_zoom(*, system_prompt: str, user_text: str, image_paths: list[str]) -> dict[str, Any]:
        # 5s=#01(黑), 6s=#02(绿)..11s=#07(绿), 12s=#08(蓝)
        return {
            "overall_arc": "精细锁定亮绿段起止",
            "segments": [
                {"label": "精确目标段", "cell_start": 2, "cell_end": 7, "summary": "完整亮绿区间", "subjects": ["green"]},
            ],
            "recommended_zoom_ranges": [],
            "black_or_unusable_cells": [1],
        }

    monkeypatch.setattr(svc, "_call_multimodal_json", _fake_zoom)
    zoom_summary = await svc.analyze_timeline_grid(zoom_manifest, focus="精确定位亮绿段", mode="zoom")
    assert len(zoom_summary.segments) == 1
    seg = zoom_summary.segments[0]
    iou = _interval_iou((seg.start_sec, seg.end_sec), (6.0, 12.0))
    assert iou >= 0.80, f"Expected IoU >= 0.80, got {iou:.3f} ({seg.start_sec}..{seg.end_sec})"
    assert seg.start_ticks == seconds_to_ticks(seg.start_sec)
    assert seg.end_ticks == seconds_to_ticks(seg.end_sec)


@pytest.mark.asyncio
async def test_grounding_clamps_out_of_range_cells_and_local_only_zero_egress(tmp_path: Path, monkeypatch):
    vid = _make_three_phase_video(tmp_path / "three_phase.mp4")
    mf = await generate_video_timeline_grid(
        vid, interval_sec=3.0, cols=3, rows=2, cell_width=200, workspace_root=tmp_path,
    )

    # 1. 越界与倒置格号被确定性纠偏并留痕，不产生超出片长的幻觉时间
    grounded = VisionService.ground_grid_overview(
        {
            "overall_arc": "含异常格号测试",
            "segments": [
                {"label": "越界段", "cell_start": 999, "cell_end": 2, "summary": "乱序越界"},
            ],
        },
        mf,
    )
    assert len(grounded.segments) == 1
    assert grounded.segments[0].cell_start == 2
    assert grounded.segments[0].cell_end == len(mf.cells)
    assert grounded.segments[0].end_sec <= mf.duration_sec + 1e-6
    assert any("越界" in w for w in grounded.grounding_warnings)

    # 2. local_only=True 时严格零云端外发
    svc = VisionService()
    called = False

    async def _should_not_run(**kwargs: Any) -> dict[str, Any]:
        nonlocal called
        called = True
        return {}

    monkeypatch.setattr(svc, "_call_multimodal_json", _should_not_run)
    blocked = await svc.analyze_timeline_grid(
        mf,
        policy=MaterialScopePolicy(local_only=True),
    )
    assert called is False
    assert blocked.cloud_blocked is True
    assert 1 in blocked.black_or_unusable_cells  # 确定性本地黑场仍保留


@pytest.mark.asyncio
async def test_edit_agent_grid_skips_black_intro(tmp_path: Path):
    register_builtin_tools()
    vid = _make_three_phase_video(tmp_path / "intro_black.mp4")
    agent = EditAgent()
    in_sec, info = await agent._pick_usable_in_sec_via_grid(
        str(vid), target_duration_sec=4.0, workspace_root=str(tmp_path), asset_id="asset_intro",
    )
    # 0-6s 是黑屏，选出的起剪点必须跳过黑屏进入亮绿段
    assert in_sec >= 5.5
    assert info.get("chosen_in_sec") == in_sec
    assert Path(info["manifest_path"]).is_file()

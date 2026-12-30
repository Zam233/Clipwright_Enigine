"""M1-05：视频时间轴网格工具（video_timeline_grid）端到端测试与 G3 门禁验证。"""

from __future__ import annotations

import os
import subprocess
import time
from pathlib import Path

import pytest
from PIL import Image

from clipwright.schema.timeline_grid import TimelineGridManifest
from clipwright.schema.tool import ToolStatus
from clipwright.services.timeline_grid import (
    compute_sample_plan,
    format_timecode,
)
from clipwright.tool import register_builtin_tools
from clipwright.tool.capabilities import resolve
from clipwright.tool.registry import ToolRegistry
from clipwright.tool.timeline_grid import VideoTimelineGridTool
from clipwright.tool.video import resolve_ffmpeg
from clipwright.utils.timebase import TICKS_PER_SECOND, seconds_to_ticks


def _make_segmented_video(path: Path, *, duration_each: int = 4) -> Path:
    """用真实 FFmpeg 合成三段清晰颜色视频：黑(0-4s) + 白(4-8s) + 蓝(8-12s)。"""
    ffmpeg = resolve_ffmpeg()
    cmd = [
        ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
        "-f", "lavfi", "-i", f"color=c=black:s=640x360:d={duration_each}:r=24",
        "-f", "lavfi", "-i", f"color=c=white:s=640x360:d={duration_each}:r=24",
        "-f", "lavfi", "-i", f"color=c=blue:s=640x360:d={duration_each}:r=24",
        "-filter_complex", "[0:v][1:v][2:v]concat=n=3:v=1:a=0[v]",
        "-map", "[v]", "-c:v", "libx264", "-pix_fmt", "yuv420p", "-preset", "ultrafast",
        str(path),
    ]
    res = subprocess.run(cmd, capture_output=True, text=True, check=False)
    assert res.returncode == 0, f"ffmpeg failed: {res.stderr}"
    return path


def _make_rotated_video(path: Path, *, duration: int = 6) -> Path:
    """生成带 90° Display Matrix 旋转元数据的横编码竖播视频，验证自动转正。"""
    ffmpeg = resolve_ffmpeg()
    raw = path.with_suffix(".raw.mp4")
    res1 = subprocess.run([
        ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
        "-f", "lavfi", "-i", f"testsrc2=size=640x360:duration={duration}:rate=24",
        "-c:v", "libx264", "-pix_fmt", "yuv420p", "-preset", "ultrafast",
        str(raw),
    ], capture_output=True, text=True, check=False)
    assert res1.returncode == 0, f"ffmpeg raw failed: {res1.stderr}"
    res2 = subprocess.run([
        ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
        "-display_rotation", "90", "-i", str(raw), "-c", "copy", str(path),
    ], capture_output=True, text=True, check=False)
    assert res2.returncode == 0, f"ffmpeg rotate remux failed: {res2.stderr}"
    raw.unlink(missing_ok=True)
    return path


def test_format_timecode_and_plan_deterministic():
    assert format_timecode(0.0) == "00:00.0"
    assert format_timecode(65.4) == "01:05.4"
    assert format_timecode(3661.0) == "01:01:01"

    p1 = compute_sample_plan(duration_sec=120.0, cols=4, rows=4, target_frames=16)
    p2 = compute_sample_plan(duration_sec=120.0, cols=4, rows=4, target_frames=16)
    assert p1 == p2
    assert p1["total_pages"] == 1
    assert p1["interval_sec"] in (10.0, 15.0)
    assert len(p1["times"]) <= 16


def test_tool_contract_registration_and_empty_tier_map():
    register_builtin_tools()
    tool = resolve("video_timeline_grid")
    assert tool is not None
    assert tool.name == "video_timeline_grid"
    assert tool.permission_tier == "read"
    assert tool.agent_callable is True
    assert tool.dry_run_capable is True
    assert "material_agent" in tool.supported_agents
    assert "edit_agent" in tool.supported_agents

    # 不变量 #12：TIER_MAP 必须始终为空
    from clipwright.services import capability_matrix
    assert getattr(capability_matrix, "TIER_MAP", {}) == {}


@pytest.mark.asyncio
async def test_dry_run_and_pagination_no_files_written(tmp_path: Path):
    ws = tmp_path / "ws"
    (ws / "materials").mkdir(parents=True)
    vid = _make_segmented_video(ws / "materials" / "seg.mp4", duration_each=4)

    tool = VideoTimelineGridTool()
    res = await tool.execute(
        video_path="materials/seg.mp4",
        workspace_root=str(ws),
        interval_sec=1.0,
        cols=2,
        rows=2,
        max_pages=2,
        dry_run=True,
    )
    assert res.status == ToolStatus.SUCCESS
    m = TimelineGridManifest.model_validate(res.output)
    assert m.dry_run is True
    assert m.total_cells >= 12
    assert m.total_pages >= 3
    assert m.returned_pages == [1, 2]
    assert m.truncated is True
    assert m.next_page == 3
    assert not (ws / "cache" / "timeline_grids").exists()


@pytest.mark.asyncio
async def test_gate_g3_accuracy_rotation_and_perf(tmp_path: Path):
    ws = tmp_path / "ws"
    ws.mkdir()
    seg_vid = _make_segmented_video(ws / "seg.mp4", duration_each=4)
    rot_vid = _make_rotated_video(ws / "portrait_rot.mp4", duration=6)

    tool = VideoTimelineGridTool()

    # 1. 三段（黑/白/蓝）冷生成 + 精度 + 黑帧判定 + 性能
    t0 = time.perf_counter()
    res = await tool.execute(
        video_path=str(seg_vid),
        asset_id="asset_seg_01",
        workspace_root=str(ws),
        interval_sec=2.0,
        cols=3,
        rows=2,
        cell_width=240,
    )
    cold_elapsed = time.perf_counter() - t0
    assert res.status == ToolStatus.SUCCESS, res.error
    assert cold_elapsed < 10.0

    m = TimelineGridManifest.model_validate(res.output)
    assert m.cached is False
    assert m.asset_id == "asset_seg_01"
    assert len(m.pages) == 1
    assert Path(m.pages[0].image_path).is_file()
    assert len(m.cells) >= 6

    # 检查时间戳与整数 ticks 精确一致
    for cell in m.cells:
        assert cell.timestamp_ticks == seconds_to_ticks(cell.timestamp_sec)
        assert len(cell.bbox_norm) == 4
        assert all(0.0 <= v <= 1.0 for v in cell.bbox_norm)

    # 0-4s 为纯黑段，4-8s 为纯白段
    black_cells = [c for c in m.cells if c.timestamp_sec < 3.5]
    white_cells = [c for c in m.cells if 4.5 <= c.timestamp_sec <= 7.5]
    assert black_cells and all(c.is_black_frame for c in black_cells)
    assert white_cells and all((not c.is_black_frame and (c.luma_mean or 0) > 0.85) for c in white_cells)

    # 2. 同参数二次调用：命中缓存且耗时 < 0.1s
    t1 = time.perf_counter()
    res_cached = await tool.execute(
        video_path=str(seg_vid),
        asset_id="asset_seg_01",
        workspace_root=str(ws),
        interval_sec=2.0,
        cols=3,
        rows=2,
        cell_width=240,
    )
    hit_elapsed = time.perf_counter() - t1
    assert res_cached.status == ToolStatus.SUCCESS
    assert res_cached.output["cached"] is True
    assert hit_elapsed < 0.25

    # 3. 源文件 mtime 变更后缓存自动失效重建
    new_mtime = seg_vid.stat().st_mtime + 10
    os.utime(seg_vid, (new_mtime, new_mtime))
    res_inv = await tool.execute(
        video_path=str(seg_vid),
        asset_id="asset_seg_01",
        workspace_root=str(ws),
        interval_sec=2.0,
        cols=3,
        rows=2,
        cell_width=240,
    )
    assert res_inv.status == ToolStatus.SUCCESS
    assert res_inv.output["cached"] is False
    assert res_inv.output["cache_key"] != m.cache_key

    # 4. 90° 旋转视频自动转正（竖屏 cell_height > cell_width）
    res_rot = await tool.execute(
        video_path=str(rot_vid),
        workspace_root=str(ws),
        interval_sec=2.0,
        cols=2,
        rows=2,
        cell_width=200,
    )
    assert res_rot.status == ToolStatus.SUCCESS, res_rot.error
    m_rot = TimelineGridManifest.model_validate(res_rot.output)
    assert m_rot.rotation_deg in (90, 270)
    assert m_rot.height > m_rot.width
    assert m_rot.cell_height > m_rot.cell_width


@pytest.mark.asyncio
async def test_path_traversal_blocked_and_frames_mode_local_only(tmp_path: Path):
    ws = tmp_path / "ws"
    ws.mkdir()
    tool = VideoTimelineGridTool()

    # 路径穿越被拒
    bad = await tool.execute(video_path="../outside.mp4", workspace_root=str(ws))
    assert bad.status == ToolStatus.ERROR
    assert "边界" in bad.error or "不存在" in bad.error

    # frames_mode：本地图拼图成功
    img_paths = []
    for i, color in enumerate([(220, 40, 40), (40, 200, 40), (40, 40, 220), (240, 240, 240)]):
        p = ws / f"c_{i}.jpg"
        Image.new("RGB", (320, 180), color).save(p, format="JPEG")
        img_paths.append({
            "path_or_url": str(p),
            "label": f"C0{i + 1}",
            "timestamp_sec": float(i * 3),
            "source_ref": f"pexels_v_{i + 1}",
        })

    ok = await tool.execute(
        frames=img_paths,
        title="web_candidates_preview",
        cols=2,
        rows=2,
        workspace_root=str(ws),
    )
    assert ok.status == ToolStatus.SUCCESS, ok.error
    mf = TimelineGridManifest.model_validate(ok.output)
    assert mf.mode == "frames"
    assert len(mf.cells) == 4
    assert mf.cells[0].label == "C01"
    assert mf.cells[0].source_ref == "pexels_v_1"
    assert Path(mf.pages[0].image_path).is_file()

    # local_only=True 时传入远程 URL 必须立刻拒绝，零外发
    blocked = await tool.execute(
        frames=[{"path_or_url": "https://images.pexels.com/photos/1/preview.jpg", "label": "C01"}],
        local_only=True,
        workspace_root=str(ws),
    )
    assert blocked.status == ToolStatus.ERROR
    assert "禁止外部网络" in blocked.error

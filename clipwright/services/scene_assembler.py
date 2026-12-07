"""分幕缓存渲染与增量合片服务（M2-BE-3 · Engine 媒体骨架）。

- `compute_scene_render_hash`：基于幕内片段、素材路径/修改时间与视觉令牌计算确定性哈希；
- `plan_scene_renders`：对比 `<ws_root>/renders/scenes/<scene_id>_<hash>.mp4`，命中直接复用，
  仅把脏幕列入渲染队列；
- `parse_loudnorm_stats` & `build_two_pass_loudnorm_filter`：支持 FFmpeg 二遍精确 LUFS 响度归一。
"""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path
from typing import Any, Optional


def compute_scene_render_hash(
    scene_id: str,
    scene_clips: list[dict[str, Any]],
    *,
    visual_direction: Optional[dict[str, Any]] = None,
    width: int = 1920,
    height: int = 1080,
    fps: float = 30.0,
) -> str:
    """计算单幕渲染指纹：仅当该幕片段、样式或视觉令牌发生变化时哈希才会改变。"""
    normalized = {
        "scene_id": str(scene_id),
        "canvas": [int(width), int(height), round(float(fps), 3)],
        "visual_direction": visual_direction or {},
        "clips": sorted(
            scene_clips,
            key=lambda c: (str(c.get("track_id") or ""), float(c.get("start_sec") or 0.0), str(c.get("id") or "")),
        ),
    }
    blob = json.dumps(normalized, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(blob).hexdigest()[:16]


def plan_scene_renders(
    timeline: dict[str, Any],
    *,
    workspace_root: Path,
    visual_direction: Optional[dict[str, Any]] = None,
) -> dict[str, Any]:
    """划分命中缓存的幕（直接复用）与需要重渲的脏幕。"""
    cache_dir = workspace_root / "renders" / "scenes"
    clips_by_scene: dict[str, list[dict[str, Any]]] = {}
    for tr in timeline.get("tracks") or []:
        if not isinstance(tr, dict):
            continue
        for clip in tr.get("clips") or []:
            if not isinstance(clip, dict):
                continue
            sid = str(clip.get("scene_id") or "")
            if sid:
                clips_by_scene.setdefault(sid, []).append(clip)

    w = int(timeline.get("width") or 1920)
    h = int(timeline.get("height") or 1080)
    fps = float(timeline.get("fps") or 30.0)

    cached_scenes: list[dict[str, Any]] = []
    dirty_scenes: list[dict[str, Any]] = []
    for sp in timeline.get("scenes") or []:
        if not isinstance(sp, dict) or not sp.get("scene_id"):
            continue
        sid = str(sp["scene_id"])
        rhash = compute_scene_render_hash(
            sid,
            clips_by_scene.get(sid, []),
            visual_direction=visual_direction,
            width=w,
            height=h,
            fps=fps,
        )
        seg_name = f"{sid}_{rhash}.mp4"
        seg_path = cache_dir / seg_name
        rel_path = f"renders/scenes/{seg_name}"
        entry = {"scene_id": sid, "render_hash": rhash, "segment_path": rel_path}
        if seg_path.is_file() and seg_path.stat().st_size > 0:
            cached_scenes.append(entry)
        else:
            dirty_scenes.append(entry)

    return {
        "total": len(cached_scenes) + len(dirty_scenes),
        "cached": cached_scenes,
        "dirty": dirty_scenes,
    }


_LOUDNORM_JSON_RE = re.compile(r"\{[^{}]*\"input_i\"[^{}]*\}", re.DOTALL)


def parse_loudnorm_stats(stderr_text: str) -> Optional[dict[str, str]]:
    """解析 FFmpeg Pass-1 `loudnorm=print_format=json` 输出的测量统计。"""
    m = _LOUDNORM_JSON_RE.search(stderr_text or "")
    if not m:
        return None
    try:
        data = json.loads(m.group(0))
    except Exception:  # noqa: BLE001
        return None
    required = ("input_i", "input_tp", "input_lra", "input_thresh", "target_offset")
    if not all(k in data for k in required):
        return None
    return {k: str(data[k]) for k in required}


def build_two_pass_loudnorm_filter(
    measured: dict[str, str],
    *,
    target_lufs: float = -14.5,
    true_peak: float = -1.5,
    lra: float = 11.0,
) -> str:
    """构造 FFmpeg Pass-2 `linear=true` 精确响度归一滤镜。"""
    return (
        f"loudnorm=I={target_lufs:g}:LRA={lra:g}:TP={true_peak:g}"
        f":measured_I={measured['input_i']}"
        f":measured_LRA={measured['input_lra']}"
        f":measured_TP={measured['input_tp']}"
        f":measured_thresh={measured['input_thresh']}"
        f":offset={measured['target_offset']}"
        f":linear=true:print_format=summary"
    )

"""frame_context_sample —— 只读背景上下文采样工具（M2 B2.1）。

对指定视频时间窗（或时间线）抽取首/中/尾关键帧到隔离目录，输出：
- 帧路径、真实 9 宫格亮度矩阵（`luma_grid`）与主色（`dominant_colors`）
- 当前 CAPTION 轨字幕高度与时间窗（`caption_bands` / `caption_height` / `caption_windows`）
- 视频宽高、时长与诊断信息

供 AnimationAgent / Harness 通过语义能力 `frame_context_sample` 自动调用。
确定性实现（ffmpeg + PIL），不调用任何 LLM，不返回伪造数据。
"""
from __future__ import annotations

import asyncio
import json
import subprocess
import tempfile
from collections import defaultdict
from pathlib import Path
from typing import Any

from clipwright.config import logger
from clipwright.schema.tool import ToolExecResult, ToolStatus
from clipwright.tool.base import BaseTool

_IMAGE_EXTS = frozenset({".png", ".jpg", ".jpeg", ".webp", ".bmp", ".gif"})
_DEFAULT_CANVAS_H = 1080


def _resolve_bin(kind: str) -> str:
    try:
        from clipwright.tool.video import resolve_ffmpeg, resolve_ffprobe

        return resolve_ffmpeg() if kind == "ffmpeg" else resolve_ffprobe()
    except Exception:  # noqa: BLE001 — 退化为 PATH
        return kind


def _coerce_timeline(timeline: Any, timeline_path: str = "") -> dict[str, Any] | None:
    raw: Any = timeline
    if raw is None and timeline_path:
        p = Path(timeline_path)
        if p.is_file():
            try:
                raw = json.loads(p.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError, ValueError):
                return None
    if raw is None:
        return None
    if hasattr(raw, "model_dump"):
        try:
            return dict(raw.model_dump(mode="json"))
        except Exception:  # noqa: BLE001
            return None
    if isinstance(raw, str):
        text = raw.strip()
        if not text:
            return None
        p = Path(text)
        if p.is_file():
            try:
                raw = json.loads(p.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError, ValueError):
                return None
        else:
            try:
                raw = json.loads(text)
            except (json.JSONDecodeError, ValueError):
                return None
    return dict(raw) if isinstance(raw, dict) else None


def _video_from_timeline(tl: dict[str, Any] | None) -> str:
    if not isinstance(tl, dict):
        return ""
    for key in ("video_path", "background_video_path", "source_video_path"):
        val = tl.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    for track in tl.get("tracks") or []:
        if not isinstance(track, dict):
            continue
        if str(track.get("kind") or "").lower() != "video":
            continue
        for clip in track.get("clips") or []:
            if not isinstance(clip, dict):
                continue
            meta = clip.get("metadata") if isinstance(clip.get("metadata"), dict) else {}
            for key in ("local_path", "source_path", "url"):
                val = meta.get(key) or clip.get(key)
                if isinstance(val, str) and val.strip():
                    return val.strip()
            asset = clip.get("asset_id")
            if isinstance(asset, str) and asset.strip():
                return asset.strip()
    return ""


def _timeline_duration(tl: dict[str, Any] | None) -> float:
    if not isinstance(tl, dict):
        return 0.0
    try:
        dur = float(tl.get("duration_sec") or 0.0)
    except (TypeError, ValueError):
        dur = 0.0
    if dur > 0:
        return dur
    max_end = 0.0
    for track in tl.get("tracks") or []:
        if not isinstance(track, dict):
            continue
        for clip in track.get("clips") or []:
            if not isinstance(clip, dict):
                continue
            try:
                st = float(clip.get("start_sec") or 0.0)
                du = float(clip.get("duration_sec") or 0.0)
            except (TypeError, ValueError):
                continue
            max_end = max(max_end, st + du)
    return max_end


def _extract_caption_bands(tl: dict[str, Any] | None, duration_sec: float) -> dict[str, Any]:
    """从时间线提取 CAPTION 轨字幕高度与时间窗（无 CAPTION 时回退 TEXT 轨）。"""
    empty = {
        "caption_bands": [],
        "caption_windows": [],
        "caption_height": 0.0,
        "caption_track_kind": "",
    }
    if not isinstance(tl, dict):
        return empty
    try:
        canvas_h = float(tl.get("height") or _DEFAULT_CANVAS_H)
    except (TypeError, ValueError):
        canvas_h = float(_DEFAULT_CANVAS_H)
    tracks = [t for t in (tl.get("tracks") or []) if isinstance(t, dict)]
    chosen_kind = "caption"
    chosen_tracks = [t for t in tracks if str(t.get("kind") or "").lower() == "caption"]
    if not any(t.get("clips") for t in chosen_tracks):
        chosen_kind = "text"
        chosen_tracks = [t for t in tracks if str(t.get("kind") or "").lower() == "text"]

    bands: list[dict[str, Any]] = []
    for track in chosen_tracks:
        track_id = str(track.get("id") or "")
        for clip in track.get("clips") or []:
            if not isinstance(clip, dict):
                continue
            meta = clip.get("metadata") if isinstance(clip.get("metadata"), dict) else {}
            style = meta.get("style") if isinstance(meta.get("style"), dict) else {}
            try:
                start = float(clip.get("start_sec") or 0.0)
                dur = float(clip.get("duration_sec") or 0.0)
            except (TypeError, ValueError):
                start, dur = 0.0, 0.0
            end = start + dur if dur > 0 else start
            font_size = 0.0
            for cand in (
                meta.get("font_size"),
                style.get("font_size"),
                clip.get("font_size"),
            ):
                try:
                    if cand is not None and float(cand) > 0:
                        font_size = float(cand)
                        break
                except (TypeError, ValueError):
                    continue
            height_px = 0.0
            for cand in (
                meta.get("caption_height"),
                meta.get("box_height"),
                meta.get("height"),
                style.get("height"),
            ):
                try:
                    if cand is not None and float(cand) > 0:
                        height_px = float(cand)
                        break
                except (TypeError, ValueError):
                    continue
            text = str(clip.get("text") or "")
            lines = max(1, text.count("\n") + 1)
            if height_px <= 0:
                if font_size > 0:
                    height_px = round(font_size * 1.25 * lines, 1)
                else:
                    height_px = round(canvas_h * 0.08 * lines, 1)
            bands.append(
                {
                    "clip_id": str(clip.get("id") or ""),
                    "track_id": track_id,
                    "track_kind": chosen_kind,
                    "start_sec": round(max(0.0, start), 3),
                    "end_sec": round(max(start, end), 3),
                    "height_px": round(height_px, 1),
                    "font_size": round(font_size, 1) if font_size > 0 else 0.0,
                    "lines": lines,
                    "text": text[:200],
                }
            )
    if duration_sec > 0:
        bands = [b for b in bands if b["end_sec"] <= 0 or b["start_sec"] <= duration_sec + 0.05]
    windows = [
        {
            "clip_id": b["clip_id"],
            "start_sec": b["start_sec"],
            "end_sec": b["end_sec"],
            "height_px": b["height_px"],
        }
        for b in bands
    ]
    max_h = max((b["height_px"] for b in bands), default=0.0)
    return {
        "caption_bands": bands,
        "caption_windows": windows,
        "caption_height": round(float(max_h), 1),
        "caption_track_kind": chosen_kind if bands else "",
    }


def _probe_video(path: Path) -> dict[str, Any]:
    """用 ffprobe（图片用 PIL）读取真实宽高/时长。"""
    suffix = path.suffix.lower()
    if suffix in _IMAGE_EXTS:
        from PIL import Image

        with Image.open(path) as im:
            w, h = im.size
        return {
            "width": int(w),
            "height": int(h),
            "duration_sec": 0.0,
            "fps": 0.0,
            "codec": suffix.lstrip("."),
            "is_image": True,
            "probe_error": "",
        }
    ffprobe = _resolve_bin("ffprobe")
    try:
        proc = subprocess.run(
            [
                ffprobe,
                "-v",
                "error",
                "-print_format",
                "json",
                "-show_format",
                "-show_streams",
                str(path),
            ],
            capture_output=True,
            text=True,
            timeout=30,
        )
    except Exception as exc:  # noqa: BLE001
        return {
            "width": 0,
            "height": 0,
            "duration_sec": 0.0,
            "fps": 0.0,
            "codec": "",
            "is_image": False,
            "probe_error": f"ffprobe 调用失败: {exc}",
        }
    if proc.returncode != 0:
        err = (proc.stderr or "").strip().splitlines()
        return {
            "width": 0,
            "height": 0,
            "duration_sec": 0.0,
            "fps": 0.0,
            "codec": "",
            "is_image": False,
            "probe_error": "ffprobe 失败: " + (err[0] if err else f"exit {proc.returncode}"),
        }
    try:
        data = json.loads(proc.stdout or "{}")
    except (json.JSONDecodeError, ValueError) as exc:
        return {
            "width": 0,
            "height": 0,
            "duration_sec": 0.0,
            "fps": 0.0,
            "codec": "",
            "is_image": False,
            "probe_error": f"ffprobe JSON 解析失败: {exc}",
        }
    streams = data.get("streams") or []
    fmt = data.get("format") or {}
    video = next((s for s in streams if s.get("codec_type") == "video"), {})
    duration = 0.0
    for cand in (fmt.get("duration"), video.get("duration")):
        try:
            if cand is not None and float(cand) > 0:
                duration = float(cand)
                break
        except (TypeError, ValueError):
            continue
    fps = 0.0
    rate = str(video.get("avg_frame_rate") or video.get("r_frame_rate") or "")
    if "/" in rate:
        try:
            num, den = rate.split("/", 1)
            if float(den) > 0:
                fps = float(num) / float(den)
        except (ValueError, ZeroDivisionError):
            fps = 0.0
    return {
        "width": int(video.get("width") or 0),
        "height": int(video.get("height") or 0),
        "duration_sec": round(duration, 3),
        "fps": round(fps, 3),
        "codec": str(video.get("codec_name") or ""),
        "is_image": False,
        "probe_error": "",
    }


def _extract_single_frame(video_path: Path, time_sec: float, out_path: Path) -> tuple[bool, str]:
    ffmpeg = _resolve_bin("ffmpeg")
    attempts = [
        [
            ffmpeg,
            "-y",
            "-loglevel",
            "error",
            "-ss",
            f"{max(0.0, time_sec):.3f}",
            "-i",
            str(video_path),
            "-frames:v",
            "1",
            "-hide_banner",
            str(out_path),
        ],
        [
            ffmpeg,
            "-y",
            "-loglevel",
            "error",
            "-i",
            str(video_path),
            "-ss",
            f"{max(0.0, time_sec):.3f}",
            "-frames:v",
            "1",
            "-hide_banner",
            str(out_path),
        ],
    ]
    last_err = ""
    for cmd in attempts:
        try:
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
        except Exception as exc:  # noqa: BLE001
            last_err = f"ffmpeg 调用失败: {exc}"
            continue
        if proc.returncode == 0 and out_path.is_file() and out_path.stat().st_size > 0:
            return True, ""
        err_lines = (proc.stderr or "").strip().splitlines()
        last_err = err_lines[-1] if err_lines else f"ffmpeg exit {proc.returncode}"
    return False, last_err


def _analyze_frame_image(path: Path) -> dict[str, Any]:
    """真实像素分析：9 宫格归一化亮度矩阵 + 主色（忽略透明像素）。"""
    from PIL import Image

    with Image.open(path) as im:
        orig_w, orig_h = im.size
        rgba = im.convert("RGBA")
    if rgba.width > 192 or rgba.height > 192:
        rgba.thumbnail((192, 192), Image.Resampling.BILINEAR)
    sw, sh = max(1, rgba.width), max(1, rgba.height)
    pixels = list(rgba.getdata())
    total_px = max(1, len(pixels))
    opaque_px = [p for p in pixels if p[3] >= 16]
    opaque_ratio = round(len(opaque_px) / total_px, 4)
    if not opaque_px:
        zero_grid = [[0.0, 0.0, 0.0], [0.0, 0.0, 0.0], [0.0, 0.0, 0.0]]
        return {
            "width": int(orig_w),
            "height": int(orig_h),
            "luminance": 0.0,
            "luma_grid": zero_grid,
            "dominant_colors": [],
            "opaque_ratio": 0.0,
            "is_transparent": True,
        }

    luma_sum = 0.0
    alpha_sum = 0.0
    for r, g, b, a in opaque_px:
        w = a / 255.0
        luma_sum += ((0.2126 * r + 0.7152 * g + 0.0722 * b) / 255.0) * w
        alpha_sum += w
    luminance = round(luma_sum / max(1e-6, alpha_sum), 4)

    luma_grid: list[list[float]] = []
    for row in range(3):
        y0 = min(sh - 1, (row * sh) // 3)
        y1 = max(y0 + 1, min(sh, ((row + 1) * sh) // 3))
        row_vals: list[float] = []
        for col in range(3):
            x0 = min(sw - 1, (col * sw) // 3)
            x1 = max(x0 + 1, min(sw, ((col + 1) * sw) // 3))
            c_luma = 0.0
            c_weight = 0.0
            for yy in range(y0, y1):
                base_idx = yy * sw
                for xx in range(x0, x1):
                    r, g, b, a = pixels[base_idx + xx]
                    if a >= 16:
                        wt = a / 255.0
                        c_luma += ((0.2126 * r + 0.7152 * g + 0.0722 * b) / 255.0) * wt
                        c_weight += wt
            row_vals.append(round(c_luma / c_weight, 4) if c_weight > 1e-6 else 0.0)
        luma_grid.append(row_vals)

    buckets: dict[tuple[int, int, int], list[int]] = defaultdict(lambda: [0, 0, 0, 0])
    for r, g, b, _a in opaque_px:
        key = (r >> 4, g >> 4, b >> 4)
        acc = buckets[key]
        acc[0] += r
        acc[1] += g
        acc[2] += b
        acc[3] += 1
    ranked = sorted(buckets.values(), key=lambda acc: acc[3], reverse=True)
    chosen_rgb: list[tuple[int, int, int]] = []
    for r_sum, g_sum, b_sum, cnt in ranked:
        rgb = (round(r_sum / cnt), round(g_sum / cnt), round(b_sum / cnt))
        if all(
            abs(rgb[0] - cr) + abs(rgb[1] - cg) + abs(rgb[2] - cb) >= 24
            for cr, cg, cb in chosen_rgb
        ):
            chosen_rgb.append(rgb)
            if len(chosen_rgb) >= 5:
                break
    dominant_colors = [f"#{r:02x}{g:02x}{b:02x}" for r, g, b in chosen_rgb]
    return {
        "width": int(orig_w),
        "height": int(orig_h),
        "luminance": luminance,
        "luma_grid": luma_grid,
        "dominant_colors": dominant_colors,
        "opaque_ratio": opaque_ratio,
        "is_transparent": False,
    }


def _average_luma_grid(grids: list[list[list[float]]]) -> list[list[float]]:
    valid = [g for g in grids if isinstance(g, list) and len(g) == 3]
    if not valid:
        return [[0.0, 0.0, 0.0], [0.0, 0.0, 0.0], [0.0, 0.0, 0.0]]
    out: list[list[float]] = []
    for r in range(3):
        row: list[float] = []
        for c in range(3):
            vals = []
            for g in valid:
                try:
                    vals.append(float(g[r][c]))
                except (IndexError, TypeError, ValueError):
                    continue
            row.append(round(sum(vals) / len(vals), 4) if vals else 0.0)
        out.append(row)
    return out


def _merge_dominant_colors(color_lists: list[list[str]], limit: int = 5) -> list[str]:
    seen: list[str] = []
    for colors in color_lists:
        for c in colors or []:
            if isinstance(c, str) and c not in seen:
                seen.append(c)
            if len(seen) >= limit:
                return seen
    return seen


class FrameContextSampleTool(BaseTool):
    """只读帧上下文采样工具：抽首/中/尾帧并输出亮度矩阵、主色与字幕带。"""

    name = "frame_context_sample"
    capability = "frame_context_sample"
    permission_tier = "read"
    dry_run_capable = True
    agent_callable = True
    dependencies = ["ffmpeg", "ffprobe"]
    supported_agents: tuple[str, ...] = (
        "master",
        "animation",
        "edit",
        "quality",
        "scene",
    )
    description = (
        "对视频时间窗（或时间线）抽首/中/尾关键帧到隔离目录，输出帧路径、3x3 亮度矩阵、"
        "主色以及 CAPTION 轨字幕高度与时间窗；只读、不调用 LLM。"
    )

    async def execute(
        self,
        video_path: str = "",
        start_sec: float | None = None,
        end_sec: float | None = None,
        timeline: Any = None,
        timeline_path: str = "",
        workspace_root: str = "",
        out_dir: str = "",
        dry_run: bool = False,
        **_: Any,
    ) -> ToolExecResult:
        try:
            return await self._execute_impl(
                video_path=video_path,
                start_sec=start_sec,
                end_sec=end_sec,
                timeline=timeline,
                timeline_path=timeline_path,
                workspace_root=workspace_root,
                out_dir=out_dir,
                dry_run=bool(dry_run),
            )
        except Exception as exc:  # noqa: BLE001 — 工具永不把异常抛给调用方
            logger.warning("FrameContextSampleTool 异常: %s", exc)
            return ToolExecResult(
                status=ToolStatus.ERROR,
                tool_name=self.name,
                error=f"frame_context_sample 失败: {exc}",
                output={"success": False, "error": str(exc), "diagnostics": [str(exc)]},
            )

    async def _execute_impl(
        self,
        *,
        video_path: str,
        start_sec: float | None,
        end_sec: float | None,
        timeline: Any,
        timeline_path: str,
        workspace_root: str,
        out_dir: str,
        dry_run: bool,
    ) -> ToolExecResult:
        tl = _coerce_timeline(timeline, timeline_path)
        raw_video = str(video_path or "").strip()
        if not raw_video and tl is not None:
            raw_video = _video_from_timeline(tl)
        if not raw_video:
            return ToolExecResult(
                status=ToolStatus.ERROR,
                tool_name=self.name,
                error="缺少 video_path（或可解析视频源的时间线）",
                output={
                    "success": False,
                    "diagnostics": ["video_path 为空且 timeline 未包含可解析的视频片段"],
                },
            )

        vp = Path(raw_video)
        if not vp.is_absolute() and workspace_root:
            vp = (Path(workspace_root) / raw_video).resolve()
        if not vp.is_file():
            return ToolExecResult(
                status=ToolStatus.ERROR,
                tool_name=self.name,
                error=f"视频文件不存在: {vp}",
                output={
                    "success": False,
                    "video_path": str(vp),
                    "diagnostics": [f"视频文件不存在: {vp}"],
                },
            )

        probe = await asyncio.to_thread(_probe_video, vp)
        diagnostics: list[str] = []
        if probe.get("probe_error"):
            diagnostics.append(str(probe["probe_error"]))
        width = int(probe.get("width") or 0)
        height = int(probe.get("height") or 0)
        duration = float(probe.get("duration_sec") or 0.0)
        if tl is not None and duration <= 0:
            duration = _timeline_duration(tl)

        # 时间窗解析（视频用 [0, duration]，图片用 [0, 0]）
        is_image = bool(probe.get("is_image"))
        if is_image:
            duration = 0.0
        if duration <= 0 and not is_image:
            diagnostics.append("未能探测到正时长，按 0 秒处理")
        win_start = 0.0 if start_sec is None else float(start_sec)
        win_end = duration if end_sec is None else float(end_sec)
        if duration > 0:
            win_start = max(0.0, min(duration, win_start))
            win_end = max(win_start, min(duration, win_end))
        elif end_sec is None:
            win_end = max(0.0, win_start)
        if not is_image and win_end <= win_start:
            return ToolExecResult(
                status=ToolStatus.ERROR,
                tool_name=self.name,
                error=(
                    f"时间窗无效: start_sec={win_start:.3f} >= end_sec={win_end:.3f} "
                    f"(duration={duration:.3f})"
                ),
                output={
                    "success": False,
                    "video_path": str(vp),
                    "width": width,
                    "height": height,
                    "duration_sec": duration,
                    "start_sec": win_start,
                    "end_sec": win_end,
                    "diagnostics": diagnostics + ["时间窗需满足 end_sec > start_sec"],
                },
            )

        if is_image:
            sample_times = [0.0]
        else:
            last_t = win_end
            if duration > 0 and last_t >= duration - 0.005:
                last_t = max(win_start, duration - 0.05)
            mid_t = (win_start + win_end) / 2.0
            sample_times = [win_start, mid_t, max(win_start, last_t)]
            # 避免极短窗口重复时间戳（保留首/中/尾三个采样点，重复值仍真实）
            sample_times = [round(max(0.0, t), 3) for t in sample_times]

        cap_info = _extract_caption_bands(tl, duration)
        caption_at_times = []
        for t in sample_times:
            active = [
                b
                for b in cap_info["caption_bands"]
                if b["start_sec"] <= t + 0.05 and b["end_sec"] >= t - 0.05
            ]
            caption_at_times.append(
                {
                    "time_sec": t,
                    "active_height_px": max((b["height_px"] for b in active), default=0.0),
                    "active_clip_ids": [b["clip_id"] for b in active],
                }
            )

        base_output: dict[str, Any] = {
            "success": True,
            "dry_run": dry_run,
            "video_path": str(vp),
            "width": width,
            "height": height,
            "duration_sec": round(duration, 3),
            "fps": probe.get("fps", 0.0),
            "start_sec": round(win_start, 3),
            "end_sec": round(win_end, 3),
            "times": sample_times,
            "caption_bands": cap_info["caption_bands"],
            "caption_windows": cap_info["caption_windows"],
            "caption_height": cap_info["caption_height"],
            "caption_track_kind": cap_info["caption_track_kind"],
            "caption_at_times": caption_at_times,
        }

        if dry_run:
            base_output.update(
                {
                    "frames": [],
                    "frame_paths": [],
                    "luma_grid": [],
                    "dominant_colors": [],
                    "luminance": 0.0,
                    "frames_detail": [],
                    "diagnostics": diagnostics + ["dry_run: 未执行抽帧/落盘"],
                }
            )
            return ToolExecResult(
                status=ToolStatus.SUCCESS,
                tool_name=self.name,
                output=base_output,
            )

        if is_image:
            out_root = (
                Path(out_dir)
                if out_dir
                else Path(tempfile.mkdtemp(prefix="cw_frame_ctx_"))
            )
            out_root.mkdir(parents=True, exist_ok=True)
            frames = [vp]
            frame_times = [0.0]
        else:
            out_root = (
                Path(out_dir)
                if out_dir
                else Path(tempfile.mkdtemp(prefix="cw_frame_ctx_"))
            )
            frame_dir = out_root / "frames"
            frame_dir.mkdir(parents=True, exist_ok=True)
            frames = []
            frame_times = []
            for idx, t in enumerate(sample_times):
                target = frame_dir / f"frame_{idx:02d}_{int(round(t * 1000)):06d}ms.png"
                ok, err = await asyncio.to_thread(_extract_single_frame, vp, t, target)
                if ok:
                    frames.append(target)
                    frame_times.append(float(t))
                else:
                    diagnostics.append(f"抽帧失败 t={t:.3f}s: {err}")

            if not frames:
                return ToolExecResult(
                    status=ToolStatus.ERROR,
                    tool_name=self.name,
                    error="关键帧抽取全部失败：" + "; ".join(diagnostics[-3:]),
                    output={
                        **base_output,
                        "success": False,
                        "frames": [],
                        "frame_paths": [],
                        "luma_grid": [],
                        "dominant_colors": [],
                        "diagnostics": diagnostics,
                    },
                )

        details: list[dict[str, Any]] = []
        for idx, fp in enumerate(frames):
            try:
                info = await asyncio.to_thread(_analyze_frame_image, fp)
            except Exception as exc:  # noqa: BLE001
                diagnostics.append(f"帧分析失败 {fp.name}: {exc}")
                continue
            details.append(
                {
                    "path": str(fp),
                    "time_sec": frame_times[idx] if idx < len(frame_times) else 0.0,
                    "width": info["width"],
                    "height": info["height"],
                    "luminance": info["luminance"],
                    "luma_grid": info["luma_grid"],
                    "dominant_colors": info["dominant_colors"],
                    "opaque_ratio": info["opaque_ratio"],
                    "is_transparent": info["is_transparent"],
                }
            )
        if not details:
            return ToolExecResult(
                status=ToolStatus.ERROR,
                tool_name=self.name,
                error="关键帧均已抽取但像素分析失败：" + "; ".join(diagnostics[-3:]),
                output={
                    **base_output,
                    "success": False,
                    "frames": [str(f) for f in frames],
                    "frame_paths": [str(f) for f in frames],
                    "luma_grid": [],
                    "dominant_colors": [],
                    "diagnostics": diagnostics,
                },
            )

        luma_grid = _average_luma_grid([d["luma_grid"] for d in details])
        dominant_colors = _merge_dominant_colors([d["dominant_colors"] for d in details])
        mean_lum = round(
            sum(float(d["luminance"]) for d in details) / max(1, len(details)), 4
        )
        base_output.update(
            {
                "frames": [str(d["path"]) for d in details],
                "frame_paths": [str(d["path"]) for d in details],
                "luma_grid": luma_grid,
                "dominant_colors": dominant_colors,
                "luminance": mean_lum,
                "frames_detail": details,
                "out_dir": str(out_root),
                "diagnostics": diagnostics,
            }
        )
        return ToolExecResult(
            status=ToolStatus.SUCCESS,
            tool_name=self.name,
            output=base_output,
        )


__all__ = ["FrameContextSampleTool"]

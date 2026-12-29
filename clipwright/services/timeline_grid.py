"""视频时间轴网格（Timeline Contact-Sheet Grid）生成引擎（M1-01）。

核心职责：
1. 纯本地确定性探测视频元信息（含 VFR 与 90°/270° 旋转元数据自动校正）；
2. 支持固定间隔与自适应可读刻度步长，自动分页并输出精确的整数 ticks 清单；
3. 受控并发 FFmpeg 管道抽帧 + Pillow 接触表拼图（2px 格线、页眉条、高对比度深底白字
   `#NN` 格号与 `MM:SS.d` 时间戳胶囊、亮度均值与黑场判定）；
4. 内容寻址磁盘 LRU 缓存（工作区 `cache/timeline_grids/`）；
5. `frames_mode`：把多张本地图或受 `MaterialScopePolicy` + SSRF 门控的远端预览帧
   （如 Pexels `video_pictures[]`）直接拼合为带编号的对比接触表，实现免下载初筛。
"""

from __future__ import annotations

import asyncio
import hashlib
import io
import json
import math
import os
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Any, Sequence

import httpx
from PIL import Image, ImageDraw, ImageFont, ImageOps, ImageStat

from clipwright import net
from clipwright.config import logger, settings
from clipwright.schema.edit_material import MaterialScopePolicy
from clipwright.schema.timeline_grid import (
    GridCell,
    GridPage,
    TimelineGridManifest,
)
from clipwright.services.web_assets import host_allowed, is_public_url
from clipwright.utils.timebase import seconds_to_ticks


def _resolve_bin(kind: str) -> str:
    """延迟解析 ffmpeg/ffprobe，避免 services ↔ tool 包初始化循环导入。"""
    try:
        from clipwright.tool.video import resolve_ffmpeg, resolve_ffprobe

        return resolve_ffmpeg() if kind == "ffmpeg" else resolve_ffprobe()
    except Exception:  # noqa: BLE001
        return kind

_STYLE_VERSION = "v1"
_NICE_STEPS: tuple[float, ...] = (
    0.25, 0.5, 1.0, 2.0, 3.0, 5.0, 10.0, 15.0, 20.0, 30.0, 45.0, 60.0, 120.0, 300.0,
)
_GUTTER_PX = 2
_HEADER_PX = 34
_BG_COLOR = (20, 20, 24, 255)
_HEADER_BG = (14, 15, 20, 255)
_PILL_BG = (12, 12, 16, 218)
_TEXT_WHITE = (255, 255, 255, 255)
_TEXT_MUTED = (210, 214, 224, 255)
_BLACK_LUMA_THRESHOLD = 0.04
_MAX_REMOTE_FRAME_BYTES = 5 * 1024 * 1024


def format_timecode(sec: float) -> str:
    """将秒格式化为可读时间码：`MM:SS.d`（<1h）或 `HH:MM:SS`（>=1h）。"""
    val = max(0.0, float(sec or 0.0))
    if val >= 3600.0:
        total = int(round(val))
        h, rem = divmod(total, 3600)
        m, s = divmod(rem, 60)
        return f"{h:02d}:{m:02d}:{s:02d}"
    tenths = int(round(val * 10))
    total_sec, frac = divmod(tenths, 10)
    m, s = divmod(total_sec, 60)
    return f"{m:02d}:{s:02d}.{frac}"


def _parse_fps(raw: Any) -> float:
    text = str(raw or "").strip()
    if not text or text in ("0/0", "N/A"):
        return 0.0
    if "/" in text:
        num, _, den = text.partition("/")
        try:
            d = float(den)
            return round(float(num) / d, 3) if d > 0 else 0.0
        except (TypeError, ValueError):
            return 0.0
    try:
        return round(float(text), 3)
    except (TypeError, ValueError):
        return 0.0


def _extract_rotation_deg(stream: dict[str, Any]) -> int:
    """提取视频流旋转角度（兼容 tags.rotate 与 Display Matrix side_data）。"""
    tags = stream.get("tags") if isinstance(stream.get("tags"), dict) else {}
    raw = tags.get("rotate")
    if raw is not None:
        try:
            return int(round(float(raw))) % 360
        except (TypeError, ValueError):
            pass
    for sd in stream.get("side_data_list") or []:
        if not isinstance(sd, dict):
            continue
        if "rotation" in sd:
            try:
                return int(round(float(sd["rotation"]))) % 360
            except (TypeError, ValueError):
                continue
    return 0


def probe_video_meta(video_path: str | Path) -> dict[str, Any]:
    """使用 ffprobe 探测视频时长、显示宽高（自动应用旋转元数据）、FPS 与旋转角。"""
    vp = Path(video_path)
    if not vp.is_file():
        raise FileNotFoundError(f"视频文件不存在: {vp}")

    cmd = [
        _resolve_bin("ffprobe"),
        "-v", "quiet",
        "-print_format", "json",
        "-show_format",
        "-show_streams",
        str(vp),
    ]
    proc = subprocess.run(
        cmd, capture_output=True, text=True, timeout=20, check=False,
    )
    if proc.returncode != 0:
        err = (proc.stderr or "").strip()[:240]
        raise RuntimeError(f"ffprobe 探测失败: {err or f'exit={proc.returncode}'}")

    try:
        data = json.loads(proc.stdout or "{}")
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"ffprobe 输出解析失败: {exc}") from exc

    vstream: dict[str, Any] = {}
    for st in data.get("streams") or []:
        if isinstance(st, dict) and st.get("codec_type") == "video":
            vstream = st
            break
    if not vstream:
        raise RuntimeError(f"未找到视频流: {vp}")

    fmt = data.get("format") if isinstance(data.get("format"), dict) else {}
    duration = 0.0
    for cand in (fmt.get("duration"), vstream.get("duration")):
        try:
            val = float(cand)
            if val > 0:
                duration = val
                break
        except (TypeError, ValueError):
            continue

    coded_w = int(vstream.get("width") or 0)
    coded_h = int(vstream.get("height") or 0)
    rotation_deg = _extract_rotation_deg(vstream)
    if abs(rotation_deg) % 180 == 90 and coded_w > 0 and coded_h > 0:
        display_w, display_h = coded_h, coded_w
    else:
        display_w, display_h = coded_w, coded_h

    fps = _parse_fps(vstream.get("avg_frame_rate")) or _parse_fps(
        vstream.get("r_frame_rate")
    )
    st_stat = vp.stat()
    mtime_ns = getattr(st_stat, "st_mtime_ns", int(st_stat.st_mtime * 1e9))
    digest = hashlib.sha256(
        f"{vp.resolve()}|{st_stat.st_size}|{mtime_ns}".encode("utf-8")
    ).hexdigest()[:16]

    return {
        "duration_sec": round(duration, 4),
        "width": display_w,
        "height": display_h,
        "coded_width": coded_w,
        "coded_height": coded_h,
        "fps": fps,
        "rotation_deg": rotation_deg,
        "content_digest": digest,
        "file_size": st_stat.st_size,
        "mtime_ns": mtime_ns,
    }


def _pick_adaptive_step(span_sec: float, capacity: int) -> float:
    """将区间长度与目标格数映射到易读时间刻度。"""
    if span_sec <= 0 or capacity <= 1:
        return max(0.1, round(span_sec, 3) or 1.0)
    raw = span_sec / max(1, capacity - 1)
    for step in _NICE_STEPS:
        if step >= raw and (int(math.floor(span_sec / step)) + 1) <= capacity:
            return step
    # 超出预设最大刻度或极端比例时，直接按精确等分步长兜底
    return round(max(0.1, raw), 3)


def compute_sample_plan(
    *,
    duration_sec: float,
    start_sec: float = 0.0,
    end_sec: float | None = None,
    interval_sec: float | None = None,
    target_frames: int = 16,
    cols: int = 4,
    rows: int = 4,
    max_pages: int = 4,
    page: int | None = None,
) -> dict[str, Any]:
    """纯确定性计算采样时间点列表与分页布局（供 dry_run 与实际生成共享）。"""
    dur = max(0.0, float(duration_sec or 0.0))
    c = max(1, min(8, int(cols or 4)))
    r = max(1, min(8, int(rows or 4)))
    mp = max(1, min(8, int(max_pages or 4)))
    per_page = c * r

    s0 = max(0.0, float(start_sec or 0.0))
    s1 = dur if (end_sec is None or float(end_sec) <= 0) else min(dur, float(end_sec))
    if dur > 0 and s0 >= dur:
        s0 = max(0.0, dur - 0.1)
    if s1 <= s0:
        s1 = dur if dur > s0 else s0

    span = max(0.0, s1 - s0)
    safe_eof = max(0.0, dur - 0.05) if dur > 0.1 else max(0.0, dur * 0.5)

    if interval_sec is not None and float(interval_sec) > 0:
        step = max(0.1, float(interval_sec))
        # 显式步长下生成覆盖整个区间的完整时间点序列（总页数可能大于 max_pages）
        max_total_cap = per_page * 64
        times: list[float] = []
        idx = 0
        while idx < max_total_cap:
            t = s0 + idx * step
            if idx > 0 and t > s1 + 1e-6:
                break
            clamped = round(min(t, safe_eof), 4)
            if not times or abs(clamped - times[-1]) >= 1e-3:
                times.append(clamped)
            if t >= s1 - 1e-6 or span <= 1e-6:
                break
            idx += 1
    else:
        tf = max(1, min(64, int(target_frames or 16)))
        cap = min(tf, per_page * mp)
        if span <= 1e-6 or cap == 1:
            step = max(0.1, round(span, 3) or 1.0)
            times = [round(min(s0, safe_eof), 4)]
        else:
            step = _pick_adaptive_step(span, cap)
            times = []
            idx = 0
            while idx < cap:
                t = s0 + idx * step
                if idx > 0 and t > s1 + 1e-6:
                    break
                clamped = round(min(t, safe_eof), 4)
                if not times or abs(clamped - times[-1]) >= 1e-3:
                    times.append(clamped)
                if t >= s1 - 1e-6:
                    break
                idx += 1
            if not times:
                times = [round(min(s0, safe_eof), 4)]

    total_cells = len(times)
    total_pages = max(1, math.ceil(total_cells / per_page))

    if page is not None and int(page) >= 1:
        p_req = min(int(page), total_pages)
        returned_pages = [p_req]
        truncated = p_req < total_pages
        next_page = p_req + 1 if truncated else None
    else:
        limit_pages = min(total_pages, mp)
        returned_pages = list(range(1, limit_pages + 1))
        truncated = total_pages > limit_pages
        next_page = (limit_pages + 1) if truncated else None

    return {
        "start_sec": round(s0, 4),
        "end_sec": round(s1, 4),
        "interval_sec": round(step, 4),
        "cols": c,
        "rows": r,
        "per_page": per_page,
        "times": times,
        "total_cells": total_cells,
        "total_pages": total_pages,
        "returned_pages": returned_pages,
        "truncated": truncated,
        "next_page": next_page,
    }


def _load_font(size: int) -> ImageFont.ImageFont:
    candidates = [
        "C:/Windows/Fonts/consola.ttf",
        "C:/Windows/Fonts/arial.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSansMono.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    ]
    for path in candidates:
        if Path(path).is_file():
            try:
                return ImageFont.truetype(path, size=size)
            except OSError:
                continue
    return ImageFont.load_default()


def _cell_height_for(width: int, height: int, cell_width: int) -> int:
    if width > 0 and height > 0:
        ratio = height / width
        # 限制极端长宽比，避免超细长或超高格破坏阅读性
        ratio = max(0.35, min(2.0, ratio))
        h = int(round(cell_width * ratio))
        return max(96, min(640, (h // 2) * 2))
    return max(96, int(round(cell_width * 9 / 16)))


async def _extract_frame_png(
    video_path: Path,
    timestamp_sec: float,
    cell_w: int,
    cell_h: int,
) -> tuple[bytes | None, str]:
    """用 FFmpeg 管道抽单帧并等比 letterbox 到 (cell_w, cell_h)。"""
    vf = (
        f"scale={cell_w}:{cell_h}:force_original_aspect_ratio=decrease,"
        f"pad={cell_w}:{cell_h}:(ow-iw)/2:(oh-ih)/2:color=0x141418"
    )
    ffmpeg = _resolve_bin("ffmpeg")

    async def _run(fast_seek: bool) -> tuple[bytes | None, str]:
        if fast_seek:
            args = [
                ffmpeg, "-hide_banner", "-loglevel", "error",
                "-ss", f"{timestamp_sec:.4f}",
                "-i", str(video_path),
                "-frames:v", "1",
                "-vf", vf,
                "-f", "image2pipe", "-vcodec", "png", "pipe:1",
            ]
        else:
            args = [
                ffmpeg, "-hide_banner", "-loglevel", "error",
                "-i", str(video_path),
                "-ss", f"{timestamp_sec:.4f}",
                "-frames:v", "1",
                "-vf", vf,
                "-f", "image2pipe", "-vcodec", "png", "pipe:1",
            ]
        proc = await asyncio.create_subprocess_exec(
            *args,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        try:
            stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=15.0)
        except asyncio.TimeoutError:
            proc.kill()
            await proc.communicate()
            return None, "timeout"
        if proc.returncode != 0 or not stdout:
            return None, (stderr.decode(errors="replace").strip() or f"exit={proc.returncode}")[:180]
        return stdout, ""

    data, err = await _run(fast_seek=True)
    if data:
        return data, ""
    data, err2 = await _run(fast_seek=False)
    return data, err2 or err


def _compute_luma(img: Image.Image) -> float:
    gray = img.convert("L")
    stat = ImageStat.Stat(gray)
    mean_val = float(stat.mean[0]) if stat.mean else 0.0
    return round(max(0.0, min(1.0, mean_val / 255.0)), 4)


def _draw_pill(
    draw: ImageDraw.ImageDraw,
    *,
    x: int,
    y: int,
    text: str,
    font: ImageFont.ImageFont,
    max_h: int,
    align_right: bool = False,
) -> None:
    if not text:
        return
    bbox = draw.textbbox((0, 0), text, font=font)
    tw = max(1, bbox[2] - bbox[0])
    th = max(1, bbox[3] - bbox[1])
    pad_x, pad_y = 5, 2
    pw = tw + pad_x * 2
    ph = min(max_h, th + pad_y * 2)
    px = (x - pw) if align_right else x
    py = y
    draw.rectangle([px, py, px + pw, py + ph], fill=_PILL_BG)
    draw.text((px + pad_x, py + max(0, (ph - th) // 2) - bbox[1]), text, fill=_TEXT_WHITE, font=font)


def _compose_page_image(
    *,
    cell_images: list[tuple[GridCell, Image.Image | None]],
    cols: int,
    rows: int,
    cell_w: int,
    cell_h: int,
    header_text: str,
    show_header: bool,
    show_cell_index: bool,
    show_timestamps: bool,
) -> tuple[Image.Image, list[GridCell]]:
    """将单页单元格合成带页眉和高对比度时间/格号胶囊的接触表。"""
    header_h = _HEADER_PX if show_header else 0
    canvas_w = cols * cell_w + (cols + 1) * _GUTTER_PX
    canvas_h = header_h + rows * cell_h + (rows + 1) * _GUTTER_PX

    canvas = Image.new("RGBA", (canvas_w, canvas_h), _BG_COLOR)
    draw = ImageDraw.Draw(canvas, "RGBA")

    font_size = max(11, min(16, int(cell_h * 0.085)))
    font = _load_font(font_size)
    header_font = _load_font(14)

    if show_header:
        draw.rectangle([0, 0, canvas_w, header_h], fill=_HEADER_BG)
        draw.text((10, 9), header_text[:120], fill=_TEXT_MUTED, font=header_font)

    max_pill_h = max(16, int(cell_h * 0.18))
    updated_cells: list[GridCell] = []

    for cell, img in cell_images:
        x = _GUTTER_PX + cell.col * (cell_w + _GUTTER_PX)
        y = header_h + _GUTTER_PX + cell.row * (cell_h + _GUTTER_PX)

        if img is not None:
            tile = img.convert("RGBA")
            if tile.size != (cell_w, cell_h):
                tile = ImageOps.pad(tile, (cell_w, cell_h), color=_BG_COLOR)
            luma = _compute_luma(tile)
            cell.luma_mean = luma
            cell.is_black_frame = luma < _BLACK_LUMA_THRESHOLD
            canvas.paste(tile, (x, y))
        else:
            cell.decode_error = True
            draw.rectangle([x, y, x + cell_w, y + cell_h], fill=(34, 24, 28, 255))
            draw.text((x + 10, y + cell_h // 2 - 7), "DECODE ERR", fill=(255, 140, 140, 255), font=font)

        if show_cell_index:
            idx_tag = cell.label if cell.label else f"#{cell.cell_index:02d}"
            _draw_pill(draw, x=x + 4, y=y + 4, text=idx_tag, font=font, max_h=max_pill_h)

        if show_timestamps and cell.timecode:
            _draw_pill(
                draw,
                x=x + cell_w - 4,
                y=y + 4,
                text=cell.timecode,
                font=font,
                max_h=max_pill_h,
                align_right=True,
            )

        cell.bbox_norm = [
            round(x / canvas_w, 4),
            round(y / canvas_h, 4),
            round(cell_w / canvas_w, 4),
            round(cell_h / canvas_h, 4),
        ]
        updated_cells.append(cell)

    return canvas.convert("RGB"), updated_cells


def _resolve_cache_root(workspace_root: str | Path | None) -> Path:
    if workspace_root:
        root = Path(workspace_root) / "cache" / "timeline_grids"
    else:
        root = Path(tempfile.gettempdir()) / "clipwright_timeline_grids"
    root.mkdir(parents=True, exist_ok=True)
    return root


def _enforce_cache_lru(cache_root: Path, max_mb: int) -> None:
    """按子目录最旧 mtime 清理超出预算的缓存目录。"""
    limit_bytes = max(16, int(max_mb or 256)) * 1024 * 1024
    if not cache_root.is_dir():
        return
    entries: list[tuple[float, int, Path]] = []
    total = 0
    for child in cache_root.iterdir():
        if not child.is_dir():
            continue
        size = 0
        mtime = child.stat().st_mtime
        for f in child.rglob("*"):
            if f.is_file():
                try:
                    st = f.stat()
                    size += st.st_size
                    mtime = max(mtime, st.st_mtime)
                except OSError:
                    continue
        total += size
        entries.append((mtime, size, child))

    if total <= limit_bytes:
        return
    entries.sort(key=lambda x: x[0])
    for _, size, path in entries:
        if total <= limit_bytes:
            break
        try:
            shutil.rmtree(path, ignore_errors=True)
            total -= size
        except OSError:
            continue


def _make_cache_key(payload: dict[str, Any]) -> str:
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:20]


async def generate_video_timeline_grid(
    video_path: str | Path,
    *,
    asset_id: str = "",
    start_sec: float = 0.0,
    end_sec: float | None = None,
    interval_sec: float | None = None,
    target_frames: int = 16,
    cols: int | None = None,
    rows: int | None = None,
    max_pages: int = 4,
    page: int | None = None,
    cell_width: int = 320,
    image_format: str = "jpeg",
    show_timestamps: bool = True,
    show_cell_index: bool = True,
    show_header: bool = True,
    dry_run: bool = False,
    workspace_root: str | Path | None = None,
    cache_max_mb: int | None = None,
) -> TimelineGridManifest:
    """生成视频时间轴网格图片与结构化清单（纯本地、确定性、可缓存）。"""
    vp = Path(video_path).resolve()
    meta = await asyncio.to_thread(probe_video_meta, vp)

    eff_cols = max(1, min(8, int(cols or getattr(settings, "timeline_grid_default_cols", 4) or 4)))
    eff_rows = max(1, min(8, int(rows or getattr(settings, "timeline_grid_default_rows", 4) or 4)))
    eff_cw = max(160, min(640, int(cell_width or 320)))
    eff_ch = _cell_height_for(meta["width"], meta["height"], eff_cw)
    fmt = "png" if str(image_format or "jpeg").strip().lower() == "png" else "jpeg"
    ext = "png" if fmt == "png" else "jpg"

    plan = compute_sample_plan(
        duration_sec=meta["duration_sec"],
        start_sec=start_sec,
        end_sec=end_sec,
        interval_sec=interval_sec,
        target_frames=target_frames,
        cols=eff_cols,
        rows=eff_rows,
        max_pages=max_pages,
        page=page,
    )

    per_page = plan["per_page"]
    times: list[float] = plan["times"]
    returned_pages: list[int] = plan["returned_pages"]

    cache_key = _make_cache_key({
        "style": _STYLE_VERSION,
        "digest": meta["content_digest"],
        "start_ticks": seconds_to_ticks(plan["start_sec"]),
        "end_ticks": seconds_to_ticks(plan["end_sec"]),
        "interval_sec": plan["interval_sec"],
        "cols": eff_cols,
        "rows": eff_rows,
        "cw": eff_cw,
        "ch": eff_ch,
        "fmt": fmt,
        "pages": returned_pages,
        "ts": bool(show_timestamps),
        "idx": bool(show_cell_index),
        "hdr": bool(show_header),
    })

    if dry_run:
        dry_cells: list[GridCell] = []
        dry_pages: list[GridPage] = []
        for pno in returned_pages:
            lo = (pno - 1) * per_page
            hi = min(len(times), lo + per_page)
            page_times = times[lo:hi]
            if not page_times:
                continue
            dry_pages.append(GridPage(
                page_index=pno,
                image_path="",
                image_width=eff_cols * eff_cw + (eff_cols + 1) * _GUTTER_PX,
                image_height=(_HEADER_PX if show_header else 0) + eff_rows * eff_ch + (eff_rows + 1) * _GUTTER_PX,
                start_sec=page_times[0],
                end_sec=page_times[-1],
                cell_start=lo + 1,
                cell_end=hi,
            ))
            for offset, t in enumerate(page_times):
                dry_cells.append(GridCell(
                    cell_index=lo + offset + 1,
                    page_index=pno,
                    row=offset // eff_cols,
                    col=offset % eff_cols,
                    timestamp_sec=t,
                    timestamp_ticks=seconds_to_ticks(t),
                    timecode=format_timecode(t),
                ))
        return TimelineGridManifest(
            mode="video",
            source_path=str(vp),
            asset_id=asset_id,
            content_digest=meta["content_digest"],
            duration_sec=meta["duration_sec"],
            duration_ticks=seconds_to_ticks(meta["duration_sec"]),
            width=meta["width"],
            height=meta["height"],
            fps=meta["fps"],
            rotation_deg=meta["rotation_deg"],
            start_sec=plan["start_sec"],
            end_sec=plan["end_sec"],
            interval_sec=plan["interval_sec"],
            cols=eff_cols,
            rows=eff_rows,
            cell_width=eff_cw,
            cell_height=eff_ch,
            total_cells=plan["total_cells"],
            total_pages=plan["total_pages"],
            returned_pages=returned_pages,
            truncated=plan["truncated"],
            next_page=plan["next_page"],
            dry_run=True,
            cached=False,
            cache_key=cache_key,
            pages=dry_pages,
            cells=dry_cells,
            diagnostics=["dry_run: 仅计算采样计划，未执行抽帧落盘"],
        )

    cache_root = _resolve_cache_root(workspace_root)
    entry_dir = cache_root / cache_key
    manifest_file = entry_dir / "manifest.json"
    if manifest_file.is_file():
        try:
            cached_data = json.loads(manifest_file.read_text(encoding="utf-8"))
            cached_manifest = TimelineGridManifest.model_validate(cached_data)
            if cached_manifest.pages and all(Path(p.image_path).is_file() for p in cached_manifest.pages):
                cached_manifest.cached = True
                cached_manifest.manifest_path = str(manifest_file)
                os.utime(manifest_file, None)
                return cached_manifest
        except Exception:  # noqa: BLE001 — 缓存损坏自动重建
            pass

    max_mb = int(cache_max_mb if cache_max_mb is not None else getattr(settings, "timeline_grid_cache_max_mb", 256))
    await asyncio.to_thread(_enforce_cache_lru, cache_root, max_mb)
    entry_dir.mkdir(parents=True, exist_ok=True)

    diagnostics: list[str] = []
    sem = asyncio.Semaphore(4)

    async def _grab(idx_global: int, ts: float) -> tuple[int, Image.Image | None, str]:
        async with sem:
            raw, err = await _extract_frame_png(vp, ts, eff_cw, eff_ch)
            if not raw:
                return idx_global, None, err
            try:
                im = Image.open(io.BytesIO(raw))
                im.load()
                return idx_global, im, ""
            except Exception as exc:  # noqa: BLE001
                return idx_global, None, str(exc)[:120]

    # 仅抽取 returned_pages 中的帧
    needed_indices: list[tuple[int, float]] = []
    for pno in returned_pages:
        lo = (pno - 1) * per_page
        hi = min(len(times), lo + per_page)
        for i in range(lo, hi):
            needed_indices.append((i, times[i]))

    extracted = await asyncio.gather(*(_grab(i, t) for i, t in needed_indices))
    frame_map: dict[int, Image.Image | None] = {}
    for i, im, err in extracted:
        frame_map[i] = im
        if err:
            diagnostics.append(f"cell #{i + 1:02d} (t={times[i]:.2f}s) 抽帧失败: {err}")

    out_pages: list[GridPage] = []
    out_cells: list[GridCell] = []

    for pno in returned_pages:
        lo = (pno - 1) * per_page
        hi = min(len(times), lo + per_page)
        page_times = times[lo:hi]
        if not page_times:
            continue

        page_pairs: list[tuple[GridCell, Image.Image | None]] = []
        for offset, t in enumerate(page_times):
            g_idx = lo + offset
            cell = GridCell(
                cell_index=g_idx + 1,
                page_index=pno,
                row=offset // eff_cols,
                col=offset % eff_cols,
                timestamp_sec=t,
                timestamp_ticks=seconds_to_ticks(t),
                timecode=format_timecode(t),
            )
            page_pairs.append((cell, frame_map.get(g_idx)))

        header = (
            f"{vp.name} | {meta['width']}x{meta['height']} | "
            f"Dur {format_timecode(meta['duration_sec'])} | "
            f"Step {plan['interval_sec']:.2f}s | "
            f"[{format_timecode(page_times[0])} - {format_timecode(page_times[-1])}] | "
            f"Page {pno}/{plan['total_pages']}"
        )

        page_img, finalized_cells = await asyncio.to_thread(
            _compose_page_image,
            cell_images=page_pairs,
            cols=eff_cols,
            rows=eff_rows,
            cell_w=eff_cw,
            cell_h=eff_ch,
            header_text=header,
            show_header=show_header,
            show_cell_index=show_cell_index,
            show_timestamps=show_timestamps,
        )

        img_path = entry_dir / f"page_{pno:02d}.{ext}"
        if fmt == "png":
            await asyncio.to_thread(page_img.save, img_path, format="PNG", optimize=True)
        else:
            await asyncio.to_thread(page_img.save, img_path, format="JPEG", quality=85, optimize=True)

        out_pages.append(GridPage(
            page_index=pno,
            image_path=str(img_path),
            image_width=page_img.width,
            image_height=page_img.height,
            start_sec=page_times[0],
            end_sec=page_times[-1],
            cell_start=lo + 1,
            cell_end=hi,
        ))
        out_cells.extend(finalized_cells)

    manifest = TimelineGridManifest(
        mode="video",
        source_path=str(vp),
        asset_id=asset_id,
        content_digest=meta["content_digest"],
        duration_sec=meta["duration_sec"],
        duration_ticks=seconds_to_ticks(meta["duration_sec"]),
        width=meta["width"],
        height=meta["height"],
        fps=meta["fps"],
        rotation_deg=meta["rotation_deg"],
        start_sec=plan["start_sec"],
        end_sec=plan["end_sec"],
        interval_sec=plan["interval_sec"],
        cols=eff_cols,
        rows=eff_rows,
        cell_width=eff_cw,
        cell_height=eff_ch,
        total_cells=plan["total_cells"],
        total_pages=plan["total_pages"],
        returned_pages=returned_pages,
        truncated=plan["truncated"],
        next_page=plan["next_page"],
        dry_run=False,
        cached=False,
        cache_key=cache_key,
        manifest_path=str(manifest_file),
        pages=out_pages,
        cells=out_cells,
        diagnostics=diagnostics,
    )
    manifest_file.write_text(
        manifest.model_dump_json(indent=2), encoding="utf-8",
    )
    return manifest


async def _fetch_remote_frame(
    client: httpx.AsyncClient, url: str
) -> tuple[Image.Image | None, str]:
    if not is_public_url(url):
        return None, f"SSRF 拒绝非公网地址: {url}"
    allowed, reason = host_allowed(url)
    if not allowed:
        return None, f"域名治理拒绝: {reason}"
    try:
        resp = await client.get(url, timeout=12.0, follow_redirects=True)
        resp.raise_for_status()
        if len(resp.content) > _MAX_REMOTE_FRAME_BYTES:
            return None, f"预览图超过 5MB 上限 ({len(resp.content)}B)"
        im = Image.open(io.BytesIO(resp.content))
        im.load()
        return im, ""
    except Exception as exc:  # noqa: BLE001
        return None, f"{type(exc).__name__}: {str(exc)[:100]}"


async def generate_frames_contact_sheet(
    frames: Sequence[dict[str, Any]],
    *,
    title: str = "frames_preview",
    cols: int = 4,
    rows: int = 4,
    max_pages: int = 2,
    cell_width: int = 320,
    cell_height: int = 180,
    image_format: str = "jpeg",
    policy: MaterialScopePolicy | None = None,
    workspace_root: str | Path | None = None,
    http_client: httpx.AsyncClient | None = None,
) -> TimelineGridManifest:
    """`frames_mode`：将有序本地图或 Web 候选预览帧拼合成带编号的对比接触表。

    安全红线：当任何帧项使用 http/https 远程 URL 时，若 ``policy.allow_external_sources``
    为 False（如 ``local_only=True`` 或 ``project_only=True``），立即抛出 PermissionError 拒止。
    """
    items = [dict(f) for f in (frames or []) if isinstance(f, dict)]
    if not items:
        raise ValueError("frames 列表不能为空")

    eff_policy = policy or MaterialScopePolicy()
    has_remote = any(
        str(it.get("path_or_url") or it.get("url") or "").strip().lower().startswith(("http://", "https://"))
        for it in items
    )
    if has_remote and not eff_policy.allow_external_sources:
        raise PermissionError(
            "当前策略禁止外部网络访问（local_only/project_only），已阻断远程预览帧拼图"
        )

    eff_cols = max(1, min(8, int(cols or 4)))
    eff_rows = max(1, min(8, int(rows or 4)))
    eff_cw = max(160, min(640, int(cell_width or 320)))
    eff_ch = max(96, min(640, int(cell_height or 180)))
    mp = max(1, min(8, int(max_pages or 2)))
    per_page = eff_cols * eff_rows

    total_cells = len(items)
    total_pages = max(1, math.ceil(total_cells / per_page))
    limit_pages = min(total_pages, mp)
    returned_pages = list(range(1, limit_pages + 1))
    truncated = total_pages > limit_pages
    next_page = (limit_pages + 1) if truncated else None

    fmt = "png" if str(image_format or "jpeg").strip().lower() == "png" else "jpeg"
    ext = "png" if fmt == "png" else "jpg"
    cache_key = _make_cache_key({
        "mode": "frames",
        "style": _STYLE_VERSION,
        "title": title,
        "cols": eff_cols,
        "rows": eff_rows,
        "cw": eff_cw,
        "ch": eff_ch,
        "fmt": fmt,
        "items": [
            [
                str(it.get("path_or_url") or it.get("url") or it.get("path") or ""),
                str(it.get("label") or ""),
                float(it.get("timestamp_sec") or 0.0),
            ]
            for it in items[: limit_pages * per_page]
        ],
    })

    cache_root = _resolve_cache_root(workspace_root)
    entry_dir = cache_root / f"frames_{cache_key}"
    entry_dir.mkdir(parents=True, exist_ok=True)

    diagnostics: list[str] = []
    loaded: dict[int, Image.Image | None] = {}
    need_count = min(total_cells, limit_pages * per_page)

    async def _load_all() -> None:
        sem = asyncio.Semaphore(4)
        own_client = False
        client = http_client
        if has_remote and client is None:
            await asyncio.to_thread(net.ssl_context)
            client = httpx.AsyncClient(verify=net.ssl_context(), timeout=12.0)
            own_client = True
        try:
            async def _one(i: int) -> None:
                it = items[i]
                src = str(it.get("path_or_url") or it.get("url") or it.get("path") or "").strip()
                if not src:
                    loaded[i] = None
                    diagnostics.append(f"frame #{i + 1:02d} 缺少 path_or_url")
                    return
                if src.lower().startswith(("http://", "https://")):
                    async with sem:
                        assert client is not None
                        im, err = await _fetch_remote_frame(client, src)
                        loaded[i] = im
                        if err:
                            diagnostics.append(f"frame #{i + 1:02d} 拉取失败: {err}")
                else:
                    p = Path(src)
                    if not p.is_file():
                        loaded[i] = None
                        diagnostics.append(f"frame #{i + 1:02d} 本地文件不存在: {src}")
                        return
                    try:
                        def _open_local(path_obj: Path) -> Image.Image:
                            im_local = Image.open(path_obj)
                            im_local.load()
                            return im_local
                        loaded[i] = await asyncio.to_thread(_open_local, p)
                    except Exception as exc:  # noqa: BLE001
                        loaded[i] = None
                        diagnostics.append(f"frame #{i + 1:02d} 打开失败: {exc}")

            await asyncio.gather(*(_one(i) for i in range(need_count)))
        finally:
            if own_client and client is not None:
                await client.aclose()

    await _load_all()

    out_pages: list[GridPage] = []
    out_cells: list[GridCell] = []
    for pno in returned_pages:
        lo = (pno - 1) * per_page
        hi = min(need_count, lo + per_page)
        pairs: list[tuple[GridCell, Image.Image | None]] = []
        for offset in range(hi - lo):
            g_idx = lo + offset
            it = items[g_idx]
            ts = float(it.get("timestamp_sec") or 0.0)
            tc = format_timecode(ts) if it.get("timestamp_sec") is not None else ""
            lbl = str(it.get("label") or f"#{g_idx + 1:02d}")
            cell = GridCell(
                cell_index=g_idx + 1,
                page_index=pno,
                row=offset // eff_cols,
                col=offset % eff_cols,
                timestamp_sec=ts,
                timestamp_ticks=seconds_to_ticks(ts),
                timecode=tc,
                label=lbl,
                source_ref=str(it.get("source_ref") or it.get("asset_id") or ""),
            )
            pairs.append((cell, loaded.get(g_idx)))

        header = f"{title} | Frames {lo + 1}-{hi}/{total_cells} | Page {pno}/{total_pages}"
        page_img, fin_cells = await asyncio.to_thread(
            _compose_page_image,
            cell_images=pairs,
            cols=eff_cols,
            rows=eff_rows,
            cell_w=eff_cw,
            cell_h=eff_ch,
            header_text=header,
            show_header=True,
            show_cell_index=True,
            show_timestamps=True,
        )
        img_path = entry_dir / f"page_{pno:02d}.{ext}"
        if fmt == "png":
            await asyncio.to_thread(page_img.save, img_path, format="PNG", optimize=True)
        else:
            await asyncio.to_thread(page_img.save, img_path, format="JPEG", quality=85, optimize=True)

        out_pages.append(GridPage(
            page_index=pno,
            image_path=str(img_path),
            image_width=page_img.width,
            image_height=page_img.height,
            start_sec=fin_cells[0].timestamp_sec if fin_cells else 0.0,
            end_sec=fin_cells[-1].timestamp_sec if fin_cells else 0.0,
            cell_start=lo + 1,
            cell_end=hi,
        ))
        out_cells.extend(fin_cells)

    manifest_file = entry_dir / "manifest.json"
    manifest = TimelineGridManifest(
        mode="frames",
        source_path=title,
        cols=eff_cols,
        rows=eff_rows,
        cell_width=eff_cw,
        cell_height=eff_ch,
        total_cells=total_cells,
        total_pages=total_pages,
        returned_pages=returned_pages,
        truncated=truncated,
        next_page=next_page,
        cache_key=cache_key,
        manifest_path=str(manifest_file),
        pages=out_pages,
        cells=out_cells,
        diagnostics=diagnostics,
    )
    manifest_file.write_text(manifest.model_dump_json(indent=2), encoding="utf-8")
    return manifest


__all__ = [
    "format_timecode",
    "probe_video_meta",
    "compute_sample_plan",
    "generate_video_timeline_grid",
    "generate_frames_contact_sheet",
]

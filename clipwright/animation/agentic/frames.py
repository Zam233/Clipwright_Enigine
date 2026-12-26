"""Browser-based MG frame capture: no MP4 render in the agent loop."""
from __future__ import annotations

import hashlib
import json
import re
import tempfile
from pathlib import Path
from typing import Any, Sequence

from clipwright.animation.mg_renderer import MGRenderer

# 统一 5 点进度抽帧默认值（0 / 25 / 50 / 75 / 100%）
DEFAULT_PROGRESS_POINTS: tuple[float, ...] = (0.0, 0.25, 0.5, 0.75, 1.0)

_THINK_RE = re.compile(r"<think>.*?</think>", re.DOTALL | re.IGNORECASE)
_DATA_W_RE = re.compile(r'data-width=["\'](\d+)["\']')
_DATA_H_RE = re.compile(r'data-height=["\'](\d+)["\']')
_BODY_WH_RE = re.compile(r"body\s*\{[^}]*?width\s*:\s*(\d+)px[^}]*?height\s*:\s*(\d+)px", re.IGNORECASE)


# Read the browser's transformed glyph/image extents and computed visibility after each seek.
_GEOMETRY_JS = """() => Array.from(document.querySelectorAll('#root .mg-el'), el => {
    const css = getComputedStyle(el);
    const image = el instanceof HTMLImageElement ? el : el.querySelector(':scope > img');
    const text = [...el.childNodes].filter(node => node.nodeType === Node.TEXT_NODE && node.textContent.trim());
    if (!image && !text.length) return null;
    const rects = image ? [image.getBoundingClientRect()] : text.flatMap(node => {
        const range = document.createRange();
        range.selectNode(node);
        return [...range.getClientRects()];
    }).filter(rect => rect.width && rect.height);
    if (!rects.length) return null;
    let opacity = 1;
    for (let node = el; node; node = node.parentElement) {
        const style = getComputedStyle(node);
        if (style.visibility !== 'visible' || style.display === 'none') return null;
        opacity *= Number(style.opacity);
    }
    return {id: el.id, kind: image ? 'image' : 'text', opacity,
        bbox: [Math.min(...rects.map(r => r.left)), Math.min(...rects.map(r => r.top)),
               Math.max(...rects.map(r => r.right)), Math.max(...rects.map(r => r.bottom))],
        color: css.color, has_outline: css.textShadow !== 'none' || parseFloat(css.webkitTextStrokeWidth) > 0,
        loaded: !image || (image.complete && image.naturalWidth > 0)};
}).filter(Boolean)"""


def _infer_viewport(html_path: Path, width: int | None, height: int | None) -> tuple[int, int]:
    w = int(width) if width and int(width) > 0 else 0
    h = int(height) if height and int(height) > 0 else 0
    if (not w or not h) and html_path.is_file():
        try:
            head = html_path.read_text(encoding="utf-8", errors="ignore")[:8192]
            if not w:
                mw = _DATA_W_RE.search(head)
                if mw:
                    w = int(mw.group(1))
            if not h:
                mh = _DATA_H_RE.search(head)
                if mh:
                    h = int(mh.group(1))
            if not w or not h:
                mb = _BODY_WH_RE.search(head)
                if mb:
                    w = w or int(mb.group(1))
                    h = h or int(mb.group(2))
        except Exception:
            pass
    return (w or 1920), (h or 1080)


def write_preview_html(
    mg_def: dict[str, Any],
    params: dict[str, Any] | None = None,
    width: int = 1920,
    height: int = 1080,
    fps: float = 30.0,
    out_dir: Path | None = None,
) -> Path:
    html = MGRenderer.render(mg_def, params or {}, width=width, height=height, fps=fps)
    digest_payload = {
        "mg_def": mg_def,
        "params": params or {},
        "width": int(width),
        "height": int(height),
        "fps": float(fps),
    }
    digest = hashlib.sha256(
        json.dumps(digest_payload, sort_keys=True, ensure_ascii=False, default=str).encode()
    ).hexdigest()[:16]
    base = out_dir if out_dir is not None else (Path("renders") / "agentic-preview" / digest)
    base.mkdir(parents=True, exist_ok=True)
    path = base / "index.html"
    path.write_text(html, encoding="utf-8")
    return path


def capture_frames(
    html_path: Path,
    times: list[float],
    out_dir: Path | None = None,
    background: str | None = "#111111",
    width: int | None = None,
    height: int | None = None,
    *,
    evidence: list[dict[str, Any]] | None = None,
) -> list[Path]:
    from playwright.sync_api import sync_playwright

    eff_w, eff_h = _infer_viewport(Path(html_path), width, height)
    out_dir = out_dir or html_path.parent / "frames"
    out_dir.mkdir(parents=True, exist_ok=True)
    frames: list[Path] = []
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        try:
            page = browser.new_page(viewport={"width": eff_w, "height": eff_h}, device_scale_factor=1)
            page.goto(html_path.resolve().as_uri())
            if background is not None:
                # A matte sits below the authored body so opaque backgrounds stay intact.
                page.evaluate("(bg) => document.documentElement.style.backgroundColor = bg", background)
            page.wait_for_function("window.__timelines && window.__timelines.main", timeout=30_000)
            page.evaluate("() => document.fonts.ready")
            for index, t in enumerate(times):
                page.evaluate("(t) => window.__timelines.main.seek(t)", float(t))
                path = out_dir / f"frame_{index:02d}_{int(round(float(t) * 1000)):06d}ms.png"
                page.screenshot(path=str(path), omit_background=True)
                frames.append(path)
                if evidence is None:
                    continue
                elements = page.evaluate(_GEOMETRY_JS)
                visible_text = [el["id"] for el in elements if el["kind"] == "text" and el["opacity"] >= 0.1]
                backing = path
                if visible_text:
                    # Suppress glyphs while preserving their layout and the authored backdrop.
                    selector = ",".join(f"#{element_id}" for element_id in visible_text)
                    style = page.add_style_tag(content=(
                        f"{selector}{{-webkit-text-fill-color:transparent!important;"
                        "-webkit-text-stroke-color:transparent!important;text-shadow:none!important}"
                    ))
                    backing = out_dir / f"backing_{index:02d}.png"
                    try:
                        page.screenshot(path=str(backing), omit_background=True)
                    finally:
                        style.evaluate("element => element.remove()")
                evidence.append({"time_sec": float(t), "elements": elements, "backing_path": str(backing)})
        finally:
            browser.close()
    return frames


def times_from_progress(
    duration_sec: float,
    progress_points: Sequence[float] | None = None,
    *,
    clamp: bool = True,
) -> list[float]:
    """把 0..1 进度点换算为秒（默认 0/25/50/75/100% 五点）。"""
    try:
        dur = max(0.0, float(duration_sec or 0.0))
    except (TypeError, ValueError):
        dur = 0.0
    pts = list(progress_points) if progress_points is not None else list(DEFAULT_PROGRESS_POINTS)
    out: list[float] = []
    for p in pts:
        try:
            val = float(p)
        except (TypeError, ValueError):
            continue
        t = val * dur
        if clamp:
            t = max(0.0, min(dur, t))
        out.append(round(t, 4))
    return out


def _as_path_list(value: Any) -> list[Path]:
    if value is None:
        return []
    if isinstance(value, (str, Path)):
        return [Path(value)]
    if isinstance(value, dict):
        raw = value.get("path") or value.get("file") or value.get("src")
        return [Path(raw)] if raw else []
    items: list[Path] = []
    try:
        seq = list(value)
    except TypeError:
        return items
    for item in seq:
        if isinstance(item, dict):
            raw = item.get("path") or item.get("file") or item.get("src")
        else:
            raw = item
        if raw:
            items.append(Path(raw))
    return items


def composite_overlay_frames(
    bg_paths: Any,
    fg_paths: Any,
    out_dir: Path | str | None = None,
    *,
    width: int | None = None,
    height: int | None = None,
    times: Sequence[float] | None = None,
) -> list[Path]:
    """把透明动画帧按真实分辨率 alpha 合成到背景帧上，返回合成帧路径列表。

    - `bg_paths` / `fg_paths` 支持单个路径或路径列表（可为 str / Path / 含 `path` 的 dict）；
    - 以背景帧真实分辨率为准（显式传入 `width`/`height` 时以指定尺寸为准），
      前景帧自动缩放对齐后与背景做 `Image.alpha_composite`；
    - 任一侧为空或长度不等时，短边最后一个元素广播/循环对齐；
    - `times` 仅随路径可选保留（供调用方对齐时间点），不影响合成逻辑。
    """
    bgs = _as_path_list(bg_paths)
    fgs = _as_path_list(fg_paths)
    if not bgs and not fgs:
        return []
    count = max(len(bgs), len(fgs))
    target_w = int(width) if width and int(width) > 0 else None
    target_h = int(height) if height and int(height) > 0 else None

    base = Path(out_dir) if out_dir else Path(tempfile.mkdtemp(prefix="cw_composite_"))
    base.mkdir(parents=True, exist_ok=True)

    from PIL import Image

    out_paths: list[Path] = []
    for idx in range(count):
        bg_p = bgs[min(idx, len(bgs) - 1)] if bgs else None
        fg_p = fgs[min(idx, len(fgs) - 1)] if fgs else None
        bg_img = None
        fg_img = None
        if bg_p is not None and bg_p.is_file():
            try:
                with Image.open(bg_p) as im:
                    bg_img = im.convert("RGBA")
            except Exception:  # noqa: BLE001 — 单帧损坏不阻断其余帧
                bg_img = None
        if fg_p is not None and fg_p.is_file():
            try:
                with Image.open(fg_p) as im:
                    fg_img = im.convert("RGBA")
            except Exception:  # noqa: BLE001
                fg_img = None
        if bg_img is None and fg_img is None:
            continue
        if target_w and target_h:
            size = (target_w, target_h)
        elif bg_img is not None:
            size = bg_img.size
        else:
            size = fg_img.size  # type: ignore[union-attr]
        if bg_img is None:
            bg_canvas = Image.new("RGBA", size, (0, 0, 0, 0))
        else:
            bg_canvas = bg_img if bg_img.size == size else bg_img.resize(size, Image.Resampling.LANCZOS)
        if fg_img is None:
            composited = bg_canvas.copy()
        else:
            fg_aligned = fg_img if fg_img.size == size else fg_img.resize(size, Image.Resampling.LANCZOS)
            composited = Image.alpha_composite(bg_canvas, fg_aligned)
        out_path = base / f"composited_{idx:02d}.png"
        composited.save(out_path)
        out_paths.append(out_path)
    return out_paths


def extract_video_frames(
    video_path: Path | str,
    times: Sequence[float],
    out_dir: Path | str | None = None,
    *,
    keep_slots: bool = False,
) -> list[Path | None]:
    """用 ffmpeg 从真实视频按给定时间点抽帧到隔离目录（供背景合成/上下文对齐）。"""
    import subprocess

    try:
        from clipwright.tool.video import resolve_ffmpeg

        ffmpeg = resolve_ffmpeg()
    except Exception:  # noqa: BLE001
        ffmpeg = "ffmpeg"
    vp = Path(video_path)
    if not vp.is_file():
        return [None] * len(times) if keep_slots else []
    base = Path(out_dir) if out_dir else Path(tempfile.mkdtemp(prefix="cw_bg_frames_"))
    base.mkdir(parents=True, exist_ok=True)
    out: list[Path | None] = []
    for idx, t in enumerate(times):
        try:
            sec = max(0.0, float(t))
        except (TypeError, ValueError):
            if keep_slots:
                out.append(None)
            continue
        target = base / f"bg_{idx:02d}_{int(round(sec * 1000)):06d}ms.png"
        cmd = [
            ffmpeg,
            "-y",
            "-loglevel",
            "error",
            "-ss",
            f"{sec:.3f}",
            "-i",
            str(vp),
            "-frames:v",
            "1",
            "-hide_banner",
            "-threads",
            "1",
            str(target),
        ]
        try:
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
        except (OSError, subprocess.SubprocessError):
            if keep_slots:
                out.append(None)
            continue
        if proc.returncode == 0 and target.is_file() and target.stat().st_size > 0:
            out.append(target)
        elif keep_slots:
            out.append(None)
    return out


async def inspect_frames(frames: list[Path], brief: str = "") -> dict[str, Any]:
    """Vision inspection over captured frames. Returns structured findings."""
    import base64
    from clipwright.config import settings
    from clipwright.services.llm import LLMService

    valid_frames = [Path(f) for f in (frames or []) if f and Path(f).is_file()]
    if not valid_frames:
        return {"findings": [], "error": "no valid frame files", "raw": ""}

    content: list[dict[str, Any]] = [{
        "type": "text",
        "text": ("你是动画视觉质检。检查这些帧：文字可读性、元素重叠/出画、层级、"
                 "数字单位完整性、主运动是否清楚。"
                 "以下必须判为 blocking：文字几乎不可读/与背景无对比、元素重叠、出画、"
                 "数字缺单位、标签明显错位。只有风格偏好/轻微拥挤才判 warning。只输出 JSON："
                 '{"findings":[{"severity":"blocking|warning","category":"legibility|layout|hierarchy|motion|content",'
                 '"observation":"...","frame":"frame_XXXXX.png"}]}。没有问题时 findings=[]。'
                 f"\nBrief: {brief}"),
    }]
    for f in valid_frames:
        try:
            b64 = base64.b64encode(f.read_bytes()).decode()
            content.append({"type": "image_url", "image_url": {"url": f"data:image/png;base64,{b64}"}})
        except OSError:
            continue

    try:
        llm = LLMService()
        resp = await llm.generate(
            messages=[{"role": "user", "content": content}],
            model=getattr(settings, "vision_llm_model", None),
        )
    except Exception as exc:
        return {"findings": [], "error": f"inspect_frames LLM 调用失败: {exc}", "raw": ""}

    raw = str(getattr(resp, "content", "") or "")
    if getattr(resp, "success", True) is False:
        err_msg = str(getattr(resp, "error", "") or "inspect_frames LLM 返回失败")
        return {"findings": [], "error": err_msg, "raw": raw}

    cleaned = _THINK_RE.sub("", raw).strip()
    start, end = cleaned.find("{"), cleaned.rfind("}")
    if start < 0 or end <= start:
        return {"findings": [], "error": "inspect_frames JSON 缺失", "raw": raw}

    try:
        parsed = json.loads(cleaned[start:end + 1])
    except (json.JSONDecodeError, ValueError, TypeError) as exc:
        return {"findings": [], "error": f"inspect_frames JSON 无法解析: {exc}", "raw": raw}

    if not isinstance(parsed, dict):
        return {"findings": [], "error": "inspect_frames JSON 根节点非对象", "raw": raw}

    raw_findings = parsed.get("findings")
    norm_findings: list[dict[str, Any]] = []
    if isinstance(raw_findings, list):
        for item in raw_findings:
            if isinstance(item, dict):
                norm_findings.append(item)
            elif item is not None:
                norm_findings.append({
                    "severity": "warning",
                    "category": "content",
                    "observation": str(item),
                })
    parsed["findings"] = norm_findings
    return parsed

"""Browser-based MG frame capture: no MP4 render in the agent loop."""
from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path
from typing import Any

from clipwright.animation.mg_renderer import MGRenderer

_THINK_RE = re.compile(r"<think>.*?</think>", re.DOTALL | re.IGNORECASE)
_DATA_W_RE = re.compile(r'data-width=["\'](\d+)["\']')
_DATA_H_RE = re.compile(r'data-height=["\'](\d+)["\']')
_BODY_WH_RE = re.compile(r"body\s*\{[^}]*?width\s*:\s*(\d+)px[^}]*?height\s*:\s*(\d+)px", re.IGNORECASE)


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
    background: str = "#111111",
    width: int | None = None,
    height: int | None = None,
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
            # 透明 MG 的预览需要受控底色，否则白底会把浅色文字误判为不可见。
            page.add_style_tag(content=f"html,body{{background:{background} !important;}}")
            page.wait_for_function("window.__timelines && window.__timelines.main", timeout=30_000)
            for t in times:
                page.evaluate("(t) => window.__timelines.main.seek(t)", float(t))
                page.wait_for_timeout(120)
                path = out_dir / f"frame_{int(round(float(t) * 1000)):05d}.png"
                page.screenshot(path=str(path))
                frames.append(path)
        finally:
            browser.close()
    return frames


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

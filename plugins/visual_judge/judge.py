"""VLM 视觉体检插件核心实现（M2-BE-2 · 确定性硬检 + 可选 VLM 多模态）。

严守插件化边界：
- 具体的视觉打分与缺陷检测逻辑全部落在插件层；
- 输出符合中立 `JudgeVerdict` 字典契约，供 Engine 决定是否触发 Stage B 局部修复或重录；
- **确定性硬检**（默认开启，不依赖网络）：
  1. 文本卫生：字面 `\\n`/`\\t`/`\\r` 转义泄漏、重复文本/叠字；
  2. 几何布局：水平/垂直越界、文字/前景元素重叠；
  3. 对比度：正确解析 `#ffffffff` 等 8 位 hex、`#rgb`/`#rrggbb`/`rgba()`，
     按 WCAG 对比度（默认阈值 4.5）拦截低对比文字；有真实背景帧时按背景/合成帧
     真实像素估算，无帧时按 `style.background` / `bg_luminance` 估算；
  4. 结构/资源：空 `keyframes`、缺失图片 `src`、外链图片拦截、过小字号；
  5. 帧级检查：多帧静止（帧差接近 0）；
  6. 纯动画背景：`allow_opaque_background=False` 时拦截不透明背景层。
- **VLM 多模态审片**：`mode="full_vlm"` 时走 `LLMService`（兼容 `provider_sources`
  的 `vision` 角色绑定与 `settings.vision_llm_*`）；VLM 调用失败/返回非法 JSON 时
  **必须回落确定性检查结果**，绝不伪造通过。档位与阈值见
  `clipwright/animation/mg/config.yaml → visual_judge`。
"""

from __future__ import annotations

import asyncio
import base64
import concurrent.futures
import json
import re
from pathlib import Path
from typing import Any, Awaitable, Callable, Optional

import yaml

from clipwright.schema.tool import ToolExecResult, ToolStatus
from clipwright.tool.base import BaseTool
from clipwright.utils.color_contrast import (
    contrast_against_bg_rgb,
    luminance_to_rgb,
    parse_color,
    rgb_to_hex,
    wcag_contrast_ratio,
)

_LITERAL_ESCAPED_NL = re.compile(r"\\n|\\t|\\r")
_EXTERNAL_URL_RE = re.compile(r"^https?://", re.IGNORECASE)
_UNSAFE_IMG_RE = re.compile(r"^(javascript:|data:text/html)", re.IGNORECASE)
_THINK_RE = re.compile(r"<think>.*?</think>", re.DOTALL | re.IGNORECASE)

_DIMENSIONS = ("layout", "readability", "subject_fidelity", "text_hygiene", "aesthetic_harmony")
_CONTAINER_TYPES = frozenset(
    {"bg", "shape", "backdrop_card", "group", "clip_wipe", "svg_path", "line", "circle", "ring", "arc"}
)
_TEXT_LIKE_TYPES = frozenset({"text", "counter"})
_DEFAULT_JUDGE_CFG: dict[str, Any] = {
    "mode": "fast_deterministic",
    "vlm_enabled": True,
    "vlm_role": "vision",
    "max_vlm_frames": 5,
    "min_contrast_ratio": 4.5,
    "vlm_timeout_sec": 60,
}
_CONFIG_PATH = Path(__file__).resolve().parents[2] / "clipwright" / "animation" / "mg" / "config.yaml"


def _load_judge_config() -> dict[str, Any]:
    cfg = dict(_DEFAULT_JUDGE_CFG)
    try:
        if _CONFIG_PATH.is_file():
            loaded = yaml.safe_load(_CONFIG_PATH.read_text(encoding="utf-8")) or {}
            section = loaded.get("visual_judge") if isinstance(loaded, dict) else None
            if isinstance(section, dict):
                cfg.update(section)
    except Exception:  # noqa: BLE001 — 配置不可用回退默认档
        pass
    return cfg


def _normalize_mode(raw: Any, default: str = "fast_deterministic") -> str:
    s = str(raw or default).strip().lower()
    if s in ("fast", "deterministic", "fast_deterministic", "rules", "off", "none"):
        return "fast_deterministic"
    if s in ("full", "vlm", "full_vlm", "vision"):
        return "full_vlm"
    return "fast_deterministic"


def _failure_id_for(code: str) -> str:
    return f"VISUAL_{re.sub(r'[^0-9A-Za-z]+', '_', str(code or 'issue')).upper()}"


def _frame_files(frame_paths: Optional[list[str]]) -> list[Path]:
    out: list[Path] = []
    for raw in frame_paths or []:
        if not raw:
            continue
        p = Path(str(raw))
        if p.is_file():
            out.append(p)
    return out


def _element_bbox(
    el: dict[str, Any],
    canvas_w: float,
    canvas_h: float,
) -> tuple[float, float, float, float] | None:
    """计算元素 bbox（数字或 center/left/right/top/bottom + width/height）。"""
    w = el.get("width")
    h = el.get("height")
    if not isinstance(w, (int, float)) or not isinstance(h, (int, float)):
        return None
    ew, eh = float(w), float(h)
    if ew <= 0 or eh <= 0:
        return None
    x = el.get("x")
    y = el.get("y")
    x_off = el.get("x_offset")
    y_off = el.get("y_offset")
    ox = float(x_off) if isinstance(x_off, (int, float)) else 0.0
    oy = float(y_off) if isinstance(y_off, (int, float)) else 0.0
    if isinstance(x, (int, float)):
        x0 = float(x) + ox
    elif isinstance(x, str) and x.lower() == "center":
        x0 = (canvas_w - ew) / 2.0 + ox
    elif isinstance(x, str) and x.lower() == "left":
        x0 = ox
    elif isinstance(x, str) and x.lower() == "right":
        x0 = canvas_w - ew - ox
    else:
        return None
    if isinstance(y, (int, float)):
        y0 = float(y) + oy
    elif isinstance(y, str) and y.lower() == "center":
        y0 = (canvas_h - eh) / 2.0 + oy
    elif isinstance(y, str) and y.lower() == "top":
        y0 = oy
    elif isinstance(y, str) and y.lower() == "bottom":
        y0 = canvas_h - eh - oy
    else:
        return None
    return (x0, y0, x0 + ew, y0 + eh)


def _bbox_intersection_area(
    a: tuple[float, float, float, float], b: tuple[float, float, float, float]
) -> float:
    ix = max(0.0, min(a[2], b[2]) - max(a[0], b[0]))
    iy = max(0.0, min(a[3], b[3]) - max(a[1], b[1]))
    return ix * iy


def _is_visible_element(el: dict[str, Any]) -> bool:
    kfs = el.get("keyframes")
    if isinstance(kfs, list) and kfs:
        max_op = 0.0
        for kf in kfs:
            if isinstance(kf, dict) and isinstance(kf.get("opacity"), (int, float)):
                max_op = max(max_op, float(kf["opacity"]))
        if max_op <= 0.05:
            return False
    op = el.get("opacity")
    if isinstance(op, (int, float)) and float(op) <= 0.05:
        return False
    return True


_FRAME_MS_RE = re.compile(r"_(\d+)ms(?:\.[^.]+)?$", re.IGNORECASE)


def _text_contrast_bbox(
    el: dict[str, Any],
    canvas_w: float,
    canvas_h: float,
) -> tuple[float, float, float, float] | None:
    """获取文字/计数器元素的对比度采样区域。

    多数 text 元素省略显式 height（或 width），直接回落整幅中位数会把卡片外的亮背景
    误算作文字底色；此处在缺省宽高时基于 font_size 与文案行数估算文字框。
    """
    exact = _element_bbox(el, canvas_w, canvas_h)
    if exact is not None:
        return exact
    if str(el.get("type") or "") not in _TEXT_LIKE_TYPES:
        return None
    raw_fs = el.get("font_size")
    fs = float(raw_fs) if isinstance(raw_fs, (int, float)) and float(raw_fs) > 0 else 40.0
    content = str(el.get("content") or "")
    lines = [ln for ln in content.splitlines() if ln.strip()] or [content or "0000"]
    max_units = max(
        (sum(1.0 if ord(ch) > 127 else 0.6 for ch in ln) for ln in lines),
        default=4.0,
    )
    raw_w = el.get("width")
    raw_h = el.get("height")
    ew = (
        float(raw_w)
        if isinstance(raw_w, (int, float)) and float(raw_w) > 0
        else min(canvas_w * 0.8, max(fs * 2.0, max_units * fs * 1.05))
    )
    lh = el.get("line_height")
    line_px = (
        float(lh) * fs
        if isinstance(lh, (int, float)) and 0.5 <= float(lh) <= 4.0
        else (float(lh) if isinstance(lh, (int, float)) and float(lh) > 4.0 else fs * 1.25)
    )
    eh = (
        float(raw_h)
        if isinstance(raw_h, (int, float)) and float(raw_h) > 0
        else max(fs * 1.2, len(lines) * line_px)
    )
    proxy = dict(el)
    proxy["width"] = ew
    proxy["height"] = eh
    return _element_bbox(proxy, canvas_w, canvas_h)


def _frame_time_for(
    path: Path,
    index: int,
    frame_times: Optional[list[float]] = None,
) -> float | None:
    if isinstance(frame_times, list) and 0 <= index < len(frame_times):
        val = frame_times[index]
        if isinstance(val, (int, float)):
            return float(val)
    m = _FRAME_MS_RE.search(path.name)
    if m:
        try:
            return int(m.group(1)) / 1000.0
        except ValueError:
            return None
    return None


def _element_opacity_at(el: dict[str, Any], t: float) -> float:
    """估算元素在时间 t（秒）的线性插值透明度（无 opacity 关键帧时回落静态值/1.0）。"""
    base_op = el.get("opacity")
    default_op = float(base_op) if isinstance(base_op, (int, float)) else 1.0
    kfs = el.get("keyframes")
    if not isinstance(kfs, list) or not kfs:
        return default_op
    points: list[tuple[float, float]] = []
    for kf in kfs:
        if not isinstance(kf, dict):
            continue
        kt = kf.get("time")
        ko = kf.get("opacity")
        if isinstance(kt, (int, float)) and isinstance(ko, (int, float)):
            points.append((float(kt), float(ko)))
    if not points:
        return default_op
    points.sort(key=lambda item: item[0])
    if t <= points[0][0]:
        return points[0][1]
    if t >= points[-1][0]:
        return points[-1][1]
    for (t0, o0), (t1, o1) in zip(points, points[1:]):
        if t0 <= t <= t1:
            if t1 <= t0 + 1e-9:
                return o1
            u = (t - t0) / (t1 - t0)
            return o0 + (o1 - o0) * u
    return points[-1][1]


def _is_background_frame(path: Path, canvas_w: float, canvas_h: float) -> bool:
    """判断帧是否可作为整幅背景（宽高比与画布一致且分辨率非极小缩略图/图片资产）。"""
    try:
        from PIL import Image

        with Image.open(path) as im:
            iw, ih = im.size
    except Exception:  # noqa: BLE001
        return False
    if iw <= 0 or ih <= 0 or canvas_w <= 0 or canvas_h <= 0:
        return False
    if min(iw, ih) < 16:
        return False
    aspect_c = canvas_w / canvas_h
    aspect_f = iw / ih
    return abs(aspect_f - aspect_c) <= 0.2


def _frame_median_rgb(
    path: Path,
    canvas_w: float,
    canvas_h: float,
    bbox: tuple[float, float, float, float] | None = None,
) -> tuple[int, int, int] | None:
    try:
        from PIL import Image

        with Image.open(path) as im:
            rgba = im.convert("RGBA")
        iw, ih = rgba.size
        if iw <= 0 or ih <= 0:
            return None
        region = rgba
        if bbox is not None and canvas_w > 0 and canvas_h > 0:
            x0 = int(max(0, min(iw - 1, round(bbox[0] / canvas_w * iw))))
            x1 = int(max(x0 + 1, min(iw, round(bbox[2] / canvas_w * iw))))
            y0 = int(max(0, min(ih - 1, round(bbox[1] / canvas_h * ih))))
            y1 = int(max(y0 + 1, min(ih, round(bbox[3] / canvas_h * ih))))
            if x1 > x0 and y1 > y0:
                region = rgba.crop((x0, y0, x1, y1))
        if region.width > 96 or region.height > 96:
            region.thumbnail((96, 96), Image.Resampling.BILINEAR)
        pixels = [p for p in region.getdata() if p[3] >= 16]
        if not pixels:
            return None
        rs = sorted(p[0] for p in pixels)
        gs = sorted(p[1] for p in pixels)
        bs = sorted(p[2] for p in pixels)
        mid = len(pixels) // 2
        return (rs[mid], gs[mid], bs[mid])
    except Exception:  # noqa: BLE001
        return None


def _frames_are_static(paths: list[Path]) -> tuple[bool, float]:
    """多帧灰度差检查：所有相邻帧平均像素差接近 0 → 视为静止/未动效。"""
    if len(paths) < 2:
        return False, 0.0
    try:
        from PIL import Image, ImageChops, ImageStat

        thumbs = []
        for p in paths:
            with Image.open(p) as im:
                g = im.convert("L")
                g.thumbnail((64, 64), Image.Resampling.BILINEAR)
                thumbs.append(g.copy())
        if len(thumbs) < 2:
            return False, 0.0
        max_diff = 0.0
        for a, b in zip(thumbs, thumbs[1:]):
            if a.size != b.size:
                b = b.resize(a.size)
            diff = ImageChops.difference(a, b)
            stat = ImageStat.Stat(diff)
            max_diff = max(max_diff, float(stat.mean[0]))
        return max_diff < 0.8, round(max_diff, 3)
    except Exception:  # noqa: BLE001
        return False, 0.0


def _dimension_for_category(category: str) -> str:
    c = str(category or "").lower()
    if any(k in c for k in ("legib", "read", "contrast", "font")):
        return "readability"
    if any(k in c for k in ("text", "content", "hygiene", "wording")):
        return "text_hygiene"
    if any(k in c for k in ("subject", "image", "asset", "fidelity")):
        return "subject_fidelity"
    if any(k in c for k in ("layout", "overlap", "overflow", "position")):
        return "layout"
    return "aesthetic_harmony"


def _run_async_sync(coro_factory: Callable[[], Awaitable[Any]], timeout_sec: float = 60.0) -> Any:
    """在同步函数中安全执行协程：已有事件循环时放到独立线程运行。"""
    try:
        asyncio.get_running_loop()
        in_loop = True
    except RuntimeError:
        in_loop = False
    if not in_loop:
        return asyncio.run(coro_factory())
    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as ex:
        fut = ex.submit(lambda: asyncio.run(coro_factory()))
        return fut.result(timeout=timeout_sec + 5)


def _build_vlm_messages(
    mg_def: Optional[dict[str, Any]],
    frame_paths: list[Path],
    max_frames: int,
) -> list[dict[str, Any]]:
    prompt = (
        "你是动画视觉质检（visual judge）。检查这些帧：文字可读性/对比度、元素重叠/出画、"
        "层级、数字单位完整性、主运动是否清楚、是否静止帧。"
        "以下必须判为 blocking：文字几乎不可读/与背景无对比、元素重叠、出画、"
        "数字缺单位、标签明显错位、连续帧几乎无变化。只有风格偏好/轻微拥挤才判 warning。\n"
        '只输出 JSON：{"verdict":"pass|fail","score":0-5,"dimensions":{"layout":0-5,'
        '"readability":0-5,"subject_fidelity":0-5,"text_hygiene":0-5,"aesthetic_harmony":0-5},'
        '"findings":[{"severity":"blocking|warning","category":"legibility|layout|hierarchy|motion|content",'
        '"observation":"...","frame":"frame_XXXXX.png"}]}。没有问题时 findings=[]。\n'
        f"animation_id={str((mg_def or {}).get('animation_id') or '')[:80]}"
    )
    content: list[dict[str, Any]] = [{"type": "text", "text": prompt}]
    for p in frame_paths[: max(1, min(int(max_frames or 5), 8))]:
        try:
            b64 = base64.b64encode(p.read_bytes()).decode("ascii")
        except OSError:
            continue
        content.append(
            {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{b64}"}}
        )
    return [{"role": "user", "content": content}]


def _parse_vlm_response(raw: str) -> dict[str, Any] | None:
    text = _THINK_RE.sub("", str(raw or "")).strip()
    if not text:
        return None
    start, end = text.find("{"), text.rfind("}")
    if start < 0 or end <= start:
        return None
    try:
        parsed = json.loads(text[start : end + 1])
    except (json.JSONDecodeError, ValueError, TypeError):
        return None
    return parsed if isinstance(parsed, dict) else None


def _interpret_vlm_payload(payload: dict[str, Any]) -> dict[str, Any]:
    raw_findings = payload.get("findings")
    if not isinstance(raw_findings, list):
        raw_findings = payload.get("issues") if isinstance(payload.get("issues"), list) else []
    findings: list[dict[str, Any]] = []
    for item in raw_findings or []:
        if isinstance(item, dict):
            findings.append(item)
        elif item is not None:
            findings.append({"severity": "warning", "observation": str(item)})

    score_raw = payload.get("score")
    score: float | None = None
    if isinstance(score_raw, (int, float)):
        val = float(score_raw)
        if val > 5.0 and val <= 100.0:
            val = val / 20.0
        score = max(1.0, min(5.0, val))

    verdict_raw = str(payload.get("verdict") or "").strip().lower()
    passed_flag = payload.get("passed")
    blocking_findings = [
        f
        for f in findings
        if str(f.get("severity") or "").strip().lower() in ("blocking", "error", "fatal", "high")
    ]
    failed = (
        verdict_raw in ("fail", "failed", "blocking", "reject")
        or (passed_flag is False)
        or bool(blocking_findings)
        or (score is not None and score < 4.0)
    )
    return {
        "findings": findings,
        "score": score,
        "failed": failed,
        "verdict": "fail" if failed else "pass",
        "dimensions": payload.get("dimensions") if isinstance(payload.get("dimensions"), dict) else {},
    }


def _call_vlm_sync(
    mg_def: Optional[dict[str, Any]],
    frame_paths: list[Path],
    cfg: dict[str, Any],
) -> tuple[dict[str, Any] | None, str]:
    """调用 LLMService 做多模态审片；任何失败返回 `(None, error)` 由调用方回落确定性。"""
    if not frame_paths:
        return None, "no valid frame files"
    messages = _build_vlm_messages(mg_def, frame_paths, int(cfg.get("max_vlm_frames", 5) or 5))
    if len(messages[0]["content"]) <= 1:
        return None, "frames unreadable"

    async def _invoke() -> Any:
        from clipwright.config import settings
        from clipwright.services.llm import LLMService

        svc = LLMService()
        bound: dict[str, Any] | None = None
        try:
            from clipwright.services import provider_sources as ps

            bound = ps.resolve(str(cfg.get("vlm_role", "vision") or "vision"))
        except Exception:  # noqa: BLE001
            bound = None
        vision_model = str(
            (bound or {}).get("model") or getattr(settings, "vision_llm_model", "") or ""
        ).strip() or None
        # role='vision' 兼容现有配置：存在显式 vision 绑定/独立配置时尝试按 role 构建客户端
        if bound or getattr(settings, "vision_llm_model", None) or getattr(
            settings, "vision_llm_provider", None
        ):
            try:
                provider = str(
                    (bound or {}).get("provider")
                    or getattr(settings, "vision_llm_provider", "")
                    or getattr(settings, "llm_provider", "")
                    or ""
                )
                api_key = (
                    (bound or {}).get("api_key")
                    or getattr(settings, "vision_llm_api_key", None)
                    or getattr(settings, "llm_api_key", None)
                )
                base_url = (
                    (bound or {}).get("base_url")
                    or getattr(settings, "vision_llm_base_url", None)
                    or getattr(settings, "llm_base_url", "")
                    or ""
                )
                model = vision_model or str(
                    (bound or {}).get("model") or getattr(settings, "llm_model", "") or ""
                )
                built = LLMService.build_client(
                    provider=provider,
                    api_key=api_key,
                    model=model,
                    base_url=base_url,
                    role=str(cfg.get("vlm_role", "vision") or "vision"),
                )
                if built is not None:
                    svc._client = built
            except Exception:  # noqa: BLE001 — 测试 stub/缺凭据时保持默认并走 generate
                pass
        return await svc.generate(messages=messages, model=vision_model)

    try:
        resp = _run_async_sync(_invoke, timeout_sec=float(cfg.get("vlm_timeout_sec", 60) or 60))
    except Exception as exc:  # noqa: BLE001
        return None, f"VLM 调用异常: {exc}"
    success = getattr(resp, "success", None)
    raw = str(getattr(resp, "content", "") or "")
    if success is False:
        err = str(getattr(resp, "error", "") or raw or "VLM 返回 success=False")[:200]
        return None, f"VLM 返回失败: {err}"
    if not raw.strip():
        return None, "VLM 返回空内容"
    payload = _parse_vlm_response(raw)
    if payload is None:
        return None, "VLM 返回非合法 JSON"
    return _interpret_vlm_payload(payload), ""


def evaluate_visual_rules(
    *,
    mg_def: Optional[dict[str, Any]] = None,
    texts: Optional[list[str]] = None,
    frame_paths: Optional[list[str]] = None,
    frame_times: Optional[list[float]] = None,
    canvas_width: int = 1920,
    canvas_height: int = 1080,
    mode: Optional[str] = None,
    allow_opaque_background: Optional[bool] = None,
    min_contrast_ratio: Optional[float] = None,
    **_: Any,
) -> dict[str, Any]:
    """确定性视觉硬检 + 可选 VLM 多模态审片（M2 B2.2）。

    返回兼容既有 `JudgeVerdict` 的字典：`passed` / `score` / `dimensions` /
    `issues` / `repair_target` / `checked_frames`，并附加 `failure_id`、`mode`、
    `vlm` 与 `verdict`。
    """
    cfg = _load_judge_config()
    resolved_mode = _normalize_mode(mode if mode is not None else cfg.get("mode"))
    min_ratio = float(
        min_contrast_ratio
        if min_contrast_ratio is not None
        else (cfg.get("min_contrast_ratio", 4.5) or 4.5)
    )

    issues: list[dict[str, Any]] = []
    dims: dict[str, float] = {d: 5.0 for d in _DIMENSIONS}

    def _add_issue(
        code: str,
        dim: str,
        penalty: float,
        message: str,
        suggested_fix: str,
        severity: str = "error",
        *,
        failure_id: str | None = None,
        extra: dict[str, Any] | None = None,
    ) -> None:
        if dim not in dims:
            dim = "aesthetic_harmony"
        dims[dim] = max(1.0, round(dims[dim] - penalty, 2))
        issue: dict[str, Any] = {
            "failure_id": failure_id or _failure_id_for(code),
            "code": code,
            "dimension": dim,
            "severity": severity,
            "message": message,
            "suggested_fix": suggested_fix,
        }
        if extra:
            issue.update(extra)
        issues.append(issue)

    # 1. 独立文本列表检查（台词/字幕/引文）
    for idx, txt in enumerate(texts or []):
        s = str(txt or "")
        if _LITERAL_ESCAPED_NL.search(s):
            _add_issue(
                "escaped_newline_leak",
                "text_hygiene",
                2.5,
                f"文本第 {idx + 1} 项包含字面转义符（如 \\n）：{s[:40]}",
                "将字面 '\\n' 替换为真实换行符或拆分为两行元素",
            )

    valid_frames = _frame_files(frame_paths)
    w = int(canvas_width)
    h = int(canvas_height)

    # 2. 结构化 mg_def 几何/文本/对比度体检
    if isinstance(mg_def, dict):
        w = int(mg_def.get("width") or canvas_width)
        h = int(mg_def.get("height") or canvas_height)
        raw_elements = mg_def.get("elements") or []
        elements = [el for el in raw_elements if isinstance(el, dict)]
        if not elements:
            _add_issue(
                "empty_elements",
                "layout",
                3.0,
                "mg_def.elements 为空，画面无可见内容",
                "补充至少一个标题或主体元素",
            )

        style = mg_def.get("style") if isinstance(mg_def.get("style"), dict) else {}

        # 2a. 纯动画不透明背景门禁（allow_opaque_background=False 时拦截）
        if allow_opaque_background is False:
            has_bg_el = any(str(el.get("type") or "") == "bg" for el in elements)
            style_bg = style.get("background")
            style_bg_parsed = parse_color(style_bg) if isinstance(style_bg, str) else None
            has_opaque_style_bg = bool(
                style_bg_parsed is not None
                and float(style_bg_parsed[3]) >= 0.9
                and str(style_bg).strip().lower() not in ("transparent", "none", "")
            )
            if has_bg_el or has_opaque_style_bg:
                _add_issue(
                    "opaque_background_not_allowed",
                    "layout",
                    2.0,
                    "叠加动画层禁止不透明背景（allow_opaque_background=False）",
                    "移除 bg 元素并将 style.background 设为 transparent，或显式允许不透明背景",
                )

        # 未传 frame_paths 时，尝试用 style.background / bg_luminance 估算背景
        style_bg_color: str | None = None
        sb = style.get("background")
        if isinstance(sb, str) and sb.strip().lower() not in ("", "transparent", "none"):
            parsed_sb = parse_color(sb)
            if parsed_sb is not None and float(parsed_sb[3]) >= 0.05:
                style_bg_color = sb
        bg_luminance_raw = None
        for cand in (mg_def.get("bg_luminance"), style.get("bg_luminance")):
            if isinstance(cand, (int, float)):
                bg_luminance_raw = float(cand)
                break
        bg_from_luma_rgb: tuple[int, int, int] | None = None
        if bg_luminance_raw is not None:
            lum_val = bg_luminance_raw / 255.0 if bg_luminance_raw > 1.5 else bg_luminance_raw
            bg_from_luma_rgb = luminance_to_rgb(max(0.0, min(1.0, lum_val)))

        bg_frames: list[tuple[Path, float | None]] = []
        for f_idx, fp in enumerate(valid_frames):
            if _is_background_frame(fp, float(w), float(h)):
                bg_frames.append((fp, _frame_time_for(fp, f_idx, frame_times)))

        text_bboxes: list[tuple[int, dict[str, Any], tuple[float, float, float, float]]] = []
        all_bboxes: list[tuple[int, dict[str, Any], tuple[float, float, float, float]]] = []
        seen_texts: dict[str, int] = {}

        for idx, el in enumerate(elements):
            etype = str(el.get("type") or "")
            if etype == "text":
                content = str(el.get("content") or "")
                if _LITERAL_ESCAPED_NL.search(content):
                    _add_issue(
                        "escaped_newline_leak",
                        "text_hygiene",
                        2.5,
                        f"元素 #{idx} 文本残留字面转义符：{content[:40]}",
                        "将 content 中的 '\\n' 替换为真实换行符",
                        extra={"element_index": idx},
                    )
                fs = el.get("font_size")
                if isinstance(fs, (int, float)) and fs < 18:
                    _add_issue(
                        "font_too_small",
                        "readability",
                        1.5,
                        f"元素 #{idx} 字号过小（{fs}px < 18px）",
                        "调大 font_size 至 >= 28px 以保证手机端可读",
                        severity="warning",
                        extra={"element_index": idx},
                    )
                norm = re.sub(r"\s+", " ", content).strip()
                if norm and not (norm.startswith("{") and norm.endswith("}")):
                    if norm in seen_texts:
                        prev_idx = seen_texts[norm]
                        _add_issue(
                            "duplicate_text",
                            "text_hygiene",
                            2.0,
                            f"元素 #{prev_idx} 与 #{idx} 文本重复（叠字）：{norm[:30]}",
                            "删除重复文字元素，避免同屏叠字",
                            extra={"element_index": idx},
                        )
                    else:
                        seen_texts[norm] = idx
            if etype == "image":
                src = str(el.get("src") or "").strip()
                if not src:
                    _add_issue(
                        "missing_image_src",
                        "subject_fidelity",
                        3.0,
                        f"图片元素 #{idx} 缺少 src",
                        "绑定工作区已校验本地素材路径",
                        extra={"element_index": idx},
                    )
                elif _EXTERNAL_URL_RE.match(src) or _UNSAFE_IMG_RE.match(src):
                    _add_issue(
                        "external_image_url_blocked",
                        "subject_fidelity",
                        3.5,
                        f"图片元素 #{idx} 禁止使用外部 http(s)/危险链接：{src[:60]}",
                        "先经插件下载落盘到工作区 materials/ 再引用本地路径",
                        extra={"element_index": idx},
                    )

            # 空 keyframes 硬检（缺省未写不误报；显式 [] 拦截）
            if (
                "keyframes" in el
                and isinstance(el.get("keyframes"), list)
                and len(el["keyframes"]) == 0
            ):
                _add_issue(
                    "empty_keyframes",
                    "aesthetic_harmony",
                    2.0,
                    f"元素 #{idx} keyframes 为空，元素无法产生动画",
                    "至少补充 time=0 与 time=duration_sec 两个关键帧",
                    extra={"element_index": idx},
                )

            # 几何越界
            x = el.get("x")
            y = el.get("y")
            ew = el.get("width")
            eh = el.get("height")
            if isinstance(x, (int, float)) and isinstance(ew, (int, float)):
                if x < -20 or x + ew > w + 20:
                    _add_issue(
                        "horizontal_overflow",
                        "layout",
                        2.0,
                        f"元素 #{idx} 水平越界（x={x}, width={ew}, canvas={w}）",
                        f"收紧 x 与 width 使元素完全落在 [40, {w - 40}] 安全区内",
                        extra={"element_index": idx},
                    )
            if isinstance(y, (int, float)) and isinstance(eh, (int, float)):
                if y < -20 or y + eh > h + 20:
                    _add_issue(
                        "vertical_overflow",
                        "layout",
                        2.0,
                        f"元素 #{idx} 垂直越界（y={y}, height={eh}, canvas={h}）",
                        f"收紧 y 与 height 使元素完全落在 [40, {h - 40}] 安全区内",
                        extra={"element_index": idx},
                    )

            # 对比度硬检（支持 #ffffffff 等 8 位 hex / rgb() / rgba()）
            if etype in _TEXT_LIKE_TYPES:
                el_style = el.get("style") if isinstance(el.get("style"), dict) else {}
                fg_raw = (
                    el.get("font_color")
                    or el.get("text_color")
                    or el.get("color")
                    or el_style.get("color")
                    or el_style.get("fill")
                )
                fg_parsed = parse_color(fg_raw)
                if fg_parsed is not None and float(fg_parsed[3]) >= 0.05:
                    bbox = _text_contrast_bbox(el, float(w), float(h))
                    ratios: list[tuple[float, str]] = []
                    if bg_frames:
                        # 仅在元素实际可见（opacity >= 0.15）的帧上评测对比度，避免淡入/淡出
                        # 不可见帧（如 t=0 时衬底卡片尚未出现）造成亮底误报死循环。
                        visible_bg = [
                            fp for fp, ft in bg_frames
                            if ft is None or _element_opacity_at(el, ft) >= 0.15
                        ]
                        sample_frames = visible_bg or [fp for fp, _ft in bg_frames]
                        for fp in sample_frames:
                            bg_rgb = _frame_median_rgb(fp, float(w), float(h), bbox)
                            if bg_rgb is None:
                                continue
                            r = contrast_against_bg_rgb(fg_raw, bg_rgb)
                            if r is not None:
                                ratios.append((r, rgb_to_hex(bg_rgb)))
                    elif style_bg_color:
                        r = wcag_contrast_ratio(fg_raw, style_bg_color)
                        if r is not None:
                            ratios.append((r, str(style_bg_color)))
                    elif bg_from_luma_rgb is not None:
                        r = contrast_against_bg_rgb(fg_raw, bg_from_luma_rgb)
                        if r is not None:
                            ratios.append((r, rgb_to_hex(bg_from_luma_rgb)))
                    if ratios:
                        worst_ratio, worst_bg = min(ratios, key=lambda item: item[0])
                        if worst_ratio < min_ratio:
                            _add_issue(
                                "low_contrast",
                                "readability",
                                3.0,
                                (
                                    f"元素 #{idx} 文字对比度不足 contrast={worst_ratio:.2f} < "
                                    f"{min_ratio:g}（font_color={fg_raw} 对背景 {worst_bg}）"
                                ),
                                "更换与背景对比度 >= 4.5 的文字颜色或增加深色/浅色底板",
                                extra={
                                    "element_index": idx,
                                    "contrast_ratio": round(worst_ratio, 2),
                                    "background": worst_bg,
                                },
                            )

            if _is_visible_element(el):
                bbox = _element_bbox(el, float(w), float(h))
                if bbox is not None:
                    all_bboxes.append((idx, el, bbox))
                    if etype == "text":
                        text_bboxes.append((idx, el, bbox))

        # 2b. 重叠检（文字-文字叠字优先 + 前景元素大重叠）
        for i in range(len(text_bboxes)):
            idx_a, _el_a, ba = text_bboxes[i]
            area_a = max(0.0, (ba[2] - ba[0]) * (ba[3] - ba[1]))
            for j in range(i + 1, len(text_bboxes)):
                idx_b, _el_b, bb = text_bboxes[j]
                area_b = max(0.0, (bb[2] - bb[0]) * (bb[3] - bb[1]))
                inter = _bbox_intersection_area(ba, bb)
                smaller = min(area_a, area_b)
                if smaller > 0 and inter / smaller > 0.2:
                    _add_issue(
                        "text_overlap",
                        "layout",
                        2.0,
                        f"文字元素 #{idx_a} 与 #{idx_b} 重叠（{inter / smaller:.0%}），会叠字",
                        "调整两段文字的 y/x 布局或分时展示，确保文字区域不重叠",
                        extra={"element_index": idx_a},
                    )
        for i in range(len(all_bboxes)):
            idx_a, el_a, ba = all_bboxes[i]
            ta = str(el_a.get("type") or "")
            if ta in _CONTAINER_TYPES:
                continue
            area_a = max(0.0, (ba[2] - ba[0]) * (ba[3] - ba[1]))
            for j in range(i + 1, len(all_bboxes)):
                idx_b, el_b, bb = all_bboxes[j]
                tb = str(el_b.get("type") or "")
                if tb in _CONTAINER_TYPES:
                    continue
                if ta == "text" and tb == "text":
                    continue
                if ta not in ("text", "counter", "image") or tb not in ("text", "counter", "image"):
                    continue
                area_b = max(0.0, (bb[2] - bb[0]) * (bb[3] - bb[1]))
                inter = _bbox_intersection_area(ba, bb)
                smaller = min(area_a, area_b)
                if smaller > 0 and inter / smaller > 0.5:
                    _add_issue(
                        "element_overlap",
                        "layout",
                        2.0,
                        f"元素 #{idx_a}（{ta}）与 #{idx_b}（{tb}）大面积重叠",
                        "调整布局区域，避免前景元素互相遮挡",
                        extra={"element_index": idx_a},
                    )

    # 3. 帧可见时的静止帧差检查
    static_diff = 0.0
    if len(valid_frames) >= 2:
        is_static, static_diff = _frames_are_static(valid_frames)
        if is_static:
            _add_issue(
                "static_frames",
                "aesthetic_harmony",
                2.0,
                f"连续抽帧几乎无差异（平均帧差 {static_diff:.2f}），动画可能静止/未生效",
                "检查关键帧与时间轴，确保至少存在可见的位移/缩放/透明度变化",
            )

    vlm_info: dict[str, Any] = {
        "mode": resolved_mode,
        "attempted": False,
        "used": False,
        "fallback": "",
        "error": "",
        "score": None,
        "verdict": "",
    }
    vlm_failed = False
    vlm_score: float | None = None

    # 4. VLM 多模态审片（仅 full_vlm + 有真实帧；失败必须回落确定性结果）
    if resolved_mode == "full_vlm" and bool(cfg.get("vlm_enabled", True)) and valid_frames:
        vlm_info["attempted"] = True
        vlm_payload, vlm_err = _call_vlm_sync(mg_def, valid_frames, cfg)
        if vlm_payload is None:
            vlm_info["error"] = vlm_err
            vlm_info["fallback"] = "deterministic"
        else:
            vlm_info["used"] = True
            vlm_info["score"] = vlm_payload.get("score")
            vlm_info["verdict"] = vlm_payload.get("verdict", "")
            raw_score = vlm_payload.get("score")
            if isinstance(raw_score, (int, float)):
                vlm_score = float(raw_score)
            for dim_name, dv in (vlm_payload.get("dimensions") or {}).items():
                if dim_name in dims and isinstance(dv, (int, float)):
                    dims[dim_name] = max(1.0, round(min(dims[dim_name], float(dv)), 2))
            for f in vlm_payload.get("findings") or []:
                if not isinstance(f, dict):
                    continue
                is_blocking = str(f.get("severity") or "").strip().lower() in (
                    "blocking", "error", "fatal", "high",
                )
                cat = str(f.get("category") or f.get("dimension") or "visual")
                dim = _dimension_for_category(cat)
                obs = str(
                    f.get("observation") or f.get("message") or f.get("detail") or "VLM 视觉缺陷"
                )
                code = str(f.get("code") or f"vlm_{cat}").strip().lower().replace(" ", "_")
                _add_issue(
                    code,
                    dim,
                    2.5 if is_blocking else 1.0,
                    obs[:240],
                    "按 VLM 视觉审片意见修正后重新抽帧复检",
                    severity="error" if is_blocking else "warning",
                    failure_id=str(f.get("failure_id") or _failure_id_for(code)),
                    extra={"source": "vlm", "frame": str(f.get("frame") or "")},
                )
            if vlm_payload.get("failed"):
                vlm_failed = True
                if not any(it.get("severity") == "error" for it in issues):
                    _add_issue(
                        "vlm_rejected",
                        "aesthetic_harmony",
                        2.5,
                        f"VLM 视觉审片未通过（score={raw_score}, verdict={vlm_payload.get('verdict')}）",
                        "按 VLM 视觉审片意见修正后重新抽帧复检",
                        extra={"source": "vlm"},
                    )
    elif resolved_mode == "full_vlm":
        vlm_info["fallback"] = "deterministic"
        vlm_info["error"] = "no valid frames" if not valid_frames else "vlm disabled"

    avg_score = round(sum(dims.values()) / len(dims), 2)
    final_score = round(min(avg_score, vlm_score), 2) if vlm_score is not None else avg_score
    has_error = any(it.get("severity") == "error" for it in issues)
    passed = (not has_error) and (not vlm_failed) and final_score >= 4.0
    if vlm_info["attempted"] and not vlm_info["used"]:
        vlm_info["verdict"] = "fallback_deterministic"

    repair_target = "none"
    if not passed:
        if any(
            it.get("code") in ("missing_image_src", "external_image_url_blocked") for it in issues
        ):
            repair_target = "scene_agent"
        else:
            repair_target = "stage_b"

    return {
        "passed": passed,
        "verdict": "pass" if passed else "fail",
        "score": final_score,
        "dimensions": dims,
        "issues": issues,
        "repair_target": repair_target,
        "checked_frames": len(valid_frames),
        "mode": resolved_mode,
        "vlm": vlm_info,
        "static_frame_diff": static_diff,
    }


class VisualJudgeTool(BaseTool):
    name = "visual_judge"
    capability = "visual_judge"
    permission_tier = "costly"
    dry_run_capable = True
    supported_agents: tuple[str, ...] = ("master", "material", "animation", "quality", "scene")
    description = "对渲染帧或结构化动画执行 5 维度视觉体检（确定性硬检 + 可选 VLM）并产出可执行修复定位（JudgeVerdict）"

    def __init__(
        self,
        *,
        vlm_evaluator: Optional[Callable[..., Awaitable[dict[str, Any]]]] = None,
    ) -> None:
        super().__init__()
        self._vlm_evaluator = vlm_evaluator

    async def execute(
        self,
        mg_def: Optional[dict[str, Any]] = None,
        texts: Optional[list[str]] = None,
        frame_paths: Optional[list[str]] = None,
        canvas_width: int = 1920,
        canvas_height: int = 1080,
        mode: Optional[str] = None,
        allow_opaque_background: Optional[bool] = None,
        min_contrast_ratio: Optional[float] = None,
        **kwargs: Any,
    ) -> ToolExecResult:
        verdict = evaluate_visual_rules(
            mg_def=mg_def,
            texts=texts,
            frame_paths=frame_paths,
            canvas_width=canvas_width,
            canvas_height=canvas_height,
            mode=mode,
            allow_opaque_background=allow_opaque_background,
            min_contrast_ratio=min_contrast_ratio,
            **kwargs,
        )
        if self._vlm_evaluator is not None and frame_paths:
            try:
                vlm_res = await self._vlm_evaluator(frame_paths=frame_paths, base_verdict=verdict)
                if isinstance(vlm_res, dict):
                    if isinstance(vlm_res.get("issues"), list):
                        verdict["issues"].extend(vlm_res["issues"])
                        if any(
                            isinstance(it, dict) and it.get("severity") == "error"
                            for it in vlm_res["issues"]
                        ):
                            verdict["passed"] = False
                    if isinstance(vlm_res.get("score"), (int, float)):
                        verdict["score"] = round(min(verdict["score"], float(vlm_res["score"])), 2)
                    if vlm_res.get("passed") is False:
                        verdict["passed"] = False
                        if verdict["repair_target"] == "none":
                            verdict["repair_target"] = str(vlm_res.get("repair_target") or "stage_b")
                    verdict["verdict"] = "pass" if verdict.get("passed") else "fail"
            except Exception:  # noqa: BLE001 — VLM 回调异常时保留确定性体检结果，不阻断流水线
                pass
        return ToolExecResult(
            status=ToolStatus.SUCCESS,
            tool_name=self.name,
            output=verdict,
        )

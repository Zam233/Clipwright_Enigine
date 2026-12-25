"""text-motion-core 的 MGDef 构建实现（插件侧）。"""

from __future__ import annotations

import copy
from typing import Any

#: MG 支持的文字关键帧属性（MGRenderer 白名单）
_TEXT_CSS = {
    "font_size", "font_color", "font_weight", "font_italic", "letter_spacing",
    "line_height", "text_shadow", "text_stroke", "border_radius",
}


from clipwright.animation.text_primitives import (
    char_width as _char_w,
    color as _color,
    style_has_user_shadow as _style_has_user_shadow,
    text_shadow as _text_shadow,
    tokens as _tokens,
)


def _normalize_coord(val: Any, span: int) -> Any:
    """将百分比或 px 坐标字符串（如 '18%', '120px'）转为画布像素，其余合法值保持原样。"""
    if isinstance(val, str):
        s = val.strip()
        if s.endswith("%"):
            try:
                pct = float(s[:-1].strip())
                return round(float(span) * pct / 100.0, 1)
            except (TypeError, ValueError):
                return val
        if s.lower().endswith("px"):
            try:
                return float(s[:-2].strip())
            except (TypeError, ValueError):
                return val
    return val


def _coord_key(v: Any) -> float | str:
    """几何去重键归一化：兼容 'center'/'top'/'120px'/数字/占位符。"""
    if v is None or v == "":
        return 0.0
    if isinstance(v, (int, float)):
        return round(float(v), 2)
    s = str(v).strip()
    if s.endswith("px"):
        s = s[:-2].strip()
    try:
        return round(float(s), 2)
    except (TypeError, ValueError):
        return str(v).strip()


def build_text_mgdef(
    mg_def: dict[str, Any],
    *,
    text: str,
    style: dict[str, Any],
    motion: dict[str, Any],
    width: int,
    height: int,
    display_sec: float,
) -> dict[str, Any]:
    """返回新的 MGDef：文字/样式/动效全部转成 MG HTML 可渲染结构。

    不支持的样式必须显式拒绝，不能静默降级成白字。
    """
    if any(k in style for k in ("texture", "torn")):
        raise ValueError("文字动画 MG 路径不支持纹理/撕纸；请用 text_effect_card")
    out = copy.deepcopy(mg_def)
    dur = round(max(0.1, float(display_sec)), 3)
    out["duration_sec"] = dur
    out["width"] = int(width)
    out["height"] = int(height)

    elements = [e for e in (out.get("elements") or []) if isinstance(e, dict)]
    text_elements = [e for e in elements if str(e.get("type")) == "text"]
    decorations = [e for e in elements if str(e.get("type")) != "text"]
    if not text_elements:
        text_elements = [{"type": "text", "content": text, "x": "center", "y": "center"}]

    # 文字内容以旁白/关键词为准，避免 LLM 的旧 content 覆盖；保留副文本元素 text_elements[1:]
    main = text_elements[0]
    extra_texts = text_elements[1:]
    if text:
        main["content"] = text
    fill_raw = style.get("fill")
    if isinstance(fill_raw, dict) and str(fill_raw.get("type")) == "gradient":
        colors = [_color(c, "#ffffff") for c in (fill_raw.get("colors") or [])]
        if len(colors) >= 2:
            main["text_gradient"] = True
            main["background"] = f"linear-gradient(90deg, {colors[0]}, {colors[1]})"
            main["font_color"] = colors[0]
        else:
            main["font_color"] = "#ffffff"
    else:
        main["font_color"] = _color(fill_raw, "#ffffff")
    main["font_size"] = max(8, float(style.get("font_size") or main.get("font_size") or 56))
    main["font_weight"] = "bold" if str(style.get("font_weight") or "") == "bold" else "normal"
    main["font_italic"] = bool(style.get("font_italic"))
    main["letter_spacing"] = float(style.get("letter_spacing") or 0)
    main["line_height"] = float(style.get("line_height") or 1.25)
    main["text_shadow"] = _text_shadow(style)
    if float(style.get("stroke_width") or 0) > 0:
        main["text_stroke"] = (
            f"{float(style['stroke_width']):g}px {_color(style.get('stroke_color'), '#000000')}"
        )
    # 带底板（尤其蓝色方块）的文字默认加投影；否则文字与底板同亮度会糊在一起。
    # 用户显式给 shadow 时保留用户值。
    try:
        _user_shadow = (float(style.get("shadow_blur") or 0) > 0
                        or abs(float(style.get("shadow_y") or 0)) > 0)
    except (TypeError, ValueError):
        _user_shadow = False
    if bool(style.get("box")) and not _user_shadow:
        main["text_shadow"] = "0 4px 10px rgba(0,0,0,0.78)"
    main["text_align"] = str(style.get("text_align") or main.get("text_align") or "center")

    # 仅在缺省/越界或显式 position=="top" 时覆盖坐标，保留多元素与 LLM 布局坐标
    if main.get("x") in (None, "", "bottom"):
        main["x"] = "center"
    else:
        main["x"] = _normalize_coord(main.get("x"), int(width))

    if style.get("position") == "top":
        main["y"] = round(float(height) * 0.18, 1)
    elif main.get("y") in (None, "", "bottom"):
        main["y"] = "center"
    else:
        main["y"] = _normalize_coord(main.get("y"), int(height))

    for sub in extra_texts:
        if sub.get("x") == "bottom":
            sub["x"] = "center"
        else:
            sub["x"] = _normalize_coord(sub.get("x"), int(width))
        if sub.get("y") == "bottom":
            sub["y"] = "center"
        else:
            sub["y"] = _normalize_coord(sub.get("y"), int(height))
        if "color" in sub:
            legacy_c = sub.pop("color")
            if legacy_c and not sub.get("font_color"):
                sub["font_color"] = _color(legacy_c, "#ffffff")

    existing_kfs = main.get("keyframes") if isinstance(main.get("keyframes"), list) else []
    has_custom_kfs = len(existing_kfs) >= 2 and (
        bool(out.get("text_meta") or out.get("text_animation"))
        or len(existing_kfs) >= 3
        or any(
            any(k not in ("time", "opacity") for k in kf)
            for kf in existing_kfs if isinstance(kf, dict)
        )
    )

    total_w = sum(_char_w(ch, main["font_size"]) for ch in text)
    motion_type = str(motion.get("type") or "fade_in").lower()
    raw_reveal = max(0.05, float(motion.get("reveal_sec") or 0.6))
    tail_out = min(0.2, round(dur * 0.2, 3))
    min_hold = min(0.1, round(dur * 0.2, 3))
    max_reveal = max(0.02, round(dur - tail_out - min_hold, 3))
    reveal = round(min(raw_reveal, max_reveal), 3)
    hold_end = round(max(reveal + 0.01, dur - tail_out), 3)
    tokenized = False
    if motion_type in ("typewriter", "word_by_word") and not extra_texts:
        tokenized = True
        tokens = _tokens(text, motion_type == "word_by_word")
        total_w = sum(_char_w(ch, main["font_size"]) for ch in text)
        x = max(24.0, (width - total_w) / 2)
        y = (height - float(main["font_size"])) / 2
        if style.get("position") == "top":
            y = round(float(height) * 0.18, 1)
        elif isinstance(main.get("y"), (int, float)):
            y = float(main["y"])
        elif str(main.get("y") or "").strip().lower() == "top":
            y = 20.0
        elif str(main.get("y") or "").strip().lower() == "bottom":
            y = max(20.0, float(height) - 60.0 - float(main["font_size"]))
        main["keyframes"] = []
        fade_step = min(0.12, round(max(0.02, dur * 0.2), 3))
        hold_tail = min(0.05, round(max(0.01, dur * 0.1), 3))
        max_tw_span = max(0.01, round(dur - fade_step - hold_tail - 0.01, 3))
        tw_reveal = min(raw_reveal, max_tw_span)
        for i, token in enumerate(tokens):
            el = copy.deepcopy(main)
            el["content"] = token
            el["x"] = round(x, 1)
            el["y"] = round(y, 1)
            el["text_align"] = "left"
            t0 = round(max(0.01, 0.01 + i * tw_reveal / max(1, len(tokens) - 1)), 3)
            t1 = round(min(dur - hold_tail, t0 + fade_step), 3)
            if t1 <= t0:
                t1 = round(min(dur - 0.005, t0 + 0.005), 3)
            el["keyframes"] = [
                {"time": 0.0, "opacity": 0},
                {"time": t0, "opacity": 0},
                {"time": t1, "opacity": 1},
                {"time": dur, "opacity": 1},
            ]
            decorations.append(el)
            x += sum(_char_w(ch, main["font_size"]) for ch in token)
        elements = decorations
    else:
        if not has_custom_kfs:
            if motion_type == "fade_out":
                fade_out_start = round(max(0.01, min(dur - 0.02, dur - reveal)), 3)
                kfs = [
                    {"time": 0.0, "opacity": 1},
                    {"time": fade_out_start, "opacity": 1},
                    {"time": dur, "opacity": 0},
                ]
            elif motion_type == "slide_in":
                kfs = [
                    {"time": 0.0, "opacity": 0, "translate_y": 80},
                    {"time": reveal, "opacity": 1, "translate_y": 0},
                    {"time": hold_end, "opacity": 1},
                    {"time": dur, "opacity": 0},
                ]
            elif motion_type == "scale_in":
                kfs = [
                    {"time": 0.0, "opacity": 0, "scale": 0.7},
                    {"time": reveal, "opacity": 1, "scale": 1.0},
                    {"time": hold_end, "opacity": 1, "scale": 1.0},
                    {"time": dur, "opacity": 0, "scale": 1.0},
                ]
            else:
                kfs = [
                    {"time": 0.0, "opacity": 0},
                    {"time": reveal, "opacity": 1},
                    {"time": hold_end, "opacity": 1},
                    {"time": dur, "opacity": 0},
                ]
            main["keyframes"] = kfs
        elements = [main] + extra_texts + decorations

    def _resolve_center_y() -> float:
        if style.get("position") == "top":
            return round(float(height) * 0.18, 1)
        my = main.get("y")
        if isinstance(my, (int, float)):
            return float(my)
        sy = str(my or "").strip().lower()
        if sy == "top":
            return round(20.0 + float(main["font_size"]) * 0.5, 1)
        if sy == "bottom":
            return round(float(height) - 60.0 - float(main["font_size"]) * 0.5, 1)
        try:
            return float(sy)
        except (TypeError, ValueError):
            return float(height) / 2.0

    def _resolve_shape_x(shape_w: float, pad: float = 0.0) -> float:
        mx = main.get("x")
        if isinstance(mx, (int, float)):
            return round(float(mx) - pad, 1)
        sx = str(mx or "center").strip().lower()
        if sx == "left":
            return round(20.0 - pad, 1)
        if sx == "right":
            return round(max(0.0, float(width) - 20.0 - shape_w), 1)
        if sx == "center":
            return round((float(width) - shape_w) / 2.0, 1)
        try:
            return round(float(sx) - pad, 1)
        except (TypeError, ValueError):
            return round((float(width) - shape_w) / 2.0, 1)

    center_y = _resolve_center_y()

    # 扩展动效：glitch / neon / highlight（仅无自定义关键帧时补模板关键帧）
    if motion_type == "glitch":
        if not _user_shadow:
            main["text_shadow"] = "3px 0 #ff2a50, -3px 0 #00e5ff, 0 0 14px #ffffff"
        if not has_custom_kfs:
            g_scale = min(1.0, (dur * 0.55) / 0.24)
            g1 = round(max(0.01, 0.08 * g_scale), 3)
            g2 = round(max(g1 + 0.01, 0.16 * g_scale), 3)
            g3 = round(max(g2 + 0.01, 0.24 * g_scale), 3)
            g4 = round(max(g3 + 0.01, dur - tail_out), 3)
            glitch_kfs = [
                {"time": 0.0, "opacity": 0, "translate_x": -8},
                {"time": g1, "opacity": 1, "translate_x": 6},
                {"time": g2, "opacity": 0.5, "translate_x": -4},
                {"time": g3, "opacity": 1, "translate_x": 0},
            ]
            if g4 < dur:
                glitch_kfs.append({"time": g4, "opacity": 1, "translate_x": 0})
            glitch_kfs.append({"time": dur, "opacity": 0})
            main["keyframes"] = glitch_kfs
    elif motion_type == "neon":
        if not _user_shadow:
            main["text_shadow"] = (
                "0 0 6px #00e5ff, 0 0 14px #00e5ff, 0 0 28px #00e5ff, 0 0 42px #ff2a50"
            )
        if not has_custom_kfs:
            n1 = round(min(0.2, dur * 0.35), 3)
            n2 = round(max(n1 + 0.01, dur - tail_out), 3)
            neon_kfs = [
                {"time": 0.0, "opacity": 0},
                {"time": n1, "opacity": 1},
            ]
            if n2 < dur:
                neon_kfs.append({"time": n2, "opacity": 1})
            neon_kfs.append({"time": dur, "opacity": 0})
            main["keyframes"] = neon_kfs
    elif motion_type == "highlight":
        # 高亮文字必须和黄色条有分离感：默认给文字加一层向下投影。
        # 用户显式给了非零 shadow 时保留用户值，不被默认覆盖。
        try:
            _has_user_shadow = (float(style.get("shadow_blur") or 0) > 0
                                or abs(float(style.get("shadow_y") or 0)) > 0)
        except (TypeError, ValueError):
            _has_user_shadow = False
        if not _has_user_shadow:
            main["text_shadow"] = "0 4px 10px rgba(0,0,0,0.78)"
        # 黄色高亮条：置于文字下方，宽度从 0 扫到全文（对齐 main 的垂直位置）
        has_hl = any(
            isinstance(d, dict) and d.get("type") == "shape"
            and str(d.get("background") or "").lower().startswith("#ffd400")
            for d in decorations
        )
        if not has_hl:
            hl = {
                "type": "shape", "shape": "rect",
                "x": _resolve_shape_x(total_w),
                "y": round(center_y + main["font_size"] * 0.05, 1),
                "width": total_w, "height": main["font_size"] * 0.45,
                "background": "#ffd400cc", "border_radius": 3,
                "keyframes": [
                    {"time": 0.0, "opacity": 0, "width": 0},
                    {"time": reveal, "opacity": 1, "width": total_w},
                    {"time": dur, "opacity": 1, "width": total_w},
                ],
            }
            decorations.append(hl)

    # 重建 element 列表：保留副文本元素与 decorations
    elements = decorations if tokenized else [main] + extra_texts + decorations
    if motion_type == "highlight":
        elements = [e for e in elements if e.get("type") == "shape"] + [e for e in elements if e.get("type") != "shape"]

    # 圆角底板：前置 shape（对齐 main 垂直位置）
    if style.get("box"):
        pad_x = float(style.get("box_padding_x") or 18)
        pad_y = float(style.get("box_padding_y") or 8)
        text_w = sum(_char_w(ch, main["font_size"]) for ch in text) + pad_x * 2
        text_h = main["font_size"] + pad_y * 2
        bg = {
            "type": "shape", "shape": "rect",
            "x": _resolve_shape_x(text_w, pad_x),
            "y": round(center_y - text_h / 2, 1),
            "width": text_w, "height": text_h,
            "background": _color(style.get("box_color"), "#000000aa"),
            "border_radius": float(style.get("box_radius") or 6),
            "keyframes": [
                {"time": 0.0, "opacity": 1},
                {"time": dur, "opacity": 1},
            ],
        }
        elements = [bg] + elements

    # 重建时 base 里可能已有旧底板/旧装饰；再追加会叠出多个半透明黑块，
    # 后续 shape 盖在文字上导致文字发灰。按几何/颜色去重（文本元素不参与）。
    _seen: set[tuple] = set()
    _deduped: list[dict] = []
    for _el in elements:
        if not isinstance(_el, dict) or _el.get("type") == "text":
            _deduped.append(_el)
            continue
        _key = (
            str(_el.get("type")), str(_el.get("shape")),
            _coord_key(_el.get("x")), _coord_key(_el.get("y")),
            _coord_key(_el.get("width")), _coord_key(_el.get("height")),
            str(_el.get("background") or ""), str(_el.get("color") or ""),
            str((_el.get("props") or {}).get("color") or ""),
            str((_el.get("props") or {}).get("width") or ""),
            str((_el.get("props") or {}).get("height") or ""),
        )
        if _key in _seen:
            continue
        _seen.add(_key)
        _deduped.append(_el)
    out["elements"] = _deduped
    return out


def render_text_mg_html(mg_def: dict[str, Any], *, width: int, height: int,
                        fps: float = 30.0) -> str:
    from clipwright.animation.mg_renderer import MGRenderer
    return MGRenderer.render(mg_def, params={}, width=width, height=height, fps=fps)


class CoreMotionProvider:
    """一个基础动效 provider；id 决定 motion 语义。"""

    def __init__(self, motion_id: str, version: str = "1.0.0"):
        self.id = motion_id
        self.version = version

    def capabilities(self) -> dict:
        return {"motions": [self.id], "preview": "exact",
                "fidelity": "exact", "schema": 1,
                "required_style_fields": ["font_size", "fill", "text_shadow"]}

    def supports(self, *, text: str, style: dict, motion: dict) -> bool:
        return str(motion.get("type") or "") == self.id

    def plan(self, request):
        motion = dict(request.motion)
        motion["type"] = self.id
        mg_def = build_text_mgdef(
            request.base_mg_def or {}, text=request.text, style=request.style,
            motion=motion, width=request.width, height=request.height,
            display_sec=request.duration_sec,
        )
        from clipwright.animation.text_engine import MotionPlan
        return MotionPlan(mg_def=mg_def, provider_id=self.id,
                          provider_version=self.version, fidelity="exact", preview_ops=[])


def providers() -> list[CoreMotionProvider]:
    return [CoreMotionProvider(m) for m in (
        "fade_in", "fade_out", "slide_in", "scale_in",
        "typewriter", "word_by_word", "highlight", "glitch", "neon",
    )]

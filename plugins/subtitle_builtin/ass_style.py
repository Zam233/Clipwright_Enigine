"""ASS 样式与 FFmpeg 烧录滤镜生成（plugins/subtitle_builtin，消费 visual_direction）。"""

from __future__ import annotations

from typing import Any, Optional

from .codec import _sec_to_ass_time


def _hex_to_ass_bgr(hex_color: str, default: str = "&H00FFFFFF") -> str:
    raw = str(hex_color or "").strip().lstrip("#")
    if len(raw) == 3:
        raw = "".join(ch * 2 for ch in raw)
    if len(raw) != 6:
        return default
    try:
        r, g, b = raw[0:2].upper(), raw[2:4].upper(), raw[4:6].upper()
        int(raw, 16)
        return f"&H00{b}{g}{r}"
    except ValueError:
        return default


def resolve_ass_style_params(
    *,
    visual_direction: Optional[dict[str, Any]] = None,
    plan: Optional[dict[str, Any]] = None,
    scene_id: Optional[str] = None,
    style_overrides: Optional[dict[str, Any]] = None,
) -> dict[str, Any]:
    """统一通过 `resolve_visual_direction()` 解析字幕字体、文字色与描边色。"""
    from clipwright.schema.requirements import resolve_visual_direction

    resolved = resolve_visual_direction(
        brief_prefs=visual_direction if isinstance(visual_direction, dict) else None,
        plan=plan,
        scene_id=scene_id,
    )
    vd = resolved["visual_direction"]
    palette = vd.get("color_palette") or {}
    typo = vd.get("typography") or {}
    ov = dict(style_overrides or {})

    font_name = str(ov.get("font_name") or typo.get("caption_font") or typo.get("heading_font") or "Noto Sans SC")
    font_size = int(ov.get("font_size") or 48)
    text_hex = str(ov.get("font_color") or palette.get("caption_text") or "#FFFFFF")
    stroke_hex = str(ov.get("stroke_color") or palette.get("caption_stroke") or "#111827")
    outline = float(ov.get("stroke_width", 2.0))

    return {
        "font_name": font_name,
        "font_size": font_size,
        "font_color_hex": text_hex,
        "stroke_color_hex": stroke_hex,
        "primary_ass_color": _hex_to_ass_bgr(text_hex, "&H00FFFFFF"),
        "outline_ass_color": _hex_to_ass_bgr(stroke_hex, "&H00111827"),
        "outline_width": outline,
        "alignment": int(ov.get("alignment") or 2),
        "margin_v": int(ov.get("margin_v") or 48),
        "applied_layers": resolved.get("applied_layers", []),
    }


def build_ass_document(
    segments: list[dict[str, Any]],
    *,
    visual_direction: Optional[dict[str, Any]] = None,
    plan: Optional[dict[str, Any]] = None,
    scene_id: Optional[str] = None,
    style_overrides: Optional[dict[str, Any]] = None,
    play_res_x: int = 1920,
    play_res_y: int = 1080,
) -> str:
    """生成完整 ASS 字幕文档（供 render.py 烧录或导出）。"""
    sp = resolve_ass_style_params(
        visual_direction=visual_direction,
        plan=plan,
        scene_id=scene_id,
        style_overrides=style_overrides,
    )
    lines = [
        "[Script Info]",
        "ScriptType: v4.00+",
        f"PlayResX: {int(play_res_x)}",
        f"PlayResY: {int(play_res_y)}",
        "ScaledBorderAndShadow: yes",
        "",
        "[V4+ Styles]",
        "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding",
        (
            f"Style: Default,{sp['font_name']},{sp['font_size']},"
            f"{sp['primary_ass_color']},&H000000FF,{sp['outline_ass_color']},&H80000000,"
            f"0,0,0,0,100,100,0,0,1,{sp['outline_width']},0,{sp['alignment']},40,40,{sp['margin_v']},1"
        ),
        "",
        "[Events]",
        "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text",
    ]
    for seg in segments:
        s = _sec_to_ass_time(float(seg.get("start_sec", 0.0)))
        e = _sec_to_ass_time(float(seg.get("end_sec", 0.0)))
        txt = str(seg.get("text") or "").replace("\r\n", "\n").replace("\n", "\\N")
        if txt:
            lines.append(f"Dialogue: 0,{s},{e},Default,,0,0,0,,{txt}")
    return "\n".join(lines) + "\n"

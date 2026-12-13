"""ASS 样式与 FFmpeg 烧录滤镜生成（plugins/subtitle_builtin）。

完整支持：
- SubtitleProductionConfig：总开关、字体/字重/字号/每行最大字数、字色/描边(含rgba)/描边宽、
  位置预设(bottom/high/top) + Y偏移、双语(Style: Bilingual)、关键词高亮(换色+放大)、
  逐字高亮(标准卡拉OK \\kf 标签 + 未读压暗 SecondaryColour)
- ChapterProductionConfig：章节标签(Style: ChapterTag)
"""

from __future__ import annotations

import re
from typing import Any, Optional

from .codec import _sec_to_ass_time

_RGBA_RE = re.compile(
    r"rgba?\(\s*(\d{1,3})\s*,\s*(\d{1,3})\s*,\s*(\d{1,3})(?:\s*,\s*([0-9]*\.?[0-9]+))?\s*\)",
    re.IGNORECASE,
)


def _color_to_ass_abgr(color: str, default: str = "&H00FFFFFF", *, override_alpha: Optional[float] = None) -> str:
    """将 #RGB / #RRGGBB / #RRGGBBAA / rgba(r,g,b,a) 转换为 ASS &HAABBGGRR（00=不透明, FF=全透）。"""
    raw = str(color or "").strip()
    r = g = b = 255
    alpha = 1.0
    matched = False

    m = _RGBA_RE.fullmatch(raw)
    if m:
        r = max(0, min(255, int(m.group(1))))
        g = max(0, min(255, int(m.group(2))))
        b = max(0, min(255, int(m.group(3))))
        if m.group(4) is not None:
            alpha = max(0.0, min(1.0, float(m.group(4))))
        matched = True
    else:
        hex_raw = raw.lstrip("#")
        if len(hex_raw) == 3:
            hex_raw = "".join(ch * 2 for ch in hex_raw)
        if len(hex_raw) in (6, 8):
            try:
                r = int(hex_raw[0:2], 16)
                g = int(hex_raw[2:4], 16)
                b = int(hex_raw[4:6], 16)
                if len(hex_raw) == 8:
                    alpha = int(hex_raw[6:8], 16) / 255.0
                matched = True
            except ValueError:
                matched = False

    if not matched:
        return default
    if override_alpha is not None:
        alpha = max(0.0, min(1.0, float(override_alpha)))
    ass_alpha = int(round((1.0 - alpha) * 255))
    return f"&H{ass_alpha:02X}{b:02X}{g:02X}{r:02X}"


def _hex_to_ass_bgr(hex_color: str, default: str = "&H00FFFFFF") -> str:
    return _color_to_ass_abgr(hex_color, default=default)


def _wrap_ass_text(text: str, max_chars: int) -> str:
    """按每行最大字数折行（尽量在标点或空格处断行）。"""
    clean = str(text or "").replace("\r\n", "\n").strip()
    if not clean:
        return ""
    limit = max(8, int(max_chars or 18))
    lines: list[str] = []
    for para in clean.split("\n"):
        cur = para.strip()
        while len(cur) > limit:
            cut = limit
            for sep in ("，", ",", "、", " ", "。", "！", "？", ";", "；"):
                pos = cur.rfind(sep, max(4, limit // 2), limit + 1)
                if pos > 0:
                    cut = pos + 1
                    break
            lines.append(cur[:cut].strip())
            cur = cur[cut:].strip()
        if cur:
            lines.append(cur)
    return "\\N".join(lines)


def _apply_keyword_highlight(
    text: str,
    keywords: list[dict[str, Any]],
    *,
    kw_ass_color: str,
    kw_scale_pct: int,
    max_chars: int,
) -> str:
    """将关键词区间注入 ASS 内联样式覆写（换色 + 放大）。"""
    raw = str(text or "").replace("\r\n", "\n").strip()
    if not raw or not keywords:
        return _wrap_ass_text(raw, max_chars)

    spans: list[tuple[int, int]] = []
    for kw in keywords:
        if not isinstance(kw, dict):
            continue
        s = kw.get("start")
        e = kw.get("end")
        kw_text = str(kw.get("text") or "").strip()
        if isinstance(s, int) and isinstance(e, int) and 0 <= s < e <= len(raw):
            spans.append((s, e))
        elif kw_text:
            pos = raw.find(kw_text)
            if pos >= 0:
                spans.append((pos, pos + len(kw_text)))

    if not spans:
        return _wrap_ass_text(raw, max_chars)

    # 去重叠并按起点排序
    spans.sort(key=lambda x: (x[0], -(x[1] - x[0])))
    merged: list[tuple[int, int]] = []
    for s, e in spans:
        if not merged or s >= merged[-1][1]:
            merged.append((s, e))

    # 仅取有效 BGR 6 位用于 \c&HBBGGRR&
    bgr6 = kw_ass_color[4:10] if len(kw_ass_color) >= 10 else "15CCFA"
    parts: list[str] = []
    cursor = 0
    for s, e in merged:
        if s > cursor:
            parts.append(raw[cursor:s])
        parts.append(f"{{\\c&H{bgr6}&\\fscx{kw_scale_pct}\\fscy{kw_scale_pct}}}{raw[s:e]}{{\\r}}")
        cursor = e
    if cursor < len(raw):
        parts.append(raw[cursor:])
    return "".join(parts).replace("\n", "\\N")


def _apply_word_karaoke(text: str, words: list[dict[str, Any]], *, fallback_duration_sec: float) -> str:
    """生成标准 ASS 卡拉 OK 渐进标签 {\\kf<cs>}词（未读淡色、已读亮起）。"""
    valid = [w for w in (words or []) if isinstance(w, dict) and str(w.get("word") or "")]
    if not valid:
        raw = str(text or "").strip()
        if not raw:
            return ""
        total_cs = max(10, int(round(max(0.2, fallback_duration_sec) * 100)))
        per_cs = max(2, total_cs // max(1, len(raw)))
        return "".join(f"{{\\kf{per_cs}}}{ch}" for ch in raw)

    parts: list[str] = []
    for item in valid:
        w = str(item.get("word") or "")
        s = float(item.get("start_sec", 0.0) or 0.0)
        e = float(item.get("end_sec", s + 0.15) or (s + 0.15))
        cs = max(2, int(round(max(0.02, e - s) * 100)))
        parts.append(f"{{\\kf{cs}}}{w}")
    return "".join(parts)


def resolve_ass_style_params(
    *,
    visual_direction: Optional[dict[str, Any]] = None,
    plan: Optional[dict[str, Any]] = None,
    scene_id: Optional[str] = None,
    style_overrides: Optional[dict[str, Any]] = None,
    subtitle_config: Optional[dict[str, Any]] = None,
    chapter_config: Optional[dict[str, Any]] = None,
) -> dict[str, Any]:
    """统一解析字幕与章节 ASS 样式参数（SubtitleProductionConfig 优先，visual_direction 兜底）。"""
    from clipwright.schema.requirements import resolve_visual_direction

    resolved = resolve_visual_direction(
        brief_prefs=visual_direction if isinstance(visual_direction, dict) else None,
        plan=plan,
        scene_id=scene_id,
    )
    vd = resolved["visual_direction"]
    palette = vd.get("color_palette") or {}
    typo = vd.get("typography") or {}
    cfg = dict(subtitle_config or {})
    if not cfg and isinstance(plan, dict) and isinstance(plan.get("subtitle_config"), dict):
        cfg = dict(plan["subtitle_config"])
    chap = dict(chapter_config or {})
    if not chap and isinstance(plan, dict) and isinstance(plan.get("chapter_config"), dict):
        chap = dict(plan["chapter_config"])
    ov = dict(style_overrides or {})

    enabled = bool(cfg.get("enabled", True))
    font_name = str(
        ov.get("font_name")
        or cfg.get("font_family")
        or typo.get("caption_font")
        or typo.get("heading_font")
        or "Noto Sans SC"
    )
    font_weight = int(ov.get("font_weight") or cfg.get("font_weight") or 700)
    bold_flag = -1 if font_weight >= 600 else 0
    font_size = int(ov.get("font_size") or cfg.get("font_size") or 60)
    max_chars_per_line = int(ov.get("max_chars_per_line") or cfg.get("max_chars_per_line") or 18)

    text_hex = str(ov.get("font_color") or cfg.get("font_color") or palette.get("caption_text") or "#FFFFFF")
    stroke_raw = str(
        ov.get("stroke_color")
        or cfg.get("stroke_color")
        or palette.get("caption_stroke")
        or "rgba(14, 20, 16, 0.9)"
    )
    outline = float(ov.get("stroke_width", cfg.get("stroke_width", 2.0)))

    position = str(ov.get("position") or cfg.get("position") or "bottom").lower()
    offset_y_px = int(ov.get("offset_y_px", cfg.get("offset_y_px", 0)) or 0)
    if position == "top":
        alignment = 8
        margin_v = max(16, min(900, 64 + offset_y_px))
    elif position == "high":
        alignment = 2
        margin_v = max(16, min(900, 200 - offset_y_px))
    else:
        alignment = int(ov.get("alignment") or 2)
        margin_v = max(16, min(900, int(ov.get("margin_v") or 48) - offset_y_px))

    bilingual_lang = str(cfg.get("bilingual_lang") or "off").lower()
    bilingual_font_scale = float(cfg.get("bilingual_font_scale", 0.72) or 0.72)
    bilingual_font_size = max(16, int(round(font_size * bilingual_font_scale)))
    bilingual_margin_v = (
        margin_v + font_size + 14 if position == "top" else max(12, margin_v - bilingual_font_size - 8)
    )

    keyword_highlight = bool(cfg.get("keyword_highlight", False))
    keyword_color = str(cfg.get("keyword_color") or "#FACC15")
    keyword_scale_pct = int(round(float(cfg.get("keyword_scale", 1.15) or 1.15) * 100))

    word_highlight = bool(cfg.get("word_highlight", False))
    word_highlight_color = str(cfg.get("word_highlight_color") or "#4ADE80")
    word_dim_opacity = float(cfg.get("word_dim_opacity", 0.55) or 0.55)

    primary_ass = (
        _color_to_ass_abgr(word_highlight_color, "&H0080DE4A")
        if word_highlight
        else _color_to_ass_abgr(text_hex, "&H00FFFFFF")
    )
    secondary_ass = (
        _color_to_ass_abgr(text_hex, "&H73FFFFFF", override_alpha=word_dim_opacity)
        if word_highlight
        else "&H000000FF"
    )

    chapter_tag_enabled = bool(chap.get("chapter_tag_enabled", False))
    chapter_tag_position = str(chap.get("chapter_tag_position") or "top_left").lower()
    chapter_tag_alignment = 9 if chapter_tag_position == "top_right" else 7

    return {
        "enabled": enabled,
        "font_name": font_name,
        "font_weight": font_weight,
        "bold": bold_flag,
        "font_size": font_size,
        "max_chars_per_line": max_chars_per_line,
        "font_color_hex": text_hex,
        "stroke_color_hex": stroke_raw,
        "primary_ass_color": primary_ass,
        "secondary_ass_color": secondary_ass,
        "outline_ass_color": _color_to_ass_abgr(stroke_raw, "&H1910140E"),
        "outline_width": outline,
        "position": position,
        "offset_y_px": offset_y_px,
        "alignment": alignment,
        "margin_v": margin_v,
        "bilingual_lang": bilingual_lang,
        "bilingual_font_size": bilingual_font_size,
        "bilingual_margin_v": bilingual_margin_v,
        "keyword_highlight": keyword_highlight,
        "keyword_ass_color": _color_to_ass_abgr(keyword_color, "&H0015CCFA"),
        "keyword_scale_pct": keyword_scale_pct,
        "word_highlight": word_highlight,
        "chapter_tag_enabled": chapter_tag_enabled,
        "chapter_tag_alignment": chapter_tag_alignment,
        "chapter_card_enabled": bool(chap.get("chapter_card_enabled", True)),
        "applied_layers": resolved.get("applied_layers", []),
    }


def build_ass_document(
    segments: list[dict[str, Any]],
    *,
    visual_direction: Optional[dict[str, Any]] = None,
    plan: Optional[dict[str, Any]] = None,
    scene_id: Optional[str] = None,
    style_overrides: Optional[dict[str, Any]] = None,
    subtitle_config: Optional[dict[str, Any]] = None,
    chapter_config: Optional[dict[str, Any]] = None,
    play_res_x: int = 1920,
    play_res_y: int = 1080,
) -> str:
    """生成完整 ASS 字幕与章节标签文档（供 render.py 烧录或导出）。"""
    sp = resolve_ass_style_params(
        visual_direction=visual_direction,
        plan=plan,
        scene_id=scene_id,
        style_overrides=style_overrides,
        subtitle_config=subtitle_config,
        chapter_config=chapter_config,
    )
    chap_cfg = dict(chapter_config or {})
    if not chap_cfg and isinstance(plan, dict) and isinstance(plan.get("chapter_config"), dict):
        chap_cfg = dict(plan["chapter_config"])
    chapters = list(chap_cfg.get("chapters") or [])

    if not sp["enabled"] and not (sp["chapter_tag_enabled"] and chapters):
        return ""

    styles = [
        (
            f"Style: Default,{sp['font_name']},{sp['font_size']},"
            f"{sp['primary_ass_color']},{sp['secondary_ass_color']},{sp['outline_ass_color']},&H80000000,"
            f"{sp['bold']},0,0,0,100,100,0,0,1,{sp['outline_width']},0,{sp['alignment']},40,40,{sp['margin_v']},1"
        ),
    ]
    if sp["bilingual_lang"] != "off":
        bilingual_primary = _color_to_ass_abgr(sp["font_color_hex"], "&H00FFFFFF", override_alpha=0.92)
        styles.append(
            f"Style: Bilingual,{sp['font_name']},{sp['bilingual_font_size']},"
            f"{bilingual_primary},&H000000FF,{sp['outline_ass_color']},&H80000000,"
            f"0,0,0,0,100,100,0,0,1,{max(1.0, sp['outline_width'] * 0.85):.1f},0,"
            f"{sp['alignment']},40,40,{sp['bilingual_margin_v']},1"
        )
    if sp["chapter_tag_enabled"] and chapters:
        styles.append(
            f"Style: ChapterTag,{sp['font_name']},{max(24, int(sp['font_size'] * 0.52))},"
            f"&H00FFFFFF,&H000000FF,&H40000000,&H990E101A,"
            f"-1,0,0,0,100,100,0,0,3,6,0,{sp['chapter_tag_alignment']},48,48,36,1"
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
        *styles,
        "",
        "[Events]",
        "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text",
    ]

    if sp["enabled"]:
        bilingual_lang = sp["bilingual_lang"]
        for seg in segments:
            start_f = float(seg.get("start_sec", 0.0) or 0.0)
            end_f = float(seg.get("end_sec", start_f + 0.5) or (start_f + 0.5))
            s = _sec_to_ass_time(start_f)
            e = _sec_to_ass_time(end_f)
            raw_text = str(seg.get("text") or "").strip()
            if not raw_text:
                continue
            meta = seg.get("metadata") if isinstance(seg.get("metadata"), dict) else {}
            words = seg.get("words") or meta.get("words") or []
            keywords = seg.get("keywords") or meta.get("keywords") or []

            if sp["word_highlight"]:
                ass_txt = _apply_word_karaoke(raw_text, words, fallback_duration_sec=max(0.2, end_f - start_f))
            elif sp["keyword_highlight"] and keywords:
                ass_txt = _apply_keyword_highlight(
                    raw_text,
                    keywords,
                    kw_ass_color=sp["keyword_ass_color"],
                    kw_scale_pct=sp["keyword_scale_pct"],
                    max_chars=sp["max_chars_per_line"],
                )
            else:
                ass_txt = _wrap_ass_text(raw_text, sp["max_chars_per_line"])

            if ass_txt:
                lines.append(f"Dialogue: 0,{s},{e},Default,,0,0,0,,{ass_txt}")

            if bilingual_lang != "off":
                bilingual_map = seg.get("bilingual") or meta.get("bilingual") or {}
                bi_text = str(bilingual_map.get(bilingual_lang) or "").strip() if isinstance(bilingual_map, dict) else ""
                if bi_text:
                    bi_ass = _wrap_ass_text(bi_text, max(24, sp["max_chars_per_line"] * 2))
                    lines.append(f"Dialogue: 0,{s},{e},Bilingual,,0,0,0,,{bi_ass}")

    if sp["chapter_tag_enabled"] and chapters:
        for ch in chapters:
            if not isinstance(ch, dict):
                continue
            title = str(ch.get("title") or "").strip()
            c_start = float(ch.get("start_sec", 0.0) or 0.0)
            c_end = float(ch.get("end_sec", 0.0) or 0.0)
            if not title or c_end <= c_start:
                continue
            lines.append(
                f"Dialogue: 1,{_sec_to_ass_time(c_start)},{_sec_to_ass_time(c_end)},"
                f"ChapterTag,,0,0,0,,{title}"
            )

    return "\n".join(lines) + "\n"

"""全片导演视觉宪法（Style Bible）— M3 B3.1。

Style Bible 在逐幕生成动画之前锁定一部成片唯一的视觉语法：
- ``palette``：主色/辅色/强调色与高对比前景/背景（WCAG AA >= 4.5）；
- ``typography``：标题/正文字体栈、字重与字号比例；
- ``background``：底色与底纹模式（solid / gradient / grid / paper_grain 等）；
- ``motion``：动效曲线性格与幕间转场语法；
- ``scene_style(i)``：任意幕返回完全一致的全片视觉 token，保证 20–50 幕画风统一。

合成来源优先级：
1. 调用方显式提供的 ``palette`` / ``motion`` / ``typography`` / ``background``；
2. ``EffectiveCreativeBlueprint`` / CSS ``VisualStyleTheme`` 的 tokens；
3. 内置视频视觉主题（``editorial_dark_gold`` / ``warm_paper_handdrawn`` 等）；
4. ``AnimationStyleGuide``（genre + motion_temperament）补充动效性格。

整个模块保持确定性：相同输入永远得到相同输出；绝不硬编码 ``#111111`` 劫持
Persona 配色，也不会因为幕数（15 / 20 / 22 / 50）变化而漂移色板。
"""

from __future__ import annotations

import copy
import re
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from clipwright.utils.color_contrast import (
    parse_color,
    relative_luminance,
    rgb_to_hex,
    wcag_contrast_ratio,
)

DEFAULT_VISUAL_THEME_ID = "editorial_dark_gold"

_DEFAULT_SCALE: dict[str, float] = {
    "title": 1.0,
    "heading": 0.72,
    "body": 0.5,
    "caption": 0.36,
}

#: 视频类型 → 默认视觉主题（仅在没有显式 blueprint / Persona 覆盖时使用）
_CATEGORY_DEFAULT_THEMES: dict[str, str] = {
    "knowledge_longform": "editorial_dark_gold",
    "talking_head": "clean_studio_pop",
    "explainer_animation": "warm_paper_handdrawn",
    "cinematic_story": "cinema_amber_noir",
    "lyric_mv": "cinema_amber_noir",
    "digital_review": "tech_slate_cyan",
    "kichiku_fastcut": "vibe_obsidian_wire",
    "vlog_daily": "clean_studio_pop",
    "shortform_category": "clean_studio_pop",
    "gaming_category": "tech_slate_cyan",
    "news_category": "editorial_dark_gold",
    "tutorial_category": "tech_slate_cyan",
}

#: 内置主题的确定性 Style Bible 规格。数值与 CSS VisualStyleTheme 对齐，
#: 其中 ``warm_paper_handdrawn`` 按产品要求锁定 #f5efe6 暖纸底色与深色高对比文字。
_THEME_SPECS: dict[str, dict[str, Any]] = {
    "editorial_dark_gold": {
        "name": "黑金学术杂志",
        "palette": {
            "background": "#0f1115",
            "surface": "#181b22",
            "text": "#f4f1ea",
            "primary": "#e6c17a",
            "accent": "#d97736",
            "secondary": "#9ca3af",
            "muted": "#b7bdc8",
            "border": "#2d313b",
        },
        "typography": {
            "font_family": "'Noto Sans SC', 'PingFang SC', sans-serif",
            "heading_family": "'Noto Serif SC', 'Source Han Serif SC', serif",
            "body_family": "'Noto Sans SC', 'PingFang SC', sans-serif",
            "caption_family": "'JetBrains Mono', monospace",
            "weight": 600,
            "body_weight": 400,
            "scale": dict(_DEFAULT_SCALE),
        },
        "background": {
            "mode": "paper_grain",
            "pattern": "paper_grain",
            "color": "#0f1115",
            "gradient": ["#0f1115", "#181b22"],
            "gradient_angle": 135,
            "texture": "subtle-editorial-grain",
            "texture_opacity": 0.08,
        },
        "motion": {
            "curve_personality": "crisp_editorial",
            "curve": "ease-out",
            "easing": "cubic-bezier(0.16, 1, 0.3, 1)",
            "transition": "dissolve",
            "transition_grammar": "cut_on_idea_dissolve_on_chapter",
            "transition_duration_sec": 0.35,
            "stagger_ms": 60,
            "tempo": "measured",
        },
    },
    "warm_paper_handdrawn": {
        "name": "暖纸手绘白板",
        "palette": {
            "background": "#f5efe6",
            "surface": "#fffdf8",
            "text": "#1e293b",
            "primary": "#1e293b",
            "accent": "#e86a33",
            "secondary": "#4f8a6e",
            "muted": "#6e655c",
            "border": "#ded5c5",
        },
        "typography": {
            "font_family": "'Noto Sans SC', 'PingFang SC', sans-serif",
            "heading_family": "'LXGW WenKai', 'Noto Serif SC', serif",
            "body_family": "'Noto Sans SC', 'PingFang SC', sans-serif",
            "caption_family": "'Noto Sans SC', sans-serif",
            "weight": 700,
            "body_weight": 500,
            "scale": dict(_DEFAULT_SCALE),
        },
        "background": {
            "mode": "paper_grain",
            "pattern": "paper_grain",
            "color": "#f5efe6",
            "gradient": ["#f5efe6", "#ebe2d4"],
            "gradient_angle": 135,
            "texture": "warm-paper-fiber",
            "texture_opacity": 0.10,
        },
        "motion": {
            "curve_personality": "gentle_handdrawn",
            "curve": "ease-out",
            "easing": "cubic-bezier(0.22, 1, 0.36, 1)",
            "transition": "wipe",
            "transition_grammar": "paper_wipe_between_scenes",
            "transition_duration_sec": 0.45,
            "stagger_ms": 80,
            "tempo": "gentle_draw",
        },
    },
    "vibe_obsidian_wire": {
        "name": "墨黑骨白 Vibe",
        "palette": {
            "background": "#0b0d10",
            "surface": "#12151b",
            "text": "#f2efe9",
            "primary": "#f2efe9",
            "accent": "#ff5a36",
            "secondary": "#7d8590",
            "muted": "#9aa3ae",
            "border": "#2a2f3a",
        },
        "typography": {
            "font_family": "'Inter', 'Noto Sans SC', sans-serif",
            "heading_family": "'Space Grotesk', 'Noto Sans SC', sans-serif",
            "body_family": "'Inter', 'Noto Sans SC', sans-serif",
            "caption_family": "'JetBrains Mono', monospace",
            "weight": 600,
            "body_weight": 400,
            "scale": dict(_DEFAULT_SCALE),
        },
        "background": {
            "mode": "grid",
            "pattern": "grid",
            "color": "#0b0d10",
            "gradient": ["#0b0d10", "#12151b"],
            "gradient_angle": 135,
            "texture": "hairline-grid",
            "texture_opacity": 0.07,
        },
        "motion": {
            "curve_personality": "precise_minimal",
            "curve": "ease-out",
            "easing": "cubic-bezier(0.2, 0, 0, 1)",
            "transition": "wipe",
            "transition_grammar": "hairline_wipe",
            "transition_duration_sec": 0.30,
            "stagger_ms": 50,
            "tempo": "precise",
        },
    },
    "clean_studio_pop": {
        "name": "清透口播工作室",
        "palette": {
            "background": "#141821",
            "surface": "#1f2633",
            "text": "#f8fafc",
            "primary": "#ffffff",
            "accent": "#ffb800",
            "secondary": "#38bdf8",
            "muted": "#94a3b8",
            "border": "#334155",
        },
        "typography": {
            "font_family": "'Noto Sans SC', 'PingFang SC', sans-serif",
            "heading_family": "'Noto Sans SC', 'PingFang SC', sans-serif",
            "body_family": "'Noto Sans SC', 'PingFang SC', sans-serif",
            "caption_family": "'Noto Sans SC', sans-serif",
            "weight": 800,
            "body_weight": 500,
            "scale": dict(_DEFAULT_SCALE),
        },
        "background": {
            "mode": "solid",
            "pattern": "solid",
            "color": "#141821",
            "gradient": ["#141821", "#1f2633"],
            "gradient_angle": 135,
            "texture": "clean-studio",
            "texture_opacity": 0.04,
        },
        "motion": {
            "curve_personality": "snappy_kinetic",
            "curve": "ease-out",
            "easing": "cubic-bezier(0.16, 1, 0.3, 1)",
            "transition": "slide",
            "transition_grammar": "snappy_push",
            "transition_duration_sec": 0.28,
            "stagger_ms": 45,
            "tempo": "energetic",
        },
    },
    "cinema_amber_noir": {
        "name": "胶片琥珀暗调",
        "palette": {
            "background": "#0a0908",
            "surface": "#171412",
            "text": "#f2ece4",
            "primary": "#eae0d5",
            "accent": "#c87d4b",
            "secondary": "#8c8278",
            "muted": "#a69b90",
            "border": "#2e2824",
        },
        "typography": {
            "font_family": "'Noto Sans SC', 'PingFang SC', sans-serif",
            "heading_family": "'Noto Serif SC', Georgia, serif",
            "body_family": "'Noto Sans SC', 'PingFang SC', sans-serif",
            "caption_family": "'Cormorant Garamond', serif",
            "weight": 500,
            "body_weight": 400,
            "scale": dict(_DEFAULT_SCALE),
        },
        "background": {
            "mode": "gradient",
            "pattern": "gradient",
            "color": "#0a0908",
            "gradient": ["#0a0908", "#171412", "#2e2824"],
            "gradient_angle": 120,
            "texture": "film-grain-35mm",
            "texture_opacity": 0.08,
        },
        "motion": {
            "curve_personality": "slow_cinematic",
            "curve": "ease-in-out",
            "easing": "cubic-bezier(0.22, 1, 0.36, 1)",
            "transition": "fade",
            "transition_grammar": "chapter_fade",
            "transition_duration_sec": 0.60,
            "stagger_ms": 90,
            "tempo": "slow",
        },
    },
    "tech_slate_cyan": {
        "name": "极客冷灰青光",
        "palette": {
            "background": "#0b1120",
            "surface": "#131c31",
            "text": "#f1f5f9",
            "primary": "#e2e8f0",
            "accent": "#22d3ee",
            "secondary": "#94a3b8",
            "muted": "#94a3b8",
            "border": "#1e293b",
        },
        "typography": {
            "font_family": "'Inter', 'Noto Sans SC', sans-serif",
            "heading_family": "'Inter', 'Noto Sans SC', sans-serif",
            "body_family": "'Inter', 'Noto Sans SC', sans-serif",
            "caption_family": "'JetBrains Mono', monospace",
            "weight": 700,
            "body_weight": 400,
            "scale": dict(_DEFAULT_SCALE),
        },
        "background": {
            "mode": "grid",
            "pattern": "grid",
            "color": "#0b1120",
            "gradient": ["#0b1120", "#131c31"],
            "gradient_angle": 135,
            "texture": "precision-grid",
            "texture_opacity": 0.06,
        },
        "motion": {
            "curve_personality": "precision_geometric",
            "curve": "ease-out",
            "easing": "cubic-bezier(0.16, 1, 0.3, 1)",
            "transition": "wipe",
            "transition_grammar": "grid_wipe",
            "transition_duration_sec": 0.30,
            "stagger_ms": 45,
            "tempo": "crisp",
        },
    },
}

#: 动画流派（AnimationStyleGuide.genre）→ 动效性格
_GENRE_TO_MOTION: dict[str, dict[str, Any]] = {
    "editorial_clean": {
        "curve_personality": "crisp_editorial",
        "curve": "ease-out",
        "easing": "cubic-bezier(0.16, 1, 0.3, 1)",
        "transition": "dissolve",
        "transition_grammar": "cut_on_idea_dissolve_on_chapter",
        "transition_duration_sec": 0.35,
        "stagger_ms": 60,
        "tempo": "measured",
    },
    "handdrawn": {
        "curve_personality": "gentle_handdrawn",
        "curve": "ease-out",
        "easing": "cubic-bezier(0.22, 1, 0.36, 1)",
        "transition": "wipe",
        "transition_grammar": "paper_wipe_between_scenes",
        "transition_duration_sec": 0.45,
        "stagger_ms": 80,
        "tempo": "gentle_draw",
    },
    "kinetic_bold": {
        "curve_personality": "snappy_kinetic",
        "curve": "ease-out",
        "easing": "cubic-bezier(0.16, 1, 0.3, 1)",
        "transition": "slide",
        "transition_grammar": "snappy_push",
        "transition_duration_sec": 0.28,
        "stagger_ms": 45,
        "tempo": "energetic",
    },
    "cinematic_card": {
        "curve_personality": "slow_cinematic",
        "curve": "ease-in-out",
        "easing": "cubic-bezier(0.22, 1, 0.36, 1)",
        "transition": "fade",
        "transition_grammar": "chapter_fade",
        "transition_duration_sec": 0.60,
        "stagger_ms": 90,
        "tempo": "slow",
    },
    "vibe_wire": {
        "curve_personality": "precise_minimal",
        "curve": "ease-out",
        "easing": "cubic-bezier(0.2, 0, 0, 1)",
        "transition": "wipe",
        "transition_grammar": "hairline_wipe",
        "transition_duration_sec": 0.30,
        "stagger_ms": 50,
        "tempo": "precise",
    },
}

_MODE_ALIASES: dict[str, str] = {
    "color": "solid",
    "flat": "solid",
    "solid": "solid",
    "plain": "solid",
    "linear-gradient": "gradient",
    "gradient": "gradient",
    "radial-gradient": "gradient",
    "grid": "grid",
    "hairline-grid": "grid",
    "precision-grid": "grid",
    "paper": "paper_grain",
    "paper_grain": "paper_grain",
    "paper-grain": "paper_grain",
    "grain": "paper_grain",
    "warm-paper-fiber": "paper_grain",
    "subtle-editorial-grain": "paper_grain",
}


def _normalize_hex(value: Any, fallback: str | None = None) -> str | None:
    """把任意可解析颜色规范化为小写 ``#rrggbb``；失败回退。"""
    if value is None:
        return fallback
    if isinstance(value, str):
        raw = value.strip()
        if not raw or raw.lower() in ("transparent", "none", "inherit", "auto"):
            return fallback
    parsed = parse_color(value)
    if parsed is None:
        return fallback
    r, g, b, alpha = parsed
    if alpha <= 0.01:
        return fallback
    return rgb_to_hex((r, g, b))


def _contrast(fg: str | None, bg: str | None) -> float:
    if not fg or not bg:
        return 0.0
    ratio = wcag_contrast_ratio(fg, bg)
    return float(ratio or 0.0)


def _safe_contrast_text(bg: str) -> str:
    """根据背景实际对比度返回满足 WCAG AA (>=4.5) 的文字色。

    中间亮度背景不能仅按亮度阈值选浅/深色，必须实算对比度并在黑/白之间兜底，
    保证任意合法背景色都至少有一个达标候选。
    """
    lum = relative_luminance(bg)
    if lum is None:
        return "#ffffff"
    if _contrast("#1e293b", bg) >= 4.5:
        return "#1e293b"
    if _contrast("#f8fafc", bg) >= 4.5:
        return "#f8fafc"
    black = _contrast("#000000", bg)
    white = _contrast("#ffffff", bg)
    return "#000000" if black >= white else "#ffffff"


def _mix_hex(base: str, other: str, ratio: float = 0.08) -> str | None:
    """Linear RGB mix for deriving a matching gradient tone from a custom bg."""
    a = parse_color(base)
    b = parse_color(other)
    if not a or not b:
        return None
    t = max(0.0, min(1.0, float(ratio)))
    rgb = (
        int(round(a[0] * (1.0 - t) + b[0] * t)),
        int(round(a[1] * (1.0 - t) + b[1] * t)),
        int(round(a[2] * (1.0 - t) + b[2] * t)),
    )
    return rgb_to_hex(rgb)


def _derive_surface(bg: str) -> str:
    """Derive a slightly lifted/recessed card tone from the active background."""
    lum = relative_luminance(bg)
    if lum is None:
        return bg
    tone = "#ffffff" if lum < 0.5 else "#000000"
    return _mix_hex(bg, tone, 0.08) or bg


def _parse_palette_input(raw: Any) -> dict[str, str]:
    """宽容解析 dict / list / CSS tokens 形式色板。"""
    out: dict[str, str] = {}
    if isinstance(raw, dict):
        for key, val in raw.items():
            raw_key = str(key or "").strip().lower()
            if raw_key.startswith("--cw-"):
                raw_key = raw_key[5:]
            elif raw_key.startswith("--"):
                raw_key = raw_key[2:]
            k = raw_key.replace("-", "_")
            hex_val = _normalize_hex(val)
            if not hex_val:
                continue
            out[k] = hex_val
    elif isinstance(raw, (list, tuple)):
        keys = ("background", "primary", "accent", "text", "secondary")
        for k, val in zip(keys, raw):
            hex_val = _normalize_hex(val)
            if hex_val:
                out[k] = hex_val
    return out


def _canonicalize_palette(raw: dict[str, Any], fallback_bg: str = "#0f1115") -> dict[str, str]:
    """规范化色板并保证 background/surface 与文字满足 WCAG AA。"""
    parsed = _parse_palette_input(raw)
    bg = (
        parsed.get("background")
        or parsed.get("bg")
        or parsed.get("background_color")
        or _normalize_hex(fallback_bg)
        or "#0f1115"
    )
    surface = parsed.get("surface") or bg
    requested_text = (
        parsed.get("text")
        or parsed.get("foreground")
        or parsed.get("fg")
        or parsed.get("font_color")
        or parsed.get("text_color")
    )
    candidates: list[str] = []
    if requested_text and _normalize_hex(requested_text):
        candidates.append(str(requested_text).lower())
    for cand in ("#1e293b", "#f8fafc", "#000000", "#ffffff"):
        if cand not in candidates:
            candidates.append(cand)
    text = next(
        (
            cand for cand in candidates
            if _contrast(cand, bg) >= 4.5 and _contrast(cand, surface) >= 4.5
        ),
        None,
    )
    if not text:
        # 旧主题的 surface 与覆盖后的背景方向冲突（如深底残留浅卡片），
        # 派生同方向 card 底色，保证主卡片上的标题/正文真正可读。
        surface = _derive_surface(bg)
        text = next(
            (
                cand for cand in candidates
                if _contrast(cand, bg) >= 4.5 and _contrast(cand, surface) >= 4.5
            ),
            None,
        )
    if not text:
        text = _safe_contrast_text(bg)
        if _contrast(text, surface) < 4.5:
            surface = bg
    if _contrast(text, surface) < 4.5:
        surface = bg
        if _contrast(text, surface) < 4.5:
            text = _safe_contrast_text(bg)
    primary = parsed.get("primary") or parsed.get("primary_color") or text
    if _contrast(primary, bg) < 4.5:
        primary = text

    out: dict[str, str] = {}
    # 保留用户/主题提供的合法 hex token（避免丢 secondary/accent 等）
    for key, val in parsed.items():
        if _normalize_hex(val):
            out[key] = str(val).lower()
    out["background"] = bg
    out["bg"] = bg
    out["text"] = text
    out["foreground"] = text
    out["primary"] = primary
    out["surface"] = surface
    out.setdefault("accent", primary)
    out.setdefault("secondary", text)
    out.setdefault("muted", text)
    out.setdefault("border", bg)
    return out


def _normalize_background_mode(value: Any, default: str = "solid") -> str:
    s = str(value or "").strip().lower()
    if not s:
        return default
    return _MODE_ALIASES.get(s, s)


def _theme_spec(theme_id: str) -> dict[str, Any]:
    """取主题规格（内置全量保证，未知 id 回退 CSS VisualThemeStore 或 editorial）。"""
    tid = (theme_id or "").strip().lower()
    if tid in _THEME_SPECS:
        return copy.deepcopy(_THEME_SPECS[tid])

    theme_obj = None
    try:
        from clipwright.services.visual_theme_store import get_visual_theme_store

        theme_obj = get_visual_theme_store().get_theme(tid)
    except Exception:  # noqa: BLE001 — 独立调用/单测不依赖全局 store
        theme_obj = None

    if theme_obj is not None:
        base = copy.deepcopy(_THEME_SPECS[DEFAULT_VISUAL_THEME_ID])
        base["name"] = str(getattr(theme_obj, "name", "") or tid)
        tokens = dict(getattr(theme_obj, "tokens", {}) or {})
        palette = _parse_palette_input(tokens)
        # CSS 变量别名归并
        alias_map = {
            "bg": "background",
            "surface": "surface",
            "primary": "primary",
            "accent": "accent",
            "text": "text",
            "muted": "muted",
            "border": "border",
        }
        resolved_palette: dict[str, str] = {}
        for key, val in palette.items():
            target = alias_map.get(key, key)
            if target != key or key in (
                "background", "surface", "primary", "accent", "text", "muted", "border"
            ):
                resolved_palette[target] = val
        if resolved_palette:
            base["palette"] = _canonicalize_palette(
                {**base["palette"], **resolved_palette}
            )
        bg_color = base["palette"]["background"]
        base["background"]["color"] = bg_color
        base["background"]["gradient"] = [bg_color, base["palette"].get("surface", bg_color)]
        typography = dict(base["typography"])
        for token_key, field_name in (
            ("--cw-font-heading", "heading_family"),
            ("--cw-font-body", "body_family"),
            ("--cw-font-caption", "caption_family"),
        ):
            val = str(tokens.get(token_key) or "").strip()
            if val:
                typography[field_name] = val
        if typography.get("body_family"):
            typography["font_family"] = typography["body_family"]
        texture = str(tokens.get("--cw-texture") or "").strip()
        if texture:
            base["background"]["texture"] = texture
            base["background"]["mode"] = _normalize_background_mode(
                texture, base["background"].get("mode", "solid")
            )
            base["background"]["pattern"] = _normalize_background_mode(
                texture, base["background"].get("pattern", "solid")
            )
        base["typography"] = typography
        return base

    fallback = copy.deepcopy(_THEME_SPECS[DEFAULT_VISUAL_THEME_ID])
    fallback["name"] = tid or fallback["name"]
    return fallback


def _as_blueprint_dict(value: Any) -> dict[str, Any]:
    if value is None:
        return {}
    if isinstance(value, BaseModel):
        return dict(value.model_dump(mode="json"))
    if isinstance(value, dict):
        return dict(value)
    if isinstance(value, str):
        return {"visual_theme_id": value}
    out: dict[str, Any] = {}
    for attr in (
        "visual_theme_id", "visual_theme", "animation_style", "palette",
        "typography", "background", "motion", "motion_tone", "scene_count",
        "scenes", "persona_id", "persona_name", "tokens", "visual_config",
        "primary_color", "secondary_color", "accent_color", "background_color",
        "text_color", "font_color",
    ):
        if hasattr(value, attr):
            val = getattr(value, attr)
            if val is not None:
                out[attr] = val.model_dump(mode="json") if isinstance(val, BaseModel) else val
    return out


def _extract_theme_object(bp: dict[str, Any]) -> Any:
    vt = bp.get("visual_theme")
    if isinstance(vt, BaseModel):
        return vt
    if isinstance(vt, dict):
        # dict 形态只取 tokens/id/name
        return vt
    if isinstance(bp.get("tokens"), dict):
        # 直接传入 VisualStyleTheme.model_dump() 或 {"id","name","tokens"} 形态
        return {
            "id": bp.get("id") or bp.get("visual_theme_id") or "",
            "name": bp.get("name") or "",
            "tokens": bp["tokens"],
        }
    return None


def _merge_tokens_into_palette(palette: dict[str, str], tokens: Any) -> dict[str, str]:
    if not isinstance(tokens, dict):
        return palette
    parsed = _parse_palette_input(tokens)
    mapping = {
        "bg": "background",
        "background": "background",
        "background_color": "background",
        "surface": "surface",
        "primary": "primary",
        "primary_color": "primary",
        "accent": "accent",
        "accent_color": "accent",
        "text": "text",
        "foreground": "text",
        "text_color": "text",
        "font_color": "text",
        "secondary": "secondary",
        "secondary_color": "secondary",
        "muted": "muted",
        "border": "border",
    }
    merged = dict(palette)
    for key, val in parsed.items():
        target = mapping.get(key)
        if target:
            merged[target] = val
    return merged


class TypographySpec(BaseModel):
    """全片字体栈、字重与字号比例。"""

    model_config = ConfigDict(extra="allow")

    font_family: str = "'Noto Sans SC', 'PingFang SC', sans-serif"
    heading_family: str = ""
    body_family: str = ""
    caption_family: str = ""
    weight: int = 600
    body_weight: int = 400
    scale: dict[str, float] = Field(default_factory=lambda: dict(_DEFAULT_SCALE))

    @field_validator("font_family", "heading_family", "body_family", "caption_family", mode="before")
    @classmethod
    def _clean_family(cls, value: Any) -> str:
        return str(value or "").strip()

    @model_validator(mode="after")
    def _fill_defaults(self) -> "TypographySpec":
        if not self.font_family:
            self.font_family = self.body_family or self.heading_family or "sans-serif"
        if not self.body_family:
            self.body_family = self.font_family
        if not self.heading_family:
            self.heading_family = self.font_family
        if not self.caption_family:
            self.caption_family = self.body_family
        if not self.scale:
            self.scale = dict(_DEFAULT_SCALE)
        return self


class BackgroundSpec(BaseModel):
    """全片底色与动态底纹配置。"""

    model_config = ConfigDict(extra="allow")

    mode: str = "solid"
    pattern: str = "solid"
    color: str = "#0f1115"
    gradient: list[str] = Field(default_factory=list)
    gradient_angle: int = 135
    texture: str = ""
    texture_opacity: float = 0.08

    @field_validator("mode", mode="before")
    @classmethod
    def _clean_mode(cls, value: Any) -> str:
        return _normalize_background_mode(value, "solid")

    @field_validator("pattern", mode="before")
    @classmethod
    def _clean_pattern(cls, value: Any) -> str:
        return _normalize_background_mode(value, "solid")


class MotionSpec(BaseModel):
    """动效曲线性格与幕间转场语法。"""

    model_config = ConfigDict(extra="allow")

    curve_personality: str = "crisp_editorial"
    curve: str = "ease-out"
    easing: str = "cubic-bezier(0.16, 1, 0.3, 1)"
    transition: str = "dissolve"
    transition_grammar: str = "cut_on_idea_dissolve_on_chapter"
    transition_duration_sec: float = 0.35
    stagger_ms: int = 60
    tempo: str = "measured"
    persona_temperament: str = ""


class StyleBible(BaseModel):
    """全片唯一视觉宪法：生成一次、逐幕复用、供各阶段与渲染消费。"""

    model_config = ConfigDict(extra="allow")

    version: str = "1.0"
    visual_theme_id: str = DEFAULT_VISUAL_THEME_ID
    theme_name: str = ""
    palette: dict[str, str] = Field(
        default_factory=lambda: dict(_THEME_SPECS[DEFAULT_VISUAL_THEME_ID]["palette"])
    )
    typography: TypographySpec = Field(
        default_factory=lambda: TypographySpec(**_THEME_SPECS[DEFAULT_VISUAL_THEME_ID]["typography"])
    )
    background: BackgroundSpec = Field(
        default_factory=lambda: BackgroundSpec(**_THEME_SPECS[DEFAULT_VISUAL_THEME_ID]["background"])
    )
    motion: MotionSpec = Field(
        default_factory=lambda: MotionSpec(**_THEME_SPECS[DEFAULT_VISUAL_THEME_ID]["motion"])
    )
    motion_tone: str = "crisp_editorial"
    transition: str = "dissolve"
    scene_count: int = 0
    palette_source: str = "theme"
    persona_id: str = ""

    @model_validator(mode="after")
    def _lock_visual_constitution(self) -> "StyleBible":
        bg_palette = _canonicalize_palette(self.palette or {})
        self.palette = bg_palette
        self.background.color = bg_palette["background"]
        if not self.background.gradient:
            self.background.gradient = [
                bg_palette["background"],
                bg_palette.get("surface") or bg_palette["background"],
            ]
        if not self.theme_name:
            spec = _THEME_SPECS.get((self.visual_theme_id or "").lower(), {})
            self.theme_name = str(spec.get("name") or self.visual_theme_id or "")
        self.motion_tone = str(
            self.motion_tone or self.motion.curve_personality or "crisp_editorial"
        ).strip()
        self.transition = str(
            self.transition or self.motion.transition or "dissolve"
        ).strip()
        return self

    # ── 属性快捷访问 ─────────────────────────────────────────────

    @property
    def background_color(self) -> str:
        return self.palette["background"]

    @property
    def text_color(self) -> str:
        return self.palette["text"]

    @property
    def accent_color(self) -> str:
        return self.palette["accent"]

    @property
    def font_family(self) -> str:
        return self.typography.font_family

    # ── 合成与序列化 ─────────────────────────────────────────────

    @classmethod
    def from_blueprint(
        cls,
        blueprint: Any = None,
        *,
        scene_count: int | None = None,
        visual_theme_id: str | None = None,
        category_plugin_id: str = "",
        persona_id: str = "",
    ) -> "StyleBible":
        """从 EffectiveCreativeBlueprint / VisualStyleTheme / Persona / dict 合成。"""
        bp = _as_blueprint_dict(blueprint)

        # 解包常见包装层（creative_blueprint / blueprint / effective_creative_blueprint）
        for wrap_key in ("effective_creative_blueprint", "creative_blueprint", "blueprint"):
            nested = bp.get(wrap_key)
            if isinstance(nested, (dict, BaseModel)) and not any(
                k in bp for k in ("visual_theme_id", "visual_theme", "palette", "tokens")
            ):
                inner = _as_blueprint_dict(nested)
                for preserve in ("scene_count", "persona_id", "visual_config"):
                    if preserve not in inner and preserve in bp:
                        inner[preserve] = bp[preserve]
                bp = inner
                break

        # 提取 visual_theme 对象 / tokens
        theme_obj = _extract_theme_object(bp)
        theme_tokens: dict[str, Any] = {}
        theme_obj_id = ""
        theme_obj_name = ""
        if isinstance(theme_obj, BaseModel):
            theme_obj_id = str(getattr(theme_obj, "id", "") or "")
            theme_obj_name = str(getattr(theme_obj, "name", "") or "")
            theme_tokens = dict(getattr(theme_obj, "tokens", {}) or {})
        elif isinstance(theme_obj, dict):
            theme_obj_id = str(theme_obj.get("id") or "")
            theme_obj_name = str(theme_obj.get("name") or "")
            theme_tokens = dict(theme_obj.get("tokens") or {}) if isinstance(
                theme_obj.get("tokens"), dict
            ) else {}

        nested_bundle = bp.get("bundle") if isinstance(bp.get("bundle"), dict) else {}
        direct_theme_model = bp.get("id") and isinstance(bp.get("tokens"), dict) and (
            bp.get("css_scoped") or bp.get("preview_swatches") or bp.get("aspect_defaults")
        )
        resolved_theme_id = (
            str(visual_theme_id or "").strip()
            or str(bp.get("visual_theme_id") or "").strip()
            or str(bp.get("theme_id") or "").strip()
            or (str(bp.get("id") or "").strip() if direct_theme_model else "")
            or theme_obj_id
            or str(nested_bundle.get("visual_theme_id") or "").strip()
        )
        if not resolved_theme_id and category_plugin_id:
            resolved_theme_id = _CATEGORY_DEFAULT_THEMES.get(
                (category_plugin_id or "").strip().lower(), ""
            )
        resolved_theme_id = (resolved_theme_id or DEFAULT_VISUAL_THEME_ID).strip().lower()

        spec = _theme_spec(resolved_theme_id)
        # 当上层显式覆盖 visual_theme_id（与旧 blueprint 里附带的 visual_theme.id 不同）时，
        # 丢弃旧 theme 对象的名称与 tokens，避免旧主题色板回灌覆盖新主题。
        theme_obj_matches = (not theme_obj_id) or (
            theme_obj_id.strip().lower() == resolved_theme_id
        )
        theme_name = (
            (theme_obj_name if theme_obj_matches else "")
            or str(spec.get("name") or resolved_theme_id)
        )

        # ── 1. 色板：主题基线 → tokens → 显式 palette ────────────
        palette = dict(spec.get("palette") or {})
        if theme_tokens and theme_obj_matches:
            palette = _merge_tokens_into_palette(palette, theme_tokens)
        # 若传入的是已知内置 warm_paper_handdrawn，锁定 #f5efe6 暖纸底（不被 CSS
        # token 的旧 #FAF6EE 或任何 #111111 默认劫持）；显式 palette 覆盖时除外。
        if resolved_theme_id == "warm_paper_handdrawn":
            # 锁定 #f5efe6 暖纸底与深色高对比文字（显式 palette 在下方仍可覆盖）
            palette["background"] = "#f5efe6"
            palette["text"] = "#1e293b"
            palette["primary"] = "#1e293b"

        explicit_palette: dict[str, str] = {}
        for raw_pal_key in ("palette", "color_palette"):
            if raw_pal_key in bp:
                explicit_palette.update(_parse_palette_input(bp.get(raw_pal_key)))
        visual_cfg = bp.get("visual_config") if isinstance(bp.get("visual_config"), dict) else {}
        if isinstance(visual_cfg.get("palette"), (dict, list, tuple)):
            explicit_palette.update(_parse_palette_input(visual_cfg.get("palette")))
        for src in (bp, visual_cfg):
            for key in (
                "background_color", "text_color", "foreground_color",
                "primary_color", "secondary_color", "accent_color", "font_color",
            ):
                hex_val = _normalize_hex(src.get(key))
                if not hex_val:
                    continue
                target = {
                    "background_color": "background",
                    "text_color": "text",
                    "foreground_color": "text",
                    "font_color": "text",
                    "primary_color": "primary",
                    "secondary_color": "secondary",
                    "accent_color": "accent",
                }[key]
                explicit_palette.setdefault(target, hex_val)

        if explicit_palette:
            palette.update(explicit_palette)
        palette = _canonicalize_palette(palette)
        palette_source = "blueprint" if explicit_palette else (
            "metadata" if (bp.get("palette") or bp.get("motion_tone")) else "theme"
        )

        # ── 2. 字体排版 ──────────────────────────────────────────
        typo_raw = dict(spec.get("typography") or {})
        raw_typo = bp.get("typography")
        if isinstance(raw_typo, BaseModel):
            raw_typo = raw_typo.model_dump(mode="json")
        if isinstance(raw_typo, dict):
            for k, v in raw_typo.items():
                if k == "scale" and isinstance(v, dict):
                    scale = dict(typo_raw.get("scale") or _DEFAULT_SCALE)
                    for sk, sv in v.items():
                        try:
                            scale[str(sk)] = float(sv)
                        except (TypeError, ValueError):
                            continue
                    typo_raw["scale"] = scale
                elif v not in (None, ""):
                    typo_raw[str(k)] = v
        for font_src in (bp, visual_cfg):
            raw_font = font_src.get("font_family") or font_src.get("font")
            if isinstance(raw_font, str) and raw_font.strip():
                typo_raw["font_family"] = raw_font.strip()
                if not isinstance(raw_typo, dict):
                    typo_raw["body_family"] = raw_font.strip()
        if raw_typo and isinstance(raw_typo.get("font_family"), str) and not raw_typo.get(
            "heading_family"
        ):
            # 显式 typography 只给 font_family 时，标题/正文继承之
            if not (isinstance(raw_typo, dict) and raw_typo.get("body_family")):
                typo_raw["body_family"] = raw_typo["font_family"]
            if not (isinstance(raw_typo, dict) and raw_typo.get("heading_family")):
                typo_raw["heading_family"] = raw_typo["font_family"]
        typography = TypographySpec(**typo_raw)

        # ── 3. 背景/底纹 ─────────────────────────────────────────
        background_raw = dict(spec.get("background") or {})
        raw_bg = bp.get("background")
        if isinstance(raw_bg, str):
            hex_val = _normalize_hex(raw_bg)
            if hex_val:
                background_raw["color"] = hex_val
            else:
                mode = _normalize_background_mode(raw_bg, "")
                if mode:
                    background_raw["mode"] = mode
                    background_raw["pattern"] = mode
        elif isinstance(raw_bg, dict):
            for k, v in raw_bg.items():
                if k in ("mode", "pattern"):
                    background_raw[k] = _normalize_background_mode(v, background_raw.get(k, "solid"))
                elif k == "color":
                    hex_val = _normalize_hex(v)
                    if hex_val:
                        background_raw["color"] = hex_val
                elif k in ("gradient", "texture", "texture_opacity", "gradient_angle"):
                    background_raw[k] = v
        for key in ("background_mode", "bg_mode"):
            if visual_cfg.get(key) or bp.get(key):
                mode = _normalize_background_mode(visual_cfg.get(key) or bp.get(key), "")
                if mode:
                    background_raw["mode"] = mode
        if visual_cfg.get("background_pattern") or bp.get("background_pattern"):
            background_raw["pattern"] = _normalize_background_mode(
                visual_cfg.get("background_pattern") or bp.get("background_pattern"),
                background_raw.get("pattern", "solid"),
            )
        bg_now = palette["background"]
        spec_palette = dict(spec.get("palette") or {})
        spec_bg = _normalize_hex(spec_palette.get("background"))
        raw_grad = background_raw.get("gradient")
        norm_grad = (
            [c for c in (_normalize_hex(g) for g in raw_grad) if c]
            if isinstance(raw_grad, (list, tuple)) else []
        )
        if bg_now != spec_bg:
            # 自定义/Persona 背景色变化后不得沿用旧主题 gradient。
            if norm_grad and norm_grad[0] == bg_now:
                new_grad = norm_grad
            elif "surface" in explicit_palette:
                new_grad = [bg_now, palette.get("surface") or bg_now]
            else:
                lum = relative_luminance(bg_now) or 0.0
                tone = "#ffffff" if lum < 0.5 else "#000000"
                new_grad = [bg_now, _mix_hex(bg_now, tone, 0.08) or bg_now]
        elif norm_grad and norm_grad[0] == bg_now:
            new_grad = norm_grad
        else:
            new_grad = [bg_now, palette.get("surface") or bg_now]
        background_raw["color"] = bg_now
        background_raw["gradient"] = new_grad
        background = BackgroundSpec(**background_raw)

        # ── 4. 动效性格与转场语法 ────────────────────────────────
        motion_raw = dict(spec.get("motion") or {})
        anim_raw = bp.get("animation_style")
        anim_genre = ""
        anim_temperament = ""
        if isinstance(anim_raw, BaseModel):
            anim_dict = anim_raw.model_dump(mode="json")
        elif isinstance(anim_raw, dict):
            anim_dict = anim_raw
        elif isinstance(anim_raw, str):
            anim_dict = {"genre": anim_raw}
        else:
            anim_dict = {}
        nested_anim = nested_bundle.get("animation_style")
        nested_genre = str(nested_anim.get("genre") or "") if isinstance(nested_anim, dict) else ""
        anim_genre = str(
            anim_dict.get("genre")
            or bp.get("animation_style_genre")
            or nested_genre
            or ""
        ).strip().lower()
        anim_temperament = str(
            anim_dict.get("motion_temperament")
            or bp.get("motion_temperament")
            or ""
        ).strip()
        if anim_genre and anim_genre in _GENRE_TO_MOTION:
            motion_raw.update(_GENRE_TO_MOTION[anim_genre])
        if isinstance(bp.get("motion"), dict):
            for k, v in bp["motion"].items():
                if v not in (None, ""):
                    motion_raw[k] = v
        if bp.get("motion_tone") and not isinstance(bp.get("motion"), dict):
            motion_raw.setdefault("curve_personality", str(bp["motion_tone"]))
        if bp.get("transition_grammar") and not isinstance(bp.get("motion"), dict):
            motion_raw["transition_grammar"] = str(bp["transition_grammar"])
        if anim_temperament:
            motion_raw["persona_temperament"] = anim_temperament
        motion = MotionSpec(**motion_raw)

        # ── 5. 幕数与溯源 ────────────────────────────────────────
        resolved_scene_count = scene_count
        if resolved_scene_count is None:
            raw_count = bp.get("scene_count")
            if isinstance(raw_count, (int, float)):
                resolved_scene_count = int(raw_count)
            elif isinstance(bp.get("scenes"), list):
                resolved_scene_count = len(bp["scenes"])
        try:
            scene_count_int = max(0, int(resolved_scene_count or 0))
        except (TypeError, ValueError):
            scene_count_int = 0

        return cls(
            visual_theme_id=resolved_theme_id,
            theme_name=theme_name,
            palette=palette,
            typography=typography,
            background=background,
            motion=motion,
            motion_tone=motion.curve_personality,
            transition=motion.transition,
            scene_count=scene_count_int,
            palette_source=palette_source,
            persona_id=str(
                persona_id
                or bp.get("persona_id")
                or bp.get("persona_name")
                or ""
            ).strip(),
        )

    @classmethod
    def from_dict(cls, data: Any = None, **kwargs: Any) -> "StyleBible":
        """从已有 ``style_bible`` 字典（timeline.metadata）重建。"""
        if isinstance(data, StyleBible):
            return data.model_copy(deep=True)
        if not isinstance(data, dict):
            return cls.from_blueprint(data, **kwargs)
        merged = dict(data)
        if isinstance(merged.get("palette"), dict):
            merged["palette"] = dict(merged["palette"])
        if merged.get("motion") is None and merged.get("motion_tone"):
            merged["motion"] = {"curve_personality": str(merged["motion_tone"])}
        return cls.from_blueprint(merged, **kwargs)

    def scene_style(self, index: int = 0) -> dict[str, Any]:
        """返回第 ``index`` 幕使用的视觉 token（全片恒定，保证多幕画风统一）。

        不把幕序号写进 token：``scene_style(i) == scene_style(j)`` 对任意幕成立，
        避免"逐幕自由发挥"造成 20–50 幕色板/字体漂移；``index`` 仅作为调用签名
        保留以便未来按幕扩展而不破坏接口。
        """
        _ = index
        return {
            "visual_theme_id": self.visual_theme_id,
            "palette": dict(self.palette),
            "typography": self.typography.model_dump(mode="json"),
            "background": self.background.model_dump(mode="json"),
            "motion": self.motion.model_dump(mode="json"),
            "motion_tone": self.motion_tone,
            "transition": self.transition,
        }

    def to_dict(self) -> dict[str, Any]:
        """序列化为可写入 ``timeline.metadata.style_bible`` 的 JSON 字典。"""
        data = self.model_dump(mode="json")
        data["palette"] = dict(self.palette)
        data["typography"] = self.typography.model_dump(mode="json")
        data["background"] = self.background.model_dump(mode="json")
        data["motion"] = self.motion.model_dump(mode="json")
        data["motion_tone"] = self.motion_tone
        data["transition"] = self.transition
        return data

    to_metadata = to_dict
    model_dump_metadata = to_dict


def _category_theme(category_plugin_id: str) -> str:
    cid = (category_plugin_id or "").strip().lower()
    if not cid:
        return ""
    if cid in _CATEGORY_DEFAULT_THEMES:
        return _CATEGORY_DEFAULT_THEMES[cid]
    try:
        from clipwright.category.builtin_bundles import BUILTIN_TYPE_BUNDLES

        bundle = BUILTIN_TYPE_BUNDLES.get(cid)
        if bundle is not None and bundle.visual_theme_id:
            return str(bundle.visual_theme_id)
    except Exception:  # noqa: BLE001
        pass
    return ""


def _color_overrides_from(src: Any) -> dict[str, str]:
    """Extract palette colors (nested palette + single color aliases) from one source."""
    out: dict[str, str] = {}
    if not isinstance(src, dict):
        return out
    for key in ("palette", "color_palette"):
        raw = src.get(key)
        if isinstance(raw, (dict, list, tuple)):
            out.update(_parse_palette_input(raw))
    alias = {
        "background_color": "background",
        "bg_color": "background",
        "text_color": "text",
        "foreground_color": "text",
        "font_color": "text",
        "primary_color": "primary",
        "secondary_color": "secondary",
        "accent_color": "accent",
    }
    for key, target in alias.items():
        val = _normalize_hex(src.get(key))
        if val:
            out[target] = val
    return out


def _theme_id_of_source(src: Any) -> str:
    if not isinstance(src, dict):
        return ""
    raw = src.get("visual_theme_id") or src.get("theme_id")
    if not raw:
        vt = src.get("visual_theme")
        if isinstance(vt, str):
            raw = vt
        elif isinstance(vt, BaseModel):
            raw = getattr(vt, "id", "") or getattr(vt, "visual_theme_id", "")
        elif isinstance(vt, dict):
            raw = vt.get("id") or vt.get("visual_theme_id") or vt.get("theme_id")
    return str(raw or "").strip().lower()


def resolve_style_bible(
    *,
    context: Any = None,
    creative_blueprint: Any = None,
    visual_config: Any = None,
    existing: Any = None,
    category_plugin_id: str = "",
    persona_id: str = "",
    scene_count: int | None = None,
) -> StyleBible:
    """合并 Context / Blueprint / Persona / 既有 metadata 生成权威 Style Bible。

    优先级（高 → 低）：
    1. 显式 ``creative_blueprint`` palette / 用户 extra_params 色板；
    2. Persona/visual_config 的 palette 或单色别名（覆盖既有基线）；
    3. 同一主题下既有 timeline StyleBible（保持已锁定且未被覆盖的色/字体）；
    4. 视频类型默认主题 → 内置默认主题。

    当显式 blueprint/extra 指定了与既有不同的主题时，丢弃旧主题的视觉字段，
    防止旧 palette/background/motion 压过新主题规格。
    """
    extra = dict(getattr(context, "extra_params", None) or {}) if context is not None else {}
    cbp = _as_blueprint_dict(creative_blueprint)
    cbp_explicit = bool(cbp)
    if not cbp and isinstance(extra.get("creative_blueprint"), (dict, BaseModel)):
        cbp = _as_blueprint_dict(extra["creative_blueprint"])
        cbp_explicit = bool(cbp)
    if not cbp and isinstance(extra.get("style_bible"), (dict, BaseModel)):
        cbp = _as_blueprint_dict(extra["style_bible"])
        cbp_explicit = False

    existing_dict = _as_blueprint_dict(existing)
    if not existing_dict and isinstance(extra.get("style_bible"), (dict, BaseModel)):
        existing_dict = _as_blueprint_dict(extra["style_bible"])

    incoming_theme = (
        _theme_id_of_source(cbp) if cbp_explicit else ""
    ) or _theme_id_of_source(extra)
    existing_theme = _theme_id_of_source(existing_dict)
    same_theme = (
        not incoming_theme
        or not existing_theme
        or incoming_theme == existing_theme
    )
    merged: dict[str, Any] = dict(existing_dict) if (existing_dict and same_theme) else {}
    if existing_dict and not same_theme:
        for preserve in ("scene_count", "persona_id", "persona_name"):
            if preserve in existing_dict:
                merged[preserve] = existing_dict[preserve]

    # Resolve visual_config (explicit arg > blueprint visual_config > extra visual_config)
    if isinstance(visual_config, dict):
        vcfg: dict[str, Any] = dict(visual_config)
    elif isinstance(cbp.get("visual_config"), dict):
        vcfg = dict(cbp["visual_config"])
    elif isinstance(extra.get("visual_config"), dict):
        vcfg = dict(extra["visual_config"])
    else:
        vcfg = {}

    # Explicit visual/theme keys: blueprint wins, then per-call extra_params.
    if cbp_explicit and cbp:
        for key in ("visual_theme_id", "theme_id", "visual_theme", "animation_style",
                    "typography", "background", "motion", "motion_tone",
                    "transition_grammar", "scene_count"):
            if cbp.get(key) not in (None, "", {}):
                merged[key] = cbp[key]
        if cbp.get("tokens"):
            merged["tokens"] = cbp["tokens"]
    for key in ("visual_theme_id", "theme_id", "visual_theme", "animation_style",
                "motion", "typography", "background", "motion_tone",
                "transition_grammar"):
        if extra.get(key) not in (None, "", {}):
            merged[key] = extra[key]
    if isinstance(extra.get("tokens"), dict):
        merged["tokens"] = extra["tokens"]
    if isinstance(cbp.get("palette"), (dict, list, tuple)):
        merged["palette"] = None  # rebuilt below with strict priority
    if isinstance(extra.get("palette"), (dict, list, tuple)):
        merged["palette"] = None
    if vcfg:
        merged["visual_config"] = vcfg
        if vcfg.get("animation_style") or vcfg.get("genre"):
            anim_base = merged.get("animation_style")
            anim_dict = dict(anim_base) if isinstance(anim_base, dict) else (
                anim_base.model_dump(mode="json") if isinstance(anim_base, BaseModel) else {}
            )
            anim_cfg = vcfg.get("animation_style") if isinstance(vcfg.get("animation_style"), dict) else {}
            anim_dict.update(anim_cfg)
            genre = vcfg.get("genre") or anim_cfg.get("genre")
            if genre:
                anim_dict["genre"] = genre
            merged["animation_style"] = anim_dict

    # Rebuild palette with explicit deterministic priority.
    existing_palette = (
        _parse_palette_input(existing_dict.get("palette"))
        if (existing_dict and same_theme) else {}
    )
    palette_merged = dict(existing_palette)
    palette_merged.update(_color_overrides_from(vcfg))
    palette_merged.update(_color_overrides_from(extra))
    if cbp_explicit:
        palette_merged.update(_color_overrides_from(cbp))
    merged.pop("palette", None)
    if palette_merged:
        merged["palette"] = palette_merged

    resolved_category = str(
        category_plugin_id or getattr(context, "category_plugin_id", "") or ""
    ).strip()
    resolved_persona = str(
        persona_id or getattr(context, "persona_id", "") or ""
    ).strip()

    if not merged.get("visual_theme_id") and not merged.get("visual_theme"):
        cat_theme = _category_theme(resolved_category)
        if cat_theme:
            merged["visual_theme_id"] = cat_theme

    return StyleBible.from_blueprint(
        merged,
        scene_count=scene_count,
        category_plugin_id=resolved_category,
        persona_id=resolved_persona,
    )


def attach_style_bible(
    timeline: Any,
    *,
    context: Any = None,
    creative_blueprint: Any = None,
    visual_config: Any = None,
    category_plugin_id: str = "",
    persona_id: str = "",
    scene_count: int | None = None,
) -> StyleBible:
    """为 ``timeline.metadata['style_bible']`` 锁定/刷新唯一 Style Bible。"""
    meta = getattr(timeline, "metadata", None)
    if not isinstance(meta, dict):
        meta = {}
        try:
            timeline.metadata = meta
        except Exception:  # noqa: BLE001
            pass
    existing = meta.get("style_bible")
    bible = resolve_style_bible(
        context=context,
        creative_blueprint=creative_blueprint,
        visual_config=visual_config,
        existing=existing,
        category_plugin_id=category_plugin_id,
        persona_id=persona_id,
        scene_count=scene_count,
    )
    meta["style_bible"] = bible.to_dict()
    return bible


__all__ = [
    "BackgroundSpec",
    "DEFAULT_VISUAL_THEME_ID",
    "MotionSpec",
    "StyleBible",
    "TypographySpec",
    "attach_style_bible",
    "resolve_style_bible",
]

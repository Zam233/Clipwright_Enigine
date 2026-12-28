"""共享颜色解析与 WCAG 对比度工具（无第三方依赖）。

供 `plugins/visual_judge/judge.py` 与 `clipwright/agents/quality_agent.py`
复用同一套解析/对比度规则，避免两处实现漂移：
- 支持 `#rgb` / `#rgba` / `#rrggbb` / `#rrggbbaa`（8 位 hex 如 `#ffffffff`）
- 支持 `rgb(...)` / `rgba(...)` 与常见基础命名色
- 支持按 alpha 合成到已知背景后计算 WCAG 2.1 对比度
"""
from __future__ import annotations

import re
from typing import Any

_NAMED_COLORS: dict[str, tuple[int, int, int, float]] = {
    "black": (0, 0, 0, 1.0),
    "white": (255, 255, 255, 1.0),
    "red": (255, 0, 0, 1.0),
    "green": (0, 128, 0, 1.0),
    "blue": (0, 0, 255, 1.0),
    "yellow": (255, 255, 0, 1.0),
    "orange": (255, 165, 0, 1.0),
    "purple": (128, 0, 128, 1.0),
    "gray": (128, 128, 128, 1.0),
    "grey": (128, 128, 128, 1.0),
    "transparent": (0, 0, 0, 0.0),
}

_RGB_RE = re.compile(
    r"^rgba?\(\s*([+-]?[0-9.]+%?)\s*[, ]\s*([+-]?[0-9.]+%?)\s*[, ]\s*([+-]?[0-9.]+%?)"
    r"(?:\s*[,/]\s*([+-]?[0-9.]+%?))?\s*\)$",
    re.IGNORECASE,
)

_HEX_RE = re.compile(r"^#?([0-9a-fA-F]{3,8})$")


def _parse_channel(token: str) -> int:
    t = token.strip()
    if t.endswith("%"):
        try:
            pct = float(t[:-1]) / 100.0
        except ValueError:
            return 0
        return max(0, min(255, int(round(pct * 255.0))))
    try:
        val = float(t)
    except ValueError:
        return 0
    return max(0, min(255, int(round(val))))


def _parse_alpha(token: str | None) -> float:
    if token is None:
        return 1.0
    t = token.strip()
    if not t:
        return 1.0
    try:
        if t.endswith("%"):
            v = float(t[:-1]) / 100.0
        else:
            v = float(t)
            if v > 1.0:
                v = v / 255.0
    except ValueError:
        return 1.0
    return max(0.0, min(1.0, v))


def parse_color(value: Any) -> tuple[int, int, int, float] | None:
    """解析颜色为 `(r, g, b, alpha)`；无法解析返回 None。

    8 位 hex（`#RRGGBBAA`）按前 6 位为 RGB、后 2 位为 alpha 解析。
    4 位 hex（`#RGBA`）按每位扩展双写解析。
    """
    if value is None:
        return None
    if isinstance(value, (tuple, list)) and len(value) >= 3:
        try:
            r, g, b = (max(0, min(255, int(round(float(c))))) for c in value[:3])
            a = float(value[3]) if len(value) > 3 else 1.0
        except (TypeError, ValueError):
            return None
        if a > 1.0:
            a = a / 255.0
        return (r, g, b, max(0.0, min(1.0, a)))
    if not isinstance(value, str):
        return None
    s = value.strip()
    if not s or s.lower() in ("none", "inherit", "currentcolor", "initial"):
        return None
    low = s.lower()
    if low in _NAMED_COLORS:
        return _NAMED_COLORS[low]
    m_rgb = _RGB_RE.match(low)
    if m_rgb:
        r = _parse_channel(m_rgb.group(1))
        g = _parse_channel(m_rgb.group(2))
        b = _parse_channel(m_rgb.group(3))
        a = _parse_alpha(m_rgb.group(4))
        return (r, g, b, a)
    m_hex = _HEX_RE.match(s)
    if not m_hex:
        return None
    h = m_hex.group(1)
    try:
        if len(h) == 3:
            r, g, b = (int(c * 2, 16) for c in h)
            return (r, g, b, 1.0)
        if len(h) == 4:
            r, g, b, a = (int(c * 2, 16) for c in h)
            return (r, g, b, a / 255.0)
        if len(h) == 6:
            return (int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16), 1.0)
        if len(h) == 8:
            return (
                int(h[0:2], 16),
                int(h[2:4], 16),
                int(h[4:6], 16),
                int(h[6:8], 16) / 255.0,
            )
    except ValueError:
        return None
    return None


def _rel_luma_from_rgb(rgb: tuple[int, int, int]) -> float:
    chans: list[float] = []
    for c in rgb:
        cs = max(0, min(255, int(c))) / 255.0
        chans.append(cs / 12.92 if cs <= 0.03928 else ((cs + 0.055) / 1.055) ** 2.4)
    return 0.2126 * chans[0] + 0.7152 * chans[1] + 0.0722 * chans[2]


def relative_luminance(value: Any) -> float | None:
    """颜色的相对亮度（0.0–1.0）；无法解析返回 None。"""
    parsed = parse_color(value)
    if parsed is None:
        return None
    return _rel_luma_from_rgb(parsed[:3])


def luminance_to_rgb(luminance: float) -> tuple[int, int, int]:
    """按 WCAG 相对亮度反推等灰 sRGB 颜色（用于仅有 bg_luminance 的场景）。"""
    y = max(0.0, min(1.0, float(luminance)))
    if y <= 0.03928 / 12.92:
        c = y * 12.92
    else:
        c = 1.055 * (y ** (1.0 / 2.4)) - 0.055
    v = max(0, min(255, int(round(max(0.0, min(1.0, c)) * 255.0))))
    return (v, v, v)


def rgb_to_hex(rgb: tuple[int, int, int]) -> str:
    return "#{:02x}{:02x}{:02x}".format(
        max(0, min(255, int(rgb[0]))),
        max(0, min(255, int(rgb[1]))),
        max(0, min(255, int(rgb[2]))),
    )


def blend_over(fg: tuple[int, int, int, float], bg_rgb: tuple[int, int, int]) -> tuple[int, int, int]:
    a = max(0.0, min(1.0, float(fg[3])))
    return tuple(
        max(0, min(255, int(round(fg[i] * a + bg_rgb[i] * (1.0 - a)))))
        for i in range(3)
    )  # type: ignore[return-value]


def wcag_contrast_ratio(
    fg_color: Any,
    bg_color: Any,
) -> float | None:
    """WCAG 2.1 对比度；任一颜色无法解析返回 None。"""
    fg = parse_color(fg_color)
    bg = parse_color(bg_color)
    if fg is None or bg is None:
        return None
    bg_rgb = bg[:3]
    fg_rgb = fg[:3]
    if fg[3] < 0.999:
        fg_rgb = blend_over(fg, bg_rgb)
    if bg[3] < 0.999:
        bg_rgb = blend_over(bg, (0, 0, 0))
    l1 = _rel_luma_from_rgb(fg_rgb)
    l2 = _rel_luma_from_rgb(bg_rgb)
    hi, lo = max(l1, l2), min(l1, l2)
    return (hi + 0.05) / (lo + 0.05)


def contrast_against_bg_rgb(fg_color: Any, bg_rgb: tuple[int, int, int] | list[int]) -> float | None:
    """计算前景色对给定背景 RGB（0–255）的 WCAG 对比度。"""
    fg = parse_color(fg_color)
    if fg is None:
        return None
    bg = (int(bg_rgb[0]), int(bg_rgb[1]), int(bg_rgb[2]))
    fg_rgb = fg[:3]
    if fg[3] < 0.999:
        fg_rgb = blend_over(fg, bg)
    l1 = _rel_luma_from_rgb(fg_rgb)
    l2 = _rel_luma_from_rgb(bg)
    hi, lo = max(l1, l2), min(l1, l2)
    return (hi + 0.05) / (lo + 0.05)


def is_light_color(value: Any, threshold: float = 0.75) -> bool:
    """判断颜色是否接近白色/高亮（相对亮度 >= threshold）。"""
    lum = relative_luminance(value)
    return bool(lum is not None and lum >= threshold)


__all__ = [
    "blend_over",
    "contrast_against_bg_rgb",
    "is_light_color",
    "luminance_to_rgb",
    "parse_color",
    "relative_luminance",
    "rgb_to_hex",
    "wcag_contrast_ratio",
]

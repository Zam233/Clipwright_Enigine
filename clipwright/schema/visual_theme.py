"""CSS 视频视觉主题包（VisualStyleTheme）Schema 与静态安全校验器。

对齐不变量 #22 与未来规划 P0 #15 前置契约：
- 用受控 CSS 变量（``--cw-*``）与受限作用域样式（``.cw-theme-root``）描述成套美学语言；
- 禁止 ``@import``、``javascript:``、``expression(``、外链 ``url(http/https)`` 与任意 ``<script>`` 标签；
- 前端预览仅通过安全 CSS 自定义属性绑定渲染，禁止执行外部脚本或未净化 HTML。
"""

from __future__ import annotations

import re
from typing import Literal

from pydantic import BaseModel, Field, field_validator, model_validator

THEME_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{1,63}$")
TOKEN_KEY_RE = re.compile(r"^--cw-[a-z0-9-]+$")
HEX_COLOR_RE = re.compile(r"^#[0-9a-fA-F]{3,8}$")

ThemeSource = Literal["builtin", "plugin", "user"]

_FORBIDDEN_CSS_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"@import\b", re.IGNORECASE), "禁止使用 @import 外部样式"),
    (re.compile(r"javascript\s*:", re.IGNORECASE), "禁止使用 javascript: 协议"),
    (re.compile(r"expression\s*\(", re.IGNORECASE), "禁止使用 CSS expression()"),
    (re.compile(r"url\s*\(\s*['\"]?\s*(?:https?:|//|data:text/html)", re.IGNORECASE), "禁止加载外部或 HTML URL 资源"),
    (re.compile(r"<\s*/?\s*script\b", re.IGNORECASE), "禁止包含 script 标签"),
    (re.compile(r"behavior\s*:", re.IGNORECASE), "禁止使用 IE behavior 属性"),
    (re.compile(r"-moz-binding\s*:", re.IGNORECASE), "禁止使用 -moz-binding 属性"),
)


def validate_visual_theme_css(
    css_scoped: str,
    tokens: dict[str, str] | None = None,
) -> list[str]:
    """静态校验主题 CSS 与 token 字典，返回违规原因列表（空列表表示安全）。"""
    errors: list[str] = []

    for key, val in (tokens or {}).items():
        k = str(key or "").strip()
        v = str(val or "").strip()
        if not TOKEN_KEY_RE.match(k):
            errors.append(f"非法 token 键名「{k}」：必须以 --cw- 开头且仅含小写字母/数字/连字符")
        for pat, why in _FORBIDDEN_CSS_PATTERNS:
            if pat.search(v):
                errors.append(f"token「{k}」命中安全禁区：{why}")
                break

    css = str(css_scoped or "")
    for pat, why in _FORBIDDEN_CSS_PATTERNS:
        if pat.search(css):
            errors.append(f"css_scoped 命中安全禁区：{why}")

    if len(css) > 16000:
        errors.append("css_scoped 长度超过 16000 字符上限")

    return errors


class VisualStyleTheme(BaseModel):
    """视频视觉主题包（可同时驱动动效规划、样式预览卡片与后续创作规划书样张）。"""

    id: str
    name: str
    description: str = ""
    aspect_defaults: list[str] = Field(default_factory=lambda: ["16:9", "9:16"])
    tokens: dict[str, str] = Field(default_factory=dict)
    css_scoped: str = ""
    preview_swatches: list[str] = Field(default_factory=list)
    source: ThemeSource = "builtin"

    @field_validator("id")
    @classmethod
    def _check_id(cls, v: str) -> str:
        cleaned = (v or "").strip().lower()
        if not THEME_ID_RE.match(cleaned):
            raise ValueError("visual theme id 必须匹配 ^[a-z0-9][a-z0-9_-]{1,63}$")
        return cleaned

    @field_validator("preview_swatches")
    @classmethod
    def _check_swatches(cls, v: list[str]) -> list[str]:
        out: list[str] = []
        for item in v or []:
            s = str(item or "").strip()
            if s and HEX_COLOR_RE.match(s):
                out.append(s)
        return out[:6]

    @model_validator(mode="after")
    def _check_css_safety(self) -> "VisualStyleTheme":
        errs = validate_visual_theme_css(self.css_scoped, self.tokens)
        if errs:
            raise ValueError("; ".join(errs))
        return self


class VisualThemeCreateRequest(BaseModel):
    """创建或保存用户自建 CSS 视觉主题入参。"""

    id: str
    name: str
    description: str = ""
    aspect_defaults: list[str] = Field(default_factory=lambda: ["16:9", "9:16"])
    tokens: dict[str, str] = Field(default_factory=dict)
    css_scoped: str = ""
    preview_swatches: list[str] = Field(default_factory=list)

    @field_validator("name")
    @classmethod
    def _check_name(cls, v: str) -> str:
        cleaned = (v or "").strip()
        if not cleaned:
            raise ValueError("visual theme name 不能为空")
        return cleaned

    @model_validator(mode="after")
    def _check_css(self) -> "VisualThemeCreateRequest":
        cleaned = (self.id or "").strip().lower()
        if not THEME_ID_RE.match(cleaned):
            raise ValueError("visual theme id 必须匹配 ^[a-z0-9][a-z0-9_-]{1,63}$")
        self.id = cleaned
        errs = validate_visual_theme_css(self.css_scoped, self.tokens)
        if errs:
            raise ValueError("; ".join(errs))
        return self

"""CSS 视频视觉主题包仓库（6 套内置旗舰主题 + 用户自建主题安全落盘）。

所有主题均通过 ``validate_visual_theme_css`` 静态安全检查，供动效规划、
前端视觉选择器与后续新版创作规划书直接复用。
"""

from __future__ import annotations

from pathlib import Path
from typing import Optional

import yaml

from clipwright.config import logger
from clipwright.paths import anchor
from clipwright.schema.visual_theme import (
    VisualStyleTheme,
    VisualThemeCreateRequest,
    validate_visual_theme_css,
)

_DEFAULT_USER_THEMES_DIR = anchor("user_visual_themes")

_BUILTIN_THEMES: tuple[VisualStyleTheme, ...] = (
    VisualStyleTheme(
        id="editorial_dark_gold",
        name="黑金学术杂志",
        description="深炭黑底配香槟暖金与清晰衬线排版，适合知识区长片、商业深度解析与人文历史。",
        aspect_defaults=["16:9", "9:16"],
        tokens={
            "--cw-bg": "#0F1115",
            "--cw-surface": "#181B22",
            "--cw-primary": "#E6C17A",
            "--cw-accent": "#D97736",
            "--cw-text": "#F4F1EA",
            "--cw-muted": "#9CA3AF",
            "--cw-border": "#2D313B",
            "--cw-font-heading": "'Noto Serif SC', 'Source Han Serif SC', serif",
            "--cw-font-body": "'Noto Sans SC', 'PingFang SC', sans-serif",
            "--cw-font-caption": "'JetBrains Mono', monospace",
            "--cw-radius": "8px",
            "--cw-texture": "subtle-editorial-grain",
        },
        css_scoped=(
            ".cw-theme-root { background: var(--cw-bg); color: var(--cw-text); font-family: var(--cw-font-body); }\n"
            ".cw-theme-root .cw-title { font-family: var(--cw-font-heading); color: var(--cw-primary); letter-spacing: 0.04em; }\n"
            ".cw-theme-root .cw-card { background: var(--cw-surface); border: 1px solid var(--cw-border); border-radius: var(--cw-radius); }\n"
            ".cw-theme-root .cw-accent { color: var(--cw-accent); }"
        ),
        preview_swatches=["#0F1115", "#181B22", "#E6C17A", "#D97736"],
        source="builtin",
    ),
    VisualStyleTheme(
        id="vibe_obsidian_wire",
        name="墨黑骨白 Vibe",
        description="墨黑底色、骨白 1.5px 细线与极简代码级排版，打造高设计感 Vibe 知识动画。",
        aspect_defaults=["16:9", "9:16"],
        tokens={
            "--cw-bg": "#0B0D10",
            "--cw-surface": "#12151B",
            "--cw-primary": "#F2EFE9",
            "--cw-accent": "#FF5A36",
            "--cw-text": "#F2EFE9",
            "--cw-muted": "#7D8590",
            "--cw-border": "#2A2F3A",
            "--cw-font-heading": "'Space Grotesk', 'Noto Sans SC', sans-serif",
            "--cw-font-body": "'Inter', 'Noto Sans SC', sans-serif",
            "--cw-font-caption": "'JetBrains Mono', monospace",
            "--cw-radius": "4px",
            "--cw-texture": "hairline-grid",
        },
        css_scoped=(
            ".cw-theme-root { background: var(--cw-bg); color: var(--cw-text); font-family: var(--cw-font-body); }\n"
            ".cw-theme-root .cw-title { font-family: var(--cw-font-heading); letter-spacing: -0.02em; }\n"
            ".cw-theme-root .cw-card { background: transparent; border: 1px solid var(--cw-primary); border-radius: var(--cw-radius); }\n"
            ".cw-theme-root .cw-accent { color: var(--cw-accent); }"
        ),
        preview_swatches=["#0B0D10", "#F2EFE9", "#FF5A36", "#7D8590"],
        source="builtin",
    ),
    VisualStyleTheme(
        id="warm_paper_handdrawn",
        name="暖纸手绘白板",
        description="温润米白纸面、炭墨线条与温和马克笔强调色，适合手绘科普、教育讲解与轻松思辨。",
        aspect_defaults=["16:9", "9:16"],
        tokens={
            "--cw-bg": "#FAF6EE",
            "--cw-surface": "#FFFDF8",
            "--cw-primary": "#1E1B18",
            "--cw-accent": "#E86A33",
            "--cw-text": "#26221E",
            "--cw-muted": "#6E655C",
            "--cw-border": "#DED5C5",
            "--cw-font-heading": "'LXGW WenKai', 'Noto Serif SC', serif",
            "--cw-font-body": "'Noto Sans SC', sans-serif",
            "--cw-font-caption": "'Noto Sans SC', sans-serif",
            "--cw-radius": "14px",
            "--cw-texture": "warm-paper-fiber",
        },
        css_scoped=(
            ".cw-theme-root { background: var(--cw-bg); color: var(--cw-text); font-family: var(--cw-font-body); }\n"
            ".cw-theme-root .cw-title { font-family: var(--cw-font-heading); color: var(--cw-primary); }\n"
            ".cw-theme-root .cw-card { background: var(--cw-surface); border: 2px solid var(--cw-primary); border-radius: var(--cw-radius); }\n"
            ".cw-theme-root .cw-accent { color: var(--cw-accent); }"
        ),
        preview_swatches=["#FAF6EE", "#1E1B18", "#E86A33", "#4F8A6E"],
        source="builtin",
    ),
    VisualStyleTheme(
        id="clean_studio_pop",
        name="清透口播工作室",
        description="现代干净的高对比前景卡片与明快重点色，适合真人出镜口播包装、竖屏干货与生活 Vlog。",
        aspect_defaults=["9:16", "16:9"],
        tokens={
            "--cw-bg": "#141821",
            "--cw-surface": "#1F2633",
            "--cw-primary": "#FFFFFF",
            "--cw-accent": "#FFB800",
            "--cw-text": "#F8FAFC",
            "--cw-muted": "#94A3B8",
            "--cw-border": "#334155",
            "--cw-font-heading": "'Noto Sans SC', 'PingFang SC', sans-serif",
            "--cw-font-body": "'Noto Sans SC', sans-serif",
            "--cw-font-caption": "'Noto Sans SC', sans-serif",
            "--cw-radius": "12px",
            "--cw-texture": "clean-studio",
        },
        css_scoped=(
            ".cw-theme-root { background: var(--cw-bg); color: var(--cw-text); font-family: var(--cw-font-body); }\n"
            ".cw-theme-root .cw-title { font-family: var(--cw-font-heading); font-weight: 800; }\n"
            ".cw-theme-root .cw-card { background: var(--cw-surface); border: 1px solid var(--cw-border); border-radius: var(--cw-radius); }\n"
            ".cw-theme-root .cw-accent { color: var(--cw-accent); }"
        ),
        preview_swatches=["#141821", "#FFFFFF", "#FFB800", "#38BDF8"],
        source="builtin",
    ),
    VisualStyleTheme(
        id="cinema_amber_noir",
        name="胶片琥珀暗调",
        description="低饱和暗部、胶片琥珀高光与大字距银幕章节排版，适合电影感叙事、纪实短片与音乐 MV。",
        aspect_defaults=["16:9", "2.39:1"],
        tokens={
            "--cw-bg": "#0A0908",
            "--cw-surface": "#171412",
            "--cw-primary": "#EAE0D5",
            "--cw-accent": "#C87D4B",
            "--cw-text": "#F2ECE4",
            "--cw-muted": "#8C8278",
            "--cw-border": "#2E2824",
            "--cw-font-heading": "'Noto Serif SC', Georgia, serif",
            "--cw-font-body": "'Noto Sans SC', sans-serif",
            "--cw-font-caption": "'Cormorant Garamond', serif",
            "--cw-radius": "2px",
            "--cw-texture": "film-grain-35mm",
        },
        css_scoped=(
            ".cw-theme-root { background: var(--cw-bg); color: var(--cw-text); font-family: var(--cw-font-body); }\n"
            ".cw-theme-root .cw-title { font-family: var(--cw-font-heading); letter-spacing: 0.16em; text-transform: uppercase; }\n"
            ".cw-theme-root .cw-card { background: var(--cw-surface); border: 1px solid var(--cw-border); border-radius: var(--cw-radius); }\n"
            ".cw-theme-root .cw-accent { color: var(--cw-accent); }"
        ),
        preview_swatches=["#0A0908", "#EAE0D5", "#C87D4B", "#5E503F"],
        source="builtin",
    ),
    VisualStyleTheme(
        id="tech_slate_cyan",
        name="极客冷灰青光",
        description="冷静工业深灰底与精准青蓝高亮，配等宽数字排版，适合数码评测、硬核教程与游戏高光。",
        aspect_defaults=["16:9", "9:16"],
        tokens={
            "--cw-bg": "#0B1120",
            "--cw-surface": "#131C31",
            "--cw-primary": "#E2E8F0",
            "--cw-accent": "#22D3EE",
            "--cw-text": "#F1F5F9",
            "--cw-muted": "#94A3B8",
            "--cw-border": "#1E293B",
            "--cw-font-heading": "'Inter', 'Noto Sans SC', sans-serif",
            "--cw-font-body": "'Inter', 'Noto Sans SC', sans-serif",
            "--cw-font-caption": "'JetBrains Mono', monospace",
            "--cw-radius": "6px",
            "--cw-texture": "precision-grid",
        },
        css_scoped=(
            ".cw-theme-root { background: var(--cw-bg); color: var(--cw-text); font-family: var(--cw-font-body); }\n"
            ".cw-theme-root .cw-title { font-family: var(--cw-font-heading); font-weight: 700; }\n"
            ".cw-theme-root .cw-card { background: var(--cw-surface); border: 1px solid var(--cw-border); border-radius: var(--cw-radius); }\n"
            ".cw-theme-root .cw-accent { color: var(--cw-accent); }"
        ),
        preview_swatches=["#0B1120", "#131C31", "#22D3EE", "#E2E8F0"],
        source="builtin",
    ),
)


class VisualThemeStore:
    """CSS 视觉主题仓库（内置只读 + 用户安全扩展）。"""

    def __init__(self, user_dir: Path | None = None) -> None:
        self._user_dir = Path(user_dir) if user_dir else _DEFAULT_USER_THEMES_DIR
        self._builtin_map: dict[str, VisualStyleTheme] = {t.id: t for t in _BUILTIN_THEMES}
        self._plugin_map: dict[str, VisualStyleTheme] = {}

    def register_plugin_theme(self, theme: VisualStyleTheme) -> None:
        errs = validate_visual_theme_css(theme.css_scoped, theme.tokens)
        if errs:
            raise ValueError("; ".join(errs))
        self._plugin_map[theme.id] = theme.model_copy(update={"source": "plugin"})

    def _scan_user_themes(self) -> dict[str, VisualStyleTheme]:
        out: dict[str, VisualStyleTheme] = {}
        if not self._user_dir.is_dir():
            return out
        for path in sorted(self._user_dir.glob("*.yaml")):
            try:
                raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
                if isinstance(raw, dict):
                    raw.setdefault("id", path.stem)
                    raw["source"] = "user"
                    theme = VisualStyleTheme.model_validate(raw)
                    out[theme.id] = theme
            except Exception as exc:
                logger.warning("加载用户视觉主题失败 (%s): %s", path, exc)
        return out

    def _all_map(self) -> dict[str, VisualStyleTheme]:
        merged = dict(self._builtin_map)
        merged.update(self._plugin_map)
        merged.update(self._scan_user_themes())
        return merged

    def list_themes(self) -> list[VisualStyleTheme]:
        items = list(self._all_map().values())
        rank = {"builtin": 0, "plugin": 1, "user": 2}
        items.sort(key=lambda t: (rank.get(t.source, 9), t.id))
        return items

    def get_theme(self, theme_id: str) -> Optional[VisualStyleTheme]:
        tid = (theme_id or "").strip().lower()
        if not tid:
            return None
        return self._all_map().get(tid)

    def exists(self, theme_id: str) -> bool:
        return self.get_theme(theme_id) is not None

    def create_or_update_theme(self, req: VisualThemeCreateRequest) -> VisualStyleTheme:
        if req.id in self._builtin_map:
            raise PermissionError(f"内置视觉主题「{req.id}」不可覆盖，请使用新的 id 保存")
        theme = VisualStyleTheme(
            id=req.id,
            name=req.name,
            description=req.description,
            aspect_defaults=list(req.aspect_defaults),
            tokens=dict(req.tokens),
            css_scoped=req.css_scoped,
            preview_swatches=list(req.preview_swatches),
            source="user",
        )
        self._user_dir.mkdir(parents=True, exist_ok=True)
        path = self._user_dir / f"{theme.id}.yaml"
        path.write_text(
            yaml.safe_dump(theme.model_dump(mode="json"), allow_unicode=True, sort_keys=False),
            encoding="utf-8",
        )
        return theme


_GLOBAL_THEME_STORE = VisualThemeStore()


def get_visual_theme_store() -> VisualThemeStore:
    return _GLOBAL_THEME_STORE

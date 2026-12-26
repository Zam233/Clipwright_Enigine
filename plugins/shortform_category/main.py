"""短视频类型插件 — 抖音/TikTok/Shorts 竖屏短视频剪辑策略。

特点：
  - 9:16 竖屏 (1080x1920)
  - 1-3 秒超短镜头，快节奏
  - Hook 优先结构（前 1.5 秒抓眼球）
  - 文字密集（大字幕、关键词弹出）
  - 快速转场（硬切/闪白/缩放）
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from clipwright.category.base import BaseCategoryPlugin
from clipwright.plugins.contribution import Contribution, ContributionKind
from clipwright.schema.plugin import PluginManifest, PluginKind


class ShortformCategoryPlugin(BaseCategoryPlugin):
    plugin_id = "shortform_category"
    display_name = "竖屏爆款短片"
    description = "适配抖音/小红书/Shorts 的 9:16 竖屏强钩子快节奏成片"
    tags = ["短视频", "竖屏", "自媒体"]
    sort_order = 120
    cover_path = str(Path(__file__).resolve().parent / "cover.jpg")
    manifest = PluginManifest(
        id="shortform_category", name="Short-form Video Type", version="1.0.0",
        kind=PluginKind.CATEGORY,
        description="Vertical short-form video for Douyin/TikTok/Shorts",
        author="Clipwright Team",
    )

    def translate_persona(self, params) -> dict:
        return {"style": "shortform", "cut_density": "very_high", "aspect": "9:16"}

    def get_shot_params(self, translated=None) -> dict:
        return {
            "min_shot_sec": 1.0,
            "max_shot_sec": 3.0,
            "transition_type": "cut",
            "transition_duration_sec": 0.1,
            "cut_on_beat": True,
        }

    def get_structure_template(self) -> list[dict]:
        return [
            {"role": "hook", "weight": 1.0, "desc": "前 1.5 秒抓眼球（悬念/冲突/亮点）"},
            {"role": "content", "weight": 4.0, "desc": "快节奏内容主体"},
            {"role": "cta", "weight": 0.5, "desc": "结尾引导（关注/点赞/评论）"},
        ]

    def get_annotation_templates(self) -> list[dict]:
        return [
            {"type": "big_subtitle", "position": "center-bottom", "style": "bold_outline", "font_size": 56},
            {"type": "keyword_popup", "position": "center", "style": "bounce", "font_size": 72},
            {"type": "emoji_reaction", "position": "top-right", "style": "pop"},
            {"type": "progress_bar", "position": "top", "style": "thin"},
        ]

    def get_pacing(self) -> dict:
        return {
            "cuts_per_minute": 30,
            "text_density": "very_high",
            "animation_style": "energetic",
            "bgm_volume": 0.4,
        }

    def get_mg_style_guidance(self) -> str:
        return (
            "竖屏短视频的 MG 动画风格：高密度、强视觉、3 秒抓眼球。"
            "偏好超大标题冲击、关键词弹跳、进度条、贴纸式标注；"
            "动效极快（0.1-0.25s），每帧都有变化，"
            "配色大胆高饱和，字体粗大带描边，适配 9:16 竖屏布局。"
        )

    def get_dimensions(self) -> dict:
        return {"width": 1080, "height": 1920, "aspect": "9:16"}

    def get_creative_bundle(self):
        """六元蓝图：继承官方预设的软性编排建议（预设缺失时兜底）。"""
        bundle = super().get_creative_bundle()
        if not bundle.stage_orchestration.recommended_order:
            from clipwright.schema.creative_bundle import StageOrchestrationHint

            bundle.stage_orchestration = StageOrchestrationHint(
                recommended_order=[
                    "structure", "material", "edit", "audio", "animation", "quality",
                ],
                optional_stages=["material"],
                stage_notes={
                    "edit": "黄金 3 秒钩子前置，保持快节奏切换",
                    "audio": "绑定口播原声或短促配音与大字幕",
                    "animation": "前景大字与关键标签避开底部安全区",
                },
                rationale="竖屏短视频以素材与快剪先立钩子，声音与大字强化留存",
            ).normalized()
        return bundle.normalized()

    def contributions(self) -> list[Any]:
        """新契约（P1 迁移）：视频类型 + 强制竖屏的 PRE_RENDER 钩子。"""
        return [
            Contribution(ContributionKind.CATEGORY, self.plugin_id, self),
            Contribution(
                ContributionKind.HOOK, "shortform_force_vertical", self._inject_vertical,
                meta={"point": "pre_render"},
            ),
        ]

    @staticmethod
    def _inject_vertical(context: dict[str, Any]) -> dict[str, Any]:
        """PRE_RENDER hook: 仅当请求显式选择本插件类型时才改竖屏尺寸。

        ``category_id`` 由宿主 RenderRequest 提供，旧客户端和手动导出为空。
        禁止从宽高、preset 或 timeline.metadata 猜测类别：那会让所有成片被
        无条件改成 1080x1920。
        """
        if str(context.get("category_id") or "") != "shortform_category":
            return {}
        settings = context.get("settings", {})
        if not isinstance(settings, dict):
            return {}
        settings["width"] = 1080
        settings["height"] = 1920
        context["settings"] = settings
        return context

    def shutdown(self) -> None:
        pass


__all__ = ["ShortformCategoryPlugin"]

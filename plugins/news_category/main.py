"""新闻评论视频类型插件。

特点：下三分之一人名条、来源引用叠加、分屏对比、正式节奏、证据高亮动画。
"""
from __future__ import annotations

from pathlib import Path
from typing import Any

from clipwright.category.base import BaseCategoryPlugin
from clipwright.plugins.contribution import Contribution, ContributionKind
from clipwright.schema.plugin import PluginManifest, PluginKind


class NewsCategoryPlugin(BaseCategoryPlugin):
    plugin_id = "news_category"
    display_name = "热点新闻锐评"
    description = "快节奏资讯播报与观点拆解，适配新闻卡片、引用高亮与数据条"
    tags = ["资讯", "观点锐评", "热点"]
    sort_order = 110
    cover_path = str(Path(__file__).resolve().parent / "cover.jpg")
    manifest = PluginManifest(id="news_category", name="News Commentary Type", version="1.0.0",
        kind=PluginKind.CATEGORY, description="News/commentary video editing strategy", author="Clipwright Team")

    def translate_persona(self, params) -> dict:
        return {"style": "news", "cut_density": "low"}

    def get_shot_params(self, translated=None) -> dict:
        return {"min_shot_sec": 4.0, "max_shot_sec": 12.0, "transition_type": "fade", "transition_duration_sec": 0.5, "cut_on_beat": False}

    def get_structure_template(self) -> list[dict]:
        return [{"role": "headline", "weight": 1.0, "desc": "新闻标题/导语"}, {"role": "report", "weight": 3.0, "desc": "事件报道"},
                {"role": "analysis", "weight": 2.0, "desc": "分析评论"}, {"role": "evidence", "weight": 1.5, "desc": "证据/数据展示"},
                {"role": "conclusion", "weight": 1.0, "desc": "总结观点"}]

    def get_annotation_templates(self) -> list[dict]:
        return [{"type": "lower_third", "position": "bottom-left", "style": "name_bar"},
                {"type": "source_citation", "position": "bottom-right", "style": "small_italic"},
                {"type": "split_screen", "position": "center", "style": "dual_pane"},
                {"type": "data_highlight", "position": "center", "style": "emphasis_box"}]

    def get_pacing(self) -> dict:
        return {"cuts_per_minute": 8, "text_density": "high", "animation_style": "formal", "bgm_volume": 0.1}

    def get_mg_style_guidance(self) -> str:
        return (
            "新闻评论的 MG 动画风格：正式、权威、信息密度高。"
            "偏好数据/证据可视化（占比饼图、趋势折线、时间线）、"
            "来源引用角标、人物标题栏；动效沉稳（0.4-0.7s），"
            "配色克制（深蓝/白/灰），排版规整，避免花哨特效。"
        )

    def contributions(self) -> list[Any]:
        """新契约（P1 迁移）：类型插件把自身作为「视频类型」贡献出去。"""
        return [Contribution(ContributionKind.CATEGORY, self.plugin_id, self)]

    def get_creative_bundle(self):
        """六元蓝图：继承官方预设的软性编排建议（预设缺失时兜底）。"""
        bundle = super().get_creative_bundle()
        if not bundle.stage_orchestration.recommended_order:
            from clipwright.schema.creative_bundle import StageOrchestrationHint

            bundle.stage_orchestration = StageOrchestrationHint(
                recommended_order=[
                    "structure", "audio", "material", "edit", "animation", "quality",
                ],
                optional_stages=["material"],
                stage_notes={
                    "audio": "先锁定新闻导语与观点口播时间轴",
                    "material": "按报道节点匹配信源画面与现场素材",
                    "edit": "按事件脉络组装报道与分析段落",
                    "animation": "用引用角标与时间轴强化信源可查性",
                },
                rationale="新闻播报以口播导语与事实时间轴先行，画面与引用动画服务信源可信度",
            ).normalized()
        return bundle.normalized()

    def shutdown(self) -> None: pass

__all__ = ["NewsCategoryPlugin"]

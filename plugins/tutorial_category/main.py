"""教程视频类型插件 — 教育/教程内容的剪辑策略。

特点：
  - 较长镜头（5-15 秒），适合演示和讲解
  - 步骤化结构（intro → step1 → step2 → ... → summary）
  - 代码/文字高亮动画
  - 章节标记
  - 慢节奏剪辑，强调清晰度
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from clipwright.category.base import BaseCategoryPlugin
from clipwright.plugins.contribution import Contribution, ContributionKind
from clipwright.schema.plugin import PluginManifest, PluginKind


class TutorialCategoryPlugin(BaseCategoryPlugin):
    plugin_id = "tutorial_category"
    display_name = "实操教程录屏"
    description = "分步骤教学与录屏演示，自动高亮关键操作与重点提示条"
    tags = ["教程", "科技数码", "录屏"]
    sort_order = 100
    cover_path = str(Path(__file__).resolve().parent / "cover.jpg")
    manifest = PluginManifest(
        id="tutorial_category", name="Tutorial Video Type", version="1.0.0",
        kind=PluginKind.CATEGORY,
        description="Educational/tutorial video editing strategy",
        author="Clipwright Team",
    )

    def translate_persona(self, params) -> dict:
        return {"style": "tutorial", "cut_density": "low"}

    def get_shot_params(self, translated=None) -> dict:
        return {
            "min_shot_sec": 5.0,
            "max_shot_sec": 15.0,
            "transition_type": "fade",
            "transition_duration_sec": 0.8,
            "cut_on_beat": False,
        }

    def get_structure_template(self) -> list[dict]:
        return [
            {"role": "intro", "weight": 1.0, "desc": "课程/教程开头引入"},
            {"role": "step", "weight": 3.0, "desc": "分步讲解（可重复多次）"},
            {"role": "demo", "weight": 2.0, "desc": "实操演示"},
            {"role": "summary", "weight": 1.0, "desc": "总结回顾"},
        ]

    def get_annotation_templates(self) -> list[dict]:
        return [
            {"type": "chapter_marker", "position": "top-left", "style": "minimal"},
            {"type": "step_number", "position": "top-right", "style": "badge"},
            {"type": "code_highlight", "position": "bottom", "style": "monospace"},
            {"type": "key_point", "position": "center", "style": "emphasis"},
        ]

    def get_pacing(self) -> dict:
        return {
            "cuts_per_minute": 6,
            "text_density": "high",
            "animation_style": "clean",
            "bgm_volume": 0.15,
        }

    def get_mg_style_guidance(self) -> str:
        return (
            "教程/教学类视频的 MG 动画风格：清晰、简洁、教学化。"
            "偏好步骤序号、章节标记、代码高亮、操作示意箭头、流程框图；"
            "动效平缓（0.3-0.5s），配色清爽（蓝/绿/白），"
            "图形规范对齐，把信息讲清楚比炫技更重要。"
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
                    "audio": "先确定分步讲解旁白与提示词时间点",
                    "material": "收集对应步骤的 IDE / 录屏素材",
                    "edit": "按步骤节奏保留关键操作停留",
                    "animation": "用步骤编号与快捷键高亮聚焦关键点击区",
                },
                rationale="实操教程先理清步骤口播节奏，再匹配录屏与聚焦动画确保可复现性",
            ).normalized()
        return bundle.normalized()

    def shutdown(self) -> None:
        pass


__all__ = ["TutorialCategoryPlugin"]

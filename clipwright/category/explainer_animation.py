"""知识动画图解插件 (explainer_animation)。

剪辑特征：以动态图解、流程拆解、信息版式卡为核心，把抽象概念直观可视化。
"""

from __future__ import annotations

from typing import Any

from clipwright.category.base import BaseCategoryPlugin, with_slots
from clipwright.schema.category_spec import (
    ParamRule,
    PromptBundle,
    PromptSlot,
    SignatureTrait,
)
from clipwright.schema.persona import ParameterLayer


class ExplainerAnimationPlugin(BaseCategoryPlugin):
    plugin_id = "explainer_animation"
    display_name = "知识动画图解"
    description = "用直观动态图解、版式卡与分步可视化拆解复杂概念与原理"
    tags = ["知识", "科学科普", "动画"]
    sort_order = 40
    is_builtin = True

    def translate_persona(self, params: ParameterLayer) -> dict[str, Any]:
        rhythm = params.rhythm
        density_map = {
            "low": {"base_shot_ms": 8000, "min_shot_ms": 2500, "max_shot_ms": 16000},
            "medium": {"base_shot_ms": 5500, "min_shot_ms": 1800, "max_shot_ms": 12000},
            "high": {"base_shot_ms": 3500, "min_shot_ms": 1000, "max_shot_ms": 8000},
        }
        shot_params = density_map.get(rhythm.cut_density_tier, density_map["medium"])
        if getattr(rhythm, "base_shot_duration_ms", None):
            shot_params = {
                **shot_params,
                "base_shot_ms": int(rhythm.base_shot_duration_ms),
            }
        return {
            "shot_params": shot_params,
            "cut_profile": "diagram_paced",
            "transition_weights": {"hard_cut": 0.65, "dissolve": 0.25, "fade": 0.1},
            "annotation_templates": ["hook", "diagram_step", "metric_callout", "summary_card"],
        }

    def get_shot_params(self, translated: dict[str, Any]) -> dict[str, Any]:
        return translated.get("shot_params", {})

    def get_structure_template(self) -> str:
        return (
            "问题抛锚（约12%）：用一个直觉冲突或生活现象提出核心问题，配简洁主题封面卡\n"
            "原理拆解（约55%）：按步骤逐层展开结构图、因果链与数据对比，每一步一个清晰视觉焦点\n"
            "类比与实证（约20%）：把抽象模型映射到真实案例，辅以对比图表或关键数据高亮\n"
            "一图总结（约13%）：汇总知识框架总览卡，帮助观众形成记忆锚点"
        )

    def get_annotation_templates(self) -> list[str]:
        return ["hook", "diagram_step", "metric_callout", "summary_card"]

    def get_prompt_bundle(self) -> PromptBundle:
        return with_slots(
            super().get_prompt_bundle(),
            genre=PromptSlot(
                text=(
                    "知识动画图解的核心是「一图胜千言」：将口播讲解转化为分步演进的几何图解、"
                    "流程节点、数据对比与概念模型，每个镜头只讲清一个机制步骤。"
                ),
                priority=90,
            ),
            anti_patterns=PromptSlot(
                text="禁止大段纯文字墙铺满画面；不要在无视觉变化的空背景上停顿过久。",
                priority=85,
            ),
            animation=PromptSlot(
                text=(
                    "高频使用结构化 MG 图解：流程图、对比柱状图、概念关系网、步骤序号卡与高亮箭头；"
                    "元素入场严格跟随旁白节奏，配色统一清爽、层次分明。"
                ),
                priority=90,
            ),
        )

    def get_param_rules(self) -> list[ParamRule]:
        return [
            ParamRule(
                key="base_shot_ms",
                mode="floor",
                value=2200,
                enforce="soft",
                reason="图解动画需要留给观众看懂节点关系的时间",
            ),
        ]

    def get_signature_traits(self) -> list[SignatureTrait]:
        return [
            SignatureTrait(
                name="avg_shot_ms",
                mode="require_ge",
                value=2000,
                enforce="soft",
                reason="保证图解元素有完整的入场与阅读窗口",
            ),
        ]

    def get_mg_style_guidance(self) -> str:
        return (
            "知识动画图解的 MG 风格：清晰、现代扁平/2.5D 科普插画风。"
            "偏好分步节点高亮、流畅贝塞尔连线、数据条形/折线动画与清爽网格排版；"
            "缓动自然有弹性（0.3-0.5s），高对比主色突出当前讲解节点。"
        )

"""口播包装插件 (talking_head)。

专为口播视频/录音/口播稿设计：去气口精剪、跳切微缩放、重点关键词弹字与信息卡包装。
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


class TalkingHeadPlugin(BaseCategoryPlugin):
    plugin_id = "talking_head"
    display_name = "口播包装"
    description = "上传口播视频、录音或文稿，自动去气口精剪、重点弹字与画面包装"
    tags = ["口播", "自媒体", "知识分享"]
    sort_order = 20
    is_builtin = True

    def translate_persona(self, params: ParameterLayer) -> dict[str, Any]:
        rhythm = params.rhythm
        density_map = {
            "low": {"base_shot_ms": 6000, "min_shot_ms": 1500, "max_shot_ms": 14000},
            "medium": {"base_shot_ms": 4000, "min_shot_ms": 1000, "max_shot_ms": 10000},
            "high": {"base_shot_ms": 2500, "min_shot_ms": 600, "max_shot_ms": 6500},
        }
        shot_params = density_map.get(rhythm.cut_density_tier, density_map["medium"])
        if getattr(rhythm, "base_shot_duration_ms", None):
            shot_params = {
                **shot_params,
                "base_shot_ms": int(rhythm.base_shot_duration_ms),
            }
        return {
            "shot_params": shot_params,
            "cut_profile": "speech_tight",
            "transition_weights": {"hard_cut": 0.85, "dissolve": 0.1, "fade": 0.05},
            "annotation_templates": ["hook", "keyword", "chapter_card", "broll_insert"],
        }

    def get_shot_params(self, translated: dict[str, Any]) -> dict[str, Any]:
        return translated.get("shot_params", {})

    def get_structure_template(self) -> str:
        return (
            "黄金开场（约10%）：直抛痛点或反常识结论，紧贴人声开句不留空拍\n"
            "核心观点拆解（约65%）：围绕口播主线做去停顿精剪，"
            "每 1-2 个观点穿插 B-roll 或关键词信息卡\n"
            "金句收束（约25%）：总结行动建议或情绪共鸣，清晰字幕高亮收尾"
        )

    def get_annotation_templates(self) -> list[str]:
        return ["hook", "keyword", "chapter_card", "broll_insert"]

    def get_prompt_bundle(self) -> PromptBundle:
        return with_slots(
            super().get_prompt_bundle(),
            genre=PromptSlot(
                text=(
                    "口播包装的核心是「人声叙事紧凑 + 视觉不单调」：优先保留干净的原声口播，"
                    "裁掉长气口、卡顿与重说，在关键论点处叠加重点弹字、章节卡或少量高相关 B-roll。"
                ),
                priority=90,
            ),
            anti_patterns=PromptSlot(
                text="避免把人物脸部遮挡在密集装饰动画下面；避免在口播未说完时生硬切走声音。",
                priority=85,
            ),
            edit=PromptSlot(
                text=(
                    "优先走口播精剪路径：先按语音停顿与语义裁切，"
                    "再在观点切换处叠加 B-roll 或轻微景别变化。"
                ),
                priority=85,
            ),
            animation=PromptSlot(
                text="偏好极简重点关键词弹出、人物旁侧要点卡片、轻量章节角标；保持画面主体仍是讲述者。",
                priority=75,
            ),
        )

    def get_param_rules(self) -> list[ParamRule]:
        return [
            ParamRule(
                key="transition_weights.hard_cut",
                mode="floor",
                value=0.6,
                enforce="soft",
                reason="口播剪辑以干脆硬切为主，避免过多溶图拖慢语速感",
            ),
        ]

    def get_signature_traits(self) -> list[SignatureTrait]:
        return [
            SignatureTrait(
                name="avg_shot_ms",
                mode="require_le",
                value=10000,
                enforce="soft",
                reason="口播包装需保持适度画面变化或信息卡点缀",
            ),
        ]

    def get_mg_style_guidance(self) -> str:
        return (
            "口播包装的 MG 风格：现代、干净、高可读性。"
            "重点放在金句关键词弹字、左右分栏要点卡、顶部章节徽标与轻量指示箭头；"
            "动效利落（0.2-0.35s），避免遮挡人像五官区域。"
        )

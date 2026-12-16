"""电影感叙事插件 (cinematic_story)。

剪辑特征：强调镜头呼吸感、情绪递进、胶片质感调色与留白转场。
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


class CinematicStoryPlugin(BaseCategoryPlugin):
    plugin_id = "cinematic_story"
    display_name = "电影感叙事"
    description = "一句话、一段脚本或素材拍成电影质感，强调镜头呼吸、光影与情绪节奏"
    tags = ["影视", "纪录片", "情绪大片"]
    sort_order = 30
    is_builtin = True

    def translate_persona(self, params: ParameterLayer) -> dict[str, Any]:
        rhythm = params.rhythm
        density_map = {
            "low": {"base_shot_ms": 9000, "min_shot_ms": 3000, "max_shot_ms": 18000},
            "medium": {"base_shot_ms": 6000, "min_shot_ms": 2000, "max_shot_ms": 14000},
            "high": {"base_shot_ms": 3800, "min_shot_ms": 1200, "max_shot_ms": 9000},
        }
        shot_params = density_map.get(rhythm.cut_density_tier, density_map["medium"])
        if getattr(rhythm, "base_shot_duration_ms", None):
            shot_params = {
                **shot_params,
                "base_shot_ms": int(rhythm.base_shot_duration_ms),
            }
        return {
            "shot_params": shot_params,
            "cut_profile": "cinematic_breathe",
            "transition_weights": {"hard_cut": 0.45, "dissolve": 0.35, "fade": 0.2},
            "annotation_templates": ["opening_title", "atmosphere_beat", "climax_silence"],
        }

    def get_shot_params(self, translated: dict[str, Any]) -> dict[str, Any]:
        return translated.get("shot_params", {})

    def get_structure_template(self) -> str:
        return (
            "定场与氛围（约15%）：空镜、环境声与克制的片头字幕，建立时间与空间质感\n"
            "起承推进（约45%）：景别交替（远景→中景→特写），用画面动作而非堆字推动故事\n"
            "情绪高点（约25%）：配乐推升与精准留白，聚焦关键人物或决定性画面\n"
            "余韵收尾（约15%）：渐弱配乐、慢镜头或定格留白，保留电影片尾余味"
        )

    def get_annotation_templates(self) -> list[str]:
        return ["opening_title", "atmosphere_beat", "climax_silence"]

    def get_prompt_bundle(self) -> PromptBundle:
        return with_slots(
            super().get_prompt_bundle(),
            genre=PromptSlot(
                text=(
                    "电影感叙事追求「画面讲故事 + 情绪有起伏」：给关键镜头留出呼吸时间，"
                    "用景别转换、光影氛围与音乐留白塑造银幕感，文字包装必须极简克制。"
                ),
                priority=90,
            ),
            anti_patterns=PromptSlot(
                text="禁止花哨综艺贴纸、密集进度条或弹窗式信息轰炸；不要高频碎切破坏情绪连贯。",
                priority=85,
            ),
            edit=PromptSlot(
                text="切点顺应动作惯性与情绪落点，段落切换适度使用叠化或黑场淡入淡出。",
                priority=80,
            ),
            animation=PromptSlot(
                text="仅在片头、章节过渡与片尾使用极简电影衬线标题与细微渐显，绝不喧宾夺主。",
                priority=75,
            ),
        )

    def get_param_rules(self) -> list[ParamRule]:
        return [
            ParamRule(
                key="base_shot_ms",
                mode="floor",
                value=2500,
                enforce="soft",
                reason="电影感镜头需要足够的停留与呼吸感",
            ),
        ]

    def get_signature_traits(self) -> list[SignatureTrait]:
        return [
            SignatureTrait(
                name="avg_shot_ms",
                mode="require_ge",
                value=2500,
                enforce="soft",
                reason="电影叙事节奏稳健，镜头普遍长于快剪短视频",
            ),
        ]

    def get_mg_style_guidance(self) -> str:
        return (
            "电影感叙事的 MG 风格：极简、克制、大银幕排版。"
            "偏爱宽字距片头字幕、细线分隔章节卡与柔和淡入淡出（0.6-1.0s），"
            "配色低饱和胶片调，绝不使用高饱和弹窗与故障特效。"
        )

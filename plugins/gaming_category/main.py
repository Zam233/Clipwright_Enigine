"""游戏集锦视频类型插件。

特点：反应摄像头 PIP、击杀信息叠加、快速缩放高光、Meme 音效触发、按游戏回合分章。
"""
from __future__ import annotations

from pathlib import Path
from typing import Any
from clipwright.category.base import BaseCategoryPlugin
from clipwright.plugins.contribution import Contribution, ContributionKind
from clipwright.schema.plugin import PluginManifest, PluginKind

class GamingCategoryPlugin(BaseCategoryPlugin):
    plugin_id = "gaming_category"
    display_name = "游戏高光集锦"
    description = "高燃操作镜头、节奏卡点剪辑与击杀/名场面视觉强化"
    tags = ["游戏", "高光集锦", "踩点"]
    sort_order = 90
    cover_path = str(Path(__file__).resolve().parent / "cover.jpg")
    manifest = PluginManifest(id="gaming_category", name="Gaming Video Type", version="1.0.0",
        kind=PluginKind.CATEGORY, description="Gaming highlight video editing strategy", author="Clipwright Team")

    def translate_persona(self, params) -> dict:
        return {"style": "gaming", "cut_density": "high"}

    def get_shot_params(self, translated=None) -> dict:
        return {"min_shot_sec": 1.5, "max_shot_sec": 6.0, "transition_type": "cut", "transition_duration_sec": 0.05, "cut_on_beat": True}

    def get_structure_template(self) -> list[dict]:
        return [{"role": "intro", "weight": 0.5, "desc": "高能预告"}, {"role": "gameplay", "weight": 5.0, "desc": "游戏实况"},
                {"role": "highlight", "weight": 2.0, "desc": "精彩击杀/操作回放"}, {"role": "outro", "weight": 0.5, "desc": "结尾订阅引导"}]

    def get_annotation_templates(self) -> list[dict]:
        return [{"type": "kill_feed", "position": "top-right", "style": "fps_overlay"},
                {"type": "reaction_pip", "position": "bottom-left", "style": "circle_cam"},
                {"type": "zoom_highlight", "position": "center", "style": "punch_in"},
                {"type": "meme_sfx", "position": "center", "style": "pop"}]

    def get_pacing(self) -> dict:
        return {"cuts_per_minute": 25, "text_density": "medium", "animation_style": "energetic", "bgm_volume": 0.3}

    def get_mg_style_guidance(self) -> str:
        return (
            "游戏集锦的 MG 动画风格：高能电竞、霓虹科技、冲击感。"
            "偏好击杀/胜率/排名数据可视化、KDA 计数、技能图标特效、"
            "故障闪烁与镜头缩放冲击；动效快速（0.15-0.35s），"
            "配色高饱和（电光蓝/霓虹紫/荧光绿），带发光描边与颗粒质感。"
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
                    "structure", "material", "edit", "audio", "animation", "quality",
                ],
                optional_stages=["material"],
                stage_notes={
                    "edit": "按高光瞬态完成快切与回放节奏",
                    "audio": "踩点音效与解说节奏对齐击杀节拍",
                    "animation": "HUD 标注放在角落安全区，避开准星",
                },
                rationale="游戏集锦以高光素材与节奏剪辑为主，音效和 HUD 服从战局可读性",
            ).normalized()
        return bundle.normalized()

    def shutdown(self) -> None: pass

__all__ = ["GamingCategoryPlugin"]

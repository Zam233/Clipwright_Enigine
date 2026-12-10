"""text-motion-llm plugin entry (Contribution v2 + R3-BE-1 two-stage alignment)."""
from __future__ import annotations

from typing import Any

from clipwright.plugins.base import BasePlugin
from clipwright.plugins.contribution import Contribution, ContributionKind
from clipwright.schema.tool import ToolExecResult, ToolStatus
from clipwright.tool.base import BaseTool

from .author import TextMotionAuthor


class TextMotionAnimationPlanTool(BaseTool):
    """面向文字动效的 Stage A 蓝图规划工具（capability=animation_plan）。"""

    name = "text_motion_animation_plan"
    description = "生成文字动效（kinetic typography）Stage A 蓝图"
    capability = "animation_plan"
    capability_priority = 5
    permission_tier = "read"
    supported_agents: tuple[str, ...] = ("master", "animation", "scene")

    async def execute(
        self,
        *,
        clip_id: str = "clip_0",
        scene_id: str = "",
        text_segments: list[str] | None = None,
        duration_sec: float = 3.0,
        shot_type: str = "kinetic_typo",
        visual_direction: dict[str, Any] | None = None,
        **_kwargs: Any,
    ) -> ToolExecResult:
        vd = dict(visual_direction or {})
        palette = dict(vd.get("color_palette") or {
            "primary": "#4F6BED",
            "accent": "#F59E0B",
            "surface": "#0E101A",
            "caption_text": "#FFFFFF",
        })
        typography = dict(vd.get("typography") or {"heading_font": "Noto Sans SC", "body_font": "Noto Sans SC"})
        segs = list(text_segments or ["重点文字"])
        dur = max(0.5, float(duration_sec or 3.0))
        step = round(dur / max(1, len(segs) + 1), 2)
        beats = [
            {"at_sec": round(i * step, 2), "action": "kinetic_pop", "detail": f"逐词强调：{txt[:24]}"}
            for i, txt in enumerate(segs)
        ]
        return ToolExecResult(
            status=ToolStatus.SUCCESS,
            output={
                "clip_id": clip_id,
                "scene_id": scene_id,
                "shot_type": shot_type or "kinetic_typo",
                "motion_intent": "文字动效节奏逐段强调，保持高对比度与安全边距",
                "duration_sec": dur,
                "text_segments": segs,
                "layout_zones": [
                    {"zone": "kinetic_center", "x": 180, "y": 420, "width": 1560, "height": 220},
                ],
                "beats": beats,
                "palette": palette,
                "typography": typography,
            },
        )


class TextMotionAnimationCodegenTool(BaseTool):
    """面向文字动效的 Stage B 安全结构化 mg_def 生成工具（capability=animation_codegen）。"""

    name = "text_motion_animation_codegen"
    description = "依据 Stage A 文字动效蓝图生成白名单结构化 mg_def（无 HTML/脚本）"
    capability = "animation_codegen"
    capability_priority = 5
    permission_tier = "read"
    supported_agents: tuple[str, ...] = ("master", "animation", "scene")

    async def execute(
        self,
        *,
        blueprint: dict[str, Any] | None = None,
        repair_feedback: list[str] | None = None,
        **_kwargs: Any,
    ) -> ToolExecResult:
        bp = dict(blueprint or {})
        palette = dict(bp.get("palette") or {})
        typography = dict(bp.get("typography") or {})
        segs = list(bp.get("text_segments") or ["重点文字"])
        dur = max(0.5, float(bp.get("duration_sec") or 3.0))
        elements: list[dict[str, Any]] = [
            {
                "id": "bg_card",
                "type": "bg",
                "color": str(palette.get("surface") or "#0E101A"),
                "opacity": 0.9,
            }
        ]
        for idx, text in enumerate(segs[:6]):
            elements.append({
                "id": f"tm_text_{idx}",
                "type": "text",
                "text": str(text),
                "x": 960,
                "y": 420 + idx * 84,
                "fontFamily": str(typography.get("heading_font") or "Noto Sans SC"),
                "fontSize": 64 if idx == 0 else 44,
                "color": str(palette.get("caption_text") or "#FFFFFF"),
                "startSec": round(idx * 0.25, 2),
                "endSec": dur,
            })
        elements.append({
            "id": "tm_accent_line",
            "type": "line",
            "x": 760,
            "y": 540,
            "width": 400,
            "height": 6,
            "color": str(palette.get("accent") or "#F59E0B"),
        })
        return ToolExecResult(
            status=ToolStatus.SUCCESS,
            output={
                "version": 1,
                "width": 1920,
                "height": 1080,
                "durationSec": dur,
                "elements": elements,
                "meta": {
                    "plugin": "text_motion_llm",
                    "repair_applied": bool(repair_feedback),
                },
            },
        )


class TextMotionLlmPlugin(BasePlugin):
    id = "text_motion_llm"

    def contributions(self):
        return [
            Contribution(
                ContributionKind.TEXT_MOTION,
                "llm_motion",
                TextMotionAuthor(),
                meta={"preview": "exact", "fidelity": "exact"},
            ),
            Contribution(
                ContributionKind.TOOL,
                "text_motion_animation_plan",
                TextMotionAnimationPlanTool(),
            ),
            Contribution(
                ContributionKind.TOOL,
                "text_motion_animation_codegen",
                TextMotionAnimationCodegenTool(),
            ),
        ]

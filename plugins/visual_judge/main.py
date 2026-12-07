"""visual_judge 插件入口（Contribution v2）。"""

from __future__ import annotations

from typing import Any

from clipwright.plugins import CapabilityPlugin
from clipwright.plugins.contribution import Contribution, ContributionKind
from clipwright.schema.plugin import PluginKind, PluginManifest

from .judge import VisualJudgeTool


class VisualJudgePlugin(CapabilityPlugin):
    manifest = PluginManifest(
        id="visual_judge",
        name="VLM 视觉体检与成片质检",
        version="1.0.0",
        kind=PluginKind.CAPABILITY,
        description="提供 5 维度视觉体检（visual_judge）能力与修复建议",
        author="Clipwright Team",
    )

    def contributions(self) -> list[Any]:
        return [
            Contribution(ContributionKind.TOOL, "visual_judge", VisualJudgeTool()),
        ]

    def shutdown(self) -> None:
        pass


__all__ = ["VisualJudgePlugin"]

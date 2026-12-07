"""subtitle_align 插件入口（Contribution v2）。"""

from __future__ import annotations

from typing import Any

from clipwright.plugins import CapabilityPlugin
from clipwright.plugins.contribution import Contribution, ContributionKind
from clipwright.schema.plugin import PluginKind, PluginManifest

from .align import SubtitleAlignTool, SubtitleProofreadTool


class SubtitleAlignPlugin(CapabilityPlugin):
    manifest = PluginManifest(
        id="subtitle_align",
        name="字幕原稿纠错与声学强对轴",
        version="1.0.0",
        kind=PluginKind.CAPABILITY,
        description="提供原稿差异纠错（subtitle_proofread）与词级声学强对轴（subtitle_align）",
        author="Clipwright Team",
    )

    def contributions(self) -> list[Any]:
        return [
            Contribution(ContributionKind.TOOL, "subtitle_proofread", SubtitleProofreadTool()),
            Contribution(ContributionKind.TOOL, "subtitle_align", SubtitleAlignTool()),
        ]

    def shutdown(self) -> None:
        pass


__all__ = ["SubtitleAlignPlugin"]

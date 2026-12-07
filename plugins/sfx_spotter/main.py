"""sfx_spotter 插件入口（Contribution v2）。"""

from __future__ import annotations

from typing import Any

from clipwright.plugins import CapabilityPlugin
from clipwright.plugins.contribution import Contribution, ContributionKind
from clipwright.schema.plugin import PluginKind, PluginManifest

from .spotter import SfxSpotterTool


class SfxSpotterPlugin(CapabilityPlugin):
    manifest = PluginManifest(
        id="sfx_spotter",
        name="转场与节拍音效智能点位识别",
        version="1.0.0",
        kind=PluginKind.CAPABILITY,
        description="提供音效语义打点（sfx_spotter）能力，自动识别章节转场与标题弹出点",
        author="Clipwright Team",
    )

    def contributions(self) -> list[Any]:
        return [
            Contribution(ContributionKind.TOOL, "sfx_spotter", SfxSpotterTool()),
        ]

    def shutdown(self) -> None:
        pass


__all__ = ["SfxSpotterPlugin"]

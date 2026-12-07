"""media_router 插件入口（Contribution v2）。"""

from __future__ import annotations

from typing import Any

from clipwright.plugins import CapabilityPlugin
from clipwright.plugins.contribution import Contribution, ContributionKind
from clipwright.schema.plugin import PluginKind, PluginManifest

from .router_tool import MediaVisionRouteTool


class MediaRouterPlugin(CapabilityPlugin):
    manifest = PluginManifest(
        id="media_router",
        name="多图识图归幕路由",
        version="1.0.0",
        kind=PluginKind.CAPABILITY,
        description="识别用户批量上传素材并路由到对应幕，供主 Agent 并行 send_message 增量重录",
        author="Clipwright Team",
    )

    def contributions(self) -> list[Any]:
        return [
            Contribution(ContributionKind.TOOL, "media_vision_route", MediaVisionRouteTool()),
        ]

    def shutdown(self) -> None:
        pass


__all__ = ["MediaRouterPlugin"]

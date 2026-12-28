"""subject_provider_vlm 插件入口（M4 B4.5）。

贡献 ``ContributionKind.SUBJECT_DETECTOR_PROVIDER``（id='vlm_vision'）。
模块导入与插件加载均无注册表副作用：Provider 仅在 ``PluginLoader.load`` 经
``ContributionRegistry`` 声明授权并转调 ``SubjectDetectorRegistry`` 后生效；
卸载/禁用时按 owner 注销。
"""
from __future__ import annotations

from typing import Any

from clipwright.plugins import CapabilityPlugin
from clipwright.plugins.contribution import Contribution, ContributionKind
from clipwright.schema.plugin import PluginKind, PluginManifest

from .provider import VLM_CONFIG_SCHEMA, VlmSubjectDetectorProvider


class SubjectProviderVlmPlugin(CapabilityPlugin):
    """VLM 多模态主体检测 Provider 插件。"""

    manifest = PluginManifest(
        id="subject_provider_vlm",
        name="VLM 多模态主体检测 Provider",
        version="1.0.0",
        kind=PluginKind.CAPABILITY,
        description="Contact Sheet + vision 角色单次结构化主体观测",
        author="Clipwright Team",
    )

    def __init__(self) -> None:
        super().__init__()
        self._provider: VlmSubjectDetectorProvider | None = None

    def setup(self) -> None:
        cfg = getattr(self, "config", None)
        self._provider = VlmSubjectDetectorProvider(cfg if isinstance(cfg, dict) else None)

    def _ensure_provider(self) -> VlmSubjectDetectorProvider:
        if self._provider is None:
            self.setup()
        assert self._provider is not None
        return self._provider

    def contributions(self) -> list[Any]:
        provider = self._ensure_provider()
        return [
            Contribution(
                ContributionKind.SUBJECT_DETECTOR_PROVIDER,
                "vlm_vision",
                provider,
                meta={
                    "name": provider.display_name,
                    "local": False,
                    "is_local": False,
                    "priority": provider.priority,
                    "config_schema": dict(VLM_CONFIG_SCHEMA),
                },
            )
        ]

    def shutdown(self) -> None:
        self._provider = None


__all__ = [
    "VLM_CONFIG_SCHEMA",
    "SubjectProviderVlmPlugin",
    "VlmSubjectDetectorProvider",
]

"""subject_provider_vlm 插件入口（M4 B4.5）。

贡献 ``ContributionKind.SUBJECT_DETECTOR_PROVIDER``（id='vlm_vision'）；模块导入时
幂等注册默认实例，供核心检测工具在本地 CV 不可用/失败时回落使用。
"""
from __future__ import annotations

import threading
from typing import Any

from clipwright.plugins import CapabilityPlugin
from clipwright.plugins.contribution import Contribution, ContributionKind
from clipwright.providers.subject_base import SubjectDetectorRegistry
from clipwright.schema.plugin import PluginKind, PluginManifest

from .provider import VLM_CONFIG_SCHEMA, VlmSubjectDetectorProvider

_default_lock = threading.Lock()
_DEFAULT_PROVIDER: VlmSubjectDetectorProvider | None = None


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


def register_default_provider(owner: str = "subject_provider_vlm") -> VlmSubjectDetectorProvider:
    """创建并幂等注册默认 vlm_vision Provider 实例。"""
    global _DEFAULT_PROVIDER
    with _default_lock:
        if _DEFAULT_PROVIDER is None:
            _DEFAULT_PROVIDER = VlmSubjectDetectorProvider()
        provider = _DEFAULT_PROVIDER
    SubjectDetectorRegistry.register(provider, owner=owner)
    return provider


register_default_provider()


__all__ = [
    "VLM_CONFIG_SCHEMA",
    "SubjectProviderVlmPlugin",
    "VlmSubjectDetectorProvider",
    "register_default_provider",
]

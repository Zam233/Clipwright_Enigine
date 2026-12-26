"""subject_provider_cv 插件入口（M4 B4.4）。

贡献 ``ContributionKind.SUBJECT_DETECTOR_PROVIDER``（id='cv_local'）；模块导入时
幂等注册默认实例，支持不经 ``PluginLoader`` 直接调用核心检测工具的场景。
"""
from __future__ import annotations

import threading
from typing import Any

from clipwright.plugins import CapabilityPlugin
from clipwright.plugins.contribution import Contribution, ContributionKind
from clipwright.providers.subject_base import SubjectDetectorRegistry
from clipwright.schema.plugin import PluginKind, PluginManifest

from .provider import CV_CONFIG_SCHEMA, CvSubjectDetectorProvider

_default_lock = threading.Lock()
_DEFAULT_PROVIDER: CvSubjectDetectorProvider | None = None


class SubjectProviderCvPlugin(CapabilityPlugin):
    """OpenCV / MediaPipe 本地主体检测 Provider 插件。"""

    manifest = PluginManifest(
        id="subject_provider_cv",
        name="OpenCV / MediaPipe 本地主体检测 Provider",
        version="1.0.0",
        kind=PluginKind.CAPABILITY,
        description="毫秒级离线主体检测 Provider，懒加载 MediaPipe 或 OpenCV",
        author="Clipwright Team",
    )

    def __init__(self) -> None:
        super().__init__()
        self._provider: CvSubjectDetectorProvider | None = None

    def setup(self) -> None:
        cfg = getattr(self, "config", None)
        self._provider = CvSubjectDetectorProvider(cfg if isinstance(cfg, dict) else None)

    def _ensure_provider(self) -> CvSubjectDetectorProvider:
        if self._provider is None:
            self.setup()
        assert self._provider is not None
        return self._provider

    def contributions(self) -> list[Any]:
        provider = self._ensure_provider()
        return [
            Contribution(
                ContributionKind.SUBJECT_DETECTOR_PROVIDER,
                "cv_local",
                provider,
                meta={
                    "name": provider.display_name,
                    "local": True,
                    "is_local": True,
                    "priority": provider.priority,
                    "config_schema": dict(CV_CONFIG_SCHEMA),
                },
            )
        ]

    def shutdown(self) -> None:
        self._provider = None


def register_default_provider(owner: str = "subject_provider_cv") -> CvSubjectDetectorProvider:
    """创建并幂等注册默认 cv_local Provider 实例。"""
    global _DEFAULT_PROVIDER
    with _default_lock:
        if _DEFAULT_PROVIDER is None:
            _DEFAULT_PROVIDER = CvSubjectDetectorProvider()
        provider = _DEFAULT_PROVIDER
    SubjectDetectorRegistry.register(provider, owner=owner)
    return provider


# 模块导入即注册默认 Provider，使工具/注册表测试无需显式调用 PluginLoader
register_default_provider()


__all__ = [
    "CV_CONFIG_SCHEMA",
    "CvSubjectDetectorProvider",
    "SubjectProviderCvPlugin",
    "register_default_provider",
]

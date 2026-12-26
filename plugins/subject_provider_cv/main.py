"""subject_provider_cv 插件入口（M4 B4.4）。

贡献 ``ContributionKind.SUBJECT_DETECTOR_PROVIDER``（id='cv_local'）。
模块导入与插件加载均无注册表副作用：Provider 仅在 ``PluginLoader.load`` 经
``ContributionRegistry`` 声明授权并转调 ``SubjectDetectorRegistry`` 后生效；
卸载/禁用时按 owner 注销。
"""
from __future__ import annotations

from typing import Any

from clipwright.plugins import CapabilityPlugin
from clipwright.plugins.contribution import Contribution, ContributionKind
from clipwright.schema.plugin import PluginKind, PluginManifest

from .provider import CV_CONFIG_SCHEMA, CvSubjectDetectorProvider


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


__all__ = [
    "CV_CONFIG_SCHEMA",
    "CvSubjectDetectorProvider",
    "SubjectProviderCvPlugin",
]

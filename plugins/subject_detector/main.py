"""subject_detector 核心插件入口（M4 B4.3）。

贡献只读语义能力工具 ``frame_subject_detect``；模块导入与插件加载均**无副作用**
（不导入 Provider 插件、不改 sys.path、不自动注册 Provider）。Provider 统一经
``PluginLoader.load`` → ``ContributionRegistry`` 声明授权 → ``contribution_dispatch``
→ ``SubjectDetectorRegistry`` 注册，禁用/卸载插件时按 owner 注销。
"""
from __future__ import annotations

from typing import Any

from clipwright.plugins import CapabilityPlugin
from clipwright.plugins.contribution import Contribution, ContributionKind
from clipwright.schema.plugin import PluginKind, PluginManifest

from .detector import FrameSubjectDetectTool

SubjectDetectTool = FrameSubjectDetectTool


class SubjectDetectorPlugin(CapabilityPlugin):
    """主体检测核心插件（只声明工具贡献，不内嵌/不自动激活具体检测 Provider）。"""

    manifest = PluginManifest(
        id="subject_detector",
        name="主体检测核心插件（frame_subject_detect）",
        version="1.0.0",
        kind=PluginKind.CAPABILITY,
        description=(
            "自适应抽帧、切镜检测、跨帧中值平滑与安全区反算；经 SubjectDetectorRegistry "
            "调度 CV/VLM Provider 插件"
        ),
        author="Clipwright Team",
    )

    def __init__(self) -> None:
        super().__init__()
        self._tool: FrameSubjectDetectTool | None = None

    def _ensure_tool(self) -> FrameSubjectDetectTool:
        if self._tool is None:
            self._tool = FrameSubjectDetectTool()
            cfg = getattr(self, "config", None)
            if isinstance(cfg, dict) and cfg:
                self._tool.config = dict(cfg)
        return self._tool

    def setup(self) -> None:
        self._ensure_tool()

    def contributions(self) -> list[Any]:
        return [
            Contribution(
                ContributionKind.TOOL,
                "frame_subject_detect",
                self._ensure_tool(),
                meta={"capability": "frame_subject_detect", "permission_tier": "read"},
            )
        ]

    def shutdown(self) -> None:
        self._tool = None


def register_default_tool() -> FrameSubjectDetectTool:
    """返回可直接执行的工具实例（纯构造，不产生任何注册表副作用）。"""
    return FrameSubjectDetectTool()


__all__ = [
    "FrameSubjectDetectTool",
    "SubjectDetectTool",
    "SubjectDetectorPlugin",
    "register_default_tool",
]

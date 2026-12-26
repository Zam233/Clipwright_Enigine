"""subject_detector 核心插件入口（M4 B4.3）。

贡献只读语义能力工具 ``frame_subject_detect``；导入时幂等引导内置 Provider
（``subject_provider_cv`` / ``subject_provider_vlm``）进入 ``SubjectDetectorRegistry``，
使直接实例化 ``FrameSubjectDetectTool`` 与经 ``PluginLoader`` 加载两种路径行为一致。
"""
from __future__ import annotations

import importlib
import sys
from pathlib import Path
from typing import Any

from clipwright.plugins import CapabilityPlugin
from clipwright.plugins.contribution import Contribution, ContributionKind
from clipwright.schema.plugin import PluginKind, PluginManifest

from .detector import FrameSubjectDetectTool

SubjectDetectTool = FrameSubjectDetectTool


class SubjectDetectorPlugin(CapabilityPlugin):
    """主体检测核心插件（只声明贡献，不内嵌具体检测算法）。"""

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
    """返回可直接执行的工具实例（供无需加载插件的单元/集成路径使用）。"""
    return FrameSubjectDetectTool()


def _bootstrap_builtin_providers() -> None:
    """导入内置主体检测 Provider 并幂等注册到 SubjectDetectorRegistry。"""
    plugin_root = str(Path(__file__).resolve().parent.parent)
    added = False
    if plugin_root not in sys.path:
        sys.path.append(plugin_root)
        added = True
    try:
        for candidates in (
            ("plugins.subject_provider_cv.main", "subject_provider_cv.main"),
            ("plugins.subject_provider_vlm.main", "subject_provider_vlm.main"),
        ):
            mod = None
            for mod_name in candidates:
                try:
                    mod = importlib.import_module(mod_name)
                    break
                except Exception:  # noqa: BLE001 — 单个 Provider 插件缺失不阻断核心工具
                    continue
            if mod is None:
                continue
            register_fn = getattr(mod, "register_default_provider", None)
            if callable(register_fn):
                try:
                    register_fn()
                except Exception:  # noqa: BLE001
                    pass
    finally:
        if added:
            try:
                sys.path.remove(plugin_root)
            except ValueError:
                pass


_bootstrap_builtin_providers()


__all__ = [
    "FrameSubjectDetectTool",
    "SubjectDetectTool",
    "SubjectDetectorPlugin",
    "register_default_tool",
]

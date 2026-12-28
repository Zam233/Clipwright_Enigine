"""clipwright 测试包的共享隔离。

背景（2026-09-13 排查到）：Provider 源存储默认落在 `anchor("provider_sources.json")`，
即仓库根目录的真实数据文件。若开发机上跑过应用（或某个用例触发了
`ensure_migrated()`），该文件会带着 main/flash/vision 的角色绑定存在——于是
`LLMService._build_client()` 会被绑定覆盖，导致「设置 settings.llm_provider 后断言
provider 类型」这类单测出现环境相关的失败。

这里做**全包级隔离**：每个用例的 Provider 源存储都重定向到临时目录，用例结束复位，
保证单测永不读写真实数据文件。
"""
from __future__ import annotations

from pathlib import Path

import pytest


@pytest.fixture(autouse=True)
def _isolate_provider_sources(tmp_path):
    from clipwright.services import provider_sources as ps

    ps.reset_for_tests(tmp_path / "provider_sources.json")
    yield
    ps.reset_for_tests(None)


@pytest.fixture(autouse=True)
def _load_subject_detector_providers(tmp_path):
    """测试期显式经真实 PluginLoader 装载主体检测 Provider 插件。

    生产代码无插件 import 期注册副作用；但 E2E/集成用例会直接实例化
    ``FrameSubjectDetectTool``，因此仅测试期经
    ``PluginLoader.load`` → ``ContributionRegistry`` 声明授权 →
    ``contribution_dispatch`` → ``SubjectDetectorRegistry`` 注册内置 Provider，
    并在用例结束后完整停用/回收（含 E2E ``registry_snapshot`` 清理后的兜底）。
    """
    from clipwright.plugins import provider_decl
    from clipwright.plugins.contribution import ContributionRegistry
    from clipwright.plugins.loader import PluginLoader
    from clipwright.providers.subject_base import SubjectDetectorRegistry

    plugin_dir = Path(__file__).resolve().parents[2] / "plugins"
    plugin_ids = ("subject_provider_cv", "subject_provider_vlm")
    subject_snapshot = SubjectDetectorRegistry.snapshot()
    loader = PluginLoader(
        plugin_dir=plugin_dir,
        data_dir=tmp_path / "PluginData_subject_providers",
    )
    loaded: list[str] = []
    try:
        for pid in plugin_ids:
            if loader.load(pid) is not None:
                loaded.append(pid)
        yield
    finally:
        for pid in reversed(loaded):
            try:
                loader.unload(pid)
            except Exception:  # noqa: BLE001 — teardown 必须继续清理其余项
                pass
            try:
                ContributionRegistry.clear_declared(pid)
            except Exception:  # noqa: BLE001
                pass
            try:
                provider_decl.forget_plugin(pid)
            except Exception:  # noqa: BLE001
                pass
        for pid in plugin_ids:
            try:
                SubjectDetectorRegistry.unregister_owner(pid)
            except Exception:  # noqa: BLE001
                pass
        SubjectDetectorRegistry.restore(subject_snapshot)


@pytest.fixture(scope="session", autouse=True)
def _register_text_motion_core():
    """测试进程不启动 PluginLoader，显式注册 bundled core provider。"""
    from plugins.text_motion_core.main import TextMotionCorePlugin
    from clipwright.animation.text_engine import TextMotionRegistry

    for c in TextMotionCorePlugin().contributions():
        TextMotionRegistry.register(c.object, plugin_id="__test__")
    yield
    TextMotionRegistry.unregister_plugin("__test__")

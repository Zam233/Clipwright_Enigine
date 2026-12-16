"""S6：speech_edit_builtin 插件经真实 PluginLoader 发现/加载/注册验证（#13）。"""

from __future__ import annotations

from pathlib import Path

from clipwright.plugins.loader import PluginLoader
from clipwright.tool.capabilities import resolve
from clipwright.tool.registry import ToolRegistry


def test_speech_edit_builtin_discovered_and_loaded_by_real_loader(tmp_path) -> None:
    plugins_dir = Path(__file__).resolve().parents[1] / "plugins"
    loader = PluginLoader(plugins_dir, tmp_path / "PluginData")
    discovered = loader.discover()
    assert "speech_edit_builtin" in discovered

    try:
        plugin = loader.load("speech_edit_builtin")
        assert plugin is not None
        assert getattr(plugin, "manifest", None) is not None
        assert plugin.manifest.id == "speech_edit_builtin"
        tool = ToolRegistry.get("speech_edit_apply")
        assert tool is not None
        assert tool.capability == "speech_edit_apply"
        assert tool.permission_tier == "write_local"
        resolved = resolve("speech_edit_apply")
        assert resolved is not None and resolved.name == "speech_edit_apply"
    finally:
        ToolRegistry.unregister_by_plugin("speech_edit_builtin")
        ToolRegistry.unregister("speech_edit_apply")

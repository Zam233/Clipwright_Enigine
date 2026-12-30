"""Clipwright Engine 极薄 CLI 引导壳（M0-05 · CLI-01）。

职责严格收口在 Engine 层：
- 仅负责按 `plugin.yaml` 发现声明了 `cli_extension` 贡献且处于启用状态的插件，
  通过统一 `PluginLoader` / `CliExtensionRegistry` 加载并路由 `argv`；
- 严禁在本文件硬编码任何具体插件名或业务子命令（如 project / agent / render 等）；
- 若无已启用的 CLI 扩展插件，输出结构化错误并以退出码 5 退出。
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import Sequence

import yaml

from clipwright.plugins.cli_registry import CliExtensionRegistry


def _candidate_plugin_dirs() -> list[Path]:
    dirs: list[Path] = []
    env_dir = str(os.environ.get("CLIPWRIGHT_PLUGINS_DIR") or "").strip()
    if env_dir:
        p = Path(env_dir).expanduser().resolve()
        if p.is_dir():
            dirs.append(p)
    repo_plugins = Path(__file__).resolve().parents[1] / "plugins"
    if repo_plugins.is_dir() and repo_plugins not in dirs:
        dirs.append(repo_plugins)
    return dirs


def _declares_cli_extension(manifest_path: Path) -> str | None:
    """只读扫描 plugin.yaml，识别声明了 `kind: cli_extension` 的插件 id。"""
    try:
        data = yaml.safe_load(manifest_path.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001 — 单个坏清单不阻断其他插件
        return None
    if not isinstance(data, dict):
        return None
    pid = str(data.get("id") or "").strip()
    if not pid:
        return None
    contribs = data.get("contributions")
    if not isinstance(contribs, list):
        return None
    for item in contribs:
        if isinstance(item, dict) and str(item.get("kind") or "").strip() == "cli_extension":
            return pid
    return None


def _bootstrap_cli_extensions() -> None:
    """仅加载声明了 cli_extension 且已启用的插件，保证 CLI 冷启动轻量快速。"""
    if CliExtensionRegistry.primary() is not None:
        return

    from clipwright.plugins.loader import PluginLoader

    for pdir in _candidate_plugin_dirs():
        cli_pids: list[str] = []
        for child in sorted(pdir.iterdir()):
            if not child.is_dir():
                continue
            mf = child / "plugin.yaml"
            if not mf.is_file():
                continue
            pid = _declares_cli_extension(mf)
            if pid:
                cli_pids.append(pid)
        if not cli_pids:
            continue
        loader = PluginLoader(plugins_dir=str(pdir))
        for pid in cli_pids:
            if not loader.is_enabled(pid):
                continue
            try:
                loader.load(pid)
            except Exception:  # noqa: BLE001 — 加载失败留给错误通道与主循环兜底
                continue


def _emit_unavailable(argv: Sequence[str]) -> int:
    msg = "未找到已启用的 CLI 扩展插件（请在插件管理中启用 CLI 扩展插件）"
    if "--json" in argv:
        print(json.dumps({
            "ok": False,
            "error": {
                "code": "cli_extension_unavailable",
                "message": msg,
            },
        }, ensure_ascii=False))
    else:
        print(f"错误: {msg}", file=sys.stderr)
    return 5


def main(argv: Sequence[str] | None = None) -> int:
    """CLI 统一入口（对应 `clipwright-cli` / `cw` / `python -m clipwright.cli`）。"""
    args = list(sys.argv[1:] if argv is None else argv)
    _bootstrap_cli_extensions()
    ext = CliExtensionRegistry.primary()
    if ext is None:
        return _emit_unavailable(args)
    return int(ext.dispatch(args))


if __name__ == "__main__":
    raise SystemExit(main())

"""CLI 扩展插件注册表（M0-02）。

Engine 层只持有「发现、校验、按 owner 回收」的轻量注册表，不写死任何具体 CLI
子命令或业务实现；所有业务命令由插件层通过 `ContributionKind.CLI_EXTENSION` 注册。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable, Optional


@dataclass(frozen=True)
class CliExtensionRecord:
    """单个已注册 CLI 扩展的不可变登记项。"""

    extension_id: str
    owner: str
    extension: Any
    priority: int = 100
    description: str = ""

    @property
    def dispatch(self) -> Callable[[list[str]], int]:
        return getattr(self.extension, "dispatch")

    def list_commands(self) -> list[str]:
        fn = getattr(self.extension, "list_commands", None)
        if callable(fn):
            return list(fn() or [])
        return []


def missing_cli_extension_methods(obj: Any) -> list[str]:
    """注册期协议校验：object 必须提供可调用的 dispatch(argv) -> int。"""
    missing: list[str] = []
    if not callable(getattr(obj, "dispatch", None)):
        missing.append("dispatch")
    return missing


class CliExtensionRegistry:
    """全局 CLI 扩展注册表（按 extension_id 与 owner 管理）。"""

    _records: dict[str, CliExtensionRecord] = {}

    @classmethod
    def register(
        cls,
        extension_id: str,
        extension: Any,
        *,
        owner: str,
        priority: int = 100,
        description: str = "",
    ) -> Optional[str]:
        eid = str(extension_id or "").strip()
        if not eid:
            return "cli_extension 的 id 不能为空"
        missing = missing_cli_extension_methods(extension)
        if missing:
            return f"cli_extension:{eid} 不符合协议，缺少方法: {', '.join(missing)}"
        cls._records[eid] = CliExtensionRecord(
            extension_id=eid,
            owner=str(owner or ""),
            extension=extension,
            priority=int(priority or 100),
            description=str(description or ""),
        )
        return None

    @classmethod
    def unregister_plugin(cls, owner: str) -> list[str]:
        removed = [eid for eid, rec in cls._records.items() if rec.owner == owner]
        for eid in removed:
            cls._records.pop(eid, None)
        return removed

    @classmethod
    def get(cls, extension_id: str) -> Optional[CliExtensionRecord]:
        return cls._records.get(extension_id)

    @classmethod
    def list(cls) -> list[CliExtensionRecord]:
        return sorted(cls._records.values(), key=lambda r: (r.priority, r.extension_id))

    @classmethod
    def primary(cls) -> Optional[CliExtensionRecord]:
        items = cls.list()
        return items[0] if items else None

    @classmethod
    def clear(cls) -> None:
        cls._records.clear()


__all__ = [
    "CliExtensionRecord",
    "CliExtensionRegistry",
    "missing_cli_extension_methods",
]

"""MaterialRegistry — 全局素材源注册表。

管理所有注册的 MaterialSource，提供统一的 search 入口。
"""

from __future__ import annotations

import asyncio
from typing import Optional

from clipwright.config import logger
from clipwright.material.base import MaterialSource
from clipwright.schema.material import MaterialAsset, MaterialSearchResult


class MaterialRegistry:
    """全局素材源注册表。"""

    _instance: MaterialRegistry | None = None
    _sources: dict[str, MaterialSource] = {}

    def __new__(cls) -> MaterialRegistry:
        if cls._instance is None:
            cls._instance = super().__new__(cls)
        return cls._instance

    @classmethod
    def register(cls, source: MaterialSource, plugin_id: str = "") -> None:
        """注册一个素材源。"""
        if not source.source_id:
            raise ValueError(f"MaterialSource must have a non-empty source_id: {type(source).__name__}")
        source._plugin_id = plugin_id  # type: ignore[attr-defined]
        cls._sources[source.source_id] = source

    @classmethod
    def get(cls, source_id: str) -> Optional[MaterialSource]:
        return cls._sources.get(source_id)

    @classmethod
    def unregister(cls, source_id: str) -> None:
        """批7：按 id 注销素材源（插件 disable 时清理注册物）。"""
        cls._sources.pop(source_id, None)

    @classmethod
    def list(cls) -> list[dict[str, str]]:
        return [
            {"id": s.source_id, "name": s.source_name}
            for s in cls._sources.values()
        ]

    @classmethod
    def is_local_source(cls, source: MaterialSource) -> bool:
        """判断素材源是否属于纯本地源（仅本地处理模式下唯一允许调用的源）。"""
        if getattr(source, "is_local", False):
            return True
        sid = str(getattr(source, "source_id", "") or "").lower()
        return sid.startswith(("local", "workspace_"))

    @classmethod
    async def search_detailed(
        cls,
        query: str,
        top_k_per_source: int = 10,
        source_ids: Optional[list[str]] = None,
        media_type: str = "",
        *,
        local_only: bool = False,
        per_source_timeout: float = 60.0,
    ) -> tuple[list[MaterialSearchResult], list[dict[str, str]]]:
        """并发跨源搜索，返回 ``(results, failures)``。

        - ``source_ids is None`` → 未收窄，查全部已注册源；
        - ``source_ids == []`` → 显式空允许集，立即返回空（不回落到全源）；
        - ``local_only=True`` → 仅调用本地源，跳过一切远端源。
        """
        if source_ids is not None:
            if len(source_ids) == 0:
                return [], []
            wanted = set(source_ids)
            sources = [s for sid, s in cls._sources.items() if sid in wanted]
        else:
            sources = list(cls._sources.values())

        if local_only:
            sources = [s for s in sources if cls.is_local_source(s)]
        if not sources:
            return [], []

        async def _query_one(src: MaterialSource) -> tuple[list[MaterialSearchResult], dict[str, str] | None]:
            try:
                results = await asyncio.wait_for(
                    src.search(
                        query,
                        top_k=top_k_per_source,
                        media_type=(media_type or "all"),
                    ),
                    timeout=per_source_timeout,
                )
                rows = [
                    MaterialSearchResult(
                        asset=asset,
                        score=score,
                        source_name=src.source_name,
                    )
                    for asset, score in (results or [])
                ]
                return rows, None
            except asyncio.TimeoutError:
                logger.warning(
                    "素材源 %s 搜索超时 (>%ss, skipped)",
                    src.source_id, per_source_timeout,
                )
                return [], {"source_id": src.source_id, "reason": "timeout"}
            except Exception as e:  # noqa: BLE001
                logger.warning("素材源 %s 搜索失败 (skipped): %s", src.source_id, e)
                return [], {"source_id": src.source_id, "reason": f"{type(e).__name__}: {str(e)[:120]}"}

        gathered = await asyncio.gather(*(_query_one(src) for src in sources))
        all_results: list[MaterialSearchResult] = []
        failures: list[dict[str, str]] = []
        for rows, fail in gathered:
            all_results.extend(rows)
            if fail is not None:
                failures.append(fail)

        # 按分数降序 + 稳定次级键排序，避免受来源返回顺序影响
        all_results.sort(
            key=lambda r: (
                -float(r.score or 0.0),
                str(r.source_name or ""),
                str(getattr(r.asset, "id", "") or ""),
            )
        )
        return all_results, failures

    @classmethod
    async def search(
        cls,
        query: str,
        top_k_per_source: int = 10,
        source_ids: Optional[list[str]] = None,
        media_type: str = "",
        *,
        local_only: bool = False,
        per_source_timeout: float = 60.0,
    ) -> list[MaterialSearchResult]:
        """跨所有（或指定）素材源进行搜索。"""
        results, _ = await cls.search_detailed(
            query=query,
            top_k_per_source=top_k_per_source,
            source_ids=source_ids,
            media_type=media_type,
            local_only=local_only,
            per_source_timeout=per_source_timeout,
        )
        return results

    @classmethod
    async def get_asset(cls, source_id: str, asset_id: str) -> MaterialAsset | None:
        """从指定源获取单个素材。"""
        src = cls._sources.get(source_id)
        if src is None:
            return None
        return await src.get_asset(asset_id)

    @classmethod
    def list_by_plugin(cls, plugin_id: str) -> list[str]:
        """列出指定插件注册的所有素材源 ID。"""
        return [
            s.source_id for s in cls._sources.values()
            if getattr(s, "_plugin_id", "") == plugin_id
        ]

    @classmethod
    def clear(cls) -> None:
        cls._sources.clear()

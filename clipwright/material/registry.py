"""MaterialRegistry — 全局素材源注册表。

管理所有注册的 MaterialSource，提供统一的 search 入口。
"""

from __future__ import annotations

import asyncio
import inspect
from typing import Any, Optional

from clipwright.config import logger
from clipwright.material.base import MaterialSource
from clipwright.schema.material import MaterialAsset, MaterialSearchResult
from clipwright.services import web_rate_limit


def _accepts_extra_kwargs(fn: Any) -> bool:
    try:
        sig = inspect.signature(fn)
        return any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values())
    except (TypeError, ValueError):
        return False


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
    def list_capabilities(cls) -> list[dict[str, Any]]:
        """列出全部已注册源的结构化能力声明（WEB-01）。"""
        rows: list[dict[str, Any]] = []
        for s in cls._sources.values():
            caps = getattr(s, "capabilities", None)
            caps_dict = caps.to_dict() if hasattr(caps, "to_dict") else {
                "is_local": cls.is_local_source(s),
            }
            rows.append({
                "id": s.source_id,
                "name": s.source_name,
                **caps_dict,
            })
        return rows

    @classmethod
    def is_local_source(cls, source: MaterialSource) -> bool:
        """判断素材源是否属于纯本地源（仅本地处理模式下唯一允许调用的源）。"""
        caps = getattr(source, "source_capabilities", None)
        if caps is not None and hasattr(caps, "is_local"):
            return bool(caps.is_local)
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
        orientation: str = "",
        min_duration_sec: Optional[float] = None,
        max_duration_sec: Optional[float] = None,
        page: int = 1,
    ) -> tuple[list[MaterialSearchResult], list[dict[str, str]]]:
        """并发跨源搜索，返回 ``(results, failures)``。

        - ``source_ids is None`` → 未收窄，查全部已注册源；
        - ``source_ids == []`` → 显式空允许集，立即返回空（不回落到全源）；
        - ``local_only=True`` → 仅调用本地源，跳过一切远端源；
        - 远端源触发熔断冷却时直接跳过并在 ``failures`` 中记 ``circuit_open``。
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

        extra_filters: dict[str, Any] = {}
        if orientation:
            extra_filters["orientation"] = str(orientation).strip().lower()
        if min_duration_sec is not None and float(min_duration_sec) > 0:
            extra_filters["min_duration_sec"] = float(min_duration_sec)
        if max_duration_sec is not None and float(max_duration_sec) > 0:
            extra_filters["max_duration_sec"] = float(max_duration_sec)
        if int(page or 1) > 1:
            extra_filters["page"] = int(page)

        async def _query_one(src: MaterialSource) -> tuple[list[MaterialSearchResult], dict[str, str] | None]:
            is_local = cls.is_local_source(src)
            if not is_local:
                ok_rate, reason = web_rate_limit.can_query(src.source_id)
                if not ok_rate:
                    logger.info("素材源 %s 处于熔断冷却，已跳过: %s", src.source_id, reason)
                    return [], {"source_id": src.source_id, "reason": reason}

            call_kwargs: dict[str, Any] = {
                "top_k": top_k_per_source,
                "media_type": (media_type or "all"),
            }
            if extra_filters and _accepts_extra_kwargs(src.search):
                call_kwargs.update(extra_filters)

            try:
                results = await asyncio.wait_for(
                    src.search(query, **call_kwargs),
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
                if not is_local:
                    web_rate_limit.record_failure(src.source_id, reason="timeout")
                logger.warning(
                    "素材源 %s 搜索超时 (>%ss, skipped)",
                    src.source_id, per_source_timeout,
                )
                return [], {"source_id": src.source_id, "reason": "timeout"}
            except Exception as e:  # noqa: BLE001
                if not is_local:
                    status = getattr(getattr(e, "response", None), "status_code", None)
                    web_rate_limit.record_failure(
                        src.source_id,
                        status_code=status if isinstance(status, int) else None,
                        reason=f"{type(e).__name__}: {str(e)[:80]}",
                    )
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
        orientation: str = "",
        min_duration_sec: Optional[float] = None,
        max_duration_sec: Optional[float] = None,
        page: int = 1,
    ) -> list[MaterialSearchResult]:
        """跨所有（或指定）素材源进行搜索。"""
        results, _ = await cls.search_detailed(
            query=query,
            top_k_per_source=top_k_per_source,
            source_ids=source_ids,
            media_type=media_type,
            local_only=local_only,
            per_source_timeout=per_source_timeout,
            orientation=orientation,
            min_duration_sec=min_duration_sec,
            max_duration_sec=max_duration_sec,
            page=page,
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

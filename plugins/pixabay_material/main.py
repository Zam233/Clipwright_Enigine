"""Pixabay 素材库插件 — 从 Pixabay 免费图库搜索素材。

使用前需要设置环境变量：
    PIXABAY_API_KEY=your_api_key_here

获取 API Key：https://pixabay.com/api/docs/
免费版每日 10,000 次请求。
"""

from __future__ import annotations

import asyncio
import logging
import os
from typing import Any, Optional

import httpx

from clipwright.config import logger
from clipwright.material.base import (
    MaterialSource,
    WebSourceCapabilities,
    close_source_sync,
    infer_orientation,
)
from clipwright.plugins import CapabilityPlugin
from clipwright.plugins.contribution import Contribution, ContributionKind
from clipwright.schema.material import MaterialAsset, MaterialType
from clipwright.schema.plugin import PluginManifest, PluginKind
from clipwright.services import web_rate_limit

log = logging.getLogger("clipwright.plugins.pixabay")

PIXABAY_BASE = "https://pixabay.com/api"
_PIXABAY_ORIENT_MAP = {"landscape": "horizontal", "portrait": "vertical"}


class PixabayMaterialSource(MaterialSource):
    """从 Pixabay API 搜索视频和图片素材。"""

    source_id: str = "pixabay"
    source_name: str = "Pixabay 图库"
    source_capabilities = WebSourceCapabilities(
        is_local=False,
        source_origin="web_stock",
        supports_video=True,
        supports_photo=True,
        supports_orientation=True,
        supports_duration_filter=True,
        supports_pagination=True,
        supports_preview_storyboard=False,
        rate_limit_per_hour=100,
    )

    def __init__(self, api_key: str = "", client: Optional[httpx.AsyncClient] = None) -> None:
        self._api_key = api_key or os.environ.get("PIXABAY_API_KEY", "")
        self._client = client or httpx.AsyncClient(base_url=PIXABAY_BASE, timeout=15)

    async def _get_with_rate_limit(self, path: str, params: dict[str, Any]) -> httpx.Response:
        resp = await self._client.get(path, params=params)
        if resp.status_code == 429:
            web_rate_limit.record_failure(
                self.source_id, status_code=429, headers=resp.headers, reason="pixabay_429",
            )
            ok, _ = web_rate_limit.can_query(self.source_id)
            if not ok:
                resp.raise_for_status()
            await asyncio.sleep(web_rate_limit.parse_retry_after(resp.headers, default_sec=2.0, cap_sec=5.0))
            resp = await self._client.get(path, params=params)
            if resp.status_code == 429:
                web_rate_limit.record_failure(
                    self.source_id, status_code=429, headers=resp.headers, reason="pixabay_429_retry",
                )
        if resp.status_code >= 500:
            web_rate_limit.record_failure(
                self.source_id, status_code=resp.status_code, headers=resp.headers,
            )
        resp.raise_for_status()
        web_rate_limit.record_success(self.source_id, headers=resp.headers)
        return resp

    @staticmethod
    def _rank_score(idx: int, total: int, *, base: float, orient_match: bool) -> float:
        decay = 0.22 * (idx / max(1, total))
        bonus = 0.05 if orient_match else 0.0
        return round(max(0.4, min(0.95, base - decay + bonus)), 4)

    async def search(
        self, query: str, top_k: int = 10, media_type: str = "all", **kwargs: Any,
    ) -> list[tuple[MaterialAsset, float]]:
        if not self._api_key:
            return []
        media_type = (str(media_type or "").strip().lower()) or "all"
        orientation = str(kwargs.get("orientation") or "").strip().lower()
        page = max(1, int(kwargs.get("page") or 1))
        min_dur = kwargs.get("min_duration_sec")
        max_dur = kwargs.get("max_duration_sec")

        results: list[tuple[MaterialAsset, float]] = []
        if media_type in ("video", "all"):
            try:
                results.extend(await self._search_videos(
                    query, top_k, orientation=orientation, page=page,
                    min_duration_sec=min_dur, max_duration_sec=max_dur,
                ))
            except Exception:
                log.warning("Pixabay 视频搜索失败（429/网络？）: %s", query, exc_info=True)
        if media_type in ("photo", "all"):
            try:
                results.extend(await self._search_images(
                    query, top_k, orientation=orientation, page=page,
                ))
            except Exception:
                log.warning("Pixabay 图片搜索失败（429/网络？）: %s", query, exc_info=True)
        return results

    async def _search_videos(
        self,
        query: str,
        top_k: int,
        *,
        orientation: str = "",
        page: int = 1,
        min_duration_sec: Optional[float] = None,
        max_duration_sec: Optional[float] = None,
    ) -> list[tuple[MaterialAsset, float]]:
        resp = await self._get_with_rate_limit("/videos/", params={
            "key": self._api_key,
            "q": query,
            "per_page": max(3, min(top_k, 200)),
            "page": page,
        })
        data = resp.json()
        hits = data.get("hits", []) or []
        results: list[tuple[MaterialAsset, float]] = []
        for idx, hit in enumerate(hits):
            dur = float(hit.get("duration", 0) or 0)
            if min_duration_sec is not None and dur > 0 and dur < float(min_duration_sec):
                continue
            if max_duration_sec is not None and dur > 0 and dur > float(max_duration_sec):
                continue

            videos = hit.get("videos", {}) or {}
            best = videos.get("large") or videos.get("medium") or videos.get("small") or videos.get("tiny")
            if not best or not best.get("url"):
                continue
            preview = videos.get("tiny") or videos.get("small") or videos.get("medium") or best
            w = int(best.get("width") or 0)
            h = int(best.get("height") or 0)
            orient = infer_orientation(w, h)
            thumb = (
                best.get("thumbnail")
                or (f"https://i.vimeocdn.com/video/{hit.get('picture_id', '')}_295x166.jpg"
                    if hit.get("picture_id") else "")
            )
            tags = [t.strip() for t in str(hit.get("tags", "")).split(",") if t.strip()]
            asset = MaterialAsset(
                id=f"pixabay_v_{hit['id']}",
                title=hit.get("tags", f"Pixabay Video {hit['id']}"),
                type=MaterialType.VIDEO,
                url=best["url"],
                thumbnail_url=thumb,
                preview_frames=[thumb] if thumb else [],
                preview_video_url=preview.get("url") if isinstance(preview, dict) else None,
                tags=tags,
                duration_sec=dur,
                resolution=f"{w}x{h}",
                width=w or None,
                height=h or None,
                orientation=orient,
                source=self.source_id,
                source_origin="web_stock",
                # 轮 82（版权链）：Pixabay Content License 免费商用
                author=hit.get("user", ""),
                source_url=hit.get("pageURL", ""),
                license="Pixabay Content License",
                license_url="https://pixabay.com/service/license-summary/",
                attribution_required=False,
                metadata={"pixabay_id": hit["id"], "user": hit.get("user", ""), "pageURL": hit.get("pageURL", "")},
            )
            score = self._rank_score(
                idx, len(hits), base=0.84, orient_match=(bool(orientation) and orient == orientation),
            )
            results.append((asset, score))
        return results

    async def _search_images(
        self,
        query: str,
        top_k: int,
        *,
        orientation: str = "",
        page: int = 1,
    ) -> list[tuple[MaterialAsset, float]]:
        params: dict[str, Any] = {
            "key": self._api_key,
            "q": query,
            "per_page": max(3, min(top_k, 200)),
            "page": page,
            "image_type": "photo",
        }
        mapped_orient = _PIXABAY_ORIENT_MAP.get(orientation)
        if mapped_orient:
            params["orientation"] = mapped_orient
        resp = await self._get_with_rate_limit("/", params=params)
        data = resp.json()
        hits = data.get("hits", []) or []
        results: list[tuple[MaterialAsset, float]] = []
        for idx, hit in enumerate(hits):
            w = int(hit.get("imageWidth") or 0)
            h = int(hit.get("imageHeight") or 0)
            orient = infer_orientation(w, h)
            thumb = hit.get("webformatURL", "")
            tags = [t.strip() for t in str(hit.get("tags", "")).split(",") if t.strip()]
            asset = MaterialAsset(
                id=f"pixabay_p_{hit['id']}",
                title=hit.get("tags", f"Pixabay Image {hit['id']}"),
                type=MaterialType.IMAGE,
                url=hit.get("largeImageURL", ""),
                thumbnail_url=thumb,
                preview_frames=[thumb] if thumb else [],
                tags=tags,
                resolution=f"{w}x{h}",
                width=w or None,
                height=h or None,
                orientation=orient,
                source=self.source_id,
                source_origin="web_stock",
                # 轮 82（版权链）
                author=hit.get("user", ""),
                source_url=hit.get("pageURL", ""),
                license="Pixabay Content License",
                license_url="https://pixabay.com/service/license-summary/",
                attribution_required=False,
                metadata={"pixabay_id": hit["id"], "user": hit.get("user", ""), "pageURL": hit.get("pageURL", "")},
            )
            score = self._rank_score(
                idx, len(hits), base=0.75, orient_match=(bool(orientation) and orient == orientation),
            )
            results.append((asset, score))
        return results

    async def close(self) -> None:
        await self._client.aclose()


class PixabayMaterialPlugin(CapabilityPlugin):
    manifest = PluginManifest(
        id="pixabay_material", name="Pixabay Material Library", version="1.0.0",
        kind=PluginKind.MATERIAL_SOURCE,
        description="Search free stock videos & photos from Pixabay",
        author="Clipwright Team",
    )

    def __init__(self) -> None:
        self._source: Optional[PixabayMaterialSource] = None

    def contributions(self) -> list[Any]:
        """新契约（P1 迁移）：配好 api_key 才贡献素材源。"""
        api_key = (self.config or {}).get("api_key", "") or os.environ.get("PIXABAY_API_KEY", "")
        if not api_key:
            logger.info("[PixabayPlugin] 未配置 api_key（config.yaml 或 PIXABAY_API_KEY）"
                        "——本次不贡献素材源")
            return []
        self._source = PixabayMaterialSource(api_key=api_key)
        return [Contribution(
            ContributionKind.MATERIAL_SOURCE, self._source.source_id, self._source,
        )]

    def shutdown(self) -> None:
        # A3：同步安全关闭（原 create_task 永不 await）
        if self._source:
            close_source_sync(self._source)


__all__ = ["PixabayMaterialPlugin"]

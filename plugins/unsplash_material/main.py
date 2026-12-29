"""Unsplash 素材库插件 — 从 Unsplash 高质量图库搜索图片素材。

使用前需要设置环境变量：
    UNSPLASH_ACCESS_KEY=your_access_key_here

获取 API Key：https://unsplash.com/developers
Demo 版每小时 50 次请求，Production 版每小时 5000 次。
注意：Unsplash 要求署名（attribution），metadata 中已包含所需链接。
"""

from __future__ import annotations

import asyncio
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

UNSPLASH_BASE = "https://api.unsplash.com"
_UNSPLASH_ORIENT_MAP = {
    "landscape": "landscape",
    "portrait": "portrait",
    "square": "squarish",
}


class UnsplashMaterialSource(MaterialSource):
    source_id: str = "unsplash"
    source_name: str = "Unsplash 图库"
    source_capabilities = WebSourceCapabilities(
        is_local=False,
        source_origin="web_stock",
        supports_video=False,
        supports_photo=True,
        supports_orientation=True,
        supports_duration_filter=False,
        supports_pagination=True,
        supports_preview_storyboard=False,
        rate_limit_per_hour=50,
    )

    def __init__(self, access_key: str = "", client: Optional[httpx.AsyncClient] = None) -> None:
        self._access_key = access_key or os.environ.get("UNSPLASH_ACCESS_KEY", "")
        self._client = client or httpx.AsyncClient(
            base_url=UNSPLASH_BASE,
            headers={"Authorization": f"Client-ID {self._access_key}"},
            timeout=15,
        )

    async def search(
        self, query: str, top_k: int = 10, media_type: str = "all", **kwargs: Any,
    ) -> list[tuple[MaterialAsset, float]]:
        media_type = (str(media_type or "").strip().lower()) or "all"
        if not self._access_key or media_type == "video":
            return []

        orientation = str(kwargs.get("orientation") or "").strip().lower()
        page = max(1, int(kwargs.get("page") or 1))
        params: dict[str, Any] = {
            "query": query,
            "per_page": min(top_k, 30),
            "page": page,
        }
        mapped = _UNSPLASH_ORIENT_MAP.get(orientation)
        if mapped:
            params["orientation"] = mapped

        try:
            resp = await self._client.get("/search/photos", params=params)
            if resp.status_code == 429:
                web_rate_limit.record_failure(
                    self.source_id, status_code=429, headers=resp.headers, reason="unsplash_429",
                )
                ok, _ = web_rate_limit.can_query(self.source_id)
                if not ok:
                    return []
                await asyncio.sleep(web_rate_limit.parse_retry_after(resp.headers, default_sec=2.0, cap_sec=5.0))
                resp = await self._client.get("/search/photos", params=params)
                if resp.status_code == 429:
                    web_rate_limit.record_failure(
                        self.source_id, status_code=429, headers=resp.headers, reason="unsplash_429_retry",
                    )
            if resp.status_code >= 500:
                web_rate_limit.record_failure(
                    self.source_id, status_code=resp.status_code, headers=resp.headers,
                )
            resp.raise_for_status()
            web_rate_limit.record_success(self.source_id, headers=resp.headers)
            data = resp.json()
        except Exception:
            return []

        photos = data.get("results", []) or []
        results: list[tuple[MaterialAsset, float]] = []
        for idx, photo in enumerate(photos):
            urls = photo.get("urls", {}) or {}
            user = photo.get("user", {}) or {}
            w = int(photo.get("width") or 0)
            h = int(photo.get("height") or 0)
            orient = infer_orientation(w, h)
            thumb = urls.get("small", "") or urls.get("thumb", "")
            asset = MaterialAsset(
                id=f"unsplash_{photo['id']}",
                title=photo.get("alt_description") or photo.get("description") or f"Unsplash {photo['id']}",
                type=MaterialType.IMAGE,
                url=urls.get("regular", "") or urls.get("raw", ""),
                thumbnail_url=thumb,
                preview_frames=[thumb] if thumb else [],
                tags=[query],
                resolution=f"{w}x{h}",
                width=w or None,
                height=h or None,
                orientation=orient,
                avg_color=str(photo.get("color", "") or ""),
                source=self.source_id,
                source_origin="web_stock",
                # 轮 82（版权链）：Unsplash License 免费商用，要求保留署名链接
                author=user.get("name", ""),
                source_url=photo.get("links", {}).get("html", ""),
                license="Unsplash License",
                license_url="https://unsplash.com/license",
                attribution_required=True,
                metadata={
                    "unsplash_id": photo["id"],
                    "photographer": user.get("name", ""),
                    "photographer_url": user.get("links", {}).get("html", ""),
                    "unsplash_url": photo.get("links", {}).get("html", ""),
                    "color": photo.get("color", ""),
                    "likes": photo.get("likes", 0),
                    "attribution": f"Photo by {user.get('name', '')} on Unsplash",
                },
            )
            decay = 0.20 * (idx / max(1, len(photos)))
            bonus = 0.05 if (orientation and orient == orientation) else 0.0
            score = round(max(0.45, min(0.95, 0.84 - decay + bonus)), 4)
            results.append((asset, score))
        return results

    async def close(self) -> None:
        await self._client.aclose()


class UnsplashMaterialPlugin(CapabilityPlugin):
    manifest = PluginManifest(
        id="unsplash_material", name="Unsplash Material Library", version="1.0.0",
        kind=PluginKind.MATERIAL_SOURCE,
        description="Search high-quality free photos from Unsplash",
        author="Clipwright Team",
    )

    def __init__(self) -> None:
        self._source: Optional[UnsplashMaterialSource] = None

    def contributions(self) -> list[Any]:
        """新契约（P1 迁移）：配好 access_key 才贡献素材源。"""
        key = (self.config or {}).get("access_key", "") or os.environ.get("UNSPLASH_ACCESS_KEY", "")
        if not key:
            logger.info("[UnsplashPlugin] 未配置 access_key（config.yaml 或 "
                        "UNSPLASH_ACCESS_KEY）——本次不贡献素材源")
            return []
        self._source = UnsplashMaterialSource(access_key=key)
        return [Contribution(
            ContributionKind.MATERIAL_SOURCE, self._source.source_id, self._source,
        )]

    def shutdown(self) -> None:
        # A3：同步安全关闭（原 create_task 永不 await）
        if self._source:
            close_source_sync(self._source)


__all__ = ["UnsplashMaterialPlugin"]

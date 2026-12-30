"""Pexels 素材库插件 — 从 Pexels 免费图库搜索素材。

使用前需要设置环境变量：
    PEXELS_API_KEY=your_api_key_here

获取 API Key：https://www.pexels.com/api/
免费版每小时 200 次请求。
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

PEXELS_BASE = "https://api.pexels.com"
_VALID_ORIENTATIONS = frozenset({"landscape", "portrait", "square"})

# ── Pexels Material Source ─────────────────────────────

class PexelsMaterialSource(MaterialSource):
    """从 Pexels API 搜索视频和图片素材。"""

    source_id: str = "pexels"
    source_name: str = "Pexels 图库"
    source_capabilities = WebSourceCapabilities(
        is_local=False,
        source_origin="web_stock",
        supports_video=True,
        supports_photo=True,
        supports_orientation=True,
        supports_duration_filter=True,
        supports_pagination=True,
        supports_preview_storyboard=True,
        rate_limit_per_hour=200,
    )

    def __init__(self, api_key: str = "", client: Optional[httpx.AsyncClient] = None) -> None:
        self._api_key = api_key or os.environ.get("PEXELS_API_KEY", "")
        self._client = client or httpx.AsyncClient(
            base_url=PEXELS_BASE,
            headers={"Authorization": self._api_key},
            timeout=15,
        )

    async def _get_with_rate_limit(self, path: str, params: dict[str, Any]) -> httpx.Response:
        resp = await self._client.get(path, params=params)
        if resp.status_code == 429:
            web_rate_limit.record_failure(
                self.source_id, status_code=429, headers=resp.headers, reason="pexels_429",
            )
            ok, _ = web_rate_limit.can_query(self.source_id)
            if not ok:
                resp.raise_for_status()
            wait_s = web_rate_limit.parse_retry_after(resp.headers, default_sec=2.0, cap_sec=5.0)
            await asyncio.sleep(wait_s)
            resp = await self._client.get(path, params=params)
            if resp.status_code == 429:
                web_rate_limit.record_failure(
                    self.source_id, status_code=429, headers=resp.headers, reason="pexels_429_retry",
                )
        if resp.status_code >= 500:
            web_rate_limit.record_failure(
                self.source_id, status_code=resp.status_code, headers=resp.headers,
            )
        resp.raise_for_status()
        web_rate_limit.record_success(self.source_id, headers=resp.headers)
        return resp

    async def search(
        self,
        query: str,
        top_k: int = 10,
        media_type: str = "all",
        **kwargs: Any,
    ) -> list[tuple[MaterialAsset, float]]:
        """搜索 Pexels 视频和图片。

        Args:
            query: 搜索关键词
            top_k: 每类返回数量
            media_type: "video" / "photo" / "all"
            orientation: 可选 "landscape" / "portrait" / "square"
            page: 可选页码（1 起）
            min_duration_sec / max_duration_sec: 可选视频时长过滤
        """
        # 空串/None 一律按 "all"：调用方传 "" 时下面两个分支都不会进 → 静默空结果
        media_type = (str(media_type or "").strip().lower()) or "all"
        if not self._api_key:
            import logging
            logging.getLogger("pexels").warning("Pexels API Key 未配置，跳过搜索")
            return []

        orientation = str(kwargs.get("orientation") or "").strip().lower()
        if orientation not in _VALID_ORIENTATIONS:
            orientation = ""
        page = max(1, int(kwargs.get("page") or 1))
        min_dur = kwargs.get("min_duration_sec")
        max_dur = kwargs.get("max_duration_sec")

        results: list[tuple[MaterialAsset, float]] = []

        import logging
        log = logging.getLogger("pexels")
        if media_type in ("video", "all"):
            try:
                videos = await self._search_videos(
                    query, top_k, orientation=orientation, page=page,
                    min_duration_sec=min_dur, max_duration_sec=max_dur,
                )
                results.extend(videos)
                if videos:
                    log.info("Pexels videos found: %d for '%s'", len(videos), query)
                else:
                    log.debug("No Pexels videos for '%s'", query)
            except Exception as e:
                log.warning("Pexels视频搜索失败: %s", e)

        if media_type in ("photo", "all"):
            try:
                photos = await self._search_photos(
                    query, top_k, orientation=orientation, page=page,
                )
                results.extend(photos)
                if photos:
                    log.info("Pexels photos found: %d for '%s'", len(photos), query)
            except Exception as e:
                log.warning("Pexels图片搜索失败: %s", e)

        return results

    @staticmethod
    def _rank_score(idx: int, total: int, *, base: float, orient_match: bool) -> float:
        decay = 0.22 * (idx / max(1, total))
        bonus = 0.05 if orient_match else 0.0
        return round(max(0.4, min(0.95, base - decay + bonus)), 4)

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
        """搜索 Pexels 视频。"""
        params: dict[str, Any] = {
            "query": query,
            "per_page": min(top_k, 80),
            "page": page,
        }
        if orientation:
            params["orientation"] = orientation
        resp = await self._get_with_rate_limit("/videos/search", params=params)
        data = resp.json()

        videos = data.get("videos", []) or []
        results: list[tuple[MaterialAsset, float]] = []
        for idx, video in enumerate(videos):
            dur = float(video.get("duration", 0) or 0)
            if min_duration_sec is not None and dur > 0 and dur < float(min_duration_sec):
                continue
            if max_duration_sec is not None and dur > 0 and dur > float(max_duration_sec):
                continue

            files = video.get("video_files", []) or []
            best_file = self._pick_best_file(files, orientation=orientation)
            if not best_file:
                continue
            preview_file = self._pick_preview_file(files)

            w = int(best_file.get("width") or video.get("width") or 0)
            h = int(best_file.get("height") or video.get("height") or 0)
            orient = infer_orientation(w, h)

            raw_pics = sorted(
                (p for p in (video.get("video_pictures") or []) if isinstance(p, dict) and p.get("picture")),
                key=lambda p: int(p.get("nr", 0)),
            )
            preview_frames = [str(p["picture"]) for p in raw_pics]

            asset = MaterialAsset(
                id=f"pexels_v_{video['id']}",
                title=video.get("alt", "") or f"Pexels Video {video['id']}",
                type=MaterialType.VIDEO,
                url=best_file["link"],
                thumbnail_url=video.get("image", ""),
                preview_frames=preview_frames,
                preview_video_url=preview_file["link"] if preview_file else None,
                tags=video.get("tags") or [f"pexels_{query}"],
                duration_sec=dur,
                resolution=f"{w}x{h}" if w and h else f"{video.get('width', 0)}x{video.get('height', 0)}",
                width=w or None,
                height=h or None,
                orientation=orient,
                source=self.source_id,
                source_origin="web_stock",
                # 轮 82（版权链）：Pexels License 免费商用但需尊重署名惯例
                author=video.get("user", {}).get("name", ""),
                source_url=video.get("url", ""),
                license="Pexels License",
                license_url="https://www.pexels.com/license/",
                attribution_required=False,
                metadata={
                    "pexels_id": video["id"],
                    "photographer": video.get("user", {}).get("name", ""),
                    "photographer_url": video.get("user", {}).get("url", ""),
                    "pexels_url": video.get("url", ""),
                    "file_size": best_file.get("size", 0),
                    "file_type": best_file.get("file_type", ""),
                    "fps": best_file.get("fps", 30),
                },
            )
            score = self._rank_score(
                idx, len(videos), base=0.86, orient_match=(bool(orientation) and orient == orientation),
            )
            results.append((asset, score))

        return results

    async def _search_photos(
        self,
        query: str,
        top_k: int,
        *,
        orientation: str = "",
        page: int = 1,
    ) -> list[tuple[MaterialAsset, float]]:
        """搜索 Pexels 图片。"""
        params: dict[str, Any] = {
            "query": query,
            "per_page": min(top_k, 80),
            "page": page,
        }
        if orientation:
            params["orientation"] = orientation
        resp = await self._get_with_rate_limit("/v1/search", params=params)
        data = resp.json()

        photos = data.get("photos", []) or []
        results: list[tuple[MaterialAsset, float]] = []
        for idx, photo in enumerate(photos):
            src = photo.get("src", {}) or {}
            w = int(photo.get("width") or 0)
            h = int(photo.get("height") or 0)
            orient = infer_orientation(w, h)
            thumb = src.get("medium", "") or src.get("small", "")
            asset = MaterialAsset(
                id=f"pexels_p_{photo['id']}",
                title=photo.get("alt", "") or f"Pexels Photo {photo['id']}",
                type=MaterialType.IMAGE,
                url=src.get("large2x", "") or src.get("original", ""),
                thumbnail_url=thumb,
                preview_frames=[thumb] if thumb else [],
                tags=[f"pexels_{query}"],
                resolution=f"{w}x{h}",
                width=w or None,
                height=h or None,
                orientation=orient,
                avg_color=str(photo.get("avg_color", "") or ""),
                source=self.source_id,
                source_origin="web_stock",
                # 轮 82（版权链）
                author=photo.get("photographer", ""),
                source_url=photo.get("url", ""),
                license="Pexels License",
                license_url="https://www.pexels.com/license/",
                attribution_required=False,
                metadata={
                    "pexels_id": photo["id"],
                    "photographer": photo.get("photographer", ""),
                    "photographer_url": photo.get("photographer_url", ""),
                    "pexels_url": photo.get("url", ""),
                    "avg_color": photo.get("avg_color", ""),
                },
            )
            score = self._rank_score(
                idx, len(photos), base=0.76, orient_match=(bool(orientation) and orient == orientation),
            )
            results.append((asset, score))

        return results

    @staticmethod
    def _pick_best_file(files: list[dict], *, orientation: str = "") -> Optional[dict]:
        """从多个视频文件中优先选择 1080p 级 HD（避免盲下 4K 超大文件），并贴合方向。"""
        valid = [f for f in files if isinstance(f, dict) and f.get("link")]
        if not valid:
            return None

        def _score_file(f: dict) -> tuple[int, int, int]:
            w = int(f.get("width") or 0)
            h = int(f.get("height") or 0)
            long_side = max(w, h)
            orient_ok = 1 if (orientation and infer_orientation(w, h) == orientation) else 0
            # 1080p~1920 档最优，其次 720p，避免盲选 >2560 的超重 4K 文件
            if 1080 <= long_side <= 2160:
                res_rank = 3
            elif 720 <= long_side < 1080:
                res_rank = 2
            elif long_side > 2160:
                res_rank = 1
            else:
                res_rank = 0
            qual_rank = 2 if f.get("quality") == "hd" else (1 if f.get("quality") == "sd" else 0)
            return (orient_ok, res_rank, qual_rank)

        valid.sort(key=_score_file, reverse=True)
        return valid[0]

    @staticmethod
    def _pick_preview_file(files: list[dict]) -> Optional[dict]:
        """挑选最低码率/SD 流用于低带宽预览。"""
        valid = [f for f in files if isinstance(f, dict) and f.get("link")]
        if not valid:
            return None
        valid.sort(key=lambda f: (0 if f.get("quality") == "sd" else 1, int(f.get("width") or 99999)))
        return valid[0]

    async def close(self) -> None:
        await self._client.aclose()


# ── Plugin ────────────────────────────────────────────

class PexelsMaterialPlugin(CapabilityPlugin):
    """把 Pexels 素材源作为 material_source 贡献出去（P1 新契约）。"""

    manifest = PluginManifest(
        id="pexels_material",
        name="Pexels Material Library",
        version="1.0.0",
        kind=PluginKind.MATERIAL_SOURCE,
        description="Search and import free stock videos & photos from Pexels",
        author="Clipwright Team",
    )

    def __init__(self) -> None:
        self._source: Optional[PexelsMaterialSource] = None

    def contributions(self) -> list[Any]:
        """新契约（P1 迁移）：配好 api_key 才贡献素材源（未配置即零贡献）。"""
        # 优先使用 config.yaml 中的 api_key，其次环境变量
        api_key = (self.config or {}).get("api_key", "") or os.environ.get("PEXELS_API_KEY", "")
        if not api_key:
            # B4：迁移前这里有一行 print 提示；改成结构化日志，用户仍能查到原因
            logger.info("[PexelsPlugin] 未配置 api_key（config.yaml 或 PEXELS_API_KEY）"
                        "——本次不贡献素材源")
            return []
        self._source = PexelsMaterialSource(api_key=api_key)
        return [Contribution(
            ContributionKind.MATERIAL_SOURCE, self._source.source_id, self._source,
        )]

    def shutdown(self) -> None:
        # A3：同步安全关闭（原 create_task 永不 await）
        if self._source:
            close_source_sync(self._source)


__all__ = ["PexelsMaterialPlugin"]

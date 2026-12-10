"""BGM 素材库插件 — 背景音乐和音效搜索。

支持两种来源：
  1. Freesound.org API（需 OAuth2 token，设置 FREESOUND_API_KEY）
  2. 本地音乐目录（设置 BGM_LOCAL_DIR 环境变量）

AudioAgent 的 bgm_slots 系统可直接消费本插件的搜索结果。
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any, Optional

import httpx

from clipwright.config import logger
from clipwright.material.base import MaterialSource
from clipwright.material.base import close_source_sync
from clipwright.plugins import CapabilityPlugin
from clipwright.plugins.contribution import Contribution, ContributionKind
from clipwright.schema.material import MaterialAsset, MaterialType
from clipwright.schema.plugin import PluginManifest, PluginKind
from clipwright.schema.tool import ToolExecResult, ToolStatus
from clipwright.tool.base import BaseTool

FREESOUND_BASE = "https://freesound.org/apiv2"


class FreesoundBGMSource(MaterialSource):
    """从 Freesound.org 搜索背景音乐和音效。"""

    source_id: str = "freesound"
    source_name: str = "Freesound 音乐库"

    def __init__(self, api_key: str = "") -> None:
        self._api_key = api_key or os.environ.get("FREESOUND_API_KEY", "")
        self._client = httpx.AsyncClient(base_url=FREESOUND_BASE, timeout=15)

    async def search(
        self, query: str, top_k: int = 10, media_type: str = "all", **kwargs: Any,
    ) -> list[tuple[MaterialAsset, float]]:
        if not self._api_key or media_type not in ("audio", "all"):
            return []
        try:
            resp = await self._client.get("/search/text/", params={
                "token": self._api_key, "query": query,
                "filter": "duration:[5 TO 300]",
                "fields": "id,name,tags,previews,duration,avg_rating",
                "page_size": min(top_k, 150),
            })
            resp.raise_for_status()
            data = resp.json()
        except Exception:
            return []

        results: list[tuple[MaterialAsset, float]] = []
        for sound in data.get("results", []):
            previews = sound.get("previews", {})
            url = previews.get("preview-hq-mp3", "") or previews.get("preview-lq-mp3", "")
            if not url:
                continue
            rating = float(sound.get("avg_rating", 0)) / 5.0
            asset = MaterialAsset(
                id=f"freesound_{sound['id']}",
                title=sound.get("name", f"Freesound {sound['id']}"),
                type=MaterialType.AUDIO,
                url=url,
                thumbnail_url="",
                tags=sound.get("tags", [query]),
                duration_sec=float(sound.get("duration", 0)),
                source=self.source_id,
                metadata={"freesound_id": sound["id"], "rating": sound.get("avg_rating", 0)},
            )
            results.append((asset, 0.5 + rating * 0.4))
        return results

    async def close(self) -> None:
        await self._client.aclose()


class LocalBGMSource(MaterialSource):
    """从本地目录扫描音乐文件。"""

    source_id: str = "local_bgm"
    source_name: str = "本地音乐库"

    def __init__(self, music_dir: str = "") -> None:
        self._dir = Path(music_dir or os.environ.get("BGM_LOCAL_DIR", ""))

    async def search(
        self, query: str, top_k: int = 10, media_type: str = "all", **kwargs: Any,
    ) -> list[tuple[MaterialAsset, float]]:
        if not self._dir.exists() or media_type not in ("audio", "all"):
            return []
        exts = {".mp3", ".wav", ".flac", ".ogg", ".m4a", ".aac"}
        results: list[tuple[MaterialAsset, float]] = []
        for f in sorted(self._dir.rglob("*")):
            if f.suffix.lower() not in exts:
                continue
            if query.lower() not in f.stem.lower() and query.lower() not in str(f.parent).lower():
                continue
            asset = MaterialAsset(
                id=f"local_{f.stem}",
                title=f.stem,
                type=MaterialType.AUDIO,
                url=str(f),
                thumbnail_url="",
                tags=[query, f.parent.name],
                duration_sec=0,
                source=self.source_id,
                metadata={"path": str(f), "format": f.suffix},
            )
            results.append((asset, 0.6))
            if len(results) >= top_k:
                break
        return results


class BgmMatchTool(BaseTool):
    """M2-BE-3：按章节/幕情绪与进度匹配 BGM 槽位（声明语义能力 bgm_match）。"""

    name = "bgm_match"
    capability = "bgm_match"
    permission_tier = "read"
    dry_run_capable = True
    supported_agents: tuple[str, ...] = ("master", "audio", "scene")
    description = "根据章节标题、情绪标签与视频进度为各幕匹配最合适的 BGM 槽位与候选曲目"

    async def execute(
        self,
        scenes: list[dict[str, Any]],
        bgm_slots: dict[str, Any] | None = None,
        total_duration_sec: float = 0.0,
        **kwargs: Any,
    ) -> ToolExecResult:
        slots = dict(bgm_slots or {})
        slot_keys = list(slots.keys())
        if not slot_keys:
            return ToolExecResult(
                status=ToolStatus.SUCCESS,
                tool_name=self.name,
                output={"assignments": {}, "matched_count": 0, "reason": "no_bgm_slots"},
            )

        mood_hints = {
            "intro": ("开场", "引入", "hook", "intro", "opening"),
            "climax": ("高潮", "反转", "冲突", "激昂", "climax", "intense", "build"),
            "outro": ("结尾", "总结", "收尾", "升华", "outro", "ending", "reflection"),
            "backing": ("论述", "分析", "科普", "铺垫", "backing", "main", "calm"),
        }
        assignments: dict[str, str] = {}
        total_dur = max(float(total_duration_sec or 0.0), 1.0)
        for idx, sc in enumerate(scenes or []):
            if not isinstance(sc, dict):
                continue
            sid = str(sc.get("scene_id") or f"A{idx + 1:02d}")
            blob = " ".join([
                str(sc.get("title") or ""),
                str(sc.get("emotion") or sc.get("mood") or ""),
                str(sc.get("description") or ""),
            ]).lower()
            picked = ""
            for bucket, kws in mood_hints.items():
                if any(kw in blob for kw in kws):
                    for sk in slot_keys:
                        if any(kw in sk.lower() for kw in kws) or bucket in sk.lower():
                            picked = sk
                            break
                if picked:
                    break
            if not picked:
                start_sec = float(sc.get("start_sec") or 0.0)
                prog = min(0.999, max(0.0, start_sec / total_dur if total_duration_sec > 0 else idx / max(len(scenes), 1)))
                picked = slot_keys[min(len(slot_keys) - 1, int(prog * len(slot_keys)))]
            assignments[sid] = picked

        return ToolExecResult(
            status=ToolStatus.SUCCESS,
            tool_name=self.name,
            output={"assignments": assignments, "matched_count": len(assignments)},
        )


class BGMLibraryPlugin(CapabilityPlugin):
    manifest = PluginManifest(
        id="bgm_library", name="BGM Library", version="1.0.0",
        kind=PluginKind.MATERIAL_SOURCE,
        description="Background music search via Freesound API and local directories",
        author="Clipwright Team",
    )

    def __init__(self) -> None:
        self._sources: list[MaterialSource] = []

    def contributions(self) -> list[Any]:
        """新契约（P1 迁移）：贡献 bgm_match 语义工具，并按配置贡献 Freesound / 本地目录素材源。"""
        items: list[Any] = [
            Contribution(ContributionKind.TOOL, "bgm_match", BgmMatchTool()),
        ]
        api_key = (self.config or {}).get("freesound_api_key", "") or os.environ.get("FREESOUND_API_KEY", "")
        if api_key:
            src = FreesoundBGMSource(api_key=api_key)
            self._sources.append(src)
            items.append(Contribution(
                ContributionKind.MATERIAL_SOURCE, src.source_id, src,
            ))
        local_dir = (self.config or {}).get("local_dir", "") or os.environ.get("BGM_LOCAL_DIR", "")
        if local_dir:
            src = LocalBGMSource(music_dir=local_dir)
            self._sources.append(src)
            items.append(Contribution(
                ContributionKind.MATERIAL_SOURCE, src.source_id, src,
            ))
        if len(items) == 1:
            logger.info("[BGMPlugin] 未配置 FREESOUND_API_KEY 与 BGM_LOCAL_DIR"
                        "——仅贡献 bgm_match 语义匹配工具")
        return items

    def shutdown(self) -> None:
        # A3：同步安全关闭（原 create_task 永不 await）
        for src in self._sources:
            close_source_sync(src)


__all__ = ["BGMLibraryPlugin"]

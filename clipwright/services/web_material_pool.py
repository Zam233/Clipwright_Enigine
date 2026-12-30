"""任务级 Web 素材共享候选池与全片统筹分配引擎（M4-01 · WEB-02..WEB-06）。

解决外部开放图库（Pexels / Pixabay / Unsplash）无法像本地工作区一样离线全库索引的痛点：
1. **全片检索规划**：排除 `role="proof"` 实证场景，按主题聚类去重英文词，在任务/源预算内检索；
2. **任务级共享池**：全片所有查询结果统一入池去重，支持跨场景复议与二维全局打分；
3. **全片视觉一致性**：联合评估语义、目标画幅方向、时长适配、色调氛围与媒体类型；
4. **预览先行初筛**：利用 `preview_frames` / `thumbnail_url` 拼合低成本预览网格（`frames_mode`）
   在下载高清视频前过滤跑题/排除项候选；
5. **全局防重分配 & 版权链**：避免相邻/多场景重复选用同一条网图，完整落盘 `license_manifest`
   与 `artifacts/web_candidate_pool.json`；
6. **下载后实文件核验**：提供 `verify_downloaded_media()` 供 `MaterialAgent` 坏文件自动回退备选。
"""

from __future__ import annotations

import asyncio
import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional, Sequence

from clipwright.config import logger, settings
from clipwright.material.base import infer_orientation
from clipwright.material.registry import MaterialRegistry
from clipwright.schema.edit_material import MaterialNeed, MaterialScopePolicy
from clipwright.schema.material import MaterialAsset, MaterialSearchResult, MaterialType
from clipwright.services import web_rate_limit
from clipwright.services.timeline_grid import generate_frames_contact_sheet, probe_video_meta

_TOKEN_RE = re.compile(r"[a-z0-9]+|[\u4e00-\u9fff]{2,}")
_STOPWORDS = frozenset({
    "the", "a", "an", "and", "or", "of", "in", "on", "to", "for", "with", "at", "by", "from",
    "video", "clip", "shot", "footage", "scene", "broll",
})

# 策略作用域查询缓存：(policy_digest, source_ids_key, query_lower, media_type, orient, dur_bucket, page)
_WEB_POOL_CACHE: dict[tuple[Any, ...], list[MaterialSearchResult]] = {}
_WEB_POOL_CACHE_MAX = 512


def clear_web_pool_cache() -> None:
    """清空策略作用域查询缓存（测试隔离用）。"""
    _WEB_POOL_CACHE.clear()


def _tokenize(*parts: Any) -> set[str]:
    tokens: set[str] = set()
    for part in parts:
        if isinstance(part, (list, tuple, set)):
            for x in part:
                tokens.update(_tokenize(x))
            continue
        text = str(part or "").lower()
        for m in _TOKEN_RE.findall(text):
            if m not in _STOPWORDS:
                tokens.add(m)
    return tokens


def _hex_luma_and_temp(hex_color: str) -> tuple[float | None, str]:
    """解析 `#RRGGBB` 亮度 (0..1) 与冷暖色调 (`cool` / `warm` / `neutral`)。"""
    s = str(hex_color or "").strip().lstrip("#")
    if len(s) != 6:
        return None, "neutral"
    try:
        r = int(s[0:2], 16)
        g = int(s[2:4], 16)
        b = int(s[4:6], 16)
    except ValueError:
        return None, "neutral"
    luma = round((0.299 * r + 0.587 * g + 0.114 * b) / 255.0, 4)
    if b - r >= 22:
        temp = "cool"
    elif r - b >= 22:
        temp = "warm"
    else:
        temp = "neutral"
    return luma, temp


def _mood_preference_from_style(persona_style: str) -> tuple[str, str]:
    """从 Persona / 简报风格推断目标明暗 (`dark`/`bright`/`any`) 与冷暖 (`cool`/`warm`/`any`)。"""
    text = str(persona_style or "").lower()
    luma_pref = "any"
    if any(k in text for k in ("dark", "night", "noir", "cyber", "暗", "夜景", "深色", "赛博")):
        luma_pref = "dark"
    elif any(k in text for k in ("bright", "clean", "minimal", "day", "明", "清", "浅色", "阳光")):
        luma_pref = "bright"

    temp_pref = "any"
    if any(k in text for k in ("cool", "tech", "blue", "cyber", "冷", "科技", "蓝")):
        temp_pref = "cool"
    elif any(k in text for k in ("warm", "sunset", "vlog", "cozy", "暖", "日落", "温馨")):
        temp_pref = "warm"
    return luma_pref, temp_pref


@dataclass
class WebSearchBudget:
    """任务级 Web 查询预算（WEB-06）。"""

    max_requests_per_task: int = 40
    max_requests_per_source: int = 20
    max_refinement_rounds: int = 1
    used_total: int = 0
    used_by_source: dict[str, int] = field(default_factory=dict)

    @property
    def exhausted(self) -> bool:
        return self.used_total >= self.max_requests_per_task

    @property
    def remaining_total(self) -> int:
        return max(0, self.max_requests_per_task - self.used_total)

    def can_spend(self, source_ids: Sequence[str] | None = None) -> bool:
        if self.used_total >= self.max_requests_per_task:
            return False
        if source_ids:
            return any(
                self.used_by_source.get(sid, 0) < self.max_requests_per_source
                for sid in source_ids
            )
        return True

    def filter_eligible_sources(self, source_ids: Sequence[str]) -> list[str]:
        if self.used_total >= self.max_requests_per_task:
            return []
        return [
            sid for sid in source_ids
            if self.used_by_source.get(sid, 0) < self.max_requests_per_source
        ]

    def spend(self, source_ids: Sequence[str]) -> None:
        for sid in source_ids:
            self.used_total += 1
            self.used_by_source[sid] = self.used_by_source.get(sid, 0) + 1

    def to_dict(self) -> dict[str, Any]:
        return {
            "max_requests_per_task": self.max_requests_per_task,
            "max_requests_per_source": self.max_requests_per_source,
            "max_refinement_rounds": self.max_refinement_rounds,
            "used_total": self.used_total,
            "remaining_total": self.remaining_total,
            "used_by_source": dict(self.used_by_source),
            "exhausted": self.exhausted,
        }


@dataclass
class QueryCluster:
    cluster_id: str
    scene_indices: list[int]
    queries: list[str]
    min_duration_sec: float = 0.0
    tokens: set[str] = field(default_factory=set)

    def to_dict(self) -> dict[str, Any]:
        return {
            "cluster_id": self.cluster_id,
            "scene_indices": list(self.scene_indices),
            "queries": list(self.queries),
            "min_duration_sec": self.min_duration_sec,
        }


@dataclass
class WebPoolEntry:
    pool_key: str
    asset: MaterialAsset
    source_id: str
    source_name: str
    base_score: float
    matched_queries: list[str] = field(default_factory=list)
    matched_clusters: list[str] = field(default_factory=list)
    preview_grid_score: Optional[float] = None
    rejected: bool = False
    preview_rejection_reason: str = ""
    assigned_scene_indices: list[int] = field(default_factory=list)

    def to_suggested_asset(
        self,
        *,
        scene_score: float,
        orientation_mismatch: bool = False,
        needs_ken_burns: bool = False,
        reused_across_scenes: bool = False,
    ) -> dict[str, Any]:
        a = self.asset
        meta = dict(a.metadata or {})
        meta.setdefault("source_origin", a.source_origin or "web_stock")
        if orientation_mismatch:
            meta["orientation_mismatch"] = True
        if needs_ken_burns:
            meta["needs_ken_burns"] = True
        if reused_across_scenes:
            meta["reused_across_scenes"] = True
        if self.preview_grid_score is not None:
            meta["preview_grid_score"] = round(self.preview_grid_score, 4)

        return {
            "asset_id": a.id,
            "id": a.id,
            "title": a.title,
            "type": str(a.type),
            "url": a.url or "",
            "local_path": a.local_path or "",
            "thumbnail_url": a.thumbnail_url or "",
            "preview_frames": list(a.preview_frames or []),
            "preview_video_url": a.preview_video_url or "",
            "tags": list(a.tags or []),
            "duration_sec": a.duration_sec,
            "resolution": a.resolution or "",
            "width": a.width,
            "height": a.height,
            "orientation": a.orientation or infer_orientation(a.width, a.height),
            "avg_color": a.avg_color or "",
            "source": self.source_id,
            "source_name": self.source_name,
            "source_origin": a.source_origin or "web_stock",
            "author": a.author or "",
            "source_url": a.source_url or "",
            "license": a.license or "",
            "license_url": a.license_url or "",
            "attribution_required": bool(a.attribution_required),
            "score": round(max(0.0, min(1.0, scene_score)), 4),
            "orientation_mismatch": orientation_mismatch,
            "needs_ken_burns": needs_ken_burns,
            "reused_across_scenes": reused_across_scenes,
            "matched_queries": list(self.matched_queries),
            "metadata": meta,
        }


def _scene_queries_fallback(scene: dict[str, Any], raw_queries: list[str] | None) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    for q in (raw_queries or []):
        s = str(q or "").strip()
        if s and s.lower() not in seen:
            seen.add(s.lower())
            out.append(s)
    if not out:
        for kw in (scene.get("keywords") or []):
            s = str(kw or "").strip()
            if s and s.lower() not in seen:
                seen.add(s.lower())
                out.append(s)
    if not out:
        title = str(scene.get("title") or "").strip()
        if title:
            out.append(title)
    return out[:3]


def build_web_search_plan(
    scenes: Sequence[dict[str, Any]],
    *,
    scene_needs: Sequence[MaterialNeed] | None = None,
    per_scene_queries: Sequence[list[str] | None] | None = None,
    policy: MaterialScopePolicy | None = None,
    skip_scene_indices: set[int] | None = None,
    budget: WebSearchBudget | None = None,
    similarity_threshold: float = 0.30,
) -> dict[str, Any]:
    """全片 Web 检索规划（WEB-02 & WEB-04）：排除 proof 场景、主题聚类、查询词去重。"""
    eff_policy = policy or MaterialScopePolicy()
    eff_budget = budget or WebSearchBudget(
        max_requests_per_task=int(getattr(settings, "web_search_max_requests_per_task", 40) or 40),
        max_requests_per_source=int(getattr(settings, "web_search_max_requests_per_source", 20) or 20),
    )

    if not eff_policy.allow_external_sources:
        return {
            "clusters": [],
            "excluded_proof_scenes": [],
            "eligible_scene_indices": [],
            "budget": eff_budget,
            "skipped_reason": "policy_disallows_external_sources",
        }

    skip = set(skip_scene_indices or ())
    excluded_proof: list[int] = []
    eligible: list[int] = []
    clusters: list[QueryCluster] = []

    for idx, scene in enumerate(scenes):
        if idx in skip:
            continue
        need = scene_needs[idx] if (scene_needs and idx < len(scene_needs)) else None
        if need is not None and str(need.role) == "proof":
            excluded_proof.append(idx)
            continue

        eligible.append(idx)
        raw_q = (
            per_scene_queries[idx]
            if (per_scene_queries and idx < len(per_scene_queries))
            else None
        )
        queries = _scene_queries_fallback(scene, raw_q)
        tokens = _tokenize(queries, scene.get("keywords"), scene.get("title"))
        try:
            dur = float(scene.get("duration_sec") or 0.0)
        except (TypeError, ValueError):
            dur = 0.0

        # 尝试并入已有语义相似主题簇，共享查询词以压缩外部 API 请求数
        best_cluster: QueryCluster | None = None
        best_sim = 0.0
        q_lower = {q.lower() for q in queries}
        for cl in clusters:
            cl_q_lower = {q.lower() for q in cl.queries}
            if q_lower and cl_q_lower and (q_lower & cl_q_lower):
                sim = 1.0
            elif tokens and cl.tokens:
                sim = len(tokens & cl.tokens) / max(1, len(tokens | cl.tokens))
            else:
                sim = 0.0
            if sim >= similarity_threshold and sim > best_sim:
                best_sim = sim
                best_cluster = cl

        if best_cluster is not None:
            best_cluster.scene_indices.append(idx)
            best_cluster.tokens.update(tokens)
            existing_lower = {q.lower() for q in best_cluster.queries}
            for q in queries:
                if q.lower() not in existing_lower and len(best_cluster.queries) < 3:
                    best_cluster.queries.append(q)
                    existing_lower.add(q.lower())
            if dur > 0:
                best_cluster.min_duration_sec = (
                    min(best_cluster.min_duration_sec, dur)
                    if best_cluster.min_duration_sec > 0
                    else dur
                )
        else:
            clusters.append(QueryCluster(
                cluster_id=f"c{len(clusters) + 1:02d}",
                scene_indices=[idx],
                queries=queries[:2] if len(scenes) >= 8 else queries[:3],
                min_duration_sec=dur,
                tokens=set(tokens),
            ))

    # 全片查询词二次去重，避免不同簇重复查完全相同的英文词
    global_seen_q: set[str] = set()
    for cl in clusters:
        deduped: list[str] = []
        for q in cl.queries:
            key = q.lower().strip()
            if key and key not in global_seen_q:
                global_seen_q.add(key)
                deduped.append(q)
        cl.queries = deduped

    return {
        "clusters": clusters,
        "excluded_proof_scenes": excluded_proof,
        "eligible_scene_indices": eligible,
        "budget": eff_budget,
        "skipped_reason": "",
    }


class WebCandidatePool:
    """单任务共享 Web 候选池（支持跨场景复议、预览网格初筛与全局防重分配）。"""

    def __init__(
        self,
        *,
        policy: MaterialScopePolicy,
        target_orientation: str = "",
        persona_style: str = "",
        budget: WebSearchBudget | None = None,
        source_ids: Optional[list[str]] = None,
    ) -> None:
        self.policy = policy
        self.target_orientation = str(target_orientation or "").strip().lower()
        self.persona_style = str(persona_style or "")
        self.budget = budget or WebSearchBudget(
            max_requests_per_task=int(getattr(settings, "web_search_max_requests_per_task", 40) or 40),
            max_requests_per_source=int(getattr(settings, "web_search_max_requests_per_source", 20) or 20),
        )
        self.source_ids = source_ids
        self.entries: dict[str, WebPoolEntry] = {}
        self.url_to_key: dict[str, str] = {}
        self.failures: list[dict[str, str]] = []
        self.preview_grid_manifests: list[dict[str, Any]] = []
        self.clusters: list[QueryCluster] = []
        self.excluded_proof_scenes: list[int] = []

    def _active_external_source_ids(self) -> list[str]:
        if not self.policy.allow_external_sources:
            return []
        registered = MaterialRegistry.list()
        allowed = set(self.source_ids) if self.source_ids is not None else None
        out: list[str] = []
        for item in registered:
            sid = item["id"]
            if allowed is not None and sid not in allowed:
                continue
            src = MaterialRegistry.get(sid)
            if src is None or MaterialRegistry.is_local_source(src):
                continue
            out.append(sid)
        return out

    def _ingest_results(
        self,
        results: Sequence[MaterialSearchResult],
        *,
        query: str,
        cluster_id: str,
    ) -> int:
        added = 0
        for r in results:
            asset = r.asset
            sid = str(asset.source or r.source_name or "web").strip()
            aid = str(asset.id or "").strip()
            norm_url = str(asset.url or "").split("?")[0].strip().lower()
            pool_key = f"{sid}:{aid}" if aid else f"{sid}:{norm_url}"
            if norm_url and norm_url in self.url_to_key:
                pool_key = self.url_to_key[norm_url]

            # 统一确保来源性质为 web_stock
            if not asset.source_origin:
                asset.source_origin = "web_stock"
            if not asset.orientation:
                asset.orientation = infer_orientation(asset.width, asset.height)

            existing = self.entries.get(pool_key)
            if existing is not None:
                if query and query not in existing.matched_queries:
                    existing.matched_queries.append(query)
                if cluster_id and cluster_id not in existing.matched_clusters:
                    existing.matched_clusters.append(cluster_id)
                existing.base_score = max(existing.base_score, float(r.score or 0.0))
                continue

            entry = WebPoolEntry(
                pool_key=pool_key,
                asset=asset,
                source_id=sid,
                source_name=str(r.source_name or sid),
                base_score=float(r.score or 0.6),
                matched_queries=[query] if query else [],
                matched_clusters=[cluster_id] if cluster_id else [],
            )
            self.entries[pool_key] = entry
            if norm_url:
                self.url_to_key[norm_url] = pool_key
            added += 1
        return added

    async def _search_one_query(
        self,
        query: str,
        *,
        cluster_id: str,
        media_type: str = "all",
        top_k: int = 8,
        min_duration_sec: Optional[float] = None,
        page: int = 1,
    ) -> int:
        if not self.policy.allow_external_sources:
            return 0
        ext_ids = self._active_external_source_ids()
        eligible_ids = self.budget.filter_eligible_sources(ext_ids)
        if not eligible_ids:
            return 0

        dur_bucket = int(min_duration_sec // 5) if (min_duration_sec and min_duration_sec > 0) else 0
        cache_key = (
            self.policy.digest(),
            tuple(sorted(eligible_ids)),
            query.strip().lower(),
            media_type or "all",
            self.target_orientation,
            dur_bucket,
            int(page or 1),
        )
        cached = _WEB_POOL_CACHE.get(cache_key)
        if cached is not None:
            return self._ingest_results(cached, query=query, cluster_id=cluster_id)

        # 计费前只扣真正健康未熔断的源
        healthy_ids = [sid for sid in eligible_ids if web_rate_limit.can_query(sid)[0]]
        if not healthy_ids:
            for sid in eligible_ids:
                _, reason = web_rate_limit.can_query(sid)
                self.failures.append({"source_id": sid, "reason": reason})
            return 0

        # 若剩余总预算不足覆盖所有健康源，按顺序裁剪
        if len(healthy_ids) > self.budget.remaining_total:
            healthy_ids = healthy_ids[: self.budget.remaining_total]
        if not healthy_ids:
            return 0

        self.budget.spend(healthy_ids)
        results, fails = await MaterialRegistry.search_detailed(
            query=query,
            top_k_per_source=top_k,
            source_ids=healthy_ids,
            media_type=media_type or "all",
            local_only=self.policy.local_only,
            orientation=self.target_orientation,
            min_duration_sec=min_duration_sec,
            page=page,
        )
        self.failures.extend(fails)
        if results:
            if len(_WEB_POOL_CACHE) >= _WEB_POOL_CACHE_MAX:
                _WEB_POOL_CACHE.pop(next(iter(_WEB_POOL_CACHE)), None)
            _WEB_POOL_CACHE[cache_key] = results
        return self._ingest_results(results, query=query, cluster_id=cluster_id)

    async def populate_from_plan(
        self,
        plan: dict[str, Any],
        *,
        media_type: str = "all",
        top_k: int = 8,
        concurrency: int = 4,
    ) -> int:
        """并发执行全片检索计划填充共享候选池。"""
        self.clusters = list(plan.get("clusters") or [])
        self.excluded_proof_scenes = list(plan.get("excluded_proof_scenes") or [])
        if not self.policy.allow_external_sources or not self.clusters:
            return 0

        tasks_spec: list[tuple[str, str, Optional[float]]] = []
        for cl in self.clusters:
            min_d = max(0.0, cl.min_duration_sec * 0.5) if cl.min_duration_sec > 0 else None
            for q in cl.queries:
                tasks_spec.append((q, cl.cluster_id, min_d))

        sem = asyncio.Semaphore(max(1, concurrency))
        total_added = 0

        async def _run(q: str, cid: str, md: Optional[float]) -> int:
            async with sem:
                return await self._search_one_query(
                    q, cluster_id=cid, media_type=media_type, top_k=top_k, min_duration_sec=md,
                )

        counts = await asyncio.gather(*(_run(q, cid, md) for q, cid, md in tasks_spec))
        total_added = sum(counts)
        return total_added

    async def triage_with_preview_grid(
        self,
        *,
        scene_intent: str = "",
        exclusions: list[str] | None = None,
        max_candidates: int = 16,
        workspace_root: str | Path | None = None,
        vision_service: Any = None,
        http_client: Any = None,
    ) -> dict[str, Any]:
        """下载前低成本预览初筛（WEB-05）：用预览帧/缩略图拼合网格一次送 VLM 评审。"""
        if not bool(getattr(settings, "web_preview_grid_enabled", True)):
            return {"triaged": 0, "rejected": 0, "skipped": "disabled"}
        if not self.policy.allow_external_sources or not self.policy.allow_cloud_processing:
            return {"triaged": 0, "rejected": 0, "skipped": "policy_blocked"}

        candidates = [
            e for e in self.entries.values()
            if not e.rejected and e.preview_grid_score is None
            and (e.asset.preview_frames or e.asset.thumbnail_url)
        ]
        if not candidates:
            return {"triaged": 0, "rejected": 0, "skipped": "no_preview_frames"}

        candidates.sort(key=lambda e: e.base_score, reverse=True)
        picked = candidates[: max(1, min(16, int(max_candidates or 16)))]

        frames_input: list[dict[str, Any]] = []
        label_to_entry: dict[str, WebPoolEntry] = {}
        for idx, entry in enumerate(picked, start=1):
            label = f"C{idx:02d}"
            label_to_entry[label] = entry
            preview_url = (
                entry.asset.preview_frames[0]
                if entry.asset.preview_frames
                else str(entry.asset.thumbnail_url or "")
            )
            frames_input.append({
                "path_or_url": preview_url,
                "label": label,
                "source_ref": entry.asset.id,
            })

        try:
            manifest = await generate_frames_contact_sheet(
                frames_input,
                title="web_pool_preview_triage",
                cols=4,
                rows=min(4, max(1, (len(frames_input) + 3) // 4)),
                max_pages=1,
                cell_width=240,
                cell_height=135,
                policy=self.policy,
                workspace_root=workspace_root,
                http_client=http_client,
            )
            self.preview_grid_manifests.append({
                "manifest_path": manifest.manifest_path,
                "page_count": len(manifest.pages),
                "total_cells": manifest.total_cells,
            })
        except Exception as exc:  # noqa: BLE001 — 预览拼图失败不阻断选材
            logger.debug("WebCandidatePool 预览网格拼图失败（跳过初筛）: %s", exc)
            return {"triaged": 0, "rejected": 0, "skipped": f"grid_error:{exc}"}

        if vision_service is None:
            from clipwright.services.vision import VisionService
            vision_service = VisionService()

        try:
            scores = await vision_service.triage_preview_grid(
                manifest,
                scene_intent=scene_intent,
                exclusions=exclusions or [],
                policy=self.policy,
            )
        except Exception as exc:  # noqa: BLE001
            logger.debug("WebCandidatePool VLM 预览初筛失败（跳过）: %s", exc)
            return {"triaged": 0, "rejected": 0, "skipped": f"vision_error:{exc}"}

        triaged = 0
        rejected = 0
        for row in scores:
            lbl = str(row.get("label") or "").strip().upper()
            entry = label_to_entry.get(lbl)
            if entry is None:
                continue
            triaged += 1
            try:
                sc = float(row.get("score", 0.5))
            except (TypeError, ValueError):
                sc = 0.5
            entry.preview_grid_score = max(0.0, min(1.0, sc))
            if row.get("keep") is False or sc < 0.25:
                entry.rejected = True
                entry.preview_rejection_reason = str(row.get("reason") or "preview_triage_rejected")
                rejected += 1

        return {"triaged": triaged, "rejected": rejected, "skipped": ""}

    def score_entry_for_scene(
        self,
        entry: WebPoolEntry,
        scene: dict[str, Any],
        *,
        scene_need: MaterialNeed | None = None,
        scene_queries: list[str] | None = None,
    ) -> tuple[float, dict[str, bool]]:
        """计算单个共享池候选对指定场景的综合评分与一致性标记（WEB-02 & WEB-03）。"""
        asset = entry.asset
        scene_tokens = _tokenize(
            scene.get("title"),
            scene.get("keywords"),
            scene.get("description"),
            scene_queries or [],
            scene_need.must_show if scene_need else [],
        )
        asset_tokens = _tokenize(
            asset.title, asset.tags, entry.matched_queries,
        )
        excl_tokens = _tokenize(scene_need.exclusions if scene_need else [])

        # 1. 语义匹配分 (0..1)
        if scene_tokens and asset_tokens:
            overlap = len(scene_tokens & asset_tokens)
            sem_score = min(1.0, overlap / max(1, min(len(scene_tokens), 4)))
        else:
            sem_score = 0.35

        # 排除词命中严重惩罚
        excl_penalty = 0.45 if (excl_tokens and (excl_tokens & asset_tokens)) else 0.0

        # 2. 画幅方向一致性
        orient = asset.orientation or infer_orientation(asset.width, asset.height)
        orient_mismatch = False
        orient_delta = 0.0
        if self.target_orientation and orient:
            if orient == self.target_orientation:
                orient_delta = 0.18
            elif orient != "square":
                orient_delta = -0.24
                orient_mismatch = True

        # 3. 时长适配性
        dur_delta = 0.0
        try:
            target_dur = float(scene.get("duration_sec") or 0.0)
        except (TypeError, ValueError):
            target_dur = 0.0
        if str(asset.type) == str(MaterialType.VIDEO.value) and target_dur > 0 and asset.duration_sec:
            if asset.duration_sec >= target_dur:
                dur_delta = 0.07
            elif asset.duration_sec < target_dur * 0.45:
                dur_delta = -0.10

        # 4. 色调/氛围连贯性
        mood_delta = 0.0
        if asset.avg_color and self.persona_style:
            luma, temp = _hex_luma_and_temp(asset.avg_color)
            luma_pref, temp_pref = _mood_preference_from_style(self.persona_style)
            if luma is not None:
                if (luma_pref == "dark" and luma <= 0.42) or (luma_pref == "bright" and luma >= 0.58):
                    mood_delta += 0.05
                elif (luma_pref == "dark" and luma >= 0.78) or (luma_pref == "bright" and luma <= 0.22):
                    mood_delta -= 0.05
            if temp_pref != "any" and temp != "neutral":
                mood_delta += 0.05 if temp == temp_pref else -0.05

        # 5. 媒体类型偏好：动态视频优先，静图降权并标注需 Ken Burns
        needs_kb = str(asset.type) == str(MaterialType.IMAGE.value)
        media_delta = -0.14 if needs_kb else 0.05

        # 6. 预览网格初筛分融合
        preview_delta = (
            0.25 * (entry.preview_grid_score - 0.5)
            if entry.preview_grid_score is not None
            else 0.0
        )

        total = (
            0.45 * sem_score
            + 0.30 * float(entry.base_score or 0.6)
            + orient_delta
            + dur_delta
            + mood_delta
            + media_delta
            + preview_delta
            - excl_penalty
        )
        return round(max(0.0, min(1.0, total)), 4), {
            "orientation_mismatch": orient_mismatch,
            "needs_ken_burns": needs_kb,
        }

    def allocate_globally(
        self,
        scenes: Sequence[dict[str, Any]],
        *,
        eligible_scene_indices: Sequence[int],
        scene_needs: Sequence[MaterialNeed] | None = None,
        per_scene_queries: Sequence[list[str] | None] | None = None,
        top_k_per_scene: int = 4,
    ) -> dict[int, list[dict[str, Any]]]:
        """全片跨场景全局分配：优先不重复、邻近场景零重复、保留多条备选用于下载失败回退。"""
        active_entries = [e for e in self.entries.values() if not e.rejected]
        for e in active_entries:
            e.assigned_scene_indices.clear()

        if not active_entries or not eligible_scene_indices:
            return {idx: [] for idx in eligible_scene_indices}

        # 1. 计算全量二维评分矩阵 (scene_idx -> sorted [(score, entry, flags)])
        matrix: dict[int, list[tuple[float, WebPoolEntry, dict[str, bool]]]] = {}
        for s_idx in eligible_scene_indices:
            scene = scenes[s_idx]
            need = scene_needs[s_idx] if (scene_needs and s_idx < len(scene_needs)) else None
            sq = per_scene_queries[s_idx] if (per_scene_queries and s_idx < len(per_scene_queries)) else None
            scored_list = []
            for entry in active_entries:
                sc, flags = self.score_entry_for_scene(
                    entry, scene, scene_need=need, scene_queries=sq,
                )
                scored_list.append((sc, entry, flags))
            scored_list.sort(key=lambda x: (-x[0], x[1].pool_key))
            matrix[s_idx] = scored_list

        # 2. 全局去重主分配：按最高匹配边优先分配，已用素材尽量不再分给其他场景
        primary_choice: dict[int, tuple[float, WebPoolEntry, dict[str, bool], bool]] = {}
        used_keys: set[str] = set()
        remaining = set(eligible_scene_indices)

        # 第一轮：按全局最优未占用边贪心分配
        while remaining:
            best_pair = None
            for s_idx in sorted(remaining):
                for sc, entry, flags in matrix[s_idx]:
                    if entry.pool_key in used_keys:
                        continue
                    cand = (sc, s_idx, entry, flags)
                    if best_pair is None or cand[0] > best_pair[0]:
                        best_pair = cand
                    break  # 已按分降序，首条未占用即该场最高
            if best_pair is None:
                break
            sc, s_idx, entry, flags = best_pair
            primary_choice[s_idx] = (sc, entry, flags, False)
            used_keys.add(entry.pool_key)
            entry.assigned_scene_indices.append(s_idx)
            remaining.remove(s_idx)

        # 第二轮兜底（仅当池中独立素材数 < 场景数）：允许非相邻场景复用并显式标记 reused_across_scenes
        for s_idx in sorted(remaining):
            adj_keys = set()
            for neighbor in (s_idx - 1, s_idx + 1):
                if neighbor in primary_choice:
                    adj_keys.add(primary_choice[neighbor][1].pool_key)
            picked = None
            for sc, entry, flags in matrix[s_idx]:
                if entry.pool_key not in adj_keys:
                    picked = (sc, entry, flags, True)
                    break
            if picked is None and matrix[s_idx]:
                sc, entry, flags = matrix[s_idx][0]
                picked = (sc, entry, flags, True)
            if picked is not None:
                primary_choice[s_idx] = picked
                picked[1].assigned_scene_indices.append(s_idx)

        # 3. 组装每场最终 suggested_assets（主选 + 未被他场主占优先的备选）
        allocations: dict[int, list[dict[str, Any]]] = {}
        for s_idx in eligible_scene_indices:
            rows: list[dict[str, Any]] = []
            seen_local: set[str] = set()
            if s_idx in primary_choice:
                sc, entry, flags, reused = primary_choice[s_idx]
                rows.append(entry.to_suggested_asset(
                    scene_score=sc,
                    orientation_mismatch=flags["orientation_mismatch"],
                    needs_ken_burns=flags["needs_ken_burns"],
                    reused_across_scenes=reused,
                ))
                seen_local.add(entry.pool_key)
            for sc, entry, flags in matrix[s_idx]:
                if len(rows) >= top_k_per_scene:
                    break
                if entry.pool_key in seen_local:
                    continue
                rows.append(entry.to_suggested_asset(
                    scene_score=sc,
                    orientation_mismatch=flags["orientation_mismatch"],
                    needs_ken_burns=flags["needs_ken_burns"],
                    reused_across_scenes=(entry.pool_key in used_keys),
                ))
                seen_local.add(entry.pool_key)
            allocations[s_idx] = rows

        return allocations

    async def refine_gaps(
        self,
        scenes: Sequence[dict[str, Any]],
        allocations: dict[int, list[dict[str, Any]]],
        *,
        media_type: str = "all",
        min_score: float = 0.45,
    ) -> int:
        """若首次建池后仍有缺口场景且预算允许，做最多 1 轮 page=2 补检（WEB-02）。"""
        if self.budget.max_refinement_rounds <= 0 or not self.budget.can_spend():
            return 0
        gap_scenes = [
            idx for idx, rows in allocations.items()
            if not rows or float(rows[0].get("score") or 0.0) < min_score
        ]
        if not gap_scenes:
            return 0

        added = 0
        for s_idx in gap_scenes[:4]:
            if not self.budget.can_spend():
                break
            qs = _scene_queries_fallback(scenes[s_idx], None)
            if not qs:
                continue
            added += await self._search_one_query(
                qs[0], cluster_id=f"refine_{s_idx}", media_type=media_type, top_k=6, page=2,
            )
        return added

    def build_license_manifest(
        self, allocations: dict[int, list[dict[str, Any]]]
    ) -> list[dict[str, Any]]:
        """汇总所有最终入片 Web 候选的版权与署名链（WEB-05）。"""
        seen: set[str] = set()
        manifest: list[dict[str, Any]] = []
        for s_idx in sorted(allocations.keys()):
            rows = allocations[s_idx]
            if not rows:
                continue
            primary = rows[0]
            aid = str(primary.get("asset_id") or primary.get("id") or "")
            if not aid or aid in seen:
                continue
            seen.add(aid)
            manifest.append({
                "asset_id": aid,
                "scene_index": s_idx,
                "source": primary.get("source", ""),
                "source_origin": primary.get("source_origin", "web_stock"),
                "author": primary.get("author", ""),
                "source_url": primary.get("source_url", ""),
                "license": primary.get("license", "") or "unknown（需人工确认授权）",
                "license_url": primary.get("license_url", ""),
                "attribution_required": bool(primary.get("attribution_required", False)),
            })
        return manifest

    def write_snapshot(
        self,
        allocations: dict[int, list[dict[str, Any]]],
        *,
        workspace_root: str | Path | None = None,
    ) -> dict[str, Any]:
        """写出任务级 Web 候选池快照（如提供 workspace_root 则落盘至 artifacts/web_candidate_pool.json）。"""
        license_manifest = self.build_license_manifest(allocations)
        snap = {
            "schema_version": 1,
            "policy_digest": self.policy.digest(),
            "target_orientation": self.target_orientation,
            "total_candidates": len(self.entries),
            "rejected_by_preview": sum(1 for e in self.entries.values() if e.rejected),
            "excluded_proof_scenes": list(self.excluded_proof_scenes),
            "clusters": [c.to_dict() for c in self.clusters],
            "budget": self.budget.to_dict(),
            "circuit_open_sources": web_rate_limit.open_sources(),
            "failures": list(self.failures),
            "preview_grid_manifests": list(self.preview_grid_manifests),
            "license_manifest": license_manifest,
        }
        if workspace_root:
            try:
                art_dir = Path(workspace_root) / "artifacts"
                art_dir.mkdir(parents=True, exist_ok=True)
                out_file = art_dir / "web_candidate_pool.json"
                out_file.write_text(
                    json.dumps(snap, ensure_ascii=False, indent=2), encoding="utf-8",
                )
                snap["snapshot_path"] = str(out_file)
            except OSError as exc:
                logger.warning("WebCandidatePool 快照写盘失败: %s", exc)
        return snap


def verify_downloaded_media(
    local_path: str | Path,
    *,
    min_duration_sec: float = 0.2,
) -> tuple[bool, dict[str, Any], str]:
    """下载后实文件校验（WEB-05）：用 ffprobe 验证非空、可解码、真实尺寸与时长。"""
    p = Path(str(local_path or ""))
    if not p.is_file():
        return False, {}, "文件不存在"
    try:
        size = p.stat().st_size
    except OSError as exc:
        return False, {}, f"读取文件大小失败: {exc}"
    if size <= 0:
        return False, {}, "文件为空（0 字节）"

    ext = p.suffix.lower()
    if ext in (".jpg", ".jpeg", ".png", ".webp", ".bmp", ".gif"):
        try:
            from PIL import Image
            with Image.open(p) as im:
                im.verify()
            with Image.open(p) as im2:
                w, h = im2.size
            return True, {"width": w, "height": h, "file_size": size, "kind": "image"}, ""
        except Exception as exc:  # noqa: BLE001
            return False, {}, f"图片文件损坏: {exc}"

    try:
        meta = probe_video_meta(p)
    except Exception as exc:  # noqa: BLE001
        return False, {}, f"视频文件损坏或无法解码: {exc}"

    dur = float(meta.get("duration_sec") or 0.0)
    if dur < min_duration_sec:
        return False, meta, f"视频时长不足 ({dur:.2f}s < {min_duration_sec:.2f}s)"
    if int(meta.get("width") or 0) <= 0 or int(meta.get("height") or 0) <= 0:
        return False, meta, "视频分辨率无效"
    return True, meta, ""


__all__ = [
    "WebSearchBudget",
    "QueryCluster",
    "WebPoolEntry",
    "WebCandidatePool",
    "build_web_search_plan",
    "verify_downloaded_media",
    "clear_web_pool_cache",
]

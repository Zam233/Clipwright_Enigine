"""素材理解、多路召回、时序复验与统一排名模块（M1-04 / M2-01..M2-05）。

将选材的关键决策抽成可单测的深模块：
- 从全片脚本、简报与权限策略提取结构化 ``MaterialNeed``；
- 优先解析用户显式引用、项目镜头索引与工作区图片（无外部源也正常工作）；
- 多路按名次倒数（RRF）融合，折叠同文件重叠副本，保留同文件不同动作窗口；
- 区分画面证据、语音证据、声音事件和推断，禁止仅凭口播或文件名冒充实证；
- 产出单一可解释的综合排名（``final_score`` + 1-based ``rank``）与有界缺口追踪。
"""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path
from typing import Any, Callable, Iterable, Sequence

from clipwright.schema.content import ContentIndex, format_shot_ref
from clipwright.schema.edit_material import (
    AvailabilityStatus,
    CandidateEvidence,
    MaterialGap,
    MaterialNeed,
    MaterialScopePolicy,
    NeedRole,
    SourceWindow,
    VerificationStatus,
    make_window_id,
    resolve_shot_window,
)
from clipwright.utils.timebase import TICKS_PER_SECOND, seconds_to_ticks, ticks_to_seconds

_CJK_RE = re.compile(r"[\u4e00-\u9fff]")
_LATIN_RE = re.compile(r"[a-zA-Z0-9]+")

_PROOF_HINTS = ("证明", "实测", "对比", "关闭", "开启", "故障", "结果", "数据", "测试", "proof", "verify", "compare")
_DEMO_HINTS = ("操作", "演示", "步骤", "设置", "点击", "展示", "demo", "tutorial", "step")
_REACTION_HINTS = ("反应", "表情", "采访", "口播", "说话", "人物", "reaction", "interview", "talking")
_AMBIENT_HINTS = ("空镜", "氛围", "风景", "城市", "环境", "过渡", "ambient", "broll", "scenery")

# 明确的反义词/状态冲突对（MAT-03：禁止把“开启防抖”冒充“关闭防抖”）
_OPPOSITE_PAIRS: tuple[tuple[str, str], ...] = (
    ("关闭", "开启"),
    ("关掉", "打开"),
    ("失败", "成功"),
    ("故障", "正常"),
    ("off", "on"),
    ("disabled", "enabled"),
    ("before", "after"),
)

#: 首轮实验预算默认值（可由配置/M0 校准覆盖）
DEFAULT_RETRIEVAL_BUDGET: dict[str, int] = {
    "max_per_channel": 8,
    "max_vision_windows": 6,
    "initial_frames_per_window": 3,
    "max_concurrent_downloads": 2,
    "max_reselect_per_gap": 1,
    "max_redispatch_per_gap": 1,
}


def _tokens(text: Any) -> set[str]:
    s = str(text or "").lower()
    toks = set(_LATIN_RE.findall(s))
    toks.update(_CJK_RE.findall(s))
    return toks


def infer_need_role(scene: dict[str, Any]) -> NeedRole:
    """根据场景字段确定性地推断素材语义角色（无 LLM 时的规则基线）。"""
    explicit = str(scene.get("material_role") or "").strip().lower()
    if explicit in ("proof", "demo", "reaction", "ambient", "illustration"):
        return explicit  # type: ignore[return-value]
    blob = " ".join([
        str(scene.get("title") or ""),
        str(scene.get("description") or ""),
        str(scene.get("voiceover_script") or ""),
        " ".join(str(k) for k in (scene.get("keywords") or [])),
    ]).lower()
    if any(h in blob for h in _PROOF_HINTS):
        return "proof"
    if any(h in blob for h in _DEMO_HINTS):
        return "demo"
    if any(h in blob for h in _REACTION_HINTS):
        return "reaction"
    if any(h in blob for h in _AMBIENT_HINTS):
        return "ambient"
    return "demo"


def build_scope_policy(
    explicit_policy: dict[str, Any] | MaterialScopePolicy | None = None,
    extra_params: dict[str, Any] | None = None,
    creative_brief: dict[str, Any] | None = None,
) -> MaterialScopePolicy:
    """从显式策略、任务参数与创作简报求最严交集（M1-03）。"""
    extra = dict(extra_params or {})
    brief = dict(creative_brief or {})
    project_id = str(
        extra.get("project_id")
        or extra.get("proceed_project_id")
        or (explicit_policy.get("project_id") if isinstance(explicit_policy, dict) else getattr(explicit_policy, "project_id", ""))
        or ""
    ).strip()

    mat_req = brief.get("material_requirements") if isinstance(brief.get("material_requirements"), dict) else {}
    brief_source = str(mat_req.get("source") or "").strip().lower()
    brief_project_only = bool(
        mat_req.get("project_only")
        or any(k in brief_source for k in ("本项目", "仅项目", "project_only", "project only"))
    )
    brief_local_only = bool(
        mat_req.get("local_only")
        or any(k in brief_source for k in ("仅本地", "离线", "local_only", "local only"))
    )

    raw_source_ids = extra.get("material_source_ids")
    allowed_sources: list[str] | None
    if isinstance(raw_source_ids, list):
        # 注意：此处区分 None（未配置）与显式列表；仅当用户显式传空且带 explicit_source_filter 时视为空集
        if len(raw_source_ids) == 0 and not extra.get("explicit_source_filter"):
            allowed_sources = None
        else:
            allowed_sources = [str(s) for s in raw_source_ids if str(s).strip()]
    else:
        allowed_sources = None

    env_policy = MaterialScopePolicy(
        project_id=project_id,
        project_only=bool(extra.get("project_only") or brief_project_only),
        local_only=bool(extra.get("local_only") or brief_local_only),
        allowed_project_ids=[project_id] if project_id and (extra.get("project_only") or brief_project_only) else [],
        allowed_source_ids=allowed_sources,
    )

    if explicit_policy is None:
        return env_policy
    parsed = (
        explicit_policy
        if isinstance(explicit_policy, MaterialScopePolicy)
        else MaterialScopePolicy.model_validate(explicit_policy)
    )
    if project_id and not parsed.project_id:
        parsed = parsed.model_copy(update={"project_id": project_id})
    return env_policy.intersect(parsed)


def extract_material_needs(
    scenes: Sequence[dict[str, Any]],
    *,
    scope_policy: MaterialScopePolicy | None = None,
    creative_brief: dict[str, Any] | None = None,
) -> list[MaterialNeed]:
    """从分镜列表提取结构化素材需求（M2-01）。"""
    base_scope = scope_policy or build_scope_policy(creative_brief=creative_brief)
    needs: list[MaterialNeed] = []
    for idx, scene in enumerate(scenes or []):
        if not isinstance(scene, dict):
            continue
        sid = str(scene.get("scene_id") or scene.get("id") or f"scene_{idx}")
        dur_sec = float(scene.get("duration_sec") or 3.0)
        min_dur = max(TICKS_PER_SECOND // 2, seconds_to_ticks(min(dur_sec, 1.5)))
        must_show: list[str] = []
        for field in ("must_show", "keywords"):
            val = scene.get(field)
            if isinstance(val, list):
                must_show.extend(str(x).strip() for x in val if str(x).strip())
            elif isinstance(val, str) and val.strip():
                must_show.append(val.strip())
        if not must_show and scene.get("title"):
            must_show.append(str(scene["title"]).strip())

        exclusions = [str(x).strip() for x in (scene.get("exclusions") or []) if str(x).strip()]
        # 针对明确的开关/状态对比需求自动提取反义排除词
        blob = " ".join(must_show + [str(scene.get("description") or "")])
        for pos, neg in _OPPOSITE_PAIRS:
            if pos in blob.lower() and neg not in blob.lower() and neg not in exclusions:
                exclusions.append(neg)
            elif neg in blob.lower() and pos not in blob.lower() and pos not in exclusions:
                exclusions.append(pos)

        explicit_refs = [str(r).strip() for r in (scene.get("material_refs") or []) if str(r).strip()]
        hard_locked = bool(scene.get("hard_locked") or scene.get("must_use_refs"))
        phrase_ids = [str(p) for p in (scene.get("phrase_ids") or []) if str(p).strip()]
        if not phrase_ids and scene.get("voiceover_script"):
            phrase_ids = [f"{sid}_p0"]

        needs.append(
            MaterialNeed(
                need_id=str(scene.get("need_id") or f"need_{sid}"),
                scene_ids=[sid],
                scene_indices=[idx],
                phrase_ids=phrase_ids,
                role=infer_need_role(scene),
                must_show=list(dict.fromkeys(must_show))[:8],
                exclusions=list(dict.fromkeys(exclusions))[:8],
                min_duration_ticks=min_dur,
                required=bool(scene.get("required", True)),
                hard_locked=hard_locked,
                explicit_refs=explicit_refs,
                scope=base_scope,
            )
        )
    return needs


def _window_overlap_ratio(a_in: int, a_out: int, b_in: int, b_out: int) -> float:
    dur_a = max(0, a_out - a_in)
    dur_b = max(0, b_out - b_in)
    if dur_a <= 0 or dur_b <= 0:
        return 0.0
    inter = max(0, min(a_out, b_out) - max(a_in, b_in))
    if inter <= 0:
        return 0.0
    union = dur_a + dur_b - inter
    return inter / union if union > 0 else 0.0


def recall_from_project_indexes(
    need: MaterialNeed,
    scene: dict[str, Any],
    indexes: Sequence[ContentIndex],
    *,
    policy: MaterialScopePolicy | None = None,
    max_hits: int = 8,
) -> tuple[list[dict[str, Any]], list[MaterialGap]]:
    """优先解析显式引用，再从项目镜头索引召回带真实时间窗与分模态证据的候选。"""
    eff_policy = policy or need.scope
    candidates: list[dict[str, Any]] = []
    gaps: list[MaterialGap] = []
    seen_window_ids: set[str] = set()

    def _resolve_file(idx: ContentIndex) -> str:
        p = str(getattr(idx, "asset_path", "") or "")
        if p and Path(p).is_file():
            return p
        return p

    # 1) 用户显式引用（最高优先级，精确解析子窗口）
    for ref in need.explicit_refs:
        res = resolve_shot_window(
            ref,
            indexes,
            policy=eff_policy,
            file_path_resolver=lambda idx: _resolve_file(idx) if Path(str(getattr(idx, "asset_path", "") or "")).is_file() else "",
        )
        if not res.ok or res.window is None:
            if need.hard_locked or ref.startswith("asset:"):
                gaps.append(
                    MaterialGap(
                        need_id=need.need_id,
                        scene_ids=list(need.scene_ids),
                        missing_action=" ".join(need.must_show[:3]),
                        min_duration_ticks=need.min_duration_ticks,
                        reason=res.error_code or "no_match",
                        tried_ids=[ref],
                        next_actions=["relink_or_reupload", "unlock_or_pick_alternative"],
                        fingerprint=gap_fingerprint(need, manifest_version="explicit"),
                        stage="material",
                        detail=res.detail,
                    )
                )
            continue

        win = res.window
        seen_window_ids.add(win.window_id)
        idx_obj = next((x for x in indexes if str(x.sha256).lower() == win.content_digest), None)
        shot_obj = None
        if idx_obj is not None:
            for s in idx_obj.shots:
                if format_shot_ref(idx_obj.sha256, s.index) == win.shot_ref:
                    shot_obj = s
                    break
        evidence = _extract_shot_evidence(shot_obj, win)
        candidates.append(
            _build_window_candidate_dict(
                need=need,
                window=win,
                title=getattr(idx_obj, "filename", "") or win.shot_ref,
                tags=list(getattr(getattr(shot_obj, "visual", None), "tags", []) or []),
                description=str(getattr(getattr(shot_obj, "visual", None), "description", "") or ""),
                source_name="project_explicit",
                channel="explicit",
                raw_score=1.0,
                evidence=evidence,
                verification="verified" if _has_visual_match(shot_obj, need) else "unverified",
                explicit_locked=need.hard_locked,
            )
        )

    # 2) 项目镜头索引多信号检索（严格区分视觉命中与仅语音命中）
    q_tokens = _tokens(" ".join(need.must_show + [str(scene.get("title") or ""), str(scene.get("description") or "")]))
    scored_shots: list[tuple[float, ContentIndex, Any, SourceWindow, list[CandidateEvidence], VerificationStatus]] = []
    for idx in indexes:
        asset_path = str(getattr(idx, "asset_path", "") or "")
        src_dur_ticks = seconds_to_ticks(float(idx.duration_sec or 0.0)) if idx.duration_sec else 0
        for shot in idx.shots:
            if shot.stats.is_black or shot.stats.is_white:
                continue
            t0 = seconds_to_ticks(max(0.0, float(shot.t0)))
            t1 = seconds_to_ticks(max(float(shot.t0), float(shot.t1)))
            if t1 <= t0:
                continue
            win = SourceWindow(
                project_id=eff_policy.project_id or str((idx.sources or {}).get("project_id") or ""),
                asset_id=str(idx.asset_id or idx.sha256[:12]),
                content_digest=str(idx.sha256).lower(),
                index_version=int(idx.index_version),
                shot_ref=format_shot_ref(idx.sha256, shot.index),
                local_path=asset_path,
                in_ticks=t0,
                out_ticks=t1,
                head_handle_ticks=t0,
                tail_handle_ticks=max(0, src_dur_ticks - t1) if src_dur_ticks else 0,
                source_duration_ticks=src_dur_ticks,
                fps=float(idx.fps or 30.0) if (idx.fps or 0) > 0 else 30.0,
            )
            if win.window_id in seen_window_ids:
                continue

            vis_text = " ".join([
                shot.visual.description,
                " ".join(shot.visual.tags),
                " ".join(shot.visual.objects),
                " ".join(shot.visual.actions),
            ])
            speech_text = str(shot.speech.text or "")
            vis_toks = _tokens(vis_text)
            speech_toks = _tokens(speech_text)

            vis_overlap = (len(q_tokens & vis_toks) / max(1, len(q_tokens))) if q_tokens else 0.0
            speech_overlap = (len(q_tokens & speech_toks) / max(1, len(q_tokens))) if q_tokens else 0.0
            # 反义词惩罚：画面明确出现被排除状态时降为 rejected
            vis_lower = vis_text.lower()
            has_opposite = any(ex.lower() in vis_lower for ex in need.exclusions if ex)

            # 无文本命中且非空查询时，不把纯黑盒静音镜混进来；仅在有视觉/语音命中时召回
            score = vis_overlap * 0.75 + speech_overlap * 0.25
            if q_tokens and score <= 0.0:
                continue
            if not q_tokens:
                score = 0.25

            evidence = _extract_shot_evidence(shot, win)
            if has_opposite:
                ver: VerificationStatus = "rejected"
            elif vis_overlap >= 0.25 and not (need.role == "proof" and not vis_text.strip()):
                ver = "verified"
            else:
                # 仅语音提到（vis_overlap == 0, speech_overlap > 0）→ 明确标为 unverified，绝不冒充已证实画面！
                ver = "unverified"

            scored_shots.append((round(score, 4), idx, shot, win, evidence, ver))

    scored_shots.sort(key=lambda row: (-row[0], row[3].window_id))
    for score, idx, shot, win, evidence, ver in scored_shots[:max_hits]:
        seen_window_ids.add(win.window_id)
        candidates.append(
            _build_window_candidate_dict(
                need=need,
                window=win,
                title=idx.filename or win.shot_ref,
                tags=list(shot.visual.tags or []),
                description=shot.visual.description or shot.speech.text or "",
                source_name="project_index",
                channel="project_shots",
                raw_score=score,
                evidence=evidence,
                verification=ver,
                explicit_locked=False,
            )
        )

    return candidates, gaps


def recall_from_image_assets(
    need: MaterialNeed,
    scene: dict[str, Any],
    image_assets: Sequence[dict[str, Any]],
    *,
    max_hits: int = 4,
) -> list[dict[str, Any]]:
    """从工作区/阶段注入的图片资产召回候选（无外部源时依然生效，M1-04）。"""
    q_tokens = _tokens(" ".join(need.must_show + [str(scene.get("title") or ""), str(scene.get("description") or "")]))
    out: list[tuple[float, dict[str, Any]]] = []
    for raw in image_assets or []:
        if not isinstance(raw, dict):
            continue
        path = str(raw.get("path") or raw.get("local_path") or "").strip()
        if not path:
            continue
        aid = str(raw.get("asset_id") or Path(path).stem)
        tags = [str(t) for t in (raw.get("tags") or []) if str(t).strip()]
        desc = str(raw.get("description") or raw.get("title") or aid)
        toks = _tokens(" ".join(tags + [desc, Path(path).stem]))
        overlap = (len(q_tokens & toks) / max(1, len(q_tokens))) if q_tokens else 0.3
        # 无外部源时，即便文件名无语义重叠，也以低分保留图片作为可用说明性备选
        score = max(0.15, round(overlap, 4))
        win_id = make_window_id(
            project_id=need.scope.project_id,
            asset_id=aid,
            content_digest=hashlib.sha256(path.encode("utf-8")).hexdigest(),
            index_version=1,
            in_ticks=0,
            out_ticks=max(need.min_duration_ticks, 3 * TICKS_PER_SECOND),
        )
        ev = [
            CandidateEvidence(
                kind="filename" if not raw.get("description") else "visual",
                t0_ticks=0,
                t1_ticks=max(need.min_duration_ticks, 3 * TICKS_PER_SECOND),
                confidence=None if not raw.get("description") else min(1.0, score),
                source="workspace_image_assets",
                summary=desc[:120],
            ).model_dump(mode="json")
        ]
        out.append(
            (
                score,
                {
                    "asset_id": aid,
                    "window_id": win_id,
                    "shot_ref": "",
                    "title": desc,
                    "type": "image",
                    "local_path": path,
                    "url": "",
                    "duration_sec": max(3.0, ticks_to_seconds(need.min_duration_ticks)),
                    "source_in_sec": 0.0,
                    "source_out_sec": max(3.0, ticks_to_seconds(need.min_duration_ticks)),
                    "source_in_ticks": 0,
                    "source_out_ticks": max(need.min_duration_ticks, 3 * TICKS_PER_SECOND),
                    "tags": tags,
                    "source": "workspace_image",
                    "channel": "project_images",
                    "score": score,
                    "evidence": ev,
                    "verification": "unverified",
                    "availability": "ready" if Path(path).is_file() else "removed",
                    "rights": {"license": "project_owned", "verified": True},
                },
            )
        )
    out.sort(key=lambda item: (-item[0], str(item[1].get("window_id") or "")))
    return [row for _, row in out[:max_hits]]


def _extract_shot_evidence(shot: Any, win: SourceWindow) -> list[dict[str, Any]]:
    evidence: list[dict[str, Any]] = []
    if shot is None:
        return evidence
    if getattr(shot.visual, "description", "") or getattr(shot.visual, "tags", []):
        ev_src = str((shot.evidence or {}).get("visual.tags") or (shot.evidence or {}).get("visual") or "content_index")
        kind = "filename" if ev_src == "filename" else "visual"
        conf = (shot.confidence or {}).get("visual.tags")
        evidence.append(
            CandidateEvidence(
                kind=kind,  # type: ignore[arg-type]
                t0_ticks=win.in_ticks,
                t1_ticks=win.out_ticks,
                confidence=float(conf) if conf is not None else None,
                source=ev_src,
                summary=(shot.visual.description or "/".join(shot.visual.tags[:4]))[:160],
            ).model_dump(mode="json")
        )
    if getattr(shot.speech, "text", ""):
        conf = (shot.confidence or {}).get("speech")
        evidence.append(
            CandidateEvidence(
                kind="transcript",
                t0_ticks=win.in_ticks,
                t1_ticks=win.out_ticks,
                confidence=float(conf) if conf is not None else None,
                source=str((shot.evidence or {}).get("speech") or "transcript"),
                summary=str(shot.speech.text)[:160],
            ).model_dump(mode="json")
        )
    if getattr(shot, "audio_events", None):
        kinds = sorted({str(e.get("kind") or "") for e in shot.audio_events if isinstance(e, dict) and e.get("kind")})
        if kinds:
            evidence.append(
                CandidateEvidence(
                    kind="audio_event",
                    t0_ticks=win.in_ticks,
                    t1_ticks=win.out_ticks,
                    confidence=None,
                    source="short_term_rms",
                    summary=f"audio_energy:{','.join(kinds)}",
                ).model_dump(mode="json")
            )
    return evidence


def _has_visual_match(shot: Any, need: MaterialNeed) -> bool:
    if shot is None:
        return False
    vis = " ".join([
        str(shot.visual.description or ""),
        " ".join(shot.visual.tags or []),
        " ".join(shot.visual.objects or []),
        " ".join(shot.visual.actions or []),
    ])
    if not vis.strip():
        return False
    q = _tokens(" ".join(need.must_show))
    if not q:
        return True
    return bool(q & _tokens(vis))


def _build_window_candidate_dict(
    *,
    need: MaterialNeed,
    window: SourceWindow,
    title: str,
    tags: list[str],
    description: str,
    source_name: str,
    channel: str,
    raw_score: float,
    evidence: list[dict[str, Any]],
    verification: VerificationStatus,
    explicit_locked: bool,
) -> dict[str, Any]:
    avail: AvailabilityStatus = "ready"
    if window.local_path and not Path(window.local_path).is_file():
        avail = "removed"
    return {
        "need_id": need.need_id,
        "asset_id": window.asset_id,
        "window_id": window.window_id,
        "shot_ref": window.shot_ref,
        "content_digest": window.content_digest,
        "index_version": window.index_version,
        "title": title,
        "description": description,
        "type": "video",
        "local_path": window.local_path,
        "url": "",
        "duration_sec": round(ticks_to_seconds(window.duration_ticks), 3),
        "source_duration_sec": round(ticks_to_seconds(window.source_duration_ticks), 3),
        "source_in_sec": round(window.in_sec, 6),
        "source_out_sec": round(window.out_sec, 6),
        "source_in_ticks": window.in_ticks,
        "source_out_ticks": window.out_ticks,
        "head_handle_ticks": window.head_handle_ticks,
        "tail_handle_ticks": window.tail_handle_ticks,
        "tags": tags,
        "source": source_name,
        "channel": channel,
        "score": round(raw_score, 4),
        "evidence": evidence,
        "verification": verification,
        "availability": avail,
        "rights": {"license": "project_owned", "verified": True},
        "explicit_locked": explicit_locked,
    }


def fuse_and_deduplicate_candidates(
    channels: dict[str, Sequence[dict[str, Any]]],
    *,
    rrf_k: int = 30,
    max_per_channel: int = 8,
    max_total: int = 15,
    overlap_dedup_threshold: float = 0.7,
) -> list[dict[str, Any]]:
    """多路按名次倒数（RRF）融合并折叠重叠副本，保留同文件不同动作窗口（M2-02）。

    排序与折叠完全确定性，交换来源顺序不改变同分候选次序。
    """
    channel_weight = {
        "explicit": 4.0,
        "project_shots": 2.0,
        "project_visual_vec": 1.8,
        "project_semantic": 1.6,
        "project_images": 1.4,
        "local_sources": 1.3,
        "external_sources": 1.0,
    }
    fused: list[dict[str, Any]] = []

    def _ident_key(item: dict[str, Any]) -> str:
        return str(item.get("content_digest") or item.get("asset_id") or item.get("local_path") or item.get("url") or "")

    def _range_ticks(item: dict[str, Any]) -> tuple[int, int]:
        if item.get("source_out_ticks"):
            return int(item.get("source_in_ticks") or 0), int(item.get("source_out_ticks") or 0)
        in_s = float(item.get("source_in_sec") or 0.0)
        out_s = float(item.get("source_out_sec") or item.get("duration_sec") or 0.0)
        t0 = seconds_to_ticks(max(0.0, in_s))
        t1 = seconds_to_ticks(max(in_s, out_s))
        return t0, t1

    # 按渠道名排序迭代，确保输入字典顺序变化不影响结果
    for ch_name in sorted(channels.keys()):
        rows = list(channels[ch_name] or [])[:max_per_channel]
        w = channel_weight.get(ch_name, 1.0)
        for rank_idx, raw in enumerate(rows, start=1):
            item = dict(raw)
            rrf_gain = w / float(rrf_k + rank_idx)
            ik = _ident_key(item)
            t0, t1 = _range_ticks(item)

            merged = False
            for existing in fused:
                if _ident_key(existing) != ik or not ik:
                    continue
                e0, e1 = _range_ticks(existing)
                # 同一文件：只有时间窗高度重叠（或均无窗同资产）才折叠；不同动作窗口独立保留！
                both_zero = (t1 <= t0 and e1 <= e0)
                if both_zero or _window_overlap_ratio(t0, t1, e0, e1) >= overlap_dedup_threshold:
                    existing["_rrf_score"] = float(existing.get("_rrf_score") or 0.0) + rrf_gain
                    sources = list(existing.get("channels") or [existing.get("channel") or ""])
                    if ch_name not in sources:
                        sources.append(ch_name)
                    existing["channels"] = [s for s in sources if s]
                    # 保留更高优先级的验证状态与证据
                    if existing.get("verification") != "verified" and item.get("verification") == "verified":
                        existing["verification"] = "verified"
                    if item.get("explicit_locked"):
                        existing["explicit_locked"] = True
                    existing_ev = list(existing.get("evidence") or [])
                    existing_ev.extend(item.get("evidence") or [])
                    existing["evidence"] = existing_ev[:8]
                    merged = True
                    break
            if not merged:
                item["_rrf_score"] = rrf_gain
                item["channels"] = [ch_name]
                fused.append(item)

    fused.sort(
        key=lambda x: (
            -1 if x.get("explicit_locked") else 0,
            -round(float(x.get("_rrf_score") or 0.0), 8),
            str(x.get("window_id") or x.get("shot_ref") or x.get("asset_id") or x.get("url") or ""),
        )
    )
    return fused[:max_total]


def verify_and_rank_candidates(
    candidates: Sequence[dict[str, Any]],
    need: MaterialNeed,
    *,
    pref_orientation: str = "landscape",
    persona_style_keywords: Sequence[str] = (),
    temporal_verifier: Callable[[dict[str, Any], MaterialNeed], tuple[VerificationStatus, float | None, str]] | None = None,
    local_only: bool = False,
    max_vision_windows: int = 6,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """统一筛除不可用/反义项、执行有界时序复验并输出唯一排名（M1-04 / M2-03 / M2-04）。

    返回 ``(ranked_usable, excluded_items)``。
    """
    usable: list[dict[str, Any]] = []
    excluded: list[dict[str, Any]] = []
    vision_used = 0
    style_tokens = _tokens(" ".join(persona_style_keywords))

    for raw in candidates or []:
        item = dict(raw)
        avail = str(item.get("availability") or "ready")
        if avail in ("removed", "failed"):
            item["excluded_reason"] = f"availability:{avail}"
            excluded.append(item)
            continue

        dur_sec = float(item.get("duration_sec") or 0.0)
        if item.get("source_out_ticks") and item.get("source_in_ticks") is not None:
            dur_ticks = max(0, int(item["source_out_ticks"]) - int(item["source_in_ticks"]))
        else:
            dur_ticks = seconds_to_ticks(max(0.0, dur_sec))
        if dur_ticks > 0 and dur_ticks < need.min_duration_ticks and not item.get("explicit_locked") and item.get("type") != "image":
            item["excluded_reason"] = "too_short"
            excluded.append(item)
            continue

        # 授权校验
        rights = item.get("rights") if isinstance(item.get("rights"), dict) else {}
        if rights.get("denied"):
            item["excluded_reason"] = "rights_unconfirmed"
            excluded.append(item)
            continue

        # 反义内容过滤（已标记 rejected 的直接淘汰）
        ver: VerificationStatus = item.get("verification") or "unverified"
        if ver == "rejected":
            item["excluded_reason"] = "opposite_content"
            excluded.append(item)
            continue

        # 有界时序视觉复验（仅本地模式不调用云端复验器）
        verifier_score: float | None = None
        if (
            temporal_verifier is not None
            and not local_only
            and vision_used < max_vision_windows
            and ver != "verified"
        ):
            vision_used += 1
            try:
                v_status, v_score, v_summary = temporal_verifier(item, need)
                ver = v_status
                verifier_score = v_score
                if v_summary:
                    ev_list = list(item.get("evidence") or [])
                    ev_list.append(
                        CandidateEvidence(
                            kind="visual" if v_status == "verified" else "inferred",
                            t0_ticks=int(item.get("source_in_ticks") or 0),
                            t1_ticks=int(item.get("source_out_ticks") or dur_ticks),
                            confidence=v_score,
                            source="temporal_verifier",
                            summary=v_summary[:160],
                        ).model_dump(mode="json")
                    )
                    item["evidence"] = ev_list
            except Exception:  # noqa: BLE001 — 复验器失败记为 unverified，不编造 0.5
                ver = "unverified"
                verifier_score = None

        if ver == "rejected":
            item["verification"] = "rejected"
            item["excluded_reason"] = "opposite_content"
            excluded.append(item)
            continue

        # MAT-03：实证角色不能仅靠语音或文件名晋升为 verified
        evidence_list = item.get("evidence") or []
        has_visual_ev = any(
            isinstance(e, dict) and e.get("kind") == "visual"
            for e in evidence_list
        )
        if need.role == "proof" and not has_visual_ev and ver == "verified":
            ver = "unverified"

        item["verification"] = ver

        # 计算可解释的综合分（score_parts 缺失为 None，不伪造 0.5）
        rrf_norm = min(1.0, float(item.get("_rrf_score") or 0.0) * 15.0)
        evidence_score: float | None = (
            verifier_score
            if verifier_score is not None
            else (0.9 if ver == "verified" else (0.45 if has_visual_ev else None))
        )
        duration_fit = 1.0 if dur_ticks >= need.min_duration_ticks or item.get("type") == "image" else 0.5

        res_str = str(item.get("resolution") or "")
        orient_score: float | None = None
        if "x" in res_str:
            try:
                rw, rh = [int(p) for p in res_str.lower().split("x")[:2]]
                if rw > 0 and rh > 0:
                    orient = "landscape" if rw >= rh else "portrait"
                    orient_score = 1.0 if orient == pref_orientation else 0.35
            except ValueError:
                orient_score = None

        item_tokens = _tokens(" ".join(list(item.get("tags") or []) + [str(item.get("title") or "")]))
        style_score: float | None = (
            round(len(style_tokens & item_tokens) / max(1, len(style_tokens)), 4)
            if style_tokens
            else None
        )

        # 内容与证据优先，长度/方向/风格次之
        base_ev = evidence_score if evidence_score is not None else 0.3
        final_score = (
            base_ev * 0.50
            + rrf_norm * 0.25
            + duration_fit * 0.10
            + (orient_score if orient_score is not None else 0.5) * 0.08
            + (style_score if style_score is not None else 0.5) * 0.07
        )
        if item.get("explicit_locked"):
            final_score = max(final_score, 0.99)
        if ver == "verified":
            final_score = min(1.0, final_score + 0.05)

        item["score_parts"] = {
            "evidence": round(evidence_score, 4) if evidence_score is not None else None,
            "rrf": round(rrf_norm, 4),
            "duration_fit": round(duration_fit, 4),
            "orientation": round(orient_score, 4) if orient_score is not None else None,
            "style": style_score,
        }
        item["final_score"] = round(final_score, 4)
        item["score"] = item["final_score"]
        item.pop("_rrf_score", None)
        usable.append(item)

    usable.sort(
        key=lambda x: (
            -1 if x.get("explicit_locked") else 0,
            -float(x.get("final_score") or 0.0),
            str(x.get("window_id") or x.get("shot_ref") or x.get("asset_id") or x.get("url") or ""),
        )
    )
    for rank, item in enumerate(usable, start=1):
        item["rank"] = rank
    return usable, excluded


def gap_fingerprint(
    need: MaterialNeed,
    *,
    manifest_version: str = "",
) -> str:
    """按需求、策略与素材清单版本生成稳定缺口指纹（M2-05）。"""
    payload = {
        "need_id": need.need_id,
        "must_show": sorted(need.must_show),
        "exclusions": sorted(need.exclusions),
        "role": need.role,
        "min_duration_ticks": need.min_duration_ticks,
        "policy": need.scope.digest(),
        "manifest": str(manifest_version or ""),
    }
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


class GapBudgetTracker:
    """同一未变化缺口的有界补搜与定向重派计数器（支持跨续跑序列化）。"""

    def __init__(
        self,
        state: dict[str, dict[str, int]] | None = None,
        *,
        max_reselect: int = 1,
        max_redispatch: int = 1,
    ) -> None:
        self._counts: dict[str, dict[str, int]] = {
            str(k): {"reselect": int(v.get("reselect", 0)), "redispatch": int(v.get("redispatch", 0))}
            for k, v in (state or {}).items()
            if isinstance(v, dict)
        }
        self.max_reselect = max(0, int(max_reselect))
        self.max_redispatch = max(0, int(max_redispatch))

    def can_reselect(self, fp: str) -> bool:
        return int(self._counts.get(fp, {}).get("reselect", 0)) < self.max_reselect

    def record_reselect(self, fp: str) -> int:
        row = self._counts.setdefault(fp, {"reselect": 0, "redispatch": 0})
        row["reselect"] += 1
        return row["reselect"]

    def can_redispatch(self, fp: str) -> bool:
        return int(self._counts.get(fp, {}).get("redispatch", 0)) < self.max_redispatch

    def record_redispatch(self, fp: str) -> int:
        row = self._counts.setdefault(fp, {"reselect": 0, "redispatch": 0})
        row["redispatch"] += 1
        return row["redispatch"]

    def to_dict(self) -> dict[str, dict[str, int]]:
        return {k: dict(v) for k, v in self._counts.items()}


# ── 向量多路召回（CLIP 视觉向量 + BGE 文本向量，离线安全降级） ────


def recall_vector_channels(
    need: MaterialNeed,
    scene: dict[str, Any],
    indexes: Sequence[ContentIndex],
    *,
    policy: MaterialScopePolicy | None = None,
    max_hits: int = 8,
    min_visual_score: float = 0.22,
) -> dict[str, list[dict[str, Any]]]:
    """从项目索引提取视觉向量（CLIP）与文本语义向量（BGE）两路候选，供 RRF 并行融合。

    任一本地向量模型不可用或索引未携带向量时返回空列表，不抛异常、不触发外网下载。
    """
    eff_policy = policy or need.scope
    query = " ".join(
        part for part in (
            " ".join(need.must_show),
            str(scene.get("title") or ""),
            str(scene.get("description") or ""),
        )
        if part.strip()
    ).strip()
    out: dict[str, list[dict[str, Any]]] = {"project_visual_vec": [], "project_semantic": []}
    if not query or not indexes:
        return out

    # 1) 视觉向量通道（CLIP/SigLIP）
    try:
        from clipwright.services import content_semantic as sem

        have_vis: list[tuple[ContentIndex, Any]] = []
        for idx in indexes:
            for shot in getattr(idx, "shots", []) or []:
                if (getattr(shot, "embeddings", None) or {}).get(sem.VISUAL_MODALITY):
                    have_vis.append((idx, shot))
        if have_vis:
            scores = sem.semantic_scores(query, [s for _, s in have_vis]) or {}
            ranked_vis: list[tuple[float, ContentIndex, Any]] = []
            for pos, score in scores.items():
                if float(score) >= min_visual_score and 0 <= int(pos) < len(have_vis):
                    idx_obj, shot_obj = have_vis[int(pos)]
                    ranked_vis.append((float(score), idx_obj, shot_obj))
            ranked_vis.sort(key=lambda r: (-r[0], str(r[1].sha256), int(r[2].index)))
            for score, idx_obj, shot_obj in ranked_vis[:max_hits]:
                t0 = seconds_to_ticks(max(0.0, float(shot_obj.t0)))
                t1 = seconds_to_ticks(max(float(shot_obj.t0), float(shot_obj.t1)))
                if t1 <= t0:
                    continue
                src_dur = seconds_to_ticks(float(idx_obj.duration_sec or 0.0)) if idx_obj.duration_sec else 0
                win = SourceWindow(
                    project_id=eff_policy.project_id or str((idx_obj.sources or {}).get("project_id") or ""),
                    asset_id=str(idx_obj.asset_id or idx_obj.sha256[:12]),
                    content_digest=str(idx_obj.sha256).lower(),
                    index_version=int(idx_obj.index_version),
                    shot_ref=format_shot_ref(idx_obj.sha256, shot_obj.index),
                    local_path=str(getattr(idx_obj, "asset_path", "") or ""),
                    in_ticks=t0,
                    out_ticks=t1,
                    head_handle_ticks=t0,
                    tail_handle_ticks=max(0, src_dur - t1) if src_dur else 0,
                    source_duration_ticks=src_dur,
                    fps=float(idx_obj.fps or 30.0) if (idx_obj.fps or 0) > 0 else 30.0,
                )
                ev = _extract_shot_evidence(shot_obj, win) + [
                    CandidateEvidence(
                        kind="visual",
                        t0_ticks=t0,
                        t1_ticks=t1,
                        confidence=min(1.0, max(0.0, score)),
                        source="visual_vector",
                        summary=f"clip_sim={score:.3f}",
                    ).model_dump(mode="json")
                ]
                out["project_visual_vec"].append(
                    _build_window_candidate_dict(
                        need=need,
                        window=win,
                        title=idx_obj.filename or win.shot_ref,
                        tags=list(shot_obj.visual.tags or []),
                        description=shot_obj.visual.description or "",
                        source_name="project_visual_vec",
                        channel="project_visual_vec",
                        raw_score=score,
                        evidence=ev,
                        verification="unverified",
                        explicit_locked=False,
                    )
                )
    except Exception:  # noqa: BLE001 — 本地视觉向量不可用时静默降级
        pass

    # 2) 文本语义向量通道（content_query.search_shots）
    try:
        from clipwright.services import content_query as cq

        hits = cq.search_shots(
            list(indexes),
            query,
            top_k=max_hits,
            use_embeddings=True,
            use_visual=False,
        )
        for hit in hits or []:
            sha_prefix = str(hit.get("sha256") or "")
            shot_idx = int(hit.get("shot_index", -1))
            idx_obj = next((x for x in indexes if str(x.sha256).startswith(sha_prefix)), None)
            if idx_obj is None:
                continue
            shot_obj = next((s for s in idx_obj.shots if int(s.index) == shot_idx), None)
            if shot_obj is None:
                continue
            t0 = seconds_to_ticks(max(0.0, float(shot_obj.t0)))
            t1 = seconds_to_ticks(max(float(shot_obj.t0), float(shot_obj.t1)))
            if t1 <= t0:
                continue
            src_dur = seconds_to_ticks(float(idx_obj.duration_sec or 0.0)) if idx_obj.duration_sec else 0
            win = SourceWindow(
                project_id=eff_policy.project_id or str((idx_obj.sources or {}).get("project_id") or ""),
                asset_id=str(idx_obj.asset_id or idx_obj.sha256[:12]),
                content_digest=str(idx_obj.sha256).lower(),
                index_version=int(idx_obj.index_version),
                shot_ref=format_shot_ref(idx_obj.sha256, shot_obj.index),
                local_path=str(getattr(idx_obj, "asset_path", "") or ""),
                in_ticks=t0,
                out_ticks=t1,
                head_handle_ticks=t0,
                tail_handle_ticks=max(0, src_dur - t1) if src_dur else 0,
                source_duration_ticks=src_dur,
                fps=float(idx_obj.fps or 30.0) if (idx_obj.fps or 0) > 0 else 30.0,
            )
            ev = _extract_shot_evidence(shot_obj, win)
            out["project_semantic"].append(
                _build_window_candidate_dict(
                    need=need,
                    window=win,
                    title=idx_obj.filename or win.shot_ref,
                    tags=list(shot_obj.visual.tags or []),
                    description=shot_obj.visual.description or shot_obj.speech.text or "",
                    source_name="project_semantic",
                    channel="project_semantic",
                    raw_score=float(hit.get("score") or 0.0),
                    evidence=ev,
                    verification="unverified",
                    explicit_locked=False,
                )
            )
    except Exception:  # noqa: BLE001
        pass

    return out


# ── LLM 全片需求拆解（M2-01）与多帧时序复验（M2-03） ──────────────


async def extract_material_needs_with_llm(
    scenes: Sequence[dict[str, Any]],
    *,
    project_indexes: Sequence[ContentIndex] = (),
    scope_policy: MaterialScopePolicy | None = None,
    creative_brief: dict[str, Any] | None = None,
    llm: Any = None,
) -> tuple[list[MaterialNeed], dict[str, Any]]:
    """通读全片脚本与全库素材总览，用 LLM 细化每场语义角色、必现动作与排除项。

    仅本地模式或 LLM 不可用时无缝回退确定性基线，返回 ``(needs, meta)``。
    """
    baseline = extract_material_needs(
        scenes,
        scope_policy=scope_policy,
        creative_brief=creative_brief,
    )
    eff_policy = scope_policy or build_scope_policy(creative_brief=creative_brief)
    if eff_policy.local_only or llm is None or not baseline:
        return baseline, {"used_llm": False, "reason": "local_only_or_no_llm"}

    try:
        from clipwright.prompts import MATERIAL_NEED_EXTRACTION_SYSTEM
        from clipwright.services.content_query import assets_overview

        overview = assets_overview(list(project_indexes))[:20] if project_indexes else []
        compact_scenes = [
            {
                "scene_id": n.scene_ids[0] if n.scene_ids else f"scene_{idx}",
                "title": str((scenes[idx] or {}).get("title") or "")[:80],
                "description": str((scenes[idx] or {}).get("description") or "")[:180],
                "voiceover": str((scenes[idx] or {}).get("voiceover_script") or "")[:180],
                "baseline_role": n.role,
            }
            for idx, n in enumerate(baseline)
        ]
        user_prompt = json.dumps(
            {
                "brief": creative_brief or {},
                "assets_overview": overview,
                "scenes": compact_scenes,
            },
            ensure_ascii=False,
        )
        raw = await llm.ask(
            prompt=user_prompt,
            system_prompt=MATERIAL_NEED_EXTRACTION_SYSTEM,
        )
        text = str(raw or "").strip()
        start = text.find("[")
        end = text.rfind("]")
        if start < 0 or end <= start:
            # 允许返回 {"needs": [...]} 对象包裹
            o_start = text.find("{")
            o_end = text.rfind("}")
            if o_start >= 0 and o_end > o_start:
                parsed_obj = json.loads(text[o_start: o_end + 1])
                parsed = parsed_obj.get("needs") if isinstance(parsed_obj, dict) else None
            else:
                parsed = None
        else:
            parsed = json.loads(text[start: end + 1])

        if not isinstance(parsed, list):
            return baseline, {"used_llm": False, "reason": "invalid_json_shape"}

        by_sid = {n.scene_ids[0]: n for n in baseline if n.scene_ids}
        applied = 0
        for row in parsed:
            if not isinstance(row, dict):
                continue
            sid = str(row.get("scene_id") or "").strip()
            if sid not in by_sid:
                continue  # 拒绝模型编造的 scene_id
            need = by_sid[sid]
            role = str(row.get("role") or "").strip().lower()
            updates: dict[str, Any] = {}
            if role in ("proof", "demo", "reaction", "ambient", "illustration"):
                updates["role"] = role
            if isinstance(row.get("must_show"), list):
                ms = [str(x).strip() for x in row["must_show"] if str(x).strip()][:8]
                if ms:
                    updates["must_show"] = list(dict.fromkeys(ms + need.must_show))[:8]
            if isinstance(row.get("exclusions"), list):
                ex = [str(x).strip() for x in row["exclusions"] if str(x).strip()][:8]
                if ex:
                    updates["exclusions"] = list(dict.fromkeys(need.exclusions + ex))[:8]
            if updates:
                by_sid[sid] = need.model_copy(update=updates)
                applied += 1

        merged = [by_sid.get(n.scene_ids[0], n) if n.scene_ids else n for n in baseline]
        return merged, {"used_llm": True, "refined_scenes": applied}
    except Exception as exc:  # noqa: BLE001 — 模型失败透明回退规则基线
        return baseline, {"used_llm": False, "reason": f"{type(exc).__name__}: {str(exc)[:100]}"}


def sample_window_keyframes(
    candidate: dict[str, Any],
    output_dir: str | Path,
    *,
    frame_count: int = 3,
) -> list[str]:
    """在候选窗口前、中、后均匀抽取关键帧（仅对真实本地视频，最多 3 帧）。"""
    import subprocess

    local_path = str(candidate.get("local_path") or "").strip()
    if not local_path or not Path(local_path).is_file():
        return []
    if str(candidate.get("type") or "").lower() == "image":
        return [local_path]

    in_s = max(0.0, float(candidate.get("source_in_sec") or 0.0))
    out_s = float(candidate.get("source_out_sec") or 0.0)
    if out_s <= in_s:
        out_s = in_s + max(0.5, float(candidate.get("duration_sec") or 2.0))
    dur = max(0.2, out_s - in_s)
    n = max(1, min(5, int(frame_count)))
    # 前 15% / 中 50% / 后 85%
    fracs = [0.5] if n == 1 else [0.15 + 0.70 * i / (n - 1) for i in range(n)]

    out_root = Path(output_dir)
    out_root.mkdir(parents=True, exist_ok=True)
    stem = str(candidate.get("window_id") or candidate.get("asset_id") or "win")[:16]
    paths: list[str] = []
    for idx, frac in enumerate(fracs):
        ts = in_s + dur * frac
        dst = out_root / f"{stem}_f{idx}.jpg"
        try:
            subprocess.run(
                [
                    "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
                    "-ss", f"{ts:.3f}", "-i", local_path,
                    "-frames:v", "1", "-q:v", "5", str(dst),
                ],
                check=True,
                timeout=15,
            )
            if dst.is_file():
                paths.append(str(dst))
        except Exception:  # noqa: BLE001
            continue
    return paths


async def verify_candidate_temporal_frames(
    candidate: dict[str, Any],
    need: MaterialNeed,
    *,
    llm: Any = None,
    local_only: bool = False,
    frame_paths: Sequence[str] = (),
) -> tuple[VerificationStatus, float | None, str]:
    """用多帧时序提示词核验候选窗口动作状态（M2-03）。

    仅本地模式或无可用视觉模型时返回 ``("unverified", None, reason)``，绝不伪造 0.5。
    """
    if local_only:
        return "unverified", None, "skipped_local_only"
    if llm is None:
        return "unverified", None, "verifier_unavailable"

    try:
        from clipwright.prompts import MATERIAL_TEMPORAL_VERIFY_SYSTEM

        prompt = json.dumps(
            {
                "role": need.role,
                "must_show": need.must_show,
                "exclusions": need.exclusions,
                "window_sec": [
                    candidate.get("source_in_sec", 0.0),
                    candidate.get("source_out_sec", candidate.get("duration_sec", 0.0)),
                ],
                "frame_count": len(frame_paths),
                "existing_evidence": (candidate.get("evidence") or [])[:4],
            },
            ensure_ascii=False,
        )
        if frame_paths and hasattr(llm, "ask_vision"):
            raw = await llm.ask_vision(
                prompt=prompt,
                images=list(frame_paths),
                system_prompt=MATERIAL_TEMPORAL_VERIFY_SYSTEM,
            )
        else:
            raw = await llm.ask(
                prompt=prompt,
                system_prompt=MATERIAL_TEMPORAL_VERIFY_SYSTEM,
            )
        text = str(raw or "").strip()
        s = text.find("{")
        e = text.rfind("}")
        if s < 0 or e <= s:
            return "unverified", None, "unparseable_verifier_output"
        obj = json.loads(text[s: e + 1])
        status = str(obj.get("status") or obj.get("verification") or "unverified").strip().lower()
        if status not in ("verified", "unverified", "rejected", "unavailable"):
            status = "unverified"
        raw_conf = obj.get("confidence")
        conf: float | None = None
        if isinstance(raw_conf, (int, float)):
            conf = round(min(1.0, max(0.0, float(raw_conf))), 4)
        summary = str(obj.get("summary") or obj.get("reason") or "")[:160]
        # MAT-03 硬不变量：实证角色必须看真实画面（有帧图），纯文本不得晋升 verified
        if need.role == "proof" and status == "verified" and not frame_paths:
            status = "unverified"
            summary = f"{summary} (no_frames_checked)".strip()
        return status, conf, summary  # type: ignore[return-value]
    except Exception as exc:  # noqa: BLE001
        return "unverified", None, f"verifier_error:{type(exc).__name__}"

"""全片剪辑规划、稀缺分配、合拆溯源、声画边界与局部重排模块（M1-06/07, M3-01..06）。

将剪辑决策的关键确定性逻辑收口为独立可单测模块：
- 继承 Material 的统一排名与精确窗口引用（``window_id`` / ``shot_ref`` / ``asset_id``）；
- 全局稀缺预留与有界束搜索：避免开头消耗结论唯一实证，显式检测硬锁冲突；
- 单一不可变 ``CutDecision`` 驱动批量预裁与逐条执行，杜绝预裁重复偏移与短尾静默丢失；
- 合并/拆分完整保留原始场景 ID、原话短语、候选与字幕归属；
- 显式声画分离意图（J/L-cut 余量校验、补画面静音防双份原声）、非零首拍与后配音局部重排；
- P2 多机位与音乐乐句同步门控（证据不足安全回退主机位/动作节奏）。
"""

from __future__ import annotations

import math
from typing import Any, Sequence

from clipwright.schema.edit_material import (
    ClipLocks,
    CutDecision,
    MaterialGap,
    SoundIntent,
)
from clipwright.services.mv_cues import build_grid
from clipwright.utils.timebase import (
    TICKS_PER_SECOND,
    seconds_to_ticks,
    ticks_to_seconds,
)


# ── 1. 候选排序与窗口精确匹配（M1-06） ────────────────────────


def _candidate_ref_keys(asset: dict[str, Any]) -> set[str]:
    keys: set[str] = set()
    for field in ("window_id", "shot_ref", "asset_id", "id"):
        val = str(asset.get(field) or "").strip()
        if val:
            keys.add(val)
    return keys


def _candidate_rank_key(asset: dict[str, Any]) -> tuple[int, int, float, str]:
    """统一继承 Material 综合排名：优先 ``rank``，再 ``final_score``，最后兜底旧 ``score``。"""
    has_rank = 0 if asset.get("rank") is not None else 1
    rank_val = int(asset.get("rank") or 999999)
    final_s = float(
        asset.get("final_score")
        if asset.get("final_score") is not None
        else (asset.get("score") or 0.0)
    )
    tie_id = str(
        asset.get("window_id")
        or asset.get("shot_ref")
        or asset.get("asset_id")
        or asset.get("id")
        or asset.get("url")
        or ""
    )
    return (has_rank, rank_val, -final_s, tie_id)


def order_scene_candidates(
    scene: dict[str, Any],
    assets: Sequence[dict[str, Any]],
    *,
    extra_refs: Sequence[str] = (),
) -> list[dict[str, Any]]:
    """按场景显式引用（支持 ``window_id`` / ``shot_ref`` / ``asset_id``）与统一排名排序。"""
    rows = [dict(a) for a in (assets or []) if isinstance(a, dict)]
    if not rows:
        return []

    # 先按 Material 统一排名稳态排序，杜绝交接后被原始 score 覆写顺序
    rows.sort(key=_candidate_rank_key)

    refs = [
        str(r).strip()
        for r in list(scene.get("material_refs") or []) + list(extra_refs or [])
        if str(r).strip()
    ]
    if not refs:
        # 若某候选带显式 placement_matched，提到最前
        placed = [a for a in rows if a.get("placement_matched")]
        rest = [a for a in rows if not a.get("placement_matched")]
        return placed + rest

    ordered: list[dict[str, Any]] = []
    used_indices: set[int] = set()
    for ref in refs:
        # 精确子窗口前缀（asset:sha#sN@t0-t1）允许按基础 shot_ref 命中并透传子窗口
        base_ref = ref.split("@", 1)[0] if "@" in ref else ref
        for idx, asset in enumerate(rows):
            if idx in used_indices:
                continue
            keys = _candidate_ref_keys(asset)
            if ref in keys or base_ref in keys:
                ordered.append(asset)
                used_indices.add(idx)
    rest = [asset for idx, asset in enumerate(rows) if idx not in used_indices]
    return ordered + rest


# ── 2. 全片稀缺预留与有界束搜索分配（M3-01 / M3-02） ──────────


def _asset_identity(asset: dict[str, Any]) -> str:
    return str(
        asset.get("window_id")
        or asset.get("shot_ref")
        or asset.get("asset_id")
        or asset.get("local_path")
        or asset.get("url")
        or ""
    )


def allocate_film_candidates(
    scenes: Sequence[dict[str, Any]],
    candidates_by_scene: dict[int, list[dict[str, Any]]],
    *,
    forbid_duplicate_proof: bool = True,
    beam_width: int = 4,
    max_variants_per_scene: int = 3,
) -> tuple[dict[int, dict[str, Any]], list[MaterialGap]]:
    """全片视角分配各场景首选候选，优先保护硬锁与后段唯一实证（EDT-01 / EDT-02）。

    返回 ``(allocations_by_scene_idx, gaps)``，每条分配包含：
    ``asset``、``override_reason``、``alternatives``（最多 2 个首屏备选）。
    """
    n = len(scenes)
    ordered_pool: dict[int, list[dict[str, Any]]] = {}
    for i, scene in enumerate(scenes):
        ordered_pool[i] = order_scene_candidates(scene, candidates_by_scene.get(i, []))

    gaps: list[MaterialGap] = []
    reserved_for: dict[str, int] = {}  # asset_identity -> scene_idx
    hard_assignments: dict[int, dict[str, Any]] = {}

    # 第一遍：登记硬锁定场景，并检测硬锁冲突（不能悄悄违约）
    for i, scene in enumerate(scenes):
        if not scene.get("hard_locked"):
            continue
        pool = ordered_pool.get(i) or []
        if not pool:
            gaps.append(
                MaterialGap(
                    need_id=str(scene.get("need_id") or f"need_scene_{i}"),
                    scene_ids=[str(scene.get("scene_id") or f"scene_{i}")],
                    missing_action=str(scene.get("title") or ""),
                    reason="lock_conflict",
                    stage="edit",
                    next_actions=["reupload_locked_asset", "unlock_scene"],
                    detail="硬锁定场景缺少可用候选",
                )
            )
            continue
        chosen = pool[0]
        aid = _asset_identity(chosen)
        if forbid_duplicate_proof and aid and aid in reserved_for and reserved_for[aid] != i:
            other_i = reserved_for[aid]
            gaps.append(
                MaterialGap(
                    need_id=str(scene.get("need_id") or f"need_scene_{i}"),
                    scene_ids=[str(scene.get("scene_id") or f"scene_{i}")],
                    missing_action=str(scene.get("title") or ""),
                    reason="lock_conflict",
                    tried_ids=[aid],
                    stage="edit",
                    next_actions=["unlock_one_scene", "upload_additional_proof"],
                    detail=f"与场景 {other_i} 硬锁冲突：共同要求唯一素材 {aid}",
                )
            )
            continue
        if aid:
            reserved_for[aid] = i
        hard_assignments[i] = chosen

    # 第二遍：识别“唯一实证”场景（仅有 1 个 verified 或有效实证候选）并为其预留
    for i, scene in enumerate(scenes):
        if i in hard_assignments:
            continue
        role = str(scene.get("material_role") or "").lower()
        is_proof = role == "proof" or bool(scene.get("requires_unique_proof"))
        if not is_proof:
            continue
        pool = ordered_pool.get(i) or []
        verified = [a for a in pool if a.get("verification") == "verified"]
        usable = verified if verified else pool
        if len(usable) == 1:
            aid = _asset_identity(usable[0])
            if aid and aid in reserved_for and reserved_for[aid] != i:
                # 已被硬锁占用 → 报冲突，不偷换硬锁也不冒充结论
                gaps.append(
                    MaterialGap(
                        need_id=str(scene.get("need_id") or f"need_scene_{i}"),
                        scene_ids=[str(scene.get("scene_id") or f"scene_{i}")],
                        missing_action=str(scene.get("title") or ""),
                        reason="lock_conflict",
                        tried_ids=[aid],
                        stage="edit",
                        next_actions=["unlock_earlier_scene", "upload_conclusion_proof"],
                        detail=f"唯一结论实证 {aid} 已被场景 {reserved_for[aid]} 锁定",
                    )
                )
            elif aid:
                reserved_for[aid] = i

    # 第三遍：有界束搜索（beam_width=4，每场最多 3 个候选变体），
    # 权衡：避免占用后段预留实证 > 避免相邻重复 > 避免全片重复 > 继承 Material 名次
    # beam 元素: (total_cost, path_choices, used_counts, last_aid)
    beam: list[tuple[float, list[tuple[dict[str, Any] | None, str]], dict[str, int], str]] = [
        (0.0, [], {}, "")
    ]
    for i in range(n):
        pool = ordered_pool.get(i) or []
        scene = scenes[i]
        allow_intentional_callback = bool(scene.get("intentional_callback"))
        variants: list[tuple[dict[str, Any] | None, str, float]] = []

        if i in hard_assignments:
            variants.append((hard_assignments[i], "user_hard_locked", 0.0))
        elif not pool:
            variants.append((None, "", 0.0))
        else:
            top_k = pool[:max(1, max_variants_per_scene)]
            for pos, cand in enumerate(top_k):
                aid = _asset_identity(cand)
                res_owner = reserved_for.get(aid)
                if forbid_duplicate_proof and res_owner is not None and res_owner != i:
                    # 若本场还有别的候选，给占用后段唯一实证施加极高惩罚
                    if len(top_k) > 1:
                        variants.append((cand, f"uses_reserved_of_scene_{res_owner}", 100.0 + pos * 0.5))
                    else:
                        variants.append((cand, f"only_option_shared_with_scene_{res_owner}", 50.0))
                else:
                    reason = ""
                    if pos > 0:
                        top0_aid = _asset_identity(top_k[0])
                        top0_owner = reserved_for.get(top0_aid)
                        if top0_owner is not None and top0_owner != i:
                            reason = f"reserved_for_later_proof:scene_{top0_owner}"
                        else:
                            reason = "global_continuity_or_dedup"
                    variants.append((cand, reason, float(pos) * 0.35))

        next_beam: list[tuple[float, list[tuple[dict[str, Any] | None, str]], dict[str, int], str]] = []
        for cost, path, used, last_aid in beam:
            for cand, base_reason, base_pen in variants:
                aid = _asset_identity(cand) if cand else ""
                step_cost = base_pen
                reason = base_reason
                if aid and not allow_intentional_callback:
                    if aid == last_aid:
                        step_cost += 6.0
                        reason = reason or "avoid_consecutive_repeat"
                    elif used.get(aid, 0) > 0:
                        step_cost += 2.0 * used[aid]
                new_used = dict(used)
                if aid:
                    new_used[aid] = new_used.get(aid, 0) + 1
                next_beam.append((cost + step_cost, path + [(cand, reason)], new_used, aid or last_aid))

        next_beam.sort(key=lambda item: item[0])
        beam = next_beam[:max(1, beam_width)]

    best_path = beam[0][1] if beam else []
    allocations: dict[int, dict[str, Any]] = {}
    for i, (chosen, reason) in enumerate(best_path):
        pool = ordered_pool.get(i) or []
        chosen_id = _asset_identity(chosen) if chosen else ""
        alts = [a for a in pool if _asset_identity(a) != chosen_id][:2]
        allocations[i] = {
            "asset": chosen,
            "override_reason": reason,
            "alternatives": alts,
        }
    return allocations, gaps


# ── 3. 统一不可变 CutDecision 规划（M1-06） ───────────────────


def extract_window_bounds_ticks(asset: dict[str, Any], default_dur_sec: float) -> tuple[int, int]:
    """从候选读取源窗口区间 ``[in_ticks, out_ticks)``（兼容旧文件级候选）。"""
    if asset.get("source_out_ticks") is not None and int(asset.get("source_out_ticks") or 0) > 0:
        t0 = max(0, int(asset.get("source_in_ticks") or 0))
        t1 = max(t0, int(asset["source_out_ticks"]))
        return t0, t1
    if asset.get("source_out_sec") is not None and float(asset.get("source_out_sec") or 0.0) > 0:
        in_s = max(0.0, float(asset.get("source_in_sec") or 0.0))
        out_s = max(in_s, float(asset["source_out_sec"]))
        return seconds_to_ticks(in_s), seconds_to_ticks(out_s)
    dur = max(0.0, float(asset.get("duration_sec") or default_dur_sec or 0.0))
    return 0, seconds_to_ticks(dur)


def build_scene_cut_decisions(
    scene_index: int,
    scene: dict[str, Any],
    ordered_assets: Sequence[dict[str, Any]],
    *,
    scene_duration_sec: float,
    timeline_start_ticks: int = 0,
    is_pip: bool = False,
    override_reason: str = "",
    alternatives: Sequence[dict[str, Any]] = (),
    source_use_cursor: dict[str, int] | None = None,
) -> list[CutDecision]:
    """为单个场景生成不可变 ``CutDecision`` 列表，预取与执行严格消费同一份决定。

    关键保证：
    - 使用候选自带的非零 ``source_in_ticks`` / ``source_out_ticks``；
    - 小于 1 秒的尾部余量并入前一段（若余量充足）或独立成合法短段，不再静默丢弃；
    - 每条决定带稳定 ``decision_id``，批量预裁按 ID 回填，绝不靠位置猜测。
    """
    dur_ticks = seconds_to_ticks(max(0.0, float(scene_duration_sec)))
    if dur_ticks <= 0:
        return []

    sid = str(scene.get("scene_id") or scene.get("id") or f"scene_{scene_index}")
    origin_indices = [
        int(x) for x in (scene.get("origin_scene_indices") or [int(scene.get("_orig_index", scene_index))])
    ]
    origin_ids = [str(x) for x in (scene.get("origin_scene_ids") or [sid])]
    phrase_ids = [str(x) for x in (scene.get("phrase_ids") or [])]
    planned_ref = str((scene.get("material_refs") or [""])[0] or "")
    locks_raw = scene.get("locks") if isinstance(scene.get("locks"), dict) else {}
    locks = ClipLocks.model_validate(locks_raw) if locks_raw else ClipLocks()
    hard_locked = bool(scene.get("hard_locked"))

    valid_assets = [a for a in (ordered_assets or []) if (a.get("local_path") or a.get("url"))]
    if not valid_assets:
        return []

    cursor = source_use_cursor if source_use_cursor is not None else {}
    decisions: list[CutDecision] = []
    remaining = dur_ticks
    tl_cursor = int(timeline_start_ticks)
    unit_idx = 0
    clip_idx = 0
    min_unit_ticks = TICKS_PER_SECOND // 2  # 0.5s
    max_units = max(4, int(math.ceil(max(scene_duration_sec, 0.5) / 0.5)) + 2)

    while remaining > 0 and unit_idx < max_units:
        # 尾部短余量（<= 1s）尽量吸收到前一段，避免产出碎片段或静默留黑洞
        if decisions and remaining <= TICKS_PER_SECOND:
            prev = decisions[-1]
            # 检查前一段源余量或图片属性
            if prev.is_image:
                decisions[-1] = prev.model_copy(
                    update={"timeline_out_ticks": prev.timeline_out_ticks + remaining}
                )
                tl_cursor += remaining
                remaining = 0
                break
            prev_asset = valid_assets[(clip_idx - 1) % len(valid_assets)]
            src_total = seconds_to_ticks(float(prev_asset.get("source_duration_sec") or prev_asset.get("duration_sec") or 0.0))
            if src_total <= 0 or (prev.source_out_ticks + remaining) <= src_total:
                decisions[-1] = prev.model_copy(
                    update={
                        "source_out_ticks": prev.source_out_ticks + remaining,
                        "timeline_out_ticks": prev.timeline_out_ticks + remaining,
                    }
                )
                tl_cursor += remaining
                remaining = 0
                break

        asset = valid_assets[clip_idx % len(valid_assets)]
        clip_idx += 1
        source_path = str(asset.get("local_path") or asset.get("url") or "")
        is_img = str(asset.get("type") or "").lower() == "image" or source_path.lower().endswith(
            (".png", ".jpg", ".jpeg", ".webp", ".bmp", ".gif")
        )
        win_in, win_out = extract_window_bounds_ticks(asset, ticks_to_seconds(remaining))
        win_dur = max(0, win_out - win_in)

        if is_img:
            seg_ticks = remaining
            src_in = 0
            src_out = seg_ticks
        else:
            if win_dur <= 0:
                seg_ticks = remaining
                src_in = win_in
                src_out = win_in + seg_ticks
            else:
                seg_ticks = min(remaining, win_dur)
                if seg_ticks < min_unit_ticks and remaining >= min_unit_ticks:
                    seg_ticks = min(remaining, max(win_dur, min_unit_ticks))
                # 若同文件同窗口在多段复用，向后递进偏移但严格停留在窗口/源边界内
                key = f"{source_path}|{win_in}|{win_out}"
                used_n = cursor.get(key, 0)
                if used_n == 0 or win_dur <= seg_ticks:
                    src_in = win_in
                else:
                    max_shift = max(0, win_dur - seg_ticks)
                    shift = min(max_shift, (used_n * seg_ticks) % max(1, max_shift + 1))
                    src_in = win_in + shift
                src_out = src_in + seg_ticks
                cursor[key] = used_n + 1

        dec_id = f"dec_{sid}_u{unit_idx}"
        decisions.append(
            CutDecision(
                decision_id=dec_id,
                need_id=str(asset.get("need_id") or scene.get("need_id") or f"need_{sid}"),
                scene_ids=origin_ids,
                origin_scene_indices=origin_indices,
                phrase_ids=phrase_ids,
                planned_ref=planned_ref or str(asset.get("shot_ref") or asset.get("asset_id") or ""),
                actual_window_id=str(asset.get("window_id") or ""),
                asset_id=str(asset.get("asset_id") or asset.get("id") or ""),
                source_path=source_path,
                source_in_ticks=src_in,
                source_out_ticks=src_out,
                timeline_in_ticks=tl_cursor,
                timeline_out_ticks=tl_cursor + seg_ticks,
                speed=1.0,
                media_mode="direct_source",
                pretrim_origin_ticks=0,
                rank=max(1, int(asset.get("rank") or 1)),
                override_reason=override_reason if unit_idx == 0 else "",
                locks=locks,
                hard_locked=hard_locked,
                is_pip=is_pip,
                is_image=is_img,
                reason=str(asset.get("description") or asset.get("title") or "")[:160],
                alternatives=[dict(a) for a in (alternatives or [])[:2]] if unit_idx == 0 else [],
            )
        )
        tl_cursor += seg_ticks
        remaining -= seg_ticks
        unit_idx += 1

    return decisions


# ── 4. 合并与拆分保真（M1-07） ────────────────────────────────


def merge_scenes_preserving_lineage(
    scenes: Sequence[dict[str, Any]],
    groups: Sequence[Sequence[int]],
    durations_sec: Sequence[float],
) -> list[dict[str, Any]]:
    """合并短场景时完整拼接全部原场景 ID、原话、候选引用与字幕归属。"""
    merged_list: list[dict[str, Any]] = []
    for g_idx, group in enumerate(groups):
        members = [scenes[idx] for idx in group]
        first = dict(members[0])
        origin_indices: list[int] = []
        origin_ids: list[str] = []
        phrase_ids: list[str] = []
        material_refs: list[str] = []
        scripts: list[str] = []
        descriptions: list[str] = []
        captions: list[dict[str, Any]] = []

        for idx, m in zip(group, members):
            orig_idxs = m.get("origin_scene_indices") or [int(m.get("_orig_index", idx))]
            for oi in orig_idxs:
                if int(oi) not in origin_indices:
                    origin_indices.append(int(oi))
            orig_id_list = m.get("origin_scene_ids") or [str(m.get("scene_id") or m.get("id") or f"scene_{idx}")]
            for oid in orig_id_list:
                if str(oid) not in origin_ids:
                    origin_ids.append(str(oid))
            for pid in m.get("phrase_ids") or ([f"{orig_id_list[0]}_p0"] if m.get("voiceover_script") else []):
                if str(pid) not in phrase_ids:
                    phrase_ids.append(str(pid))
            for ref in m.get("material_refs") or []:
                if str(ref) not in material_refs:
                    material_refs.append(str(ref))
            vo = str(m.get("voiceover_script") or "").strip()
            if vo:
                scripts.append(vo)
            desc = str(m.get("description") or "").strip()
            if desc:
                descriptions.append(desc)
            for cap in m.get("captions") or []:
                if isinstance(cap, dict):
                    captions.append(dict(cap))

        first["_orig_index"] = origin_indices[0]
        first["origin_scene_indices"] = origin_indices
        first["origin_scene_ids"] = origin_ids
        first["phrase_ids"] = phrase_ids
        if material_refs:
            first["material_refs"] = material_refs
        if scripts:
            first["voiceover_script"] = " ".join(scripts)
        if descriptions:
            first["description"] = "；".join(descriptions)
        if captions:
            first["captions"] = captions
        if len(group) > 1:
            first["merged_from"] = list(group)
            first["merged_titles"] = [str(m.get("title") or "") for m in members]
        first["duration_sec"] = round(float(durations_sec[g_idx]), 6)
        merged_list.append(first)
    return merged_list


def split_scenes_preserving_lineage(
    scenes: Sequence[dict[str, Any]],
    group_counts: Sequence[int],
    part_durations_sec: Sequence[float],
) -> list[dict[str, Any]]:
    """拆分长场景（含合并后再拆分）时保留全部父场景 ID、原下标、短语与字幕切分。"""
    split_list: list[dict[str, Any]] = []
    dur_cursor = 0
    for idx, count in enumerate(group_counts):
        base = scenes[idx]
        orig_indices = list(base.get("origin_scene_indices") or [int(base.get("_orig_index", idx))])
        orig_ids = list(base.get("origin_scene_ids") or [str(base.get("scene_id") or base.get("id") or f"scene_{idx}")])
        all_phrases = list(base.get("phrase_ids") or [])
        all_captions = list(base.get("captions") or [])
        orig_window = sum(float(part_durations_sec[dur_cursor + k]) for k in range(count))
        base_unit_id = str(base.get("scene_id") or base.get("id") or f"scene_{orig_indices[0]}")

        for part in range(count):
            child = dict(base)
            part_dur = round(float(part_durations_sec[dur_cursor + part]), 6)
            # 绝不用当前数组下标覆盖真实原始索引！
            child["_orig_index"] = orig_indices[0]
            child["origin_scene_indices"] = list(orig_indices)
            child["origin_scene_ids"] = list(orig_ids)
            child["unit_id"] = f"{base_unit_id}__p{part}" if count > 1 else base_unit_id
            child["duration_sec"] = part_dur

            if count > 1:
                child["split_from"] = idx
                child["split_part"] = part
                child["split_total"] = count
                child["title"] = f"{base.get('title', f'场景{idx + 1}')}·{part + 1}"
                if part == 0:
                    child["_scene_window_sec"] = round(orig_window, 3)
                else:
                    child["_suppress_anim_markers"] = True
                    # 防止同一段原声/字幕在拆分出的多个画面块里重复播/重复挂
                    child["suppress_duplicate_audio"] = True
                # 按比例分配短语/字幕归属，确保无遗漏也无重复
                if all_phrases:
                    p_start = (part * len(all_phrases)) // count
                    p_end = ((part + 1) * len(all_phrases)) // count
                    child["phrase_ids"] = all_phrases[p_start:p_end]
                if all_captions:
                    c_start = (part * len(all_captions)) // count
                    c_end = ((part + 1) * len(all_captions)) // count
                    child["captions"] = all_captions[c_start:c_end]
            split_list.append(child)
        dur_cursor += count
    return split_list


# ── 5. 非零首拍与句界保护剪点计算（M3-03） ────────────────────


def snap_cut_time_preserving_speech(
    target_sec: float,
    *,
    bpm: float = 0.0,
    beat_zero_sec: float = 0.0,
    beat_confidence: float = 1.0,
    protected_speech_ranges: Sequence[tuple[float, float]] = (),
    locked: bool = False,
    min_shot_sec: float = 0.5,
    prev_cut_sec: float = 0.0,
    max_shift_sec: float = 0.25,
) -> tuple[float, str]:
    """按非零首拍与对白保护计算最终切点，返回 ``(cut_sec, reason)``。"""
    t = float(target_sec)
    if locked:
        return round(t, 6), "locked_no_snap"
    if bpm <= 0 or beat_confidence < 0.6:
        return round(t, 6), "beat_unconfirmed_keep_content"

    grid = build_grid(bpm=bpm, beat_zero_sec=beat_zero_sec)
    snapped = grid.snap(t, unit="beat")
    if abs(snapped - t) > max_shift_sec:
        return round(t, 6), "beat_shift_exceeded_keep_content"
    if snapped - prev_cut_sec < min_shot_sec:
        return round(t, 6), "below_min_shot_keep_content"

    # 保护必留对白短语不被卡拍切在句子中间
    for s0, s1 in protected_speech_ranges:
        if s0 + 0.02 < snapped < s1 - 0.02:
            return round(t, 6), "speech_protected_no_snap"

    return round(snapped, 6), "snapped_to_offset_beat"


# ── 6. 声画分离意图（J-cut / L-cut / 防重复原声，M3-04） ───────


def build_sound_intents(
    decisions: Sequence[CutDecision],
    *,
    audio_strategy: str = "use_original_speech",
    requested_offsets_sec: dict[str, tuple[str, float]] | None = None,
    handles_by_decision: dict[str, tuple[int, int]] | None = None,
) -> list[SoundIntent]:
    """从剪辑决定生成声画意图列表，校验音频余量并保护原声不重复播放。

    ``requested_offsets_sec[decision_id] = ("in"|"out", offset_sec)``：
    - J-cut：``anchor_edge="in"``, ``offset_sec < 0``（下一段声音先于画面进入，需前余量）；
    - L-cut：``anchor_edge="out"``, ``offset_sec > 0``（上一段声音延续到下一画面，需后余量）。
    """
    intents: list[SoundIntent] = []
    req = requested_offsets_sec or {}
    handles = handles_by_decision or {}

    for dec in decisions:
        edge, raw_offset_sec = req.get(dec.decision_id, ("in", 0.0))
        anchor_edge = "out" if edge == "out" else "in"
        offset_ticks = seconds_to_ticks(float(raw_offset_sec)) if raw_offset_sec else 0
        head_h, tail_h = handles.get(dec.decision_id, (dec.source_in_ticks, 0))
        fallback = ""

        if anchor_edge == "in" and offset_ticks < 0:
            need_head = abs(offset_ticks)
            if head_h < need_head or dec.timeline_in_ticks < need_head:
                offset_ticks = 0
                fallback = "insufficient_head_handle_fallback_hard_cut"
        elif anchor_edge == "out" and offset_ticks > 0:
            if tail_h < offset_ticks:
                offset_ticks = 0
                fallback = "insufficient_tail_handle_fallback_hard_cut"

        # 口播/上传配音/合成配音下，纯补画面（B-roll / PiP / 图片）默认静音内嵌声，防双份人声
        mute_embedded = bool(
            dec.is_pip
            or dec.is_image
            or audio_strategy in ("generate_tts", "use_uploaded_dub")
        )
        aud_src_in = max(0, dec.source_in_ticks + (offset_ticks if anchor_edge == "in" else 0))
        aud_src_out = max(aud_src_in, dec.source_out_ticks + (offset_ticks if anchor_edge == "out" else 0))
        aud_tl_in = max(0, dec.timeline_in_ticks + (offset_ticks if anchor_edge == "in" else 0))
        aud_tl_out = max(aud_tl_in, dec.timeline_out_ticks + (offset_ticks if anchor_edge == "out" else 0))

        intents.append(
            SoundIntent(
                decision_id=dec.decision_id,
                strategy=audio_strategy,
                voice_source="primary_speech" if audio_strategy != "bgm_or_silent_only" else "ambient",
                source_in_ticks=aud_src_in,
                source_out_ticks=aud_src_out,
                timeline_in_ticks=aud_tl_in,
                timeline_out_ticks=aud_tl_out,
                anchor_edge=anchor_edge,  # type: ignore[arg-type]
                anchor_id=dec.phrase_ids[0] if dec.phrase_ids else dec.decision_id,
                offset_ticks=offset_ticks,
                mute_embedded=mute_embedded,
                transition="j_cut" if offset_ticks < 0 else ("l_cut" if offset_ticks > 0 else "cut"),
                fallback_reason=fallback,
            )
        )
    return intents


# ── 7. 后配音局部重排（M3-05） ────────────────────────────────


def retime_local_for_dub(
    segments: Sequence[dict[str, Any]],
    *,
    target_segment_id: str,
    actual_dub_ticks: int,
) -> dict[str, Any]:
    """配音完成后只调整最近固定锁定边界之间的可伸缩片段，严禁全片等比拉伸。

    每个 segment 字典含：``id, duration_ticks, min_ticks, max_ticks, locked``。
    """
    segs = [dict(s) for s in segments]
    target_idx = next((i for i, s in enumerate(segs) if str(s.get("id")) == target_segment_id), -1)
    if target_idx < 0:
        return {"ok": False, "reason": "target_not_found", "segments": segs}

    target = segs[target_idx]
    if target.get("locked"):
        return {
            "ok": False,
            "reason": "target_locked",
            "shortfall_ticks": max(0, int(actual_dub_ticks) - int(target.get("duration_ticks") or 0)),
            "segments": segs,
        }

    # 寻找左右最近的锁定边界
    left_bound = 0
    for i in range(target_idx - 1, -1, -1):
        if segs[i].get("locked"):
            left_bound = i + 1
            break
    right_bound = len(segs)
    for i in range(target_idx + 1, len(segs)):
        if segs[i].get("locked"):
            right_bound = i
            break

    old_dur = int(target.get("duration_ticks") or 0)
    delta = int(actual_dub_ticks) - old_dur
    if delta == 0:
        return {"ok": True, "adjusted_ids": [], "segments": segs}

    neighbors = [i for i in range(left_bound, right_bound) if i != target_idx and not segs[i].get("locked")]
    if delta > 0:
        # 需要增加目标时长 → 从区间内未锁定的邻居回收余量（保持边界外总时长不动）
        slack = sum(max(0, int(segs[i].get("duration_ticks", 0)) - int(segs[i].get("min_ticks", 0))) for i in neighbors)
        if slack < delta:
            return {
                "ok": False,
                "reason": "insufficient_local_slack",
                "shortfall_ticks": delta - slack,
                "segments": [dict(s) for s in segments],  # 保留原稿不动
            }
        remain = delta
        adjusted: list[str] = [target_segment_id]
        for i in neighbors:
            if remain <= 0:
                break
            avail = max(0, int(segs[i].get("duration_ticks", 0)) - int(segs[i].get("min_ticks", 0)))
            take = min(avail, remain)
            if take > 0:
                segs[i]["duration_ticks"] = int(segs[i]["duration_ticks"]) - take
                remain -= take
                adjusted.append(str(segs[i]["id"]))
        segs[target_idx]["duration_ticks"] = int(actual_dub_ticks)
        return {"ok": True, "adjusted_ids": adjusted, "segments": segs}

    # delta < 0：缩短目标，将多出时长分配给区间内可伸长邻居
    give = -delta
    cap = sum(max(0, int(segs[i].get("max_ticks", segs[i].get("duration_ticks", 0))) - int(segs[i].get("duration_ticks", 0))) for i in neighbors)
    if cap < give:
        return {
            "ok": False,
            "reason": "insufficient_local_capacity",
            "shortfall_ticks": give - cap,
            "segments": [dict(s) for s in segments],
        }
    remain = give
    adjusted = [target_segment_id]
    for i in neighbors:
        if remain <= 0:
            break
        room = max(0, int(segs[i].get("max_ticks", segs[i].get("duration_ticks", 0))) - int(segs[i].get("duration_ticks", 0)))
        add = min(room, remain)
        if add > 0:
            segs[i]["duration_ticks"] = int(segs[i]["duration_ticks"]) + add
            remain -= add
            adjusted.append(str(segs[i]["id"]))
    segs[target_idx]["duration_ticks"] = int(actual_dub_ticks)
    return {"ok": True, "adjusted_ids": adjusted, "segments": segs}


# ── 8. P2 多机位与无口播音乐分段回退门控（M3-06） ─────────────


def evaluate_multicam_sync(
    *,
    correlation_score: float | None,
    measured_drift_ms: float | None,
    has_common_timecode: bool = False,
    fps: float = 30.0,
) -> dict[str, Any]:
    """仅当共同时钟或多点音频相关可靠且漂移 <= 1 帧时允许自动切机位。"""
    frame_ms = 1000.0 / max(1.0, float(fps))
    if has_common_timecode and (measured_drift_ms is None or abs(measured_drift_ms) <= frame_ms):
        return {"use_multicam": True, "basis": "common_timecode", "fallback_reason": ""}
    if correlation_score is None or correlation_score < 0.75:
        return {
            "use_multicam": False,
            "basis": "primary_only",
            "fallback_reason": "insufficient_audio_correlation_keep_primary",
        }
    if measured_drift_ms is not None and abs(measured_drift_ms) > frame_ms:
        return {
            "use_multicam": False,
            "basis": "primary_only",
            "fallback_reason": f"clock_drift_exceeds_one_frame({measured_drift_ms:.1f}ms>{frame_ms:.1f}ms)",
        }
    return {"use_multicam": True, "basis": "audio_correlation", "fallback_reason": ""}


def evaluate_music_phrase_gate(
    *,
    beat_confidence: float | None,
    phrase_confidence: float | None,
    has_authorized_music: bool,
) -> dict[str, Any]:
    """无口播项目音乐分段门控：低置信或未授权音乐时回退动作与现场声节奏。"""
    if not has_authorized_music:
        return {"use_music_phrases": False, "fallback_reason": "no_authorized_music_use_action_rhythm"}
    if (beat_confidence or 0.0) < 0.65 or (phrase_confidence or 0.0) < 0.65:
        return {"use_music_phrases": False, "fallback_reason": "low_music_structure_confidence_use_action_rhythm"}
    return {"use_music_phrases": True, "fallback_reason": ""}


# ── 9. LLM 全片导演规划（M3-01） ──────────────────────────────


async def plan_whole_film_with_llm(
    scenes: Sequence[dict[str, Any]],
    candidates_by_scene: dict[int, list[dict[str, Any]]],
    *,
    audio_strategy: str = "use_original_speech",
    llm: Any = None,
    local_only: bool = False,
) -> dict[str, Any]:
    """调用 LLM 通读整片脚本与已解析候选摘要，输出受严格校验的全片导演规划。

    严格校验：
    - 仅接受各场候选池中真实存在的 ``window_id`` / ``shot_ref`` / ``asset_id``，拒绝编造；
    - 严禁覆写 ``hard_locked`` 场景；
    - J/L-cut 偏移钳制在 ``[-2.0, 2.0]`` 秒内，最终仍须过余量校验。
    """
    empty: dict[str, Any] = {
        "used_llm": False,
        "preferred_windows": {},
        "intentional_callbacks": set(),
        "j_l_cuts": {},
        "chapter_notes": [],
        "rejected_hallucinations": [],
    }
    if local_only or llm is None or not scenes:
        return empty

    import json

    try:
        from clipwright.prompts import EDIT_WHOLE_FILM_PLAN_SYSTEM

        compact_scenes = []
        valid_ids_by_scene: dict[int, set[str]] = {}
        for idx, sc in enumerate(scenes):
            cands = candidates_by_scene.get(idx) or []
            ids: set[str] = set()
            cand_briefs = []
            for c in cands[:4]:
                cid = str(c.get("window_id") or c.get("shot_ref") or c.get("asset_id") or "")
                if cid:
                    ids.add(cid)
                cand_briefs.append({
                    "id": cid,
                    "rank": int(c.get("rank") or 1),
                    "verification": str(c.get("verification") or "unverified"),
                    "in_sec": c.get("source_in_sec", 0.0),
                    "out_sec": c.get("source_out_sec", c.get("duration_sec", 0.0)),
                    "desc": str(c.get("description") or c.get("title") or "")[:80],
                })
            valid_ids_by_scene[idx] = ids
            compact_scenes.append({
                "scene_index": idx,
                "scene_id": str(sc.get("scene_id") or f"scene_{idx}"),
                "title": str(sc.get("title") or "")[:60],
                "voiceover": str(sc.get("voiceover_script") or sc.get("description") or "")[:140],
                "hard_locked": bool(sc.get("hard_locked")),
                "candidates": cand_briefs,
            })

        prompt = json.dumps(
            {
                "audio_strategy": audio_strategy,
                "scenes": compact_scenes,
                "output_schema": {
                    "preferred_windows": {"<scene_index>": "<resolved_candidate_id>"},
                    "intentional_callbacks": ["<scene_index>"],
                    "j_l_cuts": [{"scene_index": 0, "edge": "in|out", "offset_sec": -0.3}],
                    "chapter_notes": ["<note>"],
                },
            },
            ensure_ascii=False,
        )
        raw = await llm.ask(prompt=prompt, system_prompt=EDIT_WHOLE_FILM_PLAN_SYSTEM)
        text = str(raw or "").strip()
        s, e = text.find("{"), text.rfind("}")
        if s < 0 or e <= s:
            return empty
        parsed = json.loads(text[s: e + 1])
        if not isinstance(parsed, dict):
            return empty

        preferred: dict[int, str] = {}
        rejected: list[str] = []
        raw_pref = parsed.get("preferred_windows")
        if isinstance(raw_pref, dict):
            for k, v in raw_pref.items():
                try:
                    si = int(k)
                except (TypeError, ValueError):
                    continue
                if si < 0 or si >= len(scenes) or scenes[si].get("hard_locked"):
                    continue
                vid = str(v or "").strip()
                if vid and vid in valid_ids_by_scene.get(si, set()):
                    preferred[si] = vid
                elif vid:
                    rejected.append(f"scene_{si}:{vid}")

        callbacks: set[int] = set()
        for item in parsed.get("intentional_callbacks") or []:
            try:
                si = int(item)
                if 0 <= si < len(scenes):
                    callbacks.add(si)
            except (TypeError, ValueError):
                continue

        jl_cuts: dict[int, tuple[str, float]] = {}
        for row in parsed.get("j_l_cuts") or []:
            if not isinstance(row, dict):
                continue
            try:
                si = int(row.get("scene_index"))
                off = max(-2.0, min(2.0, float(row.get("offset_sec") or 0.0)))
            except (TypeError, ValueError):
                continue
            if 0 <= si < len(scenes) and abs(off) >= 0.05:
                edge = "out" if str(row.get("edge") or "").lower() == "out" else "in"
                jl_cuts[si] = (edge, round(off, 3))

        notes = [str(n)[:160] for n in (parsed.get("chapter_notes") or []) if str(n).strip()][:8]
        return {
            "used_llm": True,
            "preferred_windows": preferred,
            "intentional_callbacks": callbacks,
            "j_l_cuts": jl_cuts,
            "chapter_notes": notes,
            "rejected_hallucinations": rejected,
        }
    except Exception:  # noqa: BLE001 — 模型规划异常不影响确定性分配
        return empty


# ── 10. P2 真实音频互相关同步与音乐拍点实测（M3-06） ────────────


def _decode_energy_envelope(
    media_path: str,
    *,
    sample_rate: int = 4000,
    hop_ms: int = 20,
    max_duration_sec: float = 20.0,
) -> list[float]:
    """用 FFmpeg 解码单声道 PCM 并按 20ms 帧计算能量包络（仅用标准库）。"""
    import struct
    import subprocess

    cmd = [
        "ffmpeg", "-v", "error", "-nostdin",
        "-t", f"{max(1.0, float(max_duration_sec)):.2f}",
        "-i", str(media_path),
        "-vn", "-ac", "1", "-ar", str(sample_rate),
        "-f", "f32le", "-",
    ]
    res = subprocess.run(cmd, capture_output=True, check=False, timeout=20)
    if res.returncode != 0 or not res.stdout:
        return []
    n_samples = len(res.stdout) // 4
    if n_samples <= 0:
        return []
    samples = struct.unpack(f"<{n_samples}f", res.stdout[: n_samples * 4])
    hop = max(1, int(sample_rate * hop_ms / 1000))
    env: list[float] = []
    for i in range(0, len(samples) - hop + 1, hop):
        chunk = samples[i: i + hop]
        env.append(math.sqrt(sum(s * s for s in chunk) / float(hop)))
    return env


def _best_lag_correlation(a: list[float], b: list[float], max_lag_frames: int) -> tuple[int, float]:
    """归一化互相关，返回 ``(best_lag_frames, correlation_0_to_1)``。"""
    n = min(len(a), len(b))
    if n < 10:
        return 0, 0.0
    ma = sum(a[:n]) / n
    mb = sum(b[:n]) / n
    za = [x - ma for x in a[:n]]
    zb = [x - mb for x in b[:n]]
    best_lag = 0
    best_corr = 0.0
    for lag in range(-max_lag_frames, max_lag_frames + 1):
        if lag >= 0:
            xs, ys = za[: n - lag], zb[lag:n]
        else:
            xs, ys = za[-lag:n], zb[: n + lag]
        if len(xs) < 8:
            continue
        num = sum(x * y for x, y in zip(xs, ys))
        den_a = math.sqrt(sum(x * x for x in xs))
        den_b = math.sqrt(sum(y * y for y in ys))
        if den_a <= 1e-9 or den_b <= 1e-9:
            continue
        corr = num / (den_a * den_b)
        if corr > best_corr:
            best_corr = corr
            best_lag = lag
    return best_lag, round(max(0.0, min(1.0, best_corr)), 4)


def measure_audio_sync_correlation(
    primary_path: str,
    secondary_path: str,
    *,
    max_lag_sec: float = 1.5,
    hop_ms: int = 20,
    fps: float = 30.0,
) -> dict[str, Any]:
    """实测两路机位音轨的同步延迟、相关性与首尾漂移，再送入 P2 多机位门控。"""
    env_a = _decode_energy_envelope(primary_path, hop_ms=hop_ms)
    env_b = _decode_energy_envelope(secondary_path, hop_ms=hop_ms)
    if len(env_a) < 20 or len(env_b) < 20:
        gate = evaluate_multicam_sync(correlation_score=0.0, measured_drift_ms=None, fps=fps)
        return {**gate, "offset_sec": 0.0, "correlation_score": 0.0, "measured_drift_ms": None}

    max_lag = max(1, int((max_lag_sec * 1000.0) / hop_ms))
    lag_all, corr_all = _best_lag_correlation(env_a, env_b, max_lag)

    # 切前后两半检查时钟漂移（若总长 >= 6s）
    n = min(len(env_a), len(env_b))
    drift_ms: float | None = 0.0
    if n >= int(6000 / hop_ms):
        half = n // 2
        lag_head, _ = _best_lag_correlation(env_a[:half], env_b[:half], min(max_lag, half // 3))
        lag_tail, _ = _best_lag_correlation(env_a[half:n], env_b[half:n], min(max_lag, half // 3))
        drift_ms = round(abs(lag_tail - lag_head) * float(hop_ms), 2)

    gate = evaluate_multicam_sync(
        correlation_score=corr_all,
        measured_drift_ms=drift_ms,
        fps=fps,
    )
    return {
        **gate,
        "offset_sec": round((lag_all * hop_ms) / 1000.0, 4),
        "correlation_score": corr_all,
        "measured_drift_ms": drift_ms,
    }


def measure_music_beat_grid(
    audio_path: str,
    *,
    has_authorized_music: bool = True,
    hop_ms: int = 20,
    max_duration_sec: float = 24.0,
) -> dict[str, Any]:
    """用能量通量自相关实测音乐 BPM、非零首拍偏移与置信度，再经 P2 门控决策。"""
    env = _decode_energy_envelope(audio_path, hop_ms=hop_ms, max_duration_sec=max_duration_sec)
    if len(env) < 40:
        gate = evaluate_music_phrase_gate(
            beat_confidence=0.0, phrase_confidence=0.0, has_authorized_music=has_authorized_music,
        )
        return {**gate, "bpm": 0.0, "beat_zero_sec": 0.0, "beat_confidence": 0.0}

    flux = [max(0.0, env[i] - env[i - 1]) for i in range(1, len(env))]
    mean_f = sum(flux) / len(flux)
    centered = [x - mean_f for x in flux]
    energy = sum(x * x for x in centered)
    if energy <= 1e-10:
        gate = evaluate_music_phrase_gate(
            beat_confidence=0.0, phrase_confidence=0.0, has_authorized_music=has_authorized_music,
        )
        return {**gate, "bpm": 0.0, "beat_zero_sec": 0.0, "beat_confidence": 0.0}

    # 70..180 BPM 对应周期 0.333s..0.857s
    min_lag = max(5, int((60.0 / 180.0) * 1000.0 / hop_ms))
    max_lag = min(len(centered) // 3, int((60.0 / 70.0) * 1000.0 / hop_ms))
    best_lag = min_lag
    best_r = 0.0
    for lag in range(min_lag, max(min_lag + 1, max_lag + 1)):
        num = sum(centered[i] * centered[i + lag] for i in range(len(centered) - lag))
        den = math.sqrt(
            sum(centered[i] ** 2 for i in range(len(centered) - lag))
            * sum(centered[i + lag] ** 2 for i in range(len(centered) - lag))
        )
        r = (num / den) if den > 1e-10 else 0.0
        if r > best_r:
            best_r = r
            best_lag = lag

    beat_sec = (best_lag * hop_ms) / 1000.0
    bpm = round(60.0 / beat_sec, 2) if beat_sec > 0 else 0.0
    # 寻找 [0, best_lag) 内最强的非零首拍相位
    best_phase = 0
    best_phase_sum = -1.0
    for phase in range(best_lag):
        s = sum(flux[pos] for pos in range(phase, len(flux), best_lag))
        if s > best_phase_sum:
            best_phase_sum = s
            best_phase = phase
    beat_zero_sec = round(((best_phase + 1) * hop_ms) / 1000.0, 4)
    beat_conf = round(max(0.0, min(1.0, best_r)), 4)
    # 4 拍一小节的乐句周期检验
    bar_lag = best_lag * 4
    phrase_conf = 0.0
    if bar_lag < len(centered) - 4:
        num_b = sum(centered[i] * centered[i + bar_lag] for i in range(len(centered) - bar_lag))
        den_b = math.sqrt(
            sum(centered[i] ** 2 for i in range(len(centered) - bar_lag))
            * sum(centered[i + bar_lag] ** 2 for i in range(len(centered) - bar_lag))
        )
        phrase_conf = round(max(0.0, min(1.0, (num_b / den_b) if den_b > 1e-10 else 0.0)), 4)

    gate = evaluate_music_phrase_gate(
        beat_confidence=beat_conf,
        phrase_confidence=phrase_conf,
        has_authorized_music=has_authorized_music,
    )
    return {
        **gate,
        "bpm": bpm,
        "beat_zero_sec": beat_zero_sec,
        "beat_confidence": beat_conf,
        "phrase_confidence": phrase_conf,
    }

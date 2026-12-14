"""口播剪辑执行服务（#13）。

把模型的 **口播剪辑决策（SpeechEditPlan）** 落到 ``Timeline``：
- 按保留片段源内裁切（视频轨 + 原声音频轨同步裁切）；
- 删除段不进入时间线；字幕按保留语音时间重映射；
- 校验失败 / 空结果时保持现有时间线不变（事务式构造 → 最后一次性写入）；
- 写黑板 ``speech_edit_plan`` / ``speech_edit_applied``、工作区产物 ``reports/speech-edit-plan-v<version>.json``；
- 不改 Agent 决策逻辑（判断由模型生成 plan，本服务只校验并执行）。

本模块不做 I/O 之外的 Agent 编排；能力由插件 ``speech_edit_apply`` 调用。
"""

from __future__ import annotations

import copy
import json
import os
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

from clipwright.schema.harness_entry import (
    SpeechEditAction,
    SpeechEditItem,
    SpeechEditPlan,
    SpeechEditPlanStatus,
    compute_estimated_duration,
    normalise_speech_edit_plan,
    ordered_keep_items,
    remap_words_to_target,
    validate_speech_edit_plan,
)
from clipwright.schema.timeline import Clip, ClipKind, Timeline, Track

_EPS = 1e-6


@dataclass
class SpeechEditApplyResult:
    ok: bool = True
    error: str = ""
    plan_id: str = ""
    version: int = 0
    duration_sec: float = 0.0
    clip_count: int = 0
    caption_count: int = 0
    warnings: list[str] = field(default_factory=list)
    dry_run: bool = False
    timeline: Optional[Timeline] = None

    def to_public(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "error": self.error,
            "plan_id": self.plan_id,
            "version": self.version,
            "duration_sec": self.duration_sec,
            "clip_count": self.clip_count,
            "caption_count": self.caption_count,
            "warnings": list(self.warnings),
            "dry_run": self.dry_run,
        }


def _now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _uid(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:10]}"


# ── 时间线定位 / 持久化 ──────────────────────────────────────────────────────


def load_task_timeline(task_id: str) -> Optional[Timeline]:
    try:
        from clipwright.services import task_blackboard as bb
        from clipwright.services.task_project_sync import resolve_timeline
    except Exception:  # noqa: BLE001
        return None
    board = bb.get(str(task_id or "")) if task_id else {}
    for key in ("final_timeline", "timeline"):
        raw = board.get(key) if isinstance(board, dict) else None
        data = resolve_timeline(raw) if raw is not None else None
        if isinstance(data, dict) and isinstance(data.get("tracks"), list):
            try:
                return Timeline.model_validate(data)
            except Exception:  # noqa: BLE001
                continue
    return None


def load_project_timeline(project_id: str) -> Optional[Timeline]:
    pid = str(project_id or "").strip()
    if not pid:
        return None
    try:
        from clipwright.services.project_manager import ProjectManager

        proj = ProjectManager().load(pid)
        if not isinstance(proj, dict):
            return None
        raw = proj.get("timeline")
        if isinstance(raw, dict):
            return Timeline.model_validate(raw)
    except Exception:  # noqa: BLE001
        return None
    return Timeline()


def save_task_and_project_timeline(
    timeline: Timeline, *, task_id: str = "", project_id: str = "", source: str = "speech_edit_apply",
) -> None:
    payload = timeline.model_dump(mode="json")
    if task_id:
        try:
            from clipwright.services import task_blackboard as bb

            bb.put(str(task_id), "timeline", payload, by="edit")
        except Exception as exc:  # noqa: BLE001
            from clipwright.config import logger

            logger.warning("口播剪辑写黑板时间线失败 %s: %s", task_id, exc)
    pid = str(project_id or "").strip()
    if pid:
        try:
            from clipwright.services.project_manager import ProjectManager

            mgr = ProjectManager()
            proj = mgr.load(pid)
            if isinstance(proj, dict):
                proj["timeline"] = payload
                mgr.save(pid, proj)
        except Exception as exc:  # noqa: BLE001
            from clipwright.config import logger

            logger.warning("口播剪辑写项目时间线失败 %s: %s", pid, exc)
    if task_id:
        try:
            from clipwright.services.task_events import emit

            tracks = len(timeline.tracks or [])
            clips = sum(len(t.clips or []) for t in (timeline.tracks or []))
            emit(
                str(task_id), "artifact",
                f"口播剪辑已落到时间线（{tracks} 轨 / {clips} 片段）",
                {"kind": "timeline", "project_id": pid, "tracks": tracks, "clips": clips,
                 "incremental": True, "source": source},
            )
        except Exception:  # noqa: BLE001
            pass


def workspace_for(project_id: str = "", workspace_root: str = ""):
    """尽力定位工作区（用于写产物；没有也不阻断时间线写入）。"""
    try:
        from clipwright.services.workspace import Workspace

        pid = str(project_id or "").strip()
        if pid:
            ws = Workspace(pid)
            if ws.exists:
                return ws
    except Exception:  # noqa: BLE001
        pass
    try:
        root = str(workspace_root or "").strip()
        if root:
            meta = Path(root) / ".workspace.json"
            if meta.is_file():
                data = json.loads(meta.read_text(encoding="utf-8"))
                pid = str(data.get("project_id") or "")
                if pid:
                    from clipwright.services.workspace import Workspace

                    ws = Workspace(pid)
                    if ws.exists:
                        return ws
    except Exception:  # noqa: BLE001
        pass
    return None


def _resolve_source_path(plan: SpeechEditPlan, *, project_id: str, workspace_root: str, ws) -> str:
    """把 plan.source_path / source_asset_id 解析成真实文件路径。"""
    candidates: list[Path] = []
    raw = str(plan.source_path or "").strip()
    if raw:
        p = Path(raw)
        candidates.append(p)
        if ws is not None:
            candidates.append(ws.dirs().root / raw)
            candidates.append(ws.dirs().materials / raw)
    root = Path(workspace_root) if workspace_root else None
    if root is not None and raw:
        candidates.append(root / raw)
        candidates.append(root / "materials" / raw)
    for cand in candidates:
        try:
            if cand.is_file():
                return str(cand.resolve())
        except OSError:
            continue
    # 回退：通过工作区素材解析（source_asset_id / source_path 都试）
    try:
        from clipwright.services.recognition import resolve_asset

        if ws is not None:
            for ref in (plan.source_asset_id, plan.source_path):
                if not str(ref or "").strip():
                    continue
                try:
                    entry = resolve_asset(ws, str(ref))
                    return str(Path(str(entry["path"])).resolve())
                except Exception:  # noqa: BLE001
                    continue
    except Exception:  # noqa: BLE001
        pass
    return raw


# ── plan 持久化 / 读取 / PATCH ───────────────────────────────────────────────


def _plan_artifact_path(ws, version: int) -> Path:
    base = ws.dirs().reports
    base.mkdir(parents=True, exist_ok=True)
    return base / f"speech-edit-plan-v{int(version or 1)}.json"


def save_speech_edit_plan(
    plan: SpeechEditPlan, *, task_id: str = "", project_id: str = "", workspace_root: str = "",
    status: Optional[str] = None, event_reason: str = "updated",
) -> SpeechEditPlan:
    plan = normalise_speech_edit_plan(plan)
    if status:
        plan.status = status
    payload = plan.model_dump(mode="json")
    ws = workspace_for(project_id, workspace_root)
    if ws is not None:
        try:
            path = _plan_artifact_path(ws, plan.version)
            path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        except Exception as exc:  # noqa: BLE001
            from clipwright.config import logger

            logger.warning("口播剪辑计划产物写入失败: %s", exc)
    if task_id:
        try:
            from clipwright.services import task_blackboard as bb

            bb.put(str(task_id), "speech_edit_plan", payload, by="edit")
        except Exception as exc:  # noqa: BLE001
            from clipwright.config import logger

            logger.warning("口播剪辑计划写黑板失败 %s: %s", task_id, exc)
        try:
            from clipwright.services.task_events import emit

            evt_type = "speech_edit_plan_applied" if event_reason == "applied" else "speech_edit_plan_updated"
            emit(
                str(task_id), evt_type,
                f"口播剪辑计划{'已应用' if event_reason == 'applied' else '已更新'}（v{plan.version}，{plan.status}）",
                {"plan_id": plan.plan_id, "version": plan.version, "status": plan.status,
                 "item_count": len(plan.items), "estimated_duration_sec": plan.estimated_duration_sec,
                 "phase": event_reason},
            )
        except Exception:  # noqa: BLE001
            pass
    return plan


def load_latest_plan(task_id: str) -> Optional[dict[str, Any]]:
    if not task_id:
        return None
    try:
        from clipwright.services import task_blackboard as bb

        raw = (bb.get(str(task_id)) or {}).get("speech_edit_plan")
        if isinstance(raw, dict):
            return raw
    except Exception:  # noqa: BLE001
        return None
    return None


def patch_speech_edit_plan(
    task_id: str, body: dict[str, Any], *, project_id: str = "", workspace_root: str = "",
) -> tuple[Optional[SpeechEditPlan], str, int]:
    """用户前端编辑计划：乐观锁（version 必须匹配）→ 校验 → 新版本落盘。

    返回 ``(plan, error, http_status)``；不直接改时间线（由用户消息触发主 Agent 重新应用）。
    """
    raw = load_latest_plan(task_id)
    if not isinstance(raw, dict):
        return None, "口播剪辑计划不存在", 404
    try:
        current = SpeechEditPlan.model_validate(raw)
    except Exception as exc:  # noqa: BLE001
        return None, f"口播剪辑计划无效: {exc}", 422
    try:
        expected_version = int(body.get("version"))
    except (TypeError, ValueError):
        return None, "缺少有效的 version（乐观锁）", 422
    if expected_version != current.version:
        return None, f"版本冲突：当前版本 {current.version}，请求版本 {expected_version}", 409
    updated = copy.deepcopy(current)
    items_patch = body.get("items")
    if isinstance(items_patch, list):
        by_id = {str(i.id): i for i in updated.items}
        for patch in items_patch:
            if not isinstance(patch, dict):
                continue
            iid = str(patch.get("id") or "").strip()
            if not iid:
                continue
            target = by_id.get(iid)
            if target is None:
                # 允许通过 PATCH 新增 item（需要完整源区间）
                try:
                    new_item = SpeechEditItem.model_validate(patch)
                except Exception as exc:  # noqa: BLE001
                    return None, f"新增片段无效: {exc}", 422
                updated.items.append(new_item)
                by_id[iid] = new_item
                continue
            for field_name in ("action", "reason_code", "reason", "order", "src_start_sec", "src_end_sec", "text"):
                if field_name in patch:
                    try:
                        setattr(target, field_name, patch[field_name])
                    except Exception:  # noqa: BLE001
                        return None, f"字段 {field_name} 更新失败", 422
            if str(target.action) == SpeechEditAction.CUT.value and str(target.reason_code) == "keep":
                target.reason_code = "other"
    if isinstance(body.get("source_duration_sec"), (int, float)) and float(body["source_duration_sec"]) > 0:
        updated.source_duration_sec = float(body["source_duration_sec"])
    errors = validate_speech_edit_plan(updated)
    if errors:
        return None, "; ".join(errors[:10]), 422
    updated.version = int(current.version) + 1
    updated.status = SpeechEditPlanStatus.DRAFT.value
    updated.updated_at = _now()
    saved = save_speech_edit_plan(updated, task_id=task_id, project_id=project_id,
                                  workspace_root=workspace_root, event_reason="updated")
    return saved, "", 200


# ── 执行落到 Timeline ────────────────────────────────────────────────────────


def _ensure_track(timeline: Timeline, kind: str, name: str, prefer_index: int) -> Track:
    for t in timeline.tracks:
        if str(t.kind) == kind and int(t.index) == prefer_index:
            return t
    for t in timeline.tracks:
        if str(t.kind) == kind:
            return t
    idx = prefer_index
    used = {int(t.index) for t in timeline.tracks}
    while idx in used:
        idx += 1
    track = Track(id=_uid("t"), name=name, kind=kind, index=idx)
    timeline.tracks.append(track)
    timeline.tracks.sort(key=lambda t: int(t.index))
    return track


def _ensure_overlay_track(timeline: Timeline) -> Track:
    """口播剪辑叠加轨（kind=video 且 index>0 → render 视为 overlay）。"""
    for t in timeline.tracks:
        if bool((t.metadata or {}).get("speech_edit_overlay")):
            return t
    used = {int(t.index) for t in timeline.tracks}
    idx = 4 if 4 not in used else max(used | {0}) + 1
    if idx <= 0:
        idx = max(used | {0}) + 1
    track = Track(
        id=_uid("t"), name="叠加轨", kind=ClipKind.VIDEO, index=idx,
        metadata={"speech_edit_overlay": True},
    )
    timeline.tracks.append(track)
    timeline.tracks.sort(key=lambda t: int(t.index))
    return track


def _strip_previous_speech_edit_clips(timeline: Timeline) -> list[Clip]:
    """移除上一次口播剪辑写入的片段（重放/重算不产生重复片段）；返回被移除的 caption 供重映射。

    既有字幕片段按口播原片源时间记录，口播粗剪后必须整体重映射——
    这里收集并移除旧字幕片段（避免旧时间字幕残留与新字幕并存），再按新计划重建字幕。
    """
    removed_captions: list[Clip] = []
    for track in timeline.tracks:
        is_caption_track = str(track.kind) == "caption"
        kept: list[Clip] = []
        for clip in (track.clips or []):
            kind = str(clip.kind)
            if is_caption_track or kind == "caption":
                removed_captions.append(clip)
                continue
            meta = clip.metadata or {}
            mine = (
                getattr(clip, "speech_edit_item_id", None) is not None
                or bool(meta.get("speech_edit"))
                or str(meta.get("speech_edit_plan_id") or "") != ""
            )
            if mine:
                continue
            kept.append(clip)
        track.clips = kept
    return removed_captions


def _overlap_len(a_start: float, a_end: float, b_start: float, b_end: float) -> float:
    return max(0.0, min(a_end, b_end) - max(a_start, b_start))


def _existing_caption_text_for_item(
    clipped_captions: list[Clip], src_start: float, src_end: float,
) -> str:
    parts: list[str] = []
    clips_sorted = sorted(clipped_captions, key=lambda c: float(c.start_sec or 0))
    for cap in clips_sorted:
        cs = float(getattr(cap, "source_start_sec", None) if getattr(cap, "source_start_sec", None) is not None
                   else (cap.metadata or {}).get("source_start_sec", cap.start_sec) or 0)
        ce = float(getattr(cap, "source_end_sec", None) if getattr(cap, "source_end_sec", None) is not None
                   else (cap.metadata or {}).get("source_end_sec", cs + float(cap.duration_sec or 0)) or cs)
        if _overlap_len(cs, ce, src_start, src_end) > _EPS:
            txt = str(getattr(cap, "text", "") or "").strip()
            if txt:
                parts.append(txt)
    return " ".join(parts).strip()


def apply_speech_edit_plan(
    timeline: Timeline,
    plan: SpeechEditPlan,
    *,
    task_id: str = "",
    project_id: str = "",
    workspace_root: str = "",
    dry_run: bool = False,
    idempotency_key: str = "",
) -> SpeechEditApplyResult:
    """把口播剪辑决策落到时间线（事务：全部校验/构造成功后才写回）。"""
    plan = normalise_speech_edit_plan(plan) if plan.plan_id or plan.items else plan
    errors = validate_speech_edit_plan(plan)
    if errors:
        return SpeechEditApplyResult(ok=False, error="; ".join(errors[:10]), plan_id=plan.plan_id, version=plan.version)

    # 幂等：同 plan/version/key 已应用过 → 直接返回记录
    if idempotency_key and task_id:
        try:
            from clipwright.services import task_blackboard as bb

            applied = (bb.get(str(task_id)) or {}).get("speech_edit_applied")
            if isinstance(applied, dict) and applied.get("idempotency_key") == idempotency_key:
                return SpeechEditApplyResult(
                    ok=True, plan_id=str(applied.get("plan_id") or plan.plan_id),
                    version=int(applied.get("version") or plan.version),
                    duration_sec=float(applied.get("duration_sec") or 0),
                    clip_count=int(applied.get("clip_count") or 0),
                    caption_count=int(applied.get("caption_count") or 0),
                    warnings=["idempotent_replay"],
                )
        except Exception:  # noqa: BLE001
            pass

    ws = workspace_for(project_id, workspace_root)
    source_path = _resolve_source_path(plan, project_id=project_id, workspace_root=workspace_root, ws=ws)
    warnings: list[str] = []
    if not source_path or not Path(source_path).is_file():
        warnings.append(f"source_not_found:{source_path}")
        if dry_run:
            return SpeechEditApplyResult(ok=False, error=f"源素材不存在: {source_path}", warnings=warnings,
                                         plan_id=plan.plan_id, version=plan.version, dry_run=True)
        return SpeechEditApplyResult(ok=False, error=f"源素材不存在: {source_path}", warnings=warnings,
                                     plan_id=plan.plan_id, version=plan.version)

    new_timeline = copy.deepcopy(timeline) if timeline is not None else Timeline()
    if not new_timeline.tracks:
        new_timeline.tracks = []
    old_captions = _strip_previous_speech_edit_clips(new_timeline)

    video_track = _ensure_track(new_timeline, ClipKind.VIDEO.value, "视频轨", 0)
    caption_track = _ensure_track(new_timeline, ClipKind.CAPTION.value, "字幕轨", 2)
    audio_track = _ensure_track(new_timeline, ClipKind.AUDIO.value, "音频轨", 3)

    keeps = ordered_keep_items(plan)
    src_id = str(plan.source_asset_id or "")
    offset = 0.0
    clip_count = 0
    caption_count = 0

    def _resolve_overlay_asset(raw: str) -> str:
        ref = str(raw or "").strip()
        if not ref:
            return ""
        candidates: list[Path] = [Path(ref)]
        if ws is not None:
            candidates.extend([ws.dirs().root / ref, ws.dirs().materials / ref])
        if str(workspace_root or "").strip():
            candidates.extend([Path(workspace_root) / ref, Path(workspace_root) / "materials" / ref])
        for cand in candidates:
            try:
                if cand.is_file():
                    return str(cand.resolve())
            except OSError:
                continue
        if ws is not None:
            try:
                from clipwright.services.recognition import resolve_asset

                entry = resolve_asset(ws, ref)
                return str(Path(str(entry["path"])).resolve())
            except Exception:  # noqa: BLE001
                return ""
        return ""

    # 先行解析 overlay 真实素材，构造仅含实际落地 overlay 的 effective_plan，
    # 保证词级时间戳映射与真实放置后的视频/音频时间轴完全一致（缺失素材不会造成后续词级漂移）。
    resolved_overlays: list[tuple[int, Any, str]] = []
    for ov_idx, ov in enumerate(plan.overlays):
        ov_dur = float(ov.duration_sec or 0.0)
        if ov_dur <= _EPS:
            continue
        ov_asset = _resolve_overlay_asset(ov.asset_id)
        if not ov_asset:
            warnings.append(f"overlay_skipped_missing_asset:{ov.type or 'overlay'}")
            continue
        resolved_overlays.append((ov_idx, ov, ov_asset))

    effective_plan = plan.model_copy(update={"overlays": [ov for _, ov, _ in resolved_overlays]})
    mapped_all_words = remap_words_to_target(effective_plan, [
        dict(w) if isinstance(w, dict) else {"word": getattr(w, "word", ""),
                                              "start_sec": getattr(w, "start_sec", 0),
                                              "end_sec": getattr(w, "end_sec", 0)}
        for cap in old_captions for w in ((getattr(cap, "metadata", None) or {}).get("words") or [])
    ])

    def _place_overlay(ov, ov_asset: str, *, after_key: str, ov_idx: int) -> None:
        """把已解析存在的 overlay（B-roll 等）放到当前 offset 并推进时长。"""
        nonlocal offset, clip_count
        ov_dur = float(ov.duration_sec or 0.0)
        if ov_dur <= _EPS:
            return
        overlay_track = _ensure_overlay_track(new_timeline)
        meta = dict(ov.metadata or {})
        meta.update({
            "speech_edit": True,
            "speech_edit_plan_id": plan.plan_id,
            "speech_edit_plan_version": plan.version,
            "speech_edit_item_id": f"overlay:{after_key}:{ov_idx}",
            "overlay_type": str(ov.type or ""),
            "speech_edit_overlay": True,
        })
        overlay_track.clips.append(Clip(
            id=_uid("c"), kind=ClipKind.VIDEO, asset_id=ov_asset, track_id=overlay_track.id,
            start_sec=round(offset, 6), duration_sec=round(ov_dur, 6),
            metadata=meta,
        ))
        clip_count += 1
        offset += ov_dur

    for item in keeps:
        src_start = float(item.src_start_sec)
        src_end = float(item.src_end_sec)
        dur = max(0.0, src_end - src_start)
        if dur <= _EPS:
            continue
        label = str(item.text or "").strip()[:80]
        base_meta = {
            "speech_edit": True,
            "speech_edit_plan_id": plan.plan_id,
            "speech_edit_plan_version": plan.version,
            "speech_edit_item_id": item.id,
            "source_asset_id": src_id,
            "source_start_sec": src_start,
            "source_end_sec": src_end,
            "reason_code": item.reason_code,
        }
        v_clip = Clip(
            id=_uid("c"), kind=ClipKind.VIDEO, asset_id=source_path, track_id=video_track.id,
            start_sec=round(offset, 6), duration_sec=round(dur, 6),
            source_offset_sec=round(src_start, 6),
            source_asset_id=src_id or None,
            source_start_sec=src_start, source_end_sec=src_end,
            speech_edit_item_id=item.id, original_audio=True,
            metadata={**base_meta, "label": label},
        )
        video_track.clips.append(v_clip)
        a_clip = Clip(
            id=_uid("c"), kind=ClipKind.AUDIO, asset_id=source_path, track_id=audio_track.id,
            start_sec=round(offset, 6), duration_sec=round(dur, 6),
            source_offset_sec=round(src_start, 6), volume=1.0,
            source_asset_id=src_id or None,
            source_start_sec=src_start, source_end_sec=src_end,
            speech_edit_item_id=item.id, original_audio=True,
            metadata={**base_meta, "original_audio": True, "narration": True, "label": label},
        )
        audio_track.clips.append(a_clip)
        clip_count += 2

        caption_text = str(item.text or "").strip() or _existing_caption_text_for_item(old_captions, src_start, src_end)
        item_words = [w for w in mapped_all_words if str(w.get("speech_edit_item_id")) == str(item.id)]
        if caption_text or item_words:
            cap_clip = Clip(
                id=_uid("c"), kind=ClipKind.CAPTION, asset_id=source_path, track_id=caption_track.id,
                start_sec=round(offset, 6), duration_sec=round(dur, 6),
                source_offset_sec=round(src_start, 6),
                source_asset_id=src_id or None,
                source_start_sec=src_start, source_end_sec=src_end,
                speech_edit_item_id=item.id, original_audio=None,
                text=caption_text,
                metadata={**base_meta, "words": item_words},
            )
            caption_track.clips.append(cap_clip)
            caption_count += 1
        offset += dur
        for ov_idx, ov, ov_asset in resolved_overlays:
            if str(ov.after_item_id or "") == str(item.id):
                _place_overlay(ov, ov_asset, after_key=str(item.id), ov_idx=ov_idx)
    # 未指定 after_item_id 的 overlays 顺延到末尾
    for ov_idx, ov, ov_asset in resolved_overlays:
        if not str(ov.after_item_id or "").strip():
            _place_overlay(ov, ov_asset, after_key="end", ov_idx=ov_idx)

    total = round(offset, 6)
    if total <= _EPS:
        return SpeechEditApplyResult(ok=False, error="口播剪辑结果为空（没有可保留片段）",
                                     plan_id=plan.plan_id, version=plan.version, warnings=warnings)
    new_timeline.duration_sec = total
    new_timeline.speech_edit_ref = {
        "plan_id": plan.plan_id, "version": plan.version,
        "source_asset_id": src_id, "source_path": source_path,
        "applied_at": _now(),
    }
    try:
        from clipwright.schema.subtitle import SubtitleFeatureRecord

        new_timeline.subtitle_feature_state.subtitles = SubtitleFeatureRecord(
            status="ready", generated_at=_now(), count=caption_count, source="speech_edit_apply",
        )
        if mapped_all_words:
            new_timeline.subtitle_feature_state.word_highlight = SubtitleFeatureRecord(
                status="ready", generated_at=_now(), count=caption_count, source="speech_edit_apply",
            )
    except Exception:  # noqa: BLE001
        pass

    if dry_run:
        return SpeechEditApplyResult(
            ok=True, plan_id=plan.plan_id, version=plan.version, duration_sec=total,
            clip_count=clip_count, caption_count=caption_count, warnings=warnings, dry_run=True,
        )

    # 一次性写入：黑板 / 项目 / 产物 / 计划状态
    save_task_and_project_timeline(new_timeline, task_id=task_id, project_id=project_id)
    plan_out = plan.model_copy(deep=True)
    plan_out.status = SpeechEditPlanStatus.APPLIED.value
    save_speech_edit_plan(plan_out, task_id=task_id, project_id=project_id, workspace_root=workspace_root,
                          event_reason="applied")
    if task_id:
        try:
            from clipwright.services import task_blackboard as bb

            bb.put(str(task_id), "speech_edit_applied", {
                "plan_id": plan.plan_id, "version": plan.version,
                "idempotency_key": idempotency_key,
                "duration_sec": total, "clip_count": clip_count, "caption_count": caption_count,
                "source_asset_id": src_id, "source_path": source_path,
                "applied_at": _now(),
            }, by="edit")
        except Exception:  # noqa: BLE001
            pass
    return SpeechEditApplyResult(
        ok=True, plan_id=plan.plan_id, version=plan.version, duration_sec=total,
        clip_count=clip_count, caption_count=caption_count, warnings=warnings,
        timeline=new_timeline,
    )

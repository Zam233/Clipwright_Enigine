"""局部剪辑提案、差异预演、幂等应用与稳定版本撤销服务（M4-01 / M4-02）。

核心保障（REV-02 / REV-03）：
1. 创建提案只计算差异与冲突，绝不修改项目时间线；
2. 应用前原子校验项目单调修订号、锁状态、依赖摘要与幂等键；
3. 相同幂等键同参数重放原回执，同键异参数返回 409 冲突；
4. 撤销按稳定 ``version_id`` 恢复，若应用后存在后续手改则拒绝覆盖并保留新稿。
"""

from __future__ import annotations

import copy
import hashlib
import json
import os
import tempfile
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Sequence

from clipwright.services.project_manager import ProjectManager, ProjectRevisionConflict
from clipwright.services.task_project_sync import LAST_WRITER_EDITOR, stamp_writer
from clipwright.services.versioning import VersionManager

_LEDGER_LOCK = threading.RLock()


class ProposalError(RuntimeError):
    """提案业务异常基类。"""

    def __init__(self, code: str, message: str, *, status_code: int = 409, extra: dict[str, Any] | None = None) -> None:
        self.code = code
        self.message = message
        self.status_code = status_code
        self.extra = dict(extra or {})
        super().__init__(message)


class ProposalNotFoundError(ProposalError):
    def __init__(self, proposal_id: str) -> None:
        super().__init__("proposal_not_found", f"提案不存在: {proposal_id}", status_code=404)


class ProposalConflictError(ProposalError):
    def __init__(self, code: str, message: str, *, extra: dict[str, Any] | None = None) -> None:
        super().__init__(code, message, status_code=409, extra=extra)


def _ledger_path(manager: ProjectManager, project_id: str) -> Path:
    return manager.project_dir(project_id) / "edit_proposals.json"


def _load_ledger(manager: ProjectManager, project_id: str) -> dict[str, Any]:
    path = _ledger_path(manager, project_id)
    if not path.is_file():
        return {"schema_version": 1, "proposals": {}, "idempotency": {}}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            data.setdefault("schema_version", 1)
            data.setdefault("proposals", {})
            data.setdefault("idempotency", {})
            return data
    except Exception:  # noqa: BLE001
        pass
    return {"schema_version": 1, "proposals": {}, "idempotency": {}}


def _save_ledger(manager: ProjectManager, project_id: str, ledger: dict[str, Any]) -> None:
    path = _ledger_path(manager, project_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(ledger, fh, ensure_ascii=False, indent=2)
        os.replace(tmp, str(path))
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _params_hash(payload: dict[str, Any]) -> str:
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True, default=str)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]


def _find_clip_in_timeline(timeline: dict[str, Any], clip_id: str) -> tuple[dict[str, Any], dict[str, Any], int] | None:
    for track in timeline.get("tracks") or []:
        if not isinstance(track, dict):
            continue
        clips = track.get("clips") or []
        for idx, clip in enumerate(clips):
            if isinstance(clip, dict) and str(clip.get("id") or "") == clip_id:
                return track, clip, idx
    return None


def _dependency_digest(
    timeline: dict[str, Any],
    clip_ids: Sequence[str],
    replacement: dict[str, Any],
    *,
    policy_digest: str = "",
) -> str:
    """计算影响区依赖摘要（锁状态、原片段身份、替换素材存在性、权限策略）。"""
    rows: list[dict[str, Any]] = []
    for cid in sorted(str(x) for x in clip_ids):
        found = _find_clip_in_timeline(timeline, cid)
        if not found:
            rows.append({"id": cid, "missing": True})
            continue
        track, clip, _ = found
        meta = clip.get("metadata") if isinstance(clip.get("metadata"), dict) else {}
        rows.append({
            "id": cid,
            "track_id": track.get("id"),
            "track_locked": bool(track.get("locked")),
            "asset_id": clip.get("asset_id"),
            "start_sec": clip.get("start_sec"),
            "duration_sec": clip.get("duration_sec"),
            "source_start_sec": clip.get("source_start_sec"),
            "source_end_sec": clip.get("source_end_sec"),
            "locks": meta.get("locks") if isinstance(meta.get("locks"), dict) else {},
        })
    rep_path = str(replacement.get("local_path") or "").strip()
    rep_exists = Path(rep_path).is_file() if rep_path else True
    return _params_hash({
        "rows": rows,
        "rep_asset": replacement.get("asset_id") or "",
        "rep_window": replacement.get("window_id") or "",
        "rep_exists": rep_exists,
        "policy_digest": policy_digest,
    })


def _compute_preview_and_conflicts(
    timeline: dict[str, Any],
    target_clip_ids: Sequence[str],
    replacement: dict[str, Any],
    *,
    allow_fields: Sequence[str] = ("asset", "source_window"),
) -> tuple[dict[str, Any], dict[str, Any], list[dict[str, Any]]]:
    """在不修改原时间线的前提下，模拟替换并产出 (new_timeline, diff, conflicts)。"""
    allow = set(str(f) for f in allow_fields)
    new_tl = copy.deepcopy(timeline)
    conflicts: list[dict[str, Any]] = []
    touched_clips: list[dict[str, Any]] = []
    affected_tracks: set[str] = set()
    adjacent_transitions: list[dict[str, Any]] = []

    rep_local = str(replacement.get("local_path") or "").strip()
    if rep_local and not Path(rep_local).is_file():
        conflicts.append({
            "code": "asset_removed",
            "clip_id": "",
            "message": f"替换素材文件不存在: {Path(rep_local).name}",
        })

    old_total = float(timeline.get("duration_sec") or 0.0)
    duration_delta = 0.0

    for cid in target_clip_ids:
        found = _find_clip_in_timeline(new_tl, str(cid))
        if not found:
            conflicts.append({
                "code": "clip_not_found",
                "clip_id": str(cid),
                "message": f"未找到片段 {cid}",
            })
            continue
        track, clip, idx = found
        meta = dict(clip.get("metadata") or {}) if isinstance(clip.get("metadata"), dict) else {}
        locks = meta.get("locks") if isinstance(meta.get("locks"), dict) else {}

        if track.get("locked"):
            conflicts.append({
                "code": "track_locked",
                "clip_id": str(cid),
                "track_id": str(track.get("id") or ""),
                "message": f"轨道 {track.get('name') or track.get('id')} 已锁定，禁止修改",
            })
            continue

        want_asset_change = bool(
            replacement.get("asset_id")
            and str(replacement.get("asset_id")) != str(clip.get("asset_id") or "")
        )
        want_window_change = (
            replacement.get("source_in_sec") is not None
            or replacement.get("source_out_sec") is not None
        )
        want_slot_change = (
            replacement.get("duration_sec") is not None
            and abs(float(replacement["duration_sec"]) - float(clip.get("duration_sec") or 0.0)) > 1e-4
        )

        if want_asset_change and (locks.get("lock_asset") or "asset" not in allow):
            conflicts.append({
                "code": "lock_asset",
                "clip_id": str(cid),
                "message": f"片段 {cid} 已锁定素材，无法替换资产",
            })
            continue
        if want_window_change and (locks.get("lock_source_window") or "source_window" not in allow):
            conflicts.append({
                "code": "lock_source_window",
                "clip_id": str(cid),
                "message": f"片段 {cid} 已锁定源区间，无法调整入出点",
            })
            continue
        if want_slot_change and (locks.get("lock_timeline_slot") or "timeline_slot" not in allow):
            conflicts.append({
                "code": "lock_timeline_slot",
                "clip_id": str(cid),
                "message": f"片段 {cid} 不允许改动成片位置或时长（仅换画面默认保总长）",
            })
            continue

        # 检查替换窗口是否足以覆盖当前成片时长（仅当明确给了源窗口且不允许改时长）
        if replacement.get("source_in_sec") is not None and replacement.get("source_out_sec") is not None:
            avail_dur = float(replacement["source_out_sec"]) - float(replacement["source_in_sec"])
            req_dur = float(clip.get("duration_sec") or 0.0) * float(clip.get("speed") or 1.0)
            if avail_dur > 0 and avail_dur + 1e-4 < req_dur and "timeline_slot" not in allow:
                conflicts.append({
                    "code": "too_short",
                    "clip_id": str(cid),
                    "message": f"备选时长 {avail_dur:.2f}s 短于当前片段 {req_dur:.2f}s",
                })
                continue

        before_summary = {
            "asset_id": clip.get("asset_id"),
            "source_start_sec": clip.get("source_start_sec"),
            "source_end_sec": clip.get("source_end_sec"),
            "duration_sec": clip.get("duration_sec"),
            "actual_window_id": meta.get("actual_window_id", ""),
        }

        if "asset" in allow and replacement.get("asset_id"):
            clip["asset_id"] = str(replacement.get("local_path") or replacement["asset_id"])
            clip["source_asset_id"] = str(replacement["asset_id"])
            if replacement.get("local_path"):
                meta["local_path"] = str(replacement["local_path"])
            if replacement.get("url"):
                meta["url"] = str(replacement["url"])
            if replacement.get("title"):
                meta["source_title"] = str(replacement["title"])
            if replacement.get("window_id"):
                meta["actual_window_id"] = str(replacement["window_id"])
            if replacement.get("shot_ref"):
                meta["actual_shot_ref"] = str(replacement["shot_ref"])
            if replacement.get("verification"):
                meta["verification"] = str(replacement["verification"])
            if replacement.get("evidence") is not None:
                meta["evidence"] = list(replacement["evidence"])[:6]
            meta["media_mode"] = str(replacement.get("media_mode") or "direct_source")

        if "source_window" in allow:
            if replacement.get("source_in_sec") is not None:
                in_s = max(0.0, float(replacement["source_in_sec"]))
                clip["source_start_sec"] = in_s
                clip["source_offset_sec"] = 0.0 if meta.get("media_mode") == "pretrimmed" else in_s
            if replacement.get("source_out_sec") is not None:
                clip["source_end_sec"] = max(0.0, float(replacement["source_out_sec"]))

        if "timeline_slot" in allow and replacement.get("duration_sec") is not None:
            new_d = max(0.1, float(replacement["duration_sec"]))
            duration_delta += new_d - float(clip.get("duration_sec") or 0.0)
            clip["duration_sec"] = new_d

        clip["metadata"] = meta
        affected_tracks.add(str(track.get("id") or ""))
        clips_list = track.get("clips") or []
        if clip.get("transition_in"):
            adjacent_transitions.append({"clip_id": str(cid), "edge": "in", "transition": clip["transition_in"]})
        if idx + 1 < len(clips_list) and isinstance(clips_list[idx + 1], dict) and clips_list[idx + 1].get("transition_in"):
            adjacent_transitions.append({
                "clip_id": str(clips_list[idx + 1].get("id") or ""),
                "edge": "next_in",
                "transition": clips_list[idx + 1]["transition_in"],
            })
        touched_clips.append({
            "clip_id": str(cid),
            "track_id": str(track.get("id") or ""),
            "before": before_summary,
            "after": {
                "asset_id": clip.get("asset_id"),
                "source_start_sec": clip.get("source_start_sec"),
                "source_end_sec": clip.get("source_end_sec"),
                "duration_sec": clip.get("duration_sec"),
                "actual_window_id": meta.get("actual_window_id", ""),
            },
        })

    if abs(duration_delta) > 1e-6:
        new_tl["duration_sec"] = round(max(0.0, old_total + duration_delta), 6)

    diff = {
        "touched_clips": touched_clips,
        "affected_tracks": sorted(affected_tracks),
        "adjacent_transitions": adjacent_transitions,
        "audio_affected": False,
        "captions_affected": False,
        "animations_affected": False,
        "duration_delta_sec": round(duration_delta, 6),
    }
    return new_tl, diff, conflicts


def create_proposal(
    manager: ProjectManager,
    project_id: str,
    *,
    base_revision: int,
    target_clip_ids: Sequence[str],
    replacement: dict[str, Any],
    allow_fields: Sequence[str] = ("asset", "source_window"),
    task_id: str = "",
    run_id: str = "",
    board_revision: int = 0,
    policy_digest: str = "",
) -> dict[str, Any]:
    """创建局部替换提案并计算差异与冲突，绝不改动项目时间线。"""
    with _LEDGER_LOCK:
        project = manager.load(project_id)
        if project is None:
            raise ProposalError("project_not_found", f"项目不存在: {project_id}", status_code=404)
        cur_rev = int(project.get("revision") or 0)
        if int(base_revision) != cur_rev:
            raise ProposalConflictError(
                "revision_mismatch",
                f"项目版本已变更（期望 r{base_revision}，当前 r{cur_rev}），请刷新后重算差异",
                extra={"expected_revision": int(base_revision), "actual_revision": cur_rev},
            )
        timeline = project.get("timeline")
        if not isinstance(timeline, dict) or not isinstance(timeline.get("tracks"), list):
            raise ProposalError("empty_timeline", "项目尚无时间线", status_code=400)

        _preview_tl, diff, conflicts = _compute_preview_and_conflicts(
            timeline, target_clip_ids, replacement, allow_fields=allow_fields,
        )
        dep_digest = _dependency_digest(
            timeline, target_clip_ids, replacement, policy_digest=policy_digest,
        )
        pid = f"prop_{uuid.uuid4().hex[:12]}"
        record = {
            "schema_version": 1,
            "proposal_id": pid,
            "project_id": project_id,
            "task_id": str(task_id or ""),
            "run_id": str(run_id or ""),
            "base_revision": cur_rev,
            "board_revision": int(board_revision or 0),
            "policy_digest": str(policy_digest or ""),
            "dependency_digest": dep_digest,
            "target_clip_ids": [str(c) for c in target_clip_ids],
            "allow_fields": [str(f) for f in allow_fields],
            "replacement": dict(replacement),
            "touched_ids": [t["clip_id"] for t in diff["touched_clips"]],
            "diff": diff,
            "conflicts": conflicts,
            "status": "pending",
            "applied_revision": None,
            "pre_apply_version_id": "",
            "created_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        }
        ledger = _load_ledger(manager, project_id)
        ledger["proposals"][pid] = record
        _save_ledger(manager, project_id, ledger)
        return record


def apply_proposal(
    manager: ProjectManager,
    project_id: str,
    proposal_id: str,
    *,
    base_revision: int,
    idempotency_key: str,
    version_manager: VersionManager | None = None,
) -> dict[str, Any]:
    """原子校验修订号、锁与依赖摘要，带幂等保护与稳定版本快照落地提案。"""
    idem_key = str(idempotency_key or "").strip()
    if not idem_key:
        raise ProposalError("missing_idempotency_key", "apply 必须提供 idempotency_key", status_code=400)

    req_hash = _params_hash({
        "op": "apply",
        "project_id": project_id,
        "proposal_id": proposal_id,
        "base_revision": int(base_revision),
    })

    with _LEDGER_LOCK:
        ledger = _load_ledger(manager, project_id)
        idem_rec = (ledger.get("idempotency") or {}).get(f"apply:{idem_key}")
        if isinstance(idem_rec, dict):
            if idem_rec.get("params_hash") == req_hash:
                return dict(idem_rec["receipt"])
            raise ProposalConflictError(
                "idempotency_param_mismatch",
                f"幂等键 {idem_key} 已被不同参数使用",
            )

        prop = (ledger.get("proposals") or {}).get(proposal_id)
        if not isinstance(prop, dict):
            raise ProposalNotFoundError(proposal_id)
        if prop.get("status") != "pending":
            raise ProposalConflictError(
                f"proposal_{prop.get('status')}",
                f"提案当前状态为 {prop.get('status')}，不可应用",
                extra={"status": prop.get("status")},
            )
        if prop.get("conflicts"):
            raise ProposalConflictError(
                "unresolved_conflicts",
                "提案存在未解决冲突（锁或素材限制），禁止应用",
                extra={"conflicts": prop["conflicts"]},
            )

        project = manager.load(project_id)
        if project is None:
            raise ProposalError("project_not_found", f"项目不存在: {project_id}", status_code=404)
        cur_rev = int(project.get("revision") or 0)
        if cur_rev != int(base_revision) or cur_rev != int(prop["base_revision"]):
            prop["status"] = "stale"
            _save_ledger(manager, project_id, ledger)
            raise ProposalConflictError(
                "revision_mismatch",
                f"项目在预览期间已变更（提案基线 r{prop['base_revision']}，当前 r{cur_rev}）",
                extra={"expected_revision": int(prop["base_revision"]), "actual_revision": cur_rev},
            )

        timeline = project.get("timeline") or {}
        cur_dep = _dependency_digest(
            timeline,
            prop.get("target_clip_ids") or [],
            prop.get("replacement") or {},
            policy_digest=str(prop.get("policy_digest") or ""),
        )
        if cur_dep != prop.get("dependency_digest"):
            prop["status"] = "stale"
            _save_ledger(manager, project_id, ledger)
            raise ProposalConflictError(
                "dependency_changed",
                "锁定状态、目标素材或策略在预览期间已变化，旧提案已失效",
            )

        new_tl, _diff, live_conflicts = _compute_preview_and_conflicts(
            timeline,
            prop.get("target_clip_ids") or [],
            prop.get("replacement") or {},
            allow_fields=prop.get("allow_fields") or ("asset", "source_window"),
        )
        if live_conflicts:
            prop["status"] = "stale"
            prop["conflicts"] = live_conflicts
            _save_ledger(manager, project_id, ledger)
            raise ProposalConflictError(
                "unresolved_conflicts",
                "最新状态存在冲突，已拒绝应用",
                extra={"conflicts": live_conflicts},
            )

        vm = version_manager or VersionManager(project_id)
        pre_vid = vm.snapshot(copy.deepcopy(timeline), label=f"before:{proposal_id}")

        stamped = stamp_writer(new_tl, f"{LAST_WRITER_EDITOR}:proposal:{proposal_id}", sig=False)
        try:
            saved = manager.save(project_id, {"timeline": stamped}, expect_revision=cur_rev)
        except ProjectRevisionConflict as exc:
            prop["status"] = "stale"
            _save_ledger(manager, project_id, ledger)
            raise ProposalConflictError(
                "revision_mismatch",
                str(exc),
                extra={"expected_revision": exc.expected_revision, "actual_revision": exc.actual_revision},
            ) from exc

        new_rev = int(saved.get("revision") or (cur_rev + 1))
        receipt = {
            "schema_version": 1,
            "proposal_id": proposal_id,
            "project_id": project_id,
            "status": "applied",
            "applied_revision": new_rev,
            "pre_apply_version_id": pre_vid,
            "idempotency_key": idem_key,
            "diff": prop["diff"],
        }
        prop["status"] = "applied"
        prop["applied_revision"] = new_rev
        prop["pre_apply_version_id"] = pre_vid
        ledger.setdefault("idempotency", {})[f"apply:{idem_key}"] = {
            "params_hash": req_hash,
            "receipt": receipt,
        }
        _save_ledger(manager, project_id, ledger)
        return receipt


def cancel_proposal(
    manager: ProjectManager,
    project_id: str,
    proposal_id: str,
) -> dict[str, Any]:
    """幂等取消待应用提案，不写时间线；已应用则报冲突。"""
    with _LEDGER_LOCK:
        ledger = _load_ledger(manager, project_id)
        prop = (ledger.get("proposals") or {}).get(proposal_id)
        if not isinstance(prop, dict):
            raise ProposalNotFoundError(proposal_id)
        status = str(prop.get("status") or "")
        if status == "cancelled":
            return {"schema_version": 1, "proposal_id": proposal_id, "status": "cancelled"}
        if status == "applied":
            raise ProposalConflictError(
                "already_applied",
                "提案已应用，不能取消；请使用 undo 接口撤销",
            )
        prop["status"] = "cancelled"
        _save_ledger(manager, project_id, ledger)
        return {"schema_version": 1, "proposal_id": proposal_id, "status": "cancelled"}


def undo_proposal(
    manager: ProjectManager,
    project_id: str,
    proposal_id: str,
    *,
    current_revision: int,
    idempotency_key: str,
    version_manager: VersionManager | None = None,
) -> dict[str, Any]:
    """按稳定 pre_apply_version_id 撤销提案；若之后已有手改则拒绝覆盖。"""
    idem_key = str(idempotency_key or "").strip()
    if not idem_key:
        raise ProposalError("missing_idempotency_key", "undo 必须提供 idempotency_key", status_code=400)

    req_hash = _params_hash({
        "op": "undo",
        "project_id": project_id,
        "proposal_id": proposal_id,
        "current_revision": int(current_revision),
    })

    with _LEDGER_LOCK:
        ledger = _load_ledger(manager, project_id)
        idem_rec = (ledger.get("idempotency") or {}).get(f"undo:{idem_key}")
        if isinstance(idem_rec, dict):
            if idem_rec.get("params_hash") == req_hash:
                return dict(idem_rec["receipt"])
            raise ProposalConflictError(
                "idempotency_param_mismatch",
                f"幂等键 {idem_key} 已被不同参数使用",
            )

        prop = (ledger.get("proposals") or {}).get(proposal_id)
        if not isinstance(prop, dict):
            raise ProposalNotFoundError(proposal_id)
        if prop.get("status") != "applied":
            raise ProposalConflictError(
                f"proposal_{prop.get('status')}",
                f"提案当前状态为 {prop.get('status')}，无法撤销",
            )

        project = manager.load(project_id)
        if project is None:
            raise ProposalError("project_not_found", f"项目不存在: {project_id}", status_code=404)
        cur_rev = int(project.get("revision") or 0)
        applied_rev = int(prop.get("applied_revision") or -1)
        if cur_rev != int(current_revision) or cur_rev != applied_rev:
            raise ProposalConflictError(
                "subsequent_edits_exist",
                f"提案应用后已发生后续编辑（应用版本 r{applied_rev}，当前 r{cur_rev}），保留新稿未撤销",
                extra={"applied_revision": applied_rev, "actual_revision": cur_rev},
            )

        pre_vid = str(prop.get("pre_apply_version_id") or "")
        vm = version_manager or VersionManager(project_id)
        snap = vm.goto_by_id(pre_vid)
        if snap is None or "data" not in snap:
            raise ProposalError(
                "snapshot_missing",
                f"无法按稳定 ID {pre_vid} 找到应用前快照",
                status_code=409,
            )

        restored_tl = snap["data"]
        saved = manager.save(project_id, {"timeline": restored_tl}, expect_revision=cur_rev)
        new_rev = int(saved.get("revision") or (cur_rev + 1))
        receipt = {
            "schema_version": 1,
            "proposal_id": proposal_id,
            "project_id": project_id,
            "status": "undone",
            "restored_version_id": pre_vid,
            "revision": new_rev,
            "idempotency_key": idem_key,
        }
        prop["status"] = "undone"
        prop["undone_revision"] = new_rev
        ledger.setdefault("idempotency", {})[f"undo:{idem_key}"] = {
            "params_hash": req_hash,
            "receipt": receipt,
        }
        _save_ledger(manager, project_id, ledger)
        return receipt

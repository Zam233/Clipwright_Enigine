"""预览画布框选批注持久化与上下文解析服务（M1-BE-2 / M1-BE-3）。

- 持久化：原子写入 `<workspace>/annotations/comments.json`（无工作区时回退 `data/annotations/<session_id>.json`）；
- 上下文解析：根据 `VisualComment` 关联时间线 Clip、素材与所属幕脚本，供 `context_loader` 注入主 Agent 与幕 Subagent；
- 路径校验：拒绝绝对路径与 `..` 路径穿越（遵守 AGENTS.md 不变量 #18）。
"""

from __future__ import annotations

import json
import os
import threading
import time
from pathlib import Path
from typing import Any, Optional

from clipwright.config import logger
from clipwright.schema.visual_comment import (
    VisualComment,
    VisualCommentPatchRequest,
    VisualCommentStatus,
)

_LOCK = threading.RLock()


def _safe_rel_path(path_str: str) -> str:
    """校验并规整工作区相对路径；非法路径直接抛 ValueError。"""
    raw = str(path_str or "").strip().replace("\\", "/")
    if not raw:
        return ""
    if raw.startswith("/") or (len(raw) >= 2 and raw[1] == ":"):
        raise ValueError(f"批注附件路径必须为工作区相对路径: {raw!r}")
    parts = [p for p in raw.split("/") if p]
    if any(p == ".." for p in parts):
        raise ValueError(f"批注附件路径禁止路径穿越: {raw!r}")
    return "/".join(parts)


def _sanitize_comment(comment: VisualComment, *, session_id: str, project_id: str) -> VisualComment:
    data = comment.model_dump()
    if session_id:
        data["session_id"] = session_id
    if project_id and not data.get("project_id"):
        data["project_id"] = project_id
    data["annotated_frame_path"] = _safe_rel_path(data.get("annotated_frame_path", ""))
    data["crop_frame_path"] = _safe_rel_path(data.get("crop_frame_path", ""))
    data["attached_material_paths"] = [
        _safe_rel_path(p) for p in (data.get("attached_material_paths") or []) if str(p or "").strip()
    ]
    return VisualComment.model_validate(data)


def _store_path(session_id: str, project_id: str = "") -> Path:
    """优先落到项目工作区 `<ws_root>/annotations/comments.json`，否则回退到会话独立文件。"""
    if project_id:
        try:
            from clipwright.services.workspace import Workspace

            ws = Workspace(project_id)
            if ws.exists:
                return ws.dirs().root / "annotations" / "comments.json"
        except Exception as exc:  # noqa: BLE001
            logger.warning("定位批注工作区失败（回退 data/annotations）%s: %s", project_id, exc)
    safe_sid = "".join(ch if ch.isalnum() or ch in ("-", "_") else "_" for ch in str(session_id or "default"))
    return Path("data") / "annotations" / f"{safe_sid}.json"


def _load_all(path: Path) -> list[dict[str, Any]]:
    if not path.is_file():
        return []
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(raw, list):
            return [r for r in raw if isinstance(r, dict)]
        if isinstance(raw, dict) and isinstance(raw.get("comments"), list):
            return [r for r in raw["comments"] if isinstance(r, dict)]
    except Exception as exc:  # noqa: BLE001
        logger.warning("读取批注文件失败 %s: %s", path, exc)
    return []


def _save_all(path: Path, rows: list[dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".json.part")
    tmp.write_text(
        json.dumps({"comments": rows, "updated_at": round(time.time(), 3)}, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    os.replace(tmp, path)


def list_comments(session_id: str, *, project_id: str = "") -> list[VisualComment]:
    path = _store_path(session_id, project_id)
    with _LOCK:
        rows = _load_all(path)
    out: list[VisualComment] = []
    for row in rows:
        try:
            item = VisualComment.model_validate(row)
            if session_id and item.session_id and item.session_id != session_id:
                continue
            out.append(item)
        except Exception:  # noqa: BLE001
            continue
    return out


def upsert_batch(
    session_id: str,
    comments: list[VisualComment],
    *,
    project_id: str = "",
    force_status: Optional[VisualCommentStatus] = None,
) -> list[VisualComment]:
    """批量写入/更新批注（按 comment_id 幂等合并），返回本次落盘的列表。"""
    now = round(time.time(), 3)
    sanitized: list[VisualComment] = []
    for item in comments:
        c = _sanitize_comment(item, session_id=session_id, project_id=project_id)
        if force_status is not None:
            c = c.model_copy(update={"status": force_status, "updated_at": now})
        else:
            c = c.model_copy(update={"updated_at": now})
        sanitized.append(c)

    path = _store_path(session_id, project_id)
    with _LOCK:
        existing = _load_all(path)
        by_id: dict[str, dict[str, Any]] = {
            str(r.get("comment_id") or ""): r for r in existing if r.get("comment_id")
        }
        order: list[str] = [str(r.get("comment_id") or "") for r in existing if r.get("comment_id")]
        for c in sanitized:
            dumped = c.model_dump(mode="json")
            if c.comment_id not in by_id:
                order.append(c.comment_id)
            else:
                dumped["created_at"] = by_id[c.comment_id].get("created_at", dumped["created_at"])
            by_id[c.comment_id] = dumped
        _save_all(path, [by_id[cid] for cid in order if cid in by_id])
    return sanitized


def update_comment(
    session_id: str,
    comment_id: str,
    patch: VisualCommentPatchRequest,
    *,
    project_id: str = "",
) -> Optional[VisualComment]:
    effective_pid = project_id or patch.project_id
    path = _store_path(session_id, effective_pid)
    with _LOCK:
        rows = _load_all(path)
        updated_item: Optional[VisualComment] = None
        new_rows: list[dict[str, Any]] = []
        for row in rows:
            if str(row.get("comment_id") or "") == comment_id:
                merged = dict(row)
                if patch.comment is not None:
                    merged["comment"] = patch.comment
                if patch.status is not None:
                    merged["status"] = patch.status
                if patch.resolution_note is not None:
                    merged["resolution_note"] = patch.resolution_note
                if patch.scene_id is not None:
                    merged["scene_id"] = patch.scene_id
                if patch.target_clip_ids is not None:
                    merged["target_clip_ids"] = list(patch.target_clip_ids)
                merged["updated_at"] = round(time.time(), 3)
                updated_item = VisualComment.model_validate(merged)
                new_rows.append(updated_item.model_dump(mode="json"))
            else:
                new_rows.append(row)
        if updated_item is None:
            return None
        _save_all(path, new_rows)
    return updated_item


def delete_comment(session_id: str, comment_id: str, *, project_id: str = "") -> bool:
    path = _store_path(session_id, project_id)
    with _LOCK:
        rows = _load_all(path)
        kept = [r for r in rows if str(r.get("comment_id") or "") != comment_id]
        if len(kept) == len(rows):
            return False
        _save_all(path, kept)
    return True


def resolve_clip_context(
    timeline: Optional[dict[str, Any]],
    comment: VisualComment | dict[str, Any],
) -> dict[str, Any]:
    """根据批注的 target_clip_ids / time_sec / scene_id 提取完整命中上下文。"""
    c = comment if isinstance(comment, VisualComment) else VisualComment.model_validate(comment)
    tl = timeline if isinstance(timeline, dict) else {}
    target_ids = set(c.target_clip_ids or [])
    matched_clips: list[dict[str, Any]] = []
    time_hits: list[dict[str, Any]] = []

    for track in tl.get("tracks") or []:
        if not isinstance(track, dict):
            continue
        track_name = str(track.get("name") or track.get("id") or "")
        for clip in track.get("clips") or []:
            if not isinstance(clip, dict):
                continue
            cid = str(clip.get("id") or "")
            start = float(clip.get("start_sec") or 0.0)
            dur = float(clip.get("duration_sec") or 0.0)
            summary = {
                "id": cid,
                "kind": clip.get("kind"),
                "track": track_name,
                "scene_id": clip.get("scene_id") or "",
                "shot_id": clip.get("shot_id") or "",
                "asset_id": clip.get("asset_id") or "",
                "start_sec": round(start, 3),
                "duration_sec": round(dur, 3),
                "text": clip.get("text"),
                "font": clip.get("font"),
                "font_color": clip.get("font_color"),
                "metadata": clip.get("metadata") or {},
            }
            if cid and cid in target_ids:
                matched_clips.append(summary)
            elif start - 0.05 <= c.time_sec <= start + dur + 0.05:
                time_hits.append(summary)

    clips_out = matched_clips or time_hits[:6]
    scene_id = c.scene_id
    scene_span: dict[str, Any] | None = None
    for span in tl.get("scenes") or []:
        if not isinstance(span, dict):
            continue
        sid = str(span.get("scene_id") or "")
        if scene_id and sid == scene_id:
            scene_span = span
            break
        if not scene_id:
            s0 = float(span.get("start_sec") or 0.0)
            s1 = float(span.get("end_sec") or 0.0)
            if s0 <= c.time_sec <= s1:
                scene_id = sid
                scene_span = span
                break

    if not scene_id:
        for cl in clips_out:
            if cl.get("scene_id"):
                scene_id = str(cl["scene_id"])
                break

    return {
        "comment_id": c.comment_id,
        "time_sec": c.time_sec,
        "timecode": c.timecode or f"{int(c.time_sec // 60):02d}:{c.time_sec % 60:05.2f}",
        "scene_id": scene_id,
        "scene_span": scene_span,
        "bbox": c.bbox.model_dump(),
        "comment": c.comment,
        "matched_clips": clips_out,
        "annotated_frame_path": c.annotated_frame_path,
        "crop_frame_path": c.crop_frame_path,
        "attached_material_paths": list(c.attached_material_paths),
    }

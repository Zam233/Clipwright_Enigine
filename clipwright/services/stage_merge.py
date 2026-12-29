"""阶段结果合并（PRD §3.5）：语义与老编排器的 `_merge_agent_result` 一致。

原实现（老编排器 `_merge_agent_result`）：

- 非控制键并入共享结果；
- 控制键 `{timeline, agent_name, decision, error, status}` 排除（否则下游
  `script_skeleton` 会被灌进 `agent_name`/`decision` 之类垃圾）；
- `timeline` 以总线为准。

这里唯一新增的是"写入必须带归属"（`by=stage`），以便黑板做单向覆盖校验。
"""

from __future__ import annotations

import copy
from typing import Any

from clipwright.config import logger
from clipwright.services import task_blackboard as bb

#: 不许进黑板的控制键（沿用管线语义 + plugin payload）
CONTROL_KEYS: frozenset[str] = frozenset({
    "timeline", "agent_name", "decision", "error", "status", "payload",
})

#: 各阶段输出里可以进黑板的业务键（白名单，防止 Agent 私货污染下游）
MERGE_KEYS: dict[str, tuple[str, ...]] = {
    "structure": ("script_skeleton", "scenes"),
    "material": ("candidate_clips", "material_notes", "material_gaps"),
    "edit": ("edit_notes", "cut_decisions", "sound_intents", "edit_gaps"),
    "animation": ("animation_plan", "generated_mg_count"),
    "audio": ("audio_notes", "audio_timeline", "captions"),
    "quality": ("issues", "redo_agent"),
}

#: 会写时间线的阶段：任一阶段结束都刷新 timeline + final_timeline（软编排可任意顺序）
TIMELINE_STAGES: frozenset[str] = frozenset({"edit", "animation", "audio"})

#: 各阶段主要拥有的轨类型（同阶段重跑可更新自己的轨；别的阶段的既有轨受保护不被覆写）
STAGE_TRACK_KINDS: dict[str, frozenset[str]] = {
    "edit": frozenset({"video", "image"}),
    "animation": frozenset({"animation", "text"}),
    "audio": frozenset({"audio", "caption"}),
}


def _as_timeline_dict(value: Any) -> dict[str, Any] | None:
    """Timeline / dict / 文件指针 → 可变 dict（浅转换失败返回 None）。"""
    if isinstance(value, dict):
        if value.get("path") and not value.get("tracks"):
            try:
                import json
                from pathlib import Path

                raw = Path(str(value["path"])).read_text(encoding="utf-8")
                data = json.loads(raw)
                return data if isinstance(data, dict) else None
            except Exception:  # noqa: BLE001 — 指针坏了按无旧时间线处理
                return None
        return value
    dump = getattr(value, "model_dump", None)
    if callable(dump):
        try:
            return dict(dump(mode="json"))
        except TypeError:
            return dict(dump())
        except Exception:  # noqa: BLE001
            return None
    return None


def _track_kind(track: dict[str, Any]) -> str:
    return str(track.get("kind") or "")


def _track_signature(track: dict[str, Any]) -> tuple[str, str]:
    """轨级身份：(kind, role)；动画按 metadata.layer 区分多图层，其它按 name。"""
    kind = _track_kind(track)
    meta = track.get("metadata") if isinstance(track.get("metadata"), dict) else {}
    layer = str(meta.get("layer") or "").strip()
    if kind == "animation" and layer:
        return (kind, f"layer:{layer}")
    name = str(track.get("name") or "").strip()
    if name:
        return (kind, f"name:{name}")
    return (kind, "")


def _has_clips(track: dict[str, Any]) -> bool:
    clips = track.get("clips")
    return bool(clips) if isinstance(clips, list) else False


def _merge_timeline_tracks(
    stage: str,
    existing: dict[str, Any] | None,
    incoming: dict[str, Any],
) -> dict[str, Any]:
    """按轨合并时间线：保护既有轨不被不同阶段覆写，同时允许本阶段更新自己的轨。

    - 按 `track.id` 或 `(kind, layer/name)` 命中已有轨；
    - 本阶段拥有该轨类型 → 用新轨替换（重跑刷新自己的产物）；
    - 非本阶段拥有 → 既有轨有内容时保留；既有轨为空且新轨有内容时补位；
    - 无命中时：拥有轨按同 kind 单轨替换或追加；非拥有轨仅在已有同 kind 轨
      空位时补位（有内容则跳过，避免空占位/旧估算覆写成品轨）。
    """
    existing = existing if isinstance(existing, dict) else {}
    merged_base: dict[str, Any] = copy.deepcopy(existing) if existing else {}
    inc = copy.deepcopy(incoming)

    for key, value in inc.items():
        if key == "tracks":
            continue
        if key == "metadata" and isinstance(value, dict):
            base_meta = merged_base.get("metadata")
            merged_meta = dict(base_meta) if isinstance(base_meta, dict) else {}
            merged_meta.update(value)
            merged_base["metadata"] = merged_meta
        elif value is not None:
            merged_base[key] = value

    prev_tracks = [
        copy.deepcopy(t) for t in (merged_base.get("tracks") or []) if isinstance(t, dict)
    ]
    inc_tracks = [t for t in (inc.get("tracks") or []) if isinstance(t, dict)]

    def _is_storyboard_anchor(track: dict[str, Any]) -> bool:
        meta = track.get("metadata") if isinstance(track.get("metadata"), dict) else {}
        if meta.get("storyboard_anchor"):
            return True
        clips = track.get("clips") if isinstance(track.get("clips"), list) else []
        return bool(clips) and all(
            isinstance(c, dict)
            and isinstance(c.get("metadata"), dict)
            and c["metadata"].get("storyboard_anchor")
            for c in clips
        )

    prev_tracks = [t for t in prev_tracks if not _is_storyboard_anchor(t)]
    inc_tracks = [t for t in inc_tracks if not _is_storyboard_anchor(t)]
    stage_owns = STAGE_TRACK_KINDS.get(str(stage or ""), frozenset())

    def _find_match(track: dict[str, Any]) -> int:
        tid = str(track.get("id") or "")
        if tid:
            for idx, ex in enumerate(prev_tracks):
                if str(ex.get("id") or "") == tid:
                    return idx
        if str(stage) == "animation" and _track_kind(track) == "video":
            incoming_ids = {
                str(c.get("id") or "") for c in (track.get("clips") or [])
                if isinstance(c, dict) and c.get("id")
            }
            if incoming_ids:
                for idx, ex in enumerate(prev_tracks):
                    if _track_kind(ex) != "video":
                        continue
                    existing_ids = {
                        str(c.get("id") or "") for c in (ex.get("clips") or [])
                        if isinstance(c, dict) and c.get("id")
                    }
                    if incoming_ids & existing_ids:
                        return idx
        sig = _track_signature(track)
        if sig[1]:
            for idx, ex in enumerate(prev_tracks):
                if _track_signature(ex) == sig:
                    return idx
        return -1

    for track in inc_tracks:
        kind = _track_kind(track)
        owned = kind in stage_owns
        match_idx = _find_match(track)
        if match_idx >= 0:
            ex = prev_tracks[match_idx]
            if owned:
                prev_tracks[match_idx] = track
            elif not _has_clips(ex) and _has_clips(track):
                prev_tracks[match_idx] = track
            elif str(stage) == "animation" and kind == "video":
                # Animation may update framing without replacing the edit-owned source clip.
                by_id = {
                    str(c.get("id") or ""): c for c in (ex.get("clips") or [])
                    if isinstance(c, dict) and c.get("id")
                }
                for incoming_clip in track.get("clips") or []:
                    if not isinstance(incoming_clip, dict):
                        continue
                    target_clip = by_id.get(str(incoming_clip.get("id") or ""))
                    if target_clip is None:
                        continue
                    incoming_meta = incoming_clip.get("metadata") if isinstance(incoming_clip.get("metadata"), dict) else {}
                    if "framing_keyframes" in incoming_clip:
                        target_clip["framing_keyframes"] = copy.deepcopy(incoming_clip["framing_keyframes"])
                    if "framing_keyframes" in incoming_meta:
                        target_meta = dict(target_clip.get("metadata") or {})
                        target_meta["framing_keyframes"] = copy.deepcopy(incoming_meta["framing_keyframes"])
                        target_clip["metadata"] = target_meta
            continue
        if owned:
            same_kind_existing = [
                i for i, ex in enumerate(prev_tracks) if _track_kind(ex) == kind
            ]
            same_kind_incoming = [
                t for t in inc_tracks if _track_kind(t) == kind
            ]
            if (
                len(same_kind_existing) == 1
                and len(same_kind_incoming) == 1
                and not _track_signature(prev_tracks[same_kind_existing[0]])[1]
            ):
                prev_tracks[same_kind_existing[0]] = track
            else:
                prev_tracks.append(track)
        else:
            same_kind_idx = [
                i for i, ex in enumerate(prev_tracks) if _track_kind(ex) == kind
            ]
            with_content = [i for i in same_kind_idx if _has_clips(prev_tracks[i])]
            if with_content or not _has_clips(track):
                continue
            empty_idx = [i for i in same_kind_idx if not _has_clips(prev_tracks[i])]
            if empty_idx:
                prev_tracks[empty_idx[0]] = track
            else:
                prev_tracks.append(track)

    for idx, track in enumerate(prev_tracks):
        track["index"] = idx
        tr_id = str(track.get("id") or "")
        if tr_id and isinstance(track.get("clips"), list):
            for clip in track["clips"]:
                if isinstance(clip, dict) and not clip.get("track_id"):
                    clip["track_id"] = tr_id

    merged_base["tracks"] = prev_tracks
    durations: list[float] = []
    for tl in (existing, incoming):
        if isinstance(tl, dict):
            try:
                durations.append(float(tl.get("duration_sec") or 0.0))
            except (TypeError, ValueError):
                pass
    clip_end = 0.0
    for track in prev_tracks:
        for clip in track.get("clips") or []:
            if not isinstance(clip, dict):
                continue
            try:
                clip_end = max(
                    clip_end,
                    float(clip.get("start_sec") or 0.0)
                    + float(clip.get("duration_sec") or 0.0),
                )
            except (TypeError, ValueError):
                continue
    durations.append(clip_end)
    if any(d > 0.0 for d in durations):
        merged_base["duration_sec"] = round(max(durations), 3)
    return merged_base


def _extract_captions(timeline: dict[str, Any]) -> list[dict[str, Any]]:
    """从合并后的时间线提取字幕（含词级时间戳与 dubbing 信息）供 edit 等下游消费。"""
    dubbing_any = False
    for track in timeline.get("tracks") or []:
        if not isinstance(track, dict) or _track_kind(track) != "audio":
            continue
        for clip in track.get("clips") or []:
            if isinstance(clip, dict) and (clip.get("metadata") or {}).get("dubbing"):
                dubbing_any = True
    captions: list[dict[str, Any]] = []
    for track in timeline.get("tracks") or []:
        if not isinstance(track, dict):
            continue
        kind = _track_kind(track)
        if kind not in ("caption", "text"):
            continue
        for clip in track.get("clips") or []:
            if not isinstance(clip, dict):
                continue
            meta = clip.get("metadata") if isinstance(clip.get("metadata"), dict) else {}
            text = str(clip.get("text") or meta.get("text") or "").strip()
            if not text or (kind == "text" and meta.get("category") != "caption"):
                continue
            start = float(clip.get("start_sec") or 0.0)
            dur = float(clip.get("duration_sec") or 0.0)
            captions.append({
                "id": str(clip.get("id") or ""),
                "text": text,
                "start_sec": round(start, 3),
                "end_sec": round(start + dur, 3),
                "duration_sec": round(dur, 3),
                "words": list(meta.get("words") or meta.get("word_timestamps") or []),
                "dubbing": bool(meta.get("dubbing") or dubbing_any),
                "voice_id": str(meta.get("voice_id") or ""),
            })
    return captions


def payload_of(result: Any) -> dict[str, Any]:
    """Agent 输出 → 普通 dict（AgentOutputBase 或 dict）。"""
    if isinstance(result, dict):
        return dict(result)
    dump = getattr(result, "model_dump", None)
    if callable(dump):
        try:
            return dict(dump(mode="json"))
        except TypeError:
            return dict(dump())
    return {}


def merge(stage: str, payload: dict[str, Any], *, task_id: str,
          allow: tuple[str, ...] | None = None,
          expect_revision: int | None = None) -> tuple[list[str], list[str]]:
    """把一次阶段输出合并进黑板；返回 `(写入的键, 合并错误)`。

    `timeline` 单独处理：它是渲染真值，允许的写入方向由黑板把关（edit→animation→audio），
    超过 2MB 时自动落盘转指针（否则会被静默丢弃，下游报"缺 timeline"）。
    合并错误必须回传给调用方（stage_subagent 会据此把 status 降为 degraded），
    只打 warning 等于让"时间线没存上"这件事消失。

    `expect_revision` 是 CAS：阶段开跑前记下的黑板代数；提交时若已被别的写入推进，
    **一个键都不写**并回报 `board_conflict`，由调用方重派而不是覆盖别人的产物。
    """
    current_rev = bb.revision(task_id)
    if expect_revision is not None and int(expect_revision) != current_rev:
        return [], [f"board_conflict: 期望 r{int(expect_revision)}，当前 r{current_rev}"]
    keys = allow if allow is not None else MERGE_KEYS.get(stage, ())
    written: list[str] = []
    errors: list[str] = []

    data: dict[str, Any] = {}
    for key in keys:
        if key in CONTROL_KEYS or key not in payload:
            continue
        value = payload.get(key)
        if value is None:
            continue
        if key == "audio_timeline" and hasattr(value, "model_dump"):
            try:
                value = value.model_dump(mode="json")
            except TypeError:
                value = value.model_dump()
        data[key] = value

    prepared: dict[str, Any] = {}
    for key, value in data.items():
        if bb._size_of(value) > bb.MAX_BLACKBOARD_BYTES and not (  # noqa: SLF001
            isinstance(value, dict) and str(value.get("path") or "").strip()
        ):
            spilled = _spill_payload(task_id, key, value)
            if spilled is not None:
                value = spilled
        prepared[key] = value

    if prepared:
        try:
            ok, cur_rev, w_keys = bb.commit(
                task_id, prepared, by=stage, expect_revision=expect_revision,
            )
            if not ok:
                return [], [f"board_conflict: 期望 r{int(expect_revision or 0)}，当前 r{cur_rev}"]
            written.extend(w_keys)
        except bb.BlackboardError as exc:
            logger.warning("黑板书批量合并被拒绝 %s（by=%s）: %s", task_id, stage, exc)
            errors.append(f"batch: {exc}")

    timeline = payload.get("timeline")
    timeline_dict = _as_timeline_dict(timeline) if timeline else None
    # D6（PRD §19.5）：失败阶段的 timeline **不入库**。
    # 空壳时间线一旦写进黑板，下游 animation/audio 会基于空片继续跑，失败点被推得更远。
    _decision = str(payload.get("decision") or "").lower()
    if timeline_dict is not None and _decision in ("fail", "failed") and not timeline_dict.get("tracks"):
        logger.warning("跳过失败阶段的时间线合并 %s（by=%s）", task_id, stage)
        errors.append("timeline 未合并：阶段失败且时间线为空壳")
        timeline_dict = None
    if timeline_dict is not None:
        board = bb.get(task_id) or {}
        existing_tl = _as_timeline_dict(board.get("timeline"))
        if existing_tl is None:
            existing_tl = _as_timeline_dict(board.get("final_timeline"))
        merged = _merge_timeline_tracks(stage, existing_tl, timeline_dict)
        value: Any = merged
        spilled_pointer: dict[str, Any] | None = None
        size = bb._size_of(value)  # noqa: SLF001 — 同族模块，复用大小口径
        if size > bb.MAX_BLACKBOARD_BYTES and not (
            isinstance(value, dict) and value.get("path")
        ):
            # 超大时间线：落盘 + 存指针（读端 `stage_inputs._as_timeline` 已支持）。
            pointer = _spill_timeline(task_id, value)
            if pointer is not None:
                value = pointer
                spilled_pointer = pointer
            else:
                errors.append(f"timeline 过大（{size / 1024 / 1024:.1f}MB）且落盘失败")
                return written, errors
        try:
            bb.put(task_id, "timeline", value, by=stage)
            written.append("timeline")
            # audio-first：将音频时间线/字幕也以独立键写回黑板，供 edit 等下游音画锚定。
            if stage == "audio":
                if "audio_timeline" not in written:
                    bb.put(task_id, "audio_timeline", value, by=stage)
                    written.append("audio_timeline")
                if "captions" not in written:
                    _derived_captions = _extract_captions(merged)
                    if _derived_captions:
                        bb.put(task_id, "captions", _derived_captions, by=stage)
                        written.append("captions")
            # 任一修改时间线的阶段（edit/animation/audio）结束都刷新 final_timeline；
            # 合并已按轨保护既有轨，不会把其它阶段的产物覆写丢失。
            if stage in TIMELINE_STAGES:
                if spilled_pointer is not None:
                    finalized: Any = spilled_pointer
                else:
                    # 定稿前必须过**确定性收尾**（类型 transform / 规范校验 / 片尾授权），
                    # 这是 PRD §4.4 的保留不变量：编排可以交给模型，领域规范不行。
                    from clipwright.services import timeline_finalize

                    plugin = None
                    try:
                        from clipwright.category.registry import CategoryRegistry

                        plugin = CategoryRegistry.get(str(payload.get("category_plugin_id") or ""))
                    except Exception:  # noqa: BLE001 — 拿不到插件就只做片尾
                        plugin = None
                    finalized = timeline_finalize.finalize(
                        merged,
                        plugin=plugin,
                        extra_params=dict(payload.get("extra_params") or {}),
                        pid=task_id,
                    )
                bb.put(task_id, "final_timeline", finalized, by=stage)
                written.append("final_timeline")
        except bb.BlackboardError as exc:
            logger.warning("时间线合并被拒绝 %s（by=%s）: %s", task_id, stage, exc)
            errors.append(f"timeline: {exc}")

    return written, errors


def _spill_payload(task_id: str, key: str, value: Any) -> dict[str, Any] | None:
    """将超出黑板上限的大证据/候选对象落盘到任务工件缓存，返回带摘要的文件指针。"""
    import hashlib
    import json
    import os
    import tempfile
    import uuid

    try:
        cache_dir = _task_cache_dir(task_id)
        cache_dir.mkdir(parents=True, exist_ok=True)
        raw = json.dumps(value, ensure_ascii=False, default=str).encode("utf-8")
        digest = hashlib.sha256(raw).hexdigest()
        art_id = f"{key}_{uuid.uuid4().hex[:8]}"
        target = cache_dir / f"{art_id}.json"
        fd, tmp = tempfile.mkstemp(dir=str(cache_dir), suffix=".tmp")
        try:
            with os.fdopen(fd, "wb") as fh:
                fh.write(raw)
            os.replace(tmp, str(target))
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise
        return {
            "artifact": art_id,
            "path": str(target),
            "sha256": digest,
            "bytes": len(raw),
            "count": len(value) if isinstance(value, (list, dict)) else 1,
        }
    except Exception as exc:  # noqa: BLE001
        logger.warning("黑板大对象落盘失败 %s.%s: %s", task_id, key, exc)
        return None


def _task_cache_dir(task_id: str) -> "Path":
    from clipwright.services.workspace import Workspace, workspace_root

    base = workspace_root()
    ws = Workspace(task_id)
    root = ws.dirs().root if ws.exists else base / "_tasks" / str(task_id)[-12:]
    return root.resolve() / "cache"


def read_task_timeline_pointer(task_id: str, pointer: dict[str, Any]) -> tuple[dict[str, Any] | None, str]:
    """Read an inline timeline artifact only from the target task's own cache."""
    import hashlib
    import json
    from pathlib import Path

    raw_path = str((pointer or {}).get("path") or "").strip()
    if not raw_path:
        return None, "timeline 指针缺少 path"
    try:
        path = Path(raw_path).resolve()
        allowed = _task_cache_dir(task_id)
    except Exception as exc:
        return None, f"timeline 指针路径不可解析: {exc}"
    if not path.is_relative_to(allowed):
        return None, "timeline 指针不在当前任务工件缓存内"
    try:
        raw_bytes = path.read_bytes()
    except OSError as exc:
        return None, f"timeline 工件不可读: {exc}"
    expected_sha = str((pointer or {}).get("sha256") or "").strip()
    if expected_sha and hashlib.sha256(raw_bytes).hexdigest() != expected_sha:
        return None, "timeline 工件校验失败（sha256 不一致）"
    try:
        data = json.loads(raw_bytes.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        return None, f"timeline 工件损坏: {exc}"
    if not isinstance(data, dict) or not isinstance(data.get("tracks"), list):
        return None, "timeline 工件缺少 tracks"
    return data, ""


def write_task_timeline_pointer(task_id: str, timeline: dict[str, Any]) -> dict[str, Any]:
    """Write a new immutable task-owned timeline version and return its pointer."""
    import hashlib
    import json
    import os
    import tempfile
    import uuid

    out_dir = _task_cache_dir(task_id)
    out_dir.mkdir(parents=True, exist_ok=True)
    text = json.dumps(timeline, ensure_ascii=False)
    data = text.encode("utf-8")
    target = out_dir / f"timeline_{uuid.uuid4().hex}.json"
    tmp_path: "Path" | None = None
    try:
        with tempfile.NamedTemporaryFile(mode="wb", dir=out_dir, suffix=".tmp", delete=False) as tmp:
            tmp_path = __import__("pathlib").Path(tmp.name)
            tmp.write(data)
        os.replace(tmp_path, target)
    finally:
        if tmp_path is not None and tmp_path.exists():
            tmp_path.unlink(missing_ok=True)
    return {
        "path": str(target),
        "sha256": hashlib.sha256(data).hexdigest(),
        "bytes": len(data),
    }


def _spill_timeline(task_id: str, timeline: dict) -> dict | None:
    """把超大时间线写到磁盘，返回 `{path, sha256, bytes}` 指针；失败返回 None。"""
    try:
        import hashlib
        import json

        from clipwright.services.workspace import Workspace, workspace_root

        base = workspace_root()
        ws = Workspace(task_id)
        root = ws.dirs().root if ws.exists else base / "_tasks" / str(task_id)[-12:]
        out_dir = root / "cache"
        out_dir.mkdir(parents=True, exist_ok=True)
        path = out_dir / "timeline_spill.json"
        text = json.dumps(timeline, ensure_ascii=False)
        path.write_text(text, encoding="utf-8")
        return {"path": str(path),
                "sha256": hashlib.sha256(text.encode("utf-8")).hexdigest(),
                "bytes": len(text.encode("utf-8"))}
    except Exception as exc:  # noqa: BLE001 — 落盘失败由调用方降级
        logger.warning("时间线落盘失败 %s: %s", task_id, exc)
        return None


__all__ = ["CONTROL_KEYS", "MERGE_KEYS", "STAGE_TRACK_KINDS", "TIMELINE_STAGES", "merge", "payload_of"]

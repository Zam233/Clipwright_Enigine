"""SetClipFramingTool —— 口播视频自主构图运镜关键帧设置工具（M4 B4.6）。

工具只做「校验 + 标准化 + 挂到 clip」，**不写死任何分屏/搬运条件**：
是否把人物平滑侧移腾出展示区、放大景别、加圆角或保持不动，由 Harness/Agent
结合 ``frame_subject_detect`` 的 safe_zones / recommended_avoid_boxes、口播要点
密度、字幕带高度与视觉风格自主决定。

关键帧字段契约（与前端 ``FramingKeyframe`` 一致，保持纯 ``list[dict]``）：
``time_sec``（相对 clip 起点秒）、``scale``、``translate_x``、``translate_y``、
``border_radius``、``easing``，可选 ``crop_rect``（归一化 x/y/w/h）。

真实主 Agent 通常不持有内存中的 timeline：传入 ``task_id`` 时工具从
``task_blackboard`` 读取当前 ``timeline``/``final_timeline``，修改 clip.framing_keyframes
后以 CAS 语义写回；单元/E2E 仍可显式传 ``timeline`` dict（不传 ``task_id``）。
"""
from __future__ import annotations

import copy
import json
import math
import re
from typing import Any

from clipwright.animation.mg.validator import VALID_EASINGS, normalize_easing
from clipwright.config import logger
from clipwright.schema.tool import ToolExecResult, ToolStatus
from clipwright.tool.base import BaseTool

#: 允许出现在单个 framing 关键帧里的字段（未知字段直接报错，避免拼写错误静默失效）
ALLOWED_KEYFRAME_KEYS: frozenset[str] = frozenset(
    {
        "time_sec",
        "scale",
        "translate_x",
        "translate_y",
        "border_radius",
        "easing",
        "crop_rect",
    }
)
_CROP_KEYS: frozenset[str] = frozenset({"x", "y", "w", "h"})
_CUBIC_RE = re.compile(
    r"^cubic-bezier\(\s*([+-]?(?:\d+(?:\.\d*)?|\.\d+))\s*,\s*"
    r"([+-]?(?:\d+(?:\.\d*)?|\.\d+))\s*,\s*"
    r"([+-]?(?:\d+(?:\.\d*)?|\.\d+))\s*,\s*"
    r"([+-]?(?:\d+(?:\.\d*)?|\.\d+))\s*\)$"
)


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _as_finite_number(value: Any) -> float | None:
    if not _is_number(value):
        return None
    try:
        num = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(num):
        return None
    return num


def _normalize_easing(value: Any) -> tuple[str | None, str]:
    """校验并归一 easing；返回 ``(规范值, 诊断)``，失败时规范值为 None。"""
    if isinstance(value, (list, tuple)):
        if len(value) != 4:
            return None, f"cubic-bezier 需要 4 个数值，收到 {len(value)} 个"
        nums = [_as_finite_number(v) for v in value]
        if any(n is None for n in nums):
            return None, "cubic-bezier 控制点必须是有限数值"
        x1, y1, x2, y2 = (float(n) for n in nums)  # type: ignore[arg-type]
        if not (0.0 <= x1 <= 1.0 and 0.0 <= x2 <= 1.0):
            return None, "cubic-bezier 的 x1/x2 必须在 0..1 之间"
        return f"cubic-bezier({x1:g}, {y1:g}, {x2:g}, {y2:g})", ""
    if not isinstance(value, str):
        return None, f"easing 必须是字符串，收到 {type(value).__name__}"
    raw = value.strip()
    if not raw:
        return None, "easing 不能为空字符串"
    m = _CUBIC_RE.match(raw.lower())
    if m:
        x1, y1, x2, y2 = (float(g) for g in m.groups())
        if not (0.0 <= x1 <= 1.0 and 0.0 <= x2 <= 1.0):
            return None, "cubic-bezier 的 x1/x2 必须在 0..1 之间"
        if not all(math.isfinite(v) for v in (x1, y1, x2, y2)):
            return None, "cubic-bezier 控制点必须是有限数值"
        return f"cubic-bezier({x1:g}, {y1:g}, {x2:g}, {y2:g})", ""
    normalized = normalize_easing(raw)
    if isinstance(normalized, str) and normalized in VALID_EASINGS:
        return normalized, ""
    return None, f"未知 easing={raw!r}（允许: {', '.join(sorted(VALID_EASINGS))} 或 cubic-bezier(...)）"


def _normalize_crop_rect(
    raw: Any, index: int
) -> tuple[dict[str, float] | None, str]:
    if raw is None:
        return None, ""
    if not isinstance(raw, dict):
        return None, f"keyframe[{index}].crop_rect 必须是对象 x/y/w/h"
    unknown = sorted(set(raw.keys()) - _CROP_KEYS)
    if unknown:
        return None, f"keyframe[{index}].crop_rect 含未知字段: {unknown}"
    missing = sorted(_CROP_KEYS - set(raw.keys()))
    if missing:
        return None, f"keyframe[{index}].crop_rect 缺少字段: {missing}"
    vals: dict[str, float] = {}
    for key in ("x", "y", "w", "h"):
        num = _as_finite_number(raw.get(key))
        if num is None:
            return None, f"keyframe[{index}].crop_rect.{key} 必须是有限数值"
        vals[key] = num
    if vals["x"] < 0.0 or vals["y"] < 0.0:
        return None, f"keyframe[{index}].crop_rect x/y 不能为负"
    if vals["w"] <= 0.0 or vals["h"] <= 0.0:
        return None, f"keyframe[{index}].crop_rect w/h 必须 > 0"
    if vals["x"] + vals["w"] > 1.0 + 1e-6 or vals["y"] + vals["h"] > 1.0 + 1e-6:
        return None, f"keyframe[{index}].crop_rect 超出画幅范围 (x+w/y+h 必须 ≤ 1)"
    return vals, ""


def _normalize_keyframes(
    raw: Any, *, clip_duration: float | None
) -> tuple[list[dict[str, Any]] | None, str]:
    if raw is None:
        return [], ""
    if isinstance(raw, tuple):
        raw = list(raw)
    if not isinstance(raw, list):
        return None, f"framing_keyframes 必须是列表，收到 {type(raw).__name__}"
    out: list[dict[str, Any]] = []
    for idx, item in enumerate(raw):
        if not isinstance(item, dict):
            return None, f"keyframe[{idx}] 必须是对象，收到 {type(item).__name__}"
        unknown = sorted(set(item.keys()) - set(ALLOWED_KEYFRAME_KEYS))
        if unknown:
            return None, f"keyframe[{idx}] 含未知字段: {unknown}"
        if "time_sec" not in item:
            return None, f"keyframe[{idx}] 缺少 time_sec"
        t_raw = _as_finite_number(item.get("time_sec"))
        if t_raw is None:
            return None, f"keyframe[{idx}].time_sec 必须是有限数值"
        if t_raw < 0.0:
            return None, f"keyframe[{idx}].time_sec 不能为负: {t_raw}"
        if clip_duration is not None and t_raw > clip_duration + 1e-6:
            return None, (
                f"keyframe[{idx}].time_sec={t_raw} 超出 clip 时长 {clip_duration}"
            )
        if clip_duration is not None:
            t_raw = min(t_raw, clip_duration)

        def _field(name: str, default: float) -> tuple[float | None, str]:
            if name not in item or item.get(name) is None:
                return default, ""
            val = _as_finite_number(item.get(name))
            if val is None:
                return None, f"keyframe[{idx}].{name} 必须是有限数值"
            return val, ""

        scale, err = _field("scale", 1.0)
        if err or scale is None:
            return None, err
        if scale <= 0.0:
            return None, f"keyframe[{idx}].scale 必须 > 0，收到 {scale}"
        tx, err = _field("translate_x", 0.0)
        if err or tx is None:
            return None, err
        ty, err = _field("translate_y", 0.0)
        if err or ty is None:
            return None, err
        br, err = _field("border_radius", 0.0)
        if err or br is None:
            return None, err
        if br < 0.0:
            return None, f"keyframe[{idx}].border_radius 不能为负: {br}"

        if "easing" in item and item.get("easing") is not None:
            easing, err = _normalize_easing(item.get("easing"))
            if easing is None:
                return None, f"keyframe[{idx}].{err}"
        else:
            easing = "linear"

        normalized: dict[str, Any] = {
            "time_sec": round(float(t_raw), 6),
            "scale": float(scale),
            "translate_x": float(tx),
            "translate_y": float(ty),
            "border_radius": float(br),
            "easing": easing,
        }
        if "crop_rect" in item and item.get("crop_rect") is not None:
            crop, err = _normalize_crop_rect(item.get("crop_rect"), idx)
            if err or crop is None:
                return None, err
            normalized["crop_rect"] = crop
        out.append(normalized)

    # 稳定按时间排序（同一时间保持原始输入顺序）
    out.sort(key=lambda kf: float(kf["time_sec"]))
    return out, ""


def _coerce_timeline(raw: Any) -> dict[str, Any] | None:
    if raw is None:
        return None
    if hasattr(raw, "model_dump"):
        try:
            data = raw.model_dump(mode="json")
            return data if isinstance(data, dict) else None
        except Exception:  # noqa: BLE001 — 模型序列化失败按缺失处理
            return None
    if isinstance(raw, str):
        text = raw.strip()
        # 只接受内联 JSON 对象；绝不按本地文件路径读取（避免任意文件读取/路径探测）
        if not text.startswith("{"):
            return None
        try:
            raw = json.loads(text)
        except (OSError, json.JSONDecodeError, ValueError):
            return None
    return raw if isinstance(raw, dict) else None


def _find_clip(
    timeline: Any, clip_id: str
) -> tuple[Any | None, dict[str, Any] | None, float | None]:
    """按 clip_id 在 timeline（模型或 dict）内查找 clip；返回 (ref, dict, duration)。"""
    data = _coerce_timeline(timeline)
    if data is None:
        return None, None, None
    tracks = data.get("tracks")
    if not isinstance(tracks, list):
        return None, None, None
    for track in tracks:
        if not isinstance(track, dict):
            continue
        clips = track.get("clips")
        if not isinstance(clips, list):
            continue
        for clip_dict in clips:
            if not isinstance(clip_dict, dict):
                continue
            if str(clip_dict.get("id") or "") != clip_id:
                continue
            dur: float | None = None
            dur_val = _as_finite_number(clip_dict.get("duration_sec"))
            if dur_val is not None and dur_val > 0.0:
                dur = dur_val
            # 若传入的是 Timeline 模型对象，尽量返回原始 Clip 以便写回
            ref: Any = None
            model_tracks = getattr(timeline, "tracks", None)
            if isinstance(model_tracks, list):
                for m_track in model_tracks:
                    for m_clip in (getattr(m_track, "clips", None) or []):
                        if str(getattr(m_clip, "id", "") or "") == clip_id:
                            ref = m_clip
                            break
                    if ref is not None:
                        break
            return ref if ref is not None else clip_dict, clip_dict, dur
    return None, None, None


def _load_board_timelines(
    task_id: str,
) -> tuple[int, list[tuple[str, dict[str, Any]]], dict[str, dict[str, Any]], str]:
    """从 task_blackboard 读取内联或任务自有工件指针的 timeline/final_timeline。"""
    from clipwright.services import task_blackboard as bb

    tid = str(task_id or "").strip()
    if not tid:
        return 0, [], {}, "缺少 task_id"
    snapshot, rev = bb.snapshot_with_revision(tid, ("final_timeline", "timeline"))
    candidates: list[tuple[str, dict[str, Any]]] = []
    pointers: dict[str, dict[str, Any]] = {}
    pointer_errors: list[str] = []
    for key in ("final_timeline", "timeline"):
        raw = snapshot.get(key)
        if isinstance(raw, dict) and isinstance(raw.get("tracks"), list):
            candidates.append((key, copy.deepcopy(raw)))
        elif isinstance(raw, dict) and str(raw.get("path") or "").strip():
            from clipwright.services.stage_merge import read_task_timeline_pointer

            loaded, err = read_task_timeline_pointer(tid, raw)
            if loaded is not None and not err:
                candidates.append((key, copy.deepcopy(loaded)))
                pointers[key] = copy.deepcopy(raw)
            elif err:
                pointer_errors.append(f"{key}: {err}")
    if not candidates:
        if pointer_errors:
            return rev, [], {}, f"任务 {tid} 黑板时间线工件不可用（{'；'.join(pointer_errors)}）"
        return rev, [], {}, f"任务 {tid} 黑板里没有 timeline/final_timeline（先跑 edit）"
    return rev, candidates, pointers, ""


class SetClipFramingTool(BaseTool):
    """校验并设置 video clip 的 framing_keyframes（capability=set_clip_framing）。"""

    name = "set_clip_framing"
    capability = "set_clip_framing"
    capability_priority = 100
    permission_tier = "write_local"
    dry_run_capable = True
    agent_callable = True
    supported_agents: tuple[str, ...] = ("master", "edit", "animation")
    description = (
        "校验并设置 video clip 的自主构图运镜关键帧 framing_keyframes（缩放 scale、"
        "归一化平移 translate_x/translate_y、圆角 border_radius、crop_rect、easing）。"
        "真实任务传 task_id 即可从 task_blackboard 读取并写回当前时间线；"
        "不写死任何分屏条件：由调用方根据 frame_subject_detect 的 safe_zones / "
        "recommended_avoid_boxes、口播要点密度、字幕带高度与视觉风格，自主决定是侧栏伴随、"
        "人物平滑侧移分屏、肩部浮窗还是短时全屏动画切出。"
    )
    parameters_schema = {
        "type": "object",
        "properties": {
            "clip_id": {"type": "string", "description": "目标 video clip 的 ID"},
            "framing_keyframes": {
                "type": "array",
                "description": (
                    "运镜关键帧数组；每项 {time_sec, scale, translate_x, translate_y, "
                    "border_radius, easing, crop_rect?}；必填（清空请显式传 []）"
                ),
                "items": {"type": "object"},
            },
            "task_id": {
                "type": "string",
                "description": (
                    "任务 ID；未显式传 timeline 时从 task_blackboard 读取当前 "
                    "timeline/final_timeline 并在修改后写回"
                ),
            },
            "timeline": {
                "type": "object",
                "description": "显式时间线（dict/Timeline 模型；单元测试/无黑板场景可选）",
            },
            "dry_run": {"type": "boolean", "description": "仅校验并返回标准化结果，不写回"},
        },
        "required": ["clip_id", "framing_keyframes"],
    }

    async def execute(
        self,
        clip_id: str = "",
        framing_keyframes: list[dict[str, Any]] | None = None,
        timeline: Any = None,
        task_id: str = "",
        dry_run: bool = False,
        **kwargs: Any,
    ) -> ToolExecResult:
        try:
            cid = str(clip_id or "").strip()
            if not cid:
                return self._error("缺少 clip_id")
            if framing_keyframes is None:
                return self._error(
                    "framing_keyframes 不能为空或 null；清空运镜请显式传 []", clip_id=cid
                )
            tid = str(task_id or "").strip()

            # ① 显式 timeline（无 task_id 的单元/内存调用）：直接修改传入对象
            if timeline is not None and not tid:
                clip_ref, clip_dict, clip_duration = _find_clip(timeline, cid)
                if clip_ref is None or clip_dict is None:
                    return self._error(
                        f"未找到 clip_id={cid!r}（时间线中不存在或 timeline 非法）",
                        clip_id=cid,
                    )
                normalized, err = _normalize_keyframes(
                    framing_keyframes, clip_duration=clip_duration
                )
                if err or normalized is None:
                    return self._error(err or "framing_keyframes 校验失败", clip_id=cid)
                if not dry_run:
                    if hasattr(clip_ref, "framing_keyframes"):
                        try:
                            clip_ref.framing_keyframes = [dict(item) for item in normalized]
                        except Exception:  # noqa: BLE001 — 模型不可写时不阻断返回
                            pass
                    elif isinstance(clip_ref, dict):
                        clip_ref["framing_keyframes"] = [dict(item) for item in normalized]
                return ToolExecResult(
                    status=ToolStatus.SUCCESS,
                    tool_name=self.name,
                    output={
                        "success": True,
                        "clip_id": cid,
                        "framing_keyframes": normalized,
                        "count": len(normalized),
                        "duration_sec": clip_duration,
                        "dry_run": bool(dry_run),
                        "task_id": tid or None,
                        "timeline_source": "explicit",
                        "written": not bool(dry_run),
                    },
                )

            # ② 无显式 timeline：真实任务从 task_blackboard 读取并 CAS 写回
            if not tid:
                return self._error(
                    "缺少 timeline 或 task_id：真实任务请传 task_id 从黑板读取时间线",
                    clip_id=cid,
                )
            try:
                rev, candidates, pointers, board_err = _load_board_timelines(tid)
            except Exception as exc:  # noqa: BLE001
                return self._error(f"读取任务黑板失败: {exc}", clip_id=cid)
            if board_err or not candidates:
                return self._error(board_err or f"任务 {tid} 黑板里没有 timeline", clip_id=cid)

            matches: list[tuple[str, dict[str, Any], dict[str, Any], float | None]] = []
            for key, data in candidates:
                _ref, clip_dict, dur = _find_clip(data, cid)
                if clip_dict is not None:
                    matches.append((key, data, clip_dict, dur))
            if not matches:
                return self._error(f"未找到 clip_id={cid!r}（黑板时间线中不存在）", clip_id=cid)

            clip_duration = matches[0][3]
            normalized, err = _normalize_keyframes(
                framing_keyframes, clip_duration=clip_duration
            )
            if err or normalized is None:
                return self._error(err or "framing_keyframes 校验失败", clip_id=cid)

            updates: dict[str, dict[str, Any]] = {}
            for key, data, clip_dict, _dur in matches:
                clip_dict["framing_keyframes"] = [dict(item) for item in normalized]
                if key in pointers and not dry_run:
                    from clipwright.services.stage_merge import write_task_timeline_pointer
                    updates[key] = write_task_timeline_pointer(tid, data)
                else:
                    updates[key] = data

            new_rev = rev
            written_keys: list[str] = []
            if not dry_run:
                from clipwright.services import task_blackboard as bb

                try:
                    ok, new_rev, written = bb.commit(
                        tid, updates, by="animation", expect_revision=rev
                    )
                except Exception as exc:  # noqa: BLE001
                    return self._error(f"写回任务黑板失败: {exc}", clip_id=cid)
                if not ok:
                    return self._error(
                        f"时间线版本已变化（CAS 冲突，当前 revision={new_rev}），请重读时间线后重试",
                        clip_id=cid,
                    )
                written_keys = list(written)

            return ToolExecResult(
                status=ToolStatus.SUCCESS,
                tool_name=self.name,
                output={
                    "success": True,
                    "clip_id": cid,
                    "framing_keyframes": normalized,
                    "count": len(normalized),
                    "duration_sec": clip_duration,
                    "dry_run": bool(dry_run),
                    "task_id": tid,
                    "revision": new_rev,
                    "timeline_keys": written_keys,
                    "timeline_source": "task_blackboard",
                    "written": bool(written_keys),
                },
            )
        except Exception as exc:  # noqa: BLE001 — 工具永不向调用方抛异常
            logger.warning("SetClipFramingTool 异常: %s", exc)
            return self._error(f"set_clip_framing 失败: {exc}", clip_id=str(clip_id or ""))

    def _error(self, message: str, *, clip_id: str = "") -> ToolExecResult:
        return ToolExecResult(
            status=ToolStatus.ERROR,
            tool_name=self.name,
            error=message,
            output={"success": False, "error": message, "clip_id": clip_id},
        )


__all__ = [
    "ALLOWED_KEYFRAME_KEYS",
    "SetClipFramingTool",
]

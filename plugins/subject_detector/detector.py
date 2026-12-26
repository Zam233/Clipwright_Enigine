"""主体检测核心工具编排（M4 B4.3）。

本模块只负责“引擎侧编排”：
- 自适应抽帧、切镜标记；
- 经 ``SubjectDetectorRegistry`` 解析并按优先级/首选调度 Provider（失败或不可用时自动回落）；
- 跨帧中值平滑、人脸/人物安全边距扩张、安全区与推荐避让框反算；
- 按 ``(video_path, mtime, start_sec, end_sec, ...)`` 落缓存并支持 ``dry_run``。

不包含任何具体视觉算法实现，也不直接依赖本地视觉推理库。
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import math
import os
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Any, Optional

from clipwright.config import logger
from clipwright.providers.subject_base import (
    ANCHOR_CENTER,
    ANCHOR_LEFT,
    ANCHOR_NONE,
    ANCHOR_RIGHT,
    VALID_ANCHORS,
    FrameSubjectObservation,
    NormalizedBox,
    SampledFrame,
    SubjectDetectionResult,
    SubjectDetectorRegistry,
    SubjectShotSegment,
)
from clipwright.schema.tool import ToolExecResult, ToolStatus
from clipwright.security import safe_join
from clipwright.tool.base import BaseTool

from .smoothing import segment_observation_indices, smooth_observations

_IMAGE_EXTS = frozenset({".png", ".jpg", ".jpeg", ".webp", ".bmp", ".gif"})
FACE_MARGIN_X = 0.06
FACE_MARGIN_Y = 0.08
PERSON_MARGIN_X = 0.06
PERSON_MARGIN_Y = 0.08
SALIENT_MARGIN_X = 0.02
SALIENT_MARGIN_Y = 0.03
DEFAULT_MAX_FRAMES = 6


def _resolve_bin(kind: str) -> str:
    try:
        from clipwright.tool.video import resolve_ffmpeg, resolve_ffprobe

        return resolve_ffmpeg() if kind == "ffmpeg" else resolve_ffprobe()
    except Exception:  # noqa: BLE001 — 退化为 PATH
        return kind


def _probe_video(path: Path) -> dict[str, Any]:
    """读取视频/图片真实宽高与时长（ffprobe + PIL 图片分支）。"""
    suffix = path.suffix.lower()
    if suffix in _IMAGE_EXTS:
        from PIL import Image

        with Image.open(path) as im:
            w, h = im.size
        return {
            "width": int(w),
            "height": int(h),
            "duration_sec": 0.0,
            "fps": 0.0,
            "is_image": True,
            "probe_error": "",
        }
    ffprobe = _resolve_bin("ffprobe")
    try:
        proc = subprocess.run(
            [
                ffprobe,
                "-v",
                "error",
                "-print_format",
                "json",
                "-show_format",
                "-show_streams",
                str(path),
            ],
            capture_output=True,
            text=True,
            timeout=30,
        )
    except Exception as exc:  # noqa: BLE001
        return {
            "width": 0,
            "height": 0,
            "duration_sec": 0.0,
            "fps": 0.0,
            "is_image": False,
            "probe_error": f"ffprobe 调用失败: {exc}",
        }
    if proc.returncode != 0:
        err = (proc.stderr or "").strip().splitlines()
        return {
            "width": 0,
            "height": 0,
            "duration_sec": 0.0,
            "fps": 0.0,
            "is_image": False,
            "probe_error": "ffprobe 失败: " + (err[0] if err else f"exit {proc.returncode}"),
        }
    try:
        data = json.loads(proc.stdout or "{}")
    except (json.JSONDecodeError, ValueError) as exc:
        return {
            "width": 0,
            "height": 0,
            "duration_sec": 0.0,
            "fps": 0.0,
            "is_image": False,
            "probe_error": f"ffprobe JSON 解析失败: {exc}",
        }
    streams = data.get("streams") or []
    fmt = data.get("format") or {}
    video = next((s for s in streams if s.get("codec_type") == "video"), {})
    duration = 0.0
    for cand in (fmt.get("duration"), video.get("duration")):
        try:
            if cand is not None and float(cand) > 0:
                duration = float(cand)
                break
        except (TypeError, ValueError):
            continue
    fps = 0.0
    rate = str(video.get("avg_frame_rate") or video.get("r_frame_rate") or "")
    if "/" in rate:
        try:
            num, den = rate.split("/", 1)
            if float(den) > 0:
                fps = float(num) / float(den)
        except (ValueError, ZeroDivisionError):
            fps = 0.0
    return {
        "width": int(video.get("width") or 0),
        "height": int(video.get("height") or 0),
        "duration_sec": round(duration, 3),
        "fps": round(fps, 3),
        "is_image": False,
        "probe_error": "",
    }


def _image_diff_signature(path: Path) -> list[float]:
    try:
        from PIL import Image

        with Image.open(path) as im:
            g = im.convert("L").resize((32, 18))
            return [float(v) for v in g.tobytes()]
    except Exception:  # noqa: BLE001
        return []


def _assign_shot_indices(frames: list[SampledFrame], *, diff_threshold: float = 22.0) -> None:
    """基于帧缩略亮度差标记切镜（无视觉扩展依赖）。"""
    shot_idx = 0
    prev_sig: list[float] | None = None
    for i, frame in enumerate(frames):
        sig = _image_diff_signature(Path(frame.image_path)) if frame.image_path else []
        if prev_sig and sig and len(prev_sig) == len(sig):
            mean_diff = sum(abs(a - b) for a, b in zip(prev_sig, sig)) / len(sig)
            if mean_diff >= diff_threshold:
                shot_idx += 1
        frame.shot_index = shot_idx
        if frame.frame_index < 0:
            frame.frame_index = i
        prev_sig = sig


def _extract_frames(
    video_path: Path,
    win_start: float,
    win_end: float,
    out_dir: Path,
    *,
    max_frames: int = DEFAULT_MAX_FRAMES,
    is_image: bool = False,
) -> list[SampledFrame]:
    """抽取自适应采样帧；单条 ffmpeg fps 过滤失败时逐帧回落。"""
    out_dir.mkdir(parents=True, exist_ok=True)
    if is_image:
        from PIL import Image

        with Image.open(video_path) as im:
            w, h = im.size
        return [
            SampledFrame(
                time_sec=round(win_start, 3),
                image_path=str(video_path),
                width=int(w),
                height=int(h),
                frame_index=0,
                shot_index=0,
            )
        ]

    span = max(0.05, float(win_end) - float(win_start))
    n = min(max(2, int(max_frames)), max(2, int(math.ceil(span)) + 1))
    ffmpeg = _resolve_bin("ffmpeg")
    pattern = out_dir / "frame_%03d.png"
    fps = max(0.1, n / span)
    cmd = [
        ffmpeg,
        "-y",
        "-loglevel",
        "error",
        "-ss",
        f"{max(0.0, float(win_start)):.3f}",
        "-t",
        f"{span:.3f}",
        "-i",
        str(video_path),
        "-vf",
        f"fps={fps:.6f}",
        "-frames:v",
        str(n),
        str(pattern),
    ]
    try:
        subprocess.run(cmd, capture_output=True, text=True, timeout=90)
    except Exception:  # noqa: BLE001 — 走逐帧回落
        pass

    extracted = sorted(out_dir.glob("frame_*.png"))
    if not extracted:
        # 逐帧回落（对短窗口/首尾边界更稳）
        for idx in range(n):
            t = win_start + (idx * span / max(1, n))
            target = out_dir / f"frame_{idx + 1:03d}.png"
            for prefix_ss in (True, False):
                c = (
                    [ffmpeg, "-y", "-loglevel", "error", "-ss", f"{t:.3f}", "-i", str(video_path)]
                    if prefix_ss
                    else [ffmpeg, "-y", "-loglevel", "error", "-i", str(video_path), "-ss", f"{t:.3f}"]
                )
                c += ["-frames:v", "1", "-hide_banner", str(target)]
                try:
                    proc = subprocess.run(c, capture_output=True, text=True, timeout=60)
                except Exception:  # noqa: BLE001
                    continue
                if proc.returncode == 0 and target.is_file() and target.stat().st_size > 0:
                    break
        extracted = sorted(out_dir.glob("frame_*.png"))

    from PIL import Image

    frames: list[SampledFrame] = []
    for idx, p in enumerate(extracted[:n]):
        try:
            with Image.open(p) as im:
                w, h = im.size
        except Exception:  # noqa: BLE001
            continue
        # 单条 fps 提取的第 idx 帧对应相对时间 idx * span / n（逐帧回落时同样按序映射）
        t = win_start + (idx * span / max(1, n))
        frames.append(
            SampledFrame(
                time_sec=round(min(win_end, max(win_start, t)), 3),
                image_path=str(p),
                width=int(w),
                height=int(h),
                frame_index=idx,
                shot_index=0,
            )
        )
    if frames:
        _assign_shot_indices(frames)
    return frames


def _infer_anchor(
    observations: list[FrameSubjectObservation],
    hint_anchor: str = "",
) -> str:
    """由平滑后的代表框推断主体水平锚点（left/center/right/none）。"""
    hint = str(hint_anchor or "").strip().lower()
    if hint in VALID_ANCHORS:
        return hint
    xs: list[float] = []
    for attr in ("faces", "persons", "salient_regions"):
        for obs in observations:
            boxes = getattr(obs, attr, None) or []
            for box in boxes:
                xs.append(float(box.center_x))
        if xs:
            break
    if not xs:
        return ANCHOR_NONE
    mean_x = sum(xs) / len(xs)
    if mean_x < 0.40:
        return ANCHOR_LEFT
    if mean_x > 0.60:
        return ANCHOR_RIGHT
    return ANCHOR_CENTER


def _collect_avoid_boxes(observations: list[FrameSubjectObservation]) -> list[dict[str, Any]]:
    """扩张人脸/人物安全边距，产出归一化 recommended_avoid_boxes（严格 AvoidBox 形状）。"""
    collected: list[dict[str, Any]] = []
    seen: set[tuple[float, float, float, float, str]] = set()

    def _add(box: NormalizedBox, dx: float, dy: float, label: str) -> None:
        expanded = box.expanded(dx, dy)
        d = expanded.to_avoid_dict(label=box.label or label)
        if d["w"] <= 0.002 or d["h"] <= 0.002:
            return
        sig = (round(d["x"], 3), round(d["y"], 3), round(d["w"], 3), round(d["h"], 3), d["label"])
        if sig in seen:
            return
        seen.add(sig)
        collected.append(d)

    for obs in observations:
        for face in obs.faces:
            _add(face, FACE_MARGIN_X, FACE_MARGIN_Y, "face")
        for person in obs.persons:
            _add(person, PERSON_MARGIN_X, PERSON_MARGIN_Y, "person")
        for region in obs.salient_regions:
            _add(region, SALIENT_MARGIN_X, SALIENT_MARGIN_Y, "salient")

    priority = {"face": 0, "person": 1, "salient": 2}
    collected.sort(
        key=lambda b: (
            priority.get(str(b.get("label")), 9),
            float(b["x"]),
            float(b["y"]),
            float(b["w"]),
            float(b["h"]),
        )
    )
    return collected[:32]


def _full_safe_zones() -> dict[str, Any]:
    full = {"x": 0.0, "y": 0.0, "w": 1.0, "h": 1.0}
    return {
        "all": dict(full),
        "left": dict(full),
        "right": dict(full),
        "center": dict(full),
        "top": dict(full),
        "bottom": dict(full),
        "preferred": "any",
        "full_safe": True,
    }


def _compute_safe_zones(avoid_boxes: list[dict[str, Any]]) -> dict[str, Any]:
    """按避让框反算各方向可用安全区（归一化 x/y/w/h）。"""
    if not avoid_boxes:
        return _full_safe_zones()
    min_x = min(float(b["x"]) for b in avoid_boxes)
    max_x = max(float(b["x"]) + float(b["w"]) for b in avoid_boxes)
    min_y = min(float(b["y"]) for b in avoid_boxes)
    max_y = max(float(b["y"]) + float(b["h"]) for b in avoid_boxes)
    pad = 0.02

    left_w = max(0.0, min_x - pad)
    right_x = min(1.0, max_x + pad)
    right_w = max(0.0, 1.0 - right_x)
    top_h = max(0.0, min_y - pad)
    bottom_y = min(1.0, max_y + pad)
    bottom_h = max(0.0, 1.0 - bottom_y)

    # 中心区：若中心竖带未被避让框覆盖则给出自由带，否则宽度为 0
    cx0, cx1 = 0.35, 0.65
    if max_x <= cx0:
        center = {"x": cx0, "y": 0.0, "w": cx1 - cx0, "h": 1.0}
    elif min_x >= cx1:
        center = {"x": cx0, "y": 0.0, "w": cx1 - cx0, "h": 1.0}
    else:
        free_l = max(0.0, min(cx1, min_x - pad) - cx0)
        free_r = max(0.0, cx1 - max(cx0, max_x + pad))
        if free_r >= free_l and free_r > 0.04:
            center = {"x": max(cx0, max_x + pad), "y": 0.0, "w": round(free_r, 4), "h": 1.0}
        elif free_l > 0.04:
            center = {"x": cx0, "y": 0.0, "w": round(free_l, 4), "h": 1.0}
        else:
            center = {"x": cx0, "y": 0.0, "w": 0.0, "h": 1.0}

    candidates = {
        "left": {"x": 0.0, "y": 0.0, "w": round(left_w, 4), "h": 1.0},
        "right": {"x": round(right_x, 4), "y": 0.0, "w": round(right_w, 4), "h": 1.0},
        "top": {"x": 0.0, "y": 0.0, "w": 1.0, "h": round(top_h, 4)},
        "bottom": {"x": 0.0, "y": round(bottom_y, 4), "w": 1.0, "h": round(bottom_h, 4)},
    }
    preferred = max(
        ("left", "right", "top", "bottom"),
        key=lambda k: candidates[k]["w"] * candidates[k]["h"],
    )
    return {
        "left": candidates["left"],
        "right": candidates["right"],
        "top": candidates["top"],
        "bottom": candidates["bottom"],
        "center": center,
        "preferred": preferred,
        "full_safe": False,
    }


def _representative_boxes(
    observations: list[FrameSubjectObservation],
    attr: str,
) -> list[NormalizedBox]:
    """跨帧取代表框（各槽位坐标中值），供镜头分段摘要使用。"""
    lists = [list(getattr(obs, attr, None) or []) for obs in observations]
    lists = [boxes for boxes in lists if boxes]
    if not lists:
        return []
    min_count = min(len(boxes) for boxes in lists)
    rep: list[NormalizedBox] = []
    for slot in range(min(3, min_count)):
        xs = sorted(b[slot].x for b in lists)
        ys = sorted(b[slot].y for b in lists)
        ws = sorted(b[slot].w for b in lists)
        hs = sorted(b[slot].h for b in lists)
        mid = len(lists) // 2
        sample = lists[mid][slot]
        rep.append(
            NormalizedBox(
                x=round(xs[mid], 4),
                y=round(ys[mid], 4),
                w=round(ws[mid], 4),
                h=round(hs[mid], 4),
                confidence=round(sample.confidence, 4),
                label=sample.label,
            )
        )
    return rep


def _shot_stability(subset: list[FrameSubjectObservation]) -> float:
    centers: list[tuple[float, float]] = []
    for obs in subset:
        box = obs.primary_box()
        if box is not None:
            centers.append((float(box.center_x), float(box.center_y)))
    if not centers:
        return 0.0
    if len(centers) < 2:
        return 1.0
    movement = sum(
        abs(b[0] - a[0]) + abs(b[1] - a[1]) for a, b in zip(centers, centers[1:])
    ) / max(1, len(centers) - 1)
    return round(max(0.0, 1.0 - min(1.0, movement * 4.0)), 3)


def _build_segments(
    observations: list[FrameSubjectObservation],
    *,
    win_start: float,
    win_end: float,
    hint_anchor: str = "",
) -> list[SubjectShotSegment]:
    if not observations:
        return []
    shots = segment_observation_indices(observations)
    segments: list[SubjectShotSegment] = []
    for si, idxs in enumerate(shots):
        subset = [observations[i] for i in idxs]
        start_t = float(subset[0].time_sec) if subset else win_start
        if si + 1 < len(shots) and shots[si + 1]:
            end_t = float(observations[shots[si + 1][0]].time_sec)
        else:
            end_t = float(win_end)
        end_t = max(start_t, end_t)
        seg_hint = hint_anchor if len(shots) == 1 else ""
        anchor = _infer_anchor(subset, hint_anchor=seg_hint)
        avoid = _collect_avoid_boxes(subset)
        zones = _compute_safe_zones(avoid)
        notes = " ".join(o.notes for o in subset if o.notes).strip()[:300]
        persons = _representative_boxes(subset, "persons")
        faces = _representative_boxes(subset, "faces")
        segments.append(
            SubjectShotSegment(
                index=si,
                start_sec=round(start_t, 3),
                end_sec=round(end_t, 3),
                subject_anchor=anchor,
                stability_score=_shot_stability(subset),
                person_bbox=persons[0] if persons else None,
                face_bbox=faces[0] if faces else None,
                persons=persons,
                faces=faces,
                salient_regions=_representative_boxes(subset, "salient_regions"),
                recommended_avoid_boxes=avoid,
                safe_zones=zones,
                notes=notes,
            )
        )
    return segments


def _cache_dir(workspace_root: str) -> Path:
    if str(workspace_root or "").strip():
        return safe_join(Path(workspace_root), ".clipwright_cache/subject_detector")
    return Path(tempfile.gettempdir()) / "clipwright_subject_detector_cache"


def _cache_path(
    video_path: Path,
    *,
    start_sec: float,
    end_sec: float,
    detector_signature: str,
    hints: dict[str, Any] | None,
    preferred_id: str,
    max_frames: int,
    workspace_root: str,
) -> Optional[Path]:
    try:
        stat = video_path.stat()
    except OSError:
        return None
    key_payload = json.dumps(
        {
            "path": str(video_path.resolve()),
            "mtime_ns": int(stat.st_mtime_ns),
            "size": int(stat.st_size),
            "start": round(float(start_sec), 3),
            "end": round(float(end_sec), 3),
            "config": detector_signature,
            "hints": hints or {},
            "preferred": str(preferred_id or ""),
            "max_frames": int(max_frames),
        },
        ensure_ascii=False,
        sort_keys=True,
        default=str,
    )
    digest = hashlib.sha256(key_payload.encode("utf-8")).hexdigest()
    return safe_join(_cache_dir(workspace_root), f"{digest}.json")


def _read_cache(path: Optional[Path]) -> Optional[dict[str, Any]]:
    if path is None or not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict) and "subject_anchor" in data:
            return data
    except Exception:  # noqa: BLE001 — 缓存损坏时重新计算
        return None
    return None


def _write_cache(path: Optional[Path], payload: dict[str, Any]) -> None:
    if path is None:
        return
    tmp: Path | None = None
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent,
                                         suffix=".tmp", delete=False) as file:
            tmp = Path(file.name)
            json.dump(payload, file, ensure_ascii=False, sort_keys=True)
        os.replace(tmp, path)
    except OSError as exc:
        logger.debug("subject detector cache write failed: %s", exc)
    finally:
        if tmp is not None:
            tmp.unlink(missing_ok=True)


def _normalize_provider_output(
    raw: Any,
    frames: list[SampledFrame],
) -> tuple[list[FrameSubjectObservation], str, list[str]]:
    """把 Provider 返回值（list 或 SubjectDetectionResult）归一为观测列表。"""
    hint_anchor = ""
    diagnostics: list[str] = []
    items: Any = raw
    if isinstance(raw, SubjectDetectionResult):
        if not raw.available:
            raise RuntimeError(raw.reason or "provider 返回 available=False")
        items = raw.observations
        hint_anchor = str(getattr(raw, "hint_anchor", "") or "")
        diagnostics.extend(str(x) for x in raw.diagnostics)
    if items is None:
        items = []
    if not isinstance(items, (list, tuple)):
        raise ValueError(f"Provider 返回值不可识别: {type(raw).__name__}")
    obs_list: list[FrameSubjectObservation] = []
    for item in items:
        if isinstance(item, FrameSubjectObservation):
            obs_list.append(item)
        elif isinstance(item, dict):
            obs_list.append(FrameSubjectObservation.model_validate(item))
        else:
            raise ValueError(f"Provider 观测项不可识别: {type(item).__name__}")
    # 单个全局观测（如 VLM 一次输出整片）按采样帧时间展开
    if len(obs_list) == 1 and len(frames) > 1:
        base = obs_list[0]
        expanded: list[FrameSubjectObservation] = []
        for frame in frames:
            copy = base.model_copy(deep=True)
            copy.time_sec = round(float(frame.time_sec), 3)
            copy.frame_index = frame.frame_index
            copy.shot_index = frame.shot_index
            expanded.append(copy)
        obs_list = expanded
    return obs_list, hint_anchor, diagnostics


def _no_provider_output(
    *,
    video_path: str,
    start_sec: float,
    end_sec: float,
    diagnostics: Optional[list[str]] = None,
) -> dict[str, Any]:
    return {
        "success": True,
        "available": False,
        "reason": "no_subject_provider",
        "provider": "",
        "video_path": video_path,
        "start_sec": round(start_sec, 3),
        "end_sec": round(end_sec, 3),
        "subject_anchor": ANCHOR_NONE,
        "recommended_avoid_boxes": [],
        "safe_zones": _full_safe_zones(),
        "segments": [],
        "observations": [],
        "available_providers": [],
        "providers_tried": [],
        "diagnostics": list(diagnostics or ["没有可用的主体检测 Provider"]),
    }


class FrameSubjectDetectTool(BaseTool):
    """只读语义能力工具：帧/视频主体检测与构图安全区输出（capability=frame_subject_detect）。"""

    name = "frame_subject_detect"
    capability = "frame_subject_detect"
    capability_priority = 100
    permission_tier = "read"
    dry_run_capable = True
    agent_callable = True
    supported_agents: tuple[str, ...] = ("master", "animation", "edit", "quality")
    description = (
        "对视频时间窗自适应抽帧并经 SubjectDetectorRegistry 调度主体检测 Provider，"
        "输出归一化主体框、切镜分段、subject_anchor、safe_zones 与 recommended_avoid_boxes；"
        "只读、支持 dry_run、无可用 Provider 时降级返回 available=false。"
    )
    parameters_schema = {
        "type": "object",
        "properties": {
            "video_path": {"type": "string", "description": "视频/图片路径（相对路径按 workspace_root 解析）"},
            "start_sec": {"type": "number", "description": "起始时间（秒）"},
            "end_sec": {"type": "number", "description": "结束时间（秒）"},
            "provider": {"type": "string", "description": "首选 provider_id（可选）"},
            "workspace_root": {"type": "string", "description": "工作区根目录（相对路径解析与缓存落盘）"},
            "dry_run": {"type": "boolean", "description": "只校验参数与 Provider 可用性，不执行抽取检测"},
            "max_frames": {"type": "integer", "description": "最大采样帧数"},
            "hints": {"type": "object", "description": "可选上下文提示（如 clip_id）"},
        },
        "required": ["video_path"],
    }

    async def execute(
        self,
        video_path: str = "",
        start_sec: float | None = None,
        end_sec: float | None = None,
        provider: str | None = None,
        preferred_provider: str | None = None,
        preferred_id: str | None = None,
        workspace_root: str = "",
        dry_run: bool = False,
        max_frames: int | None = None,
        hints: dict[str, Any] | None = None,
        **_: Any,
    ) -> ToolExecResult:
        try:
            return await self._execute_impl(
                video_path=video_path,
                start_sec=start_sec,
                end_sec=end_sec,
                provider=provider or preferred_provider or preferred_id,
                workspace_root=workspace_root,
                dry_run=bool(dry_run),
                max_frames=max_frames,
                hints=hints,
            )
        except Exception as exc:  # noqa: BLE001 — 工具永不向调用方抛异常
            logger.warning("FrameSubjectDetectTool 异常: %s", exc)
            return ToolExecResult(
                status=ToolStatus.ERROR,
                tool_name=self.name,
                error=f"frame_subject_detect 失败: {exc}",
                output={"success": False, "available": False, "error": str(exc),
                        "diagnostics": [str(exc)]},
            )

    def _preferred_id(self, explicit: str | None) -> str:
        if explicit and str(explicit).strip():
            return str(explicit).strip()
        cfg = getattr(self, "config", None)
        if isinstance(cfg, dict):
            for key in ("preferred_provider", "provider", "subject_detector_provider"):
                val = cfg.get(key)
                if isinstance(val, str) and val.strip():
                    return val.strip()
        return ""

    async def _execute_impl(
        self,
        *,
        video_path: str,
        start_sec: float | None,
        end_sec: float | None,
        provider: str | None,
        workspace_root: str,
        dry_run: bool,
        max_frames: int | None,
        hints: dict[str, Any] | None,
    ) -> ToolExecResult:
        raw_video = str(video_path or "").strip()
        preferred_id, fallback_id = str(provider or "").strip(), self._preferred_id(None)
        candidates, effective_preferred, signature = SubjectDetectorRegistry.detection_candidates(
            preferred_id, fallback_id
        )
        if any(value is not None and not math.isfinite(float(value)) for value in (start_sec, end_sec)):
            raise ValueError("start_sec/end_sec 必须是有限数值")

        # 1. 无可用 Provider：不要求视频存在，直接优雅降级（F26_T2_03）
        if not candidates:
            win_s = 0.0 if start_sec is None else float(start_sec)
            win_e = win_s if end_sec is None else float(end_sec)
            out = _no_provider_output(
                video_path=raw_video,
                start_sec=win_s,
                end_sec=win_e,
                diagnostics=["没有可用的主体检测 Provider"],
            )
            out["available_providers"] = [
                info.get("provider_id") for info in SubjectDetectorRegistry.list_providers()
            ]
            return ToolExecResult(status=ToolStatus.SUCCESS, tool_name=self.name, output=out)

        if not raw_video:
            return ToolExecResult(
                status=ToolStatus.ERROR,
                tool_name=self.name,
                error="缺少 video_path",
                output={"success": False, "available": False,
                        "diagnostics": ["video_path 为空"]},
            )

        vp = Path(raw_video)
        if vp.is_absolute():
            vp = vp.resolve()
            if workspace_root:
                root = Path(workspace_root).resolve()
                if not vp.is_relative_to(root):
                    return ToolExecResult(
                        status=ToolStatus.ERROR,
                        tool_name=self.name,
                        error="video_path 超出当前任务工作区范围",
                        output={"success": False, "available": False,
                                "diagnostics": ["video_path 超出当前任务工作区范围"]},
                    )
        elif workspace_root:
            vp = safe_join(Path(workspace_root), raw_video)
        else:
            raise ValueError("相对素材路径需要已绑定的工作区")

        if dry_run:
            win_s = 0.0 if start_sec is None else float(start_sec)
            win_e = win_s if end_sec is None else float(end_sec)
            out = {
                "success": True,
                "dry_run": True,
                "available": True,
                "reason": "",
                "provider": str(getattr(candidates[0], "provider_id", "")),
                "video_path": str(vp),
                "start_sec": round(win_s, 3),
                "end_sec": round(win_e, 3),
                "subject_anchor": ANCHOR_NONE,
                "recommended_avoid_boxes": [],
                "safe_zones": _full_safe_zones(),
                "segments": [],
                "observations": [],
                "available_providers": [
                    info.get("provider_id") for info in SubjectDetectorRegistry.list_providers()
                ],
                "providers_tried": [],
                "diagnostics": ["dry_run: 未执行抽帧与主体检测"],
            }
            return ToolExecResult(status=ToolStatus.SUCCESS, tool_name=self.name, output=out)

        if not vp.is_file():
            return ToolExecResult(
                status=ToolStatus.ERROR,
                tool_name=self.name,
                error=f"视频文件不存在: {vp}",
                output={"success": False, "available": False, "video_path": str(vp),
                        "diagnostics": [f"视频文件不存在: {vp}"]},
            )

        probe = await asyncio.to_thread(_probe_video, vp)
        diagnostics: list[str] = []
        if probe.get("probe_error"):
            diagnostics.append(str(probe["probe_error"]))
        width = int(probe.get("width") or 0)
        height = int(probe.get("height") or 0)
        duration = float(probe.get("duration_sec") or 0.0)
        is_image = bool(probe.get("is_image"))
        if is_image:
            duration = 0.0

        win_start = 0.0 if start_sec is None else max(0.0, float(start_sec))
        win_end = (duration if duration > 0 else win_start + 1.0) if end_sec is None else float(end_sec)
        if duration > 0:
            win_start = min(win_start, duration)
            win_end = min(win_end, duration)
        if not is_image and win_end <= win_start:
            if duration > win_start + 0.05:
                win_end = duration
            else:
                win_end = win_start + 0.05
            diagnostics.append("end_sec <= start_sec，已钳制到有效窗口")

        cfg = getattr(self, "config", None)
        max_f = max_frames
        if max_f is None and isinstance(cfg, dict):
            try:
                max_f = int(cfg.get("max_frames") or 0) or None
            except (TypeError, ValueError):
                max_f = None
        resolved_max_frames = max(1, min(12, int(max_f or DEFAULT_MAX_FRAMES)))
        source_stat = vp.stat()

        # 2. 缓存命中：同视频/mtime/时间窗/Provider 直接复用（F26_T1_04）
        cache_file = _cache_path(
            vp,
            start_sec=win_start,
            end_sec=win_end,
            detector_signature=signature,
            hints=hints,
            preferred_id=effective_preferred,
            max_frames=resolved_max_frames,
            workspace_root=workspace_root,
        )
        cached_out = _read_cache(cache_file)
        if cached_out is not None:
            return ToolExecResult(
                status=ToolStatus.SUCCESS,
                tool_name=self.name,
                output=json.loads(json.dumps(cached_out, ensure_ascii=False)),
            )

        # 3. 抽帧
        if workspace_root:
            frame_root = safe_join(Path(workspace_root), ".clipwright_cache/subject_frames")
            frame_root.mkdir(parents=True, exist_ok=True)
            out_dir = Path(tempfile.mkdtemp(prefix="run_", dir=str(frame_root)))
        else:
            out_dir = Path(tempfile.mkdtemp(prefix="cw_subject_frames_"))

        try:
            frames = await asyncio.to_thread(
                _extract_frames,
                vp,
                win_start,
                win_end,
                out_dir,
                max_frames=resolved_max_frames,
                is_image=is_image,
            )
            if not frames:
                return ToolExecResult(
                    status=ToolStatus.ERROR,
                    tool_name=self.name,
                    error="视频抽帧失败",
                    output={"success": False, "available": False, "video_path": str(vp),
                            "diagnostics": diagnostics + ["未能抽取任何采样帧"]},
                )

            base_hints: dict[str, Any] = {
                **(hints or {}),
                "video_path": str(vp),
                "start_sec": round(win_start, 3),
                "end_sec": round(win_end, 3),
                "width": width,
                "height": height,
                "duration_sec": round(duration, 3),
                "preferred_id": effective_preferred,
            }

            # 4. 按优先级依次尝试 Provider，异常/不可用自动回落
            raw_obs: list[FrameSubjectObservation] = []
            hint_anchor = ""
            used_provider = ""
            used_model = ""
            providers_tried: list[str] = []
            for cand in candidates:
                pid = str(getattr(cand, "provider_id", "") or "")
                providers_tried.append(pid)
                try:
                    raw = await cand.detect_frames(frames, base_hints)
                    obs, cand_hint, cand_diags = _normalize_provider_output(raw, frames)
                    raw_obs = obs
                    hint_anchor = cand_hint
                    diagnostics.extend(cand_diags)
                    used_provider = pid
                    used_model = str(getattr(cand, "model", "") or type(cand).__name__)
                    break
                except Exception as exc:  # noqa: BLE001 — 单 Provider 失败回落下一候选
                    msg = f"provider {pid} 失败: {type(exc).__name__}: {exc}"
                    diagnostics.append(msg)
                    logger.warning("frame_subject_detect %s", msg)
                    continue

            if not used_provider:
                out = _no_provider_output(
                    video_path=str(vp),
                    start_sec=win_start,
                    end_sec=win_end,
                    diagnostics=diagnostics + ["全部主体检测 Provider 执行失败"],
                )
                out.update(
                    {
                        "available": False,
                        "reason": "subject_detection_failed",
                        "available_providers": [
                            info.get("provider_id")
                            for info in SubjectDetectorRegistry.list_providers()
                        ],
                        "providers_tried": providers_tried,
                    }
                )
                return ToolExecResult(status=ToolStatus.SUCCESS, tool_name=self.name, output=out)

            # 5. 平滑（保留切镜）→ 安全边距扩张 → 锚点/安全区/分段
            smoothed = smooth_observations(raw_obs)
            anchor = _infer_anchor(smoothed, hint_anchor=hint_anchor)
            avoid_boxes = _collect_avoid_boxes(smoothed)
            safe_zones = _compute_safe_zones(avoid_boxes)
            segments = _build_segments(
                smoothed,
                win_start=win_start,
                win_end=win_end,
                hint_anchor=hint_anchor,
            )

            output: dict[str, Any] = {
                "success": True,
                "available": True,
                "reason": "",
                "provider": used_provider,
                "provider_id": used_provider,
                "model": used_model,
                "clip_id": str((hints or {}).get("clip_id") or ""),
                "video_path": str(vp),
                "source_mtime_ns": source_stat.st_mtime_ns,
                "source_size": source_stat.st_size,
                "detector_signature": signature,
                "requested_provider": preferred_id,
                "width": width,
                "height": height,
                "duration_sec": round(duration, 3),
                "start_sec": round(win_start, 3),
                "end_sec": round(win_end, 3),
                "subject_anchor": anchor,
                "recommended_avoid_boxes": avoid_boxes,
                "safe_zones": safe_zones,
                "segments": [seg.model_dump(mode="json") for seg in segments],
                "observations": [obs.model_dump(mode="json") for obs in smoothed],
                "available_providers": [
                    info.get("provider_id") for info in SubjectDetectorRegistry.list_providers()
                ],
                "providers_tried": providers_tried,
                "diagnostics": diagnostics,
            }
            # JSON 规范化，保证首次返回与缓存回读完全一致
            normalized = json.loads(json.dumps(output, ensure_ascii=False))
            if len(providers_tried) == 1:
                _write_cache(cache_file, normalized)
            return ToolExecResult(status=ToolStatus.SUCCESS, tool_name=self.name, output=normalized)
        finally:
            shutil.rmtree(out_dir, ignore_errors=True)


__all__ = ["FrameSubjectDetectTool"]

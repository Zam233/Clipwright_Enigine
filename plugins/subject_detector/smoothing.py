"""主体检测跨帧平滑与切镜分段（M4 B4.3）。

- 在镜头内部使用中值窗平滑，抑制单帧离群抖动（如模型误检/遮挡漂移）；
- 检测到持续的大幅位置跳变或切镜标记时保留分段边界，不把切镜抹平。
"""
from __future__ import annotations

import math
import statistics
from typing import Any, Optional

from clipwright.providers.subject_base import (
    FrameSubjectObservation,
    NormalizedBox,
)

BOX_GROUPS: tuple[str, ...] = ("faces", "persons", "salient_regions")
DEFAULT_CUT_JUMP_THRESHOLD = 0.20
DEFAULT_SPIKE_TOLERANCE = 0.12


def _primary_center(obs: FrameSubjectObservation) -> Optional[tuple[float, float]]:
    for group_name in ("faces", "persons", "salient_regions"):
        boxes = getattr(obs, group_name, None) or []
        if boxes:
            primary = max(boxes, key=lambda b: (b.area, b.confidence))
            return (primary.center_x, primary.center_y)
    return None


def _dist(p: tuple[float, float], q: tuple[float, float]) -> float:
    return math.hypot(p[0] - q[0], p[1] - q[1])


def _is_cut_boundary(
    centers: list[Optional[tuple[float, float]]],
    tags: list[int],
    index: int,
    *,
    cut_jump_threshold: float,
    spike_tolerance: float,
) -> bool:
    """判断 ``index``（``index-1`` 与 ``index`` 之间）是否为镜头切点。

    单帧离群抖动（前后两帧位置接近、中间一帧跳走）不视为切镜；
    持续停留在新位置的大幅跳变视为切镜。
    """
    if tags[index] != tags[index - 1] and (tags[index] > 0 or tags[index - 1] > 0):
        return True
    a = centers[index - 1]
    b = centers[index]
    if a is None or b is None:
        return False
    d_ab = _dist(a, b)
    if d_ab <= cut_jump_threshold:
        return False

    prev_p = centers[index - 2] if index >= 2 else None
    next_c = centers[index + 1] if index + 1 < len(centers) else None

    # 左侧 a 是单帧毛刺：前两帧位置接近当前 b
    if prev_p is not None and _dist(a, prev_p) > cut_jump_threshold and _dist(b, prev_p) <= spike_tolerance:
        return False
    # 右侧 b 是单帧毛刺：下一帧又回到 a 附近
    if (
        next_c is not None
        and _dist(next_c, a) <= spike_tolerance
        and _dist(b, next_c) > spike_tolerance
    ):
        return False

    if next_c is None:
        return True
    # 新位置被后续帧延续 → 切镜
    return _dist(b, next_c) <= spike_tolerance or _dist(b, next_c) < _dist(a, next_c)


def segment_observation_indices(
    observations: list[FrameSubjectObservation],
    *,
    cut_jump_threshold: float = DEFAULT_CUT_JUMP_THRESHOLD,
    spike_tolerance: float = DEFAULT_SPIKE_TOLERANCE,
) -> list[list[int]]:
    """把观测序列按切镜边界分成若干段，返回每段的索引列表。"""
    if not observations:
        return []
    centers = [_primary_center(obs) for obs in observations]
    tags = [int(getattr(obs, "shot_index", 0) or 0) for obs in observations]
    boundaries: list[int] = []
    for i in range(1, len(observations)):
        if _is_cut_boundary(
            centers,
            tags,
            i,
            cut_jump_threshold=cut_jump_threshold,
            spike_tolerance=spike_tolerance,
        ):
            boundaries.append(i)
    if not boundaries:
        return [list(range(len(observations)))]
    shots: list[list[int]] = []
    start = 0
    for b in boundaries:
        if b > start:
            shots.append(list(range(start, b)))
        start = b
    if start < len(observations):
        shots.append(list(range(start, len(observations))))
    return shots


def detect_shot_cuts(
    observations: list[FrameSubjectObservation],
    *,
    cut_jump_threshold: float = DEFAULT_CUT_JUMP_THRESHOLD,
    spike_tolerance: float = DEFAULT_SPIKE_TOLERANCE,
) -> list[int]:
    """返回所有切镜边界索引（新镜头首帧下标）。"""
    cuts: list[int] = []
    for shot in segment_observation_indices(
        observations,
        cut_jump_threshold=cut_jump_threshold,
        spike_tolerance=spike_tolerance,
    )[1:]:
        if shot:
            cuts.append(shot[0])
    return cuts


def _clamp_box_values(
    x: float,
    y: float,
    w: float,
    h: float,
    confidence: float,
    label: str,
) -> NormalizedBox:
    cx = max(0.0, min(1.0, float(x)))
    cy = max(0.0, min(1.0, float(y)))
    cw = max(0.0, min(1.0, float(w)))
    ch = max(0.0, min(1.0, float(h)))
    if cx + cw > 1.0:
        cw = max(0.0, 1.0 - cx)
    if cy + ch > 1.0:
        ch = max(0.0, 1.0 - cy)
    return NormalizedBox(
        x=round(cx, 4),
        y=round(cy, 4),
        w=round(cw, 4),
        h=round(ch, 4),
        confidence=round(max(0.0, min(1.0, float(confidence))), 4),
        label=label,
    )


def _median_with_edges(seq: list[float], pos: int, radius: int) -> float:
    if not seq:
        return 0.0
    if len(seq) == 1:
        return float(seq[0])
    values: list[float] = []
    for off in range(-radius, radius + 1):
        idx = pos + off
        idx = max(0, min(len(seq) - 1, idx))
        values.append(float(seq[idx]))
    return float(statistics.median(values))


def _smooth_single_box_series(
    boxes_by_frame: list[Optional[NormalizedBox]],
    radius: int,
) -> list[Optional[NormalizedBox]]:
    present = [i for i, b in enumerate(boxes_by_frame) if b is not None]
    if not present:
        return list(boxes_by_frame)
    xs = [boxes_by_frame[i].x for i in present]  # type: ignore[union-attr]
    ys = [boxes_by_frame[i].y for i in present]  # type: ignore[union-attr]
    ws = [boxes_by_frame[i].w for i in present]  # type: ignore[union-attr]
    hs = [boxes_by_frame[i].h for i in present]  # type: ignore[union-attr]
    confs = [boxes_by_frame[i].confidence for i in present]  # type: ignore[union-attr]

    out: list[Optional[NormalizedBox]] = list(boxes_by_frame)
    for pos_in_present, frame_idx in enumerate(present):
        original = boxes_by_frame[frame_idx]
        if original is None:
            continue
        if len(present) < 2:
            continue
        # 窗口在“存在该目标的帧序列”上做中值，保持输出帧数不变
        mx = _median_with_edges(xs, pos_in_present, radius)
        my = _median_with_edges(ys, pos_in_present, radius)
        mw = _median_with_edges(ws, pos_in_present, radius)
        mh = _median_with_edges(hs, pos_in_present, radius)
        mc = _median_with_edges(confs, pos_in_present, radius)
        out[frame_idx] = _clamp_box_values(
            mx, my, mw, mh, mc, original.label
        )
    return out


def _smooth_attr_for_shot(
    observations: list[FrameSubjectObservation],
    shot_indices: list[int],
    attr: str,
    *,
    radius: int,
) -> None:
    if not shot_indices:
        return
    per_frame = [list(getattr(observations[i], attr, None) or []) for i in shot_indices]
    counts = {len(boxes) for boxes in per_frame}
    if not counts or counts == {0}:
        return
    if len(counts) == 1:
        box_count = next(iter(counts))
        if box_count == 1:
            series: list[Optional[NormalizedBox]] = [
                boxes[0] if boxes else None for boxes in per_frame
            ]
            smoothed = _smooth_single_box_series(series, radius)
            for frame_idx, box in zip(shot_indices, smoothed):
                setattr(observations[frame_idx], attr, [box] if box is not None else [])
            return
        # 多目标且每帧数量一致：按中心 x 排序后逐槽位中值平滑
        ordered = [
            sorted(boxes, key=lambda b: (b.center_x, b.center_y, b.label))
            for boxes in per_frame
        ]
        smoothed_slots: list[list[NormalizedBox]] = [
            [] for _ in shot_indices
        ]
        for slot in range(box_count):
            series = [boxes[slot] for boxes in ordered]
            for frame_pos, sbox in enumerate(
                _smooth_single_box_series(
                    [b for b in series], radius  # type: ignore[misc]
                )
            ):
                if sbox is not None:
                    smoothed_slots[frame_pos].append(sbox)
        for frame_idx, boxes in zip(shot_indices, smoothed_slots):
            setattr(observations[frame_idx], attr, boxes)
        return
    # 数量不一致（目标出现/消失）：仅对 0/1 目标的帧平滑单框，多目标帧保留原值
    for frame_idx in shot_indices:
        boxes = getattr(observations[frame_idx], attr) or []
        if len(boxes) > 1:
            continue
        series = [
            (getattr(observations[i], attr) or [None])[0]
            if len(getattr(observations[i], attr) or []) <= 1
            else None
            for i in shot_indices
        ]
        pos = shot_indices.index(frame_idx)
        if series[pos] is None:
            continue
        smoothed = _smooth_single_box_series(series, radius)
        if smoothed[pos] is not None:
            setattr(observations[frame_idx], attr, [smoothed[pos]])


def smooth_observations(
    observations: list[FrameSubjectObservation],
    *,
    window: int = 3,
    cut_jump_threshold: float = DEFAULT_CUT_JUMP_THRESHOLD,
    spike_tolerance: float = DEFAULT_SPIKE_TOLERANCE,
) -> list[FrameSubjectObservation]:
    """跨帧中值平滑（切镜分段内平滑，切镜边界保留）。"""
    if not observations:
        return []
    radius = max(1, int(window) // 2)
    result = [obs.model_copy(deep=True) for obs in observations]
    shots = segment_observation_indices(
        result,
        cut_jump_threshold=cut_jump_threshold,
        spike_tolerance=spike_tolerance,
    )
    for shot in shots:
        if len(shot) < 2:
            continue
        for attr in BOX_GROUPS:
            _smooth_attr_for_shot(result, shot, attr, radius=radius)
    return result


__all__ = [
    "BOX_GROUPS",
    "DEFAULT_CUT_JUMP_THRESHOLD",
    "DEFAULT_SPIKE_TOLERANCE",
    "detect_shot_cuts",
    "segment_observation_indices",
    "smooth_observations",
]

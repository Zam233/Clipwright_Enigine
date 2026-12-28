"""口播词级节拍与字幕带上下文（M4 B4.7）。

纯函数模块（零 CV / 零网络 / 零 LLM）：
- ``extract_speech_beats(timeline)``：读取 CAPTION / TEXT 轨 clip 的
  ``metadata.words``（词级 ``start``/``end``/``text``/``is_emphasis``），
  无 ``words`` 字段时回退到字幕 clip 文本；返回按时间严格递增、可直接喂给
  ``AnimationSceneGraph.beats`` 的 dict 列表（BeatTrigger 兼容）。
- ``caption_band_from_timeline(timeline)``：按 CAPTION/TEXT 轨真实字体大小/
  行数/位置计算动态字幕带的归一化 ``y``（底部默认 > 0.5）、``height`` 与像素值。
- ``extract_speech_context(timeline)``：打包节拍、字幕带与要点密度，供
  AnimationAgent / Harness 注入上下文并自主决定构图策略（侧栏伴随、人物平滑
  侧移分屏、肩部浮窗、短时全屏动画切出等——不在本模块写死任何分屏条件）。
"""
from __future__ import annotations

import math
from typing import Any

_CAPTION_TRACK_KINDS = ("caption", "text")
_BOTTOM_MARGIN_RATIO = 0.06
_TOP_MARGIN_RATIO = 0.06
_STRICT_EPS = 0.001


def _kind(value: Any) -> str:
    return str(getattr(value, "value", value) or "").strip().lower()


def _get(obj: Any, key: str, default: Any = None) -> Any:
    if isinstance(obj, dict):
        return obj.get(key, default)
    return getattr(obj, key, default)


def _tracks_of(timeline: Any) -> list[Any]:
    tracks = _get(timeline, "tracks", None)
    if isinstance(tracks, list):
        return tracks
    if isinstance(timeline, dict) and isinstance(timeline.get("tracks"), list):
        return timeline["tracks"]
    return []


def _canvas_size(timeline: Any) -> tuple[float, float]:
    w = _num(_get(timeline, "width", 1920))
    h = _num(_get(timeline, "height", 1080))
    return (w if w and w > 0 else 1920.0), (h if h and h > 0 else 1080.0)


def _timeline_duration(timeline: Any) -> float:
    dur = _num(_get(timeline, "duration_sec", 0.0)) or 0.0
    if dur > 0:
        return dur
    max_end = 0.0
    for track in _tracks_of(timeline):
        for clip in (_get(track, "clips", None) or []):
            start = _num(_get(clip, "start_sec", 0.0)) or 0.0
            cdur = _num(_get(clip, "duration_sec", 0.0)) or 0.0
            max_end = max(max_end, start + cdur)
    return max_end


def _num(value: Any) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        num = float(value)
    except (TypeError, ValueError):
        return None
    if num != num or num in (float("inf"), float("-inf")):
        return None
    return num


def _truthy(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        return value.strip().lower() in ("1", "true", "yes", "on", "emphasis")
    return False


def _clip_meta(clip: Any) -> dict[str, Any]:
    meta = _get(clip, "metadata", None)
    return dict(meta) if isinstance(meta, dict) else {}


def _clip_text(clip: Any) -> str:
    text = _get(clip, "text", None)
    if isinstance(text, str) and text.strip():
        return text.strip()
    meta = _clip_meta(clip)
    for key in ("text", "caption", "content"):
        val = meta.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return ""


def _is_caption_or_text_track(track: Any) -> bool:
    return _kind(_get(track, "kind", "")) in _CAPTION_TRACK_KINDS


def _is_caption_or_text_clip(clip: Any, track: Any) -> bool:
    if _kind(_get(clip, "kind", "")) in _CAPTION_TRACK_KINDS:
        return True
    if _kind(_get(track, "kind", "")) in _CAPTION_TRACK_KINDS:
        return True
    meta = _clip_meta(clip)
    return _kind(meta.get("category")) == "caption"


def _collect_candidate_tracks(timeline: Any) -> list[tuple[str, Any]]:
    """优先 CAPTION 轨；若 CAPTION 无可用 clip 则回退 TEXT 轨。

    返回 ``[(track_kind, track)]``；同一个 clip 不会在两条轨上重复计入。
    """
    tracks = _tracks_of(timeline)
    caption_tracks = [
        tr for tr in tracks
        if _kind(_get(tr, "kind", "")) == "caption"
        and any(_is_caption_or_text_clip(c, tr) for c in (_get(tr, "clips", None) or []))
    ]
    if caption_tracks:
        return [("caption", tr) for tr in caption_tracks]
    text_tracks = [
        tr for tr in tracks
        if _kind(_get(tr, "kind", "")) == "text"
        and any(_is_caption_or_text_clip(c, tr) for c in (_get(tr, "clips", None) or []))
    ]
    # 兜底：混合轨里直接挂着 caption/text clip 的情况
    if not text_tracks:
        fallback = [
            tr for tr in tracks
            if any(_is_caption_or_text_clip(c, tr) for c in (_get(tr, "clips", None) or []))
        ]
        return [("caption", tr) for tr in fallback]
    return [("text", tr) for tr in text_tracks]


def _parse_words_from_clip(
    clip: Any, meta: dict[str, Any]
) -> tuple[list[dict[str, Any]], bool]:
    """解析 clip.metadata.words；返回 ``(words, explicit_words_key)``。"""
    if "words" not in meta:
        return [], False
    raw_words = meta.get("words")
    if not isinstance(raw_words, list):
        return [], True
    clip_start = _num(_get(clip, "start_sec", 0.0)) or 0.0
    clip_dur = _num(_get(clip, "duration_sec", 0.0)) or 0.0
    parsed: list[dict[str, Any]] = []
    for idx, item in enumerate(raw_words):
        if not isinstance(item, dict):
            continue
        start = None
        for key in ("start", "start_sec", "time_sec", "trigger_sec", "time", "at_sec"):
            cand = _num(item.get(key))
            if cand is not None:
                start = cand
                break
        if start is None:
            continue
        end = None
        for key in ("end", "end_sec", "exit_sec", "stop"):
            cand = _num(item.get(key))
            if cand is not None:
                end = cand
                break
        if end is None or end < start:
            end = start + max(0.08, min(0.45, clip_dur or 0.45))
        text = ""
        for key in ("text", "word", "content", "token"):
            val = item.get(key)
            if isinstance(val, str) and val.strip():
                text = val.strip()
                break
        if not text:
            continue
        emphasis = any(
            _truthy(item.get(key))
            for key in ("is_emphasis", "emphasis", "emphasized", "highlight", "is_keyword")
        )
        parsed.append({
            "start": float(start),
            "end": float(max(end, start)),
            "text": text,
            "emphasis": emphasis,
            "_idx": idx,
        })
    # 兼容"相对 clip 起点"的 words：仅无显式时间基准且起点落在 clip 内时补偏移。
    timebase = str(meta.get("words_timebase") or "").strip().lower()
    if parsed and clip_start > 1e-6 and timebase != "timeline":
        min_start = min(w["start"] for w in parsed)
        max_start = max(w["start"] for w in parsed)
        if min_start < clip_start - 1e-6 or max_start <= clip_dur + 1e-6:
            for w in parsed:
                w["start"] += clip_start
                w["end"] += clip_start
    parsed.sort(key=lambda w: (w["start"], w["_idx"]))
    return parsed, True


def _caption_clip_beats(clip: Any) -> list[dict[str, Any]]:
    text = _clip_text(clip)
    if not text:
        return []
    start = _num(_get(clip, "start_sec", 0.0)) or 0.0
    dur = _num(_get(clip, "duration_sec", 0.0)) or 0.0
    end = start + (dur if dur > 0 else max(0.2, min(1.2, len(text) * 0.08)))
    meta = _clip_meta(clip)
    emphasis = _truthy(meta.get("emphasis")) or bool(meta.get("keywords"))
    return [{
        "start": float(start),
        "end": float(max(end, start + 0.05)),
        "text": text[:200],
        "emphasis": emphasis,
        "_idx": 0,
    }]


def _group_dense_words(words: list[dict[str, Any]], *, limit: int = 80) -> list[dict[str, Any]]:
    """词数很多时把相邻普通词合并为短语节拍，避免几百个逐字触发。"""
    if len(words) <= limit:
        return words
    groups: list[dict[str, Any]] = []
    cur: dict[str, Any] | None = None
    for w in words:
        if w["emphasis"]:
            if cur is not None:
                groups.append(cur)
                cur = None
            groups.append(dict(w))
            continue
        if cur is None:
            cur = dict(w)
            continue
        gap = w["start"] - cur["end"]
        span = w["end"] - cur["start"]
        if gap <= 0.35 and span <= 1.25:
            cur["end"] = max(cur["end"], w["end"])
            cur["text"] = f"{cur['text']}{w['text']}"
        else:
            groups.append(cur)
            cur = dict(w)
    if cur is not None:
        groups.append(cur)
    return groups


def _collect_nonempty_words(tracks: list[Any]) -> list[dict[str, Any]]:
    """从给定轨道集合中收集非空 ``metadata.words``（按轨道/片段顺序）。"""
    out: list[dict[str, Any]] = []
    for track in tracks:
        for clip in (_get(track, "clips", None) or []):
            meta = _clip_meta(clip)
            if "words" not in meta:
                continue
            words, _ = _parse_words_from_clip(clip, meta)
            if words:
                out.extend(words)
    return out


def _has_explicit_empty_words(tracks: list[Any]) -> bool:
    """字幕/TEXT 轨是否显式声明空 words（空 words 应返回 ``[]``，不触发文本回退）。"""
    for track in tracks:
        for clip in (_get(track, "clips", None) or []):
            if not _is_caption_or_text_clip(clip, track):
                continue
            meta = _clip_meta(clip)
            if "words" in meta:
                words, _ = _parse_words_from_clip(clip, meta)
                if not words:
                    return True
    return False


def extract_speech_beats(timeline: Any) -> list[dict[str, Any]]:
    """提取口播词级/句级节拍（按时间严格递增的 BeatTrigger 兼容 dict 列表）。

    - 读取 CAPTION/TEXT 轨以及其它轨 clip 的 ``metadata.words``
      （start/end/text/is_emphasis；夹具常把词级时间戳挂在主视频/动画片段上）；
    - ``metadata`` 无 ``words`` 字段时回退字幕 clip 文本；显式空 ``words`` 返回 ``[]``；
    - 空 timeline / 无字幕与词级信息返回 ``[]``（不抛异常）。
    """
    if timeline is None:
        return []
    tracks = _tracks_of(timeline)
    if not tracks:
        return []
    cap_tracks = [
        tr for tr in tracks
        if _kind(_get(tr, "kind", "")) in _CAPTION_TRACK_KINDS
    ]
    other_tracks = [tr for tr in tracks if tr not in cap_tracks]

    raw_words = _collect_nonempty_words(cap_tracks)
    if not raw_words:
        # 夹具/老管线可能把词级时间戳挂在非字幕轨片段上，同样读取
        raw_words = _collect_nonempty_words(other_tracks)
    if not raw_words:
        if _has_explicit_empty_words(cap_tracks + other_tracks):
            return []
        # 字幕文本回退：取 CAPTION/TEXT 轨片段文本
        fallback_tracks = [(kind, tr) for kind, tr in _collect_candidate_tracks(timeline)]
        for _track_kind, track in fallback_tracks:
            for clip in (_get(track, "clips", None) or []):
                if _is_caption_or_text_clip(clip, track):
                    raw_words.extend(_caption_clip_beats(clip))
    if not raw_words:
        return []
    raw_words = _group_dense_words(raw_words)

    duration = _timeline_duration(timeline)
    beats: list[dict[str, Any]] = []
    prev_t: float | None = None
    for w in raw_words:
        text = str(w.get("text") or "").strip()
        if not text:
            continue
        t = max(0.0, float(w["start"]))
        if prev_t is not None and t <= prev_t + 1e-9:
            t = prev_t + _STRICT_EPS
        if duration > 0 and t > duration + 1e-6:
            # 多个重叠词已排到时间线末尾之后：跳过以保持严格递增且不越界
            continue
        if duration > 0:
            t = min(t, duration)
        end = max(float(w["end"]), t + 0.05)
        if duration > 0:
            end = min(end, max(duration, t))
        hold = max(0.05, end - t)
        emphasis = bool(w.get("emphasis"))
        t_r = round(t, 6)
        if prev_t is not None and t_r <= prev_t + 1e-9:
            t_r = round(prev_t + _STRICT_EPS, 6)
        trigger = round(t_r, 3)
        if prev_t is not None and trigger <= prev_t + 1e-9:
            trigger = round(prev_t + _STRICT_EPS, 6)
        # time_sec / trigger_sec 与 at_sec 保持同值（严格递增）
        prev_t = max(t_r, trigger)
        beats.append({
            "id": f"speech_{len(beats) + 1:03d}",
            "trigger_sec": trigger,
            "time_sec": trigger,
            "at_sec": trigger,
            "hold_sec": round(hold, 3),
            "exit_sec": round(max(trigger + 0.05, end), 3),
            "role": "emphasis" if emphasis else "speech",
            "action": "emphasize" if emphasis else "reveal",
            "event": "speech_emphasis" if emphasis else "speech",
            "text": text,
            "emphasis": emphasis,
        })
    return beats


def caption_band_from_timeline(timeline: Any) -> dict[str, Any]:
    """计算动态字幕带真实高度与归一化位置（默认底部 → y > 0.5）。"""
    width, height = _canvas_size(timeline)
    sub_cfg = _get(timeline, "subtitle_config", None)
    if sub_cfg is not None and not _truthy(_get(sub_cfg, "enabled", True)):
        return {
            "present": False,
            "track_kind": "",
            "position": str(_get(sub_cfg, "position", "bottom") or "bottom"),
            "y": 0.94,
            "height": 0.0,
            "top": 0.94,
            "bottom": 1.0,
            "height_px": 0.0,
            "y_px": round(height * 0.94, 1),
            "bottom_px": round(height, 1),
            "font_size": 0.0,
            "canvas_width": int(round(width)),
            "canvas_height": int(round(height)),
            "clips": [],
            "windows": [],
        }
    tracks = _collect_candidate_tracks(timeline)
    clip_bands: list[dict[str, Any]] = []
    chosen_kind = ""
    for kind, track in tracks:
        for clip in (_get(track, "clips", None) or []):
            if not _is_caption_or_text_clip(clip, track):
                continue
            meta = _clip_meta(clip)
            style = meta.get("style") if isinstance(meta.get("style"), dict) else {}
            start = _num(_get(clip, "start_sec", 0.0)) or 0.0
            dur = _num(_get(clip, "duration_sec", 0.0)) or 0.0
            text = _clip_text(clip)
            lines = max(1, text.count("\n") + 1)
            font_size = 0.0
            for cand in (meta.get("font_size"), style.get("font_size"), _get(clip, "font_size", None)):
                val = _num(cand)
                if val is not None and val > 0:
                    font_size = val
                    break
            use_subtitle_config = sub_cfg is not None and (
                _get(sub_cfg, "position", None) is not None
                or _get(sub_cfg, "offset_y_px", None) is not None
                or _get(sub_cfg, "font_size", None) is not None
            )
            if use_subtitle_config:
                scale = min(width, height) / 1080.0
                cfg_font = font_size or _num(_get(sub_cfg, "font_size", None)) or 60.0
                font_size = cfg_font
                font_px = max(1.0, font_size * scale)
                max_chars = int(_num(_get(sub_cfg, "max_chars_per_line", None)) or 18)
                wrapped_lines = sum(
                    max(1, math.ceil(len(part) / max(1, max_chars))) for part in text.split("\n")
                )
                bilingual_lang = str(_get(sub_cfg, "bilingual_lang", "off") or "off").strip().lower()
                bilingual_map = meta.get("bilingual") if isinstance(meta.get("bilingual"), dict) else {}
                bilingual_text = (
                    str(bilingual_map.get(bilingual_lang) or "").strip()
                    if bilingual_lang != "off" else ""
                )
                bi_font_scale = _num(_get(sub_cfg, "bilingual_font_scale", 0.72)) or 0.72
                bi_lines = 0
                if bilingual_text:
                    bi_lines = max(1, math.ceil(len(bilingual_text) / max(1, max_chars)))
                line_h = font_px * 1.25
                height_px = line_h * (wrapped_lines + bi_lines * bi_font_scale) + max(4.0, 8.0 * scale)
                position = str(_get(sub_cfg, "position", "bottom") or "bottom").strip().lower()
                offset_scaled = (_num(_get(sub_cfg, "offset_y_px", 0)) or 0.0) * scale
                mid = font_px / 2.0
                if position == "top":
                    anchor_y = 64.0 * scale + mid + offset_scaled
                elif position == "high":
                    anchor_y = height - 200.0 * scale - mid + offset_scaled
                else:
                    position = "bottom"
                    anchor_y = height - 48.0 * scale - mid + offset_scaled
                anchor_y = max(mid + 8.0, min(height - mid - 8.0, anchor_y))
                top_px = max(0.0, anchor_y - height_px / 2.0)
                bottom_px = min(height, anchor_y + height_px / 2.0)
            else:
                height_px = 0.0
                for cand in (
                    meta.get("caption_height"),
                    meta.get("box_height"),
                    meta.get("height"),
                    style.get("height"),
                ):
                    val = _num(cand)
                    if val is not None and val > 0:
                        height_px = val
                        break
                if height_px <= 0.0:
                    if font_size > 0.0:
                        height_px = font_size * 1.25 * lines
                    else:
                        height_px = height * 0.08 * lines
                position = str(
                    meta.get("position") or style.get("position") or "bottom"
                ).strip().lower() or "bottom"
                if position not in ("top", "center", "bottom", "lower_third"):
                    position = "bottom"
                if position == "bottom":
                    bottom_px = height * (1.0 - _BOTTOM_MARGIN_RATIO)
                    top_px = max(0.0, bottom_px - height_px)
                elif position == "top":
                    top_px = height * _TOP_MARGIN_RATIO
                    bottom_px = min(height, top_px + height_px)
                elif position == "center":
                    top_px = max(0.0, (height - height_px) / 2.0)
                    bottom_px = min(height, top_px + height_px)
                else:  # lower_third
                    top_px = max(0.0, height * 0.66)
                    bottom_px = min(height, top_px + height_px)
            y_norm = max(0.0, min(1.0, top_px / height))
            h_norm = max(0.0, min(1.0, height_px / height))
            bottom_norm = max(y_norm, min(1.0, bottom_px / height))
            chosen_kind = chosen_kind or kind
            clip_bands.append({
                "clip_id": str(_get(clip, "id", "") or ""),
                "track_kind": kind,
                "position": position,
                "start_sec": round(max(0.0, start), 3),
                "end_sec": round(max(start, start + max(0.05, dur)), 3),
                "text": text[:200],
                "font_size": round(font_size, 1),
                "height_px": round(height_px, 1),
                "y": round(y_norm, 4),
                "height": round(h_norm, 4),
                "top": round(y_norm, 4),
                "bottom": round(bottom_norm, 4),
                "y_px": round(top_px, 1),
                "bottom_px": round(bottom_px, 1),
            })
    if not clip_bands:
        return {
            "present": False,
            "track_kind": "",
            "position": "bottom",
            "y": 0.94,
            "height": 0.0,
            "top": 0.94,
            "bottom": 1.0,
            "height_px": 0.0,
            "y_px": round(height * 0.94, 1),
            "bottom_px": round(height, 1),
            "font_size": 0.0,
            "canvas_width": int(round(width)),
            "canvas_height": int(round(height)),
            "clips": [],
            "windows": [],
        }
    # 汇总时取"占用垂直空间最大"的字幕条（安全预留最坏情况）
    dominant = max(clip_bands, key=lambda b: (float(b["height_px"]), -float(b["y"])))
    font_sizes = [float(b["font_size"]) for b in clip_bands if float(b["font_size"]) > 0]
    return {
        "present": True,
        "track_kind": chosen_kind,
        "position": dominant["position"],
        "y": dominant["y"],
        "height": dominant["height"],
        "top": dominant["top"],
        "bottom": dominant["bottom"],
        "height_px": dominant["height_px"],
        "y_px": dominant["y_px"],
        "bottom_px": dominant["bottom_px"],
        "font_size": round(max(font_sizes), 1) if font_sizes else 0.0,
        "canvas_width": int(round(width)),
        "canvas_height": int(round(height)),
        "clips": clip_bands,
        "windows": [
            {
                "clip_id": b["clip_id"],
                "start_sec": b["start_sec"],
                "end_sec": b["end_sec"],
                "height_px": b["height_px"],
                "y": b["y"],
                "height": b["height"],
            }
            for b in clip_bands
        ],
    }


def extract_speech_context(timeline: Any) -> dict[str, Any]:
    """打包节拍 + 字幕带 + 要点密度，供 AnimationAgent / Harness 注入上下文。"""
    beats = extract_speech_beats(timeline)
    band = caption_band_from_timeline(timeline)
    duration = _timeline_duration(timeline)
    emphasis_count = sum(1 for b in beats if b.get("emphasis"))
    density = (len(beats) / duration) if duration > 0 else 0.0
    return {
        "beats": beats,
        "triggers": beats,
        "caption_band": band,
        "caption_height_px": float(band.get("height_px") or 0.0),
        "caption_y": float(band.get("y") or 0.0),
        "speech_beat_count": len(beats),
        "emphasis_beat_count": emphasis_count,
        "beats_per_sec": round(density, 3),
        "duration_sec": round(duration, 3),
        "caption_track_kind": str(band.get("track_kind") or ""),
    }


__all__ = [
    "caption_band_from_timeline",
    "extract_speech_beats",
    "extract_speech_context",
]

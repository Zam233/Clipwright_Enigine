"""剪辑 Agent（EditAgent）— 时间线生成。

核心职责：
1. 接收 MaterialAgent 的候选素材 + StructureAgent 的脚本骨架
2. 从 category_plugin.translate_persona() 获取节奏参数
3. 为每个场景选取最佳素材 → 裁剪 → 放置到时间线
4. 输出粗剪 Timeline 供 AnimationAgent 加工
"""

from __future__ import annotations

import asyncio
import json
import math
import os
import uuid
from pathlib import Path
from typing import Any

from clipwright.agents.base import BaseAgent
from clipwright.config import logger, settings
from clipwright.schema.agent import (
    AgentContext,
    AgentDecision,
    EditInput,
    EditOutput,
)
from clipwright.schema.timeline import Clip, ClipKind, ImageFit, Timeline, Track
from clipwright.services.llm import LLMService
from clipwright.services.trace import add_event
from clipwright.tool.registry import ToolRegistry
# PRD W4.3：提示词已搬到 clipwright/prompts.py（文案逐字一致）
from clipwright.prompts import EDIT_PROFILE_SYSTEM  # noqa: E402
from clipwright.prompts.engine.pv import PV_ENGINE_ORCHESTRATOR_SYSTEM

# 素材裁剪缓存：同一 (源路径, 起点, 时长) 的裁剪结果复用，避免对同一网络素材重复下载/裁剪。
# 有界（最多 _TRIM_CACHE_MAX 条），超出时清空重建。
_TRIM_CACHE: dict[tuple, str] = {}
_TRIM_CACHE_MAX = 512

# video_trim/generate_text_video 单次调用硬超时（挂死的 ffmpeg/下载
# 不能占住场景信号量直到管线全局超时）
_TRIM_TOOL_TIMEOUT_SEC = 120.0


def _weighted_transition_pick(
    weights: dict[str, float], seed: str = "",
) -> str:
    """按转场权重加权抽取一个偏好转场（轮 87）。

    旧实现 max(weights) 对内置类型恒返回 hard_cut（其权重必为最大），
    类型声明的混合意图（如 vlog 0.4 硬切/0.3 叠化/0.3 淡入）全部塌缩。
    以 seed（pipeline_id）做确定性抽样：同管线可复现，跨管线呈分布。
    """
    import random as _random

    clean = {k: max(0.0, float(v)) for k, v in (weights or {}).items() if v}
    if not clean:
        return "hard_cut"
    if len(clean) == 1:
        return next(iter(clean))
    # 与管线绑定的确定性种子
    rnd = _random.Random(f"transition:{seed}")
    total = sum(clean.values())
    point = rnd.random() * total
    acc = 0.0
    for name, w in clean.items():
        acc += w
        if point <= acc:
            return name
    return next(iter(clean))


def _prefer_material_refs(
    scene: dict[str, Any], assets: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """把场景 ``material_refs`` 指定的窗口/素材提到最前（支持 window_id / shot_ref / asset_id）。

    - 没有 ``material_refs`` → 原样返回（零行为变化）；
    - refs 里缺的 id 忽略（素材可能未通过校验）；
    - 其余素材保持原相对顺序，确定性（不用 set 迭代顺序）。
    """
    refs = [str(r).strip() for r in (scene.get("material_refs") or []) if str(r).strip()]
    if not refs or not assets:
        return assets

    def _keys(a: dict[str, Any]) -> set[str]:
        out: set[str] = set()
        for f in ("window_id", "shot_ref", "asset_id", "id"):
            v = str(a.get(f) or "").strip()
            if v:
                out.add(v)
        return out

    ordered: list[dict[str, Any]] = []
    used: set[int] = set()
    for ref in refs:
        base_ref = ref.split("@", 1)[0] if "@" in ref else ref
        for idx, asset in enumerate(assets):
            if idx in used:
                continue
            keys = _keys(asset)
            if ref in keys or base_ref in keys:
                ordered.append(asset)
                used.add(idx)
    if not ordered:
        return assets
    rest = [a for idx, a in enumerate(assets) if idx not in used]
    return ordered + rest


def _has_visual_candidate_material(candidate_clips: list[dict[str, Any]] | None) -> bool:
    """判断候选素材里是否存在可充当画面的视频/图片（纯音频不算）。"""
    audio_exts = (".wav", ".mp3", ".aac", ".m4a", ".flac", ".ogg", ".opus", ".amr")
    audio_kinds = {"audio", "bgm", "music", "voice", "voiceover", "waveform"}
    for raw in candidate_clips or []:
        if not isinstance(raw, dict):
            continue
        kind = str(raw.get("kind") or raw.get("type") or raw.get("media_type") or "").strip().lower()
        if kind in audio_kinds:
            continue
        if kind in ("video", "image", "photo", "picture", "clip"):
            return True
        assets = raw.get("suggested_assets")
        rows = assets if isinstance(assets, list) and assets else [raw]
        for asset in rows:
            if not isinstance(asset, dict):
                continue
            akind = str(
                asset.get("kind") or asset.get("type") or asset.get("media_type") or ""
            ).strip().lower()
            if akind in audio_kinds:
                continue
            path = str(
                asset.get("local_path") or asset.get("asset_id") or asset.get("path")
                or asset.get("url") or ""
            ).strip().lower()
            if path.endswith(audio_exts):
                continue
            if akind in ("video", "image") or path:
                return True
    return False


def _scene_is_pip(
    scene_desc: str, scene_index: int, llm_pip_scenes: set[int] | None = None,
) -> bool:
    """B5: PiP 场景判定唯一入口（轨道创建与单元处理共用，避免两套关键词分叉）。"""
    d = scene_desc or ""
    return (
        "[PiP]" in d
        or "画中画" in d
        or "叠加" in d
        or "PiP" in d
        or (llm_pip_scenes is not None and scene_index in llm_pip_scenes)
    )


def _split_sentences(text: str, mode: str = "punctuation") -> list[str]:
    """按中文标点切分口播文案为句子（字幕粒度）。

    ``mode`` 与前端「切分方式」一致（``extra_params.split_mode``）：

    - ``period``：只在 ``。！？!?`` 断句（长句保留，靠 ASS 自动折行）；
    - ``punctuation``（默认，保持既有行为）：``，。；：`` 也作为边界并**消费**，
      ``！？`` 保留在前句末尾；超 40 字的长句再按逗号二次切分。

    结果去空。前端预览用的是同一套规则，因此"预览几段 = 成片几段"。
    """
    t = (text or "").strip()
    if not t:
        return []
    period_mode = str(mode or "").lower() == "period"
    bounds = "。！？!?" if period_mode else "，。！；？：!?"
    keep = "！？!?" if period_mode else "！？"
    parts: list[str] = []
    buf = ""
    for ch in t:
        if ch in bounds:
            if ch in keep:
                parts.append((buf + ch).strip())
            elif buf.strip():
                parts.append(buf.strip())
            buf = ""
        else:
            buf += ch
    if buf.strip():
        parts.append(buf.strip())
    out: list[str] = []
    for p in parts:
        if not p:
            continue
        if not period_mode and len(p) > 40:
            # 长句按逗号二次切分，逗号作为边界消费（不留段尾）
            sub = ""
            for ch in p:
                if ch in "，、；" and len(sub) >= 10:
                    out.append(sub.strip())
                    sub = ""
                else:
                    sub += ch
            if sub.strip():
                out.append(sub.strip())
        else:
            out.append(p)
    return [p for p in out if p]


def _append_caption_sentences(
    caption_track: "Track",
    sentences: list[str],
    start_sec: float,
    total_dur: float,
) -> None:
    """把一组句子分配进 [start_sec, start_sec+total_dur]，追加为 CAPTION clip。

    配音驱动对齐：场景总长已按配音时长缩放，句子按字数占比分配时间 →
    字幕与配音时间轴一致。clip.kind=CAPTION、renderer=ass（走 ASS/libass 渲染）。

    时长分配保证 Σdur == total_dur 精确、相邻 clip 无重叠（含跨场景）：
    1. 退化预检：非末句有 0.3s 最小时长保护，若 (n-1)*0.3 超出 total_dur*0.85，
       把尾部句子文本拼进前一个 clip（合并），直到 (merged-1)*0.3 <= total_dur*0.85，
       使 min 钳制不再超界（修复叠字：累积超时导致前句吞掉下场景时间）；
    2. 非末句按字数比例分配（min 0.3s 保护），末句吸收剩余
       max(0.05, total_dur - (t_cursor - start_sec))，保证 Σ == total_dur 且末句不越界。
    字幕样式用显式非零 kwargs 注入（stroke/shadow），render 读 Clip 属性 → ASS
    \\bord\\shad 生效——不依赖 DEFAULT_CAPTION_STYLE（全 0 无效）。
    """
    if not sentences or total_dur <= 0:
        return
    # 退化预检：过多短句时 min 钳制会超界 → 合并尾部句子直到 (n-1)*0.3 <= total_dur*0.85
    merged = list(sentences)
    while len(merged) > 1 and (len(merged) - 1) * 0.3 > total_dur * 0.85:
        merged[-2] = f"{merged[-2]}{merged[-1]}"
        merged.pop()
    seg_lens = [max(len(s), 1) for s in merged]
    total_len = sum(seg_lens)
    t_cursor = start_sec
    for si, sent in enumerate(merged):
        if si == len(merged) - 1:
            # 末句吸收剩余：保证 Σ == total_dur 精确，且不越界到下场景
            s_dur = max(0.05, total_dur - (t_cursor - start_sec))
        else:
            ratio = seg_lens[si] / total_len
            s_dur = max(0.3, ratio * total_dur)
        caption_clip = Clip(
            id=_uid("cc"),
            kind=ClipKind.CAPTION,
            asset_id="",
            track_id=caption_track.id,
            start_sec=round(t_cursor, 3),
            duration_sec=round(s_dur, 3),
            text=sent,
            font="sans-serif",
            stroke_width=2.0,
            stroke_color="#000000",
            shadow_x=1.0,
            shadow_y=1.0,
            shadow_color="#80000000",
            metadata={
                "category": "caption",
                "position": "bottom",
                "renderer": "ass",
            },
        )
        caption_track.clips.append(caption_clip)
        t_cursor += s_dur
    caption_track.clips.sort(key=lambda c: c.start_sec)


_IMAGE_SUFFIXES = (".jpg", ".jpeg", ".png", ".webp", ".bmp", ".tif", ".tiff", ".gif")


def _is_image_source(asset: dict[str, Any] | None, source_path: str) -> bool:
    """这条候选是不是图片（决定走 image_clip 还是 video_trim）。

    判据取两处：候选的 `type` 字段（素材源给的）与本地路径扩展名（下载落盘后的真相）。
    两者任一为图片就算图片——宁可走 image_clip（对图片一定成立），
    也不要拿图片去 trim 换一个"空容器"错误。
    """
    kind = str((asset or {}).get("type") or "").lower()
    if kind in ("image", "photo", "picture"):
        return True
    suffix = os.path.splitext(str(source_path or ""))[1].lower()
    return suffix in _IMAGE_SUFFIXES


def _trim_cache_get(source_path: str, start_sec: float, duration_sec: float) -> str | None:
    """B12: 命中校验——缓存指向的裁剪产物可能已被清理，失效条目即取即删。"""
    key = (source_path, round(start_sec, 2), round(duration_sec, 2))
    path = _TRIM_CACHE.get(key)
    if path is None:
        return None
    import os

    try:
        if not os.path.exists(path):
            _TRIM_CACHE.pop(key, None)
            return None
    except OSError:
        _TRIM_CACHE.pop(key, None)
        return None
    return path


def _trim_cache_set(source_path: str, start_sec: float, duration_sec: float, output_path: str) -> None:
    if len(_TRIM_CACHE) >= _TRIM_CACHE_MAX:
        _TRIM_CACHE.clear()
    _TRIM_CACHE[(source_path, round(start_sec, 2), round(duration_sec, 2))] = output_path


def _edit_gate_problems(timeline: Any, *, target_sec: float = 0.0,
                        has_audio: bool = False, require_video: bool = True) -> list[str]:
    """B17：剪辑交付前的确定性自检（无 LLM、不改时间线）。

    固定清单：有视频片段、有可用时长、与配音目标时长偏差、字幕越过结尾。
    返回问题列表；空列表 = 通过。
    """
    problems: list[str] = []
    if timeline is None:
        return ["没有时间线"]
    tracks = list(getattr(timeline, "tracks", None) or [])
    if not tracks:
        return ["时间线没有任何轨道"]
    video = [c for tr in tracks for c in (getattr(tr, "clips", None) or [])
             if str(getattr(tr, "kind", "")) == "video"]
    if require_video and not video:
        problems.append("没有视频片段（video 轨为空）")
    total = float(getattr(timeline, "total_duration_sec", 0) or 0)
    if total <= 0:
        problems.append("时间线总时长为 0")
    if target_sec > 0 and total > 0:
        ratio = total / target_sec
        if ratio < 0.85 or ratio > 1.15:
            problems.append(
                f"时间线时长 {total:.1f}s 与配音目标 {target_sec:.1f}s 偏差过大（{ratio:.2f}×）")
    if has_audio:
        audio = [c for tr in tracks for c in (getattr(tr, "clips", None) or [])
                 if str(getattr(tr, "kind", "")) == "audio"]
        if not audio:
            problems.append("口播模式但音频轨为空")
    for tr in tracks:
        for c in (getattr(tr, "clips", None) or []):
            end = float(getattr(c, "start_sec", 0) or 0) + float(getattr(c, "duration_sec", 0) or 0)
            if total > 0 and end > total + 0.05:
                problems.append(f"片段 {getattr(c, 'id', '?')} 越过时间线结尾（{end:.1f}s > {total:.1f}s）")
                break
        if problems and problems[-1].startswith("片段"):
            break
    return problems


def _kind_value(kind: Any) -> str:
    return str(getattr(kind, "value", kind) or "")


def _caption_bounds(cap: dict[str, Any]) -> tuple[float, float, str]:
    text = str(cap.get("text") or cap.get("content") or "").strip()
    try:
        start = max(0.0, float(cap.get("start_sec", cap.get("start", 0.0)) or 0.0))
    except (TypeError, ValueError):
        start = 0.0
    end_raw = cap.get("end_sec", cap.get("end"))
    try:
        dur = float(cap.get("duration_sec") or 0.0 or 0.0)
    except (TypeError, ValueError):
        dur = 0.0
    if end_raw is not None:
        try:
            end = float(end_raw)
        except (TypeError, ValueError):
            end = start + dur
    else:
        end = start + dur
    if end <= start:
        end = start + max(0.2, dur)
    return start, end, text


def _scenes_from_audio_resources(
    audio_tl: Timeline | None,
    captions: list[dict[str, Any]],
    context: AgentContext,
) -> list[dict[str, Any]]:
    """audio-first 且 script_skeleton.scenes 为空时，从配音/字幕资源反推场景骨架。"""
    caps = [c for c in (captions or []) if isinstance(c, dict)]
    if not caps and audio_tl is not None:
        for track in audio_tl.tracks:
            tkind = _kind_value(track.kind)
            if tkind not in ("caption", "text"):
                continue
            for clip in track.clips:
                meta = getattr(clip, "metadata", {}) or {}
                ckind = _kind_value(getattr(clip, "kind", ""))
                if tkind == "text" and ckind != "caption" and meta.get("category") != "caption":
                    continue
                text = str(getattr(clip, "text", "") or meta.get("text") or "").strip()
                if text:
                    caps.append({
                        "text": text,
                        "start_sec": getattr(clip, "start_sec", 0.0),
                        "duration_sec": getattr(clip, "duration_sec", 0.0),
                    })
    scenes: list[dict[str, Any]] = []
    for idx, cap in enumerate(caps):
        start, end, text = _caption_bounds(cap)
        if not text:
            continue
        scenes.append({
            "scene_id": f"s{idx + 1}",
            "title": text[:24] or f"场景{idx + 1}",
            "description": text,
            "voiceover_script": text,
            "duration_sec": round(max(0.2, end - start), 3),
            "keywords": [],
        })
    if scenes:
        return scenes
    if audio_tl is not None:
        for track in audio_tl.tracks:
            if _kind_value(track.kind) != "audio":
                continue
            for clip in track.clips:
                meta = getattr(clip, "metadata", {}) or {}
                if meta.get("bgm"):
                    continue
                text = str(getattr(clip, "text", "") or meta.get("text") or "").strip() or f"口播 {len(scenes) + 1}"
                scenes.append({
                    "scene_id": f"s{len(scenes) + 1}",
                    "title": text[:24],
                    "description": text,
                    "voiceover_script": text,
                    "duration_sec": round(max(0.2, float(getattr(clip, "duration_sec", 0) or 1.0)), 3),
                    "keywords": [],
                })
    if not scenes and audio_tl is not None:
        try:
            tdur = float(audio_tl.total_duration_sec or audio_tl.duration_sec or 0.0)
        except Exception:  # noqa: BLE001
            tdur = 0.0
        if tdur > 0:
            scenes.append({
                "scene_id": "s1",
                "title": str(getattr(context, "topic", "") or "口播")[:24],
                "description": str(getattr(context, "topic", "") or ""),
                "voiceover_script": "",
                "duration_sec": round(tdur, 3),
                "keywords": [],
            })
    return scenes


def _apply_audio_first_resources(
    timeline: Timeline,
    *,
    audio_tl: Timeline | None,
    captions: list[dict[str, Any]],
    caption_track: Track,
    audio_track: Track,
) -> Timeline:
    """把黑板 audio_timeline/captions 合入剪辑时间线：严格音画锚定并保留配音轨。"""
    cap_source = [c for c in (captions or []) if isinstance(c, dict)]
    if not cap_source and audio_tl is not None:
        for track in audio_tl.tracks:
            tkind = _kind_value(track.kind)
            if tkind not in ("caption", "text"):
                continue
            for clip in track.clips:
                meta = getattr(clip, "metadata", {}) or {}
                ckind = _kind_value(getattr(clip, "kind", ""))
                if tkind == "text" and ckind != "caption" and meta.get("category") != "caption":
                    continue
                text = str(getattr(clip, "text", "") or meta.get("text") or "").strip()
                if not text:
                    continue
                start = float(getattr(clip, "start_sec", 0.0) or 0.0)
                dur = float(getattr(clip, "duration_sec", 0.0) or 0.0)
                cap_source.append({
                    "text": text,
                    "start_sec": start,
                    "end_sec": start + dur,
                    "duration_sec": dur,
                    "words": meta.get("words") or [],
                    "dubbing": meta.get("dubbing"),
                    "voice_id": meta.get("voice_id", ""),
                })
    if cap_source:
        new_caps: list[Clip] = []
        for idx, cap in enumerate(cap_source):
            start, end, text = _caption_bounds(cap)
            if not text:
                continue
            meta_in = cap.get("metadata") if isinstance(cap.get("metadata"), dict) else {}
            new_caps.append(Clip(
                id=str(cap.get("id") or f"cc_audio_{idx}"),
                kind=ClipKind.CAPTION,
                asset_id="",
                track_id=caption_track.id,
                start_sec=round(start, 3),
                duration_sec=round(max(0.05, end - start), 3),
                text=text[:200],
                font="sans-serif",
                stroke_width=2.0,
                stroke_color="#000000",
                shadow_x=1.0,
                shadow_y=1.0,
                shadow_color="#80000000",
                metadata={
                    **meta_in,
                    "category": "caption",
                    "position": "bottom",
                    "renderer": "ass",
                    "source": "audio_first",
                    "words": list(cap.get("words") or meta_in.get("words") or []),
                    "dubbing": bool(cap.get("dubbing") or meta_in.get("dubbing")),
                    "voice_id": str(cap.get("voice_id") or meta_in.get("voice_id") or ""),
                },
            ))
        if new_caps:
            new_caps.sort(key=lambda c: c.start_sec)
            caption_track.clips = new_caps

    if audio_tl is not None:
        audio_tracks = [
            t for t in audio_tl.tracks
            if _kind_value(t.kind) == "audio"
            and any(not (getattr(c, "metadata", {}) or {}).get("bgm") for c in t.clips)
        ]
        if audio_tracks:
            non_audio_tracks = [
                t for t in timeline.tracks
                if not (_kind_value(t.kind) == "audio" and (t.id == audio_track.id))
            ]
            # 若存在双语音占位/旧轨，整体替换为黑板 audio_timeline 的配音轨
            non_audio_tracks = [t for t in non_audio_tracks if _kind_value(t.kind) != "audio"]
            copied_tracks: list[Track] = []
            for src in audio_tracks:
                copied = src.model_copy(deep=True)
                for clip in copied.clips:
                    clip.track_id = copied.id
                copied_tracks.append(copied)
            timeline.tracks = non_audio_tracks + copied_tracks
            for idx, track in enumerate(timeline.tracks):
                track.index = idx

    try:
        total = max(
            float(timeline.total_duration_sec or 0.0),
            float(timeline.duration_sec or 0.0),
            float(audio_tl.total_duration_sec or audio_tl.duration_sec or 0.0) if audio_tl is not None else 0.0,
        )
    except Exception:  # noqa: BLE001
        total = float(timeline.duration_sec or 0.0)
    timeline.duration_sec = round(total, 3)
    timeline.metadata["narration_anchored"] = True
    timeline.metadata["no_xfade"] = True
    if audio_tl is not None:
        timeline.metadata["audio_first"] = True
    if cap_source:
        timeline.metadata["audio_first_captions"] = len(cap_source)
    return timeline


class EditAgent(BaseAgent[EditInput, EditOutput]):
    """剪辑 Agent：从脚本骨架和素材生成粗剪时间线。"""

    agent_name = "edit_agent"
    #: 能力 → 优先实现（插件可用 capability 声明接管）
    capability_prefer: dict[str, tuple[str, ...]] = {}
    #: 仅列引擎层内置工具；插件工具（如 pv_engine / subtitle_*）由插件侧声明 `supported_agents` 动态并入 `effective_tool_whitelist()`。
    tool_whitelist: tuple[str, ...] = ()

    def __init__(self) -> None:
        super().__init__()
        self._llm = LLMService()
        self._quality_hint = ""  # C6: 自愈质检提示（_llm_decide_edit_profile 时填充）

    @staticmethod
    def _is_narration_anchored(context: AgentContext) -> bool:
        """时间线是否锚定在配音上（上传配音，或 voiceover 模式）。

        锚定时**不能用交叉转场**：clip 首尾相接放置，xfade 每处吃掉
        `transition_duration`，而配音/字幕按绝对时间铺 → 画面整体前移、
        末尾少一段画面（实测 42 个 dissolve × 0.4s = 16.8s 漂移）。
        """
        extra = context.extra_params or {}
        return bool(extra.get("audio_path")) or str(extra.get("video_mode") or "") == "voiceover"

    async def execute(
        self, input_data: EditInput, context: AgentContext
    ) -> EditOutput:
        notes: list[str] = []
        try:
            # 1. 解析输入
            scenes = input_data.script_skeleton.get("scenes", [])
            candidate_clips = input_data.candidate_clips or []
            # M2-B5 软编排：解析黑板 audio_timeline / captions（audio-first 双向支持）
            audio_tl = input_data.audio_timeline
            input_captions = [c for c in (input_data.captions or []) if isinstance(c, dict)]
            _extra = getattr(context, "extra_params", {}) or {}
            if audio_tl is None and isinstance(_extra.get("audio_timeline"), (Timeline, dict)):
                try:
                    audio_tl = (
                        _extra["audio_timeline"]
                        if isinstance(_extra["audio_timeline"], Timeline)
                        else Timeline.model_validate(_extra["audio_timeline"])
                    )
                except Exception:  # noqa: BLE001
                    audio_tl = None
            if not input_captions and isinstance(_extra.get("captions"), list):
                input_captions = [c for c in _extra["captions"] if isinstance(c, dict)]
            _audio_first = audio_tl is not None or bool(input_captions)
            _mode_raw = str(
                _extra.get("mode")
                or _extra.get("animation_mode")
                or _extra.get("video_mode")
                or ""
            ).strip().lower()
            _sk_mode_raw = str(
                ((input_data.script_skeleton or {}).get("mode") if isinstance(input_data.script_skeleton, dict) else "")
                or ""
            ).strip().lower()
            _pure_modes = ("full_animation", "pure_animation", "animation_only", "explainer_animation")
            _full_animation_mode = (
                _mode_raw in _pure_modes
                or _sk_mode_raw in _pure_modes
                or bool(_extra.get("full_animation"))
                or bool(_extra.get("pure_animation"))
            )
            _has_visual_material = _has_visual_candidate_material(candidate_clips)
            _bp_sources = []
            if isinstance(_extra.get("creative_blueprint"), dict):
                _bp_sources.append(_extra["creative_blueprint"])
            if isinstance(getattr(input_data, "creative_blueprint", None), dict):
                _bp_sources.append(input_data.creative_blueprint)
            _bp_pure = any(
                str(src.get("mode") or "").strip().lower() in _pure_modes
                or str(src.get("type_id") or "").strip().lower() == "explainer_animation"
                for src in _bp_sources
            )
            _pure_intent = (
                _full_animation_mode
                or _bp_pure
                or str(context.category_plugin_id or "").strip().lower() == "explainer_animation"
            )
            if not scenes and _audio_first:
                scenes = _scenes_from_audio_resources(audio_tl, input_captions, context)
            # 全局口播文案（配音驱动字幕的 fallback 源）：extra_params.script_text（requirements 完整文案）
            # → script_skeleton.voiceover → creative_brief 文案 → 场景拼接
            _sk = input_data.script_skeleton or {}
            _brief = input_data.creative_brief or {}
            # 会话存储的 creative_brief 即内层 draft（无 brief_draft 包装）——
            # 兼容三种形态：{brief_draft} 包装 / {creative_brief} 包装 / 裸 draft
            _brief_draft = (
                _brief.get("brief_draft")
                or _brief.get("creative_brief")
                or (_brief if isinstance(_brief, dict) and _brief.get("overview") else {})
            ) or {}
            global_voice = (
                (context.extra_params or {}).get("script_text")
                or _sk.get("voiceover")
                or _sk.get("script")
                or _brief_draft.get("overview")
                or _brief_draft.get("script")
                or _brief_draft.get("content")
                or ""
            ) or ""
            if not global_voice:
                # 最后兜底：场景 description/voiceover 拼接
                global_voice = "。".join(
                    str(s.get("voiceover_script") or s.get("text") or "").strip()
                    for s in scenes if (s.get("voiceover_script") or s.get("text"))
                )
            if not global_voice and (_pure_intent or (_audio_first and not _has_visual_material)):
                global_voice = "。".join(
                    str(s.get("narration") or s.get("voiceover_script") or s.get("title") or "").strip()
                    for s in scenes
                    if (s.get("narration") or s.get("voiceover_script") or s.get("title"))
                )
            logger.info("EditAgent: 全局文案 %d 字（字幕 fallback 源）", len(global_voice))
            logger.info("EditAgent: %d 个场景, %d 候选素材", len(scenes), len(candidate_clips))
            # 画幅/帧率参数化——竖屏管线产出 1080x1920（原硬编码 1920x1080
            # 使 MaterialAgent 的竖屏过滤/打分前功尽弃）
            orientation = str((context.extra_params or {}).get("orientation", "landscape") or "landscape")
            if orientation == "portrait":
                canvas_w, canvas_h = 1080, 1920
            else:
                canvas_w, canvas_h = 1920, 1080
            _fps_raw = (context.extra_params or {}).get("fps", 30)
            try:
                canvas_fps = int(_fps_raw) if _fps_raw else 30
            except (TypeError, ValueError):
                canvas_fps = 30
            canvas_fps = max(1, min(120, canvas_fps))
            if not scenes:
                logger.warning("EditAgent: 场景列表为空，无法生成时间线")
                # D5（PRD §19.5）：失败必须**说清原因与缺什么**——旧实现只写 edit_notes，
                # 上层拿不到 error/failure 只能归因 unknown，用户看到「unknown（retryable=retry_same）」。
                from clipwright.schema.agent import FailureReport, Need

                _reason = "分镜场景为空：structure 阶段没有产出可用 scenes（或 script_skeleton.scenes 缺失）"
                return EditOutput(
                    decision=AgentDecision.FAIL,
                    error=_reason,
                    needs=[Need(field="scenes", from_stage="structure",
                                why="剪辑需要分镜场景（title/description/duration）")],
                    failure=FailureReport(
                        category="input_insufficient",
                        blocking_point=_reason[:200],
                        retryable="needs_upstream",
                        evidence=[{"kind": "empty_scenes", "text": "scenes=[]"}],
                    ),
                    # 失败时**不返回时间线**（D6）：空壳 Timeline 一旦入库，
                    # 下游 animation/audio 会以为"有时间线"继续跑，最终交付空片。
                    timeline=None,
                    edit_notes=["场景列表为空"],
                )

            # 2. 获取 Persona 剪辑参数（经 category_plugin 翻译）
            # A-05：类型规则在这里收口（strict 覆盖用户值 / soft 只记录），
            # 下游不再直接读原始 shot_params 并自行兜底 5000。
            from clipwright.services.type_spec_runtime import (
                emit_prompt_resolution,
                resolve_shot_params,
            )

            shot_params, _type_resolution = resolve_shot_params(
                context.extra_params, context.category_plugin_id
            )
            # F8/V45：裁决结果写进 trace（参数来源、冲突、槽位、变形判定）
            emit_prompt_resolution(
                context.pipeline_id,
                "edit_agent",
                _type_resolution,
                category_id=context.category_plugin_id,
                stage="edit",
            )
            for _conflict in _type_resolution.conflicts:
                notes.append(f"类型规范[{_conflict.code}] {_conflict.message}")
            if _type_resolution.deformation:
                notes.append(
                    "类型变形风险："
                    + "；".join(_type_resolution.deformation.get("reasons") or [])
                )
            cut_profile = context.extra_params.get("cut_profile", "even_flow")
            # transition_weights 此前只有读取点（无写入者）。合理来源是「视频类型」
            # 的镜头参数：类型插件若声明了转场权重就用它，否则空字典（保持现状）。
            transition_weights = (
                context.extra_params.get("transition_weights")
                or (shot_params or {}).get("transition_weights")
                or {}
            )
            # 节拍对齐剪辑 beat-sync — cut_on_beat + BPM（来自类型配置/音频检测）
            cut_on_beat = bool(context.extra_params.get("cut_on_beat", False))
            beat_bpm = float(context.extra_params.get("bpm", 120) or 120)

            base_shot_ms = shot_params.get("base_shot_ms", 5000)

            # 2.5 LLM 剪辑档案决策（A1）：内容情绪 + persona cut_profile + 类型节奏 → 结构化 JSON。
            # 任何失败（LLM 禁用/异常/非 JSON/字段非法）→ None → 沿用下方现有规则，
            # 管线在 LLM 不可用时仍可正常运行（Must-Not-Have：保留规则回退）。
            llm_profile = await self._llm_decide_edit_profile(
                scenes,
                {
                    "persona_id": context.persona_id,
                    "topic": context.topic,
                    "cut_profile": cut_profile,
                    "shot_params": shot_params,
                    "transition_weights": transition_weights,
                    **(
                        {"creative_blueprint": input_data.creative_blueprint}
                        if isinstance(getattr(input_data, "creative_blueprint", None), dict)
                        else {}
                    ),
                },
                context.category_plugin_id,
                pipeline_id=context.pipeline_id,
                extra_params=context.extra_params,
            )
            llm_pip_scenes: set[int] = set()
            if llm_profile is not None:
                base_shot_ms = llm_profile["base_shot_ms"]
                transition_weights = llm_profile["transition_weights"]
                llm_pip_scenes = set(llm_profile["pip_scenes"])
                notes.append(
                    f"LLM 剪辑档案: base_shot_ms={base_shot_ms}ms, "
                    f"transitions={','.join(sorted(transition_weights.keys()))}, "
                    f"pip_scenes={sorted(llm_pip_scenes)}"
                )
                notes.extend(llm_profile["pacing_notes"])
            else:
                notes.append("LLM 剪辑档案不可用，沿用规则剪辑参数")

            base_shot_sec = base_shot_ms / 1000.0
            # 轮 87：权重加权抽取替代 max()——旧实现对内置类型恒返回
            # hard_cut（其权重必为最大），vlog 0.4/0.3/0.3、评测 0.5/0.3/0.2
            # 的混合意图全部塌缩为硬切。用 pipeline_id 做种子保证同管线可复现。
            pref_transition = _weighted_transition_pick(
                transition_weights, seed=context.pipeline_id
            ) if transition_weights else "hard_cut"

            # 规划书字幕总开关门控（PRD §3 规则 1：规划书关闭字幕 = 初始生产 0 生成、0 费用）
            _plan_dict = (
                input_data.production_plan
                if isinstance(input_data.production_plan, dict)
                else (
                    context.extra_params.get("production_plan")
                    if isinstance(context.extra_params.get("production_plan"), dict)
                    else {}
                )
            )
            from clipwright.services.subtitle_production import should_generate_subtitle_feature
            _plan_subtitles_enabled = should_generate_subtitle_feature(_plan_dict, "subtitles")
            if not _plan_subtitles_enabled:
                notes.append("规划书已关闭字幕：初始生产跳过字幕生成（编辑器开启后可实时按需生成）")

            # 3. 构建轨道（检测是否需要 PiP 画中画叠加轨）
            # 字幕切分方式与前端「按句号/按标点」一致（缺省 punctuation 保持旧行为）
            _split_mode = str(context.extra_params.get("split_mode") or "punctuation")
            vid_track = Track(id=_uid("t"), name="视频轨", kind=ClipKind.VIDEO, index=0)
            text_track = Track(id=_uid("t"), name="文字轨", kind=ClipKind.TEXT, index=1)
            caption_track = Track(id=_uid("t"), name="字幕轨", kind=ClipKind.CAPTION, index=2)
            audio_track = Track(id=_uid("t"), name="音频轨", kind=ClipKind.AUDIO, index=3)
            pip_track = None  # 画中画轨，按需创建

            # 检查场景描述中是否有 PiP 需求；LLM 档案指定的 pip_scenes 同样触发
            # 与 _process_scene_units 共用同一判定函数（原两套关键词分叉，
            # 含 [PiP] 字面标记的场景会创建不了画中画轨）
            has_pip = any(
                _scene_is_pip(s.get("description", "") or "", i, llm_pip_scenes)
                for i, s in enumerate(scenes)
            )
            if has_pip:
                pip_track = Track(id=_uid("t"), name="画中画", kind=ClipKind.VIDEO, index=4)
            _pure_skeleton = _pure_intent or (_audio_first and not _has_visual_material)
            anim_marker_track = None
            if _pure_skeleton:
                anim_marker_track = Track(
                    id=_uid("t"),
                    name="动画分镜轨",
                    kind=ClipKind.ANIMATION,
                    index=4,
                    metadata={
                        "pure_animation": True,
                        "storyboard_markers": True,
                        "visible": False,
                    },
                )

            # 4. 标准化场景时长：优先**配音时长**（字幕必须与配音同步）→ 规划书总时长 → 场景和
            scene_count = len(scenes)
            total_scene_duration = sum(
                s.get("duration_sec", base_shot_sec) for s in scenes
            )
            audio_dur = context.extra_params.get("audio_duration_sec", 0) or 0
            if audio_tl is not None:
                try:
                    tl_dur = float(audio_tl.total_duration_sec or audio_tl.duration_sec or 0.0 or 0.0)
                except Exception:  # noqa: BLE001
                    tl_dur = 0.0
                audio_dur = max(float(audio_dur or 0.0), tl_dur)
            if input_captions:
                cap_end = max((_caption_bounds(c)[1] for c in input_captions), default=0.0)
                audio_dur = max(float(audio_dur or 0.0), cap_end)
            target_duration = float(audio_dur) if audio_dur > 0 else total_scene_duration
            try:
                plan = input_data.production_plan or {}
                plan_dur = plan.get("total_duration_sec")
                if isinstance(plan_dur, (int, float)) and plan_dur > 0:
                    # 规划书时长仅在无配音时生效（配音优先：字幕/画面必须与配音对齐）
                    if audio_dur <= 0:
                        target_duration = float(plan_dur)
                        notes.append(f"按规划书总时长对齐: {target_duration:.0f}s")
                    else:
                        notes.append(f"按配音时长对齐: {target_duration:.0f}s（规划书 {float(plan_dur):.0f}s 被配音覆盖）")
            except Exception:
                pass
            logger.info("EditAgent 时长: scenes=%d, sum=%.0fs, target=%.0fs (extra audio_duration_sec=%s)",
                        scene_count, total_scene_duration, target_duration,
                        context.extra_params.get("audio_duration_sec"))
            if target_duration > 0 and total_scene_duration > 0:
                duration_scale = target_duration / total_scene_duration
                notes.append(f"时长缩放: {total_scene_duration:.0f}s → {target_duration:.0f}s (x{duration_scale:.2f})")
            else:
                duration_scale = 1.0
                notes.append(f"无时长缩放: total={total_scene_duration:.0f}s, target={target_duration:.0f}s")

            # 4.5 镜头节奏归一（D23 拍板版）：类型声明的 min/max_shot_ms 此前只钳
            # LLM 剪辑档案的 base_shot_ms，不夹逐段时长——真机因此跑出过低片段（V2）
            # 和 6.1s 平均镜头的"歌词 MV"（V35）。默认策略**保总时长**：
            #   低于下限 → merge（相邻场景合并，镜头变少变长）
            #   高于上限 → split（超长场景切分，镜头变多变短）
            # 历史候选仍可切换：shot_floor_policy=record/extend/loop、
            # shot_cap_policy=record。含 off 时零行为变化。
            from clipwright.services.shot_floor import (
                apply_scene_floor,
                fill_mode,
                merge_to_floor,
                normalize_cap_policy,
                normalize_policy,
                split_to_ceiling,
            )

            _floor_policy = normalize_policy(
                (context.extra_params or {}).get("shot_floor_policy") or "merge"
            )
            _cap_policy = normalize_cap_policy(
                (context.extra_params or {}).get("shot_cap_policy") or "split"
            )
            _floor_ms = float(shot_params.get("min_shot_ms") or 0)
            _cap_ms = float(shot_params.get("max_shot_ms") or 0)

            def _scale(design_sec: float) -> float:
                return design_sec * duration_scale

            def _unscale(actual_sec: float) -> float:
                return actual_sec / duration_scale if duration_scale else actual_sec

            def _design_sec(scene: dict[str, Any]) -> float:
                """场景设计时长：未声明时按类型的基准节奏（`base_shot_ms`）估。

                缺 `duration_sec` 的场景，其真实时长要到放置段才由 `base_shot_sec`
                决定；这里若硬塞 5.0 秒，会把"还没定时长"的场景当成超长场景切碎
                （实测过一次：3 个无时长场景被切成 6 段）。
                """
                declared = scene.get("duration_sec")
                if declared in (None, "", 0, 0.0):
                    return float(shot_params.get("base_shot_ms") or 5000) / 1000.0
                return float(declared)

            def _emit_rhythm_event(kind: str, label: str, detail: dict[str, Any]) -> None:
                try:
                    from clipwright.services.trace import add_event

                    add_event(
                        context.pipeline_id, "edit", kind,
                        f"{label}：{len(detail.get('conflicts') or [])} 段需要调整",
                        detail=detail,
                    )
                except Exception as exc:  # noqa: BLE001 - 留痕失败不得影响出片
                    logger.warning("%s 事件写入失败（已跳过）: %s", kind, exc)

            # ── 4.5a 下限（M1-07：合并保留全部原场景 ID、原话、候选与字幕）──
            if _floor_policy == "merge" and _floor_ms > 0:
                _outcome = merge_to_floor(
                    [_scale(_design_sec(s)) for s in scenes],
                    _floor_ms / 1000.0,
                )
                if _outcome.changed:
                    from clipwright.services.edit_planner import merge_scenes_preserving_lineage

                    scenes = merge_scenes_preserving_lineage(
                        scenes,
                        _outcome.groups,
                        [_unscale(d) for d in _outcome.durations],
                    )
                    notes.append(
                        f"镜头下限策略[merge]：{len(_outcome.conflicts)} 处合并，"
                        f"场景 {len(_outcome.groups)} 段、总时长不变"
                    )
                if _outcome.conflicts and _outcome.changed:
                    _emit_rhythm_event(
                        "shot_floor", f"镜头下限策略 {_floor_policy}",
                        {
                            "policy": _floor_policy,
                            "min_shot_ms": _floor_ms,
                            "fill": "merge",
                            "conflicts": _outcome.conflicts,
                        },
                    )
                    notes.extend(
                        f"镜头下限[{c['code']}] {c['message']}" for c in _outcome.conflicts
                    )
            elif _floor_policy not in ("off", "merge") and _floor_ms > 0:
                _outcome = apply_scene_floor(
                    [_scale(_design_sec(s)) for s in scenes],
                    _floor_ms / 1000.0,
                    policy=_floor_policy,
                )
                if _outcome.changed:
                    # 只有 extend/loop 会改时长；按缩放前的比例写回场景
                    for _index, _scene in enumerate(scenes):
                        _scene["duration_sec"] = round(
                            _unscale(_outcome.durations[_index]), 6
                        )
                    notes.append(
                        f"镜头下限策略[{_floor_policy}]：{len(_outcome.conflicts)} 段低于 "
                        f"{_floor_ms:.0f}ms，已抬到下限（fill={fill_mode(_floor_policy) or 'none'}）"
                    )
                if _outcome.conflicts:
                    _emit_rhythm_event(
                        "shot_floor", f"镜头下限策略 {_floor_policy}",
                        {
                            "policy": _floor_policy,
                            "min_shot_ms": _floor_ms,
                            "fill": fill_mode(_floor_policy),
                            "conflicts": _outcome.conflicts,
                        },
                    )
                    notes.extend(
                        f"镜头下限[{c['code']}] {c['message']}" for c in _outcome.conflicts
                    )

            # ── 4.5b 上限（M1-07：拆分保留父级 origin_scene_indices / IDs / 原话，不覆写原下标）──
            if _cap_policy == "split" and _cap_ms > 0:
                _cap_outcome = split_to_ceiling(
                    [_scale(_design_sec(s)) for s in scenes],
                    _cap_ms / 1000.0,
                )
                if _cap_outcome.changed:
                    from clipwright.services.edit_planner import split_scenes_preserving_lineage

                    scenes = split_scenes_preserving_lineage(
                        scenes,
                        _cap_outcome.groups,
                        [_unscale(d) for d in _cap_outcome.durations],
                    )
                    notes.append(
                        f"镜头上限策略[split]：{len(_cap_outcome.conflicts)} 段超上限，"
                        f"场景 {len(_cap_outcome.groups)} → {len(scenes)} 镜、总时长不变"
                    )
                    _emit_rhythm_event(
                        "shot_ceiling", f"镜头上限策略 {_cap_policy}",
                        {
                            "policy": _cap_policy,
                            "max_shot_ms": _cap_ms,
                            "conflicts": _cap_outcome.conflicts,
                        },
                    )
                    notes.extend(
                        f"镜头上限[{c['code']}] {c['message']}" for c in _cap_outcome.conflicts
                    )

            # 5. 对每个场景取素材（多段素材拼接，填满场景时长）
            # 场景裁剪/文字占位是主要 IO（网络下载 + ffmpeg）→ 场景级有界并行。
            # 关键：场景处理只计算本地放置段（不触碰共享轨道 / current_time），
            # 轨道装配在下方按场景顺序串行执行，保证时间线顺序与串行版完全一致。
            scene_concurrency = max(1, int(getattr(settings, "material_concurrency", 6)))
            scene_sem = asyncio.Semaphore(scene_concurrency)
            _pure_skeleton = _pure_intent or (_audio_first and not _has_visual_material)
            # M1-06 / M3-01 / M3-02：全片导演规划（按 edit_planning_mode=off|shadow|on 分流）+ 稀缺分配 + 不可变 CutDecision
            from clipwright.services.edit_planner import (
                allocate_film_candidates,
                build_scene_cut_decisions,
                build_sound_intents,
                order_scene_candidates,
                plan_whole_film_with_llm,
                snap_cut_time_preserving_speech,
            )

            planning_mode = str(
                (context.extra_params or {}).get("edit_planning_mode")
                or getattr(settings, "edit_planning_mode", "off")
                or "off"
            ).strip().lower()
            if planning_mode not in ("off", "shadow", "on"):
                planning_mode = "off"
            _local_only = bool(
                (getattr(input_data, "scope_policy", None) or {}).get("local_only")
                or (context.extra_params or {}).get("local_only")
            )
            _audio_strategy = str(
                (context.extra_params or {}).get("audio_strategy")
                or ("use_uploaded_dub" if (context.extra_params or {}).get("uploaded_audio_path") else "use_original_speech")
            )

            film_allocations: dict[int, dict[str, Any]] = {}
            edit_gaps_models: list[Any] = []
            decisions_by_scene: dict[int, list[Any]] = {}
            llm_film_plan: dict[str, Any] = {"used_llm": False, "j_l_cuts": {}}
            if not _pure_skeleton:
                _cands_by_scene: dict[int, list[dict[str, Any]]] = {}
                for _si, _sc in enumerate(scenes):
                    _orig_list = [
                        int(x) for x in (_sc.get("origin_scene_indices") or [int(_sc.get("_orig_index", _si))])
                    ]
                    _pool: list[dict[str, Any]] = []
                    _extra_refs: list[str] = []
                    for _c in candidate_clips:
                        if _c.get("scene_index") in _orig_list:
                            _pool.extend(_c.get("suggested_assets") or [])
                            _extra_refs.extend(str(r) for r in (_c.get("material_refs") or []) if r)
                    _cands_by_scene[_si] = order_scene_candidates(_sc, _pool, extra_refs=_extra_refs)

                if planning_mode in ("on", "shadow") and not _local_only and getattr(self, "_llm", None) is not None:
                    llm_film_plan = await plan_whole_film_with_llm(
                        scenes,
                        _cands_by_scene,
                        audio_strategy=_audio_strategy,
                        llm=self._llm,
                        local_only=_local_only,
                    )
                    if planning_mode == "on" and llm_film_plan.get("used_llm"):
                        for _si, _pref_id in (llm_film_plan.get("preferred_windows") or {}).items():
                            _pool_i = _cands_by_scene.get(_si) or []
                            _hit = next(
                                (a for a in _pool_i if _pref_id in (a.get("window_id"), a.get("shot_ref"), a.get("asset_id"))),
                                None,
                            )
                            if _hit is not None:
                                _cands_by_scene[_si] = [_hit] + [a for a in _pool_i if a is not _hit]
                        for _cb_i in (llm_film_plan.get("intentional_callbacks") or set()):
                            if 0 <= _cb_i < len(scenes):
                                scenes[_cb_i] = {**scenes[_cb_i], "intentional_callback": True}
                        if llm_film_plan.get("chapter_notes"):
                            notes.extend(f"全片规划：{n}" for n in llm_film_plan["chapter_notes"][:4])
                    elif planning_mode == "shadow":
                        notes.append(f"全片剪辑影子记录：mode=shadow used_llm={llm_film_plan.get('used_llm', False)}")
                        _ws_root = str((context.extra_params or {}).get("workspace_root") or "").strip()
                        if _ws_root:
                            try:
                                import json as _json
                                from pathlib import Path as _Path

                                _sp = _Path(_ws_root) / "reports" / "shadow-edit.json"
                                _sp.parent.mkdir(parents=True, exist_ok=True)
                                _sp.write_text(
                                    _json.dumps(
                                        {
                                            "mode": "shadow",
                                            "used_llm": bool(llm_film_plan.get("used_llm")),
                                            "preferred_windows": llm_film_plan.get("preferred_windows") or {},
                                            "intentional_callbacks": sorted(llm_film_plan.get("intentional_callbacks") or []),
                                            "j_l_cuts": {
                                                str(k): list(v) for k, v in (llm_film_plan.get("j_l_cuts") or {}).items()
                                            },
                                            "rejected_hallucinations": llm_film_plan.get("rejected_hallucinations") or [],
                                        },
                                        ensure_ascii=False,
                                        indent=2,
                                    ),
                                    encoding="utf-8",
                                )
                            except Exception:  # noqa: BLE001
                                pass

                film_allocations, edit_gaps_models = allocate_film_candidates(
                    scenes, _cands_by_scene,
                )
                _tl_ticks_cursor = 0
                _global_source_cursor: dict[str, int] = {}
                for _si, _sc in enumerate(scenes):
                    _sdur = float(_sc.get("duration_sec", base_shot_sec) * duration_scale)
                    _alloc = film_allocations.get(_si) or {}
                    _ordered = list(_cands_by_scene.get(_si) or [])
                    _picked = _alloc.get("asset")
                    if _picked is not None:
                        _pid_key = str(_picked.get("window_id") or _picked.get("shot_ref") or _picked.get("asset_id") or "")
                        _ordered = [_picked] + [
                            a for a in _ordered
                            if str(a.get("window_id") or a.get("shot_ref") or a.get("asset_id") or "") != _pid_key
                        ]
                    _decs = build_scene_cut_decisions(
                        _si,
                        _sc,
                        _ordered,
                        scene_duration_sec=_sdur,
                        timeline_start_ticks=_tl_ticks_cursor,
                        is_pip=_scene_is_pip(_sc.get("description", ""), int(_sc.get("_orig_index", _si)), llm_pip_scenes),
                        override_reason=str(_alloc.get("override_reason") or ""),
                        alternatives=_alloc.get("alternatives") or [],
                        source_use_cursor=_global_source_cursor,
                    )
                    decisions_by_scene[_si] = _decs
                    if _decs:
                        _tl_ticks_cursor = _decs[-1].timeline_out_ticks
                    else:
                        from clipwright.utils.timebase import seconds_to_ticks as _s2t
                        _tl_ticks_cursor += _s2t(max(0.0, _sdur))

            planned_trims = {} if _pure_skeleton else await self._prefetch_first_trims(
                scenes, candidate_clips,
                duration_scale=duration_scale, base_shot_sec=base_shot_sec,
                decisions_by_scene=decisions_by_scene,
            )

            async def _process_one(i: int, scene: dict[str, Any]) -> list[dict[str, Any]]:
                async with scene_sem:
                    scene_duration = scene.get("duration_sec", base_shot_sec) * duration_scale
                    if _pure_skeleton:
                        return [{
                            "seg_dur": scene_duration,
                            "processed_path": "",
                            "asset": None,
                            "is_pip": False,
                            "placeholder_note": "",
                            "skeleton_only": True,
                        }]
                    try:
                        return await self._process_scene_units(
                            i, scene,
                            candidate_clips=candidate_clips,
                            scene_duration=scene_duration,
                            context=context,
                            width=canvas_w, height=canvas_h,
                            pip_scene_indices=llm_pip_scenes,
                            precomputed=planned_trims,
                            scene_decisions=decisions_by_scene.get(i),
                            scene_allocation=film_allocations.get(i),
                        )
                    except Exception as e:
                        # 单场景异常降级为文字占位，不再让整 Agent 失败
                        # （原 gather 无 return_exceptions，一个场景网络错误丢弃全部场景成果）
                        logger.warning("EditAgent: 场景 %d 处理异常（降级占位）: %s", i, e)
                        add_event(context.pipeline_id, "edit", "warning",
                                  f"场景{i} 处理异常，降级为文字占位: {str(e)[:120]}")
                        fallback_note = f"场景{i}: 处理异常降级文字占位"
                        try:
                            text_result = await asyncio.wait_for(
                                # 能力动态解析：capability="text_placeholder"
                                self.call_tool(
                                    "text_placeholder",
                                    text=scene.get("title", f"场景{i+1}"),
                                    duration_sec=scene_duration,
                                ),
                                timeout=_TRIM_TOOL_TIMEOUT_SEC,
                            )
                        except Exception:
                            text_result = None
                        if text_result is not None and text_result.status == "success" and text_result.output_path:
                            return [{
                                "seg_dur": scene_duration,
                                "processed_path": text_result.output_path,
                                "asset": None,
                                "is_pip": False,
                                "placeholder_note": fallback_note,
                            }]
                        return [{
                            "seg_dur": scene_duration,
                            "processed_path": "",
                            "asset": None,
                            "is_pip": False,
                            "placeholder_note": fallback_note + "（占位生成亦失败）",
                        }]

            scene_results = await asyncio.gather(
                *(_process_one(i, s) for i, s in enumerate(scenes)),
                return_exceptions=True,
            )
            # return_exceptions 兜底：_process_one 自身不应抛，但防御性降级
            for idx, r in enumerate(scene_results):
                if isinstance(r, Exception):
                    logger.warning("EditAgent: 场景 %d gather 异常（空单元降级）: %s", idx, r)
                    scene_results[idx] = [{
                        "seg_dur": scenes[idx].get("duration_sec", base_shot_sec) * duration_scale
                        if idx < len(scenes) else 1.0,
                        "processed_path": "",
                        "asset": None,
                        "is_pip": False,
                        "placeholder_note": f"场景{idx}: 处理异常降级",
                    }]

            # 串行装配：clip 放置在共享轨道上，start_sec 由全局 current_time 累积决定，
            # 必须按场景顺序逐个放置，才能复现串行版的 clip 顺序 / start_sec / scene_asset_map 键。
            current_time = 0.0
            scene_asset_map: dict[str, dict] = {}
            missing_scenes: list[tuple[float, float, int]] = []  # (start, dur, scene_idx) 缺字幕的场景

            # beat-sync 场景起点吸附参数（M3-03：支持非零首拍与置信度门控）
            beat_interval = 60.0 / max(beat_bpm, 30.0) if cut_on_beat else None
            beat_zero_sec = float(context.extra_params.get("beat_zero_sec") or 0.0)
            beat_confidence = float(context.extra_params.get("beat_confidence", 1.0))

            # 配音锚定（E2E 2026-10-28）：上传配音 / voiceover 模式下，场景时长来自
            # 口播分段，画面必须与语音逐段对齐。此时**任何交叉转场都会让画面整体
            # 前移 0.4s/次**（42 个切点 = 16.8s 漂移）：配音和字幕按绝对时间铺，
            # 视频却缩短，渲出来音画不同步、末尾还少 17 秒画面。所以锚定配音时
            # 一律硬切（知识区本来就是"硬切为主"的风格）。
            _narration_anchored = self._is_narration_anchored(context) or _audio_first
            if _narration_anchored:
                notes.append("配音锚定：切点一律硬切（避免转场侵蚀造成音画漂移）")

            prev_kw: set[str] = set()  # 轮 85：上一场景关键词（转场逐切点用）
            for i, units in enumerate(scene_results):
                scene_obj = scenes[i] if i < len(scenes) else {}
                scene_desc = scene_obj.get("description", "")
                curr_kw = {str(k).strip() for k in (scene_obj.get("keywords") or [])
                           if str(k).strip()}
                # 话题切换判定：相邻场景关键词零交集（本轮转场决策用，
                # 随即滚动更新 prev_kw 供下一场景比较）
                topic_shift = bool(prev_kw and curr_kw and not (prev_kw & curr_kw))
                prev_kw = curr_kw
                # 场景起点吸附到最近拍点（非首场景，遵守非零首拍与对白/锁定保护）
                if beat_interval is not None and i > 0 and not _narration_anchored:
                    current_time, _snap_reason = snap_cut_time_preserving_speech(
                        current_time,
                        bpm=beat_bpm,
                        beat_zero_sec=beat_zero_sec,
                        beat_confidence=beat_confidence,
                        locked=bool(scene_obj.get("hard_locked")),
                        prev_cut_sec=0.0,
                    )
                scene_start_time = current_time
                scene_total_dur = sum(u["seg_dur"] for u in units)
                for ui, unit in enumerate(units):
                    seg_dur = unit["seg_dur"]
                    if unit.get("skeleton_only"):
                        # 纯动画骨架：不生成任何实拍视频 clip；保留音频占位、字幕与动画场景标记
                        _scene_id = str(scene_obj.get("scene_id") or f"s{i + 1}")
                        _scene_title = str(scene_obj.get("title") or f"场景{i + 1}").strip()
                        _scene_desc = str(scene_obj.get("description") or "")
                        _scene_narr = str(
                            scene_obj.get("narration")
                            or scene_obj.get("voiceover_script")
                            or scene_obj.get("text")
                            or ""
                        ).strip()
                        audio_track.clips.append(Clip(
                            id=_uid("c"),
                            kind=ClipKind.AUDIO,
                            asset_id="",
                            track_id=audio_track.id,
                            start_sec=current_time,
                            duration_sec=seg_dur,
                            volume=1.0,
                            metadata={
                                "pure_animation": True,
                                **(({"narration": _scene_narr}) if _scene_narr else {}),
                            },
                        ))
                        if anim_marker_track is not None and ui == 0:
                            _bg_intent = scene_obj.get("background_intent")
                            _tr_intent = scene_obj.get("transition_intent")
                            anim_marker_track.clips.append(Clip(
                                id=_uid("c"),
                                kind=ClipKind.ANIMATION,
                                asset_id="",
                                track_id=anim_marker_track.id,
                                start_sec=current_time,
                                duration_sec=seg_dur,
                                text=_scene_title,
                                scene_id=_scene_id,
                                metadata={
                                    "pure_animation": True,
                                    "scene_marker": True,
                                    "scene_index": i,
                                    "scene_id": _scene_id,
                                    "title": _scene_title,
                                    "description": _scene_desc,
                                    "narration": _scene_narr,
                                    "voiceover_script": str(
                                        scene_obj.get("voiceover_script") or _scene_narr or ""
                                    ),
                                    "keywords": [
                                        str(k).strip()
                                        for k in (scene_obj.get("keywords") or [])
                                        if str(k).strip()
                                    ],
                                    "visual_metaphor": str(
                                        scene_obj.get("visual_metaphor")
                                        or scene_obj.get("metaphor")
                                        or ""
                                    ),
                                    "camera_type": str(
                                        scene_obj.get("camera_type") or scene_obj.get("camera") or ""
                                    ),
                                    "composition": str(scene_obj.get("composition") or ""),
                                    "background_intent": (
                                        dict(_bg_intent) if isinstance(_bg_intent, dict) else {}
                                    ),
                                    "transition_intent": (
                                        dict(_tr_intent) if isinstance(_tr_intent, dict) else {}
                                    ),
                                    "scene_duration_sec": round(
                                        max(scene_total_dur, float(seg_dur or 0.0)), 3
                                    ),
                                    "layer": "storyboard_marker",
                                },
                            ))
                        current_time += seg_dur
                        continue

                    # 添加视频 clip（注入场景描述与不可变 CutDecision 溯源，杜绝预裁重复偏移）
                    vid_clip = self._make_clip(
                        kind=ClipKind.VIDEO,
                        track_id=vid_track.id,
                        start_sec=current_time,
                        duration_sec=seg_dur,
                        asset=unit["asset"],
                        clip_label=f"v_{i}_{len(vid_track.clips)}",
                        processed_path=unit["processed_path"],
                        decision=unit.get("decision"),
                    )
                    # 场景边界（非首场景的首个 clip）转场注入。C4: 经公共映射表
                    # 转换为合法 xfade 值（LLM 语义名如 crossfade/slide_left 直接
                    # 写入会在渲染期 EINVAL 硬切）。
                    # 轮 85：转场逐切点选择——LLM 档案存在时沿用其全局偏好；
                    # 规则路径按相邻场景关键词重叠判断话题连续性（延续 → 硬切，
                    # 话题切换 → 叠化），替代旧"要么全局一个转场、要么全硬切"。
                    if ui == 0 and i > 0 and not _narration_anchored:
                        if llm_profile is not None:
                            cut_transition = pref_transition
                        elif topic_shift:
                            cut_transition = "dissolve"
                        else:
                            cut_transition = "hard_cut"
                        if cut_transition and cut_transition != "hard_cut":
                            from clipwright.animation.xfade_map import to_xfade
                            vid_clip.transition_in = to_xfade(cut_transition)
                            vid_clip.transition_duration_sec = 0.4
                    # 注入描述信息到 metadata（B0.8：一幕多段 B-roll 或 split_to_ceiling 拆分时，
                    # 动画标记只挂载在主段 ui==0 且 split_part==0 上，避免同幕重复触发 N 次动画；
                    # 同时写入 scene_duration_sec 保留整幕总时长窗口）。
                    _is_primary_anim_clip = (
                        (ui == 0)
                        and (int(scene_obj.get("split_part") or 0) == 0)
                        and not bool(scene_obj.get("_suppress_anim_markers"))
                    )
                    _has_anim_marker = any(m in scene_desc for m in [
                        "【动画】", "【转场】", "【文字动画】", "【逻辑动画】",
                        "【过渡动画】", "【转场动画】",
                    ])
                    if _is_primary_anim_clip and _has_anim_marker:
                        if not vid_clip.metadata:
                            vid_clip.metadata = {}
                        vid_clip.metadata["description"] = scene_desc
                    if _is_primary_anim_clip and (
                        _has_anim_marker
                        or len(units) > 1
                        or float(scene_obj.get("_scene_window_sec") or 0.0) > 0
                    ):
                        if not vid_clip.metadata:
                            vid_clip.metadata = {}
                        vid_clip.metadata["scene_duration_sec"] = round(
                            max(
                                scene_total_dur,
                                float(scene_obj.get("_scene_window_sec") or 0.0),
                            ),
                            3,
                        )
                    # 透传场景语义字段（title / keywords / narration）至 vid_clip.metadata
                    _scene_title = str(scene_obj.get("title") or "").strip()
                    if _scene_title:
                        if not vid_clip.metadata:
                            vid_clip.metadata = {}
                        vid_clip.metadata["title"] = _scene_title
                    _scene_keywords = [
                        str(k).strip()
                        for k in (scene_obj.get("keywords") or [])
                        if str(k).strip()
                    ]
                    if _scene_keywords:
                        if not vid_clip.metadata:
                            vid_clip.metadata = {}
                        vid_clip.metadata["keywords"] = _scene_keywords
                    _scene_narration = str(
                        scene_obj.get("voiceover_script")
                        or scene_obj.get("narration")
                        or scene_obj.get("text")
                        or ""
                    ).strip()
                    if _scene_narration:
                        if not vid_clip.metadata:
                            vid_clip.metadata = {}
                        vid_clip.metadata["narration"] = _scene_narration
                    # 轮 83（知识区门槛）：结构 Agent 的镜头意图（visual_description）
                    # 全量透传到 clip.metadata——此前仅描述含动画标记时才透传
                    # description，"该出什么画面/素材偏好/动画意图"在剪辑产物中丢失，
                    # AnimationAgent 拿不到任何场景语义。
                    scene_visual = scene_obj.get("visual_description")
                    if isinstance(scene_visual, dict) and scene_visual:
                        if not vid_clip.metadata:
                            vid_clip.metadata = {}
                        vid_clip.metadata["visual_description"] = {
                            k: v for k, v in scene_visual.items() if v
                        }
                    # R8：规划书承接的真实镜头引用随片段落盘——这样"这一刀用的是哪个镜头"
                    # 在时间线上可回查（方案 → 成片的一致性不再靠人眼比对）。
                    from clipwright.services.scene_grounding import refs_to_clip_metadata
                    for key, value in refs_to_clip_metadata(scene_obj).items():
                        if not vid_clip.metadata:
                            vid_clip.metadata = {}
                        vid_clip.metadata[key] = value
                    vid_track.clips.append(vid_clip)

                    # 画中画：场景描述含 PiP 标记或 LLM 档案指定时，主视频 clip 后追加 PiP clip
                    if pip_track and unit["is_pip"]:
                        # E2E 2026-10-28 修复：旧实现直接把**主画面那段素材**再放一遍
                        # （实测 5/5 段与主画面 asset_id 完全相同），右下角小窗里就是
                        # 主画面的缩小复制品，零信息量；而且当时只写了一句
                        # "建议更换素材或移除画中画" 的备注，照样 append。
                        # 现在：必须拿到**与主画面不同**的素材才建 PiP，拿不到就不建。
                        main_asset_id = vid_track.clips[-1].asset_id if vid_track.clips else None
                        pip_alt = self._pick_pip_alt_asset(
                            candidate_clips, i, exclude={main_asset_id} if main_asset_id else set(),
                        )
                        pip_clip = None
                        if pip_alt is not None:
                            pip_clip = await self._make_pip_clip(
                                pip_alt, pip_track.id, current_time, seg_dur, f"pip_{i}",
                                context.pipeline_id,
                            )
                        if pip_clip is None:
                            notes.append(
                                f"场景{i+1}: 没有与主画面不同的备选素材，已跳过画中画"
                            )
                            if pipeline_id_for_degradation := context.pipeline_id:
                                add_event(
                                    pipeline_id_for_degradation, "edit", "info",
                                    f"跳过画中画：场景{i+1} 无备用素材",
                                )
                        else:
                            # 位置：优先场景配置（scene.pip_rect / metadata），否则右下角 30%
                            rect = self._pip_rect_for(scene_obj)
                            pip_clip.image_rect = rect
                            pip_track.clips.append(pip_clip)

                    # 文字 clip（由 AnimationAgent 管理，EditAgent 不预填充）
                    pass

                    # 音频轨占位
                    audio_clip = Clip(
                        id=_uid("c"),
                        kind=ClipKind.AUDIO,
                        asset_id="",
                        track_id=audio_track.id,
                        start_sec=current_time,
                        duration_sec=seg_dur,
                        volume=1.0,
                    )
                    audio_track.clips.append(audio_clip)

                    if unit["asset"]:
                        scene_asset_map[f"{i}_{len(vid_track.clips)}"] = unit["asset"]
                    if unit["placeholder_note"]:
                        notes.append(unit["placeholder_note"])

                    current_time += seg_dur

                # 配音驱动字幕：按场景 voiceover_script 逐句切分，时间 = 句内比例 × 场景时长
                # （场景总长已按配音时长缩放 → 字幕与配音时间轴对齐）。
                # 轨道统一：字幕落在 CAPTION 轨（kind=caption），前端 findCaptionTrack 直接命中；
                # animation_agent 的文字动画仍在 TEXT 轨，互不冲突。
                # 场景无 voiceover_script 时标记待补，场景循环后由全局文案按比例分配。
                if _plan_subtitles_enabled:
                    scene_voice = scenes[i].get("voiceover_script") or scenes[i].get("text") or ""
                    if _pure_skeleton:
                        scene_voice = (
                            scene_voice
                            or scenes[i].get("narration")
                            or scenes[i].get("voiceover")
                            or scenes[i].get("title")
                            or ""
                        )
                    sentences = _split_sentences(str(scene_voice), _split_mode)
                    if sentences and scene_total_dur > 0:
                        _append_caption_sentences(
                            caption_track, sentences, scene_start_time, scene_total_dur,
                        )
                    else:
                        missing_scenes.append((scene_start_time, scene_total_dur, i))

            # 全局文案补充：缺失 voiceover_script 的场景，用全局口播文案按场景时长比例分配字幕
            # （保证 CAPTION 轨有内容，前端 findCaptionTrack 可命中；不依赖 LLM 逐场景产出 voiceover_script）。
            if _plan_subtitles_enabled and missing_scenes:
                global_sentences = _split_sentences(global_voice, _split_mode)
                if global_sentences:
                    g_seg_lens = [max(len(s), 1) for s in global_sentences]
                    g_total_len = sum(g_seg_lens)
                    # 全局句子按缺失场景的时长比例切块
                    missing_total = sum(d for _, d, _ in missing_scenes)
                    g_cursor = 0
                    if missing_total > 0:
                        for s_start, s_dur, _sidx in missing_scenes:
                            # 本场景分到的全局句子数 = 时长比例 × 句子数
                            n_here = max(1, round((s_dur / missing_total) * len(global_sentences)))
                            here = global_sentences[g_cursor:g_cursor + n_here]
                            g_cursor += n_here
                            if here and s_dur > 0:
                                _append_caption_sentences(caption_track, here, s_start, s_dur)
                if caption_track.clips:
                    notes.append(f"全局文案补充字幕: {len(caption_track.clips)} 条（{len(missing_scenes)} 个场景无 voiceover_script）")

            # 5. 选择转场风格（pref_transition 已在步骤 2.5 计算）
            notes.append(f"转场偏好: {pref_transition}")
            notes.append(f"基准镜头时长: {base_shot_ms}ms")
            notes.append(f"剪辑节奏: {cut_profile}")
            notes.append(f"共 {len(scenes)} 场景, {len(candidate_clips)} 候选素材, "
                         f"{len(scene_asset_map)} 场景有匹配素材")

            # 6. 构建 Timeline（B3: 画幅/帧率按 orientation/extra_params 推导；透传规划书字幕/章节配置）
            from clipwright.schema.subtitle import (
                ChapterProductionConfig,
                SubtitleFeatureRecord,
                SubtitleFeatureState,
                SubtitleProductionConfig,
            )
            _sub_cfg = (
                SubtitleProductionConfig.model_validate(_plan_dict["subtitle_config"])
                if isinstance(_plan_dict.get("subtitle_config"), dict)
                else SubtitleProductionConfig()
            )
            _chap_cfg = (
                ChapterProductionConfig.model_validate(_plan_dict["chapter_config"])
                if isinstance(_plan_dict.get("chapter_config"), dict)
                else ChapterProductionConfig()
            )
            _feat_state = SubtitleFeatureState(
                subtitles=SubtitleFeatureRecord(
                    status="ready" if (_plan_subtitles_enabled and caption_track.clips) else "not_generated",
                    count=len(caption_track.clips) if _plan_subtitles_enabled else 0,
                    source="edit_agent" if (_plan_subtitles_enabled and caption_track.clips) else "",
                ),
            )
            timeline = Timeline(
                id=_uid("tl"),
                width=canvas_w,
                height=canvas_h,
                fps=canvas_fps,
                tracks=[vid_track, text_track, caption_track, audio_track]
                       + ([pip_track] if (pip_track and pip_track.clips) else [])
                       + ([anim_marker_track] if anim_marker_track is not None else []),
                subtitle_config=_sub_cfg,
                chapter_config=_chap_cfg,
                subtitle_feature_state=_feat_state,
            )
            if _narration_anchored:
                timeline.metadata["narration_anchored"] = True
                timeline.metadata["no_xfade"] = True
            timeline.duration_sec = timeline.total_duration_sec
            if audio_tl is not None or input_captions:
                timeline = _apply_audio_first_resources(
                    timeline,
                    audio_tl=audio_tl,
                    captions=input_captions,
                    caption_track=caption_track,
                    audio_track=audio_track,
                )
            if _pure_skeleton:
                timeline.metadata["mode"] = "full_animation"
                timeline.metadata["pure_animation"] = True
                _pure_scenes: list[dict[str, Any]] = []
                if anim_marker_track is not None:
                    for _cl in anim_marker_track.clips:
                        _sm = dict(_cl.metadata or {})
                        _sm["start_sec"] = round(float(_cl.start_sec or 0.0), 3)
                        _sm["duration_sec"] = round(float(_cl.duration_sec or 0.0), 3)
                        _pure_scenes.append(_sm)
                if not _pure_scenes:
                    _cursor = 0.0
                    for _idx, _sc in enumerate(scenes):
                        _dur = round(
                            max(
                                0.2,
                                float(_sc.get("duration_sec") or base_shot_sec) * duration_scale,
                            ),
                            3,
                        )
                        _pure_scenes.append({
                            "scene_index": _idx,
                            "scene_id": str(_sc.get("scene_id") or f"s{_idx + 1}"),
                            "title": str(_sc.get("title") or f"场景{_idx + 1}"),
                            "description": str(_sc.get("description") or ""),
                            "narration": str(
                                _sc.get("narration") or _sc.get("voiceover_script") or ""
                            ),
                            "start_sec": round(_cursor, 3),
                            "duration_sec": _dur,
                        })
                        _cursor += _dur
                timeline.metadata["pure_animation_scenes"] = _pure_scenes
                timeline.metadata["animation_scenes"] = _pure_scenes
                timeline.metadata["storyboard"] = _pure_scenes
                try:
                    from clipwright.animation.style_bible import attach_style_bible

                    _bible = attach_style_bible(
                        timeline,
                        context=context,
                        creative_blueprint=input_data.creative_blueprint,
                        scene_count=len(_pure_scenes) or len(scenes),
                    )
                    timeline.metadata["style_bible"] = _bible.to_dict()
                    notes.append(
                        f"纯动画骨架：StyleBible={_bible.visual_theme_id} "
                        f"bg={_bible.background_color} scenes={len(_pure_scenes)}"
                    )
                except Exception:  # noqa: BLE001 — 风格宪法失败不阻断骨架
                    pass

            # 轮 83（知识区门槛）：跨镜头色彩统一——按时间线平均亮度把每个
            # 视频片段的 fx_brightness 钳制到 [0.8, 1.25]，消除多源素材拼接
            # 的明暗跳变。enable_color_match 可开关（默认关，零行为变化）。
            _color_match_on = bool(context.extra_params.get("enable_color_match"))
            if not _color_match_on:
                try:
                    from clipwright.config import settings as _settings

                    # 死键兜底：请求没传时读全局开关（默认关，行为不变）
                    _color_match_on = bool(getattr(_settings, "edit_enable_color_match", False))
                except Exception:  # noqa: BLE001
                    _color_match_on = False
            if _color_match_on:
                try:
                    matched = await self._match_clip_luma(timeline)
                    if matched:
                        notes.append(f"色彩统一: 已校准 {matched} 个片段亮度")
                except Exception:
                    logger.exception("跨镜头亮度匹配失败（跳过，不影响时间线）")

            # 轮 84（数码评测专项）：全局 LUT——extra_params.lut_path（.cube，
            # 白名单内）写入所有视频片段 metadata，渲染端 lut3d 消费
            _lut_path = str(
                context.extra_params.get("lut_path")
                or (input_data.creative_brief or {}).get("lut_path")
                or ""
            ).strip()
            if _lut_path and Path(_lut_path).is_file() and _lut_path.lower().endswith(".cube"):
                for t in timeline.tracks:
                    if t.kind != ClipKind.VIDEO:
                        continue
                    for c in t.clips:
                        if not c.metadata:
                            c.metadata = {}
                        c.metadata["lut_path"] = _lut_path
                notes.append(f"已应用全局 LUT: {Path(_lut_path).name}")

            # PV 引擎联动（PRD F10）：时间线里只要有 ``metadata.pv`` 的 caption，
            # 就用引擎抽一张静帧挂到 clip.metadata.preview_still，供人工/质检复核。
            # 引擎没装/没配 → 静默跳过并记事件，绝不阻断剪辑。
            _pv_project = await self._attach_pv_preview(timeline, context)

            # 可选：让 LLM 用实时工具面（白名单）做一轮受控自检/修复建议。
            # 默认关闭（额外 LLM 成本），需要时 extra_params.enable_pv_llm_tools=true。
            _pv_llm_on = bool(context.extra_params.get("enable_pv_llm_tools"))
            if not _pv_llm_on:
                try:
                    from clipwright.config import settings as _settings

                    _pv_llm_on = bool(getattr(_settings, "edit_enable_pv_llm_tools", False))
                except Exception:  # noqa: BLE001
                    _pv_llm_on = False
            if _pv_project and _pv_llm_on:
                _loop = await self.run_tool_loop(
                    system_prompt=PV_ENGINE_ORCHESTRATOR_SYSTEM,
                    user_prompt=(f"项目文件：{_pv_project}\n"
                                 "请运行审计并汇报 verdict、FAIL 规则与修复建议。"),
                    tools=self.effective_tool_whitelist(),
                    max_rounds=2, max_calls=4, pipeline_id=context.pipeline_id,
                )
                notes.append(f"PV 自检：{_loop.get('status')}"
                             f"（工具调用 {len(_loop.get('tool_calls') or [])} 次）")

            # B17：交付前自检（固定清单）。不通过不失败——降级交付并留痕，
            # 让主 Agent 看见"这份时间线哪里不对"，而不是等到渲染才暴露。
            _gate_problems = _edit_gate_problems(
                timeline,
                target_sec=float(context.extra_params.get("audio_duration_sec", 0) or 0),
                has_audio=self._is_narration_anchored(context) or _audio_first,
                require_video=not _pure_skeleton,
            )
            if _gate_problems:
                from clipwright.services.degradation import note_degradation

                note_degradation(
                    "edit_gate_failed",
                    detail="；".join(_gate_problems[:5]),
                    scope="timeline",
                    impact="时间线自检未通过，继续交付并标记降级",
                )
                notes.append("自检未通过：" + "；".join(_gate_problems[:3]))

            all_cut_decisions = [
                d for decs in decisions_by_scene.values() for d in decs
            ]
            # 同步更新每条 decision 的最终执行态（实际裁剪路径/媒体模式）
            _executed_by_id: dict[str, Any] = {}
            for _u_list in scene_results:
                for _u in _u_list:
                    _d = _u.get("decision")
                    if _d is not None:
                        _executed_by_id[_d.decision_id] = _d
            final_decisions = [
                _executed_by_id.get(d.decision_id, d) for d in all_cut_decisions
            ]
            _requested_offsets: dict[str, tuple[str, float]] = {}
            if planning_mode == "on" and llm_film_plan.get("j_l_cuts"):
                for _si, (_edge, _off) in (llm_film_plan.get("j_l_cuts") or {}).items():
                    _s_decs = decisions_by_scene.get(_si) or []
                    if _s_decs:
                        _target_dec = _s_decs[-1] if _edge == "out" else _s_decs[0]
                        _requested_offsets[_target_dec.decision_id] = (_edge, float(_off))
            sound_intents = build_sound_intents(
                final_decisions,
                audio_strategy=_audio_strategy,
                requested_offsets_sec=_requested_offsets,
            )
            return EditOutput(
                decision=AgentDecision.PASS,
                timeline=timeline,
                edit_notes=notes,
                cut_decisions=[d.model_dump(mode="json") for d in final_decisions],
                sound_intents=[s.model_dump(mode="json") for s in sound_intents],
                edit_gaps=[g.model_dump(mode="json") for g in edit_gaps_models],
            )

        except Exception as e:
            logger.exception("EditAgent 执行失败")
            return self.build_error_output(str(e), EditOutput)

    # ── 工具方法 ──

    async def _llm_decide_edit_profile(
        self,
        scenes: list[dict[str, Any]],
        persona: dict[str, Any] | None,
        category: str,
        pipeline_id: str = "",
        quality_hint: str = "",
        extra_params: dict[str, Any] | None = None,
    ) -> dict[str, Any] | None:
        """LLM 剪辑档案决策：基准镜头时长 / 转场权重 / PiP 场景 / 节奏备注。

        输入内容情绪（场景标题/描述/关键词）+ persona cut_profile + 视频类型节奏，
        输出结构化 JSON 档案。任何失败（LLM 禁用、异常、非 JSON、字段非法）→ 返回 None，
        调用方必须回退现有规则——管线在 LLM 不可用时仍可正常运行。
        LLM 输出仅作为数据消费（只读取已知字段并做类型/范围校验），不执行任何指令。
        """
        self._quality_hint = quality_hint  # C6: 供提示词尾部注入质检问题
        if not scenes:
            return None
        if not bool(settings.llm_api_key):
            logger.info("EditAgent: 未配置 LLM API key，跳过剪辑档案决策")
            return None

        scene_lines = "\n".join(
            f"场景{i}: 标题={s.get('title', '')} | 内容={s.get('description', '')}"
            f" | 关键词={','.join(s.get('keywords') or [])}"
            f" | 旁白={str(s.get('voiceover_script') or s.get('text') or '')[:60]}"
            for i, s in enumerate(scenes)
        )
        from clipwright.plugins.prompt_overrides import resolve_constant

        system_prompt = resolve_constant("EDIT_PROFILE_SYSTEM")
        system_prompt += "\n\n" + resolve_constant("EDIT_BATCH_GUIDE")
        # 自愈重做时注入上一轮质检问题（原 _quality_issues 注入无 Agent 消费）
        system_prompt += self._quality_hint
        # V1/V15：类型身份 + 剪辑阶段规范（含反模式），固定序注入
        from clipwright.services.type_prompts import compose as compose_type_prompt

        system_prompt = compose_type_prompt(system_prompt, category, "edit")
        # V45 A/B 实测发现：用户创作提示词此前只进 requirements/structure，
        # **剪辑阶段看不到**，所以"硬切为主"影响不了镜头节奏。这里补上。
        from clipwright.services.creative_prompt import creative_prompt_block

        creative_block = creative_prompt_block(extra_params)
        if creative_block:
            system_prompt = system_prompt.rstrip() + "\n\n" + creative_block
        user_prompt = (
            f"视频类型（category）: {category or 'unknown'}\n"
            f"Persona 剪辑偏好: {json.dumps(persona or {}, ensure_ascii=False)}\n\n"
            f"分镜列表（{len(scenes)} 个场景）:\n{scene_lines}\n\n"
            "输出 JSON：{\"base_shot_ms\": 数字, \"transition_weights\": {类型: 权重}, "
            "\"pip_scenes\": [序号], \"pacing_notes\": [\"中文说明\"]}"
        )
        try:
            result = await self.llm_or_fallback(lambda: self._llm.structured_output(
                system_prompt=system_prompt,
                user_prompt=user_prompt,
                output_schema={
                    "type": "object",
                    "properties": {
                        "base_shot_ms": {"type": "integer"},
                        "transition_weights": {"type": "object"},
                        "pip_scenes": {"type": "array", "items": {"type": "integer"}},
                        "pacing_notes": {"type": "array", "items": {"type": "string"}},
                    },
                    "required": [
                        "base_shot_ms", "transition_weights", "pip_scenes", "pacing_notes",
                    ],
                },
                pipeline_id=pipeline_id,
            ), fallback=None, retries=2)
        except Exception as e:
            logger.warning("EditAgent: LLM 剪辑档案决策失败（回退规则）: %s", e)
            return None

        profile = self._validate_llm_profile(result, scenes)
        if profile is None:
            try:
                preview = json.dumps(result, ensure_ascii=False)[:300]
            except Exception:
                preview = repr(result)[:300]
            logger.warning("EditAgent: LLM 剪辑档案非法（回退规则）: %s", preview)
            return None

        # 按 shot_params 边界钳制 base_shot_ms（LLM 越界值收敛到合法区间）。
        # A-05：边界可能来自类型 strict 规则（已由 resolve_shot_params 收口），
        # 收敛逻辑抽成纯函数以便单测（type_spec_runtime.clamp_profile）。
        from clipwright.services.type_spec_runtime import clamp_profile

        shot_params = (persona or {}).get("shot_params") or {}
        profile = clamp_profile(
            profile,
            lo=shot_params.get("min_shot_ms"),
            hi=shot_params.get("max_shot_ms"),
        )

        logger.info("EditAgent: LLM 剪辑档案生效: %s", json.dumps(profile, ensure_ascii=False))
        return profile

    @staticmethod
    def _validate_llm_profile(
        result: Any, scenes: list[dict[str, Any]]
    ) -> dict[str, Any] | None:
        """校验并规范化 LLM 剪辑档案；任何字段非法 → None（整体回退现有规则）。

        只读取已知字段并做类型/范围校验，其余字段一律忽略（LLM 输出仅作数据，
        prompt injection 防护：输出内容永不作为指令执行）。
        """
        if not isinstance(result, dict):
            return None
        base_shot_ms = result.get("base_shot_ms")
        if (
            not isinstance(base_shot_ms, (int, float))
            or isinstance(base_shot_ms, bool)
            or base_shot_ms <= 0
        ):
            return None
        tw = result.get("transition_weights")
        if not isinstance(tw, dict) or not tw:
            return None
        norm_tw: dict[str, float] = {}
        for k, v in tw.items():
            if (
                isinstance(k, str) and k
                and isinstance(v, (int, float)) and not isinstance(v, bool) and v > 0
            ):
                norm_tw[k] = float(v)
        if not norm_tw:
            return None
        pip_raw = result.get("pip_scenes")
        if not isinstance(pip_raw, list):
            return None
        pip_scenes = sorted(
            {
                p for p in pip_raw
                if isinstance(p, int) and not isinstance(p, bool) and 0 <= p < len(scenes)
            }
        )
        notes_raw = result.get("pacing_notes")
        if not isinstance(notes_raw, list):
            return None
        pacing_notes = [n.strip() for n in notes_raw if isinstance(n, str) and n.strip()]
        return {
            "base_shot_ms": int(base_shot_ms),
            "transition_weights": norm_tw,
            "pip_scenes": pip_scenes,
            "pacing_notes": pacing_notes[:10],
        }

    async def _prefetch_first_trims(
        self, scenes: list[dict[str, Any]], candidate_clips: list[dict[str, Any]],
        *, duration_scale: float, base_shot_sec: float,
        decisions_by_scene: dict[int, list[Any]] | None = None,
    ) -> dict[Any, dict[str, Any]]:
        """两阶段 EDL 的第一阶段：从统一 ``CutDecision`` 规划批量裁剪。

        返回映射同时以 ``decision_id`` 和 ``(scene_index, unit_index)`` 为键，
        供第二阶段精确命中，绝不重排或丢失非零源入点。
        """
        from clipwright.services.edit_planner import _candidate_rank_key
        from clipwright.utils.timebase import ticks_to_seconds

        items: list[dict[str, Any]] = []
        keys: list[tuple[str, float, float]] = []
        locations: list[tuple[int, int, str]] = []

        if decisions_by_scene:
            for i, decs in decisions_by_scene.items():
                for u_idx, dec in enumerate(decs or []):
                    if dec.is_image or not dec.source_path:
                        continue
                    start = round(ticks_to_seconds(dec.source_in_ticks), 6)
                    seg = round(ticks_to_seconds(max(0, dec.source_out_ticks - dec.source_in_ticks)), 3)
                    if seg <= 0.1:
                        continue
                    if not _trim_cache_get(dec.source_path, start, seg):
                        items.append({
                            "decision_id": dec.decision_id,
                            "input_path": dec.source_path,
                            "start_sec": start,
                            "duration_sec": seg,
                        })
                        keys.append((dec.source_path, start, seg))
                        locations.append((i, u_idx, dec.decision_id))
        else:
            for i, scene in enumerate(scenes):
                lookup_indices = [
                    int(x) for x in (scene.get("origin_scene_indices") or [int(scene.get("_orig_index", i))])
                ]
                scene_duration = float(scene.get("duration_sec", base_shot_sec) * duration_scale)
                if scene_duration <= 1.0:
                    continue
                scene_candidates = [
                    c for c in candidate_clips if c.get("scene_index") in lookup_indices
                ]
                assets: list[dict[str, Any]] = []
                for c in scene_candidates:
                    assets.extend(sorted(c.get("suggested_assets", []), key=_candidate_rank_key))
                assets = [a for a in _prefer_material_refs(scene, assets)
                          if (a.get("local_path") or a.get("url"))]
                if not assets:
                    continue
                max_units = max(4, int(math.ceil(scene_duration / 0.5)) + 2)
                remaining = scene_duration
                units = 0
                clip_index = 0
                source_use_count: dict[str, float] = {}
                while (remaining > 1.0 and units < max_units):
                    asset = assets[clip_index % len(assets)]
                    clip_index += 1
                    source = str(asset.get("local_path") or asset.get("url") or "")
                    if not source:
                        units += 1
                        continue
                    if _is_image_source(asset, source):
                        ad = float(asset.get("duration_sec") or remaining)
                        seg = min(remaining, ad) if ad > 0 else remaining
                        remaining = max(0.0, remaining - max(seg, 0.5))
                        units += 1
                        continue
                    win_in = float(asset.get("source_in_sec") or 0.0)
                    win_out = float(asset.get("source_out_sec") or 0.0)
                    ad = (win_out - win_in) if win_out > win_in else float(asset.get("duration_sec") or remaining)
                    seg = min(remaining, ad) if ad > 0 else remaining
                    if seg <= 0.5:
                        units += 1
                        continue
                    cycle = source_use_count.get(source, 0.0)
                    start = round(win_in + ((cycle * seg) % ad if ad > 0 else 0.0), 3)
                    source_use_count[source] = cycle + 1
                    if not _trim_cache_get(source, start, seg):
                        items.append({"input_path": source, "start_sec": start,
                                      "duration_sec": round(seg, 3)})
                        keys.append((source, start, round(seg, 3)))
                        locations.append((i, units, ""))
                    remaining -= seg
                    units += 1

        planned: dict[Any, dict[str, Any]] = {}
        for offset in range(0, len(items), 50):
            chunk = items[offset:offset + 50]
            chunk_keys = keys[offset:offset + 50]
            chunk_loc = locations[offset:offset + 50]
            try:
                result = await self.call_tool(
                    "video_trim_batch", items=chunk, concurrency=2,
                )
            except Exception as exc:  # noqa: BLE001 — 批量预取失败仍走逐项
                logger.debug("EditAgent: video_trim_batch 分块失败: %s", exc)
                continue
            if str(getattr(result, "status", "")) not in ("success", "ok"):
                continue
            out = getattr(result, "output", None) or {}
            # 优先按 decision_id 精确匹配；旧工具未回传 decision_id 时按序号对应
            rows_by_dec: dict[str, dict[str, Any]] = {}
            out_rows = out.get("items") or []
            for row in out_rows:
                if isinstance(row, dict) and row.get("decision_id"):
                    rows_by_dec[str(row["decision_id"])] = row
            for idx_in_chunk, (key, loc) in enumerate(zip(chunk_keys, chunk_loc)):
                dec_id = loc[2]
                row = rows_by_dec.get(dec_id) if dec_id and dec_id in rows_by_dec else (
                    out_rows[idx_in_chunk] if idx_in_chunk < len(out_rows) else None
                )
                if not isinstance(row, dict) or row.get("status") != "ok":
                    continue
                path = str(row.get("output_path") or "")
                if path:
                    _trim_cache_set(key[0], key[1], key[2], path)
                    rec = {
                        "path": path,
                        "source": key[0],
                        "start": key[1],
                        "duration": key[2],
                        "decision_id": dec_id,
                    }
                    planned[(loc[0], loc[1])] = rec
                    if dec_id:
                        planned[dec_id] = rec
        return planned

    async def _process_scene_units(
        self,
        i: int,
        scene: dict[str, Any],
        candidate_clips: list[dict[str, Any]],
        scene_duration: float,
        context: AgentContext,
        pip_scene_indices: set[int] | None = None,
        width: int = 1920,
        height: int = 1080,
        precomputed: dict[Any, Any] | None = None,
        scene_decisions: list[Any] | None = None,
        scene_allocation: dict[str, Any] | None = None,
    ) -> list[dict[str, Any]]:
        """并行场景处理：消费统一 ``CutDecision`` 与排好序的候选，不改共享轨道。"""
        from clipwright.services.edit_planner import _candidate_rank_key
        from clipwright.utils.timebase import seconds_to_ticks, ticks_to_seconds

        clip_index = 0
        scene_title = scene.get("title", f"场景{i+1}")
        lookup_indices = [
            int(x) for x in (scene.get("origin_scene_indices") or [int(scene.get("_orig_index", i))])
        ]
        lookup_index = lookup_indices[0]

        # 获取此场景的全部候选素材（按 Material 统一排名，不以原始 score 推翻综合名次）
        scene_candidates = [
            c for c in candidate_clips
            if c.get("scene_index") in lookup_indices
        ]
        sorted_assets = []
        extra_refs: list[str] = []
        for c in scene_candidates:
            suggested = c.get("suggested_assets", [])
            sorted_assets.extend(sorted(suggested, key=_candidate_rank_key))
            extra_refs.extend(str(r) for r in (c.get("material_refs") or []) if r)
        # S 轨落位结果优先（保留 _prefer_material_refs 接线契约）
        if extra_refs:
            scene = {**scene, "material_refs": list(dict.fromkeys(list(scene.get("material_refs") or []) + extra_refs))}
        sorted_assets = _prefer_material_refs(scene, sorted_assets)
        if scene_allocation and scene_allocation.get("asset") is not None:
            picked = scene_allocation["asset"]
            pkey = str(picked.get("window_id") or picked.get("shot_ref") or picked.get("asset_id") or "")
            sorted_assets = [picked] + [
                a for a in sorted_assets
                if str(a.get("window_id") or a.get("shot_ref") or a.get("asset_id") or "") != pkey
            ]

        scene_time = 0.0
        remaining = scene_duration
        failed_assets = set()
        scene_desc = scene.get("description", "")
        is_pip = _scene_is_pip(scene_desc, lookup_index, pip_scene_indices)
        units: list[dict[str, Any]] = []
        unit_index = 0

        max_units = max(4, int(math.ceil(max(scene_duration, 0.0) / 0.5)) + 2)
        source_use_count: dict[str, int] = {}

        while remaining > 1.0 and len(units) < max_units:
            seg_dur = remaining
            processed_path = ""
            active_decision = (
                scene_decisions[unit_index]
                if (scene_decisions and unit_index < len(scene_decisions))
                else None
            )

            asset = None
            source_path = ""
            if active_decision is not None and active_decision.source_path and active_decision.source_path not in failed_assets:
                source_path = active_decision.source_path
                asset = next(
                    (
                        a for a in sorted_assets
                        if (a.get("window_id") and a.get("window_id") == active_decision.actual_window_id)
                        or (a.get("local_path") or a.get("url") or "") == source_path
                    ),
                    {"asset_id": active_decision.asset_id, "local_path": source_path},
                )
            elif sorted_assets:
                for _ in range(len(sorted_assets) * 2):
                    candidate = sorted_assets[clip_index % len(sorted_assets)]
                    clip_index += 1
                    sp = candidate.get("local_path") or candidate.get("url", "")
                    if sp and sp not in failed_assets:
                        asset = candidate
                        source_path = sp
                        break
                    elif not sp:
                        failed_assets.add(sp or candidate.get("asset_id", ""))

            placeholder_note = None
            resolved_decision = active_decision
            if asset and source_path:
                if active_decision is not None and active_decision.source_path == source_path:
                    start_offset = round(ticks_to_seconds(active_decision.source_in_ticks), 6)
                    seg_dur = round(
                        min(
                            remaining,
                            max(0.1, ticks_to_seconds(active_decision.timeline_out_ticks - active_decision.timeline_in_ticks)),
                        ),
                        6,
                    )
                else:
                    win_in = float(asset.get("source_in_sec") or 0.0)
                    win_out = float(asset.get("source_out_sec") or 0.0)
                    ad = (win_out - win_in) if win_out > win_in else float(asset.get("duration_sec") or seg_dur)
                    if ad and ad < seg_dur:
                        seg_dur = ad
                    start_offset = win_in
                    if ad and ad > 0:
                        cycle = source_use_count.get(source_path, 0)
                        if cycle > 0:
                            start_offset = round(win_in + ((cycle * seg_dur) % ad), 3)
                        source_use_count[source_path] = cycle + 1

                dec_id = active_decision.decision_id if active_decision is not None else ""
                planned = (
                    (precomputed or {}).get(dec_id)
                    if dec_id and dec_id in (precomputed or {})
                    else (precomputed or {}).get((i, unit_index))
                )
                planned_path = ""
                if (
                    isinstance(planned, dict)
                    and planned.get("source") == source_path
                    and abs(float(planned.get("start", -1)) - start_offset) < 0.06
                    and abs(float(planned.get("duration", -1)) - seg_dur) < 0.06
                ):
                    planned_path = str(planned.get("path") or "")
                cached = planned_path or _trim_cache_get(source_path, start_offset, seg_dur)
                _is_image = _is_image_source(asset, source_path)
                if cached:
                    processed_path = cached
                elif _is_image:
                    add_event(context.pipeline_id, "edit", "tool",
                              f"image_clip({source_path.split('/')[-1][:30]}, dur={seg_dur:.1f}s)")
                    try:
                        clip_result = await asyncio.wait_for(
                            self.call_tool(
                                "image_clip",
                                input_path=source_path,
                                duration_sec=seg_dur,
                                width=width,
                                height=height,
                                mode=str((asset or {}).get("image_mode") or "ken_burns"),
                            ),
                            timeout=_TRIM_TOOL_TIMEOUT_SEC,
                        )
                    except asyncio.TimeoutError:
                        logger.warning("EditAgent: image_clip 超时(>%ss) %s, 尝试下一个",
                                       _TRIM_TOOL_TIMEOUT_SEC, source_path.split('/')[-1][:30])
                        failed_assets.add(source_path)
                        continue
                    if clip_result.status == "success" and clip_result.output_path:
                        processed_path = clip_result.output_path
                        _trim_cache_set(source_path, start_offset, seg_dur, processed_path)
                    else:
                        logger.warning("EditAgent: 图片转片段失败 %s: %s",
                                       source_path.split('/')[-1][:30],
                                       str(clip_result.error or "")[:160])
                        failed_assets.add(source_path)
                        continue
                else:
                    add_event(context.pipeline_id, "edit", "tool",
                              f"video_trim({source_path.split('/')[-1][:30]}, start={start_offset:.1f}s, dur={seg_dur:.1f}s)")
                    try:
                        trim_result = await asyncio.wait_for(
                            self.call_tool(
                                "video_trim",
                                input_path=source_path,
                                start_sec=start_offset,
                                duration_sec=seg_dur,
                            ),
                            timeout=_TRIM_TOOL_TIMEOUT_SEC,
                        )
                    except asyncio.TimeoutError:
                        logger.warning("EditAgent: video_trim 超时(>%ss) %s, 尝试下一个",
                                       _TRIM_TOOL_TIMEOUT_SEC, source_path.split('/')[-1][:30])
                        failed_assets.add(source_path)
                        continue
                    if trim_result.status == "success" and trim_result.output_path:
                        processed_path = trim_result.output_path
                        _trim_cache_set(source_path, start_offset, seg_dur, processed_path)
                    else:
                        logger.warning("EditAgent: 素材不可用 %s, 尝试下一个",
                                       source_path.split('/')[-1][:30])
                        failed_assets.add(source_path)
                        continue

                # 精确区分直读原片与预裁产物：预裁文件从自身 0 点播，原片位置写溯源字段
                is_pretrimmed = bool(processed_path and processed_path != source_path)
                in_t = seconds_to_ticks(start_offset)
                out_t = in_t + seconds_to_ticks(seg_dur)
                if resolved_decision is not None:
                    resolved_decision = resolved_decision.model_copy(
                        update={
                            "source_path": source_path,
                            "asset_id": str(asset.get("asset_id") or resolved_decision.asset_id or ""),
                            "actual_window_id": str(asset.get("window_id") or resolved_decision.actual_window_id or ""),
                            "source_in_ticks": in_t,
                            "source_out_ticks": out_t,
                            "media_mode": "pretrimmed" if is_pretrimmed else "direct_source",
                            "pretrim_origin_ticks": in_t if is_pretrimmed else 0,
                            "trimmed_path": processed_path if is_pretrimmed else "",
                        }
                    )
            else:
                add_event(context.pipeline_id, "edit", "tool",
                          f"generate_text_video({scene_title}, dur={seg_dur:.1f}s)")
                try:
                    text_result = await asyncio.wait_for(
                        self.call_tool(
                            "text_placeholder",
                            text=scene_title,
                            duration_sec=seg_dur,
                            width=width,
                            height=height,
                        ),
                        timeout=_TRIM_TOOL_TIMEOUT_SEC,
                    )
                except asyncio.TimeoutError:
                    logger.warning("EditAgent: generate_text_video 超时(>%ss)", _TRIM_TOOL_TIMEOUT_SEC)
                    text_result = None
                if text_result is not None and text_result.status == "success" and text_result.output_path:
                    processed_path = text_result.output_path
                    placeholder_note = f"场景{i}: 文字占位 → {scene_title}"

            units.append({
                "seg_dur": seg_dur,
                "processed_path": processed_path,
                "asset": asset,
                "is_pip": is_pip,
                "placeholder_note": placeholder_note,
                "decision": resolved_decision,
            })

            scene_time += seg_dur
            remaining -= seg_dur
            unit_index += 1

        if remaining > 1.0 and len(units) >= max_units:
            # 触发单元上限——用一条文字占位补齐剩余，避免场景时长缺口
            add_event(context.pipeline_id, "edit", "warning",
                      f"场景{i}: 片段数达上限({max_units})，剩余 {remaining:.1f}s 文字占位补齐")
            try:
                text_result = await asyncio.wait_for(
                    self.call_tool(
                        "text_placeholder",
                        text=scene_title,
                        duration_sec=remaining,
                        width=width,
                        height=height,
                    ),
                    timeout=_TRIM_TOOL_TIMEOUT_SEC,
                )
                if text_result.status == "success" and text_result.output_path:
                    units.append({
                        "seg_dur": remaining,
                        "processed_path": text_result.output_path,
                        "asset": None,
                        "is_pip": is_pip,
                        "placeholder_note": f"场景{i}: 片段超限剩余文字占位",
                    })
            except Exception as e:
                logger.warning("EditAgent: 场景 %d 上限补齐失败: %s", i, e)

        return units

    # ── 画中画（PiP）：必须用与主画面不同的素材 ──────────────────

    @staticmethod
    def _scene_alts(
        candidate_clips: list[dict[str, Any]], scene_index: int,
    ) -> list[dict[str, Any]]:
        """该场景的全部候选素材（按 score 降序，已摊平 suggested_assets）。"""
        out: list[dict[str, Any]] = []
        for c in candidate_clips or []:
            if int(c.get("scene_index", -1)) != int(scene_index):
                continue
            for a in c.get("suggested_assets") or []:
                path = str(a.get("local_path") or a.get("url") or "")
                if path:
                    out.append(a)
        out.sort(key=lambda a: a.get("score", 0) if isinstance(a.get("score"), (int, float)) else 0,
                 reverse=True)
        return out

    def _pick_pip_alt_asset(
        self,
        candidate_clips: list[dict[str, Any]],
        scene_index: int,
        *,
        exclude: set[str],
    ) -> dict[str, Any] | None:
        """挑一段**与主画面不同**的素材做画中画；没有就返回 None（宁可不放）。

        E2E 2026-10-28：旧实现把主画面素材再放一遍，右下角是主画面的缩小复制品。
        """
        for a in self._scene_alts(candidate_clips, scene_index):
            path = str(a.get("local_path") or a.get("url") or "")
            if path and path not in exclude:
                return a
        return None

    async def _make_pip_clip(
        self,
        alt: dict[str, Any],
        track_id: str,
        start_sec: float,
        duration_sec: float,
        label: str,
        pipeline_id: str,
    ):
        """把备选素材裁成 PiP 片段（走 video_trim；失败返回 None，不硬塞）。"""
        source_path = str(alt.get("local_path") or alt.get("url") or "")
        if not source_path:
            return None
        dur = float(duration_sec or 0) or 0.0
        if dur <= 0:
            return None
        cached = _trim_cache_get(source_path, 0.0, dur)
        processed = cached or ""
        if not processed:
            try:
                trim = await asyncio.wait_for(
                    self.call_tool(
                        "video_trim", input_path=source_path, start_sec=0.0, duration_sec=dur,
                    ),
                    timeout=_TRIM_TOOL_TIMEOUT_SEC,
                )
            except Exception as exc:  # noqa: BLE001 — 裁剪失败即放弃本场画中画
                logger.warning("EditAgent: 画中画素材裁剪失败（跳过）: %s", exc)
                return None
            if getattr(trim, "status", "") != "success" or not getattr(trim, "output_path", ""):
                logger.warning("EditAgent: 画中画素材不可用（跳过）: %s", source_path[-40:])
                return None
            processed = trim.output_path
            _trim_cache_set(source_path, 0.0, dur, processed)
        if pipeline_id:
            add_event(pipeline_id, "edit", "tool",
                      f"pip_trim({source_path.split('/')[-1][:24]}, {dur:.1f}s)")
        clip = self._make_clip(
            kind=ClipKind.VIDEO, track_id=track_id, start_sec=start_sec,
            duration_sec=dur, asset=alt, clip_label=label, processed_path=processed,
        )
        return clip

    @staticmethod
    def _pip_rect_for(scene: dict[str, Any]) -> dict[str, float]:
        """画中画位置：场景配置优先（pip_rect / visual_description.pip_rect），否则右下 30%。"""
        raw = scene.get("pip_rect") if isinstance(scene, dict) else None
        if not isinstance(raw, dict):
            vd = (scene.get("visual_description") if isinstance(scene, dict) else None) or {}
            raw = vd.get("pip_rect") if isinstance(vd, dict) else None
        default = {"x": 0.65, "y": 0.55, "w": 0.3, "h": 0.3}
        if not isinstance(raw, dict):
            return default
        try:
            rect = {k: float(raw.get(k, default[k])) for k in ("x", "y", "w", "h")}
        except (TypeError, ValueError):
            return default
        # 边界钳制：宽高至少 10%，且不出画布
        rect["w"] = max(0.1, min(1.0, rect["w"]))
        rect["h"] = max(0.1, min(1.0, rect["h"]))
        rect["x"] = max(0.0, min(1.0 - rect["w"], rect["x"]))
        rect["y"] = max(0.0, min(1.0 - rect["h"], rect["y"]))
        return rect

    def _pick_best(
        self,
        candidates: list[dict[str, Any]],
    ) -> dict[str, Any] | None:
        """从候选素材中取最佳匹配。"""
        if not candidates:
            return None
        # 按 score 降序
        sorted_c = sorted(
            candidates,
            key=lambda c: c.get("score", 0) if isinstance(c.get("score"), (int, float)) else 0,
            reverse=True,
        )
        best = sorted_c[0]
        suggested = best.get("suggested_assets", [])
        if suggested:
            return max(suggested, key=lambda a: a.get("score", 0))
        return None

    async def _pick_usable_in_sec_via_grid(
        self,
        video_path: str,
        target_duration_sec: float,
        *,
        workspace_root: str = "",
        asset_id: str = "",
        min_long_sec: float = 15.0,
    ) -> tuple[float, dict[str, Any]]:
        """通过语义能力 `video_timeline_grid` 为较长未索引视频挑选避开黑场的起剪点。

        - 纯本地只读能力：不触发云端外发，工具不可用或视频短于 `min_long_sec` 时安全回退 `0.0`；
        - 寻找满足目标时长的首个连续非黑帧窗口起点，避免从黑屏/转场生硬切入。
        """
        vp = Path(str(video_path or ""))
        if not vp.is_file():
            return 0.0, {}
        if self.resolve_tool("video_timeline_grid") is None:
            return 0.0, {}
        # 遵循不变量 #18：若视频位于工作区内，传相对工作区路径以通过 ToolRegistry 路径校验
        tool_video_path = str(vp)
        if workspace_root:
            try:
                ws_root = Path(workspace_root).expanduser().resolve()
                tool_video_path = vp.resolve().relative_to(ws_root).as_posix()
            except ValueError:
                tool_video_path = str(vp)
        try:
            res = await asyncio.wait_for(
                self.call_tool(
                    "video_timeline_grid",
                    video_path=tool_video_path,
                    asset_id=asset_id,
                    cols=4,
                    rows=3,
                    target_frames=12,
                    max_pages=1,
                    cell_width=240,
                    workspace_root=workspace_root,
                ),
                timeout=30.0,
            )
        except Exception as exc:  # noqa: BLE001 — 网格辅助失败不阻断剪辑
            logger.debug("EditAgent: video_timeline_grid 选段失败（回退 0.0s）: %s", exc)
            return 0.0, {}

        if getattr(res, "status", "") not in ("success", "ok") or not isinstance(res.output, dict):
            return 0.0, {}

        out = res.output
        dur = float(out.get("duration_sec") or 0.0)
        cells = [c for c in (out.get("cells") or []) if isinstance(c, dict)]
        if dur < min_long_sec or not cells:
            return 0.0, {"manifest_path": out.get("manifest_path", ""), "skipped_short": dur < min_long_sec}

        need = max(0.5, float(target_duration_sec or 3.0))
        max_start = max(0.0, dur - need)
        chosen = 0.0
        for cell in cells:
            ts = float(cell.get("timestamp_sec") or 0.0)
            if ts > max_start:
                break
            if not cell.get("is_black_frame") and not cell.get("decode_error"):
                chosen = round(ts, 3)
                break

        return chosen, {
            "manifest_path": out.get("manifest_path", ""),
            "page_count": len(out.get("pages") or []),
            "interval_sec": out.get("interval_sec", 0.0),
            "cached": bool(out.get("cached", False)),
            "chosen_in_sec": chosen,
        }

    async def _attach_pv_preview(self, timeline: Timeline, context: Any) -> str:
        """用 PV 引擎给第一个「引擎化」字幕抽一张静帧，挂到 clip.metadata。

        - 只处理 ``metadata.pv`` 存在且未显式关闭的 caption/text clip；
        - 工具按**能力名**解析（``pv_timeline`` / ``pv_preview``），插件没装即跳过；
        - 全流程包在 try/except + 超时里：预览是锦上添花，不许把剪辑带塌。
        返回生成的 project.json 路径（没有则空串）。
        """
        pv_clips = [
            c for t in timeline.tracks for c in t.clips
            if str(getattr(c, "kind", "")) in ("caption", "text")
            and ((getattr(c, "metadata", None) or {}).get("pv") or {}).get("enabled", True)
            and bool(((getattr(c, "metadata", None) or {}).get("pv") or {}))
        ]
        if not pv_clips:
            return ""
        if self.resolve_tool("pv_timeline") is None:
            add_event(context.pipeline_id, "edit", "info", "pv_engine: skipped（未配置）")
            return ""

        try:
            tl = timeline.model_dump(mode="json") if hasattr(timeline, "model_dump") else dict(timeline)  # type: ignore[arg-type]
            made = await asyncio.wait_for(
                self.call_tool("pv_timeline", timeline=tl), timeout=60,
            )
            project_path = str(((made.output or {}) if made.status == "success" else {}).get("project_path") or "")
            if not project_path:
                add_event(context.pipeline_id, "edit", "info",
                          f"pv_engine: 项目转换失败（{str(made.error)[:60]}），跳过预览")
                return
            first = pv_clips[0]
            mid = float(first.start_sec) + min(0.5, max(0.05, float(first.duration_sec) / 2))
            still = await asyncio.wait_for(
                self.call_tool("pv_preview", times=[mid], shots=project_path), timeout=90,
            )
            files = (still.output or {}).get("still_files") or []
            if files:
                if first.metadata is None:
                    first.metadata = {}
                first.metadata["preview_still"] = files[0]
                add_event(context.pipeline_id, "edit", "tool",
                          f"pv_engine: 预览帧 {Path(files[0]).name} → clip={first.id[:8]}")
            else:
                add_event(context.pipeline_id, "edit", "info",
                          "pv_engine: 未产出静帧（多半缺 assets），已跳过")
        except asyncio.TimeoutError:
            add_event(context.pipeline_id, "edit", "info", "pv_engine: 预览超时，已跳过")
            return ""
        except Exception as exc:  # noqa: BLE001 — 预览失败不影响剪辑
            logger.warning("EditAgent: PV 预览失败（跳过）: %s", exc)
            add_event(context.pipeline_id, "edit", "info",
                      f"pv_engine: 预览异常（{str(exc)[:60]}），已跳过")
            return ""
        return project_path

    async def _match_clip_luma(self, timeline: Timeline, max_clips: int = 30) -> int:
        """轮 83：跨镜头亮度统一——把每个视频片段的 YAVG 校准到时间线均值。

        fx_brightness 是 0-2 乘数（render eq=brightness），比值钳制到
        [0.8, 1.25] 防过度校正；探测失败/无效片段跳过。返回校准片段数。
        """
        import asyncio as _aio
        import subprocess as _sub

        clips = [
            c for t in timeline.tracks
            if t.kind == ClipKind.VIDEO
            for c in t.clips
            if (c.asset_id or "") and Path(c.asset_id).exists()
        ][:max_clips]
        if len(clips) < 2:
            return 0
        sem = _aio.Semaphore(4)

        async def _yavg(path: str) -> float | None:
            async with sem:
                try:
                    r = await _aio.to_thread(
                        _sub.run,
                        ["ffmpeg", "-i", path,
                         "-vf", "signalstats,metadata=print:key=lavfi.signalstats.YAVG",
                         "-frames:v", "30", "-f", "null", "-"],
                        capture_output=True, text=True, timeout=60,
                    )
                    import re as _re
                    m = _re.search(r"YAVG=([\d.]+)", r.stderr or "")
                    return float(m.group(1)) if m else None
                except Exception:
                    return None

        yavgs = await _aio.gather(*[_yavg(c.asset_id) for c in clips])
        valid = [y for y in yavgs if y and y > 10]
        if len(valid) < 2:
            return 0
        target = sum(valid) / len(valid)
        patched = 0
        for clip, y in zip(clips, yavgs):
            if not y or y <= 10:
                continue
            ratio = target / y
            if 0.8 <= ratio <= 1.25 and abs(ratio - 1.0) > 0.02:
                clip.fx_brightness = round(max(0.8, min(1.25, ratio)), 3)
                patched += 1
        return patched

    def _make_clip(
        self,
        kind: ClipKind,
        track_id: str,
        start_sec: float,
        duration_sec: float,
        asset: dict[str, Any] | None,
        clip_label: str,
        processed_path: str = "",
        decision: Any = None,
    ) -> Clip:
        """构造一个 Clip，精确写入原片溯源与播放偏移（预裁为 0，直读原片为入点）。"""
        from clipwright.utils.timebase import ticks_to_seconds

        source_offset_sec = 0.0
        source_asset_id = None
        source_start_sec = None
        source_end_sec = None

        if decision is not None:
            source_asset_id = str(decision.asset_id or "") or None
            source_start_sec = round(ticks_to_seconds(decision.source_in_ticks), 6)
            source_end_sec = round(ticks_to_seconds(decision.source_out_ticks), 6)
            source_offset_sec = float(decision.playback_offset_sec())
        elif asset:
            source_asset_id = str(asset.get("asset_id") or "") or None
            if asset.get("source_in_sec") is not None:
                source_start_sec = float(asset["source_in_sec"])
            if asset.get("source_out_sec") is not None:
                source_end_sec = float(asset["source_out_sec"])
            if source_start_sec is not None and not processed_path:
                source_offset_sec = max(0.0, source_start_sec)

        clip = Clip(
            id=_uid("c"),
            kind=kind,
            asset_id=processed_path or (asset.get("asset_id", "") if asset else ""),
            track_id=track_id,
            start_sec=start_sec,
            duration_sec=duration_sec,
            source_offset_sec=source_offset_sec,
            source_asset_id=source_asset_id,
            source_start_sec=source_start_sec,
            source_end_sec=source_end_sec,
            enabled=True,
        )
        # 媒体路径存到 asset_id（给 Render 用），显示用自定义标签
        clip.metadata["label"] = clip_label
        if decision is not None:
            clip.metadata["decision_id"] = decision.decision_id
            clip.metadata["planned_ref"] = decision.planned_ref
            clip.metadata["actual_window_id"] = decision.actual_window_id
            clip.metadata["media_mode"] = decision.media_mode
            clip.metadata["rank"] = int(decision.rank)
            if decision.override_reason:
                clip.metadata["override_reason"] = decision.override_reason
            if decision.scene_ids:
                clip.metadata["origin_scene_ids"] = list(decision.scene_ids)
            if decision.phrase_ids:
                clip.metadata["phrase_ids"] = list(decision.phrase_ids)
            if decision.alternatives:
                clip.metadata["alternatives"] = list(decision.alternatives[:2])
        if asset:
            clip.metadata["source_title"] = asset.get("title", "")
            # 素材 URL/本地路径持久化到 metadata，供前端预览经 /api/asset/by-path 拉取真实媒体
            src_url = asset.get("url") or ""
            src_local = asset.get("local_path") or ""
            if src_url:
                clip.metadata["url"] = src_url
            if src_local:
                clip.metadata["local_path"] = src_local
            if asset.get("shot_ref"):
                clip.metadata["actual_shot_ref"] = str(asset["shot_ref"])
            if asset.get("verification"):
                clip.metadata["verification"] = str(asset["verification"])
            if asset.get("evidence"):
                clip.metadata["evidence"] = list(asset["evidence"])[:6]
            # 轮 82（版权链）：授权信息随 clip 落盘——成片署名/合规审计的数据源
            for k in ("license", "license_url", "author", "source_url"):
                v = asset.get(k) or ""
                if v:
                    clip.metadata[k] = v

        if kind in (ClipKind.VIDEO, ClipKind.IMAGE):
            clip.image_fit = ImageFit.COVER

        # 按类型设置标签颜色（与前端 TRACK_COLORS 一致）
        _KIND_COLORS = {
            ClipKind.VIDEO: "#4F8CFF",
            ClipKind.AUDIO: "#34D399",
            ClipKind.TEXT: "#FBBF24",
            ClipKind.IMAGE: "#A855F7",
            ClipKind.ANIMATION: "#FF6B6B",
        }
        clip.label_color = _KIND_COLORS.get(kind)

        return clip


def _uid(prefix: str) -> str:
    """生成短唯一 ID。"""
    return f"{prefix}_{uuid.uuid4().hex[:8]}"

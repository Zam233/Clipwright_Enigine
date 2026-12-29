"""音效 Agent（AudioAgent）— BGM 匹配与混音。

输入：带动画的时间线 + Persona 音频参数
输出：混音后的时间线（含 BGM 参考 + 音量包络）
"""

from __future__ import annotations

import json
import re
import uuid
from pathlib import Path
from typing import Any

from clipwright.agents.base import BaseAgent, uid as _uid
from clipwright.config import logger, settings
from clipwright.material.registry import MaterialRegistry
from clipwright.schema.agent import (
    AgentContext,
    AgentDecision,
    AudioInput,
    AudioOutput,
)
from clipwright.schema.timeline import Clip, ClipKind, Timeline, Track
from clipwright.services.llm import LLMService
from clipwright.tool.registry import ToolRegistry
# PRD W4.4：BGM 匹配提示已搬到 clipwright/prompts.py（文案逐字一致）
from clipwright.prompts import build_bgm_match_system  # noqa: E402
from clipwright.plugins.prompt_overrides import safe_builder


async def _search_bgm_from_library(bgm_slots: dict, top_k: int = 3,
                                   extra_query: str = "") -> list[dict]:
    """从素材库检索 BGM 音频（A1）。

    先以 "music" 通用词检索，再按 bgm_slots 槽位风格词补充搜索；
    仅保留 MaterialType.AUDIO 结果，按分数降序去重。
    素材库为空 / 无音频结果 / 任何异常一律返回 []，
    由调用方回退原有 bgm_slots 规则（行为零改动）。
    """
    try:
        from clipwright.schema.material import MaterialType

        if not MaterialRegistry.list():
            return []
        queries = ["music"]
        if extra_query.strip():
            queries.append(extra_query.strip()[:60])
        for v in bgm_slots.values():
            for item in (v if isinstance(v, list) else [v]):
                if isinstance(item, str) and item.strip():
                    queries.append(item.strip())
        seen: dict[str, dict] = {}
        for q in queries[:5]:
            results = await MaterialRegistry.search(q, top_k_per_source=top_k)
            for r in results:
                asset = r.asset
                if getattr(asset, "type", None) == MaterialType.AUDIO:
                    key = (
                        getattr(asset, "id", None)
                        or getattr(asset, "url", None)
                        or getattr(asset, "title", "")
                    )
                    if key and key not in seen:
                        seen[key] = {"asset": asset, "score": r.score}
        return sorted(seen.values(), key=lambda x: x["score"], reverse=True)[:top_k]
    except Exception:
        return []


def apply_sound_intents_to_timeline(
    timeline: Timeline,
    sound_intents: list[dict[str, Any]],
    *,
    notes: list[str] | None = None,
) -> dict[str, int]:
    """将 EditAgent 提交的 ``sound_intents`` 落实到时间线音画轨（M3-04 / EDT-03 / EDT-04）。

    - 补画面/画中画 ``mute_embedded=True`` 时将对应视频片段内嵌音量置 0，杜绝双份原声；
    - 带签名 ``offset_ticks`` 的 J/L-cut 精确偏移对应非 BGM 音轨片段并写入 ``planned_offset_sec``；
    - 对同源重叠的非 BGM 原声片段去重（仅保留第一份）。
    """
    from clipwright.utils.timebase import ticks_to_seconds

    stats = {"muted_video": 0, "jl_applied": 0, "deduped_voice": 0}
    if timeline is None or not getattr(timeline, "tracks", None):
        return stats

    intents_by_dec = {
        str(s.get("decision_id") or ""): s
        for s in (sound_intents or [])
        if isinstance(s, dict) and s.get("decision_id")
    }
    if intents_by_dec:
        video_by_dec: dict[str, Clip] = {}
        for tr in timeline.tracks:
            if str(tr.kind) == str(ClipKind.VIDEO) or tr.kind == ClipKind.VIDEO:
                for c in tr.clips:
                    did = str((c.metadata or {}).get("decision_id") or "")
                    if did:
                        video_by_dec[did] = c

        audio_clips: list[Clip] = []
        for tr in timeline.tracks:
            if str(tr.kind) == str(ClipKind.AUDIO) or tr.kind == ClipKind.AUDIO:
                for c in tr.clips:
                    if not (c.metadata or {}).get("bgm"):
                        audio_clips.append(c)

        for did, intent in intents_by_dec.items():
            vclip = video_by_dec.get(did)
            if vclip is not None and intent.get("mute_embedded"):
                vclip.volume = 0.0
                vclip.metadata = dict(vclip.metadata or {})
                vclip.metadata["muted_for_primary_voice"] = True
                stats["muted_video"] += 1

            offset_ticks = int(intent.get("offset_ticks") or 0)
            if offset_ticks != 0:
                off_sec = round(ticks_to_seconds(offset_ticks), 6)
                edge = str(intent.get("anchor_edge") or "in")
                target_start = vclip.start_sec if vclip is not None else round(
                    ticks_to_seconds(int(intent.get("timeline_in_ticks") or 0)), 6
                )
                # 定位与该视频段起止最接近的非 BGM 音轨片段
                acl = min(
                    audio_clips,
                    key=lambda a: abs(float(a.start_sec) - float(target_start)),
                    default=None,
                )
                if acl is not None and abs(float(acl.start_sec) - float(target_start)) <= max(1.0, float(acl.duration_sec)):
                    if edge == "in" and off_sec < 0:
                        # J-cut：声音提前进入（起点前移、时长增加、源偏移相应前移）
                        shift = min(abs(off_sec), float(acl.start_sec))
                        acl.start_sec = round(max(0.0, float(acl.start_sec) - shift), 6)
                        acl.duration_sec = round(float(acl.duration_sec) + shift, 6)
                        acl.source_offset_sec = round(max(0.0, float(acl.source_offset_sec) - shift), 6)
                    elif edge == "out" and off_sec > 0:
                        # L-cut：声音延后退出（时长延长）
                        acl.duration_sec = round(float(acl.duration_sec) + off_sec, 6)
                    acl.metadata = dict(acl.metadata or {})
                    acl.metadata["j_l_cut"] = str(intent.get("transition") or ("j_cut" if off_sec < 0 else "l_cut"))
                    acl.metadata["planned_offset_sec"] = off_sec
                    acl.metadata["sound_intent_decision_id"] = did
                    stats["jl_applied"] += 1

    # 同源原声去重：同一 source_asset_id + 近似相同源起止且时间轴重叠的非 BGM 音轨片段仅留第一条
    seen_voice: list[tuple[str, float, float, float, float]] = []
    for tr in timeline.tracks:
        if not (str(tr.kind) == str(ClipKind.AUDIO) or tr.kind == ClipKind.AUDIO):
            continue
        kept: list[Clip] = []
        for c in tr.clips:
            meta = c.metadata or {}
            if meta.get("bgm") or not (c.source_asset_id or c.asset_id):
                kept.append(c)
                continue
            src_id = str(c.source_asset_id or c.asset_id)
            s0 = float(c.source_start_sec if c.source_start_sec is not None else c.source_offset_sec)
            s1 = float(c.source_end_sec if c.source_end_sec is not None else (s0 + c.duration_sec))
            t0 = float(c.start_sec)
            t1 = t0 + float(c.duration_sec)
            is_dup = any(
                prev_src == src_id
                and abs(prev_s0 - s0) < 0.08
                and abs(prev_s1 - s1) < 0.08
                and min(t1, prev_t1) > max(t0, prev_t0) + 0.05
                for prev_src, prev_s0, prev_s1, prev_t0, prev_t1 in seen_voice
            )
            if is_dup:
                stats["deduped_voice"] += 1
                continue
            seen_voice.append((src_id, s0, s1, t0, t1))
            kept.append(c)
        tr.clips = kept

    if notes is not None and any(stats.values()):
        notes.append(
            f"声画意图已落实：静音补画面 {stats['muted_video']} 段 / J-L 切 {stats['jl_applied']} 处 / 去重原声 {stats['deduped_voice']} 条"
        )
    return stats


def _audio_gate_problems(timeline: Any, *, expect_voice: bool = False) -> list[str]:
    """B18：音频交付前固定清单自检（只读，不改时间线）。"""
    problems: list[str] = []
    if timeline is None:
        return ["没有时间线"]
    tracks = list(getattr(timeline, "tracks", None) or [])
    if not tracks:
        return ["时间线没有任何轨道"]
    total = float(getattr(timeline, "total_duration_sec", 0) or 0)
    if total <= 0:
        problems.append("时间线总时长为 0")
    voice_clips = []
    caption_clips = []
    for tr in tracks:
        for c in (getattr(tr, "clips", None) or []):
            kind = str(getattr(tr, "kind", ""))
            if kind == "audio" and not (getattr(c, "metadata", {}) or {}).get("bgm"):
                voice_clips.append(c)
            elif kind == "caption":
                caption_clips.append(c)
    if expect_voice and not voice_clips:
        problems.append("口播模式但没有任何配音/旁白音频片段")
    if total > 0:
        over = [c for c in caption_clips
                if float(getattr(c, "start_sec", 0) or 0)
                + float(getattr(c, "duration_sec", 0) or 0) > total + 0.5]
        if over:
            problems.append(f"{len(over)} 条字幕越过时间线结尾")
    caption_clips.sort(key=lambda c: float(getattr(c, "start_sec", 0) or 0))
    overlap = 0
    prev_end = 0.0
    for c in caption_clips:
        start = float(getattr(c, "start_sec", 0) or 0)
        if start < prev_end - 0.05:
            overlap += 1
        prev_end = max(prev_end, start + float(getattr(c, "duration_sec", 0) or 0))
    if overlap:
        problems.append(f"{overlap} 条字幕与上一条重叠")
    if voice_clips:
        voice_end = max(float(getattr(c, "start_sec", 0) or 0)
                        + float(getattr(c, "duration_sec", 0) or 0) for c in voice_clips)
        if total > 0 and abs(voice_end - total) > 2.0:
            problems.append(f"配音结束 {voice_end:.1f}s 与时间线 {total:.1f}s 差超过 2s")
    return problems


_WORD_TOKEN_RE = re.compile(r"[A-Za-z0-9]+(?:['’-][A-Za-z0-9]+)*|[\u4e00-\u9fff]")


def build_word_timestamps(text: str, start_sec: float, end_sec: float) -> list[dict[str, Any]]:
    """确定性词级时间戳（CJK 按字、英文按词），无外部依赖。"""
    raw = str(text or "").strip()
    if not raw:
        return []
    tokens = _WORD_TOKEN_RE.findall(raw)
    if not tokens:
        tokens = [raw]
    start = float(start_sec or 0.0)
    end = max(start, float(end_sec or start))
    span = end - start
    weights = [max(1, len(tok)) for tok in tokens]
    total = sum(weights) or 1
    cursor = start
    out: list[dict[str, Any]] = []
    for idx, (tok, weight) in enumerate(zip(tokens, weights)):
        if idx == len(tokens) - 1:
            t_end = end
        else:
            t_end = cursor + span * weight / total
        out.append({
            "text": tok,
            "start": round(cursor, 3),
            "end": round(t_end, 3),
        })
        cursor = t_end
    return out


def _segment_words(segment: dict, start: float, end: float) -> tuple[list[dict], str]:
    """Keep measured timeline word positions and label estimates as such."""
    words = []
    for word in segment.get("words") or []:
        if not isinstance(word, dict):
            continue
        text = str(word.get("text") or word.get("word") or "").strip()
        try:
            at = float(word.get("start", word.get("t")))
            stop = float(word.get("end", at))
        except (TypeError, ValueError):
            continue
        if text and start <= at <= end and stop >= at:
            words.append({"text": text, "start": round(at, 3), "end": round(min(stop, end), 3)})
    if not words:
        return build_word_timestamps(str(segment.get("text") or ""), start, end), "estimated"
    words.sort(key=lambda item: item["start"])
    for index, word in enumerate(words):
        if word["end"] == word["start"]:
            word["end"] = words[index + 1]["start"] if index + 1 < len(words) else end
    return words, "measured"


class AudioAgent(BaseAgent[AudioInput, AudioOutput]):
    """音效 Agent：BGM 匹配、混音编排。"""

    agent_name = "audio_agent"

    def __init__(self) -> None:
        super().__init__()
        self._llm = LLMService()

    @staticmethod
    def _kind_value(kind: Any) -> str:
        return str(getattr(kind, "value", kind) or "")

    @staticmethod
    def _scene_text(scene: dict[str, Any]) -> str:
        if not isinstance(scene, dict):
            return ""
        for key in ("voiceover_script", "narration", "voiceover", "text", "description", "title"):
            val = str(scene.get(key) or "").strip()
            if val:
                return val
        return ""

    @staticmethod
    def _probe_audio_duration(audio_path: str) -> float:
        if not audio_path or not Path(audio_path).exists():
            return 0.0
        try:
            import subprocess as _sub

            _pr = _sub.run(
                ["ffprobe", "-v", "error", "-show_entries", "format=duration",
                 "-of", "json", audio_path],
                capture_output=True, text=True, timeout=15,
            )
            return float((json.loads(_pr.stdout or "{}").get("format", {}) or {})
                         .get("duration", 0) or 0)
        except Exception:  # noqa: BLE001 — 探测失败按未提供时长处理
            return 0.0

    def _build_script_first_timeline(
        self,
        input_data: AudioInput,
        context: AgentContext,
        notes: list[str],
    ) -> Timeline:
        """仅凭 `script_skeleton` 先行构造 `audio_timeline` + 词级字幕（离线确定性）。"""
        extra = dict(getattr(context, "extra_params", {}) or {})
        skeleton = dict(getattr(input_data, "script_skeleton", {}) or {})
        plan = (
            input_data.production_plan
            if isinstance(input_data.production_plan, dict)
            else (extra.get("production_plan") if isinstance(extra.get("production_plan"), dict) else {})
        )
        scenes = skeleton.get("scenes") if isinstance(skeleton.get("scenes"), list) else []
        if not scenes and isinstance(plan, dict):
            scenes = plan.get("raw_scenes") or plan.get("scenes") or []
        if not scenes:
            fallback_text = str(
                skeleton.get("voiceover") or skeleton.get("script")
                or extra.get("script_text") or skeleton.get("topic") or extra.get("topic") or ""
            ).strip()
            if fallback_text:
                scenes = [{"title": str(skeleton.get("title") or "口播"), "voiceover_script": fallback_text}]
        scenes = [s for s in scenes if isinstance(s, dict)]

        orientation = str(extra.get("orientation") or "landscape").lower()
        width, height = (1080, 1920) if orientation == "portrait" else (1920, 1080)
        try:
            width = int(extra.get("width") or width)
            height = int(extra.get("height") or height)
        except (TypeError, ValueError):
            pass
        try:
            fps = float(extra.get("fps") or 30.0) or 30.0
        except (TypeError, ValueError):
            fps = 30.0

        items: list[dict[str, Any]] = []
        for idx, scene in enumerate(scenes):
            text = self._scene_text(scene) or str(scene.get("title") or "").strip()
            try:
                dur = float(scene.get("duration_sec") or 0.0 or 0.0)
            except (TypeError, ValueError):
                dur = 0.0
            if dur <= 0:
                units = len(re.findall(r"[\u4e00-\u9fff]|[A-Za-z0-9]+", text))
                dur = max(1.0, min(30.0, round(units / 4.0, 2) if units >= 4 else 2.0))
            items.append({"index": idx, "scene": scene, "text": text, "duration": dur})

        audio_config = input_data.audio_config or {}
        voice_id = str(
            audio_config.get("voice_id") or extra.get("voice_id") or ""
        ).strip()
        audio_path = str(extra.get("audio_path") or "").strip()
        try:
            audio_dur_extra = float(extra.get("audio_duration_sec") or 0.0 or 0.0)
        except (TypeError, ValueError):
            audio_dur_extra = 0.0
        if audio_path:
            probed = self._probe_audio_duration(audio_path)
            if probed > 0:
                audio_dur_extra = probed

        total_scene_dur = sum(float(it["duration"]) for it in items)
        has_dub = bool(audio_path and audio_dur_extra > 0)
        if audio_dur_extra > 0:
            total_dur = audio_dur_extra
            if total_scene_dur > 0:
                scale = total_dur / total_scene_dur
                for it in items:
                    it["duration"] = round(max(0.2, float(it["duration"]) * scale), 3)
            elif items:
                items[0]["duration"] = total_dur
        else:
            total_dur = total_scene_dur

        audio_track = Track(id="t_audio", name="配音轨", kind=ClipKind.AUDIO, index=0)
        caption_track = Track(id="t_caption", name="字幕轨", kind=ClipKind.CAPTION, index=1)
        timeline = Timeline(
            id=_uid("tl_audio"),
            width=width,
            height=height,
            fps=fps,
            tracks=[audio_track, caption_track],
            metadata={
                "mode": "audio_first",
                "audio_first": True,
                "dubbing": has_dub,
                "voice_id": voice_id,
            },
        )

        cursor = 0.0
        all_words: list[dict[str, Any]] = []
        for idx, it in enumerate(items):
            start = cursor
            dur = float(it["duration"])
            if idx == len(items) - 1 and total_dur > 0:
                end = total_dur
                dur = max(0.05, end - start)
            else:
                end = start + dur
            text = str(it["text"] or "")
            words = build_word_timestamps(text, start, end)
            all_words.extend(words)
            if not has_dub:
                audio_track.clips.append(Clip(
                    id=f"narr_audio_first_{idx}",
                    kind=ClipKind.AUDIO,
                    asset_id="",
                    track_id=audio_track.id,
                    start_sec=round(start, 3),
                    duration_sec=round(max(0.05, dur), 3),
                    volume=1.0,
                    eq_preset="voice",
                    text=text[:200],
                    metadata={
                        "narration": True,
                        "dubbing": False,
                        "source": "audio_first",
                        "text": text,
                        "voice_id": voice_id,
                        "words": words,
                        "denoise": bool(audio_config.get("denoise", True)),
                    },
                ))
            caption_track.clips.append(Clip(
                id=f"cc_audio_first_{idx}",
                kind=ClipKind.CAPTION,
                asset_id="",
                track_id=caption_track.id,
                start_sec=round(start, 3),
                duration_sec=round(max(0.05, dur), 3),
                text=text[:200],
                font="sans-serif",
                font_size=36,
                font_color="#ffffff",
                stroke_width=2.0,
                stroke_color="#000000",
                metadata={
                    "category": "caption",
                    "position": "bottom",
                    "renderer": "ass",
                    "source": "audio_first",
                    "words": words,
                    "words_timebase": "timeline",
                    "word_timing_source": "estimated",
                    "dubbing": has_dub,
                    "voice_id": voice_id,
                },
            ))
            cursor = end
        if has_dub:
            # 上传配音文件单段铺满全时长，同时保留词级时间戳与 dubbing 信息。
            audio_track.clips.insert(0, Clip(
                id="dub_audio_first",
                kind=ClipKind.AUDIO,
                asset_id=audio_path,
                track_id=audio_track.id,
                start_sec=0.0,
                duration_sec=round(max(0.05, total_dur), 3),
                volume=1.0,
                eq_preset="voice",
                text=" ".join(str(it["text"]) for it in items)[:400],
                metadata={
                    "dubbing": True,
                    "narration": True,
                    "source": "upload",
                    "voice_id": voice_id,
                    "words": all_words,
                    "denoise": bool(audio_config.get("denoise", True)),
                },
            ))
        timeline.duration_sec = round(max(0.0, total_dur), 3)
        notes.append(
            f"audio-first：已产出音频时间线（{len(audio_track.clips)} 段配音 / "
            f"{len(caption_track.clips)} 条词级字幕 / {timeline.duration_sec:.1f}s"
            + ("，含上传配音 dubbing" if has_dub else "，离线结构无真实 TTS") + "）"
        )
        return timeline

    @staticmethod
    def _extract_captions(timeline: Timeline | None) -> list[dict[str, Any]]:
        if timeline is None:
            return []
        dubbing_any = False
        voice_id = ""
        for track in timeline.tracks:
            if AudioAgent._kind_value(track.kind) != "audio":
                continue
            for clip in track.clips:
                meta = getattr(clip, "metadata", {}) or {}
                if meta.get("dubbing"):
                    dubbing_any = True
                if not voice_id and meta.get("voice_id"):
                    voice_id = str(meta.get("voice_id"))
        out: list[dict[str, Any]] = []
        for track in timeline.tracks:
            if AudioAgent._kind_value(track.kind) not in ("caption", "text"):
                continue
            for clip in track.clips:
                meta = getattr(clip, "metadata", {}) or {}
                clip_kind = AudioAgent._kind_value(getattr(clip, "kind", ""))
                if AudioAgent._kind_value(track.kind) == "text" and clip_kind != "caption" and meta.get("category") != "caption":
                    continue
                text = str(getattr(clip, "text", "") or meta.get("text") or "").strip()
                if not text:
                    continue
                start = float(getattr(clip, "start_sec", 0.0) or 0.0)
                dur = float(getattr(clip, "duration_sec", 0.0) or 0.0)
                words = meta.get("words") or meta.get("word_timestamps") or []
                word_timing_source = meta.get("word_timing_source", "unspecified")
                if not isinstance(words, list) or not words:
                    words = build_word_timestamps(text, start, start + dur)
                    word_timing_source = "estimated"
                out.append({
                    "id": str(getattr(clip, "id", "") or ""),
                    "text": text,
                    "start_sec": round(start, 3),
                    "end_sec": round(start + dur, 3),
                    "duration_sec": round(dur, 3),
                    "words": [dict(w) for w in words if isinstance(w, dict)],
                    "words_timebase": meta.get("words_timebase", "timeline"),
                    "word_timing_source": word_timing_source,
                    "dubbing": bool(meta.get("dubbing") or dubbing_any),
                    "voice_id": str(meta.get("voice_id") or voice_id),
                })
        out.sort(key=lambda item: item["start_sec"])
        return out

    async def execute(
        self, input_data: AudioInput, context: AgentContext
    ) -> AudioOutput:
        notes: list[str] = []
        try:
            timeline = input_data.timeline
            script_first = timeline is None
            if script_first:
                _skeleton = getattr(input_data, "script_skeleton", {}) or {}
                _extra = getattr(context, "extra_params", {}) or {}
                if not _skeleton and not _extra.get("production_plan") and not _extra.get("script_text"):
                    return AudioOutput(
                        decision=AgentDecision.PASS,
                        timeline=None,
                        audio_timeline=None,
                        captions=[],
                    )
                timeline = self._build_script_first_timeline(input_data, context, notes)
            audio_config = input_data.audio_config or {}
            # 轮 95：语音去噪开关（默认开；audio_config.denoise=false 关闭）
            _denoise_on = bool(audio_config.get("denoise", True))
            if timeline is None:
                return AudioOutput(decision=AgentDecision.PASS, timeline=timeline)

            # Persona 目标响度 → 时间线元数据（渲染端 loudnorm 消费）。
            # 注意放在 timeline None 守卫之后（轮64审计 D14：写元数据曾先于守卫）
            _loud = audio_config.get("target_loudness_lufs")
            if _loud is not None:
                try:
                    timeline.metadata["target_loudness_lufs"] = float(_loud)
                except (TypeError, ValueError):
                    pass

            # 1. 解析 Persona 音频配置
            bgm_slots = audio_config.get("bgm_slots", {})
            voice_model = audio_config.get("voice", "")
            bpm_mode = bool(audio_config.get("bpm_detect", False))

            # 1b. 简报 BGM 需求 → 记录到 BGM 建议（供后续 BGM 检索/混音参考）
            brief_bgm = ""
            try:
                brief = input_data.creative_brief or {}
                bgm_req = brief.get("bgm_requirement")
                if isinstance(bgm_req, dict):
                    bgm_req = " ".join(str(v) for v in bgm_req.values() if v)
                if bgm_req:
                    brief_bgm = str(bgm_req)[:300]
                    notes.append(f"简报 BGM 需求: {brief_bgm}")
            except Exception:
                pass

            # 2. 确保有音频轨
            audio_track = None
            for t in timeline.tracks:
                if t.kind == ClipKind.AUDIO:
                    audio_track = t
                    break

            if audio_track is None:
                audio_track = Track(
                    id="a_agent",
                    name="音效 Agent",
                    kind=ClipKind.AUDIO,
                    index=len(timeline.tracks),
                )
                timeline.tracks.append(audio_track)

            # 2b. 若用户上传了配音文件（audio_path），将其作为音频 clip 铺满整个配音时长，
            #     使时间轴总长锚定到配音实际长度（而非脚本估算值）。
            audio_path = context.extra_params.get("audio_path", "")
            audio_duration = float(context.extra_params.get("audio_duration_sec", 0) or 0)
            if audio_path and Path(audio_path).exists():
                # ffprobe 实测配音时长（旧实现用需求阶段估算值 → 画面/配音错位）
                try:
                    import subprocess as _sub
                    _pr = _sub.run(
                        ["ffprobe", "-v", "error", "-show_entries", "format=duration",
                         "-of", "json", audio_path],
                        capture_output=True, text=True, timeout=15)
                    _real = float((json.loads(_pr.stdout or "{}").get("format", {}) or {})
                                  .get("duration", 0) or 0)
                except Exception:
                    _real = 0.0
                if _real > 0:
                    if abs(_real - audio_duration) > 1.0:
                        notes.append(f"配音实测时长 {_real:.1f}s（估算 {audio_duration:.1f}s，已校正）")
                    audio_duration = _real
            if audio_path and audio_duration > 0:
                has_dub = any(
                    c.asset_id == audio_path and c.metadata.get("dubbing") for c in audio_track.clips
                )
                if not has_dub:
                    dub_clip = Clip(
                        id=f"dub_{uuid.uuid4().hex[:8]}",
                        kind=ClipKind.AUDIO,
                        asset_id=audio_path,
                        track_id=audio_track.id,
                        start_sec=0.0,
                        duration_sec=audio_duration,
                        volume=1.0,
                        eq_preset="voice",
                        metadata={"dubbing": True, "source": "upload",
                                  # 上传配音多为个人录制，默认降噪（audio_config.denoise 可关）
                                  "denoise": _denoise_on},
                    )
                    audio_track.clips.insert(0, dub_clip)
                    if timeline.duration_sec < audio_duration:
                        timeline.duration_sec = audio_duration
                    notes.append(f"已导入配音文件: {audio_duration:.0f}s")

                if not has_dub or script_first:
                    # 轮 83 / 本轮修复：上传配音的字幕强制对齐**默认执行**（受规划书字幕总开关门控）。
                    # 旧实现把整段对齐逻辑缩进到了 SFX 分支里（只有传了音效才跑），
                    # 于是上传配音后字幕仍是 EditAgent 的字数比例估算 → 音画/字幕漂移。
                    from clipwright.services.subtitle_production import should_generate_subtitle_feature as _should_gen_sub
                    _plan_for_sub = (
                        context.extra_params.get("production_plan")
                        if isinstance((context.extra_params or {}).get("production_plan"), dict)
                        else {}
                    )
                    _sub_on_plan = (
                        _should_gen_sub(_plan_for_sub, "subtitles")
                        and bool(getattr(getattr(timeline, "subtitle_config", None), "enabled", True))
                    )
                    if _sub_on_plan:
                        await self._align_captions_to_uploaded_dub(
                            timeline, audio_path, audio_duration, notes,
                        )
                    else:
                        notes.append("规划书已关闭字幕：跳过上传配音字幕对齐")

            # 轮 96（批次 6 余项）：SFX 音效链——audio_config.sfx 列表中的
            # 音效文件按 start_sec 落到独立音效轨（无 sfx 条目零行为变化）。
            # 条目: {"path": "...", "start_sec": 5.0, "volume": 0.6}
            _sfx_list = audio_config.get("sfx") or []
            if isinstance(_sfx_list, list) and _sfx_list:
                sfx_track = next(
                    (t for t in timeline.tracks if t.metadata.get("sfx")),
                    None,
                )
                if sfx_track is None:
                    sfx_track = Track(
                        id="a_sfx",
                        name="音效",
                        kind=ClipKind.AUDIO,
                        index=len(timeline.tracks),
                        metadata={"sfx": True},
                    )
                    timeline.tracks.append(sfx_track)
                _sfx_added = 0
                for i, sfx in enumerate(_sfx_list):
                    if not isinstance(sfx, dict):
                        continue
                    _p = str(sfx.get("path", "")).strip()
                    if not _p or not Path(_p).exists():
                        notes.append(f"SFX 文件不存在，跳过: {_p}")
                        continue
                    sfx_track.clips.append(Clip(
                        id=f"sfx_{i}_{uuid.uuid4().hex[:6]}",
                        kind=ClipKind.AUDIO,
                        asset_id=_p,
                        track_id=sfx_track.id,
                        start_sec=max(0.0, float(sfx.get("start_sec", 0) or 0)),
                        duration_sec=float(sfx.get("duration_sec", 1.0) or 1.0),
                        volume=max(0.0, min(1.0, float(sfx.get("volume", 0.6) or 0.6))),
                        metadata={"sfx": True},
                    ))
                    _sfx_added += 1
                if _sfx_added:
                    notes.append(f"已添加 {_sfx_added} 个音效")


            # 3. BPM 检测延后到 BGM 入轨之后（P2-31：旧实现取 audio_track 第一个
            # clip——那往往是旁白而非 BGM；且失败时残留伪 120 参与节拍对齐）
            bpm: float | None = None

            # 3b. 素材库 BGM 检索（A1）：优先用素材库音频填充 BGM；
            #     无素材源/无音频结果/失败一律回退原有 bgm_slots 规则（零改动）。
            library_bgm: list[dict] = []
            try:
                if MaterialRegistry.list():
                    # 简报 bgm_requirement 真正参与检索（旧实现仅进 notes）
                    library_bgm = await _search_bgm_from_library(bgm_slots, extra_query=brief_bgm)
            except Exception:
                library_bgm = []
            if library_bgm:
                lib_title = (getattr(library_bgm[0]["asset"], "title", "") or "").strip()
                notes.append(f"BGM 来自素材库: {lib_title or '未命名素材'}")

            # 4. 标记 BGM 建议到音频 clip 的 metadata
            # 4a. LLM 情绪匹配（A2）：按场景情绪推荐 BGM 槽位风格 + 音量包络 + 停顿；
            #     任何失败/不可用都回退 `_match_bgm_slot` 规则（与无 LLM 时行为一致）。
            llm_alloc: dict[str, Any] = {}
            try:
                scenes_emotions = self._collect_scenes_emotions(input_data, timeline)
                if scenes_emotions:
                    llm_alloc = await self._llm_match_bgm(
                        scenes_emotions, bgm_slots, context.pipeline_id,
                        getattr(context, "category_plugin_id", "") or "",
                    )
                    allocs = llm_alloc.get("allocations", [])
                    if allocs:
                        notes.append(f"LLM BGM 情绪匹配: {len(allocs)} 个槽位")
            except Exception as e:
                logger.warning("AudioAgent: LLM BGM 匹配异常，回退规则: %s", e)
                llm_alloc = {}

            for i, clip in enumerate(audio_track.clips):
                clip.volume = clip.volume if clip.volume is not None else 0.7
                meta: dict[str, Any] = {
                    # P2-31: bpm=None 时不写伪 120（旧实现检测失败残留 120 误导下游）
                    "bpm": bpm,
                    "bgm_slot": self._match_bgm_slot(
                        clip.start_sec, timeline.duration_sec, bgm_slots
                    ),
                }
                # 素材库音频 → 填充 bgm_style / bgm_library（无结果时零改动）
                if library_bgm:
                    lib_asset = library_bgm[i % len(library_bgm)]["asset"]
                    lib_title = (getattr(lib_asset, "title", "") or "").strip()
                    meta["bgm_library"] = {
                        "title": lib_title,
                        "url": getattr(lib_asset, "url", None),
                        "local_path": getattr(lib_asset, "local_path", None),
                    }
                    meta["bgm_style"] = (lib_title or "library music")[:200]
                allocation = self._allocation_for_clip(
                    llm_alloc, clip.start_sec, timeline.duration_sec, bgm_slots
                )
                if allocation is not None:
                    if allocation.get("style"):
                        meta["bgm_style"] = allocation["style"]
                    if allocation.get("volume_envelope"):
                        meta["volume_envelope"] = allocation["volume_envelope"]
                    if allocation.get("pause_design"):
                        meta["pause_design"] = allocation["pause_design"]
                clip.metadata = {
                    **getattr(clip, "metadata", {}),
                    **meta,
                }

            # 5. 淡入淡出（B6: 原 hack 将首个 clip 音量硬压 0.3——上传配音插在
            # index 0 时全片人声只剩 30%，且无真正淡出。改用 Clip.audio_fade_in/out_sec
            # 写入真实 afade 曲线：配音短淡入防爆音，BGM 淡入 1s/淡出 2s）
            for _clip in audio_track.clips:
                _meta = getattr(_clip, "metadata", {}) or {}
                _is_voice = bool(_meta.get("dubbing") or _meta.get("narration"))
                if _is_voice:
                    _clip.audio_fade_in_sec = 0.3
                    _clip.audio_fade_out_sec = 0.5
                else:
                    _clip.audio_fade_in_sec = 1.0
                    _clip.audio_fade_out_sec = 2.0

            # 5b. C1: 素材库 BGM 实际入轨——此前 BGM 元数据只是"建议"（bgm_library
            # 挂在 asset_id 为空的占位 clip 上，render 只混音有真实文件路径的
            # clip），成片从无 BGM。有素材库音频时创建真实 BGM clip（低音量）铺满
            # 时间线，render 正常混音。
            if library_bgm:
                _tl_dur = float(getattr(timeline, "duration_sec", 0) or 0)
                _has_real_bgm = any(
                    (getattr(c, "asset_id", "") or "")
                    and not (getattr(c, "metadata", {}) or {}).get("dubbing")
                    and not (getattr(c, "metadata", {}) or {}).get("narration")
                    for t in timeline.tracks if t.kind == ClipKind.AUDIO
                    for c in t.clips
                )
                if _tl_dur > 0 and not _has_real_bgm:
                    # 预过滤无路径条目（见 _valid_bgm_entries）
                    library_bgm = self._valid_bgm_entries(library_bgm)
                if _tl_dur > 0 and not _has_real_bgm and library_bgm:
                    _bgm_cursor = 0.0
                    _bgm_count = 0
                    _bgm_idx = 0
                    _bgm_iters = 0
                    _bgm_max_iters = len(library_bgm) * 8 + 8
                    while _bgm_cursor < _tl_dur - 0.5 and _bgm_iters < _bgm_max_iters:
                        _bgm_iters += 1
                        _entry = library_bgm[_bgm_idx % len(library_bgm)]
                        _bgm_idx += 1
                        _asset = _entry.get("asset")
                        _a_path = (getattr(_asset, "local_path", None)
                                   or getattr(_asset, "url", None) or "")
                        if not _a_path:
                            continue
                        try:
                            _a_dur = float(getattr(_asset, "duration_sec", 0) or 0)
                        except (TypeError, ValueError):
                            _a_dur = 0.0
                        _seg = min(_a_dur if _a_dur > 0 else _tl_dur, _tl_dur - _bgm_cursor)
                        if _seg <= 0.5:
                            break
                        audio_track.clips.append(Clip(
                            id=f"bgm_{uuid.uuid4().hex[:8]}",
                            kind=ClipKind.AUDIO,
                            asset_id=_a_path,
                            track_id=audio_track.id,
                            start_sec=round(_bgm_cursor, 3),
                            duration_sec=round(_seg, 3),
                            volume=0.25,
                            audio_fade_in_sec=1.0,
                            audio_fade_out_sec=2.0,
                            metadata={"bgm": True, "source": "library"},
                        ))
                        _bgm_count += 1
                        _bgm_cursor += _seg
                    if _bgm_count:
                        notes.append(f"素材库 BGM 已入轨: {_bgm_count} 段（volume=0.25）")

            # 3b+. BPM 检测——优先 BGM clip（旧实现取第一个音频 clip，那常是
            # 旁白：旁白的节奏被误用作踩点基准）；无 BGM 或检测失败 → bpm=None
            # （下游节拍对齐自动跳过，不再伪造 120）
            # 能力动态解析：插件贡献的 bpm 实现（capability="bpm_detect"）优先，
            # 没有插件时落到内置 bpm_detect。
            if bpm_mode and bpm is None and self.resolve_tool("bpm_detect") is not None:
                _bgm_clip = next(
                    (c for t in timeline.tracks if t.kind == ClipKind.AUDIO
                     for c in t.clips if (getattr(c, "metadata", {}) or {}).get("bgm") and c.asset_id),
                    None,
                )
                if _bgm_clip is not None:
                    result = await self.call_tool(
                        "bpm_detect",
                        input_path=_bgm_clip.asset_id,
                    )
                    if result.status == "success":
                        detected = result.output.get("bpm")
                        if detected:
                            bpm = detected
                            notes.append(f"检测到 BPM: {bpm}")
                        else:
                            notes.append(
                                f"BPM 自动检测失败（{result.output.get('error', 'unknown')}），"
                                "节拍剪辑跳过；可在需求中手填 beat_bpm"
                            )
                else:
                    notes.append("无 BGM 音轨，跳过 BPM 检测（可在需求中手填 beat_bpm）")

            # 6. 如果没有音频 clip，添加一个占位 BGM 建议
            if not audio_track.clips:
                first_bgm = next(iter(bgm_slots.values()), [""])[0] if bgm_slots else ""
                if library_bgm:
                    first_bgm = (getattr(library_bgm[0]["asset"], "title", "") or "").strip()
                notes.append(f"建议 BGM: {first_bgm or '未配置'}" if first_bgm else "无 BGM 配置")

            notes.append(f"音频配置: voice={voice_model or '默认'}, BPM模式={bpm_mode}")
            notes.append(f"BGM 槽位: {len(bgm_slots)} 个")

            # ── 7. 自动配音（无人声配音时触发）──
            try:
                voice_id = audio_config.get("voice_id") or context.extra_params.get("voice_id") or ""
                auto_dub = bool(audio_config.get("auto_dub", True))
                script_text = context.extra_params.get("script_text", "")
                video_mode = context.extra_params.get("video_mode", "")
                # voiceover 模式优先使用用户确认的逐场景口播稿（规划书
                # raw_scenes），修复「确认的分镜口播 ≠ 实际配音文本」的契约断裂
                _plan = context.extra_params.get("production_plan") or {}
                _raw_scenes = _plan.get("raw_scenes") if isinstance(_plan, dict) else []
                _scene_scripts = [
                    str(s.get("voiceover_script") or "").strip()
                    for s in (_raw_scenes or []) if isinstance(s, dict)
                ]
                _scene_scripts = [t for t in _scene_scripts if t]
                if _scene_scripts:
                    script_text = "\n".join(_scene_scripts)
                    notes.append(f"旁白采用规划书逐场景口播稿（{len(_scene_scripts)} 场景）")
                elif script_first and not script_text.strip():
                    skeleton = input_data.script_skeleton or {}
                    scene_scripts = [self._scene_text(scene) for scene in skeleton.get("scenes") or []]
                    script_text = "\n".join(filter(None, scene_scripts)) or str(
                        skeleton.get("voiceover") or skeleton.get("script") or ""
                    )
                # 主 Agent 裁决的配音策略（2026-12-16 真 Harness 重构）：
                # 若 audio_strategy.skip_tts == True（例如检测到口播原声免配音），严格跳过 TTS 旁白合成
                _audio_strategy = context.extra_params.get("audio_strategy")
                if not isinstance(_audio_strategy, dict):
                    _audio_strategy = (
                        (context.shared_data or {}).get("audio_strategy")
                        if isinstance(getattr(context, "shared_data", None), dict)
                        else None
                    )
                _skip_tts_by_strategy = bool(
                    isinstance(_audio_strategy, dict) and _audio_strategy.get("skip_tts") is True
                )
                if _skip_tts_by_strategy:
                    auto_dub = False
                    _strategy_reason = str(_audio_strategy.get("reason") or _audio_strategy.get("mode") or "")
                    notes.append(f"遵循主 Agent 配音策略跳过 TTS：{_strategy_reason}")

                # 已上传配音（audio_path）时跳过 TTS——原 has_dub（配音插入）
                # 与 has_narration（TTS 门控）互不感知，两者同时满足会把上传配音
                # 与整条 TTS 旁白同时混音，成片出现双语音叠加。
                uploaded_dub = bool(audio_path)
                if uploaded_dub and auto_dub and voice_id and script_text.strip() and video_mode == "voiceover":
                    notes.append("已提供上传配音，跳过 TTS 旁白生成（避免双语音叠加）")

                # 门控：voiceover 模式 + auto_dub + 有 voice_id + 有文案 + 无上传配音
                if (
                    auto_dub
                    and voice_id
                    and script_text.strip()
                    and (video_mode == "voiceover" or (script_first and not video_mode))
                    and not uploaded_dub
                ):
                    # 检查是否已有旁白轨（避免重复）
                    has_narration = any(
                        any(
                            c.asset_id and c.metadata.get("narration")
                            for c in t.clips
                        )
                        for t in timeline.tracks
                    )

                    if not has_narration:
                        # 技能动态解析：插件贡献同名/同能力的配音技能即可接管，
                        # 技能卸载后立即消失（resolve_skill 每次实时查注册表）。
                        res = await self.call_skill(
                            "dub",
                            voice_id=voice_id,
                            text=script_text,
                            # 透传会话 split_mode（旧实现硬编码 sentence）
                            split_mode=str(context.extra_params.get("split_mode") or "sentence"),
                        )

                        if res.status == "success":
                            segments = res.output.get("segments", [])
                            if segments:
                                # 查找或创建旁白轨
                                narr_track = None
                                for t in timeline.tracks:
                                    if t.id == "a_narration":
                                        narr_track = t
                                        break
                                if narr_track is None:
                                    narr_track = Track(
                                        id="a_narration",
                                        name="旁白 TTS",
                                        kind=ClipKind.AUDIO,
                                        index=len(timeline.tracks),
                                    )
                                    timeline.tracks.append(narr_track)

                                # 按顺序铺设旁白 clip
                                # 失败分段（无音频文件/零时长）不入轨——原实现
                                # 零长 clip 照样入轨并推进 cursor，字幕按成功段重排
                                # 后与实际音频系统性漂移
                                cursor = 0.0
                                measured_segments = []
                                _skipped_segments = 0
                                for idx, seg in enumerate(segments):
                                    dur = float(seg.get("duration_sec", 0) or 0)
                                    _seg_audio = (seg.get("audio_path", "") or "").strip()
                                    if dur <= 0 or not _seg_audio:
                                        _skipped_segments += 1
                                        continue
                                    real_end = cursor + dur
                                    words, timing_source = _segment_words(seg, cursor, real_end)
                                    measured_segments.append({
                                        **seg, "start_sec": cursor, "end_sec": real_end,
                                        "words": words, "word_timing_source": timing_source,
                                    })
                                    clip = Clip(
                                        id=f"narr_{idx}_{uuid.uuid4().hex[:6]}",
                                        kind=ClipKind.AUDIO,
                                        asset_id=_seg_audio,
                                        track_id="a_narration",
                                        start_sec=cursor,
                                        duration_sec=dur,
                                        volume=1.0,
                                        eq_preset="voice",
                                        metadata={
                                            "narration": True,
                                            "text": seg.get("text", ""),
                                            "voice_id": voice_id,
                                            "seed": seg.get("seed"),
                                            "words": words,
                                            "words_timebase": "timeline",
                                            "word_timing_source": timing_source,
                                            # 渲染端 afftdn 仅对带此标记的音源生效
                                            "denoise": _denoise_on,
                                        },
                                    )
                                    narr_track.clips.append(clip)
                                    cursor += dur
                                if _skipped_segments:
                                    notes.append(f"TTS 失败分段已跳过: {_skipped_segments} 段（零时长/无音频）")

                                # 更新时间线总时长（如需）
                                if measured_segments and script_first:
                                    audio_track.clips = [
                                        c for c in audio_track.clips
                                        if c.asset_id or not c.metadata.get("narration")
                                    ]
                                    timeline.duration_sec = cursor
                                elif timeline.duration_sec < cursor:
                                    timeline.duration_sec = cursor

                                # 生产加固 2.2：字幕轨按实测旁白窗口重建。
                                # EditAgent 先于 AudioAgent 运行，字幕是字数比例估算；
                                # 此处用 TTS 实测句级时间戳替换（仅首次配音触发，
                                # has_narration=False，不覆盖用户后续手改）。
                                self._realign_captions_to_narration(timeline, measured_segments)
                                # Phase 2.3：提取 NEL 配音事件线挂到旁白轨 metadata
                                # （数字/强调/转折/设问/枚举 cue → 动画对齐消费）
                                try:
                                    from clipwright.services.narration_events import (
                                        align_animations_to_nel,
                                        attach_nel_to_timeline,
                                    )
                                    attach_nel_to_timeline(timeline, measured_segments, bpm=float(bpm) if bpm else None)
                                    # Phase 2.4/2.5：后置对齐 — MG 动画 clip 吸附到 NEL 事件/节拍
                                    # （AnimationAgent 先于本 Agent 运行，生成时 NEL 尚不存在）
                                    align_animations_to_nel(timeline)
                                except Exception as e:
                                    logger.warning("NEL 提取/对齐失败（跳过，不影响管线）: %s", e)

                                notes.append(
                                    f"自动配音: {len(segments)} 段旁白"
                                )

                                # ── 7b. 由旁白分段生成字幕 clip（受 subtitle_enabled 门控）──
                                # 修复：_realign_captions_to_narration 已把实测旁白字幕
                                # 重建进 CAPTION 轨；此处再往 TEXT 轨追加同类 clip 会造成
                                # 渲染双轨合并 → 同一句字幕烧两遍。检测到已重建即跳过。
                                from clipwright.services.subtitle_production import should_generate_subtitle_feature as _should_gen_sub_tts
                                _plan_for_tts = (
                                    context.extra_params.get("production_plan")
                                    if isinstance((context.extra_params or {}).get("production_plan"), dict)
                                    else {}
                                )
                                if (
                                    bool(audio_config.get("subtitle_enabled", True))
                                    and _should_gen_sub_tts(_plan_for_tts, "subtitles")
                                    and bool(getattr(getattr(timeline, "subtitle_config", None), "enabled", True))
                                    and not audio_path
                                    and not self._captions_realigned(timeline)
                                    and any(
                                        (getattr(c, "metadata", {}) or {}).get("text")
                                        for c in narr_track.clips
                                    )
                                ):
                                    # 查找或创建字幕轨
                                    text_track = None
                                    for t in timeline.tracks:
                                        if t.kind == ClipKind.TEXT:
                                            text_track = t
                                            break
                                    if text_track is None:
                                        used_indexes = {t.index for t in timeline.tracks}
                                        text_index = 1
                                        while text_index in used_indexes:
                                            text_index += 1
                                        text_track = Track(
                                            id=_uid("t"),
                                            name="字幕轨",
                                            kind=ClipKind.TEXT,
                                            index=text_index,
                                        )
                                        timeline.tracks.append(text_track)

                                    caption_clips: list[Clip] = []
                                    for nclip in narr_track.clips:
                                        text = (getattr(nclip, "metadata", {}) or {}).get("text", "")
                                        if not text:
                                            continue
                                        # 去重：该分段已被现有点位重合的字幕覆盖 → 跳过
                                        if any(
                                            c.kind == ClipKind.CAPTION
                                            and abs(c.start_sec - nclip.start_sec) < 1e-6
                                            for c in [*text_track.clips, *caption_clips]
                                        ):
                                            continue
                                        caption_clips.append(
                                            Clip(
                                                id=_uid("cc"),
                                                kind=ClipKind.CAPTION,
                                                asset_id="",
                                                track_id=text_track.id,
                                                start_sec=nclip.start_sec,
                                                duration_sec=nclip.duration_sec,
                                                text=text[:100],
                                                font="sans-serif",
                                                font_size=36,
                                                font_color="#ffffff",
                                                metadata={
                                                    "category": "caption",
                                                    "renderer": "drawtext",
                                                    "position": "bottom",
                                                },
                                            )
                                        )
                                    if caption_clips:
                                        text_track.clips.extend(caption_clips)
                                        text_track.clips.sort(key=lambda c: c.start_sec)
                                        notes.append(f"字幕: {len(caption_clips)} 条")
                        else:
                            # 裁定 3（PRD §15.1.3）：能力缺失是一等状态——如实说明「没有
                            # 可用配音能力」并继续交付其余内容，不静默跳过、也不假装已配音；
                            # 更不能在这里直连 VoiceService 兜底（不变量 #19 禁止后门）。
                            if str(getattr(res, "status", "")) == "not_found":
                                notes.append(
                                    "未配音：当前没有可用的配音能力"
                                    "（TTS 功能插件未安装或被禁用）"
                                )
                            else:
                                notes.append(
                                    f"自动配音失败: {getattr(res, 'error', 'unknown')}"
                                )
            except Exception as dub_err:
                notes.append(f"自动配音失败: {str(dub_err)[:200]}")

            # ── 7b. 配音门控诊断：有文案但未触发配音时说明哪个条件未满足 ──
            try:
                voice_id = audio_config.get("voice_id", "")
                auto_dub = bool(audio_config.get("auto_dub", True))
                script_text = context.extra_params.get("script_text", "")
                video_mode = context.extra_params.get("video_mode", "")
                gate_ok = (
                    auto_dub
                    and voice_id
                    and script_text.strip()
                    and video_mode == "voiceover"
                )
                if not gate_ok and script_text.strip():
                    failed = []
                    if not voice_id:
                        failed.append("voice_id 未配置（Persona voice_model 为空）")
                    if video_mode != "voiceover":
                        failed.append(f"video_mode={video_mode or '未设置'}（需 voiceover）")
                    if not auto_dub:
                        failed.append("auto_dub 已关闭")
                    if context.extra_params.get("audio_path", ""):
                        failed.append("已提供上传配音（B7: 跳过 TTS）")
                    notes.append(f"配音未触发: {'; '.join(failed)}")
            except Exception:
                pass

            # ── 8. 无声音检测：音频轨全是占位 clip（asset_id 为空）且无旁白 ──
            try:
                has_real_audio = False
                for t in timeline.tracks:
                    if t.kind != ClipKind.AUDIO:
                        continue
                    for c in t.clips:
                        if (getattr(c, "asset_id", "") or ""):
                            has_real_audio = True
                            break
                    if has_real_audio:
                        break
                if not has_real_audio:
                    # ── demo 配音回退（B8: 需显式 allow_demo_audio=true 才启用）──
                    # 原实现无声音时静默用内置 demo voice.mp3 铺满成片并拉伸
                    # timeline 时长——生产运行可能交付一段与内容无关的演示配音
                    # 且状态为成功。默认路径诚实输出无音轨 + 警告。
                    allow_demo_audio = bool((context.extra_params or {}).get("allow_demo_audio", False))
                    demo_voice = self._resolve_demo_voice() if allow_demo_audio else ""
                    if demo_voice:
                        demo_dur = self._probe_demo_duration(demo_voice)
                        tl_dur = float(getattr(timeline, "duration_sec", 0) or 0)
                        dur = max(0.0, demo_dur or tl_dur)
                        if dur <= 0:
                            dur = tl_dur
                        # 移除空占位 clip，避免与 demo 配音重复/混淆
                        for t in timeline.tracks:
                            if t.kind == ClipKind.AUDIO:
                                t.clips = [
                                    c for c in t.clips
                                    if (getattr(c, "asset_id", "") or "")
                                ]
                        demo_clip = Clip(
                            id=f"dub_{uuid.uuid4().hex[:8]}",
                            kind=ClipKind.AUDIO,
                            asset_id=demo_voice,
                            track_id=audio_track.id,
                            start_sec=0.0,
                            duration_sec=dur,
                            volume=1.0,
                            eq_preset="voice",
                            metadata={"dubbing": True, "source": "demo"},
                        )
                        if demo_clip not in audio_track.clips:
                            audio_track.clips.insert(0, demo_clip)
                        if tl_dur < dur:
                            timeline.duration_sec = dur
                        notes.append(f"使用 demo 配音 voice.mp3（{dur:.0f}s）")
                        has_real_audio = True
                    if not has_real_audio:
                        msg = (
                            "无配音与BGM配置（voice 未配置、无 TTS/音乐 key）"
                            + ("，成片将无声音" if not allow_demo_audio
                               else "，且无 demo voice.mp3 可用，成片将无声音")
                        )
                        if not allow_demo_audio and demo_voice:
                            msg += "（检测到内置 demo 音频，如需启用请传 allow_demo_audio=true）"
                        elif not allow_demo_audio:
                            msg += "（demo 音频兜底需显式传 allow_demo_audio=true）"
                        logger.warning("AudioAgent: %s", msg)
                        notes.append(msg)
                        try:
                            from clipwright.services.trace import add_event as _evt
                            _evt(context.pipeline_id, "audio", "warning", msg)
                        except Exception:
                            logger.debug("demo 音频提示事件失败", exc_info=True)
            except Exception:
                # 批A(R14)：该块承载"成片将无声音"的用户告警，不能静默
                logger.exception("AudioAgent: 音频兜底/告警块异常")
                notes.append("音频兜底配置处理异常（详见日志）")

            # 时长对账——画面轨总长 vs 音频轨终点。音频超长 → 末个画面
            # clip 冻结帧补齐（旧实现无任何对账，音频 80s 配画面 60s 以
            # 冻结帧 + 静音尾巴交付且无人知晓）
            try:
                # 批A(D3)：只统计主视频轨（PiP 叠加轨同为 VIDEO kind，
                # 旧实现把叠加层计入总长并可能错误延长叠加层片段）
                _video_tracks = [t for t in timeline.tracks if t.kind == ClipKind.VIDEO]
                _main_vt = min(_video_tracks, key=lambda t: t.index) if _video_tracks else None
                _vclips = list(_main_vt.clips) if _main_vt else []
                _video_dur = sum(c.duration_sec for c in _vclips)
                _audio_ends = [c.start_sec + c.duration_sec for t in timeline.tracks
                               if t.kind == ClipKind.AUDIO for c in t.clips
                               if not (getattr(c, "metadata", {}) or {}).get("bgm")]
                _audio_end = max(_audio_ends) if _audio_ends else 0.0
                if _audio_end > _video_dur + 1.0 and _vclips:
                    _extend = _audio_end - _video_dur
                    _last = max(_vclips, key=lambda c: c.start_sec + c.duration_sec)
                    _last.duration_sec = round(_last.duration_sec + _extend, 3)
                    notes.append(
                        f"时长对账：音频比画面长 {_extend:.1f}s，末尾画面冻结帧补齐")
                elif _video_dur > _audio_end + 1.0 and _audio_end > 0:
                    notes.append(
                        f"时长对账：画面比音频长 {_video_dur - _audio_end:.1f}s（片尾静音）")
            except Exception:
                logger.debug("时长对账失败（忽略）", exc_info=True)

            # 全链路字幕与章节：按规划书开关执行初始生产（关闭项 0 调用并标 not_generated，开启项实时生成落盘）
            try:
                from clipwright.services import subtitle_production as _sp
                _plan_sync = (
                    context.extra_params.get("production_plan")
                    if isinstance((context.extra_params or {}).get("production_plan"), dict)
                    else {}
                )
                _sync_res = await _sp.sync_plan_enabled_features(
                    timeline,
                    project_id=str((context.extra_params or {}).get("project_id") or context.pipeline_id or "pipeline"),
                    plan=_plan_sync,
                    script_text=str((context.extra_params or {}).get("script_text") or ""),
                    audio_path=str((context.extra_params or {}).get("audio_path") or ""),
                )
                if _sync_res.get("actions"):
                    notes.append(f"字幕与章节初始生成: {len(_sync_res['actions'])} 项")
            except Exception as _sp_exc:  # noqa: BLE001
                logger.warning("AudioAgent: 规划书字幕/章节初始同步跳过: %s", _sp_exc)

            # M3-04 / M3-05：落实 Edit 提交的 sound_intents（J/L-cut 偏移、补画面静音、去重原声）
            _sound_intents = list(getattr(input_data, "sound_intents", None) or [])
            if _sound_intents or any(
                (str(t.kind) == str(ClipKind.AUDIO) or t.kind == ClipKind.AUDIO)
                for t in (timeline.tracks or [])
            ):
                apply_sound_intents_to_timeline(timeline, _sound_intents, notes=notes)

            # 后配音局部重排：仅调整锁定边界间的可伸缩片段并推进 local_retime_version 通知动画/收尾
            _retime_req = (context.extra_params or {}).get("dub_retime_updates")
            if isinstance(_retime_req, dict) and _retime_req.get("target_clip_id") and _retime_req.get("actual_dub_sec"):
                from clipwright.services.edit_planner import retime_local_for_dub
                from clipwright.utils.timebase import seconds_to_ticks, ticks_to_seconds

                v_track = next((t for t in timeline.tracks if t.kind == ClipKind.VIDEO), None)
                if v_track is not None and v_track.clips:
                    seg_rows = [
                        {
                            "id": c.id,
                            "duration_ticks": seconds_to_ticks(c.duration_sec),
                            "min_ticks": seconds_to_ticks(max(0.5, c.duration_sec * 0.5)),
                            "max_ticks": seconds_to_ticks(c.duration_sec * 2.0),
                            "locked": bool(v_track.locked or ((c.metadata or {}).get("locks") or {}).get("lock_timeline_slot")),
                        }
                        for c in v_track.clips
                    ]
                    rt = retime_local_for_dub(
                        seg_rows,
                        target_segment_id=str(_retime_req["target_clip_id"]),
                        actual_dub_ticks=seconds_to_ticks(float(_retime_req["actual_dub_sec"])),
                    )
                    if rt.get("ok"):
                        cursor_s = 0.0
                        by_id = {s["id"]: s["duration_ticks"] for s in rt["segments"]}
                        for c in v_track.clips:
                            c.start_sec = round(cursor_s, 6)
                            c.duration_sec = round(ticks_to_seconds(by_id[c.id]), 6)
                            cursor_s += c.duration_sec
                        timeline.metadata["local_retime_version"] = int(timeline.metadata.get("local_retime_version") or 0) + 1
                        timeline.duration_sec = timeline.total_duration_sec
                        notes.append(f"后配音局部重排成功：调整 {len(rt.get('adjusted_ids') or [])} 段，锚点版本 v{timeline.metadata['local_retime_version']}")
                    else:
                        notes.append(f"后配音局部重排受限（保留原稿）：{rt.get('reason')}")

            # B18：交付前自检（固定清单）。不通过不失败——降级交付并留痕。
            _gate = _audio_gate_problems(
                timeline,
                expect_voice=(
                    bool((context.extra_params or {}).get("audio_path"))
                    or str((context.extra_params or {}).get("video_mode") or "") == "voiceover"
                ),
            )
            if _gate:
                from clipwright.services.degradation import note_degradation

                note_degradation(
                    "audio_gate_failed",
                    detail="；".join(_gate[:5]),
                    scope="timeline",
                    impact="音频自检未通过，继续交付并标记降级",
                )
                notes.append("自检未通过：" + "；".join(_gate[:3]))

            return AudioOutput(
                decision=AgentDecision.PASS,
                timeline=timeline,
                audio_timeline=timeline,
                captions=self._extract_captions(timeline),
                audio_notes=notes,
            )

        except Exception as e:
            return self.build_error_output(str(e), AudioOutput)

    @staticmethod
    def _valid_bgm_entries(entries: list[dict]) -> list[dict]:
        """批1：过滤无 local_path/url 的 BGM 条目（全空时不进入铺轨循环，
        杜绝旧实现 continue 不推进游标的死循环挂死管线）。"""
        return [
            _e for _e in (entries or [])
            if (getattr(_e.get("asset"), "local_path", None)
                or getattr(_e.get("asset"), "url", None))
        ]

    @staticmethod
    def _captions_realigned(timeline) -> bool:
        """字幕轨是否已按实测旁白重建（A8：realign 成功的标志 = source=narration_aligned）。

        为真时 7b 不再向 TEXT 轨追加第二套字幕，避免双轨合并后同句烧两遍。
        """
        try:
            for t in timeline.tracks:
                if t.kind == ClipKind.CAPTION and any(
                    (getattr(c, "metadata", {}) or {}).get("source") == "narration_aligned"
                    for c in t.clips
                ):
                    return True
        except Exception:
            return False
        return False

    #: 重建字幕时从既有 clip 继承的样式字段（时间与文本必须用新的）
    _CAPTION_STYLE_FIELDS = (
        "font", "font_size", "font_color", "text_align",
        "font_weight", "font_italic", "letter_spacing",
        "stroke_width", "stroke_color",
        "shadow_x", "shadow_y", "shadow_color", "shadow_blur",
        "glow_color", "glow_width",
    )

    async def _align_captions_to_uploaded_dub(
        self, timeline, audio_path: str, audio_duration: float, notes: list[str],
    ) -> None:
        """上传配音 → 用配音实测时间重建字幕（**默认行为**，与 SFX 无关）。

        历史缺陷：这段逻辑被缩进在「audio_config.sfx 非空」分支里，于是只有
        传了音效才会跑 —— 上传配音后字幕仍是 EditAgent 的字数比例估算，
        音画/字幕随时间漂移。现在只要 audio_path 存在就执行。

        没有 whisper 时 ``STTService.align`` 会按字数比例把实测总时长摊到各句
        （仍是"与配音匹配"，只是句内不精确）；对齐不可用时明确写进 notes，
        不静默保留估算。
        """
        try:
            from clipwright.services.stt import STTService

            caption_texts: list[str] = []
            for t in timeline.tracks:
                if t.kind != ClipKind.CAPTION:
                    continue
                for c in t.clips:
                    meta = getattr(c, "metadata", {}) or {}
                    txt = (getattr(c, "text", "") or meta.get("text") or "").strip()
                    if txt:
                        caption_texts.append(txt)
            if not caption_texts:
                notes.append("上传配音：时间线尚无字幕，跳过字幕对齐")
                return

            stt = STTService()
            transcribed = await stt.transcribe(audio_path, word_timestamps=True)
            aligned = transcribed if transcribed.success and transcribed.segments else await stt.align(
                audio_path, "。".join(caption_texts)
            )
            segs = [
                {
                    "text": s.get("text", ""),
                    "start_sec": float(s.get("start", 0) or 0),
                    "end_sec": float(s.get("end", 0) or 0),
                    "words": s.get("words") or [],
                    "audio_path": audio_path,
                }
                for s in (aligned.segments if aligned.success else [])
                if (s.get("text") or "").strip()
            ]
            if not segs:
                notes.append(
                    "上传配音：字幕对齐不可用"
                    f"（{getattr(aligned, 'error', '') or '无分段'}），保留按字数估算的时间"
                )
                return

            if len(segs) == len(caption_texts):
                # 段数一致：用**实测时间** + **原始切分文本**。
                # whisper 转写可能有错字，字幕文案不该被它改写。
                segs = [
                    {
                        **segs[i],
                        "text": caption_texts[i],
                    }
                    for i in range(len(caption_texts))
                ]
            else:
                # 段数不一致（无标点长文最常踩：STT 把整段当一个句子）→
                # 按配音时长等比分给原来的每一段字幕，保证"切几段就几段"。
                notes.append(
                    f"上传配音：对齐得到 {len(segs)} 段、字幕有 {len(caption_texts)} 段，"
                    "已按配音时长等比分段（每段仍对应一句字幕）"
                )
                segs = self._proportional_segments(caption_texts, audio_duration, audio_path)

            # 语音边界吸附（E2E 2026-10-30）：即使 STT 给了句级时间，也会因为
            # "字幕句子 ≠ 语音停顿时"而出现 ±1s 级抖动（实测 200–260s 窗口
            # 偏差 -1.64s~+1.13s）。用 silencedetect 的**真实语音区间**把每句
            # 起点/终点吸附过去，并把改动量如实写进 notes。
            try:
                from clipwright.services.speech_alignment import (
                    detect_speech_bounds, snap_segments_to_speech,
                )

                bounds = detect_speech_bounds(
                    audio_path, duration=float(audio_duration or 0) or None,
                )
                if any(seg.get("words") for seg in segs):
                    notes.append("上传配音：保留转写给出的词级时间")
                elif bounds.speech:
                    before = [(float(s["start_sec"]), float(s["end_sec"])) for s in segs]
                    segs, snap_stats = snap_segments_to_speech(segs, bounds)
                    moved = sum(
                        1 for (bs, _), s in zip(before, segs)
                        if abs(float(s["start_sec"]) - bs) > 0.05
                    )
                    notes.append(
                        f"上传配音：按语音停顿吸附字幕 {snap_stats.get('shifted', 0)} 段"
                        f"（平均位移 {snap_stats.get('avg_shift', 0)}s，"
                        f"实际移动 {moved} 段，语音单元 {snap_stats.get('speech_units', 0)}）"
                    )
                else:
                    notes.append("上传配音：语音停顿探测不可用，字幕沿用估算时间")
            except Exception as exc:  # noqa: BLE001 — 吸附失败保留原时间
                logger.warning("字幕语音吸附失败（保留原时间）: %s", exc)

            self._realign_captions_to_narration(timeline, segs)
            # 字幕落地后才能真正去重（E2E 2026-10-30：底部两行字）：
            # animation 阶段不知道字幕文本，等这里字幕定稿后，把"与字幕同文的
            # 文字动画"删掉（字幕已经说了），其余文字动画上移到 center 避开字幕区。
            try:
                dedupe = self._dedupe_text_vs_captions(timeline)
                if dedupe.get("removed") or dedupe.get("moved"):
                    notes.append(
                        f"文字层去重：删除与字幕同文的文字动画 {dedupe.get('removed', 0)} 条、"
                        f"上移避让 {dedupe.get('moved', 0)} 条"
                    )
            except Exception as exc:  # noqa: BLE001 — 去重失败不影响出片
                logger.warning("文字层去重失败（跳过）: %s", exc)
            notes.append(
                f"上传配音字幕对齐: {len(segs)} 段"
                f"（{getattr(aligned, 'model', '') or 'estimate'}）"
            )
            # P1-23：NEL 事件线 + 动画对齐同样适用于上传配音（bpm 尚未检测，传 None）
            try:
                from clipwright.services.narration_events import (
                    align_animations_to_nel,
                    attach_nel_to_timeline,
                )

                attach_nel_to_timeline(timeline, segs, bpm=None)
                align_animations_to_nel(timeline)
            except Exception as e:  # noqa: BLE001
                logger.warning("上传配音 NEL 提取/对齐失败（跳过）: %s", e)
        except Exception:  # noqa: BLE001 — 对齐失败不能带崩音频阶段
            logger.exception("上传配音字幕对齐失败（保留估算字幕）")
            notes.append("上传配音：字幕对齐失败，保留按字数估算的时间")

    @staticmethod
    def _proportional_segments(
        texts: list[str], duration: float, audio_path: str,
    ) -> list[dict]:
        """把总时长按字数比例摊到给定的每段文本（末段对齐总时长）。"""
        weights = [max(1, len(t)) for t in texts]
        total = sum(weights) or 1
        segs: list[dict] = []
        cursor = 0.0
        for text, weight in zip(texts, weights):
            span = max(0.0, duration) * weight / total
            segs.append({
                "text": text,
                "start_sec": round(cursor, 3),
                "end_sec": round(cursor + span, 3),
                "audio_path": audio_path,
            })
            cursor += span
        if segs:
            segs[-1]["end_sec"] = round(max(0.0, duration), 3)
        return segs

    @staticmethod
    def _dedupe_text_vs_captions(timeline) -> dict:
        """字幕定稿后清理文字层（E2E 2026-10-30：成片底部出现两行字）。

        - 文字动画与同时间窗字幕**同文** → 删除（字幕已经说了，留着就是重复）；
        - 其余 position=bottom 的文字动画 → 上移到 center，避开字幕区；
        - 字幕本身不动（字幕是"说出来的每一句"的唯一载体）。
        """
        caps: list[tuple[float, float, str]] = []
        for t in timeline.tracks:
            if t.kind != ClipKind.CAPTION:
                continue
            for c in t.clips:
                caps.append((float(c.start_sec or 0),
                             float(c.start_sec or 0) + float(c.duration_sec or 0),
                             (getattr(c, "text", "") or "").strip()))

        def _norm(s: str) -> str:
            return "".join(ch for ch in str(s) if ch.strip("，。！？、,.!?；;：:\"'“”‘’（）()"))

        removed = moved = 0
        for t in timeline.tracks:
            if t.kind != ClipKind.TEXT:
                continue
            keep = []
            for c in t.clips:
                start = float(c.start_sec or 0)
                end = start + float(c.duration_sec or 0)
                mine = _norm(getattr(c, "text", "") or "")
                same = ""
                for cs, ce, txt in caps:
                    if ce <= start or cs >= end:
                        continue
                    other = _norm(txt)
                    if not other or not mine:
                        continue
                    if mine == other or (len(mine) > 10 and (mine in other or other in mine)):
                        same = txt
                        break
                if same:
                    removed += 1
                    continue
                meta = getattr(c, "metadata", None) or {}
                if str(meta.get("position") or "bottom") == "bottom":
                    meta["position"] = "center"
                    meta["dedupe"] = "moved_from_bottom"
                    c.metadata = meta
                    moved += 1
                keep.append(c)
            t.clips = keep
        if removed or moved:
            logger.info("AudioAgent: 文字层去重 删除 %d 条 / 上移 %d 条", removed, moved)
        return {"removed": removed, "moved": moved}

    @classmethod
    def _caption_style_template(cls, clips) -> dict:
        """取既有字幕 clip 的样式作为重建模板（避免对齐后样式被重置）。"""
        if not clips:
            return {}
        first = clips[0]
        style: dict[str, object] = {}
        for field in cls._CAPTION_STYLE_FIELDS:
            value = getattr(first, field, None)
            if value is not None:
                style[field] = value
        return style

    @classmethod
    def _realign_captions_to_narration(cls, timeline, segments: list[dict]) -> None:
        """生产加固 2.2：用实测句级时间戳重建字幕轨（替换估算比例时间）。

        仅处理带 audio_path+text 的成功段；样式**继承既有字幕 clip**
        （TTS 与上传配音共用同一条重建路径，避免把用户/EditAgent 的样式洗掉）。
        无字幕轨/无成功段时 no-op。
        """
        narr = [s for s in segments if s.get("audio_path") and (s.get("text") or "").strip()]
        if not narr:
            return
        for t in timeline.tracks:
            if t.kind != ClipKind.CAPTION:
                continue
            style = cls._caption_style_template(t.clips)
            meta0 = dict((getattr(t.clips[0], "metadata", None) or {})) if t.clips else {}
            base_meta = {
                "category": "caption",
                "position": meta0.get("position", "bottom"),
                "renderer": meta0.get("renderer", "ass"),
                "source": "narration_aligned",
            }
            new_clips = []
            for i, seg in enumerate(narr):
                start = float(seg.get("start_sec", 0) or 0)
                end = float(seg.get("end_sec", start) or start)
                words, word_timing_source = _segment_words(seg, start, end)
                new_clips.append(Clip(
                    id=f"cc_narr_{i}_{uuid.uuid4().hex[:6]}",
                    kind=ClipKind.CAPTION,
                    asset_id="",
                    track_id=t.id,
                    start_sec=round(start, 3),
                    duration_sec=round(max(0.3, end - start), 3),
                    text=str(seg["text"]),
                    # 样式继承；缺的字段补可读默认（白字黑描边 + 轻阴影）
                    **{
                        "font": "sans-serif",
                        "stroke_width": 2.0,
                        "stroke_color": "#000000",
                        "shadow_x": 1.0,
                        "shadow_y": 1.0,
                        "shadow_color": "#80000000",
                        **style,
                    },
                    metadata={
                        **base_meta,
                        "words": words,
                        "words_timebase": "timeline",
                        "word_timing_source": seg.get("word_timing_source", word_timing_source),
                    },
                ))
            if new_clips:
                t.clips = new_clips
                logger.info("AudioAgent: 字幕轨按实测旁白时间重建 %d 条", len(new_clips))
        # 重建全部字幕轨（旧实现只处理首轨，多字幕轨时其余轨保留过时的估算时间轴）

    @staticmethod
    def _resolve_demo_voice() -> str:
        """定位内置 demo 配音文件（data/demo/voice.mp3，相对仓库根）。"""
        candidates = [
            Path(__file__).resolve().parents[2] / "data" / "demo" / "voice.mp3",
            Path("data/demo/voice.mp3"),
            Path("_cache/demo/voice.mp3"),
        ]
        for p in candidates:
            if p.exists() and p.stat().st_size > 2000:
                return str(p)
        return ""

    @staticmethod
    def _probe_demo_duration(path: str) -> float:
        """用 ffprobe 探测 demo 配音时长；失败返回 0。"""
        try:
            import subprocess
            r = subprocess.run(
                ["ffprobe", "-v", "error", "-show_entries", "format=duration",
                 "-of", "csv=p=0", path],
                capture_output=True, text=True, timeout=15,
            )
            if r.returncode == 0 and r.stdout.strip():
                return float(r.stdout.strip())
        except Exception:
            pass
        return 0.0

    @staticmethod
    def _match_bgm_slot(
        clip_start: float, total_duration: float, bgm_slots: dict
    ) -> str:
        """根据时间位置匹配合适的 BGM 槽位。

        轮 84 修复：persona 实际槽位键是 main_argument/reflection 等自定义名，
        旧实现硬编码英文键全部失配 → 永远回退第一个槽位。现在补充常见
        persona 键别名，并在全部失配时按进度线性映射到槽位序号。
        """
        if not bgm_slots:
            return "default"
        progress = clip_start / max(total_duration, 1)
        # 按进度选择：开头、中间、高潮、结尾（英/中/常见 persona 键别名）
        if progress < 0.15:
            for key in ("intro", "opening", "hook", "开场", "引入"):
                if key in bgm_slots:
                    return key
        elif progress < 0.4:
            for key in ("backing", "background", "theory_backing", "main_argument",
                        "论述", "主体", "铺垫"):
                if key in bgm_slots:
                    return key
        elif progress < 0.7:
            for key in ("climax", "build", "intensity", "高潮", "论证加速"):
                if key in bgm_slots:
                    return key
        else:
            for key in ("outro", "resolution", "ending", "reflection", "总结", "收尾"):
                if key in bgm_slots:
                    return key
        # 序号等分回退：按进度线性映射到槽位序（首槽位盖开头，末槽位盖结尾）
        keys = list(bgm_slots.keys())
        idx = min(len(keys) - 1, int(progress * len(keys) * 1.15))
        return keys[max(0, idx)]

    # ── LLM BGM 情绪匹配（A2）────────────────────────────

    @staticmethod
    def _collect_scenes_emotions(input_data: AudioInput, timeline: Timeline) -> list[dict]:
        """收集场景情绪输入（标题/描述/可选情绪），供 LLM BGM 匹配。

        优先取制作规划书的 scenes/raw_scenes；缺失时回退到视频轨 clip 的
        metadata（title/name/description）。
        """
        scenes: list[dict] = []
        plan = input_data.production_plan or {}
        for key in ("scenes", "raw_scenes"):
            raw = plan.get(key) or []
            if not isinstance(raw, list):
                continue
            for i, s in enumerate(raw):
                if not isinstance(s, dict):
                    continue
                item: dict[str, Any] = {
                    "index": i,
                    "title": str(s.get("title") or "")[:200],
                    "description": str(s.get("description") or "")[:500],
                }
                if s.get("emotion"):
                    item["emotion"] = str(s["emotion"])[:100]
                if item["title"] or item["description"]:
                    scenes.append(item)
        if scenes:
            return scenes
        for t in timeline.tracks:
            if t.kind != ClipKind.VIDEO:
                continue
            for c in t.clips:
                meta = getattr(c, "metadata", {}) or {}
                title = str(meta.get("title") or meta.get("name") or "")[:200]
                desc = str(meta.get("description") or "")[:500]
                if title or desc:
                    scenes.append({
                        "index": len(scenes),
                        "title": title,
                        "description": desc,
                    })
            if scenes:
                break
        return scenes

    async def _llm_match_bgm(
        self,
        scenes_emotions: list[dict],
        bgm_slots: dict,
        pipeline_id: str = "",
        category_id: str = "",
    ) -> dict:
        """按场景情绪调用 LLM 推荐 BGM 槽位分配（风格 + 音量包络 + 停顿设计）。

        与 structure_agent._enrich_scene_animations 相同的 LLM 调用模式
        （LLMService.structured_output + 输出 schema + pipeline_id 追踪）。

        返回 {"allocations": [{"slot", "style", "volume_envelope", "pause_design"}]}；
        未配置 API key / 输入为空 / LLM 失败 / 输出非法 → 一律返回 {}，
        由调用方回退 `_match_bgm_slot` 规则（管线在 LLM 不可用时仍可运行）。
        """
        if not scenes_emotions or not bgm_slots:
            return {}
        # M2-BE-3：优先经语义能力 `bgm_match` 交由插件匹配（无插件时优雅降级继续原有路径）
        try:
            cap_res = await self.call_tool(
                "bgm_match",
                scenes=scenes_emotions,
                bgm_slots=bgm_slots,
            )
            if cap_res.status == "success" and isinstance(cap_res.output, dict):
                assigns = cap_res.output.get("assignments") or {}
                if assigns and not (settings.llm_api_key or settings.llm_flash_api_key):
                    return {
                        "allocations": [
                            {"scene_id": sid, "slot": slot, "source": "bgm_match_plugin"}
                            for sid, slot in assigns.items()
                        ]
                    }
        except Exception:
            pass
        if not (settings.llm_api_key or settings.llm_flash_api_key):
            return {}
        slot_keys = [str(k) for k in bgm_slots.keys()]
        try:
            scenes_text = "\n".join(
                f"场景{s.get('index', i)}: 标题={s.get('title', '')} | "
                f"描述={s.get('description', '')}"
                + (f" | 情绪={s.get('emotion')}" if s.get("emotion") else "")
                for i, s in enumerate(scenes_emotions)
            )
            system_prompt = safe_builder("build_bgm_match_system")(slot_keys)
            # V1/V15：类型身份 + 音频/字幕两阶段规范（音频 Agent 同时管字幕生成）
            from clipwright.services.type_prompts import compose_many as compose_type_prompts

            system_prompt = compose_type_prompts(
                system_prompt, category_id, ("audio", "subtitle")
            )
            user_prompt = (
                f"以下是 {len(scenes_emotions)} 个分镜场景（含标题/描述/情绪），"
                f"请为各 BGM 槽位推荐风格与包络：\n\n{scenes_text}"
            )
            result = await self.llm_or_fallback(lambda: self._llm.structured_output(system_prompt=system_prompt, user_prompt=user_prompt, output_schema={
                    "type": "object",
                    "properties": {
                        "allocations": {
                            "type": "array",
                            "items": {
                                "type": "object",
                                "properties": {
                                    "slot": {"type": "string"},
                                    "style": {"type": "string"},
                                    "volume_envelope": {
                                        "type": "array",
                                        "items": {
                                            "type": "object",
                                            "properties": {
                                                "t": {"type": "number"},
                                                "v": {"type": "number"},
                                            },
                                            "required": ["t", "v"],
                                        },
                                    },
                                    "pause_design": {
                                        "type": "object",
                                        "properties": {
                                            "pause_before_sec": {"type": "number"},
                                            "pause_after_sec": {"type": "number"},
                                        },
                                    },
                                },
                                "required": ["slot"],
                            },
                        },
                    },
                    "required": ["allocations"],
                },
                pipeline_id=pipeline_id), fallback=None, retries=2)
            return self._sanitize_allocations(result, slot_keys)
        except Exception as e:
            logger.warning("AudioAgent: LLM BGM 匹配失败，回退规则: %s", e)
            return {}

    @staticmethod
    def _sanitize_allocations(result: Any, slot_keys: list[str]) -> dict:
        """校验并归一化 LLM 返回的 allocations（防误导性/畸形输出）。

        非法槽位、非法类型、越界数值一律丢弃；全部非法时返回 {}。
        """
        if not isinstance(result, dict):
            return {}
        raw = result.get("allocations")
        if not isinstance(raw, list):
            return {}
        ok: list[dict[str, Any]] = []
        seen: set[str] = set()
        for a in raw:
            if not isinstance(a, dict):
                continue
            slot = a.get("slot")
            if not isinstance(slot, str) or slot not in slot_keys or slot in seen:
                continue
            seen.add(slot)
            entry: dict[str, Any] = {"slot": slot}
            style = a.get("style")
            if isinstance(style, str) and style.strip():
                entry["style"] = style.strip()[:200]
            env = a.get("volume_envelope")
            if isinstance(env, list) and len(env) >= 2:
                pts = []
                for p in env:
                    if not isinstance(p, dict):
                        continue
                    t, v = p.get("t"), p.get("v")
                    if (
                        isinstance(t, (int, float)) and not isinstance(t, bool)
                        and isinstance(v, (int, float)) and not isinstance(v, bool)
                    ):
                        pts.append({
                            "t": max(0.0, min(1.0, float(t))),
                            "v": max(0.0, min(1.0, float(v))),
                        })
                if len(pts) >= 2:
                    pts.sort(key=lambda p: p["t"])
                    entry["volume_envelope"] = pts
            pause = a.get("pause_design")
            if isinstance(pause, dict):
                p_entry = {}
                for key in ("pause_before_sec", "pause_after_sec"):
                    val = pause.get(key)
                    if (
                        isinstance(val, (int, float)) and not isinstance(val, bool)
                        and val >= 0
                    ):
                        p_entry[key] = float(val)
                if p_entry:
                    entry["pause_design"] = p_entry
            if len(entry) > 1:  # 仅保留至少携带一项增强的分配（防空壳误导）
                ok.append(entry)
        if not ok:
            return {}
        return {"allocations": ok}

    @staticmethod
    def _allocation_for_clip(
        alloc: dict, clip_start: float, total_duration: float, bgm_slots: dict
    ) -> dict | None:
        """取 clip 时间位置命中的 LLM 分配项。

        槽位归属仍由 `_match_bgm_slot` 规则决定（时间进度分界不变），
        LLM 只提供该槽位的风格/包络/停顿增强。
        """
        if not alloc or not isinstance(alloc, dict):
            return None
        slot = AudioAgent._match_bgm_slot(clip_start, total_duration, bgm_slots)
        for a in alloc.get("allocations", []):
            if isinstance(a, dict) and a.get("slot") == slot:
                return a
        return None


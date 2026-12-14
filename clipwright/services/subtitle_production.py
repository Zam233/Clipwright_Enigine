"""全链路字幕与章节生产服务（Engine 层核心编排 + 惰性生成/永久留存状态机）。

核心不变量：
1. 规划书阶段关闭的项（enabled=False / bilingual_lang="off" / keyword_highlight=False 等）
   在初始生产阶段严禁触发 LLM/插件生成（0 开销）；
2. 编辑器开启未生成项时实时按需调用语义能力插件生成，并永久落盘在 Timeline；
3. 已生成项关闭后仅修改配置位（预览隐藏、烧录跳过），绝不删除底层字幕/多语种译文/关键词/词级时间戳/章节数据；
4. 关闭后再次打开直接命中永久缓存（0 次二次 LLM 调用）；若期间仅修改了 K 条原字幕正文，
   仅对那 K 条脏条目做增量补齐；多语种按 `metadata.bilingual[lang]` 独立永久缓存；
5. 所有字幕能力经 `clipwright.tool.capabilities.resolve` 调度插件，缺失时抛结构化
   `SubtitleCapabilityUnavailableError`（HTTP 503 `capability_missing`）。
"""

from __future__ import annotations

import asyncio
import datetime
import re
import uuid
from dataclasses import dataclass, field
from typing import Any, Optional

from clipwright.config import logger
from clipwright.schema.subtitle import (
    ChapterItem,
    ChapterProductionConfig,
    SubtitleFeatureRecord,
    SubtitleFeatureState,
    SubtitleProductionConfig,
    caption_text_hash,
)
from clipwright.schema.timeline import Clip, ClipKind, Timeline, Track
from clipwright.schema.tool import ToolStatus
from clipwright.services.subtitle import SubtitleCapabilityUnavailableError

_ENSURE_LOCKS: dict[tuple[str, str, str], asyncio.Lock] = {}
_VALID_BILINGUAL_LANGS = ("en", "ja", "ko", "es")


def _now_iso() -> str:
    return datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds")


def _get_lock(project_id: str, feature: str, lang: str = "") -> asyncio.Lock:
    key = (str(project_id or "_anon"), str(feature), str(lang or ""))
    lock = _ENSURE_LOCKS.get(key)
    if lock is None:
        lock = asyncio.Lock()
        _ENSURE_LOCKS[key] = lock
    return lock


def should_generate_subtitle_feature(plan: Optional[dict[str, Any]], feature: str) -> bool:
    """规划书门控：判断初始生产管线是否应生成指定字幕/章节特性（关则 0 开销跳过）。"""
    if not isinstance(plan, dict):
        return feature == "subtitles"
    sub = plan.get("subtitle_config") if isinstance(plan.get("subtitle_config"), dict) else {}
    chap = plan.get("chapter_config") if isinstance(plan.get("chapter_config"), dict) else {}
    if feature == "subtitles":
        return bool(sub.get("enabled", True))
    if feature == "bilingual":
        return bool(sub.get("enabled", True)) and str(sub.get("bilingual_lang") or "off").lower() in _VALID_BILINGUAL_LANGS
    if feature == "keyword_highlight":
        return bool(sub.get("enabled", True)) and bool(sub.get("keyword_highlight", False))
    if feature == "word_highlight":
        return bool(sub.get("enabled", True)) and bool(sub.get("word_highlight", False))
    if feature == "chapters":
        return bool(chap.get("chapter_tag_enabled", False)) or bool(chap.get("chapter_card_enabled", True))
    return False


def get_or_create_caption_track(timeline: Timeline) -> Track:
    for tr in timeline.tracks:
        if str(tr.kind).lower() == ClipKind.CAPTION.value:
            return tr
    track = Track(
        id=f"track_caption_{uuid.uuid4().hex[:6]}",
        name="字幕轨",
        kind=ClipKind.CAPTION.value,
        index=len(timeline.tracks),
        clips=[],
    )
    timeline.tracks.append(track)
    return track


def iter_caption_clips(timeline: Timeline) -> list[Clip]:
    clips: list[Clip] = []
    for tr in timeline.tracks:
        for c in tr.clips:
            if str(c.kind).lower() == ClipKind.CAPTION.value or str(tr.kind).lower() == ClipKind.CAPTION.value:
                clips.append(c)
    clips.sort(key=lambda c: (float(c.start_sec), c.id))
    return clips


def _estimate_word_timings(text: str, start_sec: float, duration_sec: float) -> list[dict[str, Any]]:
    raw = str(text or "").strip()
    if not raw:
        return []
    tokens = re.findall(r"[A-Za-z0-9_'-]+|[\u4e00-\u9fff]|[^\s]", raw)
    if not tokens:
        return []
    total_w = sum(max(1, len(t)) for t in tokens)
    dur = max(0.2, float(duration_sec or 0.5))
    cursor = float(start_sec or 0.0)
    out: list[dict[str, Any]] = []
    for tok in tokens:
        span = dur * (max(1, len(tok)) / total_w)
        end = cursor + span
        out.append({"word": tok, "start_sec": round(cursor, 3), "end_sec": round(end, 3)})
        cursor = end
    return out


def _resolve_required_tool(capability: str):
    from clipwright.tool import capabilities

    tool = capabilities.resolve(capability)
    if tool is None:
        raise SubtitleCapabilityUnavailableError(
            capability,
            f"字幕能力 `{capability}` 不可用（请到「插件管理」启用对应字幕插件后重试）",
        )
    return tool


def _extract_tool_output(res: Any, capability: str) -> dict[str, Any]:
    if isinstance(res, dict):
        if res.get("success") is False:
            raise RuntimeError(str(res.get("error") or f"{capability} 执行失败"))
        return res
    status = getattr(res, "status", None)
    if status != ToolStatus.SUCCESS and str(status).lower() != "success":
        raise RuntimeError(str(getattr(res, "error", "") or f"{capability} 执行失败"))
    return dict(getattr(res, "output", None) or {})


@dataclass
class EnsureFeatureResult:
    feature: str
    status: str  # "cached" | "generated" | "incremental_updated" | "skipped"
    updated_count: int = 0
    total_count: int = 0
    lang: str = ""
    source: str = ""
    llm_called: bool = False
    feature_state: dict[str, Any] = field(default_factory=dict)


async def ensure_subtitle_feature(
    timeline: Timeline,
    *,
    project_id: str = "",
    feature: str,
    lang: str = "",
    force: bool = False,
    script_text: str = "",
    audio_path: str = "",
    plan: Optional[dict[str, Any]] = None,
) -> EnsureFeatureResult:
    """核心状态机：按需生成单个字幕/章节特性并永久留存，已命中缓存时 0 次二次生成。"""
    feat = str(feature or "").strip().lower()
    norm_lang = str(lang or "").strip().lower()
    lock = _get_lock(project_id, feat, norm_lang)

    async with lock:
        state: SubtitleFeatureState = timeline.subtitle_feature_state

        # 1) 基础字幕轨生成
        if feat == "subtitles":
            existing = iter_caption_clips(timeline)
            if existing and not force:
                if state.subtitles.status != "ready":
                    state.subtitles = SubtitleFeatureRecord(
                        status="ready",
                        generated_at=state.subtitles.generated_at or _now_iso(),
                        count=len(existing),
                        source=state.subtitles.source or "existing",
                    )
                return EnsureFeatureResult(
                    feature="subtitles",
                    status="cached",
                    updated_count=0,
                    total_count=len(existing),
                    source=state.subtitles.source or "existing",
                    llm_called=False,
                    feature_state=state.model_dump(mode="json"),
                )

            segments: list[dict[str, Any]] = []
            gen_source = "subtitle_segment"
            if audio_path:
                from clipwright.tool import capabilities

                stt_tool = capabilities.resolve("subtitle_transcribe") or capabilities.resolve("transcribe")
                if stt_tool is not None:
                    raw = await stt_tool.execute(audio_path=audio_path)
                    out = _extract_tool_output(raw, "subtitle_transcribe")
                    segments = list(out.get("segments") or out.get("clips") or [])
                    gen_source = "subtitle_transcribe"
            if not segments:
                src_text = str(script_text or "").strip()
                if not src_text and isinstance(plan, dict):
                    parts = [
                        str(sc.get("narration") or sc.get("text") or sc.get("description") or "").strip()
                        for sc in (plan.get("scenes") or [])
                        if isinstance(sc, dict)
                    ]
                    src_text = "\n".join(p for p in parts if p)
                if not src_text:
                    return EnsureFeatureResult(
                        feature="subtitles",
                        status="skipped",
                        updated_count=0,
                        total_count=0,
                        source="empty_input",
                        feature_state=state.model_dump(mode="json"),
                    )
                seg_tool = _resolve_required_tool("subtitle_segment")
                raw = await seg_tool.execute(
                    text=src_text,
                    total_duration_sec=float(timeline.total_duration_sec or timeline.duration_sec or 0.0),
                    max_chars_per_line=int(timeline.subtitle_config.max_chars_per_line),
                )
                out = _extract_tool_output(raw, "subtitle_segment")
                segments = list(out.get("segments") or [])

            track = get_or_create_caption_track(timeline)
            new_clips: list[Clip] = []
            for idx, seg in enumerate(segments):
                txt = str(seg.get("text") or "").strip()
                if not txt:
                    continue
                s = max(0.0, float(seg.get("start_sec", 0.0) or 0.0))
                e = float(seg.get("end_sec", s + 1.5) or (s + 1.5))
                dur = max(0.2, e - s)
                meta: dict[str, Any] = {"source_text_hash": caption_text_hash(txt)}
                if isinstance(seg.get("words"), list) and seg["words"]:
                    meta["words"] = list(seg["words"])
                new_clips.append(
                    Clip(
                        id=f"cap_{uuid.uuid4().hex[:8]}_{idx}",
                        kind=ClipKind.CAPTION.value,
                        asset_id="caption_generated",
                        track_id=track.id,
                        start_sec=round(s, 3),
                        duration_sec=round(dur, 3),
                        text=txt,
                        metadata=meta,
                    )
                )
            track.clips = new_clips
            state.subtitles = SubtitleFeatureRecord(
                status="ready",
                generated_at=_now_iso(),
                count=len(new_clips),
                source=gen_source,
            )
            return EnsureFeatureResult(
                feature="subtitles",
                status="generated",
                updated_count=len(new_clips),
                total_count=len(new_clips),
                source=gen_source,
                llm_called=True,
                feature_state=state.model_dump(mode="json"),
            )

        # 2) 双语翻译（按语种分桶永久缓存 + 脏条目增量翻译）
        if feat == "bilingual":
            if norm_lang not in _VALID_BILINGUAL_LANGS:
                return EnsureFeatureResult(
                    feature="bilingual",
                    status="skipped",
                    lang=norm_lang,
                    feature_state=state.model_dump(mode="json"),
                )
            clips = iter_caption_clips(timeline)
            dirty: list[Clip] = []
            for c in clips:
                txt = str(c.text or "").strip()
                if not txt:
                    continue
                meta = dict(c.metadata or {})
                cur_hash = caption_text_hash(txt)
                meta["source_text_hash"] = cur_hash
                c.metadata = meta
                bi_map = meta.get("bilingual") if isinstance(meta.get("bilingual"), dict) else {}
                hash_map = meta.get("bilingual_hashes") if isinstance(meta.get("bilingual_hashes"), dict) else {}
                has_valid = bool(str(bi_map.get(norm_lang) or "").strip()) and (
                    hash_map.get(norm_lang) in (None, "", cur_hash)
                )
                if force or not has_valid:
                    dirty.append(c)

            if not dirty:
                rec = state.bilingual.get(norm_lang)
                if rec is None or rec.status != "ready":
                    state.bilingual[norm_lang] = SubtitleFeatureRecord(
                        status="ready",
                        generated_at=_now_iso(),
                        count=len(clips),
                        source="cache",
                    )
                return EnsureFeatureResult(
                    feature="bilingual",
                    status="cached",
                    updated_count=0,
                    total_count=len(clips),
                    lang=norm_lang,
                    source="cache",
                    llm_called=False,
                    feature_state=state.model_dump(mode="json"),
                )

            tr_tool = _resolve_required_tool("subtitle_translate")
            payload_items = [{"id": c.id, "text": str(c.text or "").strip()} for c in dirty]
            raw = await tr_tool.execute(items=payload_items, target_lang=norm_lang)
            out = _extract_tool_output(raw, "subtitle_translate")
            translations = dict(out.get("translations") or {})

            updated = 0
            for c in dirty:
                tr_text = str(translations.get(c.id) or "").strip()
                if not tr_text:
                    continue
                meta = dict(c.metadata or {})
                bi_map = dict(meta.get("bilingual") or {})
                hash_map = dict(meta.get("bilingual_hashes") or {})
                bi_map[norm_lang] = tr_text
                hash_map[norm_lang] = caption_text_hash(str(c.text or ""))
                meta["bilingual"] = bi_map
                meta["bilingual_hashes"] = hash_map
                c.metadata = meta
                updated += 1

            was_ready = bool(state.bilingual.get(norm_lang) and state.bilingual[norm_lang].status == "ready")
            state.bilingual[norm_lang] = SubtitleFeatureRecord(
                status="ready",
                generated_at=_now_iso(),
                count=len(clips),
                source="subtitle_translate",
            )
            return EnsureFeatureResult(
                feature="bilingual",
                status="incremental_updated" if (was_ready and not force and updated < len(clips)) else "generated",
                updated_count=updated,
                total_count=len(clips),
                lang=norm_lang,
                source="subtitle_translate",
                llm_called=True,
                feature_state=state.model_dump(mode="json"),
            )

        # 3) 关键词高亮（LLM 批量标注 + 永久留存 + 脏条目增量补齐）
        if feat == "keyword_highlight":
            clips = iter_caption_clips(timeline)
            dirty = []
            for c in clips:
                txt = str(c.text or "").strip()
                if not txt:
                    continue
                meta = dict(c.metadata or {})
                cur_hash = caption_text_hash(txt)
                meta["source_text_hash"] = cur_hash
                c.metadata = meta
                has_valid = ("keywords" in meta) and (meta.get("keywords_hash") in (None, "", cur_hash))
                if force or not has_valid:
                    dirty.append(c)

            if not dirty:
                if state.keyword_highlight.status != "ready":
                    state.keyword_highlight = SubtitleFeatureRecord(
                        status="ready",
                        generated_at=_now_iso(),
                        count=len(clips),
                        source="cache",
                    )
                return EnsureFeatureResult(
                    feature="keyword_highlight",
                    status="cached",
                    updated_count=0,
                    total_count=len(clips),
                    source="cache",
                    llm_called=False,
                    feature_state=state.model_dump(mode="json"),
                )

            kw_tool = _resolve_required_tool("subtitle_keyword_highlight")
            raw = await kw_tool.execute(
                items=[{"id": c.id, "text": str(c.text or "").strip()} for c in dirty],
                max_per_item=2,
            )
            out = _extract_tool_output(raw, "subtitle_keyword_highlight")
            kw_by_id = dict(out.get("keywords_by_id") or {})

            updated = 0
            for c in dirty:
                meta = dict(c.metadata or {})
                meta["keywords"] = list(kw_by_id.get(c.id) or [])
                meta["keywords_hash"] = caption_text_hash(str(c.text or ""))
                c.metadata = meta
                updated += 1

            was_ready = state.keyword_highlight.status == "ready"
            state.keyword_highlight = SubtitleFeatureRecord(
                status="ready",
                generated_at=_now_iso(),
                count=len(clips),
                source="subtitle_keyword_highlight",
            )
            return EnsureFeatureResult(
                feature="keyword_highlight",
                status="incremental_updated" if (was_ready and not force and updated < len(clips)) else "generated",
                updated_count=updated,
                total_count=len(clips),
                source="subtitle_keyword_highlight",
                llm_called=True,
                feature_state=state.model_dump(mode="json"),
            )

        # 4) 逐字高亮（词级时间戳补齐与永久留存）
        if feat == "word_highlight":
            clips = iter_caption_clips(timeline)
            dirty = []
            for c in clips:
                txt = str(c.text or "").strip()
                if not txt:
                    continue
                meta = dict(c.metadata or {})
                has_words = isinstance(meta.get("words"), list) and len(meta["words"]) > 0
                if force or not has_words:
                    dirty.append(c)

            if not dirty:
                if state.word_highlight.status != "ready":
                    state.word_highlight = SubtitleFeatureRecord(
                        status="ready",
                        generated_at=_now_iso(),
                        count=len(clips),
                        source="cache",
                    )
                return EnsureFeatureResult(
                    feature="word_highlight",
                    status="cached",
                    updated_count=0,
                    total_count=len(clips),
                    source="cache",
                    llm_called=False,
                    feature_state=state.model_dump(mode="json"),
                )

            source = "estimated"
            from clipwright.tool import capabilities

            align_tool = capabilities.resolve("subtitle_align")
            if align_tool is not None:
                try:
                    seg_payload = [
                        {
                            "clip_id": c.id,
                            "start_sec": c.start_sec,
                            "end_sec": c.start_sec + c.duration_sec,
                            "text": str(c.text or ""),
                            "words": (c.metadata or {}).get("words") or [],
                        }
                        for c in dirty
                    ]
                    raw = await align_tool.execute(segments=seg_payload)
                    out = _extract_tool_output(raw, "subtitle_align")
                    aligned_list = list(out.get("segments") or [])
                    if len(aligned_list) == len(dirty):
                        source = "subtitle_align"
                        for c, a_seg in zip(dirty, aligned_list):
                            meta = dict(c.metadata or {})
                            words = a_seg.get("words")
                            meta["words"] = (
                                list(words)
                                if isinstance(words, list) and words
                                else _estimate_word_timings(str(c.text or ""), c.start_sec, c.duration_sec)
                            )
                            c.metadata = meta
                except Exception as exc:  # noqa: BLE001 — 对齐失败平滑退回字符权重估算
                    logger.debug("word_highlight: subtitle_align 回落估算: %s", exc)

            for c in dirty:
                meta = dict(c.metadata or {})
                if not (isinstance(meta.get("words"), list) and meta["words"]):
                    meta["words"] = _estimate_word_timings(str(c.text or ""), c.start_sec, c.duration_sec)
                    c.metadata = meta

            state.word_highlight = SubtitleFeatureRecord(
                status="ready",
                generated_at=_now_iso(),
                count=len(clips),
                source=source,
            )
            return EnsureFeatureResult(
                feature="word_highlight",
                status="generated",
                updated_count=len(dirty),
                total_count=len(clips),
                source=source,
                llm_called=False,
                feature_state=state.model_dump(mode="json"),
            )

        # 5) 章节列表生成与留存
        if feat == "chapters":
            existing_ch = list(timeline.chapter_config.chapters or [])
            if existing_ch and not force:
                if state.chapters.status != "ready":
                    state.chapters = SubtitleFeatureRecord(
                        status="ready",
                        generated_at=_now_iso(),
                        count=len(existing_ch),
                        source="cache",
                    )
                return EnsureFeatureResult(
                    feature="chapters",
                    status="cached",
                    updated_count=0,
                    total_count=len(existing_ch),
                    source="cache",
                    llm_called=False,
                    feature_state=state.model_dump(mode="json"),
                )

            chapters = _derive_chapters(timeline, plan=plan)
            timeline.chapter_config.chapters = chapters
            state.chapters = SubtitleFeatureRecord(
                status="ready",
                generated_at=_now_iso(),
                count=len(chapters),
                source="derived",
            )
            return EnsureFeatureResult(
                feature="chapters",
                status="generated",
                updated_count=len(chapters),
                total_count=len(chapters),
                source="derived",
                llm_called=False,
                feature_state=state.model_dump(mode="json"),
            )

        raise ValueError(f"未知字幕/章节特性: {feature}")


def _derive_chapters(timeline: Timeline, *, plan: Optional[dict[str, Any]] = None) -> list[ChapterItem]:
    chapters: list[ChapterItem] = []
    if timeline.scenes:
        for idx, sc in enumerate(timeline.scenes):
            chapters.append(
                ChapterItem(
                    id=f"ch_{sc.scene_id or idx + 1}",
                    scene_id=sc.scene_id,
                    index=idx,
                    title=sc.title or f"章节 {idx + 1}",
                    start_sec=round(float(sc.start_sec), 3),
                    end_sec=round(max(float(sc.end_sec), float(sc.start_sec) + 0.5), 3),
                )
            )
        return chapters
    if isinstance(plan, dict) and isinstance(plan.get("scenes"), list) and plan["scenes"]:
        cursor = 0.0
        for idx, sc in enumerate(plan["scenes"]):
            if not isinstance(sc, dict):
                continue
            dur = max(1.0, float(sc.get("duration_sec", 10.0) or 10.0))
            sid = str(sc.get("scene_id") or sc.get("id") or f"A{idx + 1:02d}")
            chapters.append(
                ChapterItem(
                    id=f"ch_{sid}",
                    scene_id=sid,
                    index=idx,
                    title=str(sc.get("title") or sc.get("name") or f"章节 {idx + 1}"),
                    start_sec=round(cursor, 3),
                    end_sec=round(cursor + dur, 3),
                )
            )
            cursor += dur
        return chapters
    total = float(timeline.total_duration_sec or timeline.duration_sec or 0.0)
    if total > 0:
        chapters.append(ChapterItem(id="ch_1", scene_id="A01", index=0, title="开篇", start_sec=0.0, end_sec=round(total, 3)))
    return chapters


async def apply_subtitle_and_chapter_config(
    timeline: Timeline,
    *,
    project_id: str = "",
    subtitle_patch: Optional[dict[str, Any]] = None,
    chapter_patch: Optional[dict[str, Any]] = None,
    auto_ensure: bool = True,
    force_regenerate: bool = False,
    script_text: str = "",
    audio_path: str = "",
    plan: Optional[dict[str, Any]] = None,
) -> dict[str, Any]:
    """更新全局字幕/章节配置；开启未生成项时按需触发惰性生成，关闭时永久留存数据。"""
    if isinstance(subtitle_patch, dict) and subtitle_patch:
        merged_sub = {**timeline.subtitle_config.model_dump(mode="json"), **subtitle_patch}
        timeline.subtitle_config = SubtitleProductionConfig.model_validate(merged_sub)
    if isinstance(chapter_patch, dict) and chapter_patch:
        merged_ch = {**timeline.chapter_config.model_dump(mode="json"), **chapter_patch}
        timeline.chapter_config = ChapterProductionConfig.model_validate(merged_ch)

    ensured: list[dict[str, Any]] = []
    if auto_ensure:
        sub = timeline.subtitle_config
        chap = timeline.chapter_config
        if sub.enabled:
            r = await ensure_subtitle_feature(
                timeline,
                project_id=project_id,
                feature="subtitles",
                force=force_regenerate and bool(subtitle_patch and "enabled" in subtitle_patch),
                script_text=script_text,
                audio_path=audio_path,
                plan=plan,
            )
            ensured.append({"feature": r.feature, "status": r.status, "updated_count": r.updated_count, "llm_called": r.llm_called})
        if sub.enabled and sub.bilingual_lang != "off":
            r = await ensure_subtitle_feature(
                timeline,
                project_id=project_id,
                feature="bilingual",
                lang=sub.bilingual_lang,
                force=force_regenerate,
            )
            ensured.append({"feature": r.feature, "lang": r.lang, "status": r.status, "updated_count": r.updated_count, "llm_called": r.llm_called})
        if sub.enabled and sub.keyword_highlight:
            r = await ensure_subtitle_feature(
                timeline,
                project_id=project_id,
                feature="keyword_highlight",
                force=force_regenerate,
            )
            ensured.append({"feature": r.feature, "status": r.status, "updated_count": r.updated_count, "llm_called": r.llm_called})
        if sub.enabled and sub.word_highlight:
            r = await ensure_subtitle_feature(
                timeline,
                project_id=project_id,
                feature="word_highlight",
                force=force_regenerate,
            )
            ensured.append({"feature": r.feature, "status": r.status, "updated_count": r.updated_count, "llm_called": r.llm_called})
        if chap.chapter_tag_enabled or chap.chapter_card_enabled:
            if not chap.chapters or force_regenerate:
                r = await ensure_subtitle_feature(
                    timeline,
                    project_id=project_id,
                    feature="chapters",
                    force=force_regenerate,
                    plan=plan,
                )
                ensured.append({"feature": r.feature, "status": r.status, "updated_count": r.updated_count, "llm_called": r.llm_called})

    return {
        "subtitle_config": timeline.subtitle_config.model_dump(mode="json"),
        "chapter_config": timeline.chapter_config.model_dump(mode="json"),
        "feature_state": timeline.subtitle_feature_state.model_dump(mode="json"),
        "ensured_actions": ensured,
    }


def _select_scoped_captions(timeline: Timeline, scope: Optional[dict[str, Any]] = None) -> list[Clip]:
    clips = iter_caption_clips(timeline)
    if not isinstance(scope, dict) or not scope:
        return clips
    clip_ids = set(str(x) for x in (scope.get("clip_ids") or []) if x)
    scene_ids = set(str(x) for x in (scope.get("scene_ids") or []) if x)
    start_sec = scope.get("start_sec")
    end_sec = scope.get("end_sec")
    out: list[Clip] = []
    for c in clips:
        if clip_ids and c.id not in clip_ids:
            continue
        if scene_ids and str(c.scene_id or "") not in scene_ids:
            continue
        if start_sec is not None and (c.start_sec + c.duration_sec) < float(start_sec):
            continue
        if end_sec is not None and c.start_sec > float(end_sec):
            continue
        out.append(c)
    return out


_ALLOWED_STYLE_FIELDS = frozenset({
    "font", "font_size", "font_color", "font_weight", "font_italic",
    "letter_spacing", "text_align", "stroke_width", "stroke_color",
    "shadow_x", "shadow_y", "shadow_color", "shadow_blur", "glow_color", "glow_width",
})


def batch_edit_captions(
    timeline: Timeline,
    *,
    scope: Optional[dict[str, Any]] = None,
    find_replace: Optional[dict[str, Any]] = None,
    style_patch: Optional[dict[str, Any]] = None,
    shift_ms: int = 0,
    merge_ids: Optional[list[str]] = None,
    edits: Optional[list[dict[str, Any]]] = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """事务化批量编辑字幕片段（改样式、查找替换、时间偏移、合并短句、逐条编辑）。"""
    targets = _select_scoped_captions(timeline, scope)
    hit_count = 0
    matches: list[dict[str, Any]] = []
    updated_ids: set[str] = set()

    # 1) 查找与替换
    if isinstance(find_replace, dict) and str(find_replace.get("find") or ""):
        needle = str(find_replace["find"])
        repl = str(find_replace.get("replace") or "")
        use_regex = bool(find_replace.get("regex", False))
        case_sensitive = bool(find_replace.get("case_sensitive", False))
        include_bilingual = bool(find_replace.get("include_bilingual", False))
        flags = 0 if case_sensitive else re.IGNORECASE
        pattern = re.compile(needle if use_regex else re.escape(needle), flags)

        for c in targets:
            orig = str(c.text or "")
            new_txt, n = pattern.subn(repl, orig)
            if n > 0:
                hit_count += n
                matches.append({"clip_id": c.id, "field": "text", "before": orig, "after": new_txt, "count": n})
                if not dry_run:
                    c.text = new_txt
                    meta = dict(c.metadata or {})
                    meta["source_text_hash"] = caption_text_hash(new_txt)
                    c.metadata = meta
                    updated_ids.add(c.id)
            if include_bilingual and isinstance(c.metadata, dict) and isinstance(c.metadata.get("bilingual"), dict):
                bi_map = dict(c.metadata["bilingual"])
                bi_changed = False
                for lang_k, bi_val in list(bi_map.items()):
                    b_orig = str(bi_val or "")
                    b_new, bn = pattern.subn(repl, b_orig)
                    if bn > 0:
                        hit_count += bn
                        matches.append({"clip_id": c.id, "field": f"bilingual:{lang_k}", "before": b_orig, "after": b_new, "count": bn})
                        bi_map[lang_k] = b_new
                        bi_changed = True
                if bi_changed and not dry_run:
                    meta = dict(c.metadata or {})
                    meta["bilingual"] = bi_map
                    c.metadata = meta
                    updated_ids.add(c.id)

    # 2) 批量样式覆写 / 清除
    if isinstance(style_patch, dict) and style_patch:
        reset_global = bool(style_patch.get("reset_to_global", False))
        for c in targets:
            if dry_run:
                updated_ids.add(c.id)
                continue
            if reset_global:
                for field_name in _ALLOWED_STYLE_FIELDS:
                    setattr(c, field_name, None)
                meta = dict(c.metadata or {})
                meta.pop("style_overrides", None)
                c.metadata = meta
                updated_ids.add(c.id)
            else:
                for k, v in style_patch.items():
                    if k in _ALLOWED_STYLE_FIELDS:
                        setattr(c, k, v)
                updated_ids.add(c.id)

    # 3) 整体时间偏移（±ms）
    if shift_ms:
        delta_sec = float(shift_ms) / 1000.0
        for c in targets:
            if not dry_run:
                c.start_sec = round(max(0.0, float(c.start_sec) + delta_sec), 3)
            updated_ids.add(c.id)

    # 4) 逐条编辑（正文 / 译文 / 关键词 / 时长 / 开关）
    if isinstance(edits, list) and edits:
        by_id = {c.id: c for c in iter_caption_clips(timeline)}
        for ed in edits:
            if not isinstance(ed, dict):
                continue
            cid = str(ed.get("clip_id") or "")
            c = by_id.get(cid)
            if c is None:
                continue
            if not dry_run:
                if "text" in ed and ed["text"] is not None:
                    c.text = str(ed["text"])
                    meta = dict(c.metadata or {})
                    meta["source_text_hash"] = caption_text_hash(c.text)
                    c.metadata = meta
                if "start_sec" in ed and ed["start_sec"] is not None:
                    c.start_sec = max(0.0, float(ed["start_sec"]))
                if "duration_sec" in ed and ed["duration_sec"] is not None:
                    c.duration_sec = max(0.1, float(ed["duration_sec"]))
                if "enabled" in ed and ed["enabled"] is not None:
                    c.enabled = bool(ed["enabled"])
                if isinstance(ed.get("bilingual"), dict):
                    meta = dict(c.metadata or {})
                    bi_map = dict(meta.get("bilingual") or {})
                    bi_map.update({str(k): str(v) for k, v in ed["bilingual"].items()})
                    meta["bilingual"] = bi_map
                    c.metadata = meta
                if isinstance(ed.get("keywords"), list):
                    meta = dict(c.metadata or {})
                    meta["keywords"] = list(ed["keywords"])
                    meta["keywords_hash"] = caption_text_hash(str(c.text or ""))
                    c.metadata = meta
            updated_ids.add(cid)

    # 5) 合并相邻短句
    if isinstance(merge_ids, list) and len(merge_ids) >= 2 and not dry_run:
        id_set = set(str(x) for x in merge_ids)
        for tr in timeline.tracks:
            picked = [c for c in tr.clips if c.id in id_set]
            if len(picked) >= 2:
                picked.sort(key=lambda c: float(c.start_sec))
                first = picked[0]
                last_end = max(float(c.start_sec) + float(c.duration_sec) for c in picked)
                merged_text = "".join(str(c.text or "").strip() for c in picked)
                first.text = merged_text
                first.duration_sec = round(max(0.2, last_end - float(first.start_sec)), 3)
                meta = dict(first.metadata or {})
                meta["source_text_hash"] = caption_text_hash(merged_text)
                first.metadata = meta
                drop_ids = {c.id for c in picked[1:]}
                tr.clips = [c for c in tr.clips if c.id not in drop_ids]
                updated_ids.add(first.id)
                break

    return {
        "dry_run": bool(dry_run),
        "hit_count": hit_count,
        "updated_count": len(updated_ids),
        "updated_ids": sorted(updated_ids),
        "matches": matches[:200],
        "clips": [c.model_dump(mode="json") for c in iter_caption_clips(timeline)],
    }


async def proofread_timeline_captions(
    timeline: Timeline,
    *,
    reference_script: str = "",
    apply: bool = False,
) -> dict[str, Any]:
    """对照原稿执行错字校对（支持先预览 Diff 再一键应用）。"""
    clips = iter_caption_clips(timeline)
    if not clips or not str(reference_script or "").strip():
        return {"corrections": [], "applied_count": 0, "clips": [c.model_dump(mode="json") for c in clips]}
    tool = _resolve_required_tool("subtitle_proofread")
    segs = [
        {"clip_id": c.id, "start_sec": c.start_sec, "end_sec": c.start_sec + c.duration_sec, "text": str(c.text or "")}
        for c in clips
    ]
    raw = await tool.execute(segments=segs, reference_script=reference_script)
    out = _extract_tool_output(raw, "subtitle_proofread")
    corrections = list(out.get("corrections") or [])
    applied_count = 0
    if apply and corrections:
        by_id = {c.id: c for c in clips}
        for corr in corrections:
            cid = str(corr.get("clip_id") or "")
            idx = corr.get("index")
            target = by_id.get(cid) if cid else (clips[idx] if isinstance(idx, int) and 0 <= idx < len(clips) else None)
            if target is not None and corr.get("after"):
                target.text = str(corr["after"])
                meta = dict(target.metadata or {})
                meta["source_text_hash"] = caption_text_hash(target.text)
                target.metadata = meta
                applied_count += 1
    return {
        "corrections": corrections,
        "applied_count": applied_count,
        "clips": [c.model_dump(mode="json") for c in iter_caption_clips(timeline)],
    }


async def sync_plan_enabled_features(
    timeline: Timeline,
    *,
    project_id: str,
    plan: Optional[dict[str, Any]] = None,
    script_text: str = "",
    audio_path: str = "",
) -> dict[str, Any]:
    """初始生产期严格按规划书开关执行：关闭项 0 调用并标 not_generated，开启项实时生成落盘。"""
    plan_dict = plan if isinstance(plan, dict) else {}
    sub_raw = plan_dict.get("subtitle_config")
    chap_raw = plan_dict.get("chapter_config")
    if isinstance(sub_raw, dict):
        timeline.subtitle_config = SubtitleProductionConfig.model_validate(
            {**timeline.subtitle_config.model_dump(mode="json"), **sub_raw}
        )
    if isinstance(chap_raw, dict):
        timeline.chapter_config = ChapterProductionConfig.model_validate(
            {**timeline.chapter_config.model_dump(mode="json"), **chap_raw}
        )

    actions: list[dict[str, Any]] = []
    skipped: list[str] = []

    sub_on = should_generate_subtitle_feature(plan_dict, "subtitles")
    if sub_on:
        if iter_caption_clips(timeline):
            timeline.subtitle_feature_state.subtitles = SubtitleFeatureRecord(
                status="ready",
                generated_at=_now_iso(),
                count=len(iter_caption_clips(timeline)),
                source="initial_pipeline",
            )
        else:
            try:
                r = await ensure_subtitle_feature(
                    timeline,
                    project_id=project_id,
                    feature="subtitles",
                    script_text=script_text,
                    audio_path=audio_path,
                    plan=plan_dict,
                )
                actions.append(r.to_dict())
            except Exception as exc:  # noqa: BLE001
                logger.warning("初始生产字幕生成跳过: %s", exc)
    else:
        timeline.subtitle_feature_state.subtitles = SubtitleFeatureRecord(status="not_generated")
        skipped.append("subtitles")

    bi_lang = str(timeline.subtitle_config.bilingual_lang or "off")
    if sub_on and bi_lang != "off" and should_generate_subtitle_feature(plan_dict, "bilingual"):
        try:
            r = await ensure_subtitle_feature(
                timeline, project_id=project_id, feature="bilingual", lang=bi_lang, plan=plan_dict,
            )
            actions.append(r.to_dict())
        except Exception as exc:  # noqa: BLE001
            logger.warning("初始生产双语字幕跳过(%s): %s", bi_lang, exc)
    else:
        skipped.append("bilingual")

    if sub_on and timeline.subtitle_config.keyword_highlight and should_generate_subtitle_feature(plan_dict, "keyword_highlight"):
        try:
            r = await ensure_subtitle_feature(
                timeline, project_id=project_id, feature="keyword_highlight", plan=plan_dict,
            )
            actions.append(r.to_dict())
        except Exception as exc:  # noqa: BLE001
            logger.warning("初始生产关键词高亮跳过: %s", exc)
    else:
        if timeline.subtitle_feature_state.keyword_highlight.status != "ready":
            timeline.subtitle_feature_state.keyword_highlight = SubtitleFeatureRecord(status="not_generated")
        skipped.append("keyword_highlight")

    if sub_on and timeline.subtitle_config.word_highlight and should_generate_subtitle_feature(plan_dict, "word_highlight"):
        try:
            r = await ensure_subtitle_feature(
                timeline, project_id=project_id, feature="word_highlight", audio_path=audio_path, plan=plan_dict,
            )
            actions.append(r.to_dict())
        except Exception as exc:  # noqa: BLE001
            logger.warning("初始生产逐字高亮跳过: %s", exc)
    else:
        if timeline.subtitle_feature_state.word_highlight.status != "ready":
            timeline.subtitle_feature_state.word_highlight = SubtitleFeatureRecord(status="not_generated")
        skipped.append("word_highlight")

    if should_generate_subtitle_feature(plan_dict, "chapters"):
        try:
            r = await ensure_subtitle_feature(
                timeline, project_id=project_id, feature="chapters", plan=plan_dict,
            )
            actions.append(r.to_dict())
        except Exception as exc:  # noqa: BLE001
            logger.warning("初始生产章节结构跳过: %s", exc)
    else:
        if timeline.subtitle_feature_state.chapters.status != "ready":
            timeline.subtitle_feature_state.chapters = SubtitleFeatureRecord(status="not_generated")
        skipped.append("chapters")

    return {"actions": actions, "skipped": skipped}


async def resegment_timeline_captions(
    timeline: Timeline,
    *,
    max_chars_per_line: Optional[int] = None,
    split_mode: str = "punctuation",
    apply: bool = False,
) -> dict[str, Any]:
    """按标点与最大字数重切当前字幕轨（优先基于已有 words[] 精确映射起止时间，支持预览与写回）。"""
    clips = iter_caption_clips(timeline)
    if not clips:
        return {"before_count": 0, "after_count": 0, "segments": [], "clips": []}
    tool = _resolve_required_tool("subtitle_segment")
    full_text = "\n".join(str(c.text or "").strip() for c in clips if str(c.text or "").strip())
    first_start = float(clips[0].start_sec)
    last_end = max(float(c.start_sec) + float(c.duration_sec) for c in clips)
    limit = int(max_chars_per_line or timeline.subtitle_config.max_chars_per_line or 18)
    collected_words: list[dict[str, Any]] = []
    for c in clips:
        wlist = (c.metadata or {}).get("words")
        if isinstance(wlist, list):
            collected_words.extend(w for w in wlist if isinstance(w, dict))
    raw = await tool.execute(
        text=full_text,
        total_duration_sec=max(0.5, last_end - first_start),
        max_chars_per_line=limit,
        start_offset_sec=first_start,
        split_mode=split_mode,
        words=collected_words or None,
    )
    out = _extract_tool_output(raw, "subtitle_segment")
    segments = list(out.get("segments") or [])
    if apply and segments:
        track = get_or_create_caption_track(timeline)
        rebuilt: list[Clip] = []
        for idx, seg in enumerate(segments):
            txt = str(seg.get("text") or "").strip()
            if not txt:
                continue
            s = max(0.0, float(seg.get("start_sec", 0.0) or 0.0))
            e = float(seg.get("end_sec", s + 0.5) or (s + 0.5))
            meta: dict[str, Any] = {"source_text_hash": caption_text_hash(txt)}
            if isinstance(seg.get("words"), list) and seg["words"]:
                meta["words"] = list(seg["words"])
            rebuilt.append(
                Clip(
                    id=f"cap_{uuid.uuid4().hex[:8]}_{idx}",
                    kind=ClipKind.CAPTION.value,
                    asset_id="caption_resegmented",
                    track_id=track.id,
                    start_sec=round(s, 3),
                    duration_sec=round(max(0.2, e - s), 3),
                    text=txt,
                    metadata=meta,
                )
            )
        track.clips = rebuilt
        timeline.subtitle_config.max_chars_per_line = max(8, min(36, limit))
    return {
        "before_count": len(clips),
        "after_count": len(segments),
        "segments": segments,
        "clips": [c.model_dump(mode="json") for c in iter_caption_clips(timeline)],
    }


async def realign_timeline_captions(
    timeline: Timeline,
    *,
    max_scene_drift_sec: float = 0.15,
) -> dict[str, Any]:
    """对当前字幕轨执行词级强对轴与单调无重叠修复。"""
    clips = iter_caption_clips(timeline)
    if not clips:
        return {"aligned_count": 0, "fixed_count": 0, "max_drift_sec": 0.0, "drift_within_limit": True, "clips": []}
    tool = _resolve_required_tool("subtitle_align")
    segs = [
        {
            "clip_id": c.id,
            "start_sec": c.start_sec,
            "end_sec": c.start_sec + c.duration_sec,
            "text": str(c.text or ""),
            "words": (c.metadata or {}).get("words") or [],
        }
        for c in clips
    ]
    raw = await tool.execute(segments=segs, max_scene_drift_sec=max_scene_drift_sec)
    out = _extract_tool_output(raw, "subtitle_align")
    aligned = list(out.get("segments") or [])
    for c, a in zip(clips, aligned):
        s = max(0.0, float(a.get("start_sec", c.start_sec) or c.start_sec))
        e = float(a.get("end_sec", s + c.duration_sec) or (s + c.duration_sec))
        c.start_sec = round(s, 3)
        c.duration_sec = round(max(0.15, e - s), 3)
        meta = dict(c.metadata or {})
        if isinstance(a.get("words"), list) and a["words"]:
            meta["words"] = list(a["words"])
        else:
            meta["words"] = _estimate_word_timings(str(c.text or ""), c.start_sec, c.duration_sec)
        c.metadata = meta
    return {
        "aligned_count": len(clips),
        "fixed_count": int(out.get("fixed_count", 0) or 0),
        "max_drift_sec": float(out.get("max_drift_sec", 0.0) or 0.0),
        "drift_within_limit": bool(out.get("drift_within_limit", True)),
        "clips": [c.model_dump(mode="json") for c in iter_caption_clips(timeline)],
    }


async def import_timeline_captions(
    timeline: Timeline,
    *,
    content: str,
    fmt: str = "auto",
    mode: str = "replace",
) -> dict[str, Any]:
    """导入 SRT/VTT/ASS/JSON 到当前项目字幕轨（replace 或 append）。"""
    tool = _resolve_required_tool("subtitle_import")
    raw = await tool.execute(content=content, format=fmt)
    out = _extract_tool_output(raw, "subtitle_import")
    segs = list(out.get("segments") or [])
    track = get_or_create_caption_track(timeline)
    offset = 0.0
    if mode == "append" and track.clips:
        offset = max(float(c.start_sec) + float(c.duration_sec) for c in track.clips)
    imported: list[Clip] = []
    for idx, seg in enumerate(segs):
        txt = str(seg.get("text") or "").strip()
        if not txt:
            continue
        s = max(0.0, float(seg.get("start_sec", 0.0) or 0.0)) + offset
        e = float(seg.get("end_sec", s + 1.5) or (s + 1.5)) + offset
        imported.append(
            Clip(
                id=f"cap_imp_{uuid.uuid4().hex[:8]}_{idx}",
                kind=ClipKind.CAPTION.value,
                asset_id="caption_imported",
                track_id=track.id,
                start_sec=round(s, 3),
                duration_sec=round(max(0.2, e - s), 3),
                text=txt,
                metadata={"source_text_hash": caption_text_hash(txt)},
            )
        )
    if mode == "append":
        track.clips.extend(imported)
    else:
        track.clips = imported
    timeline.subtitle_feature_state.subtitles = SubtitleFeatureRecord(
        status="ready",
        generated_at=_now_iso(),
        count=len(track.clips),
        source="import",
    )
    return {
        "imported_count": len(imported),
        "total_count": len(track.clips),
        "clips": [c.model_dump(mode="json") for c in iter_caption_clips(timeline)],
    }


async def export_timeline_captions(
    timeline: Timeline,
    *,
    fmt: str = "srt",
    include_bilingual: bool = False,
    styled: bool = False,
) -> dict[str, Any]:
    """从当前项目字幕轨导出 SRT/VTT/ASS/JSON。"""
    clips = iter_caption_clips(timeline)
    segs = [
        {
            "index": idx,
            "start_sec": c.start_sec,
            "end_sec": c.start_sec + c.duration_sec,
            "text": str(c.text or ""),
            "metadata": dict(c.metadata or {}),
        }
        for idx, c in enumerate(clips, 1)
    ]
    tool = _resolve_required_tool("subtitle_export")
    raw = await tool.execute(
        segments=segs,
        format=fmt,
        include_bilingual=include_bilingual,
        bilingual_lang=timeline.subtitle_config.bilingual_lang,
        styled=styled,
        subtitle_config=timeline.subtitle_config.model_dump(mode="json"),
        chapter_config=timeline.chapter_config.model_dump(mode="json"),
    )
    out = _extract_tool_output(raw, "subtitle_export")
    ext = str(out.get("format") or fmt or "srt").lower()
    return {
        "format": ext,
        "count": len(segs),
        "content": str(out.get("content") or ""),
        "filename": f"subtitles.{ext}",
    }

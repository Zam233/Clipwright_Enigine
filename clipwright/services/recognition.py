"""素材自动识别服务（#13）。

职责：对工作区 ``materials/`` 中已上传的素材产出结构化识别结果
（``AssetRecognition``）：probe / 视觉摘要 / 转写 + 词级时间戳 / 静音段 / 镜头切点 / 音乐属性，
并持久化到工作区 ``reports/recognition/<asset_id>.json``；识别状态通过工作区事件
（``detail.type = recognition_started|recognition_updated|recognition_ready|recognition_failed``）
暴露给前端。

纪律：
- 所有识别经语义能力解析（``tool.capabilities.resolve``）调用，不写死具体工具实现；
- 某个能力缺失/未配置 → 结果 ``partial``/``failed`` 并在 ``error`` 中如实标注，不崩盘、不伪造；
- 判断（保留/删除口播片段）不在这里做；这里只产出事实数据。
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import time
from pathlib import Path
from typing import Any, Optional

from clipwright.config import logger
from clipwright.schema.harness_entry import (
    AssetRecognition,
    AudioRecognition,
    AudioStrategyDecision,
    MediaProbe,
    MusicRecognition,
    RecognitionStatus,
    SilenceSpan,
    TranscriptSegment,
    VideoRecognition,
    VisionSummary,
    WordTiming,
)
from clipwright.services import workspace as ws_mod
from clipwright.services.workspace import Workspace, kind_of

_LOCKS: dict[tuple[str, str], asyncio.Lock] = {}
_RUNNING: dict[tuple[str, str], asyncio.Task] = {}


def _now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _safe_file_part(asset_id: str) -> str:
    raw = str(asset_id or "").strip() or "unknown"
    cleaned = re.sub(r"[^0-9A-Za-z._-]", "_", raw)[:120]
    if cleaned != raw:
        import hashlib

        cleaned = f"{cleaned}_{hashlib.sha1(raw.encode('utf-8')).hexdigest()[:8]}"
    return cleaned or "unknown"


def recognition_path(ws: Workspace, asset_id: str) -> Path:
    base = ws.dirs().reports / "recognition"
    return base / f"{_safe_file_part(asset_id)}.json"


def load_recognition(ws: Workspace, asset_id: str) -> Optional[AssetRecognition]:
    path = recognition_path(ws, asset_id)
    if not path.is_file():
        return None
    try:
        return AssetRecognition(**json.loads(path.read_text(encoding="utf-8")))
    except Exception as exc:  # noqa: BLE001
        logger.warning("识别结果读取失败 %s: %s", path, exc)
        return None


def save_recognition(ws: Workspace, rec: AssetRecognition) -> Path:
    path = recognition_path(ws, rec.asset_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    rec.updated_at = _now()
    if not rec.created_at:
        rec.created_at = rec.updated_at
    tmp = path.with_name(path.name + ".part")
    tmp.write_text(rec.model_dump_json(indent=2), encoding="utf-8")
    os.replace(tmp, path)
    return path


def audio_strategy_path(ws: Workspace) -> Path:
    return ws.dirs().reports / "audio-strategy.json"


def load_audio_strategy(ws: Workspace) -> Optional[AudioStrategyDecision]:
    path = audio_strategy_path(ws)
    if not path.is_file():
        return None
    try:
        return AudioStrategyDecision(**json.loads(path.read_text(encoding="utf-8")))
    except Exception as exc:  # noqa: BLE001
        logger.warning("配音策略读取失败 %s: %s", path, exc)
        return None


def save_audio_strategy(ws: Workspace, decision: AudioStrategyDecision) -> Path:
    path = audio_strategy_path(ws)
    path.parent.mkdir(parents=True, exist_ok=True)
    decision.updated_at = _now()
    tmp = path.with_name(path.name + ".part")
    tmp.write_text(decision.model_dump_json(indent=2), encoding="utf-8")
    os.replace(tmp, path)
    return path


def recognition_summary(rec: Optional[AssetRecognition]) -> dict[str, Any]:
    """给素材列表用的轻量识别摘要（不塞全文转写）。"""
    if rec is None:
        return {"status": RecognitionStatus.UNRECOGNIZED.value, "summary": {}}
    summary: dict[str, Any] = {
        "duration_sec": (rec.probe.duration_sec if rec.probe else 0.0),
        "width": (rec.probe.width if rec.probe else 0),
        "height": (rec.probe.height if rec.probe else 0),
        "vision_summary": (rec.vision.summary if rec.vision else ""),
        "vision_tags": list(rec.vision.tags) if rec.vision else [],
        "has_speech": (rec.audio.has_speech if rec.audio else None),
        "transcript_preview": (rec.audio.transcript[:120] if rec.audio and rec.audio.transcript else ""),
        "silence_count": len(rec.audio.silences) if rec.audio else 0,
        "scene_cut_count": len(rec.video.scene_cuts_sec) if rec.video else 0,
    }
    return {"status": rec.status, "error": rec.error, "summary": summary}


# ── 资产解析 ───────────────────────────────────────────────────────────────


def resolve_asset(ws: Workspace, asset_ref: str) -> dict[str, Any]:
    """按 asset_id/rel_path 找到工作区素材条目（含 path/rel/sha256/kind）。"""
    ref = str(asset_ref or "").strip().strip("/")
    if not ref:
        raise ValueError("asset_id 不能为空")
    registry = ws.load_registry()
    materials = registry.get("materials") or {}
    paths = registry.get("paths") or {}
    materials_dir = ws.dirs().materials.resolve()

    entry: Optional[dict[str, Any]] = None
    sha = ""
    if ref in materials:
        entry = dict(materials[ref])
        sha = str(entry.get("sha256") or ref)
    if entry is None:
        # 可能传的是 rel_path（video/xxx.mp4）或 basename
        candidate_rels = [ref]
        for k in paths:
            if k == ref or Path(k).name == Path(ref).name:
                candidate_rels.insert(0, k)
                break
        for rel in candidate_rels:
            info = paths.get(rel)
            if not info:
                continue
            sha = str(info.get("sha256") or "")
            entry = dict(materials.get(sha) or {})
            entry.setdefault("rel", rel)
            entry.setdefault("sha256", sha)
            entry.setdefault("path", str(materials_dir / rel))
            entry.setdefault("kind", kind_of(rel))
            break
    if entry is None:
        # 未在注册表（例如去重/未索引文件）：直接按 materials 下相对路径解析，限定在工作区内
        try:
            p = (materials_dir / ref).resolve()
            p.relative_to(materials_dir)
            if p.is_file():
                kind = kind_of(p) or "video"
                entry = {"path": str(p), "rel": str(p.relative_to(materials_dir)).replace(os.sep, "/"),
                         "sha256": "", "kind": kind, "status": "unindexed"}
                sha = ""
            else:
                raise ValueError(f"素材不存在: {ref}")
        except ValueError as exc:
            if "素材不存在" in str(exc):
                raise
            raise ValueError(f"非法素材路径: {ref}") from exc
        except Exception as exc:  # noqa: BLE001
            raise ValueError(f"素材不存在: {ref}") from exc
    entry.setdefault("rel", str(entry.get("path", "")).replace("\\", "/"))
    entry["sha256"] = str(entry.get("sha256") or sha or "")
    if not entry.get("asset_id"):
        entry["asset_id"] = entry["sha256"] or str(entry.get("rel") or ref)
    path = Path(str(entry["path"]))
    if not path.is_file():
        # 相对路径兜底
        path2 = ws.dirs().materials / str(entry.get("rel") or "")
        if path2.is_file():
            entry["path"] = str(path2)
            path = path2
    if not path.is_file():
        raise ValueError(f"素材文件不存在: {entry.get('rel') or ref}")
    return entry


def asset_id_of(entry: dict[str, Any]) -> str:
    return str(entry.get("sha256") or entry.get("asset_id") or entry.get("rel") or "")


# ── 能力调用 ───────────────────────────────────────────────────────────────


async def _call_capability(capability: str, **kwargs: Any) -> tuple[Optional[dict[str, Any]], str]:
    """按语义能力解析并执行；返回 (output, error)。缺失/失败不抛异常。"""
    try:
        from clipwright.tool import register_builtin_tools
        from clipwright.tool.capabilities import resolve

        try:
            register_builtin_tools()
        except Exception:  # noqa: BLE001
            pass
        tool = resolve(capability)
    except Exception as exc:  # noqa: BLE001
        return None, f"能力解析失败({capability}): {exc}"
    if tool is None:
        return None, f"能力缺失: {capability}"
    try:
        result = await tool.execute(**kwargs)
    except Exception as exc:  # noqa: BLE001
        return None, f"能力执行异常({capability}): {exc}"
    status = str(getattr(result, "status", ""))
    if status not in ("success", "ok", "ToolStatus.SUCCESS"):
        err = str(getattr(result, "error", "") or f"{capability} 执行失败({status})")
        return None, err
    output = getattr(result, "output", None)
    return (dict(output) if isinstance(output, dict) else {}), ""


# ── probe/vision 解析辅助 ────────────────────────────────────────────────────


def _probe_from_entry_meta(meta: dict[str, Any]) -> MediaProbe:
    meta = meta or {}
    streams = meta.get("streams") if isinstance(meta.get("streams"), list) else []
    has_video = any(str(s.get("codec_type")) == "video" for s in streams if isinstance(s, dict))
    has_audio = any(str(s.get("codec_type")) == "audio" for s in streams if isinstance(s, dict))
    duration = float(meta.get("duration", meta.get("duration_sec", 0)) or 0)
    fps = meta.get("fps", 0)
    try:
        fps = float(fps or 0)
    except (TypeError, ValueError):
        fps = 0.0
    return MediaProbe(
        duration_sec=duration,
        width=int(meta.get("width", 0) or 0),
        height=int(meta.get("height", 0) or 0),
        fps=fps,
        has_video=has_video or bool(meta.get("width")),
        has_audio=has_audio or bool(meta.get("sample_rate")),
        video_codec=str(meta.get("video_codec") or meta.get("codec") or ""),
        audio_codec=str(meta.get("audio_codec") or ""),
        sample_rate=int(meta.get("sample_rate", 0) or 0),
        channels=int(meta.get("channels", 0) or 0),
        bit_rate=int(float(meta.get("bit_rate", meta.get("bitrate", 0)) or 0)) if str(meta.get("bit_rate", meta.get("bitrate", 0)) or 0).replace(".", "", 1).isdigit() else 0,
    )


def _probe_from_tool_output(out: dict[str, Any]) -> MediaProbe:
    streams = out.get("streams") if isinstance(out.get("streams"), list) else []
    v = next((s for s in streams if isinstance(s, dict) and s.get("codec_type") == "video"), {})
    a = next((s for s in streams if isinstance(s, dict) and s.get("codec_type") == "audio"), {})
    fps_raw = v.get("fps", 0)
    try:
        if isinstance(fps_raw, str) and "/" in fps_raw:
            n, d = fps_raw.split("/", 1)
            fps = float(n) / float(d) if float(d) else 0.0
        else:
            fps = float(fps_raw or 0)
    except (TypeError, ValueError):
        fps = 0.0
    try:
        sample_rate = int(a.get("sample_rate", 0) or 0)
    except (TypeError, ValueError):
        sample_rate = 0
    return MediaProbe(
        duration_sec=float(out.get("duration_sec", out.get("duration", 0)) or 0),
        width=int(v.get("width", 0) or 0),
        height=int(v.get("height", 0) or 0),
        fps=fps,
        has_video=bool(v),
        has_audio=bool(a),
        video_codec=str(v.get("codec") or ""),
        audio_codec=str(a.get("codec") or ""),
        sample_rate=sample_rate,
        channels=int(a.get("channels", 0) or 0),
        bit_rate=int(float(out.get("bit_rate", out.get("bitrate", 0)) or 0)) if str(out.get("bit_rate", out.get("bitrate", 0)) or 0).replace(".", "", 1).isdigit() else 0,
    )


def _vision_from_entry(entry: dict[str, Any]) -> Optional[VisionSummary]:
    raw = entry.get("vision")
    if not isinstance(raw, dict):
        return None
    summary_obj = raw.get("summary")
    if isinstance(summary_obj, dict):
        text = str(summary_obj.get("text") or "")[:2000]
    else:
        text = str(summary_obj or "")[:2000]
    tags = raw.get("tags") or []
    tags_list = [str(t)[:64] for t in tags][:20] if isinstance(tags, list) else []
    ocr = raw.get("ocr_text") or ""
    provider = str(raw.get("provider") or "")
    status = str(raw.get("status") or "skipped")
    return VisionSummary(status=status, summary=text, tags=tags_list, ocr_text=str(ocr)[:2000], provider=provider)


def _segments_from_output(audio_out: dict[str, Any]) -> list[TranscriptSegment]:
    out: list[TranscriptSegment] = []
    raw_segs = audio_out.get("segments")
    if not isinstance(raw_segs, list):
        return out
    for seg in raw_segs:
        if not isinstance(seg, dict):
            continue
        try:
            start = float(seg.get("start_sec", seg.get("start", 0)) or 0)
            end = float(seg.get("end_sec", seg.get("end", start)) or 0)
        except (TypeError, ValueError):
            continue
        words: list[WordTiming] = []
        raw_words = seg.get("words")
        if isinstance(raw_words, list):
            for w in raw_words:
                if not isinstance(w, dict):
                    continue
                try:
                    ws_ = float(w.get("start_sec", w.get("start", 0)) or 0)
                    we_ = float(w.get("end_sec", w.get("end", ws_)) or ws_)
                except (TypeError, ValueError):
                    continue
                words.append(WordTiming(word=str(w.get("word") or w.get("text") or ""), start_sec=ws_, end_sec=we_))
        out.append(TranscriptSegment(start_sec=start, end_sec=end, text=str(seg.get("text") or ""), words=words))
    return out


def _silences_from_output(audio_out: dict[str, Any]) -> list[SilenceSpan]:
    raw = audio_out.get("silences")
    out: list[SilenceSpan] = []
    if isinstance(raw, list):
        for s in raw:
            if not isinstance(s, dict):
                continue
            try:
                start = float(s.get("start_sec", s.get("start", 0)) or 0)
                end = float(s.get("end_sec", s.get("end", start)) or 0)
            except (TypeError, ValueError):
                continue
            out.append(SilenceSpan(start_sec=start, end_sec=end, where=str(s.get("where") or "")))
    return out


# ── 识别执行 ───────────────────────────────────────────────────────────────


def _event(project_id: str, kind: str, asset_id: str, message: str, extra: dict[str, Any] | None = None) -> None:
    detail = {"type": kind, "asset_id": asset_id, **(extra or {})}
    level = "error" if kind == "recognition_failed" else "info"
    try:
        ws_mod.add_event(project_id, level, message, detail)
    except Exception:  # noqa: BLE001
        pass


async def run_recognition(
    ws: Workspace,
    entry: dict[str, Any],
    *,
    features: list[str] | None = None,
    role: str = "",
) -> AssetRecognition:
    """执行一次识别（不负责并发锁/调度）。entry 来自 ``resolve_asset``。"""
    asset_id = asset_id_of(entry)
    rel = str(entry.get("rel") or "")
    path = Path(str(entry.get("path") or ""))
    media_kind = str(entry.get("kind") or kind_of(path) or "")
    existing = load_recognition(ws, asset_id)
    rec = existing or AssetRecognition(
        asset_id=asset_id, project_id=ws.project_id, rel_path=rel,
        media_kind=media_kind, role=role or "unknown",
    )
    rec.rel_path = rel or rec.rel_path
    rec.media_kind = media_kind or rec.media_kind
    if role:
        rec.role = role
    rec.status = RecognitionStatus.RUNNING.value
    rec.error = ""
    rec.sources = dict(rec.sources or {})
    save_recognition(ws, rec)
    _event(ws.project_id, "recognition_started", asset_id, f"开始识别素材 {Path(rel or str(path)).name}",
           {"media_kind": media_kind, "status": rec.status})

    errors: list[str] = []
    want = set(features or [])

    def wants(name: str) -> bool:
        return not want or name in want

    # 1) probe / meta（优先用工作区索引已提取的 meta，没有再经 media_probe 能力）
    meta = entry.get("meta") if isinstance(entry.get("meta"), dict) else {}
    probe = _probe_from_entry_meta(meta) if meta else None
    if (probe is None or probe.duration_sec <= 0) and wants("probe"):
        out, err = await _call_capability("media_probe", input_path=str(path))
        if out is not None:
            probe = _probe_from_tool_output(out)
            rec.sources["probe"] = "media_probe"
        else:
            errors.append(err)
    elif probe is not None:
        rec.sources["probe"] = "workspace_index"
    if probe is not None and wants("probe"):
        rec.probe = probe
    if not media_kind and probe is not None:
        media_kind = "video" if probe.has_video else ("audio" if probe.has_audio else "image")
        rec.media_kind = media_kind

    # 2) 视觉摘要：优先复用工作区索引已生成的 vision；未预索引时按需通过视觉能力补齐（仅 image/video）
    if wants("vision") and media_kind in ("image", "video"):
        vis = _vision_from_entry(entry)
        if vis is not None:
            rec.vision = vis
            rec.sources["vision"] = "workspace_index"
        else:
            try:
                from clipwright.services.workspace_index import _grab_frames, _vision_for

                raw_vis = await _vision_for(ws, path, media_kind, enabled=True)
                if isinstance(raw_vis, dict) and raw_vis.get("status") not in (None, "skipped", "deferred"):
                    rec.vision = _vision_from_entry({"vision": raw_vis})
                    rec.sources["vision"] = "workspace_vision"
                else:
                    # 若 workspace vision_provider=none，尝试经语义能力 vision_score/read_image 读首帧
                    frames = await asyncio.to_thread(_grab_frames, path, media_kind, ws.dirs().cache / "vision", 1)
                    if frames:
                        v_out, _v_err = await _call_capability(
                            "vision_score",
                            image_path=frames[0],
                            prompt="用简洁中文描述画面主体、场景与关键文字信息（1-2句）。",
                        )
                        if v_out is not None:
                            desc = str(
                                v_out.get("description")
                                or v_out.get("summary")
                                or v_out.get("text")
                                or v_out.get("content")
                                or ""
                            )[:2000]
                            tags_raw = v_out.get("tags") or []
                            rec.vision = VisionSummary(
                                status="ready" if desc else "skipped",
                                summary=desc,
                                tags=[str(t)[:64] for t in tags_raw][:20] if isinstance(tags_raw, list) else [],
                                ocr_text=str(v_out.get("ocr_text") or "")[:2000],
                                provider=str(v_out.get("provider") or "vision_score"),
                            )
                            rec.sources["vision"] = "vision_score"
                    if rec.vision is None and isinstance(raw_vis, dict):
                        rec.vision = VisionSummary(
                            status=str(raw_vis.get("status") or "skipped"),
                            summary="",
                            tags=[],
                            provider=str(raw_vis.get("reason") or ""),
                        )
            except Exception as exc:  # noqa: BLE001 — 视觉失败不阻断其他模态
                logger.warning("按需视觉识别失败 %s: %s", rel, exc)
                rec.vision = VisionSummary(status="skipped", summary="", tags=[], provider=type(exc).__name__)

    # 3) 音频转写/静音（视频有音轨或音频文件）
    audio_failed = False
    if wants("transcribe") or wants("silence"):
        needs_audio = media_kind in ("video", "audio")
        has_audio = (
            media_kind == "audio"
            or (probe is not None and probe.has_audio)
            or (media_kind == "video" and not meta)  # 未知则尝试
        )
        if needs_audio and has_audio:
            audio_input = path
            audio_ok = True
            if media_kind == "video":
                cache_dir = ws.dirs().cache / "recognition"
                cache_dir.mkdir(parents=True, exist_ok=True)
                out_path = str(cache_dir / f"{_safe_file_part(asset_id)}.wav")
                out, err = await _call_capability("audio_extract", input_path=str(path),
                                                  output_path=out_path, format="wav")
                if out is not None and out.get("output_path"):
                    audio_input = Path(str(out["output_path"]))
                    rec.sources["audio_extract"] = "audio_extract"
                else:
                    audio_ok = False
                    audio_failed = True
                    errors.append(err or "audio_extract 失败")
            if audio_ok:
                if wants("transcribe"):
                    out, err = await _call_capability(
                        "transcribe", audio_path=str(audio_input), output_format="json",
                    )
                    if out is not None:
                        rec.sources["transcribe"] = "transcribe"
                        segments = _segments_from_output(out)
                        silences = _silences_from_output(out)
                        text = str(out.get("text") or "")
                        language = str(out.get("language") or "")
                        dur = 0.0
                        try:
                            dur = float(out.get("duration_sec") or 0)
                        except (TypeError, ValueError):
                            dur = 0.0
                        if not silences and segments and wants("silence"):
                            act_out, act_err = await _call_capability(
                                "speech_activity", segments=[
                                    {"start_sec": s.start_sec, "end_sec": s.end_sec, "text": s.text} for s in segments
                                ],
                                total_duration_sec=(probe.duration_sec if probe else None),
                            )
                            if act_out is not None:
                                rec.sources["speech_activity"] = "speech_activity"
                                silences = _silences_from_output(act_out)
                            else:
                                errors.append(act_err)
                        elif segments and not silences and not wants("silence"):
                            pass
                        rec.audio = AudioRecognition(
                            has_speech=bool(text.strip()),
                            language=language,
                            transcript=text,
                            segments=segments,
                            silences=silences,
                            duration_sec=dur or (probe.duration_sec if probe else 0.0),
                        )
                        if not text.strip():
                            rec.audio.has_speech = False
                    else:
                        audio_failed = True
                        errors.append(err)

    # 4) 视频镜头切点
    if media_kind == "video" and wants("scene"):
        out, err = await _call_capability("scene_detect", input_path=str(path))
        if out is not None:
            rec.sources["scene_detect"] = "scene_detect"
            cuts: list[float] = []
            for c in out.get("scene_changes") or []:
                if isinstance(c, dict):
                    try:
                        cuts.append(float(c.get("timestamp_sec", c.get("time_sec", 0)) or 0))
                    except (TypeError, ValueError):
                        continue
            rec.video = VideoRecognition(scene_cuts_sec=sorted(set(round(c, 3) for c in cuts if c >= 0)))
        else:
            errors.append(err)

    # 5) 音乐属性（仅音频；bpm 检测能力可用时才填）
    if media_kind == "audio" and wants("music"):
        out, err = await _call_capability("bpm_detect", input_path=str(path))
        if out is not None:
            rec.sources["bpm_detect"] = "bpm_detect"
            try:
                bpm = float(out.get("bpm")) if out.get("bpm") is not None else None
            except (TypeError, ValueError):
                bpm = None
            rec.music = MusicRecognition(bpm=bpm, mood=str(out.get("mood") or ""))

    # 状态：有错误 → failed/partial；无错误 → ready
    rec.error = "; ".join(e for e in errors if e)[:1000]
    if errors:
        rec.status = RecognitionStatus.PARTIAL.value if rec.probe is not None or rec.audio is not None else RecognitionStatus.FAILED.value
    else:
        rec.status = RecognitionStatus.READY.value
    save_recognition(ws, rec)
    kind_evt = "recognition_failed" if rec.status == RecognitionStatus.FAILED.value else "recognition_ready"
    _event(ws.project_id, kind_evt, asset_id,
           f"素材识别{('失败' if kind_evt == 'recognition_failed' else ('部分完成' if rec.status == 'partial' else '完成'))}：{Path(rel or str(path)).name}",
           {"status": rec.status, "error": rec.error, "media_kind": media_kind})
    return rec


def _key(project_id: str, asset_id: str) -> tuple[str, str]:
    return (str(project_id), str(asset_id))


async def submit_recognition(
    project_id: str,
    asset_ref: str = "",
    *,
    force: bool = False,
    features: list[str] | None = None,
    role: str = "",
    inline: bool = False,
) -> dict[str, Any]:
    """提交（或重试）一次素材识别。

    - 同项目同素材并发合并（不重复烧钱）；``force=True`` 才重算已有结果；
    - ``inline=True`` 直接 await 完成（测试/同步调用用）；默认后台任务。
    返回 ``{"asset_id", "status", "recognition"}``。
    """
    ws = Workspace(project_id)
    if not ws.exists:
        raise ValueError("工作区不存在")
    entry = resolve_asset(ws, asset_ref)
    asset_id = asset_id_of(entry)
    if not asset_id:
        raise ValueError("无法确定素材标识")
    existing = load_recognition(ws, asset_id)
    if existing is not None and not force and existing.status in ("ready", "partial"):
        return {"asset_id": asset_id, "status": existing.status, "recognition": existing.model_dump()}

    key = _key(project_id, asset_id)
    task = _RUNNING.get(key)
    if task is not None and not task.done() and not inline:
        return {"asset_id": asset_id, "status": "running", "recognition": existing.model_dump() if existing else None}

    async def _run() -> AssetRecognition:
        lock = _LOCKS.setdefault(key, asyncio.Lock())
        async with lock:
            try:
                return await run_recognition(ws, entry, features=features, role=role)
            except Exception as exc:  # noqa: BLE001
                logger.exception("素材识别异常: %s", exc)
                rec = load_recognition(ws, asset_id) or AssetRecognition(
                    asset_id=asset_id, project_id=project_id, rel_path=str(entry.get("rel") or ""),
                    media_kind=str(entry.get("kind") or ""), role=role or "unknown",
                )
                rec.status = RecognitionStatus.FAILED.value
                rec.error = f"识别异常: {exc}"[:1000]
                save_recognition(ws, rec)
                _event(project_id, "recognition_failed", asset_id, f"素材识别异常: {exc}",
                       {"status": rec.status, "error": rec.error})
                return rec

    if inline:
        rec = await _run()
        return {"asset_id": asset_id, "status": rec.status, "recognition": rec.model_dump()}

    # 先落 pending 以便前端立即查询到「识别中」状态
    if existing is None or force:
        pending = AssetRecognition(
            asset_id=asset_id, project_id=project_id, rel_path=str(entry.get("rel") or ""),
            media_kind=str(entry.get("kind") or ""), role=role or (existing.role if existing else "unknown"),
            status=RecognitionStatus.PENDING.value,
        )
        save_recognition(ws, pending)
    new_task = asyncio.create_task(_run())
    _RUNNING[key] = new_task

    def _cleanup(_t: asyncio.Task, k: tuple[str, str] = key) -> None:
        _RUNNING.pop(k, None)

    new_task.add_done_callback(_cleanup)
    return {"asset_id": asset_id, "status": "pending", "recognition": load_recognition(ws, asset_id).model_dump() if load_recognition(ws, asset_id) else None}


async def run_recognition_inline(
    project_id: str,
    asset_ref: str,
    *,
    force: bool = True,
    features: list[str] | None = None,
    role: str = "",
) -> AssetRecognition:
    """测试/同步入口：直接跑完识别并返回结果。"""
    res = await submit_recognition(project_id, asset_ref, force=force, features=features, role=role, inline=True)
    rec = load_recognition(Workspace(project_id), str(res.get("asset_id") or asset_ref))
    if rec is None:
        raise RuntimeError("识别完成后未找到识别结果")
    return rec


def get_recognition(project_id: str, asset_ref: str) -> AssetRecognition | None:
    ws = Workspace(project_id)
    if not ws.exists:
        raise ValueError("工作区不存在")
    try:
        entry = resolve_asset(ws, asset_ref)
        asset_id = asset_id_of(entry)
    except ValueError:
        asset_id = str(asset_ref or "")
    return load_recognition(ws, asset_id)

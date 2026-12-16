"""主 Agent 语义识别与配音策略工具（2026-12-16 真 Harness 重构）。

严格遵守 AGENTS.md 不变量：
- #11 语义能力名解耦：三枚工具分别声明 ``asset_recognize`` / ``asset_recognition_read`` /
  ``audio_strategy_set``，内部所有媒体子能力仍经 ``capabilities.resolve`` 解析；
- #12 权限档位自声明：``TIER_MAP`` 保持为空；``asset_recognize`` 为 ``costly``（收口期自动收紧），
  ``read_asset_recognition`` 为 ``read``（收口/调研均可用），``set_audio_strategy`` 为 ``write_local``；
- #19 判断归模型、能力归工具：是否识别哪些模态、是否因口播原声跳过 TTS，完全由主 Agent 自主决定。
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any, Optional

from clipwright.config import logger
from clipwright.schema.harness_entry import (
    AssetRecognition,
    AudioStrategyDecision,
    AudioStrategyMode,
)
from clipwright.schema.tool import ToolExecResult, ToolStatus
from clipwright.services import recognition as rec_mod
from clipwright.services.workspace import Workspace, kind_of
from clipwright.tool.base import BaseTool

_VALID_FEATURES = frozenset({"probe", "vision", "transcribe", "silence", "scene", "music"})
_VALID_AUDIO_MODES = frozenset(m.value for m in AudioStrategyMode)


def _resolve_workspace(project_id: str = "", workspace_root: str = "") -> Optional[Workspace]:
    pid = str(project_id or "").strip()
    if pid:
        try:
            ws = Workspace(pid)
            if ws.exists:
                return ws
        except Exception:  # noqa: BLE001
            pass
    root = str(workspace_root or "").strip()
    if root:
        p = Path(root)
        if p.is_dir():
            # 从工作区目录名推断 project_id（与 Workspace(project_id) 布局一致）
            cand = p.name
            try:
                ws = Workspace(cand)
                if ws.exists:
                    return ws
            except Exception:  # noqa: BLE001
                pass
    return None


def _default_features_for(media_kind: str) -> list[str]:
    k = str(media_kind or "").strip().lower()
    if k == "image":
        return ["probe", "vision"]
    if k == "audio":
        return ["probe", "transcribe", "silence", "music"]
    return ["probe", "vision", "transcribe", "silence", "scene"]


def _compact_rec_view(ws: Workspace, rec: AssetRecognition) -> dict[str, Any]:
    """返回给主 Agent 的紧凑结构化摘要（不内联全文词级时间戳，防上下文爆炸）。"""
    rel_report = ""
    try:
        rpath = rec_mod.recognition_path(ws, rec.asset_id)
        if rpath.is_file():
            rel_report = str(rpath.relative_to(ws.dirs().root)).replace("\\", "/")
    except Exception:  # noqa: BLE001
        rel_report = ""

    return {
        "asset_id": rec.asset_id,
        "rel_path": rec.rel_path,
        "media_kind": rec.media_kind,
        "role": rec.role,
        "status": rec.status,
        "error": rec.error,
        "duration_sec": (rec.probe.duration_sec if rec.probe else 0.0),
        "width": (rec.probe.width if rec.probe else 0),
        "height": (rec.probe.height if rec.probe else 0),
        "has_audio": (rec.probe.has_audio if rec.probe else False),
        "has_speech": (rec.audio.has_speech if rec.audio else None),
        "language": (rec.audio.language if rec.audio else ""),
        "transcript_preview": (rec.audio.transcript[:300] if rec.audio and rec.audio.transcript else ""),
        "transcript_chars": (len(rec.audio.transcript) if rec.audio and rec.audio.transcript else 0),
        "segment_count": (len(rec.audio.segments) if rec.audio else 0),
        "silence_count": (len(rec.audio.silences) if rec.audio else 0),
        "scene_cut_count": (len(rec.video.scene_cuts_sec) if rec.video else 0),
        "vision_summary": (rec.vision.summary[:240] if rec.vision and rec.vision.summary else ""),
        "vision_tags": (list(rec.vision.tags)[:10] if rec.vision else []),
        "bpm": (rec.music.bpm if rec.music else None),
        "sources": dict(rec.sources or {}),
        "report_path": rel_report,
    }


def _discover_unrecognized_refs(ws: Workspace) -> list[str]:
    """扫描工作区 materials/ 中尚未有 ready 识别产物的媒体引用。"""
    refs: list[str] = []
    seen: set[str] = set()
    registry = ws.load_registry()
    for sha, item in (registry.get("materials") or {}).items():
        if not isinstance(item, dict):
            continue
        aid = str(item.get("sha256") or item.get("asset_id") or sha or "")
        if not aid or aid in seen:
            continue
        seen.add(aid)
        existing = rec_mod.load_recognition(ws, aid)
        if existing is None or existing.status not in ("ready",):
            refs.append(aid)

    mat_dir = ws.dirs().materials
    if mat_dir.is_dir():
        paths_map = registry.get("paths") or {}
        for p in sorted(mat_dir.rglob("*")):
            if not p.is_file() or p.name.endswith(".part"):
                continue
            if not kind_of(p):
                continue
            rel = str(p.relative_to(mat_dir)).replace("\\", "/")
            sha = str((paths_map.get(rel) or {}).get("sha256") or "")
            key = sha or rel
            if key in seen:
                continue
            seen.add(key)
            existing = rec_mod.load_recognition(ws, key)
            if existing is None or existing.status not in ("ready",):
                refs.append(rel)
    return refs[:30]


class RecognizeAssetTool(BaseTool):
    """主 Agent 按需触发工作区素材多模态识别（probe/vision/ASR/静音/镜头切点/音乐）。"""

    name = "asset_recognize"
    description = (
        "对当前任务工作区中已上传的素材执行多模态识别（probe/视觉/语音转写与口播检测/静音/镜头切点/BPM）。"
        "asset_refs 可传单个或多个 asset_id/rel_path；省略时自动识别工作区中所有未识别素材。"
        "features 可按需挑选子集（probe/vision/transcribe/silence/scene/music），省略时按媒体类型自动裁剪。"
        "返回紧凑摘要（含 has_speech、转写预览、静音/切点数、视觉摘要与 speech_asset_ids）。"
    )
    capability = "asset_recognize"
    capability_priority = 10
    permission_tier = "costly"
    dry_run_capable = False
    agent_callable = True
    supported_agents = ("master",)

    async def execute(
        self,
        asset_refs: Optional[list[str]] = None,
        asset_ref: str = "",
        features: Optional[list[str]] = None,
        role: str = "",
        force: bool = False,
        project_id: str = "",
        workspace_root: str = "",
    ) -> ToolExecResult:
        ws = _resolve_workspace(project_id=project_id, workspace_root=workspace_root)
        if ws is None:
            return ToolExecResult(
                tool_name=self.name,
                status=ToolStatus.ERROR,
                error="未找到绑定工作区（请确认 project_id 或 workspace_root）",
            )

        refs: list[str] = []
        if isinstance(asset_refs, list):
            refs.extend(str(r).strip() for r in asset_refs if str(r or "").strip())
        if str(asset_ref or "").strip():
            r0 = str(asset_ref).strip()
            if r0 not in refs:
                refs.append(r0)
        if not refs:
            refs = _discover_unrecognized_refs(ws)
        if not refs:
            return ToolExecResult(
                tool_name=self.name,
                status=ToolStatus.SUCCESS,
                output={
                    "project_id": ws.project_id,
                    "count": 0,
                    "items": [],
                    "speech_asset_ids": [],
                    "note": "工作区暂无待识别素材",
                },
            )

        clean_features: Optional[list[str]] = None
        if isinstance(features, list) and features:
            clean_features = [str(f).strip().lower() for f in features if str(f).strip().lower() in _VALID_FEATURES]

        sem = asyncio.Semaphore(3)
        items: list[dict[str, Any]] = []
        errors: list[str] = []

        async def _one(ref: str) -> None:
            async with sem:
                try:
                    entry = rec_mod.resolve_asset(ws, ref)
                    mk = str(entry.get("kind") or "")
                    feats = clean_features or _default_features_for(mk)
                    rec = await rec_mod.run_recognition_inline(
                        ws.project_id,
                        ref,
                        force=bool(force),
                        features=feats,
                        role=str(role or ""),
                    )
                    items.append(_compact_rec_view(ws, rec))
                except Exception as exc:  # noqa: BLE001 — 单条失败不影响批量
                    logger.warning("asset_recognize 单条失败 %s: %s", ref, exc)
                    errors.append(f"{ref}: {exc}")
                    items.append({
                        "asset_id": ref,
                        "rel_path": ref,
                        "status": "failed",
                        "error": str(exc)[:300],
                    })

        await asyncio.gather(*(_one(r) for r in refs[:20]))
        speech_ids = [
            str(it.get("asset_id") or "")
            for it in items
            if it.get("has_speech") is True and it.get("asset_id")
        ]
        return ToolExecResult(
            tool_name=self.name,
            status=ToolStatus.SUCCESS,
            output={
                "project_id": ws.project_id,
                "count": len(items),
                "items": items,
                "speech_asset_ids": speech_ids,
                "has_any_speech": bool(speech_ids),
                "errors": errors,
            },
        )


class ReadAssetRecognitionTool(BaseTool):
    """分页/按节只读查看已识别素材的完整转写、词级时间戳、静音段与镜头切点。"""

    name = "read_asset_recognition"
    description = (
        "只读读取已识别素材的详细识别结果（完整转写分段、可选词级时间戳、静音段、镜头切点、视觉 OCR）。"
        "支持 sections 过滤与 segment_offset/segment_limit 分页，避免超长转写撑爆上下文。"
    )
    capability = "asset_recognition_read"
    capability_priority = 10
    permission_tier = "read"
    dry_run_capable = True
    agent_callable = True
    supported_agents = ("master", "structure", "edit", "audio", "material")

    async def execute(
        self,
        asset_ref: str,
        sections: Optional[list[str]] = None,
        include_words: bool = False,
        segment_offset: int = 0,
        segment_limit: int = 50,
        project_id: str = "",
        workspace_root: str = "",
    ) -> ToolExecResult:
        ws = _resolve_workspace(project_id=project_id, workspace_root=workspace_root)
        if ws is None:
            return ToolExecResult(
                tool_name=self.name,
                status=ToolStatus.ERROR,
                error="未找到绑定工作区（请确认 project_id 或 workspace_root）",
            )
        ref = str(asset_ref or "").strip()
        if not ref:
            return ToolExecResult(
                tool_name=self.name,
                status=ToolStatus.ERROR,
                error="asset_ref 不能为空",
            )
        rec = rec_mod.get_recognition(ws.project_id, ref)
        if rec is None:
            return ToolExecResult(
                tool_name=self.name,
                status=ToolStatus.ERROR,
                error=f"素材尚未识别: {ref}（请先调用 asset_recognize）",
            )

        want = {str(s).strip().lower() for s in (sections or ["probe", "vision", "audio", "video", "music"])}
        out: dict[str, Any] = {
            "project_id": ws.project_id,
            "asset_id": rec.asset_id,
            "rel_path": rec.rel_path,
            "media_kind": rec.media_kind,
            "role": rec.role,
            "status": rec.status,
            "error": rec.error,
        }
        if "probe" in want and rec.probe is not None:
            out["probe"] = rec.probe.model_dump()
        if "vision" in want and rec.vision is not None:
            out["vision"] = rec.vision.model_dump()
        if "video" in want and rec.video is not None:
            out["video"] = rec.video.model_dump()
        if "music" in want and rec.music is not None:
            out["music"] = rec.music.model_dump()
        if "audio" in want and rec.audio is not None:
            offset = max(0, int(segment_offset or 0))
            limit = max(1, min(int(segment_limit or 50), 200))
            total_segs = len(rec.audio.segments)
            sliced = rec.audio.segments[offset: offset + limit]
            segs_dump: list[dict[str, Any]] = []
            for seg in sliced:
                d = seg.model_dump()
                if not include_words:
                    d.pop("words", None)
                segs_dump.append(d)
            out["audio"] = {
                "has_speech": rec.audio.has_speech,
                "language": rec.audio.language,
                "duration_sec": rec.audio.duration_sec,
                "transcript": rec.audio.transcript[:8000],
                "transcript_truncated": len(rec.audio.transcript) > 8000,
                "segment_offset": offset,
                "segment_limit": limit,
                "total_segments": total_segs,
                "has_more_segments": offset + limit < total_segs,
                "segments": segs_dump,
                "silences": [s.model_dump() for s in rec.audio.silences[:200]],
            }
        return ToolExecResult(
            tool_name=self.name,
            status=ToolStatus.SUCCESS,
            output=out,
        )


class SetAudioStrategyTool(BaseTool):
    """主 Agent 落账最终口播/配音策略（持久化 + 黑板 + 会话同步 + 决策事件）。"""

    name = "set_audio_strategy"
    description = (
        "由主 Agent 在识别素材后正式落账配音策略：保留口播原声免配音（use_original_speech）、"
        "AI 合成配音（generate_tts）、使用用户上传配音（use_uploaded_dub）或纯音乐/无配音（bgm_or_silent_only）。"
        "调用后会落盘 reports/audio-strategy.json、写入黑板、同步会话偏好，并在编辑器 Copilot 渲染配音策略决策卡。"
    )
    capability = "audio_strategy_set"
    capability_priority = 10
    permission_tier = "write_local"
    dry_run_capable = True
    agent_callable = True
    supported_agents = ("master",)

    async def execute(
        self,
        mode: str,
        skip_tts: bool,
        reason: str,
        speech_asset_ids: Optional[list[str]] = None,
        voice_id: Optional[str] = None,
        audio_path: str = "",
        decided_by: str = "master_agent",
        project_id: str = "",
        workspace_root: str = "",
        session_id: str = "",
        task_id: str = "",
    ) -> ToolExecResult:
        clean_mode = str(mode or "").strip()
        if clean_mode not in _VALID_AUDIO_MODES:
            return ToolExecResult(
                tool_name=self.name,
                status=ToolStatus.ERROR,
                error=f"非法 mode={clean_mode}，可选值：{sorted(_VALID_AUDIO_MODES)}",
            )
        clean_reason = str(reason or "").strip()
        if len(clean_reason) < 4:
            return ToolExecResult(
                tool_name=self.name,
                status=ToolStatus.ERROR,
                error="reason 不能为空，请写清为什么采用该配音策略",
            )

        decision = AudioStrategyDecision(
            mode=clean_mode,
            skip_tts=bool(skip_tts),
            voice_id=(str(voice_id).strip() or None) if voice_id is not None else None,
            audio_path=str(audio_path or "").strip(),
            speech_asset_ids=[str(x).strip() for x in (speech_asset_ids or []) if str(x or "").strip()],
            reason=clean_reason[:600],
            decided_by=str(decided_by or "master_agent").strip() or "master_agent",
        )

        saved_path = ""
        ws = _resolve_workspace(project_id=project_id, workspace_root=workspace_root)
        if ws is not None:
            path = rec_mod.save_audio_strategy(ws, decision)
            try:
                saved_path = str(path.relative_to(ws.dirs().root)).replace("\\", "/")
            except Exception:  # noqa: BLE001
                saved_path = str(path)

        payload = decision.model_dump()

        # 1) 写任务黑板（续跑/proceed 经 seed_blackboard 自动继承，不变量 #18）
        tid = str(task_id or "").strip()
        if tid:
            try:
                from clipwright.services import task_blackboard as _bb

                _bb.put(tid, "audio_strategy", payload, by="master_agent")
            except Exception as exc:  # noqa: BLE001
                logger.warning("audio_strategy 写入黑板失败 %s: %s", tid, exc)
            # 2) 发任务事件 → session_projection 投影至编辑器 Copilot 决策卡
            try:
                from clipwright.services import task_events as _te

                _te.emit(
                    tid,
                    "audio_strategy_decided",
                    message=clean_reason[:200],
                    detail={
                        "kind": "audio_strategy_decided",
                        "summary": clean_reason[:240],
                        "audio_strategy": payload,
                        "path": saved_path,
                    },
                )
            except Exception as exc:  # noqa: BLE001
                logger.warning("audio_strategy_decided 事件发送失败 %s: %s", tid, exc)

        # 3) 同步回写需求会话 user_inputs（下游 StructureAgent / AudioAgent / proceed 共享同一口径）
        sid = str(session_id or "").strip()
        if sid:
            try:
                from clipwright.api.requirements import _service as _req_service

                sess = _req_service.get_session(sid)
                if isinstance(sess, dict):
                    user_inputs = dict(sess.get("user_inputs") or {})
                    user_inputs["audio_strategy"] = payload
                    user_inputs["auto_dub"] = not decision.skip_tts
                    if decision.skip_tts and decision.mode == AudioStrategyMode.USE_ORIGINAL_SPEECH.value:
                        user_inputs["voice_id"] = None
                    elif decision.voice_id:
                        user_inputs["voice_id"] = decision.voice_id
                    if decision.audio_path:
                        user_inputs["audio_path"] = decision.audio_path
                    _req_service._persist(
                        sid,
                        str(sess.get("status") or "planning"),
                        sess.get("messages") or [],
                        sess.get("creative_brief"),
                        sess.get("production_plan"),
                        user_inputs,
                    )
            except Exception as exc:  # noqa: BLE001
                logger.warning("audio_strategy 同步会话失败 %s: %s", sid, exc)

        return ToolExecResult(
            tool_name=self.name,
            status=ToolStatus.SUCCESS,
            output={
                "audio_strategy": payload,
                "saved_path": saved_path,
            },
        )

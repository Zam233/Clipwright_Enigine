"""项目级字幕与章节生产 API（S2-BE-2）。

所有操作直接绑定当前项目时间线上下文，彻底取代需要手填文件路径/手贴 JSON 的孤立调试端点：
- GET  /api/project/{project_id}/subtitles/config
- PATCH /api/project/{project_id}/subtitles/config
- POST /api/project/{project_id}/subtitles/ensure-feature
- POST /api/project/{project_id}/subtitles/batch
- POST /api/project/{project_id}/subtitles/proofread
- POST /api/project/{project_id}/subtitles/resegment
- POST /api/project/{project_id}/subtitles/realign
- POST /api/project/{project_id}/subtitles/import
- POST /api/project/{project_id}/subtitles/export
"""

from __future__ import annotations

from typing import Any, Optional

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field

from clipwright.authz import enforce_owner
from clipwright.schema.timeline import Timeline
from clipwright.services import subtitle_production as sp
from clipwright.services.project_manager import ProjectManager
from clipwright.services.subtitle import SubtitleCapabilityUnavailableError

router = APIRouter(prefix="/api/project/{project_id}/subtitles", tags=["project-subtitles"])
_manager = ProjectManager()


def _load_project(request: Request, project_id: str) -> tuple[dict[str, Any], Timeline]:
    try:
        proj = _manager.load(project_id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if proj is None:
        raise HTTPException(status_code=404, detail=f"Project {project_id} not found")
    enforce_owner(request, proj.get("owner_id"), "项目")
    raw_tl = proj.get("timeline")
    tl = Timeline.model_validate(raw_tl) if isinstance(raw_tl, dict) else Timeline()
    return proj, tl


def _save_project(project_id: str, proj: dict[str, Any], tl: Timeline) -> None:
    proj["timeline"] = tl.model_dump(mode="json")
    _manager.save(project_id, proj)


def _raise_503(exc: SubtitleCapabilityUnavailableError) -> None:
    raise HTTPException(
        status_code=503,
        detail={"code": exc.code, "capability": exc.capability, "message": str(exc)},
    ) from exc


def _project_context(proj: dict[str, Any]) -> tuple[str, str, Optional[dict[str, Any]]]:
    agent_state = proj.get("agent_state") if isinstance(proj.get("agent_state"), dict) else {}
    plan = agent_state.get("production_plan") if isinstance(agent_state.get("production_plan"), dict) else None
    script_text = str(agent_state.get("script_text") or proj.get("script_text") or "").strip()
    audio_path = str(agent_state.get("audio_path") or proj.get("audio_path") or "").strip()
    return script_text, audio_path, plan


class SubtitleConfigPatchRequest(BaseModel):
    subtitle_config: Optional[dict[str, Any]] = None
    chapter_config: Optional[dict[str, Any]] = None
    auto_ensure: bool = True
    force_regenerate: bool = False


class EnsureFeatureRequest(BaseModel):
    feature: str = Field(description="subtitles | bilingual | keyword_highlight | word_highlight | chapters")
    lang: str = ""
    force: bool = False
    script_text: str = ""
    audio_path: str = ""


class SubtitleBatchRequest(BaseModel):
    scope: Optional[dict[str, Any]] = None
    find_replace: Optional[dict[str, Any]] = None
    style_patch: Optional[dict[str, Any]] = None
    shift_ms: int = 0
    merge_ids: Optional[list[str]] = None
    edits: Optional[list[dict[str, Any]]] = None
    dry_run: bool = False


class ProofreadRequest(BaseModel):
    reference_script: str = ""
    apply: bool = False


class ResegmentRequest(BaseModel):
    max_chars_per_line: Optional[int] = None
    split_mode: str = "punctuation"
    apply: bool = False


class RealignRequest(BaseModel):
    max_scene_drift_sec: float = 0.15


class ImportRequest(BaseModel):
    content: str
    format: str = "auto"
    mode: str = "replace"


class ExportRequest(BaseModel):
    format: str = "srt"
    include_bilingual: bool = False
    styled: bool = False


@router.get("/config")
async def get_subtitle_config(project_id: str, request: Request) -> dict[str, Any]:
    _, tl = _load_project(request, project_id)
    return {
        "project_id": project_id,
        "subtitle_config": tl.subtitle_config.model_dump(mode="json"),
        "chapter_config": tl.chapter_config.model_dump(mode="json"),
        "feature_state": tl.subtitle_feature_state.model_dump(mode="json"),
    }


@router.patch("/config")
async def patch_subtitle_config(
    project_id: str,
    body: SubtitleConfigPatchRequest,
    request: Request,
) -> dict[str, Any]:
    proj, tl = _load_project(request, project_id)
    script_text, audio_path, plan = _project_context(proj)
    try:
        res = await sp.apply_subtitle_and_chapter_config(
            tl,
            project_id=project_id,
            subtitle_patch=body.subtitle_config,
            chapter_patch=body.chapter_config,
            auto_ensure=body.auto_ensure,
            force_regenerate=body.force_regenerate,
            script_text=script_text,
            audio_path=audio_path,
            plan=plan,
        )
    except SubtitleCapabilityUnavailableError as exc:
        _raise_503(exc)
    _save_project(project_id, proj, tl)
    return {
        "project_id": project_id,
        **res,
        "clips": [c.model_dump(mode="json") for c in sp.iter_caption_clips(tl)],
    }


@router.post("/ensure-feature")
async def ensure_feature(
    project_id: str,
    body: EnsureFeatureRequest,
    request: Request,
) -> dict[str, Any]:
    proj, tl = _load_project(request, project_id)
    script_text, audio_path, plan = _project_context(proj)
    try:
        res = await sp.ensure_subtitle_feature(
            tl,
            project_id=project_id,
            feature=body.feature,
            lang=body.lang,
            force=body.force,
            script_text=body.script_text or script_text,
            audio_path=body.audio_path or audio_path,
            plan=plan,
        )
    except SubtitleCapabilityUnavailableError as exc:
        _raise_503(exc)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    _save_project(project_id, proj, tl)
    return {
        "project_id": project_id,
        "feature": res.feature,
        "lang": res.lang,
        "status": res.status,
        "updated_count": res.updated_count,
        "total_count": res.total_count,
        "source": res.source,
        "llm_called": res.llm_called,
        "feature_state": res.feature_state,
        "chapter_config": tl.chapter_config.model_dump(mode="json"),
        "clips": [c.model_dump(mode="json") for c in sp.iter_caption_clips(tl)],
    }


@router.post("/batch")
async def batch_subtitles(
    project_id: str,
    body: SubtitleBatchRequest,
    request: Request,
) -> dict[str, Any]:
    proj, tl = _load_project(request, project_id)
    try:
        res = sp.batch_edit_captions(
            tl,
            scope=body.scope,
            find_replace=body.find_replace,
            style_patch=body.style_patch,
            shift_ms=body.shift_ms,
            merge_ids=body.merge_ids,
            edits=body.edits,
            dry_run=body.dry_run,
        )
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if not body.dry_run:
        _save_project(project_id, proj, tl)
    return {"project_id": project_id, **res}


@router.post("/proofread")
async def proofread_subtitles(
    project_id: str,
    body: ProofreadRequest,
    request: Request,
) -> dict[str, Any]:
    proj, tl = _load_project(request, project_id)
    script_text, _, _ = _project_context(proj)
    try:
        res = await sp.proofread_timeline_captions(
            tl,
            reference_script=body.reference_script or script_text,
            apply=body.apply,
        )
    except SubtitleCapabilityUnavailableError as exc:
        _raise_503(exc)
    if body.apply and res.get("applied_count", 0) > 0:
        _save_project(project_id, proj, tl)
    return {"project_id": project_id, **res}


@router.post("/resegment")
async def resegment_subtitles(
    project_id: str,
    body: ResegmentRequest,
    request: Request,
) -> dict[str, Any]:
    proj, tl = _load_project(request, project_id)
    try:
        res = await sp.resegment_timeline_captions(
            tl,
            max_chars_per_line=body.max_chars_per_line,
            split_mode=body.split_mode,
            apply=body.apply,
        )
    except SubtitleCapabilityUnavailableError as exc:
        _raise_503(exc)
    if body.apply:
        _save_project(project_id, proj, tl)
    return {"project_id": project_id, **res}


@router.post("/realign")
async def realign_subtitles(
    project_id: str,
    body: RealignRequest,
    request: Request,
) -> dict[str, Any]:
    proj, tl = _load_project(request, project_id)
    try:
        res = await sp.realign_timeline_captions(tl, max_scene_drift_sec=body.max_scene_drift_sec)
    except SubtitleCapabilityUnavailableError as exc:
        _raise_503(exc)
    _save_project(project_id, proj, tl)
    return {"project_id": project_id, **res}


@router.post("/import")
async def import_project_subtitles(
    project_id: str,
    body: ImportRequest,
    request: Request,
) -> dict[str, Any]:
    proj, tl = _load_project(request, project_id)
    try:
        res = await sp.import_timeline_captions(tl, content=body.content, fmt=body.format, mode=body.mode)
    except SubtitleCapabilityUnavailableError as exc:
        _raise_503(exc)
    _save_project(project_id, proj, tl)
    return {"project_id": project_id, **res}


@router.post("/export")
async def export_project_subtitles(
    project_id: str,
    body: ExportRequest,
    request: Request,
) -> dict[str, Any]:
    _, tl = _load_project(request, project_id)
    try:
        res = await sp.export_timeline_captions(
            tl,
            fmt=body.format,
            include_bilingual=body.include_bilingual,
            styled=body.styled,
        )
    except SubtitleCapabilityUnavailableError as exc:
        _raise_503(exc)
    return {"project_id": project_id, **res}

"""统一创作资产与蓝图预览 API（Creative Skills · CSS Visual Themes · Blueprint Preview）。"""

from __future__ import annotations

from typing import Optional

from fastapi import APIRouter, HTTPException, Query

from clipwright.schema.creative_skill import (
    CreativeSkill,
    CreativeSkillCreateRequest,
    CreativeSkillSummary,
    CreativeSkillUpdateRequest,
)
from clipwright.schema.visual_theme import VisualStyleTheme, VisualThemeCreateRequest
from clipwright.security import validate_id
from clipwright.services.blueprint_resolver import BlueprintResolver
from clipwright.services.creative_skill_store import get_creative_skill_store
from clipwright.services.visual_theme_store import get_visual_theme_store

router = APIRouter(prefix="/api", tags=["creative-assets"])


# ── Creative Skills ──────────────────────────────────────────────────────────


@router.get("/creative-skills", response_model=list[CreativeSkillSummary])
async def list_creative_skills(
    scope: Optional[str] = Query(default=None, description="按适用阶段过滤，如 master/edit/animation"),
    q: Optional[str] = Query(default=None, description="按名称/标签/摘要关键字过滤"),
) -> list[CreativeSkillSummary]:
    return get_creative_skill_store().list_skills(scope=scope, q=q)


@router.get("/creative-skills/{skill_id}", response_model=CreativeSkill)
async def get_creative_skill(skill_id: str) -> CreativeSkill:
    validate_id(skill_id, "skill_id")
    skill = get_creative_skill_store().get_skill(skill_id)
    if skill is None:
        raise HTTPException(status_code=404, detail=f"Skill '{skill_id}' 不存在")
    return skill


@router.post("/creative-skills", response_model=CreativeSkill, status_code=201)
async def create_creative_skill(req: CreativeSkillCreateRequest) -> CreativeSkill:
    try:
        return get_creative_skill_store().create_skill(req)
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc))
    except FileExistsError as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@router.put("/creative-skills/{skill_id}", response_model=CreativeSkill)
async def update_creative_skill(skill_id: str, req: CreativeSkillUpdateRequest) -> CreativeSkill:
    validate_id(skill_id, "skill_id")
    try:
        return get_creative_skill_store().update_skill(skill_id, req)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@router.delete("/creative-skills/{skill_id}")
async def delete_creative_skill(skill_id: str) -> dict:
    validate_id(skill_id, "skill_id")
    try:
        get_creative_skill_store().delete_skill(skill_id)
        return {"deleted": True, "skill_id": skill_id}
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc))


# ── CSS Visual Style Themes ──────────────────────────────────────────────────


@router.get("/visual-themes", response_model=list[VisualStyleTheme])
async def list_visual_themes() -> list[VisualStyleTheme]:
    return get_visual_theme_store().list_themes()


@router.post("/visual-themes", response_model=VisualStyleTheme, status_code=201)
async def create_visual_theme(req: VisualThemeCreateRequest) -> VisualStyleTheme:
    try:
        return get_visual_theme_store().create_or_update_theme(req)
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


# ── Effective Blueprint Preview (Type × Persona Overlay) ─────────────────────


@router.get("/blueprint/preview")
async def preview_blueprint(
    type_id: str = Query(..., description="视频类型 ID"),
    persona_id: Optional[str] = Query(default=None, description="可选叠加的 Persona ID"),
    visual_theme_id: Optional[str] = Query(default=None, description="可选本轮视觉主题覆盖"),
) -> dict:
    validate_id(type_id, "type_id")
    if persona_id:
        validate_id(persona_id, "persona_id")
    overrides = {"visual_theme_id": visual_theme_id} if visual_theme_id else None
    blueprint = BlueprintResolver().resolve(
        type_id=type_id,
        persona_id=persona_id,
        user_overrides=overrides,
    )
    return blueprint.model_dump(mode="json")

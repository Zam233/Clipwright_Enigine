"""两阶段动画生成编排器（M4-BE-2 · Engine 层）。

架构分工（严守插件化边界与 AGENTS.md 不变量 #11/#19/#22）：
- **Engine 负责**：
  1. 维护 Stage A (`AnimationBlueprint`) → `CompiledAnimationPrompt` → Stage B (`mg_def`) 中立契约；
  2. 原子落盘可溯源产物 `artifacts/animation/<clip_id>.plan.json` 与 `<clip_id>.prompt.md`；
  3. 安全白名单门禁 `validate_mg_def_safety()`：拦截 `mg_html`、`<script>`、`javascript:` 与外链 `http(s)://`；
  4. 局部修复闭环：通过语义能力 `visual_judge`（缺插件时如实跳过）检查 Stage B 产物，
     不通过时仅重跑 Stage B 局部修复，**不重跑 Stage A**。
- **Plugin 负责**：具体的蓝图规划策略、代码生成策略与视觉体检评分。
"""

from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Any, Awaitable, Callable, Optional

from clipwright.prompts.m4_workflow import build_stage_b_prompt
from clipwright.schema.animation import (
    AnimationBlueprint,
    CompiledAnimationPrompt,
    TwoStageAnimationResult,
)

_ALLOWED_ELEMENT_TYPES = frozenset({"text", "shape", "line", "circle", "ring", "arc", "image", "bg"})
_DANGEROUS_PATTERN = re.compile(r"<\s*script|javascript:|onerror\s*=|onload\s*=", re.IGNORECASE)
_EXTERNAL_HTTP_RE = re.compile(r"^https?://", re.IGNORECASE)


def _atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".part")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


def validate_mg_def_safety(mg_def: dict[str, Any]) -> list[str]:
    """Engine 硬安全门禁（AGENTS.md 不变量 #22）：严禁原始 HTML/脚本与外链图片流入前端预览。"""
    errors: list[str] = []
    if not isinstance(mg_def, dict):
        return ["mg_def 必须是 JSON 对象"]
    if "mg_html" in mg_def or "html" in mg_def:
        errors.append("禁止包含原始 mg_html / html 字段（预览只消费结构化 mg_def）")
    raw_dump = json.dumps(mg_def, ensure_ascii=False, default=str)
    if _DANGEROUS_PATTERN.search(raw_dump):
        errors.append("检测到危险脚本/事件处理器片段（<script>/javascript:/on*=）")

    elements = mg_def.get("elements")
    if not isinstance(elements, list) or len(elements) == 0:
        errors.append("elements 必须为非空数组")
        return errors

    for idx, el in enumerate(elements):
        if not isinstance(el, dict):
            errors.append(f"elements[{idx}] 必须是对象")
            continue
        etype = str(el.get("type") or "")
        if etype not in _ALLOWED_ELEMENT_TYPES:
            errors.append(f"elements[{idx}].type={etype!r} 不在白名单内")
        if etype == "image":
            src = str(el.get("src") or "").strip()
            if _EXTERNAL_HTTP_RE.match(src):
                errors.append(f"elements[{idx}].src 禁止外链 URL：{src[:60]}")
    return errors


def _default_stage_a_plan(
    *,
    clip_id: str,
    scene_id: str,
    text_segments: list[str],
    duration_sec: float,
    shot_type: str,
    visual_direction: Optional[dict[str, Any]] = None,
) -> AnimationBlueprint:
    vd = dict(visual_direction or {})
    bp = vd.get("creative_blueprint") if isinstance(vd.get("creative_blueprint"), dict) else None
    if bp:
        anim_style = bp.get("animation_style") if isinstance(bp.get("animation_style"), dict) else {}
        if anim_style.get("genre") and not vd.get("animation_style"):
            vd["animation_style"] = anim_style["genre"]
        vtheme = bp.get("visual_theme") if isinstance(bp.get("visual_theme"), dict) else {}
        tokens = vtheme.get("tokens") if isinstance(vtheme.get("tokens"), dict) else {}
        if tokens and not vd.get("color_palette"):
            vd["color_palette"] = {
                "primary": tokens.get("--cw-primary", "#4F6BED"),
                "accent": tokens.get("--cw-accent", "#F59E0B"),
                "surface": tokens.get("--cw-bg", "#0E101A"),
                "caption_text": tokens.get("--cw-text", "#FFFFFF"),
            }
    palette = dict(vd.get("color_palette") or {
        "primary": "#4F6BED",
        "accent": "#F59E0B",
        "surface": "#0E101A",
        "caption_text": "#FFFFFF",
    })
    typography = dict(vd.get("typography") or {
        "heading_font": "Noto Sans SC",
        "body_font": "Noto Sans SC",
    })
    return AnimationBlueprint(
        clip_id=clip_id,
        scene_id=scene_id,
        shot_type=shot_type or "title_reveal",
        motion_intent=f"以 {vd.get('animation_style') or 'editorial_clean'} 风格呈现主体信息，节拍清晰无遮挡",
        duration_sec=max(0.5, float(duration_sec or 3.0)),
        text_segments=list(text_segments or ["标题"]),
        layout_zones=[
            {"zone": "primary_title", "x": 160, "y": 380, "width": 1600, "height": 180},
            {"zone": "accent_line", "x": 960, "y": 600, "width": 420, "height": 6},
        ],
        beats=[
            {"at_sec": 0.0, "action": "enter", "detail": "主标题淡入上浮"},
            {"at_sec": round(min(0.6, max(0.2, duration_sec * 0.2)), 2), "action": "accent", "detail": "强调细线展开"},
            {"at_sec": round(max(0.4, duration_sec - 0.4), 2), "action": "exit", "detail": "柔和淡出"},
        ],
        palette=palette,
        typography=typography,
    )


def _default_stage_b_codegen(
    compiled: CompiledAnimationPrompt,
    *,
    repair_feedback: Optional[list[str]] = None,
) -> dict[str, Any]:
    bp = compiled.blueprint
    primary = bp.palette.get("primary", "#4F6BED")
    accent = bp.palette.get("accent", "#F59E0B")
    text_color = bp.palette.get("caption_text", "#FFFFFF")
    font = bp.typography.get("heading_font", "Noto Sans SC")
    # 清理可能残留的字面 \n 转义符
    cleaned_lines = [str(seg).replace("\\n", "\n").strip() for seg in (bp.text_segments or ["标题"])]
    title_text = "\n".join(ln for ln in cleaned_lines if ln) or "标题"

    return {
        "animation_id": f"mg_{bp.clip_id}",
        "shot_type": bp.shot_type,
        "duration_sec": bp.duration_sec,
        "width": bp.width,
        "height": bp.height,
        "style": {
            "background": "transparent",
            "font_family": font,
        },
        "params": {},
        "elements": [
            {
                "type": "line",
                "x": bp.width // 2,
                "y": int(bp.height * 0.60),
                "width": 360,
                "height": 6,
                "color": accent,
                "opacity": 0.95,
            },
            {
                "type": "text",
                "content": title_text,
                "x": 160,
                "y": int(bp.height * 0.36),
                "width": bp.width - 320,
                "font_size": 72,
                "line_height": 1.35,
                "font_weight": "bold",
                "font_color": text_color,
                "text_align": "center",
                "text_shadow": f"0 4px 18px {primary}66",
                "opacity": 1.0,
            },
        ],
        "repair_notes": list(repair_feedback or []),
    }


async def run_two_stage_animation(
    *,
    workspace_root: Path,
    clip_id: str,
    scene_id: str = "",
    text_segments: Optional[list[str]] = None,
    duration_sec: float = 3.0,
    shot_type: str = "title_reveal",
    visual_direction: Optional[dict[str, Any]] = None,
    stage_a_planner: Optional[Callable[..., Awaitable[dict[str, Any]]]] = None,
    stage_b_generator: Optional[Callable[..., Awaitable[dict[str, Any]]]] = None,
    judge_callable: Optional[Callable[..., Awaitable[dict[str, Any]]]] = None,
    max_stage_b_repairs: int = 2,
) -> TwoStageAnimationResult:
    """执行 Stage A → 产物落盘 → Stage B → 安全门禁 + VLM 局部修复闭环。"""
    safe_clip = re.sub(r"[^a-zA-Z0-9_.-]+", "_", str(clip_id or "clip"))[:80]

    # ── Stage A：结构化蓝图规划（只跑一次，Stage B 修复不重跑 Stage A）──
    if stage_a_planner is not None:
        raw_bp = await stage_a_planner(
            clip_id=safe_clip,
            scene_id=scene_id,
            text_segments=text_segments or [],
            duration_sec=duration_sec,
            shot_type=shot_type,
            visual_direction=visual_direction,
        )
        blueprint = AnimationBlueprint.model_validate(raw_bp)
    else:
        blueprint = _default_stage_a_plan(
            clip_id=safe_clip,
            scene_id=scene_id,
            text_segments=text_segments or [],
            duration_sec=duration_sec,
            shot_type=shot_type,
            visual_direction=visual_direction,
        )

    art_dir = Path(workspace_root) / "artifacts" / "animation"
    plan_rel = f"artifacts/animation/{safe_clip}.plan.json"
    prompt_rel = f"artifacts/animation/{safe_clip}.prompt.md"
    _atomic_write_text(
        art_dir / f"{safe_clip}.plan.json",
        json.dumps(blueprint.model_dump(mode="json"), ensure_ascii=False, indent=2),
    )

    prompt_md = build_stage_b_prompt(blueprint.model_dump(mode="json"), visual_direction)
    _atomic_write_text(art_dir / f"{safe_clip}.prompt.md", prompt_md)

    compiled = CompiledAnimationPrompt(
        clip_id=safe_clip,
        blueprint=blueprint,
        prompt_markdown=prompt_md,
        plan_artifact_path=plan_rel,
        prompt_artifact_path=prompt_rel,
    )

    # ── Stage B：结构化 MG 生成 + 安全门禁 + 局部修复闭环 ──
    feedback: list[str] = []
    repair_attempts = 0
    mg_def: dict[str, Any] = {}
    safety_errors: list[str] = []
    verdict: Optional[dict[str, Any]] = None

    for attempt in range(max(0, int(max_stage_b_repairs)) + 1):
        if attempt > 0:
            repair_attempts += 1
            compiled = compiled.model_copy(
                update={
                    "prompt_markdown": build_stage_b_prompt(
                        blueprint.model_dump(mode="json"),
                        visual_direction,
                        repair_feedback=feedback,
                    )
                }
            )
            _atomic_write_text(art_dir / f"{safe_clip}.prompt.md", compiled.prompt_markdown)

        if stage_b_generator is not None:
            mg_def = await stage_b_generator(compiled=compiled, repair_feedback=feedback)
        else:
            mg_def = _default_stage_b_codegen(compiled, repair_feedback=feedback)

        safety_errors = validate_mg_def_safety(mg_def)
        if safety_errors:
            feedback = [f"[SAFETY] {e}" for e in safety_errors]
            continue

        if judge_callable is not None:
            verdict = await judge_callable(mg_def=mg_def, blueprint=blueprint.model_dump(mode="json"))
            if isinstance(verdict, dict) and verdict.get("passed") is False:
                issues = verdict.get("issues") or []
                feedback = [
                    str(it.get("suggested_fix") or it.get("message") or "修复视觉体检问题")
                    for it in issues
                    if isinstance(it, dict)
                ] or ["修正视觉体检未通过项"]
                continue

        break

    return TwoStageAnimationResult(
        clip_id=safe_clip,
        scene_id=scene_id,
        mg_def=mg_def,
        plan_artifact_path=plan_rel,
        prompt_artifact_path=prompt_rel,
        safe_validated=len(safety_errors) == 0,
        safety_errors=safety_errors,
        judge_verdict=verdict,
        repair_attempts=repair_attempts,
    )

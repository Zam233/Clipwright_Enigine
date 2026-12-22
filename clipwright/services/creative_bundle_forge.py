"""TypeForge 与 PersonaForge（ChatForge）共享的六元组合工坊核心引擎。

职责：
1. 动态拼装当前引擎可用的真实资产目录（语义能力、Creative Skills、CSS 视觉主题、素材库），
   作为系统提示词上下文注入 LLM，避免模型编造不存在的 ID；
2. 统一合并 AI 与前端右侧 `SixElementBundleEditor` 回传的 `CreativeBundle` 增量 patch；
3. 校验、归一化并原子落盘 AI 提炼出的新 `SKILL.md`（`forged_skills`）。
"""

from __future__ import annotations

import re
from typing import Any

from clipwright.schema.creative_bundle import CreativeBundle, _coerce_prompt_bundle
from clipwright.schema.creative_skill import CreativeSkillCreateRequest
from clipwright.services.creative_skill_store import get_creative_skill_store
from clipwright.services.visual_theme_store import get_visual_theme_store


def build_catalog_context_prompt() -> str:
    """组装当前可用的真实六元资产清单，供 TypeForge / PersonaForge LLM 精准勾选。"""
    skills = get_creative_skill_store().list_skills()
    themes = get_visual_theme_store().list_themes()

    lines: list[str] = ["\n## 当前系统可用的真实六元资产清单（只能从以下真实 ID 中选择，禁止编造不存在的 ID）"]

    if themes:
        lines.append("### 可选 CSS 视频视觉主题（visual_theme_id）")
        for t in themes[:12]:
            lines.append(f"- `{t.id}`：{t.name} — {t.description[:60]}")

    if skills:
        lines.append("### 已有声明式方法论技能（bundle.skills）")
        for s in skills[:16]:
            lines.append(f"- `{s.id}`：{s.name}（{s.summary[:60]}）")

    lines.append("### 常用语义能力（bundle.capabilities.preferred / disabled）")
    lines.append(
        "- `web_search`, `web_images`, `speech_transcribe`, `video_trim`, `generate_mg_batch`, "
        "`subtitle_align`, `audio_mix`, `frame_check`"
    )
    lines.append(
        "若现有 Skill 无法满足用户的独门方法论，可在输出中附带 `forged_skills` 数组，"
        "每项包含 `{id, name, summary, trigger_when, scope, playbook_md}`，系统将在用户保存时自动落盘为标准 SKILL.md。"
    )
    return "\n".join(lines)


def merge_bundle_draft(base: dict[str, Any] | None, patch: dict[str, Any] | None) -> dict[str, Any]:
    """将部分六元 patch 合并到当前 bundle 字典，并经 CreativeBundle 校验归一。"""
    cur = CreativeBundle.model_validate(base) if isinstance(base, dict) and base else CreativeBundle()
    if not isinstance(patch, dict) or not patch:
        return cur.normalized().model_dump(mode="json")

    cur_dict = cur.model_dump(mode="json")

    if isinstance(patch.get("capabilities"), dict):
        caps = dict(cur_dict.get("capabilities") or {})
        for k in ("preferred", "required", "disabled"):
            if isinstance(patch["capabilities"].get(k), list):
                caps[k] = [str(x).strip() for x in patch["capabilities"][k] if str(x).strip()]
        cur_dict["capabilities"] = caps

    if isinstance(patch.get("skills"), list):
        cur_dict["skills"] = [str(x).strip() for x in patch["skills"] if str(x).strip()]

    if isinstance(patch.get("media_sources"), list):
        cur_dict["media_sources"] = [str(x).strip() for x in patch["media_sources"] if str(x).strip()]

    if "visual_theme_id" in patch and isinstance(patch["visual_theme_id"], str):
        cur_dict["visual_theme_id"] = patch["visual_theme_id"].strip()

    if isinstance(patch.get("animation_style"), dict):
        anim = dict(cur_dict.get("animation_style") or {})
        for k in ("genre", "motion_temperament"):
            if k in patch["animation_style"] and isinstance(patch["animation_style"][k], str):
                anim[k] = patch["animation_style"][k].strip()
        for k in ("visual_metaphors", "forbidden_effects"):
            if isinstance(patch["animation_style"].get(k), list):
                anim[k] = [str(x).strip() for x in patch["animation_style"][k] if str(x).strip()]
        cur_dict["animation_style"] = anim

    if patch.get("prompts") is not None:
        coerced_patch = _coerce_prompt_bundle(patch["prompts"])
        existing_prompts = _coerce_prompt_bundle(cur_dict.get("prompts"))
        # 如果 patch 传的是完整 slots 字典（来自前端编辑器），以 patch 为准；否则增量合并
        if isinstance(patch["prompts"], dict) and "slots" in patch["prompts"]:
            cur_dict["prompts"] = coerced_patch.model_dump(mode="json")
        else:
            merged_slots = dict(existing_prompts.slots)
            merged_slots.update(coerced_patch.slots)
            cur_dict["prompts"] = {"slots": {k: v.model_dump(mode="json") for k, v in merged_slots.items()}, "version": 1}

    return CreativeBundle.model_validate(cur_dict).normalized().model_dump(mode="json")


def _slugify_skill_id(raw: str, idx: int) -> str:
    s = re.sub(r"[^a-z0-9_-]+", "_", (raw or "").strip().lower()).strip("_-")
    if len(s) < 2:
        s = f"forged_skill_{idx + 1}"
    if not s[0].isalnum():
        s = f"s_{s}"
    return s[:64]


def normalize_forged_skills(raw_skills: Any) -> list[dict[str, Any]]:
    """清洗 AI 产出的新 Skill 草案列表，保证前端与落盘零脏数据。"""
    if not isinstance(raw_skills, list):
        return []
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for idx, item in enumerate(raw_skills):
        if not isinstance(item, dict):
            continue
        sid = _slugify_skill_id(str(item.get("id") or item.get("name") or ""), idx)
        if sid in seen:
            continue
        seen.add(sid)
        name = str(item.get("name") or sid).strip()
        scope_raw = item.get("scope")
        valid_scopes = {"master", "structure", "material", "edit", "animation", "audio", "subtitle", "quality"}
        scopes = (
            [str(sc).strip() for sc in scope_raw if str(sc).strip() in valid_scopes]
            if isinstance(scope_raw, list)
            else []
        ) or ["master"]
        out.append({
            "id": sid,
            "name": name,
            "summary": str(item.get("summary") or "").strip(),
            "tags": [str(t).strip() for t in (item.get("tags") or []) if str(t).strip()],
            "scope": scopes,
            "trigger_when": str(item.get("trigger_when") or "").strip(),
            "required_capabilities": [
                str(c).strip() for c in (item.get("required_capabilities") or []) if str(c).strip()
            ],
            "playbook_md": str(item.get("playbook_md") or "").strip(),
            "anti_patterns": [str(a).strip() for a in (item.get("anti_patterns") or []) if str(a).strip()],
            "examples": [str(e).strip() for e in (item.get("examples") or []) if str(e).strip()],
            "selected": bool(item.get("selected", True)),
        })
    return out


def commit_forged_skills(forged_skills: list[dict[str, Any]] | None) -> list[str]:
    """原子落盘所有勾选的 forged_skills 到用户 Skill 仓库，返回最终保存的 skill_id 列表。"""
    selected_reqs: list[CreativeSkillCreateRequest] = []
    for item in normalize_forged_skills(forged_skills):
        if item.get("selected") is False:
            continue
        if not item.get("playbook_md") and not item.get("summary"):
            continue
        selected_reqs.append(
            CreativeSkillCreateRequest(
                id=item["id"],
                name=item["name"],
                summary=item["summary"],
                tags=item["tags"],
                scope=item["scope"],
                trigger_when=item["trigger_when"],
                required_capabilities=item["required_capabilities"],
                playbook_md=item["playbook_md"],
                anti_patterns=item["anti_patterns"],
                examples=item["examples"],
            )
        )
    if not selected_reqs:
        return []
    saved = get_creative_skill_store().ensure_forged_skills(selected_reqs)
    return [s.id for s in saved]

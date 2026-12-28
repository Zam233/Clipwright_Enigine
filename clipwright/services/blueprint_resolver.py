"""BlueprintResolver — 视频类型（工艺基线）× Persona（频道叠加）确定性合成器。

严格遵循 PRD §3.5 合并规则与不变量 #23 分层优先级：
1. ``capabilities``：preferred/required 并集（Persona 在前），disabled 并集优先最高并从 preferred/required 剔除；
2. ``skills``：Persona 专属 Skill 排在前列 + Type 默认 Skill 去重，并补全为 ``CreativeSkillSummary``；
3. ``media_sources``：用户本轮勾选 > Persona 私域库 > Type 推荐库；
4. ``visual_theme``：``user_override_theme or persona.visual_theme_id or type.visual_theme_id or "editorial_dark_gold"``；
5. ``animation_style``：以 Type 为基线，Persona 非空覆盖 ``genre / motion_temperament``，``visual_metaphors / forbidden_effects`` 并集去重；
6. ``prompts`` & 频道信息：``Type.prompts < Persona.prompts`` 分层拼接，并挂载 ``voice_id`` / ``exemplars`` / ``knowledge_count`` 与逐字段 ``provenance``。
"""

from __future__ import annotations

from typing import Any, Optional

from clipwright.category.registry import CategoryRegistry
from clipwright.persona.repository import PersonaRepository
from clipwright.schema.category_spec import PromptBundle, PromptSlot
from clipwright.schema.creative_bundle import (
    AnimationStyleGuide,
    BlueprintProvenance,
    CapabilityPrefs,
    CreativeBundle,
    EffectiveCreativeBlueprint,
    ProvenanceSource,
    StageOrchestrationHint,
    migrate_legacy_persona_to_bundle,
    migrate_legacy_type_to_bundle,
)
from clipwright.schema.creative_skill import CreativeSkillSummary
from clipwright.services.creative_skill_store import (
    CreativeSkillStore,
    get_creative_skill_store,
)
from clipwright.services.visual_theme_store import (
    VisualThemeStore,
    get_visual_theme_store,
)

DEFAULT_VISUAL_THEME_ID = "editorial_dark_gold"


def _dedupe(items: list[str]) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    for raw in items:
        s = str(raw or "").strip()
        if s and s not in seen:
            seen.add(s)
            out.append(s)
    return out


def _coerce_orchestration_hint(value: Any) -> StageOrchestrationHint:
    if isinstance(value, StageOrchestrationHint):
        return value.normalized()
    if isinstance(value, dict):
        try:
            return StageOrchestrationHint.model_validate(value).normalized()
        except Exception:
            return StageOrchestrationHint()
    return StageOrchestrationHint()


def _merge_stage_orchestration(
    type_hint: StageOrchestrationHint,
    persona_hint: StageOrchestrationHint,
    user_override: Any,
) -> tuple[StageOrchestrationHint, ProvenanceSource]:
    """合并 type / persona / 用户局部覆盖的软性编排建议。

    优先级：用户 override > Persona > Type；局部覆盖只替换显式给出的部分字段
    （例如 Persona 只覆盖 `stage_notes` 时必须保留 Type 的 `recommended_order`）。
    `optional_stages` 做并集保留双方语义；`stage_notes` 按阶段逐键覆盖。
    """
    t_hint = type_hint.normalized()
    p_hint = persona_hint.normalized()
    u_hint = _coerce_orchestration_hint(user_override)

    recommended = (
        u_hint.recommended_order
        or p_hint.recommended_order
        or t_hint.recommended_order
    )
    optional = _dedupe(
        list(t_hint.optional_stages)
        + list(p_hint.optional_stages)
        + list(u_hint.optional_stages)
    )
    notes: dict[str, str] = {}
    notes.update(t_hint.stage_notes)
    notes.update(p_hint.stage_notes)
    notes.update(u_hint.stage_notes)
    rationale = u_hint.rationale or p_hint.rationale or t_hint.rationale
    merged = StageOrchestrationHint(
        recommended_order=recommended,
        optional_stages=optional,
        stage_notes=notes,
        rationale=rationale,
    ).normalized()

    t_has = not t_hint.is_empty()
    p_has = not p_hint.is_empty()
    u_has = not u_hint.is_empty()
    if u_has:
        source: ProvenanceSource = "override"
    elif t_has and p_has:
        source = "merged"
    elif p_has:
        source = "persona"
    elif t_has:
        source = "type"
    else:
        source = "default"
    return merged, source


class BlueprintResolver:
    """将 VideoType + 可选 Persona + 本轮覆盖合成为唯一权威 EffectiveCreativeBlueprint。"""

    def __init__(
        self,
        skill_store: CreativeSkillStore | None = None,
        theme_store: VisualThemeStore | None = None,
        persona_repo: PersonaRepository | None = None,
    ) -> None:
        self._skill_store = skill_store or get_creative_skill_store()
        self._theme_store = theme_store or get_visual_theme_store()
        self._persona_repo = persona_repo

    def _get_persona_repo(self) -> PersonaRepository:
        if self._persona_repo is None:
            self._persona_repo = PersonaRepository.from_settings()
        return self._persona_repo

    def _extract_type_bundle(self, type_id: str) -> tuple[str, CreativeBundle]:
        tid = (type_id or "").strip() or "knowledge_longform"
        plugin = CategoryRegistry.get(tid)
        if plugin is None:
            # 独立调用（未启动 app 注册表 / 单测）时回退内置官方类型蓝图，
            # 否则内置类型的 stage_orchestration / 主题 / 能力会静默丢失。
            try:
                from clipwright.category.builtin_bundles import get_builtin_type_bundle

                builtin = get_builtin_type_bundle(tid)
                if builtin is not None:
                    return tid, builtin.normalized()
            except Exception:
                pass
            return tid, CreativeBundle()

        type_name = str(getattr(plugin, "name", tid) or tid)
        if hasattr(plugin, "get_creative_bundle"):
            try:
                bundle = plugin.get_creative_bundle()
                if isinstance(bundle, CreativeBundle):
                    return type_name, bundle.normalized()
            except Exception:
                pass

        # 回退到旧属性迁移
        raw: dict[str, Any] = {}
        spec = getattr(plugin, "spec", None)
        if spec is not None and hasattr(spec, "model_dump"):
            raw = spec.model_dump()
        elif hasattr(plugin, "prompts"):
            raw["prompts"] = getattr(plugin, "prompts")
        if hasattr(plugin, "get_shot_params"):
            try:
                raw["shot_params"] = plugin.get_shot_params({})
            except Exception:
                pass
        return type_name, migrate_legacy_type_to_bundle(raw)

    def _extract_persona_bundle(
        self,
        persona_id: str | None,
    ) -> tuple[str, CreativeBundle, dict[str, Any]]:
        pid = (persona_id or "").strip()
        if not pid or pid == "default":
            return "", CreativeBundle(), {}

        repo = self._get_persona_repo()
        if not repo.exists(pid):
            return "", CreativeBundle(), {}

        manifest = repo.load_manifest(pid)
        pname = str(getattr(manifest, "persona_name", pid) or pid)

        # 优先消费新版一等 bundle（M3 起）
        explicit_bundle = getattr(manifest, "bundle", None)
        meta: dict[str, Any] = {
            "voice_id": str(getattr(manifest, "voice_id", "") or "").strip(),
            "positioning": str(getattr(manifest, "positioning", "") or "").strip(),
            "audience": str(getattr(manifest, "audience", "") or "").strip(),
            "knowledge_domains": list(getattr(manifest, "knowledge_domains", []) or []),
            "brand_assets": dict(getattr(manifest, "brand_assets", {}) or {}),
            "exemplars": [
                e.model_dump(mode="json") if hasattr(e, "model_dump") else dict(e)
                for e in (getattr(manifest, "exemplars", []) or [])
                if isinstance(e, dict) or hasattr(e, "model_dump")
            ],
            "knowledge_count": len(getattr(manifest, "knowledge", []) or []),
        }

        if isinstance(explicit_bundle, CreativeBundle):
            bundle = explicit_bundle.normalized()
        else:
            # 内存兼容迁移旧 ParameterLayer + vision_prompt
            param_dict = (
                manifest.parameter.model_dump(mode="json")
                if getattr(manifest, "parameter", None) is not None
                else {}
            )
            vision_text = ""
            try:
                if hasattr(repo, "load_vision_prompt"):
                    vision_text = repo.load_vision_prompt(pid) or ""
            except Exception:
                vision_text = ""
            bundle, migrated_meta = migrate_legacy_persona_to_bundle(
                param_dict,
                legacy_prompt=getattr(manifest, "prompt_overrides", None),
                vision_prompt=vision_text,
            )
            for k, v in migrated_meta.items():
                if not meta.get(k) and v:
                    meta[k] = v

        return pname, bundle, meta

    def resolve(
        self,
        type_id: str,
        persona_id: Optional[str] = None,
        user_overrides: Optional[dict[str, Any]] = None,
        *,
        type_bundle_override: Optional[CreativeBundle] = None,
        persona_bundle_override: Optional[CreativeBundle] = None,
    ) -> EffectiveCreativeBlueprint:
        """确定性合成 EffectiveCreativeBlueprint 并输出逐项 provenance 溯源。"""
        overrides = dict(user_overrides or {})
        tid = (type_id or "").strip() or "knowledge_longform"
        pid = (persona_id or "").strip()
        if pid == "default":
            pid = ""

        if type_bundle_override is not None:
            type_name, t_bundle = tid, type_bundle_override.normalized()
        else:
            type_name, t_bundle = self._extract_type_bundle(tid)

        if persona_bundle_override is not None:
            persona_name, p_bundle, p_meta = pid, persona_bundle_override.normalized(), {}
        else:
            persona_name, p_bundle, p_meta = self._extract_persona_bundle(pid)

        prov = BlueprintProvenance()

        # ── 1. Capabilities ──────────────────────────────────────────────────
        disabled = _dedupe(t_bundle.capabilities.disabled + p_bundle.capabilities.disabled)
        if isinstance(overrides.get("disabled_capabilities"), list):
            disabled = _dedupe(disabled + [str(x) for x in overrides["disabled_capabilities"]])
        disabled_set = set(disabled)

        # Persona preferred 在前，Type preferred 在后；显式禁用优先级最高
        preferred = [
            c
            for c in _dedupe(p_bundle.capabilities.preferred + t_bundle.capabilities.preferred)
            if c not in disabled_set
        ]
        required = [
            c
            for c in _dedupe(t_bundle.capabilities.required + p_bundle.capabilities.required)
            if c not in disabled_set
        ]
        capabilities = CapabilityPrefs(preferred=preferred, required=required, disabled=disabled)

        t_caps = set(t_bundle.capabilities.preferred + t_bundle.capabilities.required + t_bundle.capabilities.disabled)
        p_caps = set(p_bundle.capabilities.preferred + p_bundle.capabilities.required + p_bundle.capabilities.disabled)
        for cap in _dedupe(preferred + required + disabled):
            if cap in p_caps and cap in t_caps:
                prov.capabilities[cap] = "merged"
            elif cap in p_caps:
                prov.capabilities[cap] = "persona"
            elif cap in t_caps:
                prov.capabilities[cap] = "type"
            else:
                prov.capabilities[cap] = "override"

        # ── 2. Creative Skills（Persona 在前，Type 在后）─────────────────────
        merged_skill_ids = _dedupe(p_bundle.skills + t_bundle.skills)
        skill_summaries: list[CreativeSkillSummary] = []
        p_skills_set = set(p_bundle.skills)
        t_skills_set = set(t_bundle.skills)
        for sid in merged_skill_ids:
            skill_obj = self._skill_store.get_skill(sid)
            if skill_obj is not None:
                skill_summaries.append(skill_obj.to_summary())
            else:
                # 若引用了尚未安装的 Skill，保留占位摘要便于前端提示
                skill_summaries.append(
                    CreativeSkillSummary(id=sid, name=sid, summary="（未找到该 Skill 定义）")
                )
            if sid in p_skills_set and sid in t_skills_set:
                prov.skills[sid] = "merged"
            elif sid in p_skills_set:
                prov.skills[sid] = "persona"
            else:
                prov.skills[sid] = "type"

        # ── 3. Media Sources（用户本轮勾选 > Persona 私域库 > Type 推荐库）─────
        user_sources = [str(s) for s in (overrides.get("media_sources") or []) if str(s).strip()]
        media_sources = _dedupe(user_sources + p_bundle.media_sources + t_bundle.media_sources)
        u_src_set = set(user_sources)
        p_src_set = set(p_bundle.media_sources)
        for src in media_sources:
            if src in u_src_set:
                prov.media_sources[src] = "override"
            elif src in p_src_set:
                prov.media_sources[src] = "persona"
            else:
                prov.media_sources[src] = "type"

        # ── 4. Visual Theme（override > Persona > Type > default）────────────
        override_theme = str(overrides.get("visual_theme_id") or "").strip()
        if override_theme:
            chosen_theme_id = override_theme
            prov.visual_theme = "override"
        elif p_bundle.visual_theme_id:
            chosen_theme_id = p_bundle.visual_theme_id
            prov.visual_theme = "persona"
        elif t_bundle.visual_theme_id:
            chosen_theme_id = t_bundle.visual_theme_id
            prov.visual_theme = "type"
        else:
            chosen_theme_id = DEFAULT_VISUAL_THEME_ID
            prov.visual_theme = "default"

        visual_theme = (
            self._theme_store.get_theme(chosen_theme_id)
            or self._theme_store.get_theme(DEFAULT_VISUAL_THEME_ID)
        )
        if visual_theme is not None:
            chosen_theme_id = visual_theme.id

        # ── 5. Animation Style ───────────────────────────────────────────────
        if p_bundle.animation_style.genre:
            anim_genre = p_bundle.animation_style.genre
            prov.animation_style_genre = "persona"
        elif t_bundle.animation_style.genre:
            anim_genre = t_bundle.animation_style.genre
            prov.animation_style_genre = "type"
        else:
            anim_genre = "editorial_clean"
            prov.animation_style_genre = "default"

        if p_bundle.animation_style.motion_temperament:
            anim_temp = p_bundle.animation_style.motion_temperament
            prov.animation_style_temperament = "persona"
        elif t_bundle.animation_style.motion_temperament:
            anim_temp = t_bundle.animation_style.motion_temperament
            prov.animation_style_temperament = "type"
        else:
            anim_temp = ""
            prov.animation_style_temperament = "default"

        animation_style = AnimationStyleGuide(
            genre=anim_genre,
            visual_metaphors=_dedupe(
                t_bundle.animation_style.visual_metaphors + p_bundle.animation_style.visual_metaphors
            ),
            motion_temperament=anim_temp,
            forbidden_effects=_dedupe(
                t_bundle.animation_style.forbidden_effects + p_bundle.animation_style.forbidden_effects
            ),
        )

        # ── 6. Prompts（Type < Persona 分层拼接，遵守不变量 #23）────────────
        merged_slots: dict[str, PromptSlot] = {}
        all_slot_keys = _dedupe(
            list(t_bundle.prompts.slots.keys()) + list(p_bundle.prompts.slots.keys())
        )
        for key in all_slot_keys:
            t_txt = t_bundle.prompts.text_of(key).strip()
            p_txt = p_bundle.prompts.text_of(key).strip()
            if t_txt and p_txt:
                merged_slots[key] = PromptSlot(text=f"[类型工艺] {t_txt}\n[人格风格] {p_txt}")
                prov.prompts[key] = "merged"
            elif p_txt:
                merged_slots[key] = PromptSlot(text=p_txt)
                prov.prompts[key] = "persona"
            elif t_txt:
                merged_slots[key] = PromptSlot(text=t_txt)
                prov.prompts[key] = "type"

        merged_prompts = PromptBundle(slots=merged_slots).normalized()

        # ── Voice（用户本轮覆盖 > Persona 绑定）─────────────────────────────
        override_voice = str(overrides.get("voice_id") or "").strip()
        if override_voice:
            voice_id = override_voice
            prov.voice_id = "override"
        elif p_meta.get("voice_id"):
            voice_id = str(p_meta["voice_id"])
            prov.voice_id = "persona"
        else:
            voice_id = ""
            prov.voice_id = "default"

        # ── Stage Orchestration（软性编排建议：override > persona > type）────
        orch_hint, orch_source = _merge_stage_orchestration(
            t_bundle.stage_orchestration,
            p_bundle.stage_orchestration,
            overrides.get("stage_orchestration"),
        )
        prov.stage_orchestration = orch_source

        return EffectiveCreativeBlueprint(
            type_id=tid,
            type_name=type_name,
            persona_id=pid,
            persona_name=persona_name,
            capabilities=capabilities,
            skills=skill_summaries,
            media_sources=media_sources,
            visual_theme_id=chosen_theme_id,
            visual_theme=visual_theme,
            animation_style=animation_style,
            prompts=merged_prompts,
            stage_orchestration=orch_hint,
            voice_id=voice_id,
            positioning=str(p_meta.get("positioning") or ""),
            audience=str(p_meta.get("audience") or ""),
            knowledge_domains=list(p_meta.get("knowledge_domains") or []),
            brand_assets=dict(p_meta.get("brand_assets") or {}),
            exemplars=list(p_meta.get("exemplars") or []),
            knowledge_count=int(p_meta.get("knowledge_count") or 0),
            provenance=prov,
        )


def resolve_creative_blueprint(
    type_id: str,
    persona_id: Optional[str] = None,
    user_overrides: Optional[dict[str, Any]] = None,
) -> EffectiveCreativeBlueprint:
    """快捷入口：使用全局仓库合成 EffectiveCreativeBlueprint。"""
    return BlueprintResolver().resolve(
        type_id=type_id,
        persona_id=persona_id,
        user_overrides=user_overrides,
    )

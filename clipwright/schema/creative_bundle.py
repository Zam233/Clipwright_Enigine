"""统一六元组合蓝图（CreativeBundle）契约与旧数据无损迁移器。

核心设计：
- 视频类型（导演工艺包）与 Persona（频道基因叠加包）共享同一份零量化参数的 ``CreativeBundle``；
- 六元要素：
  1. ``capabilities``：语义能力偏好（``preferred / required / disabled``，绝不写死工具名）；
  2. ``skills``：挂载的声明式 ``CreativeSkill`` ID 列表；
  3. ``media_sources``：绑定的素材库源 ID 列表；
  4. ``visual_theme_id``：CSS 视频视觉主题 ID；
  5. ``animation_style``：动效风格与视觉隐喻指导；
  6. ``prompts``：结构化导演提示词（复用 ``PromptBundle``）；
- 提供 ``migrate_legacy_type_to_bundle`` 与 ``migrate_legacy_persona_to_bundle``，保证老工程与存量 YAML 无损迁移。
"""

from __future__ import annotations

from typing import Any, Literal, Optional

from pydantic import BaseModel, ConfigDict, Field, field_validator

from clipwright.schema.category_spec import PromptBundle, PromptSlot
from clipwright.schema.creative_skill import CreativeSkillSummary
from clipwright.schema.visual_theme import VisualStyleTheme

#: 合法阶段名（与主 Agent 可派发的创作阶段保持一致）
ORCHESTRATION_STAGES: tuple[str, ...] = (
    "structure",
    "material",
    "edit",
    "animation",
    "audio",
    "quality",
)


def _dedupe_str(items: list[str] | tuple[str, ...] | None) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    for raw in items or []:
        s = str(raw or "").strip()
        if s and s not in seen:
            seen.add(s)
            out.append(s)
    return out


class StageOrchestrationHint(BaseModel):
    """视频类型给主 Agent 的子 Agent 软性编排建议（非强约束、非串行管线）。

    所有字段均允许为空：空对象表示该类型不提供编排偏好。
    `recommended_order` / `optional_stages` / `stage_notes` 只接受合法阶段名，
    未知阶段、未知字段或非字符串备注一律校验失败（见 B2.3 / F21_T2_02/04）。
    """

    model_config = ConfigDict(extra="forbid")

    recommended_order: list[str] = Field(
        default_factory=list,
        description="推荐阶段顺序（软建议，主 Agent 可自主调整）",
    )
    optional_stages: list[str] = Field(
        default_factory=list,
        description="可跳过/可选的阶段列表",
    )
    stage_notes: dict[str, str] = Field(
        default_factory=dict,
        description="按阶段给出的自然语言备注",
    )
    rationale: str = Field(
        default="",
        description="给出该编排建议的自然语言依据",
    )

    @field_validator("recommended_order", "optional_stages", mode="before")
    @classmethod
    def _validate_stage_list(cls, value: Any) -> list[str]:
        if value is None:
            return []
        if isinstance(value, (str, bytes)) or not isinstance(value, (list, tuple)):
            raise ValueError("阶段列表必须是字符串列表")
        out: list[str] = []
        for raw in value:
            if not isinstance(raw, str):
                raise ValueError(f"阶段名必须是字符串，收到 {type(raw).__name__}")
            name = raw.strip()
            if name not in ORCHESTRATION_STAGES:
                raise ValueError(
                    f"未知阶段名 {raw!r}（合法阶段：{', '.join(ORCHESTRATION_STAGES)}）"
                )
            out.append(name)
        return out

    @field_validator("stage_notes", mode="before")
    @classmethod
    def _validate_stage_notes(cls, value: Any) -> dict[str, str]:
        if value is None:
            return {}
        if not isinstance(value, dict):
            raise ValueError("stage_notes 必须是 {阶段名: 字符串} 映射")
        out: dict[str, str] = {}
        for raw_key, raw_val in value.items():
            if not isinstance(raw_key, str):
                raise ValueError("stage_notes 的阶段名必须是字符串")
            key = raw_key.strip()
            if key not in ORCHESTRATION_STAGES:
                raise ValueError(
                    f"stage_notes 含未知阶段名 {raw_key!r}"
                    f"（合法阶段：{', '.join(ORCHESTRATION_STAGES)}）"
                )
            if not isinstance(raw_val, str):
                raise ValueError(
                    f"stage_notes[{key!r}] 的值必须是字符串，收到 {type(raw_val).__name__}"
                )
            out[key] = raw_val
        return out

    @field_validator("rationale", mode="before")
    @classmethod
    def _validate_rationale(cls, value: Any) -> str:
        if value is None:
            return ""
        if not isinstance(value, str):
            raise ValueError(f"rationale 必须是字符串，收到 {type(value).__name__}")
        return value

    def normalized(self) -> "StageOrchestrationHint":
        """去重空白与重复项，保留用户语义与顺序。"""
        notes: dict[str, str] = {}
        for key, val in (self.stage_notes or {}).items():
            k = str(key or "").strip()
            v = str(val or "").strip()
            if k and v:
                notes[k] = v
        return StageOrchestrationHint(
            recommended_order=_dedupe_str(self.recommended_order),
            optional_stages=_dedupe_str(self.optional_stages),
            stage_notes=notes,
            rationale=str(self.rationale or "").strip(),
        )

    def is_empty(self) -> bool:
        return not (
            self.recommended_order
            or self.optional_stages
            or self.stage_notes
            or (self.rationale or "").strip()
        )


class CapabilityPrefs(BaseModel):
    """语义能力偏好（严格只写语义能力名，对齐不变量 #11/#12）。"""

    preferred: list[str] = Field(default_factory=list)
    required: list[str] = Field(default_factory=list)
    disabled: list[str] = Field(default_factory=list)

    def normalized(self) -> "CapabilityPrefs":
        disabled = _dedupe_str(self.disabled)
        disabled_set = set(disabled)
        preferred = [c for c in _dedupe_str(self.preferred) if c not in disabled_set]
        required = [c for c in _dedupe_str(self.required) if c not in disabled_set]
        return CapabilityPrefs(
            preferred=preferred,
            required=required,
            disabled=disabled,
        )


class AnimationStyleGuide(BaseModel):
    """自然语言动画风格与视觉隐喻指导（取代无意义动画密度数值）。"""

    genre: str = Field(
        default="",
        description="动效流派标识，如 editorial_clean / kinetic_bold / vibe_wire / handdrawn / cinematic_card",
    )
    visual_metaphors: list[str] = Field(
        default_factory=list,
        description="偏好视觉隐喻（如因果图/时间轴/数据对比卡/前景大字击穿）",
    )
    motion_temperament: str = Field(
        default="",
        description="自然语言动效气质（如「克制稳重、入场干脆、稳态零晃动」）",
    )
    forbidden_effects: list[str] = Field(
        default_factory=list,
        description="明确禁用的特效（如「廉价故障闪烁」「高频晃动」）",
    )

    def is_empty(self) -> bool:
        return not (
            (self.genre or "").strip()
            or self.visual_metaphors
            or (self.motion_temperament or "").strip()
            or self.forbidden_effects
        )


class CreativeBundle(BaseModel):
    """视频类型与 Persona 共享的六元组合核心契约（彻底零量化数值）。"""

    capabilities: CapabilityPrefs = Field(default_factory=CapabilityPrefs)
    skills: list[str] = Field(default_factory=list)
    media_sources: list[str] = Field(default_factory=list)
    visual_theme_id: str = ""
    animation_style: AnimationStyleGuide = Field(default_factory=AnimationStyleGuide)
    prompts: PromptBundle = Field(default_factory=PromptBundle)
    stage_orchestration: StageOrchestrationHint = Field(
        default_factory=StageOrchestrationHint
    )

    def normalized(self) -> "CreativeBundle":
        return CreativeBundle(
            capabilities=self.capabilities.normalized(),
            skills=_dedupe_str(self.skills),
            media_sources=_dedupe_str(self.media_sources),
            visual_theme_id=(self.visual_theme_id or "").strip(),
            animation_style=AnimationStyleGuide(
                genre=(self.animation_style.genre or "").strip(),
                visual_metaphors=_dedupe_str(self.animation_style.visual_metaphors),
                motion_temperament=(self.animation_style.motion_temperament or "").strip(),
                forbidden_effects=_dedupe_str(self.animation_style.forbidden_effects),
            ),
            prompts=self.prompts.normalized(),
            stage_orchestration=self.stage_orchestration.normalized(),
        )


ProvenanceSource = Literal["default", "type", "persona", "override", "merged"]


class BlueprintProvenance(BaseModel):
    """蓝图各字段来源溯源，供 Persona「叠加效果预览」与调试透明展示。"""

    capabilities: dict[str, ProvenanceSource] = Field(default_factory=dict)
    skills: dict[str, ProvenanceSource] = Field(default_factory=dict)
    media_sources: dict[str, ProvenanceSource] = Field(default_factory=dict)
    visual_theme: ProvenanceSource = "default"
    animation_style_genre: ProvenanceSource = "default"
    animation_style_temperament: ProvenanceSource = "default"
    prompts: dict[str, ProvenanceSource] = Field(default_factory=dict)
    voice_id: ProvenanceSource = "default"
    stage_orchestration: ProvenanceSource = "default"


class EffectiveCreativeBlueprint(BaseModel):
    """由 BlueprintResolver(type_id, persona_id, user_overrides) 合成的运行时唯一权威蓝图。"""

    type_id: str
    type_name: str = ""
    persona_id: str = ""
    persona_name: str = ""
    capabilities: CapabilityPrefs = Field(default_factory=CapabilityPrefs)
    skills: list[CreativeSkillSummary] = Field(default_factory=list)
    media_sources: list[str] = Field(default_factory=list)
    visual_theme_id: str = "editorial_dark_gold"
    visual_theme: Optional[VisualStyleTheme] = None
    animation_style: AnimationStyleGuide = Field(default_factory=AnimationStyleGuide)
    prompts: PromptBundle = Field(default_factory=PromptBundle)
    stage_orchestration: StageOrchestrationHint = Field(
        default_factory=StageOrchestrationHint
    )
    voice_id: str = ""
    positioning: str = ""
    audience: str = ""
    knowledge_domains: list[str] = Field(default_factory=list)
    brand_assets: dict[str, str] = Field(default_factory=dict)
    exemplars: list[dict[str, Any]] = Field(default_factory=list)
    knowledge_count: int = 0
    provenance: BlueprintProvenance = Field(default_factory=BlueprintProvenance)


# ──────────────────────────────────────────────────────────────────────────────
# 旧数据无损迁移适配器（只做内存/导入转译，不破坏旧文件）
# ──────────────────────────────────────────────────────────────────────────────


def _coerce_prompt_bundle(raw: Any) -> PromptBundle:
    """将 dict[str, str] / dict[str, dict] / PromptBundle 宽容归一为 PromptBundle。"""
    if isinstance(raw, PromptBundle):
        return raw.normalized()
    if not isinstance(raw, dict):
        return PromptBundle()
    if "slots" in raw and isinstance(raw["slots"], dict):
        slots_src = raw["slots"]
    else:
        slots_src = raw
    slots: dict[str, PromptSlot] = {}
    for k, v in slots_src.items():
        if k in ("version",):
            continue
        if isinstance(v, PromptSlot):
            if v.text.strip():
                slots[k] = v
        elif isinstance(v, dict):
            text = str(v.get("text") or "").strip()
            if text:
                slots[k] = PromptSlot(
                    text=text,
                    priority=int(v.get("priority", 50)),
                    max_chars=v.get("max_chars"),
                )
        elif isinstance(v, str) and v.strip():
            slots[k] = PromptSlot(text=v.strip())
    return PromptBundle(slots=slots).normalized()


def _infer_theme_from_colors(palette: str = "", primary: str = "", bg: str = "") -> str:
    pal = f"{palette} {primary} {bg}".lower()
    if any(w in pal for w in ("paper", "warm", "cream", "hand", "#faf", "#fff8")):
        return "warm_paper_handdrawn"
    if any(w in pal for w in ("cyber", "cyan", "tech", "slate", "#00", "blue")):
        return "tech_slate_cyan"
    if any(w in pal for w in ("amber", "cinema", "noir", "film")):
        return "cinema_amber_noir"
    if any(w in pal for w in ("wire", "vibe", "obsidian", "mono")):
        return "vibe_obsidian_wire"
    if any(w in pal for w in ("clean", "pop", "bright", "studio")):
        return "clean_studio_pop"
    return ""


def migrate_legacy_type_to_bundle(raw: dict[str, Any]) -> CreativeBundle:
    """将旧版自定义类型 YAML/dict（含 shot_params / prompts / visual）无损转译为 CreativeBundle。"""
    if not isinstance(raw, dict):
        return CreativeBundle()

    # 若已包含显式 bundle，则以 bundle 为主再补缺
    existing_raw = raw.get("bundle")
    if isinstance(existing_raw, CreativeBundle):
        bundle = existing_raw.model_copy(deep=True)
    elif isinstance(existing_raw, dict):
        bundle = CreativeBundle.model_validate(existing_raw)
    else:
        bundle = CreativeBundle()

    # 1. 合并顶层 prompts
    if not bundle.prompts.slots and raw.get("prompts"):
        bundle.prompts = _coerce_prompt_bundle(raw.get("prompts"))

    # 2. 从旧 shot_params 转译自然语言节奏提示（不再保留毫秒数字）
    shot_params = raw.get("shot_params")
    if isinstance(shot_params, dict) and shot_params:
        rhythm_hints: list[str] = []
        base_ms = shot_params.get("base_shot_ms")
        if isinstance(base_ms, (int, float)):
            if base_ms <= 2500:
                rhythm_hints.append("节奏偏紧凑明快，用高频信息切换维持高张力")
            elif base_ms >= 6500:
                rhythm_hints.append("节奏沉稳留白，给复杂论点与图解充分的观看消化空间")
            else:
                rhythm_hints.append("节奏张弛有度，钩子紧凑、主体稳态推进")
        if shot_params.get("cut_on_beat"):
            rhythm_hints.append("镜头切换主动贴合音乐节拍重音")
        if rhythm_hints and not bundle.prompts.text_of("edit"):
            slots = dict(bundle.prompts.slots)
            slots["edit"] = PromptSlot(text="；".join(rhythm_hints) + "。")
            bundle.prompts = PromptBundle(slots=slots).normalized()

    # 3. 兼容旧 animation_style 字符串字段
    if not bundle.animation_style.genre:
        legacy_anim = raw.get("animation_style")
        if isinstance(legacy_anim, str) and legacy_anim.strip():
            bundle.animation_style.genre = legacy_anim.strip()

    # 4. 兼容旧 requires → capabilities.required
    declares = raw.get("declares")
    if isinstance(declares, dict) and declares.get("requires") and not bundle.capabilities.required:
        bundle.capabilities.required = _dedupe_str(declares.get("requires"))

    # 5. 兼容旧配色/主题提示
    if not bundle.visual_theme_id:
        inferred = _infer_theme_from_colors(
            palette=str(raw.get("palette") or ""),
            primary=str(raw.get("primary_color") or ""),
            bg=str(raw.get("background_color") or ""),
        )
        if inferred:
            bundle.visual_theme_id = inferred

    return bundle.normalized()


def migrate_legacy_persona_to_bundle(
    legacy_param: dict[str, Any] | None,
    legacy_prompt: dict[str, Any] | None = None,
    vision_prompt: str = "",
) -> tuple[CreativeBundle, dict[str, Any]]:
    """将旧版 Persona ParameterLayer + prompt_overrides + vision_prompt 无损转译为 (CreativeBundle, meta_fields)。

    返回的 ``meta_fields`` 包含 ``positioning / voice_id / knowledge_domains / bio`` 等身份元数据，
    供 ``PersonaManifest`` 自动补齐，绝不丢失老用户已有配置。
    """
    param = legacy_param if isinstance(legacy_param, dict) else {}
    identity = param.get("identity") if isinstance(param.get("identity"), dict) else {}
    language = param.get("language") if isinstance(param.get("language"), dict) else {}
    rhythm = param.get("rhythm") if isinstance(param.get("rhythm"), dict) else {}
    visual = param.get("visual") if isinstance(param.get("visual"), dict) else {}
    audio = param.get("audio") if isinstance(param.get("audio"), dict) else {}
    constraints = param.get("constraints") if isinstance(param.get("constraints"), dict) else {}

    meta: dict[str, Any] = {}
    positioning = str(identity.get("positioning") or "").strip()
    tone = str(identity.get("tone") or "").strip()
    if positioning:
        meta["positioning"] = positioning
    elif tone and tone != "neutral":
        meta["positioning"] = f"整体语调偏向「{tone}」的创作者"

    if isinstance(identity.get("knowledge_domains"), list):
        meta["knowledge_domains"] = _dedupe_str(identity["knowledge_domains"])

    voice_model = str(audio.get("voice_model") or audio.get("voice_clone_model_id") or "").strip()
    if voice_model:
        meta["voice_id"] = voice_model

    # 构造结构化导演提示词（把旧参数翻译为清晰自然语言约束）
    slots: dict[str, PromptSlot] = {}

    # 1. 身份与语气总纲
    genre_parts: list[str] = []
    if positioning:
        genre_parts.append(f"创作者定位：{positioning}")
    if tone and tone != "neutral":
        genre_parts.append(f"表达语调：{tone}")
    acad = language.get("academic_density")
    if isinstance(acad, (int, float)) and acad >= 0.65:
        genre_parts.append("表达注重严谨逻辑、概念拆解与有据可查的分析深度")
    elif isinstance(acad, (int, float)) and acad <= 0.2:
        genre_parts.append("表达接地气、口语化、避免晦涩学术腔")
    slang = language.get("slang_ratio")
    if isinstance(slang, (int, float)) and slang >= 0.3:
        genre_parts.append("适度融入鲜活网感与俏皮比喻，增强互动感")
    if constraints.get("require_source_citation"):
        genre_parts.append("关键数据与核心事实须标注来源出处")
    if genre_parts:
        slots["genre"] = PromptSlot(text="；".join(genre_parts) + "。")

    # 2. 反模式禁区
    anti_parts: list[str] = []
    forbidden_patterns = _dedupe_str(language.get("forbidden_patterns"))
    if forbidden_patterns:
        anti_parts.append("禁用表达/句式：" + "、".join(forbidden_patterns))
    forbidden_topics = _dedupe_str(constraints.get("forbidden_topics"))
    if forbidden_topics:
        anti_parts.append("禁碰话题：" + "、".join(forbidden_topics))
    if anti_parts:
        slots["anti_patterns"] = PromptSlot(text="；".join(anti_parts) + "。")

    # 3. 偏好词库与口头禅
    allowed_patterns = _dedupe_str(language.get("allowed_patterns"))
    if allowed_patterns:
        slots["lexicon"] = PromptSlot(text="偏好高频表达与句式：" + "、".join(allowed_patterns) + "。")

    # 4. 剪辑节奏定性描述
    edit_parts: list[str] = []
    cut_profile = str(rhythm.get("cut_profile") or "").strip()
    if cut_profile and cut_profile != "even_flow":
        edit_parts.append(f"剪辑节奏型：{cut_profile}")
    tier = str(rhythm.get("cut_density_tier") or "").strip().lower()
    if tier == "dense":
        edit_parts.append("剪辑偏紧凑高频，删除冗余停顿")
    elif tier == "sparse":
        edit_parts.append("剪辑偏舒缓沉稳，允许情绪与观点留白")
    if rhythm.get("surge_sections"):
        edit_parts.append("加速提能段落：" + "、".join(_dedupe_str(rhythm.get("surge_sections"))))
    if rhythm.get("pause_sections"):
        edit_parts.append("放慢留白段落：" + "、".join(_dedupe_str(rhythm.get("pause_sections"))))
    if edit_parts:
        slots["edit"] = PromptSlot(text="；".join(edit_parts) + "。")

    # 5. 视觉补充指令（兼容旧 vision_prompt.md）
    vp = str(vision_prompt or "").strip()
    if vp:
        slots["animation"] = PromptSlot(text=vp)

    # 6. 合并旧 legacy_prompt 字典
    if isinstance(legacy_prompt, dict):
        coerced = _coerce_prompt_bundle(legacy_prompt)
        for k, slot in coerced.slots.items():
            if k in slots:
                slots[k] = PromptSlot(text=f"{slots[k].text}\n{slot.text}".strip())
            else:
                slots[k] = slot

    # 7. 视觉主题与动效风格迁移
    visual_theme_id = _infer_theme_from_colors(
        palette=str(visual.get("palette") or ""),
        primary=str(visual.get("primary_color") or ""),
        bg=str(visual.get("background_color") or ""),
    )
    anim_genre = str(visual.get("animation_style") or "").strip()
    if not anim_genre and isinstance(visual.get("animation_styles"), dict) and visual["animation_styles"]:
        anim_genre = next(iter(visual["animation_styles"].values()), "")

    bundle = CreativeBundle(
        visual_theme_id=visual_theme_id,
        animation_style=AnimationStyleGuide(genre=str(anim_genre or "").strip()),
        prompts=PromptBundle(slots=slots),
    ).normalized()
    return bundle, meta

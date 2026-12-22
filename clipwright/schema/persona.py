"""Persona 数据模型 — 四层复合数字人格体系。

对应架构文档中的 Persona 系统：
- 参数层 (Parameter Layer): 显式 YAML 规则
- 示例层 (Exemplar Layer): 带标注的视频片段参考
- 嵌入层 (Embedding Layer): 高维特征向量
- 模型层 (Model Layer): LoRA / Adapter 微调权重
"""

from __future__ import annotations

from datetime import datetime, timezone
from enum import Enum
from typing import Any, Literal, Optional

from pydantic import BaseModel, Field, StrictBool, model_validator
from clipwright.schema.creative_bundle import (
    CreativeBundle,
    migrate_legacy_persona_to_bundle,
)


# ──────────────────────────────────────────────
# 类型一：参数层
# ──────────────────────────────────────────────


class IdentityConfig(BaseModel):
    """创作者身份定义。"""
    model_config = {"populate_by_name": True}

    tone: str = Field(default="neutral", description="整体语调")
    position: Optional[list[float]] = Field(
        default=None, description="政治光谱二维坐标 [经济轴, 文化轴]"
    )
    # 前端 UI 使用字符串定位描述（与 numeric position 并存，保证往返不丢失）
    positioning: Optional[str] = Field(default=None, description="定位描述（前端 UI 字符串）")
    class_perspective: Optional[str] = Field(default=None)
    knowledge_domains: list[str] = Field(default_factory=list)


class LanguageConfig(BaseModel):
    """语言风格参数。"""
    model_config = {"populate_by_name": True}

    academic_density: float = Field(default=0.1, ge=0, le=1)
    slang_ratio: float = Field(default=0.05, ge=0, le=1)
    max_sentence_len: int = Field(default=30, gt=0)
    variance_target: float = Field(default=0.6, ge=0, le=1)
    forbidden_patterns: list[str] = Field(default_factory=list)
    allowed_patterns: list[str] = Field(default_factory=list)


class RhythmConfig(BaseModel):
    """剪辑节奏参数。"""
    model_config = {"populate_by_name": True}

    cut_profile: str = Field(default="even_flow", description="命名节奏配置")
    surge_sections: list[str] = Field(default_factory=list)
    pause_sections: list[str] = Field(default_factory=list)
    # 轮 87：Optional——旧默认 5000 使"未设置"与"显式 5000"不可区分，
    # 类型插件的密度档位（知识 4/7/12s 等）永远被 Persona 默认值覆盖。
    # None = 未设置 → 类型插件档位生效；显式数值仍优先生效。
    base_shot_duration_ms: Optional[int] = Field(default=None, ge=100)
    cut_density_tier: str = Field(default="medium")
    # 前端 UI 字段（保留往返）
    pause_frequency: Optional[float] = Field(default=None, ge=0)


class VisualConfig(BaseModel):
    """视觉风格参数。"""
    model_config = {"populate_by_name": True}

    palette: str = Field(default="neutral", description="配色方案名称")
    primary_color: Optional[str] = Field(default=None, pattern="^#[0-9a-fA-F]{6}$")
    accent_color: Optional[str] = Field(default=None, pattern="^#[0-9a-fA-F]{6}$")
    # 前端 UI 字段（保留往返）
    background_color: Optional[str] = Field(default=None, pattern="^#[0-9a-fA-F]{6}$")
    animation_style: Optional[str] = Field(default=None, description="动画风格描述（前端 UI 字符串）")
    animation_styles: dict[str, str] = Field(
        default_factory=dict,
        description="动画风格映射，如 {text_intro: typewriter_glitch}",
    )
    transition_weights: dict[str, float] = Field(
        default_factory=dict,
        description="转场类型权重，如 {hard_cut: 0.7, dissolve: 0.2}",
    )


class AudioConfig(BaseModel):
    """音频风格参数。"""
    model_config = {"populate_by_name": True}

    bgm_slots: dict[str, list[str]] = Field(
        default_factory=dict,
        description="BGM 槽位映射，如 {theory_backing: [kraftwerk_pool]}",
    )
    voice_model: Optional[str] = Field(default=None)
    target_loudness_lufs: float = Field(default=-16, ge=-30, le=-10)
    subtitle_enabled: StrictBool = Field(default=True, description="渲染时是否烧录旁白字幕")


class ConstraintsConfig(BaseModel):
    """硬约束参数。"""
    model_config = {"populate_by_name": True}

    max_duration_sec: int = Field(default=900, gt=0)
    min_duration_sec: int = Field(default=30, ge=0)
    require_source_citation: bool = Field(default=False)
    forbidden_topics: list[str] = Field(default_factory=list)


class ParameterLayer(BaseModel):
    """参数层 — 显式的、人可读的风格约束。"""
    layer_type: str = Field(default="parameter", alias="_layer_type")
    persona_id: str
    version: str = Field(default="1.0.0")
    identity: IdentityConfig = Field(default_factory=IdentityConfig)
    language: LanguageConfig = Field(default_factory=LanguageConfig)
    rhythm: RhythmConfig = Field(default_factory=RhythmConfig)
    visual: VisualConfig = Field(default_factory=VisualConfig)
    audio: AudioConfig = Field(default_factory=AudioConfig)
    constraints: ConstraintsConfig = Field(default_factory=ConstraintsConfig)

    model_config = {"populate_by_name": True}

    @model_validator(mode="before")
    @classmethod
    def _map_frontend_shape(cls, data):
        """P0-5: 兼容前端 UI 字段名/单位/结构（修复保存静默重置参数的 B1）。

        前端形状 → 后端规范形状的映射：
        - max_sentence_length → max_sentence_len
        - sentence_variance_target → variance_target
        - base_shot_duration_sec(秒) → base_shot_duration_ms(毫秒)
        - color_palette{primary,accent,background} → palette/primary_color/accent_color/background_color
        - loudness_target_lufs → target_loudness_lufs
        - voice_clone_model_id → voice_model
        - source_citation_required → require_source_citation
        - bgm_slots 列表 → {"default": [...]}
        """
        if not isinstance(data, dict):
            return data
        d = dict(data)

        lang = d.get("language")
        if isinstance(lang, dict):
            l = dict(lang)
            if "max_sentence_length" in l and "max_sentence_len" not in l:
                l["max_sentence_len"] = l.pop("max_sentence_length")
            if "sentence_variance_target" in l and "variance_target" not in l:
                l["variance_target"] = l.pop("sentence_variance_target")
            d["language"] = l

        rhythm = d.get("rhythm")
        if isinstance(rhythm, dict):
            r = dict(rhythm)
            if "base_shot_duration_sec" in r and "base_shot_duration_ms" not in r:
                try:
                    r["base_shot_duration_ms"] = int(float(r["base_shot_duration_sec"]) * 1000)
                except (TypeError, ValueError):
                    pass
            d["rhythm"] = r

        visual = d.get("visual")
        if isinstance(visual, dict):
            v = dict(visual)
            cp = v.get("color_palette")
            if isinstance(cp, dict):
                if cp.get("primary") and "primary_color" not in v:
                    v["primary_color"] = cp["primary"]
                if cp.get("accent") and "accent_color" not in v:
                    v["accent_color"] = cp["accent"]
                if cp.get("background") and "background_color" not in v:
                    v["background_color"] = cp["background"]
                if "palette" not in v:
                    v["palette"] = "custom"
            d["visual"] = v

        audio = d.get("audio")
        if isinstance(audio, dict):
            a = dict(audio)
            if "loudness_target_lufs" in a and "target_loudness_lufs" not in a:
                a["target_loudness_lufs"] = a.pop("loudness_target_lufs")
            if "voice_clone_model_id" in a and "voice_model" not in a:
                a["voice_model"] = a.pop("voice_clone_model_id") or None
            if isinstance(a.get("bgm_slots"), list):
                a["bgm_slots"] = {"default": [str(x) for x in a["bgm_slots"] if x]}
            d["audio"] = a

        cons = d.get("constraints")
        if isinstance(cons, dict):
            c = dict(cons)
            if "source_citation_required" in c and "require_source_citation" not in c:
                c["require_source_citation"] = bool(c.pop("source_citation_required"))
            d["constraints"] = c

        return d


# ──────────────────────────────────────────────
# 类型二：示例层
# ──────────────────────────────────────────────


class ExemplarAnnotation(BaseModel):
    """单个示例片段的标注。"""
    what: str = Field(description="片段分类标签")
    cut_count: int = Field(default=0, ge=0)
    avg_shot_ms: int = Field(default=5000, gt=0)
    audio_treatment: str = Field(default="")
    text_overlay_style: str = Field(default="")
    note: str = Field(default="")
    auto_generated: bool = Field(default=False)


class Exemplar(BaseModel):
    """带标注的参考片段。"""
    exemplar_id: str
    source_video: str
    time_range: list[int] = Field(min_length=2, max_length=2)
    annotation: ExemplarAnnotation


class ExemplarLayer(BaseModel):
    """示例层 — 带标注的视频片段作为风格参考。"""
    layer_type: str = Field(default="exemplar", alias="_layer_type")
    persona_id: str
    version: str = Field(default="1.0.0")
    exemplars: list[Exemplar] = Field(default_factory=list)

    model_config = {"populate_by_name": True}


# ──────────────────────────────────────────────
# 类型三：嵌入层
# ──────────────────────────────────────────────


class RhythmStats(BaseModel):
    shot_duration_distribution: str = Field(default="log_normal")
    shot_duration_mu_ms: float = Field(default=6000)
    shot_duration_sigma_ms: float = Field(default=2000)
    pacing_variance_per_minute: float = Field(default=0.3)


class VisualStats(BaseModel):
    dominant_color_cluster: list[list[int]] = Field(default_factory=list)
    saturation_median: float = Field(default=0.3)
    contrast_median: float = Field(default=0.7)
    motion_magnitude_median: float = Field(default=0.2)


class LanguageStats(BaseModel):
    avg_sentence_complexity: float = Field(default=0.5)
    rhetorical_question_ratio: float = Field(default=0.05)
    first_person_ratio: float = Field(default=0.05)
    second_person_ratio: float = Field(default=0.05)
    imperative_ratio: float = Field(default=0.02)


class ArgumentStats(BaseModel):
    hook_to_body_ratio: float = Field(default=0.1)
    theory_density_peak_position: float = Field(default=0.5)
    real_world_return_position: float = Field(default=0.75)


class EmbeddingLayer(BaseModel):
    """嵌入层 — 模型自动提取的隐性特征向量。"""
    layer_type: str = Field(default="embedding", alias="_layer_type")
    persona_id: str
    version: str = Field(default="1.0.0")
    source_videos_count: int = Field(default=0)
    extraction_model: str = Field(default="clipwright-embed-v1")

    rhythm_embedding_path: Optional[str] = Field(default=None)
    rhythm_stats: RhythmStats = Field(default_factory=RhythmStats)

    visual_embedding_path: Optional[str] = Field(default=None)
    visual_stats: VisualStats = Field(default_factory=VisualStats)

    language_embedding_path: Optional[str] = Field(default=None)
    language_stats: LanguageStats = Field(default_factory=LanguageStats)

    argument_embedding_path: Optional[str] = Field(default=None)
    argument_stats: ArgumentStats = Field(default_factory=ArgumentStats)

    model_config = {"populate_by_name": True}


# ──────────────────────────────────────────────
# 类型四：模型层
# ──────────────────────────────────────────────


class ModelWeights(BaseModel):
    """模型权重引用。"""
    structure_agent_lora: Optional[str] = Field(default=None)
    edit_agent_adapter: Optional[str] = Field(default=None)
    animation_agent_lora: Optional[str] = Field(default=None)
    voice_clone: Optional[str] = Field(default=None)
    material_selection_adapter: Optional[str] = Field(default=None)


class ModelLayer(BaseModel):
    """模型层 — 微调过的模型权重。"""
    layer_type: str = Field(default="model", alias="_layer_type")
    persona_id: str
    version: str = Field(default="1.0.0")

    base_models: dict[str, str] = Field(
        default_factory=lambda: {
            "llm": "gpt-4o",
            "vision": "clip-vit-l-14",
            "tts": "gpt-sovits",
        }
    )
    weights: ModelWeights = Field(default_factory=ModelWeights)
    training_samples: dict[str, int] = Field(default_factory=dict)

    model_config = {"populate_by_name": True}


# ──────────────────────────────────────────────
# Persona 复合体
# ──────────────────────────────────────────────


class PersonaOverride(BaseModel):
    """Persona 继承时的覆盖声明。"""
    parameter: Optional[dict] = Field(default=None)
    exemplar: Optional[dict] = Field(default=None)


class PersonaComposition(BaseModel):
    """Persona 组合声明。"""
    persona: str
    layers: list[str]
    weight: float = Field(default=0.5, ge=0, le=1)


class KnowledgeDoc(BaseModel):
    """知识库文档条目 — Persona 的 RAG 知识源。"""
    id: str = Field(default="", description="文档唯一 ID")
    title: str = Field(default="", description="文档标题/文件名")
    content: str = Field(default="", description="文档正文内容")
    source: str = Field(default="", description="来源（本地文件/上传/自动生成）")
    created_at: str = Field(default_factory=lambda: datetime.now(timezone.utc).isoformat())


class PersonaExemplar(BaseModel):
    """新版无数值真实范例条目（取代旧 ExemplarAnnotation 的 cut_count / avg_shot_ms）。"""
    id: str = Field(default="")
    title: str = Field(default="")
    kind: Literal["script", "clip", "hook", "ending"] = "script"
    content_text: str = Field(default="")
    media_ref: str = Field(default="")
    takeaway: str = Field(default="")


class PersonaManifest(BaseModel):
    """Persona 频道基因叠加包（v2 六元组合蓝图 + 音色 + 真实范例/RAG + 旧参数兼容）。"""
    schema_version: int = Field(default=2)
    persona_id: str
    persona_name: str = Field(default="")
    version: str = Field(default="2.0.0")
    description: str = Field(default="")
    # 创建者账号 ID（jwt 模式）；空串 = 遗留/公共 persona（off/token 模式）
    owner_id: str = Field(default="")

    # ── v2 频道身份与专属声画资产 ──
    avatar_url: str = Field(default="")
    bio: str = Field(default="")
    positioning: str = Field(default="")
    audience: str = Field(default="")
    knowledge_domains: list[str] = Field(default_factory=list)
    voice_id: str = Field(default="", description="默认绑定音色 ID（用户本轮未覆盖时生效）")
    brand_assets: dict[str, str] = Field(
        default_factory=dict,
        description="专属品牌资产路径映射（intro/outro/watermark/mascot 等）",
    )

    # ── v2 六元组合叠加层（Overlay：空字段沿用所选视频类型，非空字段追加/覆写）──
    bundle: Optional[CreativeBundle] = Field(
        default=None,
        description="六元组合叠加包（语义能力 / SKILL.md / 私域素材库 / CSS 视觉主题 / 动画风格 / 导演提示词）",
    )
    exemplars: list[PersonaExemplar] = Field(
        default_factory=list,
        description="真实代表作脚本/金句/片段范例（零毫秒数值）",
    )
    legacy_migrated_from: Optional[dict[str, Any]] = Field(default=None)

    # 继承与组合
    inherits: Optional[str] = Field(default=None)
    overrides: Optional[PersonaOverride] = Field(default=None)
    compose: list[PersonaComposition] = Field(default_factory=list)

    # ── 历史兼容层（@deprecated：保留反序列化与存量测试兼容，新 UI 不再暴露滑块）──
    parameter: Optional[ParameterLayer] = Field(
        default=None, description="[Deprecated] 旧版 YAML 参数层，读取时自动迁移至 bundle"
    )
    prompt: Optional[str] = Field(
        default=None, description="Prompt 指令：系统提示词/行为引导文本"
    )
    vision_prompt: Optional[str] = Field(
        default=None, description="视觉需求提示词（v2 收口至 bundle.prompts.animation）"
    )
    knowledge: Optional[list[KnowledgeDoc]] = Field(
        default=None, description="RAG 知识库：参考文档集合"
    )

    # 四层数据（内联或引用，历史兼容）
    exemplar: Optional[ExemplarLayer] = Field(default=None)
    embedding: Optional[EmbeddingLayer] = Field(default=None)
    model: Optional[ModelLayer] = Field(default=None)

    model_config = {"populate_by_name": True}

    def effective_bundle(self) -> CreativeBundle:
        """返回生效的六元叠加包（优先显式 bundle，缺省由旧 parameter + vision_prompt 无损迁移）。"""
        if self.bundle is not None:
            b = self.bundle.model_copy(deep=True)
            if self.vision_prompt and not b.prompts.text_of("animation"):
                from clipwright.schema.category_spec import PromptBundle, PromptSlot
                slots = dict(b.prompts.slots)
                slots["animation"] = PromptSlot(text=self.vision_prompt.strip())
                b.prompts = PromptBundle(slots=slots)
            return b.normalized()
        param_dict = self.parameter.model_dump(mode="json") if self.parameter is not None else {}
        migrated, _meta = migrate_legacy_persona_to_bundle(
            param_dict,
            legacy_prompt={"genre": self.prompt} if self.prompt else None,
            vision_prompt=self.vision_prompt or "",
        )
        return migrated

    @model_validator(mode="before")
    @classmethod
    def _map_frontend_shape(cls, data):
        """P0-5: parent_id（前端字段名）→ inherits（后端规范字段名）。"""
        if isinstance(data, dict):
            d = dict(data)
            if "parent_id" in d and "inherits" not in d:
                d["inherits"] = d.pop("parent_id") or None
            return d
        return data

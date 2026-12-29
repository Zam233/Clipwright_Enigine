"""Agent 数据模型 — Agent 输入/输出契约。

每个阶段子 Agent 的输入和输出都有严格的类型定义。
"""

from __future__ import annotations

import os
from enum import Enum
from typing import Any, Optional

from pydantic import AliasChoices, BaseModel, ConfigDict, Field, model_validator

from .timeline import Timeline


class AgentDecision(str, Enum):
    """Agent 执行后的决策结果。"""
    PASS = "pass"
    FAIL = "fail"
    RETRY = "retry"
    SKIP = "skip"


# ── F9 失败回报契约（PRD v0.2 §F9）─────────────────────────────────────────
#
# 过去每个 Agent 只回一句 `error: Optional[str]`，而且大量降级（LLM 超时走
# fallback、素材无结果用占位、类型 transform 失败保留原时间线）是
# decision=PASS + error=None —— 编排层与质检都看不到，占位图于是被当成正常成片。
# 这里把「失败」与「降级」变成结构化契约。

FAILURE_CATEGORIES: tuple[str, ...] = (
    "resource_missing",      # 素材源没结果 / 资产缺失
    "input_insufficient",    # 上游给的输入不足（缺 material_refs 等）
    "model_incapable",       # 模型能力不足（反复解析失败、产出不合 schema）
    "timeout",               # 超时
    "external_unavailable",  # 外部服务不可用（素材源/TTS/渲染）
    "constraint_conflict",   # Persona/简报/类型约束互相冲突
    "internal_defect",       # 自身代码缺陷
    # ── 路线 C（主 Agent 化）新增：阶段子代理/能力层会产出这些类别 ──
    "policy_refused",        # 越权/白名单外/功能已下线（不可重试）
    "budget_exhausted",      # 预算耗尽（需人工）
    "cancelled",             # 人工取消（不可重试）
    "invalid_input",         # 参数/品类 ID 非法（需人工修）
    "not_found",             # 引用的对象不存在（阶段/子代理 id）
    "stage_failed",          # 老 pipeline_failed 的阶段版
    "provider_error",        # LLM/Provider 上游失败（HTTP 5xx/连接错误）
    "unknown",
)

RETRY_MODES: tuple[str, ...] = (
    "retry_same",       # 同参重试有意义
    "needs_upstream",   # 需要上游补数据
    "needs_human",      # 需要人工介入
    "permanent",        # 不可修复（如资源确实不存在）
)


class Degradation(BaseModel):
    """一次「退而求其次」的登记。

    与 failure 的区别：failure 表示这一步没能完成；degradation 表示这一步
    **完成了，但产物打了折扣**。后者更危险——它伪装成成功。
    """

    kind: str = Field(description="降级类型: llm_timeout_reasoning / material_placeholder / "
                                 "tts_default_voice / plugin_transform_failed / rag_unavailable ...")
    detail: str = Field(default="", description="人话说明（发生了什么）")
    scope: str = Field(default="", description="影响范围: scene:3 / clip:c_12 / track:video_main / global")
    impact: str = Field(default="", description="对成品的影响（该段将出现占位图…）")


class FailureReport(BaseModel):
    """一次失败的完整交代（向上传给编排层/调度中枢）。"""

    category: str = Field(default="unknown", description="归因类别，取值见 FAILURE_CATEGORIES")
    blocking_point: str = Field(default="", description="阻塞点（人话）：第 3 段无可用素材")
    location: dict[str, Any] = Field(default_factory=dict,
                                     description="{scene_id, clip_id, track, ...} 结构定位")
    attempts: list[dict[str, Any]] = Field(default_factory=list,
                                           description="已尝试 [{n, changed}]")
    retryable: str = Field(default="retry_same", description="可重试性，取值见 RETRY_MODES")
    evidence: list[dict[str, Any]] = Field(default_factory=list,
                                           description="证据引用 [{kind, ref}]")
class Need(BaseModel):
    """v2 唯一缺项真相（每个缺失字段一条，不得拼成字符串）。

    `resolution` 决定由谁补齐：
    - upstream：上游阶段/产物（Kernel 先补它再考虑 redo）；
    - human：用户确认/补充（需求聊天里映射 `ask_user`）；
    - capability：插件/能力缺失（先装/配置再派）。
    """

    model_config = ConfigDict(extra="forbid")

    field: str = Field(min_length=1, description="缺失的字段名，如 audience / target_duration_s")
    why: str = Field(min_length=1, description="人话说明：为什么缺、缺了会怎样")
    from_stage: Optional[str] = Field(default=None, description="应由哪个阶段提供")
    resolution: str = Field(default="upstream", description="upstream / human / capability")
    evidence_ref: Optional[str] = Field(default=None, description="证据引用（artifact/run 引用）")

    @model_validator(mode="after")
    def _valid_resolution(self) -> "Need":
        if self.resolution not in ("upstream", "human", "capability"):
            raise ValueError(f"Need.resolution 非法：{self.resolution}")
        return self


class Issue(BaseModel):
    """结构化问题（质检/剪辑/动画共用）。保留旧键名的归一映射，额外键放行。"""

    model_config = ConfigDict(extra="allow")

    issue_id: str = ""
    code: str = ""
    severity: str = Field(default="info", description="error / warning / info")
    category: str = ""
    message: str = ""
    location: str = ""
    clip_id: str = ""
    evidence_ref: str = ""
    # 动画旧字段（归一映射，不再双写权威值）
    reason: str = ""
    retry: str = ""
    scene_title: str = ""


class RedoRequest(BaseModel):
    """可校验的返工请求（仅 quality/edit 的 failed 可产生，且不得与 needs 并存）。"""

    model_config = ConfigDict(extra="forbid")

    scope: str = Field(default="", description="clip:<id> / scene:<idx> / track:<name> / global")
    target_stage: str = Field(default="", description="被要求重做的阶段")
    issue_ids: list[str] = Field(default_factory=list)
    source_run_id: str = Field(min_length=1)
    base_artifact_sha: str = Field(min_length=1, description="返工基线的产物 SHA，防止旧证据重放")
    overrides: dict[str, Any] = Field(default_factory=dict, description="允许的 typed 覆盖")



class AgentContext(BaseModel):
    """Agent 执行的上下文信息。"""
    pipeline_id: str
    persona_id: str
    category_plugin_id: str
    topic: str = ""
    extra_params: dict[str, Any] = Field(default_factory=dict)


# 契约自检计数：FAIL + error 却没有 FailureReport 的次数（生产观测用）
_UNKNOWN_FAILURE_TOTAL = 0


def _contract_strict() -> bool:
    """严格模式开关（测试用）：缺 FailureReport 直接抛错而非补 unknown。"""
    return (os.getenv("CLIPWRIGHT_AGENT_CONTRACT_STRICT", "") or "").strip().lower() in (
        "1", "true", "yes", "on",
    )


def agent_contract_stats() -> dict[str, int]:
    """F9 契约可观测：缺省的 FailureReport 计数（>0 说明某条失败路径没接线）。"""
    return {"unknown_failure_total": _UNKNOWN_FAILURE_TOTAL}


class AgentOutputBase(BaseModel):
    """所有 Agent 输出的公共基座（F9）。

    约定（刻意区分两种 FAIL）：
    - **执行失败**：``decision=FAIL`` 且 ``error`` 非空 —— 必须给 ``failure``。
      宽松模式（默认）自动补 ``category=unknown`` 并计数，严格模式直接抛错，
      避免新 Agent 忘接线。
    - **判定失败**：``decision=FAIL`` 且 ``error`` 为空 —— 质检这类「片子不合格
      但我自己没出错」的判定，``failure`` 保持 None（它不是执行故障，是症状）。
    """

    decision: AgentDecision = AgentDecision.PASS
    error: Optional[str] = Field(default=None, description="人话错误摘要（兼容旧消费方）")
    failure: Optional[FailureReport] = Field(
        default=None, description="结构化失败回报：归因/阻塞点/已尝试/可重试性/向上需求/证据",
    )
    #: v2 缺项真相：每个缺失字段一条（阶段自己的输出里就带，不再挂 failure 镜像）
    needs: list[Need] = Field(default_factory=list,
                              description="每个缺失字段一条 needs（与 redo_request 互斥）")
    degradations: list[Degradation] = Field(
        default_factory=list, description="本次执行中「完成了但打了折扣」的全部登记",
    )

    @model_validator(mode="after")
    def _require_failure_on_execution_fail(self) -> "AgentOutputBase":
        if self.decision != AgentDecision.FAIL or not self.error:
            return self
        if self.failure is not None:
            return self
        if _contract_strict():
            raise ValueError(
                "decision=FAIL 且 error 非空时必须提供 FailureReport（F9 契约）；"
                "若这是「判定失败」而非「执行失败」，请不要设置 error。"
            )
        global _UNKNOWN_FAILURE_TOTAL
        _UNKNOWN_FAILURE_TOTAL += 1
        self.failure = FailureReport(
            category="unknown",
            blocking_point=str(self.error)[:200],
        )
        return self


class StructureInput(BaseModel):
    """结构 Agent 的输入。"""
    context: AgentContext
    persona_config: dict[str, Any] = Field(default_factory=dict)
    persona_prompt: Optional[str] = Field(
        default=None, description="Persona 的 Prompt 指令，注入 LLM system prompt"
    )
    rag_context: Optional[str] = Field(
        default=None, description="RAG 检索结果上下文"
    )
    creative_brief: Optional[dict[str, Any]] = Field(
        default=None, description="用户审阅确认的创作简报（来自需求对话）"
    )
    creative_blueprint: Optional[dict[str, Any]] = Field(
        default=None, description="EffectiveCreativeBlueprint 六元合成工艺蓝图"
    )
    production_plan: Optional[dict[str, Any]] = Field(
        default=None, description="用户确认的制作规划书（含 markdown/scenes）"
    )
    image_assets: list[dict[str, Any]] = Field(
        default_factory=list,
        description="子 Agent 可用图片资产 [{path, tags, description}]（含主 Agent 新生成的图片）",
    )
    vision_prompt: Optional[str] = Field(
        default=None, description="Persona 的视觉需求 Prompt，注入 LLM system prompt"
    )


class StructureOutput(AgentOutputBase):
    """结构 Agent 的输出 — 脚本骨架。"""
    agent_name: str = "structure_agent"
    script_skeleton: dict[str, Any] = Field(
        default_factory=dict,
        description="脚本骨架，包含段落结构、关键论点",
    )
    scenes: list[dict[str, Any]] = Field(
        default_factory=list,
        description="分镜列表 [{title, description, keywords, ...}]",
    )


class MaterialInput(BaseModel):
    """素材 Agent 的输入。"""
    context: AgentContext
    script_skeleton: dict[str, Any]
    persona_config: dict[str, Any] = Field(default_factory=dict)
    material_plugin_config: dict[str, Any] = Field(
        default_factory=dict,
        description="素材库插件的配置（含 enable_visual_llm, visual_llm_frame_count 等）",
    )
    creative_brief: Optional[dict[str, Any]] = Field(
        default=None, description="用户审阅确认的创作简报（素材偏好/类型/来源）"
    )
    production_plan: Optional[dict[str, Any]] = Field(
        default=None, description="用户确认的制作规划书"
    )
    image_assets: list[dict[str, Any]] = Field(
        default_factory=list,
        description="子 Agent 可用图片资产 [{path, tags, description}]（含主 Agent 新生成的图片）",
    )
    resume_checkpoint: Optional[dict[str, Any]] = Field(
        default=None,
        description="断点续跑：同一输入摘要下的已完成场景与部分候选（stage_subagent 注入）",
    )
    scope_policy: Optional[dict[str, Any]] = Field(
        default=None,
        description="素材来源与本地处理策略（MaterialScopePolicy JSON）",
    )


class MaterialOutput(AgentOutputBase):
    """素材 Agent 的输出 — 候选素材集合。"""
    agent_name: str = "material_agent"
    candidate_clips: list[dict[str, Any]] = Field(
        default_factory=list,
        description="候选素材列表 [{asset_id, scene_index, score, ...}]",
    )
    material_gaps: list[dict[str, Any]] = Field(
        default_factory=list,
        description="结构化素材缺口列表（MaterialGap JSON）",
    )
    material_notes: list[str] = Field(default_factory=list, exclude=True)


class EditInput(BaseModel):
    """剪辑 Agent 的输入。"""
    context: AgentContext
    script_skeleton: dict[str, Any]
    candidate_clips: list[dict[str, Any]] = Field(default_factory=list)
    audio_timeline: Optional[Timeline] = Field(
        default=None,
        description="audio-first 路径写回黑板的配音/字幕时间线（用于音画锚定）",
    )
    captions: list[dict[str, Any]] = Field(
        default_factory=list,
        description="audio-first 路径写回黑板的词级字幕与 dubbing 信息",
    )
    creative_brief: Optional[dict[str, Any]] = Field(
        default=None, description="用户审阅确认的创作简报"
    )
    creative_blueprint: Optional[dict[str, Any]] = Field(
        default=None, description="EffectiveCreativeBlueprint 六元合成工艺蓝图"
    )
    production_plan: Optional[dict[str, Any]] = Field(
        default=None, description="用户确认的制作规划书（时长/结构）"
    )
    image_assets: list[dict[str, Any]] = Field(
        default_factory=list,
        description="子 Agent 可用图片资产 [{path, tags, description}]（含主 Agent 新生成的图片）",
    )
    material_gaps: list[dict[str, Any]] = Field(
        default_factory=list,
        description="素材阶段上报的结构化缺口（MaterialGap JSON）",
    )
    scope_policy: Optional[dict[str, Any]] = Field(
        default=None,
        description="素材来源与本地处理策略（MaterialScopePolicy JSON）",
    )
    locks: dict[str, Any] = Field(
        default_factory=dict,
        description="既有片段/轨道锁定约束（asset/source_window/timeline_slot）",
    )


class EditOutput(AgentOutputBase):
    """剪辑 Agent 的输出 — 粗剪时间线。"""
    agent_name: str = "edit_agent"
    timeline: Optional[Timeline] = Field(default=None)
    edit_notes: list[str] = Field(default_factory=list)
    cut_decisions: list[dict[str, Any]] = Field(
        default_factory=list,
        description="不可变单刀剪辑决定（CutDecision JSON）",
    )
    sound_intents: list[dict[str, Any]] = Field(
        default_factory=list,
        description="声画边界与原声意图（SoundIntent JSON）",
    )
    edit_gaps: list[dict[str, Any]] = Field(
        default_factory=list,
        description="剪辑阶段发现的结构化缺口（MaterialGap JSON）",
    )


class AnimationInput(BaseModel):
    """动画 Agent 的输入。"""
    context: AgentContext
    timeline: Timeline
    visual_config: dict[str, Any] = Field(default_factory=dict)
    persona_prompt: Optional[str] = Field(
        default=None, description="Persona 的 Prompt 指令，注入 LLM system prompt"
    )
    vision_prompt: Optional[str] = Field(
        default=None, description="Persona 的视觉需求 Prompt，注入 LLM system prompt"
    )
    creative_brief: Optional[dict[str, Any]] = Field(
        default=None, description="用户审阅确认的创作简报（动画风格/字体/图标）"
    )
    creative_blueprint: Optional[dict[str, Any]] = Field(
        default=None, description="EffectiveCreativeBlueprint 六元合成工艺蓝图"
    )
    production_plan: Optional[dict[str, Any]] = Field(
        default=None, description="用户确认的制作规划书"
    )
    image_assets: list[dict[str, Any]] = Field(
        default_factory=list,
        description="素材库图片资产 [{path, tags, description}]，Agent 解析语义供 LLM 选图",
    )
    #: 主 Agent 按失败片段重派时传入；动画 Agent 只对这些片段重新生成，
    #: 其余成功片段从 cache/mg/animations 复用（不整段重跑）。
    retry_clip_ids: list[str] = Field(default_factory=list)
    background_context: dict[str, Any] = Field(
        default_factory=dict,
        description="动画位置的真实背景帧 {frames:[{time,path}], colors, luminance}",
    )
    cut_decisions: list[dict[str, Any]] = Field(
        default_factory=list,
        description="剪辑阶段产出的不可变剪辑决定，用于对齐最新画面锚点",
    )


class AnimationOutput(AgentOutputBase):
    """动画 Agent 的输出 — 带动画的时间线。"""
    agent_name: str = "animation_agent"
    timeline: Optional[Timeline] = Field(default=None)
    #: 失败片段清单：主 Agent 必须按 clip_id 重新派发 animation（不允许静默跳过）。
    issues: list[dict[str, Any]] = Field(default_factory=list)
    #: 非空 = 该阶段建议重做（失败片段）。主 Agent 看到后必须重派，不能收尾。
    redo_agent: str = ""
    redo_hint: str = ""
    animation_plan: Optional[dict[str, Any]] = Field(
        default=None,
        description="动画编排计划：含 onscreen 和 transition 动画的实例化序列",
    )
    generated_mg_count: int = Field(default=0, description="LLM 本次生成的 MG 动画数量")


class AudioInput(BaseModel):
    """音效 Agent 的输入。"""
    context: AgentContext
    timeline: Optional[Timeline] = None
    script_skeleton: dict[str, Any] = Field(
        default_factory=dict,
        description="audio-first 路径：仅凭脚本骨架先行产出 audio_timeline + captions",
    )
    creative_blueprint: Optional[dict[str, Any]] = Field(
        default=None,
        description="EffectiveCreativeBlueprint 六元合成工艺蓝图",
    )
    audio_config: dict[str, Any] = Field(default_factory=dict)
    creative_brief: Optional[dict[str, Any]] = Field(
        default=None, description="用户审阅确认的创作简报（BGM 需求）"
    )
    production_plan: Optional[dict[str, Any]] = Field(
        default=None, description="用户确认的制作规划书"
    )
    image_assets: list[dict[str, Any]] = Field(
        default_factory=list,
        description="子 Agent 可用图片资产 [{path, tags, description}]（含主 Agent 新生成的图片）",
    )
    sound_intents: list[dict[str, Any]] = Field(
        default_factory=list,
        description="剪辑阶段提交的声画分离与原声意图（J/L-cut、补画面静音）",
    )
    cut_decisions: list[dict[str, Any]] = Field(
        default_factory=list,
        description="剪辑阶段产出的剪辑决定（用于定位补画面/锁定区）",
    )


class AudioOutput(AgentOutputBase):
    """音效 Agent 的输出 — 混音后的时间线。"""
    agent_name: str = "audio_agent"
    timeline: Optional[Timeline] = Field(default=None)
    audio_timeline: Optional[Timeline] = Field(
        default=None,
        description="audio-first 产出的音频时间线（写回黑板）",
    )
    captions: list[dict[str, Any]] = Field(
        default_factory=list,
        description="含词级时间戳与 dubbing 信息的字幕列表（写回黑板）",
    )
    audio_notes: list[str] = Field(default_factory=list, description="音频处理记录")
    audio_config_internal: dict[str, Any] = Field(default_factory=dict, exclude=True)


class QualityInput(BaseModel):
    """质检 Agent 的输入。"""
    context: AgentContext
    timeline: Timeline
    constraints: dict[str, Any] = Field(default_factory=dict)
    creative_brief: Optional[dict[str, Any]] = Field(
        default=None, description="用户审阅确认的创作简报（特殊要求/约束）"
    )
    production_plan: Optional[dict[str, Any]] = Field(
        default=None, description="用户确认的制作规划书"
    )
    image_assets: list[dict[str, Any]] = Field(
        default_factory=list,
        description="子 Agent 可用图片资产 [{path, tags, description}]（含主 Agent 新生成的图片）",
    )
    cut_decisions: list[dict[str, Any]] = Field(default_factory=list)
    sound_intents: list[dict[str, Any]] = Field(default_factory=list)
    material_gaps: list[dict[str, Any]] = Field(default_factory=list)
    edit_gaps: list[dict[str, Any]] = Field(default_factory=list)
    exported_video_path: str = Field(
        default="",
        description="已导出成片路径（非空时执行真实解码复核）",
    )


class QualityIssue(BaseModel):
    """质检发现的问题（B19：证据必须可回查）。"""
    severity: str = Field(description="error / warning / info")
    category: str = Field(description="问题类别")
    message: str
    location: Optional[str] = Field(default=None)
    #: B19：证据绑定 —— 哪一段、哪一版字节
    clip_id: str = Field(default="", description="出问题的片段 id（无则空）")
    artifact_sha: str = Field(default="", description="被检产物的 sha256")
    evidence: list[str] = Field(default_factory=list, description="可回查的证据行")


class RequirementsInput(BaseModel):
    """需求 Agent 的输入。"""
    context: AgentContext
    topic: str = ""
    script_text: str = ""
    reference_materials: list[str] = Field(default_factory=list)
    persona_id: str = ""
    category_plugin_id: str = ""


class RequirementsOutput(AgentOutputBase):
    """需求 Agent 的输出 — 创作方案。"""
    agent_name: str = "requirements_agent"
    creative_brief: dict[str, Any] = Field(default_factory=dict)
    animation_intents: list[AnimationIntent] = Field(
        default_factory=list,
        description="RequirementsAgent 识别的动画需求意图",
    )


class QualityOutput(AgentOutputBase):
    """质检 Agent 的输出。"""
    model_config = ConfigDict(populate_by_name=True)  # C7: 允许按字段名构造

    agent_name: str = "quality_agent"
    # 输入兼容 passed/pass 两种键（历史别名），输出统一序列化为 "passed"——
    # 原 serialization_alias="pass" 使读取 result["passed"] 的消费方拿不到值
    passed: bool = Field(default=True, validation_alias=AliasChoices("passed", "pass"))
    issues: list[QualityIssue] = Field(default_factory=list)
    fix_suggestions: list[str] = Field(default_factory=list)
    redo_agent: str = Field(default="", description="建议重做的 Agent，空表示不需要重做")
    # 轮 84（评分闭环）：0-100 成片质量分——确定性权重（error -25 / warning -8 /
    # info -2）由 issue 列表推导；passed 判定不变（分数仅供审阅与可选门槛）
    score: int = Field(default=100, ge=0, le=100, description="成片质量分（0-100）")
    #: B19：需要重做时的结构化请求（与 needs 互斥）
    redo_request: Optional[dict[str, Any]] = Field(
        default=None, description="redo 请求（scope/base_artifact_sha/issues）")
    delivery_status: str = Field(
        default="",
        description="独立交付质量状态：verified | degraded | needs_material | unverified | failed",
    )


class PluginAgentInput(BaseModel):
    """插件 Agent 的通用输入（SA-3）。

    data 为上游 Agent 产物合并后的共享数据 dict（与 _merge_agent_result
    语义一致，timeline 为其中的时间线快捷引用）；插件按需读取。
    """
    context: AgentContext
    data: dict[str, Any] = Field(default_factory=dict)
    timeline: Optional[dict[str, Any]] = Field(default=None)


class PluginAgentOutput(AgentOutputBase):
    """插件 Agent 的通用输出（SA-3）。

    payload 中的业务键会被 _merge_agent_result 合并进共享数据供下游
    （含 timeline 键——插件可整体替换/加工时间线）。
    """
    agent_name: str = "plugin_agent"
    payload: dict[str, Any] = Field(default_factory=dict)


class AnimationIntent(BaseModel):
    """动画需求意图 — RequirementsAgent → StructureAgent → AnimationAgent。"""
    scene_index: Optional[int] = Field(default=None, description="目标场景索引，未确定时 null")
    type: str = Field(default="mg", description="动画类型: mg / text / logic")
    description: str = Field(default="", description="自然语言动画需求描述")
    text_content: str = Field(default="", description="动画中要显示的文字，用 | 分隔多个内容")
    style_hint: str = Field(default="", description="风格提示: tech_dark / minimal_clean / bold_vibrant / retro")
    suggested_template: str = Field(default="", description="建议的已有模板 ID，不确定则留空")

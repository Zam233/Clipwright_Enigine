"""需求采集相关数据模型。

A-01（开发计划）：修正 **字段漂移**——旧实现把 brief 字段表写死在
``requirements_agent.CREATIVE_BRIEF_SYSTEM`` 里（10 项），而本模型只有 7 项，
且名字对不上（``core_message / structure_suggestion / key_elements /
special_requirements`` 被静默丢弃，``key_points / references`` 永远为空）。

现在以**本模型为唯一真相**：提示词里的字段表与 JSON 骨架由
``brief_prompt_template()`` 从模型自动生成，结构上不可能再漂。
"""

from __future__ import annotations

import copy
import json
import re
from enum import Enum
from typing import Any, Optional

from pydantic import BaseModel, Field, field_validator


class MessageRole(str, Enum):
    USER = "user"
    ASSISTANT = "assistant"
    SYSTEM = "system"


class SessionStatus(str, Enum):
    INIT = "init"
    GATHERING = "gathering"
    BRIEF_READY = "brief_ready"
    BRIEF_CONFIRMED = "brief_confirmed"
    PLAN_READY = "plan_ready"
    PLAN_CONFIRMED = "plan_confirmed"
    PIPELINE_RUNNING = "pipeline_running"
    PIPELINE_DONE = "pipeline_done"
    EXPIRED = "expired"


class RequirementsMessage(BaseModel):
    """单条对话消息。"""

    role: MessageRole
    content: str
    timestamp: str = ""
    metadata: dict[str, Any] = Field(default_factory=dict)


class CreativeBrief(BaseModel):
    """创作方案摘要（创意简报）。

    字段集与 ``requirements_agent`` 的提示词由 ``brief_prompt_template()`` 保持同步，
    **新增字段只需改这里**。
    """

    title: str = Field(default="", description="视频标题")
    overview: str = Field(default="", description="一句话概述")
    target_audience: str = Field(default="", description="目标受众")
    core_message: str = Field(default="", description="核心信息（观众要记住的一句话）")
    style_direction: str = Field(default="", description="风格方向")
    structure_suggestion: str = Field(default="", description="结构建议")
    duration_estimate: str = Field(default="", description="预估时长")
    key_elements: list[str] = Field(default_factory=list, description="必须出现的关键元素")
    special_requirements: list[str] = Field(
        default_factory=list, description="特殊要求与红线"
    )
    key_points: list[str] = Field(default_factory=list, description="要点（可空）")
    references: list[str] = Field(default_factory=list, description="参考片/参考素材")
    animation_intents: list[dict[str, Any]] = Field(
        default_factory=list, description="动画需求意图（结构同 AnimationIntent）"
    )
    #: 展示 spec 容器（`spec_id -> spec`）：**只用于展示**，权威数据仍是上面这些字段。
    #: 契约级清洗在服务层装配点（`services/display_spec/assemble.py`）——那里才拿得到
    #: 运行时插件注册表；模型层只做**形状收口**，不 import 任何插件知识。
    display_specs: dict[str, dict[str, Any]] = Field(
        default_factory=dict,
        description="展示 spec 容器（spec_id -> spec；仅展示，权威数据在其它字段）",
    )

    @field_validator("display_specs", mode="before")
    @classmethod
    def _shape_display_specs(cls, value: Any) -> dict[str, dict[str, Any]]:
        return _shape_only_specs(value)


class VisualDirection(BaseModel):
    """规划书视觉与动效总纲（#10 / M3-BE-1：下游动画、字幕与剪辑共享的设计令牌）。"""

    animation_style: str = Field(default="editorial_clean", max_length=64)
    motion_intensity: str = Field(default="moderate", max_length=32)
    transition_preference: str = Field(default="fade", max_length=64)
    color_palette: dict[str, str] = Field(
        default_factory=lambda: {
            "primary": "#4F6BED",
            "secondary": "#8B5CF6",
            "accent": "#F59E0B",
            "surface": "#0E101A",
            "caption_text": "#FFFFFF",
            "caption_stroke": "#111827",
        }
    )
    typography: dict[str, str] = Field(
        default_factory=lambda: {
            "heading_font": "Noto Sans SC",
            "body_font": "Noto Sans SC",
            "caption_font": "Noto Sans SC",
        }
    )
    audio_direction: dict[str, Any] = Field(
        default_factory=lambda: {
            "target_loudness_lufs": -14.5,
            "bgm_mood": "",
            "eq_preset": "voice",
        }
    )


class PlanQuote(BaseModel):
    """执行前预估报价（M3-BE-1：由 Engine 聚合插件自声明单价，绝不写死厂商定价）。"""

    scene_count: int = 0
    shot_count: int = 0
    estimated_duration_sec: float = 0.0
    estimated_wall_sec_min: float = 0.0
    estimated_wall_sec_max: float = 0.0
    estimated_cost_usd_min: float = 0.0
    estimated_cost_usd_max: float = 0.0
    unknown_cost_items: list[str] = Field(default_factory=list)
    breakdown: list[dict[str, Any]] = Field(default_factory=list)


class PlanPatchRequest(BaseModel):
    """M3-BE-1：字段级局部修订规划书，免整份 JSON 重写。"""

    visual_direction: Optional[VisualDirection] = None
    music_suggestion: Optional[str] = None
    transition_style: Optional[str] = None
    subtitle_config: Optional[dict[str, Any]] = None
    chapter_config: Optional[dict[str, Any]] = None
    scene_patches: list[dict[str, Any]] = Field(default_factory=list)


# ── R2-BE-1（#10）：WCAG 2.1 对比度校验、单幕覆盖清洗与 6 层视觉令牌继承链 ────────

_HEX_COLOR_RE = re.compile(r"^#?([0-9a-fA-F]{3}|[0-9a-fA-F]{6})$")
VISUAL_DIRECTION_OVERRIDE_KEYS: frozenset[str] = frozenset({
    "animation_style",
    "motion_intensity",
    "transition_preference",
    "color_palette",
    "typography",
    "audio_direction",
})


def hex_to_rgb(hex_color: str) -> Optional[tuple[int, int, int]]:
    m = _HEX_COLOR_RE.match(str(hex_color or "").strip())
    if not m:
        return None
    raw = m.group(1)
    if len(raw) == 3:
        raw = "".join(ch * 2 for ch in raw)
    return (int(raw[0:2], 16), int(raw[2:4], 16), int(raw[4:6], 16))


def relative_luminance(hex_color: str) -> Optional[float]:
    """WCAG 2.1 相对亮度计算 L ∈ [0, 1]。"""
    rgb = hex_to_rgb(hex_color)
    if rgb is None:
        return None

    def _lin(channel: int) -> float:
        s = channel / 255.0
        return s / 12.92 if s <= 0.03928 else ((s + 0.055) / 1.055) ** 2.4

    r, g, b = rgb
    return 0.2126 * _lin(r) + 0.7152 * _lin(g) + 0.0722 * _lin(b)


def contrast_ratio(fg_hex: str, bg_hex: str) -> Optional[float]:
    """WCAG 2.1 对比度比值 (L1 + 0.05) / (L2 + 0.05) ∈ [1.0, 21.0]。"""
    l1 = relative_luminance(fg_hex)
    l2 = relative_luminance(bg_hex)
    if l1 is None or l2 is None:
        return None
    hi, lo = (l1, l2) if l1 >= l2 else (l2, l1)
    return round((hi + 0.05) / (lo + 0.05), 2)


def evaluate_visual_contrast(vd: VisualDirection | dict[str, Any]) -> list[dict[str, Any]]:
    """校验字幕字色/主色对背景底色的 WCAG AA 可读性（仅警示，不阻断保存）。"""
    palette = (
        vd.color_palette if isinstance(vd, VisualDirection)
        else (vd.get("color_palette") if isinstance(vd, dict) else {})
    ) or {}
    surface = str(palette.get("surface") or "#0E101A")
    checks = [
        ("caption_text", "surface", 4.5, "字幕文字与背景对比度偏低（建议 ≥ 4.5:1）"),
        ("primary", "surface", 3.0, "主强调色与背景对比度偏低（大字/图形建议 ≥ 3.0:1）"),
    ]
    warnings: list[dict[str, Any]] = []
    for fg_key, bg_key, threshold, hint in checks:
        fg = str(palette.get(fg_key) or "")
        if not fg:
            continue
        ratio = contrast_ratio(fg, surface)
        if ratio is not None and ratio < threshold:
            warnings.append({
                "pair": f"{fg_key}/{bg_key}",
                "foreground": fg,
                "background": surface,
                "ratio": ratio,
                "threshold": threshold,
                "level": "AA",
                "message": f"{hint}：当前 {ratio:.2f}:1（{fg} on {surface}）",
            })
    return warnings


def sanitize_style_override(raw: Any) -> tuple[dict[str, Any], list[str]]:
    """清洗单幕 `style_override`：仅保留 VisualDirection 合法子集字段，未知键忽略并告警。"""
    if not isinstance(raw, dict):
        return {}, []
    cleaned: dict[str, Any] = {}
    ignored: list[str] = []
    for k, v in raw.items():
        if k not in VISUAL_DIRECTION_OVERRIDE_KEYS:
            ignored.append(str(k))
            continue
        if k in ("color_palette", "typography", "audio_direction"):
            if isinstance(v, dict):
                cleaned[k] = {str(sk): sv for sk, sv in v.items() if sv is not None and sv != ""}
        elif v is not None and str(v).strip():
            cleaned[k] = str(v).strip()
    return cleaned, ignored


def _deep_merge_visual(base: dict[str, Any], override: Optional[dict[str, Any]]) -> dict[str, Any]:
    if not isinstance(override, dict) or not override:
        return base
    out = copy.deepcopy(base)
    for k, v in override.items():
        if k not in VISUAL_DIRECTION_OVERRIDE_KEYS or v is None:
            continue
        if k in ("color_palette", "typography", "audio_direction") and isinstance(v, dict):
            target = dict(out.get(k) or {})
            for sk, sv in v.items():
                if sv is not None and sv != "":
                    target[sk] = sv
            out[k] = target
        elif isinstance(v, str) and v.strip():
            out[k] = v.strip()
    return out


def resolve_visual_direction(
    *,
    category: Optional[dict[str, Any]] = None,
    persona: Optional[dict[str, Any]] = None,
    brief_prefs: Optional[dict[str, Any]] = None,
    plan: Optional[dict[str, Any] | ProductionPlan] = None,
    scene_id: Optional[str] = None,
    check_fonts: bool = False,
) -> dict[str, Any]:
    """R2-BE-1 统一 6 层视觉令牌继承解析器。

    优先级（由低到高）：
    1. 内置默认（`VisualDirection()`）
    2. Category 默认风格（预留 `#11` Type Bundle 接入口）
    3. Persona 风格偏好
    4. 需求对话提取偏好（`brief_prefs`）
    5. 规划书 `plan.visual_direction`
    6. 单幕 `scene.style_override`（仅当 `scene_id` 命中时生效）
    """
    merged = VisualDirection().model_dump(mode="json")
    applied_layers: list[str] = ["builtin"]

    def _extract_vd(src: Any) -> Optional[dict[str, Any]]:
        if src is None:
            return None
        if isinstance(src, VisualDirection):
            return src.model_dump(mode="json")
        if isinstance(src, dict):
            if isinstance(src.get("visual_direction"), dict):
                return src["visual_direction"]
            return src
        return None

    for layer_name, raw_src in (
        ("category", category),
        ("persona", persona),
        ("brief_prefs", brief_prefs),
    ):
        vd_part = _extract_vd(raw_src)
        if vd_part:
            merged = _deep_merge_visual(merged, vd_part)
            applied_layers.append(layer_name)

    plan_dict: dict[str, Any] = {}
    if isinstance(plan, ProductionPlan):
        plan_dict = plan.model_dump(mode="json")
    elif isinstance(plan, dict):
        plan_dict = plan

    plan_vd = _extract_vd(plan_dict.get("visual_direction"))
    if plan_vd:
        merged = _deep_merge_visual(merged, plan_vd)
        applied_layers.append("plan")

    scene_override_applied = False
    if scene_id and isinstance(plan_dict.get("scenes"), list):
        target = str(scene_id).strip()
        for sc in plan_dict["scenes"]:
            if not isinstance(sc, dict):
                continue
            sid = str(sc.get("scene_id") or sc.get("id") or "").strip()
            if sid == target and isinstance(sc.get("style_override"), dict) and sc["style_override"]:
                clean_ov, _ = sanitize_style_override(sc["style_override"])
                if clean_ov:
                    merged = _deep_merge_visual(merged, clean_ov)
                    applied_layers.append(f"scene:{target}")
                    scene_override_applied = True
                break

    vd_obj = VisualDirection.model_validate(merged)
    warnings = evaluate_visual_contrast(vd_obj)

    fonts_status: dict[str, Any] = {}
    if check_fonts:
        from clipwright.services.fontconfig import FontConfig

        for fkey, fname in vd_obj.typography.items():
            if fname:
                fonts_status[fkey] = FontConfig.resolve_with_fallback(fname)

    return {
        "visual_direction": vd_obj.model_dump(mode="json"),
        "contrast_warnings": warnings,
        "fonts": fonts_status,
        "applied_layers": applied_layers,
        "scene_id": str(scene_id or ""),
        "scene_override_applied": scene_override_applied,
    }


class ProductionPlan(BaseModel):
    """成片规划书（轻量兼容视图）。

    v1.2 起规划以 ``schema.category_spec.PlanDocument`` 为准；本模型保留是为了
    兼容历史会话与前端字段，字段与 PlanDocument 的汇总视图同构。
    """

    scene_count: int = 0
    total_duration_sec: float = 0
    scenes: list[dict[str, Any]] = Field(default_factory=list)
    music_suggestion: str = ""
    transition_style: str = ""
    #: M3-BE-1：视觉/配色/字体/动效总纲与执行前预估报价
    visual_direction: Optional[VisualDirection] = None
    quote: Optional[PlanQuote] = None
    #: 字幕与章节设置（规划书定调；关闭项生产阶段零生成）
    subtitle_config: Optional[dict[str, Any]] = None
    chapter_config: Optional[dict[str, Any]] = None
    #: #13：创作入口原素材（含口播原片）识别摘要与口播剪辑决策引用/草稿
    source_media: list[dict[str, Any]] = Field(default_factory=list)
    speech_edit_plan: Optional[dict[str, Any]] = None
    #: v1.2：结构化规划（存在时优先于 scenes 的即席结构）
    plan: Optional[dict[str, Any]] = None
    #: 展示 spec 容器（只做展示，确认与执行仍以 plan / markdown 为准）
    display_specs: dict[str, dict[str, Any]] = Field(
        default_factory=dict, description="展示 spec 容器（spec_id -> spec）"
    )

    @field_validator("display_specs", mode="before")
    @classmethod
    def _shape_display_specs(cls, value: Any) -> dict[str, dict[str, Any]]:
        return _shape_only_specs(value)


#: 展示容器最多几个 spec（防御性上限；当前能力只有 brief/plan 两个）。
_MAX_DISPLAY_SPECS = 8
#: 整个容器的 JSON 字符上限（防把模型输出原样塞进来撑爆落库文档）。
_MAX_DISPLAY_SPECS_BYTES = 128 * 1024


def _shape_only_specs(value: Any) -> dict[str, dict[str, Any]]:
    """只做**形状收口**（不按契约清洗——契约是运行时插件注册表的东西，模型层拿不到）。

    违规抛 `ValueError`（pydantic 会转成校验错误）；合法则原样保留内容，
    真正的组件/上限/动作校验在服务层装配点完成。
    """
    if value in (None, "", [], {}):
        return {}
    if not isinstance(value, dict):
        raise ValueError("display_specs 必须是对象（spec_id -> spec）")
    if len(value) > _MAX_DISPLAY_SPECS:
        raise ValueError(f"display_specs 最多 {_MAX_DISPLAY_SPECS} 项")
    out: dict[str, dict[str, Any]] = {}
    for key, spec in value.items():
        name = str(key).strip()
        if not name:
            raise ValueError("display_specs 的 spec_id 不能为空")
        if not isinstance(spec, dict):
            raise ValueError(f"display_specs[{name}] 必须是对象")
        out[name] = spec
    try:
        import json

        size = len(json.dumps(out, ensure_ascii=False, default=str))
    except (TypeError, ValueError) as exc:
        raise ValueError(f"display_specs 无法序列化：{exc}") from exc
    if size > _MAX_DISPLAY_SPECS_BYTES:
        raise ValueError(f"display_specs 超过 {_MAX_DISPLAY_SPECS_BYTES} 字符")
    return out


# ── 提示词模板（由模型生成，杜绝字段漂移）────────────────────────────────────


def _placeholder(name: str) -> Any:
    """按字段类型给一个 JSON 占位值（列表给 []，其余给 ""）。"""
    info = CreativeBrief.model_fields[name]
    factory = getattr(info, "default_factory", None)
    if factory is not None:
        try:
            value = factory()  # type: ignore[call-arg]
        except TypeError:
            value = None
        if isinstance(value, (list, dict)):
            return [] if isinstance(value, list) else {}
    return ""


def brief_field_names() -> list[str]:
    """字段名（保持模型定义顺序，输出稳定）。"""
    return list(CreativeBrief.model_fields)


def brief_prompt_template() -> str:
    """生成提示词里的字段表与 JSON 骨架（两段都用模型字段，顺序固定）。"""
    table = ["| 字段 | 类型 | 说明 |", "|---|---|---|"]
    properties = CreativeBrief.model_json_schema().get("properties", {})
    for name in brief_field_names():
        info = CreativeBrief.model_fields[name]
        schema = properties.get(name, {})
        type_name = schema.get("type") or (
            "array" if schema.get("items") is not None else "string"
        )
        table.append(f"| `{name}` | {type_name} | {info.description or ''} |")

    skeleton = {
        "reply": "对用户的自然语言回复",
        "brief_draft": {name: _placeholder(name) for name in brief_field_names()},
        "is_ready": False,
        "missing_info": ["还未了解的信息"],
    }
    body = json.dumps(skeleton, ensure_ascii=False, indent=2)
    return "\n".join(table) + "\n\n```json\n" + body + "\n```"


__all__ = [
    "CreativeBrief",
    "MessageRole",
    "PlanPatchRequest",
    "PlanQuote",
    "ProductionPlan",
    "RequirementsMessage",
    "SessionStatus",
    "VISUAL_DIRECTION_OVERRIDE_KEYS",
    "VisualDirection",
    "brief_field_names",
    "brief_prompt_template",
    "contrast_ratio",
    "evaluate_visual_contrast",
    "hex_to_rgb",
    "relative_luminance",
    "resolve_visual_direction",
    "sanitize_style_override",
]

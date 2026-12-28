"""结构 Agent（StructureAgent）— 脚本骨架生成 + 场景验证 + 超时保护。"""

from __future__ import annotations

import asyncio
import json
import re
from typing import Any

from clipwright.agents.base import BaseAgent
from clipwright.schema.agent import (
    AgentContext,
    AgentDecision,
    StructureInput,
    StructureOutput,
)
from clipwright.schema.tool import ToolExecResult
from clipwright.schema.skill import SkillExecResult
from clipwright.services.llm import LLMService, MAX_OUTPUT_TOKENS
from clipwright.services.degradation import note_degradation
from clipwright.tool.base import AgentToolkit
from clipwright.tool.registry import ToolRegistry
from clipwright.config import logger

# PRD W4（2026-11-02）：提示词统一在 clipwright/prompts.py 维护；这里保留同名别名，
# 调用点一行都不用改。文案与原实现逐字一致（见 prompts.py 的迁移对照表）。
from clipwright.prompts import STRUCTURE_SYSTEM_PROMPT_TPL as SYSTEM_PROMPT_TPL, STRUCTURE_TOOL_PROMPT as TOOL_PROMPT, STRUCTURE_MG_DYNAMIC_GUIDE as MG_DYNAMIC_GUIDE, build_anim_marker_system, build_anim_marker_user  # noqa: E402
from clipwright.plugins.prompt_overrides import safe_builder


async def write_back_plan_drift_if_session(
    context: Any,
    drifts: list[dict[str, Any]],
) -> int:
    """V58 写回：有 ``session_id`` 就把偏离并入会话里的规划书；没有则跳过。

    **必须 offload 到线程**：会话模型的 Mongo 访问在事件循环线程里会返回协程
    （仓库既有的 `_io()` 陷阱，`_persist` 也是这么绕开的）；直接在协程里同步调用
    会静默失败——本轮真机就踩到过"返回 0、写入没发生"。
    """
    session_id = str((getattr(context, "extra_params", None) or {}).get("session_id") or "")
    if not session_id or not drifts:
        return 0
    try:
        from clipwright.services.requirements_service import write_back_plan_drift

        return await asyncio.to_thread(write_back_plan_drift, session_id, drifts)
    except Exception as exc:  # noqa: BLE001 - 写回失败不得影响出片
        logger.warning("规划偏离写回失败（已跳过）: %s", exc)
        return 0


def compose_structure_prompt(base: str, category_id: str) -> str:
    """结构阶段的类型注入（身份 + structure 槽位，固定序）。

    抽成模块级函数是为了能单测：结构阶段的 ``execute()`` 牵动 LLM + 工具链，
    在单测里捕获 system prompt 成本太高，容易变成"测试跑不动、接线悄悄丢掉"。
    """
    from clipwright.services.type_prompts import compose

    return compose(base, category_id, "structure")






# mg_dynamic 标记引导 — 供 _build_anim_guide 与 _enrich_scene_animations 共用，
# 保证两处引导一致：payload 结构化（description/text/style/data）+ 选择规则。
# 开场允许保留动画标记的快节奏视频类型（插件 id 集合）。
# 快节奏类型（如鬼畜快剪 kichiku_fastcut）开场即为高能引入，应允许开场动画标记；
# 其余类型（knowledge_longform 知识长片等）维持开场禁动画 —— 开场口播引入，
# 动画用于中段论证/数据/对比。TypeMaker 新增的快节奏类型在此追加 id 即可生效。
_OPENING_ANIMATION_ALLOWED_PLUGIN_IDS: frozenset[str] = frozenset(
    {"kichiku_fastcut"}
)


def _pick_better_scenes(
    a: tuple[list[dict], list[str]], b: tuple[list[dict], list[str]]
) -> tuple[list[dict], list[str]]:
    """B7: 双稿择优启发式 — 有效场景数 3-20 区间内越多越优，越界惩罚；平局取 a。"""
    def _score(pair: tuple[list[dict], list[str]]) -> float:
        n = len(pair[0])
        if n == 0:
            return -1.0
        if 3 <= n <= 20:
            return float(n)
        return -abs(n - 8)

    return b if _score(b) > _score(a) else a


def _align_scene_durations(
    scenes: list[dict],
    audio_duration_sec: float = 0.0,
    dub_segments: list | None = None,
) -> tuple[list[dict], str]:
    """把场景时长对齐到配音时间轴（等比缩放），返回 (scenes, warning)。

    E2E 2026-10-28 实测缺口：**只有"复用已确认规划书"分支**做过这件事，
    全新生成的分支完全不管 `audio_duration_sec`——LLM 常把 6 个场景各写 6s，
    面对 702s 的配音，时间线只覆盖 36s（5%），画面还没进入论证就结束了。
    缩放规则与复用分支一致；dub_segments 有真实分段时以它的末段为准。
    """
    warning = ""
    if not scenes:
        return scenes, warning
    target = 0.0
    if isinstance(dub_segments, list) and dub_segments:
        try:
            target = max(
                float(s.get("end_sec", 0) or 0)
                for s in dub_segments if isinstance(s, dict)
            )
        except Exception:  # noqa: BLE001 — 分段脏数据不阻断
            target = 0.0
    if target <= 0:
        target = float(audio_duration_sec or 0)
    total = sum(float(s.get("duration_sec", 0) or 0) for s in scenes)
    if target <= 0 or total <= 0:
        return scenes, warning
    scale = target / total
    if abs(scale - 1.0) <= 0.02:
        return scenes, warning
    # 权重优先用口播字数：同一段配音里，长段落的镜头就该更长。
    # 口播全空时退回原 duration_sec 比例（纯等比缩放）。
    weights = [len(str(s.get("voiceover_script") or "").strip()) for s in scenes]
    if sum(weights) <= 0:
        weights = [float(s.get("duration_sec", 0) or 0) for s in scenes]
    weight_sum = sum(weights)
    if weight_sum <= 0:
        return scenes, warning
    for s, w in zip(scenes, weights):
        s["duration_sec"] = round(target * w / weight_sum, 3)
    logger.info(
        "StructureAgent: 场景时长按配音时间轴等比缩放 ×%.2f（%.1fs → %.1fs，%d 个场景）",
        scale, total, target, len(scenes),
    )
    return scenes, f"场景时长已按配音时间轴缩放 ×{scale:.2f}"


def _extract_first_json_object(text: str) -> dict | None:
    """从混杂文本里捞出第一个完整 JSON 对象（忽略围栏与前后说明）。"""
    if not text:
        return None
    start = text.find("{")
    if start == -1:
        return None
    try:
        parsed, _ = json.JSONDecoder().raw_decode(text[start:])
    except json.JSONDecodeError:
        return None
    return parsed if isinstance(parsed, dict) else None


#: 触发「逐段标注」路径的最少段落数（短稿仍走一次性生成）
_SEGMENT_ANNOTATE_MIN = 4

#: 纯动画模式（full_animation）判定：不强制实拍素材，输出完整动画分镜
_PURE_ANIMATION_MODES: frozenset[str] = frozenset(
    {"full_animation", "pure_animation", "animation_only", "explainer_animation"}
)
_PURE_ANIMATION_CATEGORIES: frozenset[str] = frozenset({"explainer_animation"})
_PURE_STORYBOARD_CAMERAS: tuple[str, ...] = (
    "push_in", "pan_follow", "zoom_focus", "parallax_pan"
)
_PURE_STORYBOARD_COMPOSITIONS: tuple[str, ...] = (
    "headline_hero", "diagram_focus", "split_compare", "center_stage"
)
_PURE_ANIMATION_MARKER_RE = re.compile(
    r"【(?:文字动画|逻辑动画|转场动画|过渡动画|转场|动画)】"
)


def _is_pure_animation_context(context: Any, category_plugin_id: str = "") -> bool:
    """判断当前任务是否为纯动画全片模式（full_animation / explainer_animation）。"""
    extra = dict(getattr(context, "extra_params", None) or {}) if context is not None else {}
    for key in ("mode", "animation_mode", "video_mode", "render_mode"):
        raw = str(extra.get(key) or "").strip().lower()
        if raw in _PURE_ANIMATION_MODES:
            return True
    if extra.get("full_animation") is True or extra.get("pure_animation") is True:
        return True
    cat = str(category_plugin_id or getattr(context, "category_plugin_id", "") or "").strip().lower()
    if cat in _PURE_ANIMATION_CATEGORIES:
        return True
    bp = extra.get("creative_blueprint")
    if isinstance(bp, dict):
        bp_type = str(bp.get("type_id") or "").strip().lower()
        bp_mode = str(bp.get("mode") or "").strip().lower()
        if bp_type in _PURE_ANIMATION_MODES or bp_mode in _PURE_ANIMATION_MODES:
            return True
    return False


def _script_coverage(scenes: list | None, script_text: str) -> float:
    """场景口播覆盖文稿的比例（0-1）。没有文稿时返回 1.0（不做判断）。"""
    script = (script_text or "").strip()
    if not script:
        return 1.0
    if not isinstance(scenes, list):
        return 0.0
    covered = 0
    for s in scenes:
        if not isinstance(s, dict):
            continue
        covered += len(str(s.get("voiceover_script") or "").strip())
    return min(1.0, covered / max(1, len(script)))


#: 复用已确认场景表的最低覆盖度；低于此值说明规划书的分镜缺了正文
_MIN_REUSE_COVERAGE = 0.5
#: 重新生成后仍低于此覆盖度 → 用确定性分段兜底（保证不出"半截片"）
_MIN_ACCEPT_COVERAGE = 0.6
#: 单场景口播的字数上限（超过就按标点再切一刀）
_SCENE_CHARS_SOFT_MAX = 240


def _split_script_paragraphs(script_text: str) -> list[str]:
    """按段落 + 标点把文稿切成"每段一句一场景"的确定性分段。"""
    text = (script_text or "").replace("\r\n", "\n").strip()
    if not text:
        return []
    paras = [p.strip() for p in re.split(r"\n{1,}", text) if p.strip()]
    chunks: list[str] = []
    for para in paras:
        if len(para) <= _SCENE_CHARS_SOFT_MAX:
            chunks.append(para)
            continue
        # 长段落按句末标点切，再贪心合并到软上限
        sentences = [s.strip() for s in re.split(r"(?<=[。！？!?；;])", para) if s.strip()]
        buf = ""
        for sent in sentences:
            if buf and len(buf) + len(sent) > _SCENE_CHARS_SOFT_MAX:
                chunks.append(buf)
                buf = sent
            else:
                buf += sent
        if buf:
            chunks.append(buf)
    return [c for c in chunks if c]


def _scenes_from_script(script_text: str, audio_duration_sec: float = 0.0) -> list[dict]:
    """按文稿确定性生成逐段分镜（覆盖全文；不依赖 LLM）。

    只在 LLM 分镜明显"漏正文"时作为兜底：宁可场景机械一点，
    也不能让 702s 的配音只配上 36s 的画面。
    """
    chunks = _split_script_paragraphs(script_text)
    if not chunks:
        return []
    total_chars = sum(len(c) for c in chunks) or 1
    target = float(audio_duration_sec or 0) or float(total_chars) / 4.5
    scenes: list[dict] = []
    for i, chunk in enumerate(chunks):
        title = chunk[:24].replace("\n", " ")
        keywords = [w for w in re.split(r"[^\w\u4e00-\u9fff]+", chunk) if len(w) > 1][:4]
        scenes.append({
            "title": title or f"场景 {i + 1}",
            "description": f"口播段落 {i + 1}：{chunk[:60]}",
            "duration_sec": round(target * len(chunk) / total_chars, 3),
            "keywords": keywords or [f"段落{i + 1}"],
            "voiceover_script": chunk,
            "visual_description": "",
        })
    return scenes


def _validate_scenes(scenes: list[dict]) -> tuple[list[dict], list[str]]:
    """验证场景列表的完整性，过滤无效场景。

    Returns:
        (valid_scenes, warnings)
    """
    valid = []
    warnings = []
    for i, s in enumerate(scenes):
        issues = []
        if not s.get("title"):
            issues.append("缺少 title")
        if not s.get("description"):
            issues.append("缺少 description")
        dur = s.get("duration_sec", 0)
        if not isinstance(dur, (int, float)) or dur <= 0:
            issues.append(f"duration_sec 无效: {dur}")
        # Keywords is optional - auto-generate from title/description if missing
        if not isinstance(s.get("keywords"), list) or len(s.get("keywords", [])) == 0:
            # Auto-generate keywords from title and description
            title = s.get("title", "")
            desc = s.get("description", "")
            auto_keywords = []
            if title:
                auto_keywords.extend(title.split()[:3])
            if desc:
                auto_keywords.extend(desc.split()[:2])
            s["keywords"] = auto_keywords[:5] if auto_keywords else ["场景"]
            warnings.append(f"场景[{i}] keywords 已自动补全")
        if issues:
            warnings.append(f"场景[{i}] {', '.join(issues)}，已过滤")
        else:
            valid.append(s)
    if not valid and scenes:
        warnings.append("所有场景均无效，使用 fallback")
    return valid, warnings


class StructureAgent(BaseAgent[StructureInput, StructureOutput]):
    """结构 Agent：根据选题和 Persona 生成脚本骨架。"""

    agent_name = "structure_agent"
    #: 结构阶段是最重的 LLM 调用（长文稿 → 40+ 场景 JSON，还要先跑
    #: describe_llm_mg / list_animations 两轮工具）。默认 300s 实测不够：
    #: 702s 配音的长文稿在 300s 被整个掐断，规划书直接生成失败。
    timeout_sec = 1800

    def __init__(self) -> None:
        super().__init__()
        self._llm = LLMService()

    @staticmethod
    def _build_system_prompt(
        identity: dict, language: dict, rhythm: dict, constraints: dict,
        *, paragraph_count: int = 0, target_sec: float = 0.0,
    ) -> str:
        """构建结构生成 system prompt。

        轮71：identity.positioning / class_perspective 此前从未进入提示词
        （Persona 治理面板可编辑，但结构 Agent 永远读不到）。

        E2E 2026-10-28：这里原本硬写「4-6 个场景」。面对 702s 配音、4203 字
        （40+ 段）的长文稿，模型老实按 4-6 个场景产出——每个场景背 100s 口播、
        正文只覆盖开头几段。场景数必须**由文稿长度决定**，不是常量。
        """
        tone = identity.get("tone") or "neutral"
        extra_lines = []
        if identity.get("positioning"):
            extra_lines.append(f"- 账号定位: {identity['positioning']}")
        if identity.get("class_perspective"):
            extra_lines.append(f"- 阶层视角: {identity['class_perspective']}")
        if paragraph_count and paragraph_count >= 4:
            scene_rule = (
                f"1. **覆盖全文**：用户文稿共 {paragraph_count} 段，请**一段一个场景**"
                f"（保留段落边界，不得合并、不得漏段、不得只写开头），"
                f"总场景数约 {paragraph_count} 个（±20% 以内）"
            )
        else:
            scene_rule = "1. 4-6 个场景"
        coverage_rule = ""
        if paragraph_count and paragraph_count >= 4:
            coverage_rule = (
                "7. **voiceover_script 必须是该段文稿的原话**（逐字照抄，不得概括、"
                "改写或省略）；所有场景的 voiceover_script 连起来要覆盖全文"
            )
            if target_sec:
                coverage_rule += (
                    f"\n8. 各场景 duration_sec 之和应接近 {target_sec:.0f}s，"
                    "按该段口播字数比例分配（长段落镜头更长）"
                )
        from clipwright.plugins.prompt_overrides import resolve_constant
        return resolve_constant("STRUCTURE_SYSTEM_PROMPT_TPL").format(
            tone=tone,
            academic_density=language.get("academic_density", 0.1),
            max_sentence_len=language.get("max_sentence_len", 30),
            cut_profile=rhythm.get("cut_profile", "even_flow"),
            max_duration=constraints.get("max_duration_sec", 900),
            persona_identity="\n".join(extra_lines),
            scene_rule=scene_rule,
            coverage_rule=coverage_rule,
        )

    async def execute(
        self, input_data: StructureInput, context: AgentContext
    ) -> StructureOutput:
        try:
            persona_config = input_data.persona_config
            identity = persona_config.get("identity", {})
            language = persona_config.get("language", {})
            rhythm = persona_config.get("rhythm", {})
            constraints = persona_config.get("constraints", {})

            tone = identity.get("tone") or "neutral"
            pure_animation = _is_pure_animation_context(context, context.category_plugin_id)

            # 复用人在回路已确认的场景结构（production_plan.raw_scenes），
            # 避免管线重新生成导致与用户确认的规划书发生漂移（绕过审阅）。
            # **但复用要看覆盖度**：E2E 2026-10-28 实测，规划书里的 6 个场景只覆盖
            # 4203 字文稿的开头一段（后 2/3 全丢），而复用是无条件的——主 agent
            # 反复要求"忽略残次场景表、逐段重排"都被复用分支吞掉，任务彻底卡死。
            confirmed_scenes = []
            if isinstance(input_data.production_plan, dict):
                confirmed_scenes = input_data.production_plan.get("raw_scenes") or []
            coverage = _script_coverage(
                confirmed_scenes, str(context.extra_params.get("script_text", "") or ""),
            )
            _has_script = bool(str(context.extra_params.get("script_text", "") or "").strip())
            if confirmed_scenes and _has_script and coverage < _MIN_REUSE_COVERAGE:
                logger.warning(
                    "StructureAgent: 已确认规划书的场景只覆盖文稿 %.0f%%（%d 个场景），"
                    "跳过复用改为重新生成",
                    coverage * 100, len(confirmed_scenes),
                )
                note_degradation(
                    "confirmed_plan_incomplete",
                    detail=(f"已确认规划书的 {len(confirmed_scenes)} 个场景只覆盖文稿 "
                            f"{coverage * 100:.0f}%，已改为重新生成分镜"),
                    scope="scenes",
                    impact="场景表与已确认规划书不一致（覆盖度优先）",
                )
                confirmed_scenes = []
            if confirmed_scenes and isinstance(confirmed_scenes, list):
                reused, reuse_warnings = _validate_scenes(confirmed_scenes)
                if reused:
                    logger.info("StructureAgent: 复用已确认规划书的 %d 个场景（跳过重新生成）", len(reused))
                    # 确认简报摘要随 result_data（script_skeleton）流向下游
                    # 素材/剪辑/音频——修复「复用路径下确认字段全部死亡」的契约断裂
                    brief = input_data.creative_brief if isinstance(input_data.creative_brief, dict) else {}
                    brief_summary = {
                        k: brief[k] for k in (
                            "title", "core_message", "key_elements", "era_background",
                            "reference_style", "target_audience", "style_direction",
                            "special_requirements",
                        ) if brief.get(k)
                    }
                    # 配音时间轴对齐——dub_segments 有真实分段时以分段末段为准，
                    # 否则退回上传配音的总时长（旧实现只认 dub_segments，
                    # 直接上传整段配音的会话在这里完全不对齐）。
                    reused, align_warning = _align_scene_durations(
                        reused,
                        float(context.extra_params.get("audio_duration_sec", 0) or 0),
                        context.extra_params.get("dub_segments") or [],
                    )
                    if align_warning:
                        reuse_warnings.append(align_warning)
                    # 为缺少动画标记的场景调用 LLM 补充动画标记（不硬编码），
                    # 使 AnimationAgent 能创建动画（含 LLM 动态 MG 动画）。
                    reused = await self._enrich_scene_animations(reused, context)
                    # 源头剥离开场动画标记（按视频类型分支）：知识类开场是口播引入，
                    # 动画用于中段论证/数据/对比；快节奏类型（kichiku_fastcut 等）开场允许动画。
                    if pure_animation:
                        reused = self._ensure_pure_animation_storyboard(
                            reused,
                            context,
                            creative_blueprint=getattr(input_data, "creative_blueprint", None),
                        )
                    else:
                        reused = self._strip_opening_animation_markers(
                            reused, context.category_plugin_id
                        )
                    _reuse_skeleton = {
                        "topic": context.topic,
                        "tone": tone,
                        "scene_count": len(reused),
                        "brief": brief_summary,
                        "_warnings": reuse_warnings + ["复用已确认规划书场景"],
                    }
                    if pure_animation:
                        _reuse_skeleton.update(
                            self._pure_script_skeleton_meta(context, reused, input_data)
                        )
                    output = StructureOutput(
                        decision=AgentDecision.PASS,
                        script_skeleton=_reuse_skeleton,
                        scenes=reused,
                    )
                    output._llm_usage = None
                    # R8：复用路径同样接地。**已带上引用的场景原样保留**
                    # （`keep_existing=True`），所以人工指定的引用不会被检索结果覆盖；
                    # 只补那些"用户确认时还没有引用"的场景。
                    # 纯动画模式不强制实拍素材接地：保留完整动画分镜语义
                    if not pure_animation:
                        grounded, gnotes = self._ground_scenes(
                            reused, context, list(output.script_skeleton.get("_warnings") or [])
                        )
                        if grounded:
                            output.scenes = grounded
                            output.script_skeleton["_warnings"] = gnotes
                    # E2E 2026-10-28：素材/剪辑阶段读的是
                    # `script_skeleton["scenes"]`（material_agent:719、
                    # edit_agent:276），而 StructureOutput 的 scenes 是**平级字段**，
                    # 黑板里也只是另一个 key。结果：material 永远拿到 scenes=[]
                    # → 「候选素材 0 条」→ 整条任务在第 2 步就失败。
                    output.script_skeleton["scenes"] = output.scenes
                    return output

            _script_for_rule = str(context.extra_params.get("script_text", "") or "")
            system_prompt = self._build_system_prompt(
                identity, language, rhythm, constraints,
                paragraph_count=len(_split_script_paragraphs(_script_for_rule)),
                target_sec=float(context.extra_params.get("audio_duration_sec", 0) or 0),
            )
            # V1/V15：类型身份 + 结构阶段规范固定序注入（无槽位时零变化）
            system_prompt = compose_structure_prompt(
                system_prompt, context.category_plugin_id or ""
            )
            from clipwright.plugins.prompt_overrides import resolve_constant
            system_prompt += resolve_constant("STRUCTURE_TOOL_PROMPT")

            # A-16（plan-first）：先取规划；开了 plan_first 却没有规划 → 明确失败，
            # 不许悄悄退回"自由生成"（验收 V55）。
            from clipwright.services.plan_first import (
                PlanMissing,
                plan_prompt_block,
                require_plan,
            )

            try:
                plan = require_plan(context.extra_params)
            except PlanMissing as exc:
                logger.error("StructureAgent: plan-first 缺少规划，明确失败: %s", exc)
                return StructureOutput(
                    decision=AgentDecision.FAIL,
                    script_skeleton={
                        "topic": context.topic,
                        "_warnings": [str(exc)],
                        "failure_reason": "plan_missing",
                    },
                    scenes=[],
                )
            if plan is not None:
                block = plan_prompt_block(plan)
                if block:
                    system_prompt += "\n\n" + block

            # F-04 落点：用户创作提示词（L1，优先于类型默认风格）
            from clipwright.services.creative_prompt import creative_prompt_block

            user_prompt_block = creative_prompt_block(context.extra_params)
            if user_prompt_block:
                system_prompt += "\n\n" + user_prompt_block

            if input_data.persona_prompt:
                system_prompt += f"\n\n## Persona Prompt\n{input_data.persona_prompt}\n"
            if input_data.vision_prompt:
                system_prompt += f"\n\n## Vision Prompt\n{input_data.vision_prompt}\n"
            if isinstance(getattr(input_data, "creative_blueprint", None), dict):
                bp = input_data.creative_blueprint
                bp_prompts = (bp.get("prompts") or {}).get("slots") or {}
                bp_lines: list[str] = []
                if bp.get("positioning"):
                    bp_lines.append(f"- 频道定位：{bp['positioning']}")
                for slot_key, title in (
                    ("genre", "工艺总纲"),
                    ("structure", "叙事骨架"),
                    ("anti_patterns", "反模式禁区"),
                    ("lexicon", "表达口吻"),
                ):
                    slot_val = bp_prompts.get(slot_key)
                    txt = slot_val.get("text", "") if isinstance(slot_val, dict) else ""
                    if txt.strip():
                        bp_lines.append(f"- {title}：{txt.strip()}")
                skills = bp.get("skills") or []
                if skills:
                    bp_lines.append(
                        "- 挂载方法论 Skill："
                        + "、".join(str(s.get("name") or s.get("id")) for s in skills if isinstance(s, dict))
                    )
                if bp_lines:
                    system_prompt += "\n\n## 六元创作蓝图（VideoType × Persona）\n" + "\n".join(bp_lines) + "\n"
            if input_data.rag_context:
                system_prompt += f"\n\n## 参考知识\n{input_data.rag_context}\n"

            from clipwright.plugins.prompt_registry import PluginPromptRegistry
            plugin_prompts = PluginPromptRegistry.get_for_agent("structure")
            if plugin_prompts:
                system_prompt += "\n\n## 插件能力\n" + "\n\n".join(plugin_prompts)

            # 轮 84（数码评测专项）：品类结构模板——类型插件可声明"这类视频
            # 该按什么骨架展开"（如评测 = 开箱→参数→实测→总结），此前系统
            # prompt 品类无关，结构全靠 LLM 自由发挥；外部插件的
            # get_structure_template 能力也在此一并接线（原为死能力）。
            category_tpl = self._get_category_structure_template(
                context.category_plugin_id
            )
            if category_tpl:
                system_prompt += (
                    f"\n\n## 视频类型结构模板（{context.category_plugin_id}）\n"
                    "场景划分应严格遵循以下段落骨架（段落顺序与占比可按选题微调，"
                    "但不可缺失核心段落）：\n" + category_tpl
                )


            # R8：把"素材库里实际有什么"注入结构 prompt——**先看料再排场景**，
            # 而不是先排出场景再去找料（找不到就编）。没有索引时返回 ""，零变化。
            index_context = self._index_context(context)
            if index_context and not pure_animation:
                system_prompt += (
                    "\n\n## 素材库里已建索引的内容（排场景前请先看料）\n"
                    "下面是你手上**真实可用**的画面。场景描述里的画面要求应尽量落在这些内容上；"
                    "库里确实没有的，就在 description 里说明「需补充素材」，"
                    "不要假设有拍不到的画面。\n" + index_context
                )
            pure_block = ""
            if pure_animation:
                pure_block = self._build_pure_animation_storyboard_prompt()
                system_prompt += "\n\n" + pure_block

            video_mode = context.extra_params.get("video_mode", "voiceover")
            script_text = context.extra_params.get("script_text", "")
            audio_duration = context.extra_params.get("audio_duration_sec", 0)

            user_prompt = f"选题：{context.topic}\n请生成脚本骨架。"
            extra_annotate_parts: list[str] = []

            # 注入用户审阅确认的简报/规划书（人在回路审阅结果，须严格遵循）
            brief_context = self._build_brief_context(
                input_data.creative_brief, input_data.production_plan
            )
            if brief_context:
                user_prompt += brief_context
                extra_annotate_parts.append(brief_context.strip())

            # 注入 animation_intents（来自 RequirementsAgent）
            anim_intents = context.extra_params.get("animation_intents", [])
            if anim_intents:
                intent_lines = ["\n## 动画需求意图（来自需求分析）"]
                for intent in anim_intents:
                    if isinstance(intent, dict):
                        desc = intent.get("description", "")
                        text = intent.get("text_content", "")
                        style = intent.get("style_hint", "")
                        intent_lines.append(f"- [{intent.get('type', 'mg')}] {desc}")
                        if text:
                            intent_lines.append(f"  文字: {text}")
                        if style:
                            intent_lines.append(f"  风格: {style}")
                intent_block = "\n".join(intent_lines)
                user_prompt += intent_block
                extra_annotate_parts.append(intent_block.strip())

            # 注入配音时间轴（来自 DubView，用于场景时间对齐）
            dub_segments = context.extra_params.get("dub_segments", [])
            if dub_segments and isinstance(dub_segments, list):
                dub_lines = ["\n## 配音时间轴（场景时间须与之对齐）"]
                for i, seg in enumerate(dub_segments):
                    if isinstance(seg, dict):
                        start = seg.get("start", 0)
                        end = seg.get("end", 0)
                        text = seg.get("text", "")
                        dub_lines.append(f"- 片段{i+1}: {start:.1f}s - {end:.1f}s | {text[:50]}")
                user_prompt += "\n".join(dub_lines)
                logger.info("StructureAgent: 注入 %d 个配音片段到 prompt", len(dub_segments))

            anim_guide = self._build_anim_guide()
            user_prompt = self._build_user_prompt(
                video_mode, script_text, audio_duration, user_prompt, anim_guide,
            )
            if pure_block:
                user_prompt += "\n\n" + pure_block
                extra_annotate_parts.append(pure_block)

            scenes: list[dict] = []
            warnings: list[str] = []

            from clipwright.config import settings
            has_api_key = bool(settings.llm_api_key)
            logger.info("StructureAgent: 选题=%s, tone=%s, has_api_key=%s", context.topic, tone, has_api_key)
            logger.info(
                "StructureAgent: mode=%s, 文稿=%d 字, 配音=%ss",
                video_mode, len(script_text), audio_duration,
            )

            # ── 长文稿逐段标注路径（voiceover）──────────────────────────
            # 逐段分镜的 JSON 有 40+ 条、每条都带 200 字口播原话 —— 一次性让
            # 模型输出会被 max_tokens/reasoning 截断（实测 16384 仍只吐出散文，
            # 解析出 0 个场景）。改成分工：**分段由代码定（段落边界）**，
            # 模型只给每段写 title/description/keywords/动画标记。
            # 这样输出小一个数量级，且文稿覆盖 100%（不靠兜底）。
            _segments = (
                _split_script_paragraphs(script_text)
                if (video_mode == "voiceover" and script_text.strip()) else []
            )
            if has_api_key and len(_segments) >= _SEGMENT_ANNOTATE_MIN:
                annotated = await self._annotate_segments(
                    _segments, system_prompt, context, float(audio_duration or 0),
                    extra_context="\n\n".join(extra_annotate_parts),
                )
                if annotated:
                    scenes = annotated
                    warnings = list(warnings) + [f"分镜按文稿逐段生成（{len(scenes)} 段）"]

            if has_api_key and not scenes:
                # 动态收集所有声明 agent_callable 且可用的工具
                # （内置 list_animations/describe_llm_mg + 插件注册工具），
                # 不再硬编码工具列表，插件工具可被 LLM 主动调用。
                available_tools: dict[str, Any] = {}
                for tool in ToolRegistry.list_agent_callable():
                    available_tools[tool.name] = tool
                # 两个"必备"能力的兜底：同样走能力解析（插件可接管，缺了也不硬塞）
                for _cap in ("list_animations", "describe_mg"):
                    _tool = self.resolve_tool(_cap)
                    if _tool is not None:
                        available_tools.setdefault(_tool.name, _tool)
                tool_schemas = [
                    {
                        "type": "function",
                        "function": {
                            "name": tool.name,
                            "description": tool.description or f"Execute {tool.name}",
                            "parameters": tool.to_llm_tool("openai")["function"]["parameters"],
                        },
                    }
                    for tool in available_tools.values()
                ]
                # 轮 90（批次 8 收尾）：Skill schema 消费——可用技能以 LLM 工具
                # 形式暴露（旧实现 to_llm_tool 全仓零消费，CLAUDE.md 宣称的
                # "自动生成 LLM tool schema" 名存实亡）。执行经 _tool_executor
                # 分派到 SkillRegistry。
                from clipwright.skill.registry import SkillRegistry as _SkillRegistry
                for _info in _SkillRegistry.list():
                    if not _info.available or _info.name in available_tools:
                        continue
                    _skill = _SkillRegistry.get(_info.name)
                    if _skill is None:
                        continue
                    tool_schemas.append(_skill.to_llm_tool("openai"))
                logger.info("StructureAgent: 可用工具=%s, tool_schemas数量=%d", list(available_tools.keys()), len(tool_schemas))

                async def _generate_scenes(variant_hint: str = "") -> tuple[list[dict], list[str]]:
                    """单次结构生成（统一收口：超时+重试；失败回退 fallback）。"""
                    try:
                        up = user_prompt + variant_hint
                        # 工具轮里模型"先说话再动手"的那段 content（with_tools 的
                        # preamble）默认会被丢掉。实测（E2E 2026-10-28）：模型在带
                        # tool_calls 的那一轮就把 JSON 场景表写进 content，最后一轮
                        # 返回空 content → `LLM 响应长度=0` → 0 个场景 → 退化成模板。
                        # 这里把每轮 preamble 收起来，最终正文为空时用它兜住。
                        collected: list[str] = []

                        def _collect(text: str, _round: int = 0, _calls: Any = None) -> None:
                            if text and text.strip():
                                collected.append(text.strip())

                        result = await self.llm_call_with_retry(
                            lambda: self._llm.with_tools(
                                system_prompt=system_prompt,
                                user_prompt=up,
                                tool_executor=self._tool_executor_for_llm,
                                tools=tool_schemas,
                                pipeline_id=context.pipeline_id,
                                on_preamble=_collect,
                                # 输出预算不设人为上限（provider 自夹）
                                max_tokens=MAX_OUTPUT_TOKENS,
                            ),
                            retries=1, timeout=self.timeout_sec,
                        )
                        content = (result.content or "").strip()
                        if not content and collected:
                            content = "\n".join(collected).strip()
                            logger.info(
                                "StructureAgent: 最终轮无正文，改用工具轮 preamble 累计（%d 段, %d 字）",
                                len(collected), len(content),
                            )
                        logger.info("StructureAgent: LLM 响应长度=%d, 内容预览=%.200s", len(content), content)
                        raw_scenes = self._parse_scenes(content)
                        logger.info("StructureAgent: 解析出 %d 个原始场景", len(raw_scenes))
                        sc, wa = _validate_scenes(raw_scenes)
                        logger.info("StructureAgent: 验证后 %d 个有效场景, 警告=%s", len(sc), wa)
                        return sc, wa
                    except asyncio.TimeoutError:
                        logger.warning("StructureAgent: LLM 超时（>%ss），使用 fallback", self.timeout_sec)
                        # F9：超时回退到模板化分镜属于「完成了但打了折扣」，必须留痕
                        note_degradation(
                            "llm_timeout_fallback",
                            detail=f"StructureAgent: 分镜生成 LLM 超时（>{self.timeout_sec}s）",
                            scope="scenes",
                            impact="改用模板化分镜，结构与文案质量下降",
                        )
                        return self._fallback_scenes(context.topic, tone, script_text), [f"LLM 超时（>{self.timeout_sec}s）"]

                scenes, warnings = await _generate_scenes()

                # B15：自检回灌（同 run 修复，最多 2 次）；修复预算用完才降级
                scenes, warnings, _gate_problems = await self._gate_repair_scenes(
                    scenes, warnings, generate=_generate_scenes,
                    script_text=script_text,
                    target_sec=float(audio_duration or 0),
                )
                if _gate_problems:
                    note_degradation(
                        "scenes_gate_failed",
                        detail="；".join(_gate_problems[:5]),
                        scope="scenes",
                        impact="分镜自检未通过，继续使用最后一版并标记为降级",
                    )

                # /A9: 多方案择优 — voiceover 双稿会双倍最大 LLM 开销与耗时
                # （择优启发式只比较场景数）。批3 改为配置开关，默认关闭。
                if (video_mode == "voiceover" and script_text.strip() and scenes
                        and getattr(settings, "structure_double_draft", False)):
                    scenes_b, warnings_b = await _generate_scenes(
                        "\n\n（额外要求：请再输出一版节奏/结构安排与上述不同的替代方案，仍遵循全部约束）"
                    )
                    picked = _pick_better_scenes((scenes, warnings), (scenes_b, warnings_b))
                    scenes, warnings = picked
                    warnings = list(warnings) + ["已生成双稿并择优"]

            if not scenes:
                logger.info("StructureAgent: 无有效场景，使用 fallback")
                # F9：LLM 正常返回但没解析出可用场景 → 同样是降级
                note_degradation(
                    "scenes_fallback",
                    detail="StructureAgent: LLM 未产出可用的有效场景，改用模板化分镜",
                    scope="scenes",
                    impact="改用模板化分镜，结构与文案质量下降",
                )
                scenes = self._fallback_scenes(context.topic, tone, script_text)

            # 配音时间轴对齐（voiceover 模式）与覆盖度兜底必须先于动画丰富与开场剥离：
            # 否则覆盖度兜底替换 scenes = _scenes_from_script(...) 会把
            # _enrich_scene_animations / _ensure_chart_coverage / _ensure_outro_animation
            # 添加的动画标记全部清零。
            if video_mode == "voiceover":
                scenes, _align_warning = _align_scene_durations(
                    scenes,
                    float(audio_duration or 0),
                    context.extra_params.get("dub_segments") or [],
                )
                if _align_warning:
                    warnings = list(warnings) + [_align_warning]
                # 覆盖度兜底：LLM 分镜只覆盖文稿一小部分时，按标点重新逐段切分。
                # 宁可画面机械，也不能拿 6 个场景去配 702s 的配音（实测只剩 5% 覆盖）。
                _cov = _script_coverage(scenes, script_text)
                if script_text.strip() and _cov < _MIN_ACCEPT_COVERAGE:
                    from_script = _scenes_from_script(script_text, float(audio_duration or 0))
                    if from_script:
                        logger.warning(
                            "StructureAgent: LLM 分镜只覆盖文稿 %.0f%%（%d 个场景），"
                            "改用按标点逐段切分的 %d 个场景（确定性兜底）",
                            _cov * 100, len(scenes), len(from_script),
                        )
                        note_degradation(
                            "scenes_coverage_fallback",
                            detail=(f"LLM 分镜覆盖文稿仅 {_cov * 100:.0f}%，"
                                    f"已改用逐段切分（{len(from_script)} 个场景）"),
                            scope="scenes",
                            impact="分镜由确定性切分给出，画面描述较模板化",
                        )
                        warnings = list(warnings) + [
                            f"分镜覆盖不足（{_cov * 100:.0f}%），已改用逐段切分"
                        ]
                        scenes = from_script

            # 为缺少动画标记的场景调用 LLM 补充动画标记（不硬编码），供 AnimationAgent 创建动画
            scenes = await self._enrich_scene_animations(scenes, context)
            if pure_animation:
                scenes = self._ensure_pure_animation_storyboard(
                    scenes,
                    context,
                    creative_blueprint=getattr(input_data, "creative_blueprint", None),
                )
            else:
                # 源头剥离开场动画标记（按视频类型分支）：知识类开场是口播引入，
                # 动画用于中段论证/数据/对比；快节奏类型（kichiku_fastcut 等）开场允许动画。
                scenes = self._strip_opening_animation_markers(
                    scenes, context.category_plugin_id
                )

            # A-17：执行偏离规划 → plan_drift 留痕（JSONL + trace 事件；无 plan 时零变化）
            if plan is not None:
                try:
                    from clipwright.services.plan_first import (
                        append_drift,
                        detect_drift,
                        emit_drift_events,
                    )

                    drifts = detect_drift(plan, scenes)
                    if drifts:
                        drift_path = (context.extra_params or {}).get("plan_drift_path")
                        if drift_path:
                            append_drift(drift_path, drifts)
                        # V58：同一批偏离同时进 trace，前端运行详情可查
                        emit_drift_events(context.pipeline_id, drifts)
                        # V58：会话里的规划书同步写回（有 session_id 才写）
                        await write_back_plan_drift_if_session(context, drifts)
                        warnings = list(warnings) + [
                            f"plan_drift: {item.get('code')}" for item in drifts
                        ]
                except Exception as exc:  # noqa: BLE001 - 留痕失败不得影响出片
                    logger.warning("plan_drift 记录失败（已跳过）: %s", exc)
            # R8：给每个场景钉上真实素材镜头引用（`material_refs`），
            # 让规划书从"一段文字描述"变成"指名道姓用哪些镜头"，下游不再各剪各的。
            if pure_animation:
                scenes = self._ensure_pure_animation_storyboard(
                    scenes,
                    context,
                    creative_blueprint=getattr(input_data, "creative_blueprint", None),
                )
            else:
                scenes, warnings = self._ground_scenes(scenes, context, warnings)

            _skeleton = {
                "topic": context.topic,
                "tone": tone,
                "scene_count": len(scenes),
                # 同复用分支：下游 material/edit 只读 script_skeleton["scenes"]
                "scenes": scenes,
                "_warnings": warnings,
            }
            if pure_animation:
                _skeleton.update(self._pure_script_skeleton_meta(context, scenes, input_data))
            output = StructureOutput(
                decision=AgentDecision.PASS,
                script_skeleton=_skeleton,
                scenes=scenes,
            )
            output._llm_usage = self._llm.last_usage
            return output

        except Exception as e:
            logger.exception("StructureAgent 失败: %s", e)
            return self.build_error_output(str(e), StructureOutput)

    # ── R8：方案接地（场景 → 真实镜头引用）────────────────────

    @staticmethod
    def _index_context(context: AgentContext) -> str:
        """已建索引素材的内容摘要（无索引 → ""，行为与接线前完全一致）。"""
        from clipwright.services.content_query import index_context_text

        project_id = str((context.extra_params or {}).get("project_id") or "") or None
        try:
            return index_context_text(project_id)
        except Exception as exc:  # noqa: BLE001 — 索引读不到不该影响结构生成
            logger.info("结构 Agent 读取内容索引失败，跳过注入：%s", exc)
            return ""

    def _ground_scenes(
        self, scenes: list[dict[str, Any]], context: AgentContext, warnings: list[str],
    ) -> tuple[list[dict[str, Any]], list[str]]:
        """给场景钉真实镜头引用；**失败一律降级**（不阻断管线）。

        引用由索引检索确定性算出，不由 LLM 编——"模型编素材路径"是幻觉重灾区，
        与 R5 拦截幻觉 op 是同一个道理。
        """
        from clipwright.services.scene_grounding import ground_scenes, load_project_indexes

        project_id = str((context.extra_params or {}).get("project_id") or "") or None
        try:
            indexes = load_project_indexes(project_id)
        except Exception as exc:  # noqa: BLE001
            logger.warning("读取内容索引失败，规划书接地跳过：%s", exc)
            return scenes, warnings
        if not indexes:
            return scenes, warnings
        grounded, notes = ground_scenes(scenes, indexes)
        if not grounded:
            return scenes, warnings
        hits = sum(1 for s in grounded if s.get("material_refs"))
        logger.info("StructureAgent: 规划书接地 %d/%d 个场景引用了真实镜头", hits, len(grounded))
        return grounded, list(warnings) + notes

    def _build_anim_guide(self) -> str:
        """构建动画引导（精简版 top-N + tool 指引）。

        不再全量列出所有动画名到 prompt 中 —
        只展示各类别最常用的 top-N（N 可配），
        并提示 LLM 调用 list_animations 工具获取更多。
        动画数量从 40+ 增长到任意多也不会膨胀 prompt。
        """
        from clipwright.animation.catalog import AnimationCatalog
        TOP_N = 4  # 每类只展示前 N 个最常用动画

        parts = [
            "## 动画标记",
            "在 scene.description 中用以下格式标记动画：",
            "  【文字动画】动画名：要显示的文字",
            "  【逻辑动画】动画名：要展示的概念 或 关系描述",
            "  【过渡动画】动画名",
            "同一场景 description 最多一个标记。",
            "",
        ]

        # 文字动画 top-N
        text_anims = AnimationCatalog.get_text_animations()
        if text_anims:
            parts.append("### 常用文字动画（更多可调用 list_animations 工具）")
            for a in text_anims[:TOP_N]:
                parts.append(f"  【文字动画】{a['name']} — {a.get('desc', '')}")
            parts.append("")

        # 逻辑动画 top-N（含 MG）
        logic_anims = AnimationCatalog.get_logic_animations()
        if logic_anims:
            parts.append("### 常用逻辑动画（更多可调用 list_animations 工具）")
            for a in logic_anims[:TOP_N]:
                parts.append(f"  【逻辑动画】{a['name']} — {a.get('desc', '')}")
            parts.append("")

        # 过渡动画 top-N
        trans_anims = AnimationCatalog.get_transition_animations()
        if trans_anims:
            parts.append("### 常用过渡动画（更多可调用 list_animations 工具）")
            for a in trans_anims[:TOP_N]:
                parts.append(f"  【过渡动画】{a['name']} — {a.get('desc', '')}")
            parts.append("")

        # 动态 MG 动画 — **必须**先调用 describe_llm_mg 工具了解能力再使用
        from clipwright.plugins.prompt_overrides import resolve_constant
        parts.append(resolve_constant("STRUCTURE_MG_DYNAMIC_GUIDE"))
        parts.append("")

        total = len(text_anims) + len(logic_anims) + len(trans_anims)
        shown = min(TOP_N, len(text_anims)) + min(TOP_N, len(logic_anims)) + min(TOP_N, len(trans_anims))
        parts.append(
            f"（当前展示 {shown}/{total} 种动画，"
            "调用 list_animations 工具可获取完整列表。"
            "动画 id 或 name 均可用于标记。）"
        )

        return "\n".join(parts)

    async def _annotate_segments(
        self, segments: list[str], system_prompt: str, context: AgentContext,
        audio_duration_sec: float, *, extra_context: str = "",
    ) -> list[dict]:
        """逐段生成分镜：段落边界由代码定，模型只写 title/description/keywords/动画。

        为什么这么拆（E2E 2026-10-28 实测）：
        - 让模型「一次性输出 43 个场景（每条带 200 字口播原话）」的 JSON，
          16384 预算下它只吐出散文前言就被截断，`解析出 0 个原始场景`；
        - 而段落边界本来就是确定性的（文稿换行/句末标点），根本不需要模型判断。

        分工后：输出量降一个数量级（每段 40-80 字），文稿覆盖 100%，
        口播与时长由代码按字数分配（长段更长），不依赖任何兜底分支。
        """
        indexed = "\n".join(
            f"{i}. {seg}"
            for i, seg in enumerate(segments)
        )
        user_prompt = (
            f"下面是文稿逐段切分后的 {len(segments)} 段（已编号）。"
            "请为**每一段**产出分镜标注，不要遗漏、不要合并、不要新增段号。\n"
            "返回 JSON 对象：{\"scenes\": [{\"index\": 0, \"title\": \"8-16 字标题\", "
            "\"description\": \"画面描述（仅在适合呈现数据对比、流程因果或核心金句时附带 1 个动画标记，普通口播叙述段落不要强行加动画）\", \"keywords\": [\"可检索关键词2-4个\"]}]}\n\n"
            f"## 文稿分段\n{indexed}"
        )
        if extra_context and extra_context.strip():
            user_prompt += "\n\n" + extra_context.strip()
        try:
            anim_guide = self._build_anim_guide()
        except Exception:  # noqa: BLE001 — 指南拿不到不影响标注
            anim_guide = ""
        base_system = (system_prompt or "").strip()
        annotation_rules = (
            "## 逐段分镜标注模式要求\n"
            "请严格遵循以上全部人设、视觉、简报、类型与风格约束，为每段文稿输出分镜标注：\n"
            "- title：8-16 字，概括该段论证任务\n"
            "- description：1-3 句画面描述；仅在适合呈现数据对比、流程因果、结构图解或核心金句时附带 1 个动画标记"
            "（【文字动画】名称：文字 或 【逻辑动画】mg_dynamic:{\"description\": \"...\", \"text\": \"A|B\"}），"
            "普通口播叙述段落不要强行加动画\n"
            "- keywords：2-4 个可检索的画面关键词\n"
            "在本逐段标注模式下，只输出 JSON 对象 {\"scenes\": [...]}，不要输出任何解释文字。\n"
        )
        compact_system = f"{base_system}\n\n{annotation_rules}" if base_system else annotation_rules
        if anim_guide:
            compact_system += "\n## 可用动画\n" + anim_guide
        try:
            result = await self.llm_call_with_retry(
                lambda: self._llm.structured_output(
                    system_prompt=compact_system,
                    user_prompt=user_prompt,
                    output_schema={
                        "type": "object",
                        "properties": {
                            "scenes": {
                                "type": "array",
                                "items": {
                                    "type": "object",
                                    "properties": {
                                        "index": {"type": "integer"},
                                        "title": {"type": "string"},
                                        "description": {"type": "string"},
                                        "keywords": {"type": "array", "items": {"type": "string"}},
                                    },
                                    "required": ["index", "title", "description"],
                                },
                            },
                        },
                        "required": ["scenes"],
                    },
                    pipeline_id=context.pipeline_id,
                    max_tokens=MAX_OUTPUT_TOKENS,
                ),
                retries=1, timeout=self.timeout_sec,
            )
        except Exception as exc:  # noqa: BLE001 — 失败交由上层走原生成路径
            logger.warning("StructureAgent: 逐段标注失败（回退一次性生成）: %s", exc)
            return []

        items = result.get("scenes") if isinstance(result, dict) else None
        if not isinstance(items, list) or not items:
            # structured_output 在 JSON 解析失败时会返回 {"content": "<原始文本>"}。
            # 实测模型常常输出「说明 + JSON」，这里从原文里捞出第一个 JSON 对象。
            raw = ""
            if isinstance(result, dict):
                raw = str(result.get("content") or result.get("text") or "")
            recovered = _extract_first_json_object(raw)
            if isinstance(recovered, dict) and isinstance(recovered.get("scenes"), list):
                items = recovered["scenes"]
            else:
                logger.warning(
                    "StructureAgent: 逐段标注未产出可用 scenes（result_keys=%s, 原文预览=%s）",
                    list(result.keys()) if isinstance(result, dict) else type(result).__name__,
                    raw[:300].replace("\n", " "),
                )
                return []
        if not items:
            return []
        by_index: dict[int, dict] = {}
        for idx, item in enumerate(items):
            if not isinstance(item, dict):
                continue
            raw_index = item.get("index", idx)
            try:
                key = int(raw_index)
            except (TypeError, ValueError):
                key = idx
            by_index[key] = item

        total_chars = sum(len(s) for s in segments) or 1
        target = float(audio_duration_sec or 0) or total_chars / 4.5
        scenes: list[dict] = []
        for i, seg in enumerate(segments):
            item = by_index.get(i) or {}
            title = str(item.get("title") or "").strip() or seg[:24]
            description = str(item.get("description") or "").strip() or f"口播段落 {i + 1}：{seg[:40]}"
            keywords = item.get("keywords")
            if not isinstance(keywords, list) or not keywords:
                keywords = [w for w in re.split(r"[^\w\u4e00-\u9fff]+", seg) if len(w) > 1][:4]
            scenes.append({
                "title": title,
                "description": description,
                "duration_sec": round(target * len(seg) / total_chars, 3),
                "keywords": keywords or [f"段落{i + 1}"],
                "voiceover_script": seg,
                "visual_description": "",
            })
        logger.info(
            "StructureAgent: 逐段标注完成 %d/%d 段（模型给了 %d 条），总时长 %.1fs",
            len(scenes), len(segments), len(items), target,
        )
        return scenes

    # ── B15：结构自检 Gate（把校验放回循环内，失败回灌同 run 修复）──

    @staticmethod
    def _scene_gate_problems(
        scenes: list[dict], *, script_text: str = "", target_sec: float = 0.0,
    ) -> list[str]:
        """确定性自检：schema/时长/覆盖度。只报问题，不改写场景。"""
        problems: list[str] = []
        if not scenes:
            return ["没有可用场景（0 个）"]
        valid, issues = _validate_scenes(list(scenes))
        problems.extend(str(x) for x in issues[:8])
        if len(valid) != len(scenes):
            problems.append(f"{len(scenes) - len(valid)} 个场景字段无效（见上）")
        total = sum(float(s.get("duration_sec", 0) or 0) for s in scenes)
        if target_sec > 0:
            ratio = total / target_sec
            if ratio < 0.5 or ratio > 2.0:
                problems.append(
                    f"场景总时长 {total:.1f}s 与目标 {target_sec:.1f}s 偏差过大（{ratio:.2f}×）")
        if script_text.strip():
            cov = _script_coverage(scenes, script_text)
            if cov < _MIN_ACCEPT_COVERAGE:
                problems.append(f"分镜只覆盖文稿 {cov * 100:.0f}%（低于 "
                                f"{_MIN_ACCEPT_COVERAGE * 100:.0f}%）")
        return problems

    async def _gate_repair_scenes(
        self,
        scenes: list[dict],
        warnings: list[str],
        *,
        generate: Any,
        script_text: str = "",
        target_sec: float = 0.0,
        max_repairs: int = 2,
    ) -> tuple[list[dict], list[str], list[str]]:
        """自检不过 → 把 findings 交给公共 `drive` 的 gate，同 run 内回灌修复。

        B15b：循环/预算/终止由 `agent_loop.drive` 控制；这里只提供
        `candidate → gate` 两个纯函数，不再自建 while。
        """
        from types import SimpleNamespace

        from clipwright.services.agent_loop import (
            LoopAction, LoopBudget, LoopObservation, drive,
        )

        state: dict[str, Any] = {"scenes": list(scenes or []), "warnings": list(warnings or [])}

        def _problems() -> list[str]:
            return self._scene_gate_problems(
                state["scenes"], script_text=script_text, target_sec=target_sec)

        async def decide(observations: list[Any]) -> Any:
            rejected = [o for o in observations
                        if getattr(o, "kind", "") == "gate_rejected"]
            if rejected:
                findings = list((getattr(rejected[-1], "payload", {}) or {}).get("missing") or [])
                hint = (
                    "\n\n## 上一轮结构自检未通过（只修复这些问题，其余保持不变）\n"
                    + "\n".join(f"- {p}" for p in findings[:10])
                    + "\n请输出完整修正后的场景表（同等字段），不要只输出差异。"
                )
                fixed, more = await generate(hint)
                state["warnings"].extend(list(more or []))
                state["warnings"].append(
                    f"结构自检未通过（第 {len(rejected)} 次回灌）："
                    + "；".join(findings[:3]))
                if fixed:
                    state["scenes"] = list(fixed)
                elif not state["scenes"]:
                    # 生成器给不出场景：不再空转；由 gate 放行后带着 problems 返回
                    state["gave_up"] = True
                    return SimpleNamespace(calls=[], text="")
            return SimpleNamespace(
                calls=[LoopAction("candidate", "scenes", {})], text="")

        async def dispatch(_action: Any) -> Any:
            return LoopObservation("final_candidate", "scenes", ok=True,
                                   payload={"scenes": state["scenes"]})

        def gate(_candidate: Any) -> Any:
            if state.get("gave_up"):
                return SimpleNamespace(accepted=True, missing=[], reason="")
            problems = _problems()
            return SimpleNamespace(
                accepted=not problems, missing=problems,
                reason="；".join(problems[:5]) or "",
                code="scenes_invalid" if problems else "",
            )

        await drive(
            run_id="structure_gate",
            decide=decide,
            dispatch=dispatch,
            gate=gate,
            budget=LoopBudget(rounds=max(1, int(max_repairs) + 1),
                              actions=max(1, int(max_repairs) + 1)),
        )
        return state["scenes"], state["warnings"], _problems()

    async def _enrich_scene_animations(self, scenes: list[dict], context: AgentContext) -> list[dict]:
        """为缺少动画标记的场景调用 LLM 补充动画标记（文字动画/逻辑动画/mg_dynamic）。

        不硬编码动画：由 LLM 根据场景内容与可用动画列表（AnimationCatalog 动态提供）
        和 llm_mg 插件能力（通过 describe_llm_mg 工具动态获取）选择合适的动画标记。
        """
        import re
        marker_re = re.compile(r"【(?:文字动画|逻辑动画|转场动画|过渡动画|转场|动画)】")
        scenes_needing = [s for s in scenes if not marker_re.search(s.get("description", "") or "")]
        if not scenes_needing:
            self._ensure_chart_coverage(scenes, context.category_plugin_id)
            self._ensure_outro_animation(scenes, context.category_plugin_id)
            return scenes

        logger.info("StructureAgent: %d/%d 场景缺少动画标记，调用 LLM 补充", len(scenes_needing), len(scenes))
        anim_guide = self._build_anim_guide()

        mg_info = ""
        try:
            from clipwright.animation.mg import list_templates
            templates = list_templates()
            mg_info = (
                "\n## llm_mg 动态 MG 动画（内置，始终可用）\n"
                "llm_mg 是内置的 LLM 驱动动态 MG 动画生成引擎。"
                "可从自然语言描述动态生成完整的 HTML/CSS 动画，"
                "适用于数据图表、对比图、进度条等自定义动效。\n\n"
                "标记格式：【逻辑动画】mg_dynamic:{\"description\":\"动画描述\",\"text\":\"A|B|结果\",\"style\":\"tech_dark\"}\n"
                "在场景 description 末尾添加此标记，AnimationAgent 会在渲染时自动生成 MG 动画。"
            )
            if templates:
                names = "、".join(t["name"] for t in templates[:8])
                mg_info += f"\n可用模板（参考）：{names}"
        except Exception as e:
            logger.debug("StructureAgent: 获取 llm_mg 模板失败: %s", e)

        def _scene_line(i: int, s: dict) -> str:
            vo = str(s.get("voiceover_script") or s.get("text") or "").strip()
            base = f"场景{i}: 标题={s.get('title', '')} | 描述={s.get('description', '')}"
            return f"{base} | 口播={vo}" if vo else base

        scenes_text = "\n".join(_scene_line(i, s) for i, s in enumerate(scenes))
        # PRD W4.4：提示词在 clipwright/prompts.py（build_anim_marker_*），此处只传运行时数据
        system_prompt = safe_builder("build_anim_marker_system")(anim_guide, mg_info)
        user_prompt = safe_builder("build_anim_marker_user")(len(scenes), scenes_text)
        try:
            result = await self.llm_or_fallback(lambda: self._llm.structured_output(
                system_prompt=system_prompt,
                user_prompt=user_prompt,
                output_schema={
                    "type": "object",
                    "properties": {
                        "markers": {
                            "type": "array",
                            "items": {
                                "type": "object",
                                "properties": {
                                    "index": {"type": "integer"},
                                    "animation_marker": {"type": "string"},
                                },
                                "required": ["index", "animation_marker"],
                            },
                        },
                    },
                    "required": ["markers"],
                },
                # 推理型模型的 reasoning 会吃掉预算：不给 max_tokens 时实测
                # HTTP 200 但正文为空（"LLM 补充了 0 个动画标记"），动画全链路
                # 因此少标记。给足预算才拿得到 markers 数组。
                max_tokens=MAX_OUTPUT_TOKENS,
                pipeline_id=context.pipeline_id), fallback=None, retries=2)
            markers = result.get("markers", []) if isinstance(result, dict) else []
            enriched = 0
            for m in markers:
                idx = m.get("index")
                marker = (m.get("animation_marker") or "").strip()
                if isinstance(idx, int) and 0 <= idx < len(scenes) and marker:
                    desc = scenes[idx].get("description", "") or ""
                    if not marker_re.search(desc):
                        scenes[idx]["description"] = f"{desc} {marker}".strip()
                        enriched += 1
            logger.info("StructureAgent: LLM 补充了 %d 个动画标记", enriched)
        except Exception as e:
            logger.warning("StructureAgent: LLM 补充动画标记失败: %s", e)
        self._ensure_chart_coverage(scenes, context.category_plugin_id)
        self._ensure_outro_animation(scenes, context.category_plugin_id)
        return scenes

    # 轮 84（批次 5 收尾）：知识/评测类的图表硬规则适用类型
    _DATA_CHART_CATEGORIES = {"knowledge_longform", "digital_review"}
    _DATA_CHART_MARKER_RE = re.compile(r"【逻辑动画】|mg_[a-z_]+")
    _DATA_CHART_KEYWORDS = (
        "对比", "增长", "提升", "下降", "排名", "占比", "数据", "参数",
        "性能", "跑分", "续航", "价格", "销量", "实测", "评测", "优势",
    )

    @staticmethod
    def _get_category_structure_template(category_plugin_id: str) -> str:
        """轮 84：从类型插件取结构模板（get_structure_template，原死能力接线）。

        轮 87：同时拼接 get_annotation_templates（节奏标注参考）——
        此前该能力零消费。无类型/插件未实现/模板为空 → 返回空串（不注入）。
        """
        if not category_plugin_id:
            return ""
        try:
            from clipwright.category.registry import CategoryRegistry

            plugin = CategoryRegistry.get(category_plugin_id)
        except Exception:
            return ""
        if plugin is None:
            return ""
        parts: list[str] = []
        getter = getattr(plugin, "get_structure_template", None)
        if callable(getter):
            try:
                tpl = str(getter() or "").strip()
            except Exception:
                logger.exception("类型插件结构模板获取失败: %s", category_plugin_id)
                tpl = ""
            if tpl:
                parts.append(tpl)
        ann_getter = getattr(plugin, "get_annotation_templates", None)
        if callable(ann_getter):
            try:
                anns = [str(a) for a in (ann_getter() or []) if str(a).strip()]
            except Exception:
                anns = []
            if anns:
                parts.append("节奏标注参考（可在合适场景的 description 中落位）："
                             + "、".join(anns))
        return "\n".join(parts)


    @classmethod
    def _ensure_chart_coverage(cls, scenes: list[dict], category_plugin_id: str = "") -> int:
        """图表硬规则：知识/评测类时间线至少一个数据类动画标记。

        图表引擎（24 种 diagram preset + MG 模板）齐备但触发靠 LLM 写标记的
        概率事件——而"知识讲解必须有图表"是内容质量硬要求。候选场景（跳过
        开场）中无任何数据类标记时，向数据特征最强的场景注入确定性
        mg_dynamic 标记（MG 引擎自带 LLM→关键词→模板三级兜底，保证成片出图）。

        返回注入的场景序号（-1 = 已有覆盖/不适用，未注入）。
        """
        # A-08：类型可声明 required_animation_markers: [data_chart]；
        # 未声明时回落到旧集合（D4：本期迁出，一周期后删）。
        from clipwright.services.type_spec_runtime import required_markers

        wants_chart = "data_chart" in required_markers(category_plugin_id) or (
            category_plugin_id in cls._DATA_CHART_CATEGORIES
        )
        if not wants_chart or len(scenes) < 2:
            return -1
        if any(
            cls._DATA_CHART_MARKER_RE.search(s.get("description", "") or "")
            for s in scenes
        ):
            return -1
        keywords = cls._DATA_CHART_KEYWORDS
        best_idx, best_score = -1, 0
        for i, s in enumerate(scenes):
            if i == 0:
                continue  # 开场口播不强行配图
            text = f"{s.get('title', '')} {s.get('description', '')}"
            score = sum(text.count(k) for k in keywords)
            if score > best_score:
                best_idx, best_score = i, score
        if best_idx < 0:
            best_idx = 1  # 无数据特征词时取第一个正片场景
        s = scenes[best_idx]
        safe_title = re.sub(r'["\\]', "'", (s.get("title", "") or ""))[:40]
        desc = (s.get("description") or "").strip()
        marker = (
            f'【逻辑动画】mg_dynamic:{{"description":"{safe_title} 核心数据对比图表",'
            f'"text":"","style":"tech_dark"}}'
        )
        s["description"] = f"{desc} {marker}".strip()
        logger.info(
            "StructureAgent: %s 类图表硬规则生效——场景 %d 注入数据图表标记",
            category_plugin_id, best_idx,
        )
        return best_idx

    # 轮 93（批次 6）：片尾文字动画规则适用类型（有结构模板的内容类）
    _OUTRO_ANIMATION_CATEGORIES = {"knowledge_longform", "digital_review", "vlog_daily"}
    _ANY_ANIMATION_MARKER_RE = re.compile(
        r"【(?:文字动画|逻辑动画|转场动画|过渡动画|转场|动画)】|mg_[a-z_]+"
    )

    @classmethod
    def _ensure_outro_animation(cls, scenes: list[dict], category_plugin_id: str = "") -> int:
        """片尾文字动画规则：结尾场景无任何动画标记时补一个淡入文字动画。

        结尾"总结升华/购买建议/感谢观看"配一个收束文字动画是观感硬要求，
        与开场口播不配动画的约定（_strip_opening_animation_markers）互补。
        仅对 _OUTRO_ANIMATION_CATEGORIES 生效；已有标记则不动。
        返回注入的场景序号（-1 = 未注入）。
        """
        # A-08：declares.outro_animation 优先，未声明回落旧集合。
        from clipwright.services.type_spec_runtime import declare_flag

        if not declare_flag(
            category_plugin_id,
            "outro_animation",
            category_plugin_id in cls._OUTRO_ANIMATION_CATEGORIES,
        ) or not scenes:
            return -1
        last = scenes[-1]
        desc = (last.get("description") or "").strip()
        if cls._ANY_ANIMATION_MARKER_RE.search(desc):
            return -1

        raw_title = str(last.get("title") or "").strip()
        clean_title = re.sub(r"[\r\n【】：:]+", " ", raw_title).strip()
        is_generic_title = bool(re.match(r"^(?:场景|段落)\s*\d*$", clean_title))
        outro_text = ""
        if clean_title and not is_generic_title:
            outro_text = clean_title[:24].strip()
        if not outro_text:
            vo = str(last.get("voiceover_script") or last.get("text") or "").strip()
            if vo:
                first_clause = re.split(r"[。！？!?\r\n]+", vo)[0].strip()
                first_clause = re.sub(r"[【】：:]+", " ", first_clause).strip()
                outro_text = first_clause[:24].strip()
        if not outro_text and clean_title:
            outro_text = clean_title[:24].strip()
        if not outro_text:
            outro_text = "感谢观看"

        last["description"] = f"{desc} 【文字动画】text_fade_in：{outro_text}".strip()
        logger.info(
            "StructureAgent: %s 类片尾规则生效——末场景补充收束文字动画",
            category_plugin_id,
        )
        return len(scenes) - 1

    @staticmethod
    def _strip_opening_animation_markers(
        scenes: list[dict], category_plugin_id: str = ""
    ) -> list[dict]:
        """源头剥离开场场景（第一个场景）的动画标记。

        用户要求：知识讲解类视频开场是口播引入，开头特定时间内不应生成动画标记——
        实现应放在结构 Agent（生成源头），而非动画 Agent（消费端事后跳过）。
        复用规划书场景与 LLM 新生成场景两条路径都在返回前调用本方法，硬保证
        第一个场景的 description 不携带任何 【逻辑动画】/【文字动画】/【动画】 标记。

        按视频类型分支（来自 context.category_plugin_id）：
        - 快节奏类型（kichiku_fastcut 等，见 _OPENING_ANIMATION_ALLOWED_PLUGIN_IDS）：
          开场允许动画标记（原样保留），符合其高能开场特性；
        - 知识类及其余类型（knowledge_longform 等，含未指定类型）：维持原有剥离行为。
        """
        # A-08：declares.opening_animation=True 表示"开场允许动画标记"；
        # 未声明时回落旧集合（快速类型允许，其余剥离）。
        from clipwright.services.type_spec_runtime import declare_flag

        if declare_flag(
            category_plugin_id,
            "opening_animation",
            category_plugin_id in _OPENING_ANIMATION_ALLOWED_PLUGIN_IDS,
        ):
            return scenes
        import json
        import re
        if not scenes:
            return scenes
        opening = scenes[0]
        desc = opening.get("description", "") or ""
        tag_re = re.compile(r"【(?:文字动画|逻辑动画|转场动画|过渡动画|转场|动画)】")
        out_parts: list[str] = []
        pos = 0
        decoder = json.JSONDecoder()
        while pos < len(desc):
            m = tag_re.search(desc, pos)
            if not m:
                out_parts.append(desc[pos:])
                break
            out_parts.append(desc[pos:m.start()])
            tail = desc[m.end():]
            # 检查标记后是否紧跟名称 + 可选分隔符 + JSON 或参数
            name_sep = re.match(
                r"([^：:—\-:\s【\r\n，。；、！？,.;!?]+)(?:[ \t]*([：:—\-:])[ \t]*)?",
                tail,
            )
            stripped_end = m.end()
            if name_sep:
                has_sep = bool(name_sep.group(2))
                after_sep_start = m.end() + name_sep.end()
                after_sep = desc[after_sep_start:]
                if has_sep:
                    json_offset = 0
                    if name_sep.group(2) in (":", "："):
                        nl_json = re.match(r"^\r?\n[ \t]*\{", after_sep)
                        if nl_json:
                            json_offset = nl_json.end() - 1
                    json_tail = after_sep[json_offset:]
                    if json_tail.startswith("{"):
                        try:
                            _, json_end = decoder.raw_decode(json_tail)
                            stripped_end = after_sep_start + json_offset + json_end
                        except Exception:
                            bound_candidates = []
                            nt = tag_re.search(json_tail)
                            if nt:
                                bound_candidates.append(nt.start())
                            nl = json_tail.find("\n")
                            if nl != -1:
                                bound_candidates.append(nl)
                            end_idx = min(bound_candidates) if bound_candidates else len(json_tail)
                            stripped_end = after_sep_start + json_offset + end_idx
                    else:
                        bound_candidates = []
                        nt = tag_re.search(after_sep)
                        if nt:
                            bound_candidates.append(nt.start())
                        nl = after_sep.find("\n")
                        if nl != -1:
                            bound_candidates.append(nl)
                        end_idx = min(bound_candidates) if bound_candidates else len(after_sep)
                        stripped_end = after_sep_start + end_idx
                else:
                    stripped_end = after_sep_start
            pos = stripped_end

        stripped = re.sub(r"[ \t]+", " ", "".join(out_parts)).strip()
        if stripped != desc:
            opening["description"] = stripped
            logger.info(
                "StructureAgent: 开场场景已剥离动画标记（scene[0] title=%s, category=%s）",
                str(opening.get("title", ""))[:30],
                category_plugin_id,
            )
        return scenes

    @staticmethod
    def _build_pure_animation_storyboard_prompt() -> str:
        return (
            "## 纯动画全片模式（full_animation）分镜要求\n"
            "- 本片全程由矢量/图解/MG 动画构成，不强制实拍素材，不得写「需补充素材」；\n"
            "- 每个场景须给出完整动画分镜：visual_metaphor（视觉隐喻）、camera_type（镜头运动）、"
            "composition（构图）、background_intent（底纹意图）、transition_intent（幕间转场意图）；\n"
            "- description 保留 1 个动画标记（如 【逻辑动画】bar_chart/flow_chart/comparison 或 "
            "【文字动画】text_fade_in：...），由 AnimationAgent 生成 bg_anim/main_anim/accent_anim 三层画布；\n"
            "- 全片调色板/字体/底纹由 Style Bible 统一锁定，单幕不得自行换色。\n"
        )

    @staticmethod
    def _pure_script_skeleton_meta(
        context: AgentContext, scenes: list[dict], input_data: Any = None
    ) -> dict[str, Any]:
        meta: dict[str, Any] = {"mode": "full_animation", "pure_animation": True}
        try:
            from clipwright.animation.style_bible import resolve_style_bible

            bible = resolve_style_bible(
                context=context,
                creative_blueprint=getattr(input_data, "creative_blueprint", None),
                scene_count=len(scenes),
            )
            meta["style_bible"] = bible.to_dict()
        except Exception:  # noqa: BLE001 — 风格宪法失败不阻断分镜
            pass
        return meta

    def _ensure_pure_animation_storyboard(
        self,
        scenes: list[dict],
        context: AgentContext | None = None,
        *,
        creative_blueprint: Any = None,
    ) -> list[dict]:
        """为纯动画分镜补齐视觉隐喻/镜头构图/底纹转场意图与动画标记（确定性）。"""
        if not scenes:
            return scenes
        style: dict[str, Any] = {}
        try:
            from clipwright.animation.style_bible import resolve_style_bible

            style = resolve_style_bible(
                context=context,
                creative_blueprint=creative_blueprint,
                scene_count=len(scenes),
            ).to_dict()
        except Exception:  # noqa: BLE001 — 取不到 StyleBible 时用安全默认值
            style = {}
        palette = dict(style.get("palette") or {}) if isinstance(style.get("palette"), dict) else {}
        palette.setdefault("background", "#0f1115")
        palette.setdefault("text", "#f4f1ea")
        palette.setdefault("primary", palette["text"])
        palette.setdefault("accent", "#d97736")
        background = (
            dict(style.get("background") or {})
            if isinstance(style.get("background"), dict)
            else {}
        )
        bg_mode = str(background.get("mode") or "solid")
        bg_pattern = str(background.get("pattern") or bg_mode)
        bg_color = str(background.get("color") or palette["background"])
        bg_texture = str(background.get("texture") or "")
        motion = dict(style.get("motion") or {}) if isinstance(style.get("motion"), dict) else {}
        transition_type = str(motion.get("transition") or "dissolve")
        transition_grammar = str(motion.get("transition_grammar") or "")
        try:
            transition_dur = float(motion.get("transition_duration_sec") or 0.35)
        except (TypeError, ValueError):
            transition_dur = 0.35
        motion_tone = str(
            style.get("motion_tone") or motion.get("curve_personality") or "crisp_editorial"
        )
        total = len(scenes)
        for i, scene in enumerate(scenes):
            if not isinstance(scene, dict):
                continue
            title = str(scene.get("title") or f"场景{i + 1}").strip() or f"场景{i + 1}"
            narration = str(
                scene.get("narration") or scene.get("voiceover_script") or scene.get("text") or ""
            ).strip()
            desc = str(scene.get("description") or "").strip()
            blob = f"{title} {desc} {narration}"
            metaphor = str(scene.get("visual_metaphor") or "").strip()
            if not metaphor:
                if any(k in blob for k in ("数据", "增长", "占比", "指标", "趋势", "性能", "跑分")):
                    metaphor = "数据对比柱状图与趋势箭头"
                elif any(k in blob for k in ("对比", "优劣", "差异", "取舍", "vs", "VS")):
                    metaphor = "左右对照卡片与胜负标记"
                elif any(k in blob for k in ("流程", "步骤", "路径", "因果", "机制", "如何")):
                    metaphor = "分步流程节点与因果链"
                elif i == total - 1:
                    metaphor = "收束要点卡片与强调笔触"
                else:
                    metaphor = "手绘白板分步推演图解"
            if desc and not _PURE_ANIMATION_MARKER_RE.search(desc):
                safe_title = re.sub(r"[【】\r\n]+", " ", title)[:32].strip() or f"场景{i + 1}"
                if any(k in blob for k in ("数据", "增长", "占比", "指标", "趋势", "性能", "跑分")):
                    marker = f"【逻辑动画】bar_chart：{safe_title}"
                elif any(k in blob for k in ("流程", "步骤", "路径", "因果", "机制")):
                    marker = f"【逻辑动画】flow_chart：{safe_title}"
                elif any(k in blob for k in ("对比", "优劣", "差异", "取舍", "vs", "VS")):
                    marker = f"【逻辑动画】comparison：{safe_title}"
                else:
                    marker = f"【文字动画】text_fade_in：{safe_title}"
                desc = f"{desc} {marker}".strip()
            elif not desc:
                safe_title = re.sub(r"[【】\r\n]+", " ", title)[:32].strip() or f"场景{i + 1}"
                desc = f"{title} 【文字动画】text_fade_in：{safe_title}"
            camera_type = str(scene.get("camera_type") or scene.get("camera") or "").strip() or (
                _PURE_STORYBOARD_CAMERAS[i % len(_PURE_STORYBOARD_CAMERAS)]
            )
            composition = str(scene.get("composition") or "").strip() or (
                _PURE_STORYBOARD_COMPOSITIONS[i % len(_PURE_STORYBOARD_COMPOSITIONS)]
            )
            raw_bg = scene.get("background_intent")
            if isinstance(raw_bg, dict) and raw_bg:
                bg_intent: dict[str, Any] = {
                    "mode": str(raw_bg.get("mode") or bg_mode),
                    "pattern": str(raw_bg.get("pattern") or bg_pattern),
                    "color": str(raw_bg.get("color") or bg_color),
                }
                if raw_bg.get("texture") or bg_texture:
                    bg_intent["texture"] = str(raw_bg.get("texture") or bg_texture)
            else:
                bg_intent = {
                    "mode": bg_mode,
                    "pattern": bg_pattern,
                    "color": bg_color,
                    "texture": bg_texture,
                    "locked_by_style_bible": True,
                }
            raw_tr = scene.get("transition_intent")
            if isinstance(raw_tr, dict) and raw_tr:
                tr_intent = dict(raw_tr)
                tr_intent.setdefault("type", "fade_in" if i == 0 else transition_type)
                tr_intent.setdefault("duration_sec", transition_dur)
                if transition_grammar:
                    tr_intent.setdefault("grammar", transition_grammar)
            else:
                tr_intent = {
                    "type": "fade_in" if i == 0 else transition_type,
                    "duration_sec": transition_dur,
                    "grammar": transition_grammar,
                }
            scene["title"] = title
            scene["description"] = desc
            scene["visual_metaphor"] = metaphor
            scene["metaphor"] = metaphor
            scene["camera_type"] = camera_type
            scene["camera"] = camera_type
            scene["composition"] = composition
            scene["background_intent"] = bg_intent
            scene["transition_intent"] = tr_intent
            scene["animation_layers"] = ["bg_anim", "main_anim", "accent_anim"]
            scene["motion_tone"] = motion_tone
            scene["style_bible_locked"] = True
            if not scene.get("keywords"):
                scene["keywords"] = [title[:16], "纯动画"]
            if not isinstance(scene.get("visual_description"), dict) or not scene.get("visual_description"):
                scene["visual_description"] = {
                    "metaphor": metaphor,
                    "camera": camera_type,
                    "composition": composition,
                    "background": bg_intent,
                    "transition": tr_intent,
                }
        return scenes

    def _build_user_prompt(self, mode: str, script: str, audio_dur: float, base: str, anim_guide: str) -> str:
        if mode == "visual" and script:
            truncated = script  # 不截断：截断会让长文稿后段完全没进入分镜
            lines = [l.strip() for l in truncated.split('\n') if l.strip()]
            return base + (
                f"\n\n## 场景列表\n{truncated}\n\n## 要求\n"
                f"1. 总时长约 {audio_dur:.0f}s，{len(lines)} 个场景\n"
                f"2. 每个场景需包含: title, description, duration_sec, keywords\n"
                f"3. duration_sec 按重要性分配，总和接近 {audio_dur:.0f}s\n"
                f"4. 场景数量接近 {len(lines)}\n"
                f"5. 在 description 中用 【动画】 和 【转场】 标记\n"
                f"6. keywords 具体可搜索\n\n{anim_guide}"
            )
        elif script:
            truncated = script  # 不截断：截断会让长文稿后段完全没进入分镜
            return base + (
                f"\n\n## 完整文稿\n{truncated}\n\n## 要求\n"
                f"1. 总时长约 {audio_dur:.0f}s\n"
                f"2. 每个场景: title, description, duration_sec, keywords\n"
                f"3. 分析每个场景的逻辑关系，选择合适的动画类型标记\n"
                f"4. 场景总时长接近 {audio_dur:.0f}s\n"
                f"5. 文稿长则多场景，短则少场景\n\n{anim_guide}"
            )
        return base

    @staticmethod
    def _build_brief_context(brief: dict | None, plan: dict | None) -> str:
        """将用户审阅确认的简报/规划书序列化为 prompt 上下文（人在回路）。"""
        parts: list[str] = []
        if isinstance(brief, dict) and brief:
            lines = ["\n\n## 用户已确认的创作简报（必须严格遵循）"]
            simple_fields = [
                ("title", "标题"), ("overview", "概述"), ("target_audience", "目标受众"),
                ("core_message", "核心信息"), ("style_direction", "风格方向"),
                ("structure_suggestion", "结构建议"), ("duration_estimate", "预估时长"),
                ("production_plan", "制作方案"), ("reference_style", "参考风格"),
                ("bgm_requirement", "BGM需求"), ("era_background", "年代背景"),
            ]
            for key, label in simple_fields:
                val = brief.get(key)
                if val:
                    lines.append(f"- {label}: {val}")
            for key, label in (("key_elements", "关键元素"), ("special_requirements", "特殊要求")):
                val = brief.get(key)
                if isinstance(val, list) and val:
                    lines.append(f"- {label}: {'、'.join(str(v) for v in val)}")
            mat = brief.get("material_requirements")
            if isinstance(mat, dict):
                mat_parts = [f"{k}: {v}" for k, v in mat.items() if v and not isinstance(v, dict)]
                if mat_parts:
                    lines.append(f"- 素材需求: {'；'.join(mat_parts)}")
            anim = brief.get("animation_style")
            if isinstance(anim, dict):
                anim_parts = [f"{k}: {v}" for k, v in anim.items() if v and not isinstance(v, dict)]
                if anim_parts:
                    lines.append(f"- 动画风格: {'；'.join(anim_parts)}")
            ratio = brief.get("asset_ratio")
            if isinstance(ratio, dict) and (ratio.get("footage") or ratio.get("mg")
                                            or ratio.get("ai_generated")):
                line = f"- 素材/动画占比: 实拍 {ratio.get('footage', '')} · MG {ratio.get('mg', '')}"
                if ratio.get("ai_generated"):
                    line += f" · AI 生成 {ratio.get('ai_generated')}"
                lines.append(line)
            if len(lines) > 1:
                parts.append("\n".join(lines))
        if isinstance(plan, dict) and plan:
            markdown = plan.get("markdown_content") or plan.get("markdown") or ""
            if markdown:
                parts.append(f"\n\n## 用户已确认的制作规划书（分镜须与之保持一致）\n{str(markdown)}")
        if not parts:
            return ""
        return "".join(parts) + "\n\n请确保生成的分镜场景与上述已确认的简报、规划书在核心信息、风格方向、结构上保持一致，同时忠实反映用户提供的原始文稿内容。"

    async def _tool_executor(self, tool_name: str, tool_input: dict[str, Any]) -> dict[str, Any]:
        logger.debug("StructureAgent 工具回调: %s → %s", tool_name, json.dumps(tool_input, ensure_ascii=False)[:300])
        # 轮 90：名字命中技能注册表 → 优先走 SkillRegistry（技能与工具同池暴露）
        from clipwright.skill.registry import SkillRegistry as _SkillRegistry
        if _SkillRegistry.get(tool_name) is not None:
            _skill_result = await _SkillRegistry.run_skill(tool_name, tool_input)
            if isinstance(_skill_result, SkillExecResult):
                return _skill_result.model_dump(mode="json")
            return {"status": "success", "skill_name": tool_name,
                    "output": _skill_result if isinstance(_skill_result, dict) else {"result": _skill_result}}
        result: ToolExecResult = await ToolRegistry.call_with_input(tool_name, tool_input)
        return result.model_dump(mode="json")

    async def _tool_executor_for_llm(
        self, tool_name: str, tool_input: dict[str, Any]
    ) -> dict[str, Any]:
        return await self._tool_executor(tool_name, tool_input)

    @staticmethod
    def _scenes_from_parsed(parsed: Any) -> list[dict]:
        """从已解析 JSON 中提取场景列表。"""
        if isinstance(parsed, list):
            return parsed
        if isinstance(parsed, dict) and isinstance(parsed.get("scenes"), list):
            return parsed["scenes"]
        return []

    def _parse_scenes(self, content: str) -> list[dict]:
        content = (content or "").strip().lstrip('\ufeff').lstrip('\u200b')
        # 围栏剥离修复——原实现无条件丢弃首行与末行，当 LLM 输出
        # 「说明文字 + 围栏 JSON」或围栏未闭合时会把 JSON 截坏。
        if content.startswith("```"):
            lines = content.splitlines()
            if len(lines) >= 2 and lines[-1].strip().startswith("```"):
                content = "\n".join(lines[1:-1]).strip()
            else:
                content = "\n".join(lines[1:]).strip()
        if not content:
            return []
        try:
            parsed = json.loads(content)
            return self._scenes_from_parsed(parsed)
        except json.JSONDecodeError:
            pass
        # 放弃逐字符括号深度扫描。提示词强制场景 JSON 的字符串值内含
        # `【逻辑动画】mg_dynamic:{...}` 等标记，字符串内的括号会使深度计数
        # 永不归零/提前归零，解析必然失败并静默降级 fallback_scenes。
        # 改为文本定位 + json.JSONDecoder（JSON 语法自身正确处理字符串内括号）。
        decoder = json.JSONDecoder()
        # 稳定锚点：场景 JSON 一定有 "scenes"。只从该键所在对象的 '{' 起解，
        # 不再遍历正文里所有括号候选（避免把 [数组] / 文字里的括号都试一遍）。
        key = content.find('"scenes"')
        if key != -1:
            obj_start = content.rfind('{', 0, key)
            if obj_start != -1:
                try:
                    parsed, _ = decoder.raw_decode(content[obj_start:])
                    result = self._scenes_from_parsed(parsed)
                    if result:
                        return result
                except json.JSONDecodeError:
                    pass
        # 纯数组形式：只在正文第一个非空白字符就是 '[' 时按数组解。
        stripped = content.lstrip()
        if stripped.startswith('['):
            try:
                parsed, _ = decoder.raw_decode(stripped)
                result = self._scenes_from_parsed(parsed)
                if result:
                    return result
            except json.JSONDecodeError:
                pass
        # 说明文字 + JSON 数组（或对象）混排：从每个可能的起始括号尝试
        # raw_decode；JSONDecoder 自己会跳过字符串内括号，失败也只是一次本地解析。
        for idx, ch in enumerate(content):
            if ch not in "[{":
                continue
            try:
                parsed, _ = decoder.raw_decode(content[idx:])
            except json.JSONDecodeError:
                continue
            result = self._scenes_from_parsed(parsed)
            if result:
                return result
        return []

    def _parse_structured_result(self, result: dict, topic: str, tone: str) -> list[dict]:
        if isinstance(result, list):
            return result
        if isinstance(result, dict) and "scenes" in result:
            return result["scenes"]
        if "content" in result:
            return self._parse_scenes(result["content"])
        return []

    @staticmethod
    def _fallback_scenes(topic: str, tone: str, script_text: str = "") -> list[dict]:
        """无 LLM 或无工具时的占位场景列表。基于文稿内容生成场景。"""
        # If script_text is provided, try to split it into scenes
        if script_text and len(script_text) > 50:
            # Split by paragraphs or sentences
            paragraphs = [p.strip() for p in script_text.split('\n\n') if p.strip()]
            if len(paragraphs) >= 2:
                scenes = []
                total_duration = 300  # 5 minutes default
                duration_per_scene = total_duration // len(paragraphs)
                for i, para in enumerate(paragraphs[:6]):  # Max 6 scenes
                    # Extract first sentence as title
                    sentences = para.split('。')
                    title = sentences[0][:20] if sentences else f"场景{i+1}"
                    scenes.append({
                        "title": title,
                        "description": para[:100],
                        "keywords": [topic, f"场景{i+1}"],
                        "duration_sec": duration_per_scene,
                        "voiceover_script": para,
                        "visual_description": {}
                    })
                return scenes
        
        # Fallback to default scenes
        return [
            {"title": "破题", "description": f"以{tone}风格切入话题：{topic}", "keywords": [topic, "引入"], "duration_sec": 30, "voiceover_script": "", "visual_description": {}},
            {"title": "展开", "description": "核心论点展开", "keywords": ["分析", "论证"], "duration_sec": 120, "voiceover_script": "", "visual_description": {}},
            {"title": "深化", "description": "多角度深入分析", "keywords": ["深度", "视角"], "duration_sec": 90, "voiceover_script": "", "visual_description": {}},
            {"title": "收束", "description": "总结与观点输出", "keywords": ["总结", "观点"], "duration_sec": 60, "voiceover_script": "", "visual_description": {}},
        ]





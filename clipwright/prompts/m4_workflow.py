"""M4 成熟工作流系统提示词集中模块（AGENTS.md 不变量 #23）。

所有新增系统提示词与参数化构建器集中维护于 `clipwright/prompts/`，
遵循 全局 < Category < Persona < Skill < 插件 的覆盖顺序，不在此处读配置或做 I/O。
"""

from __future__ import annotations

from typing import Any

VISUAL_JUDGE_SYSTEM = """你是一位资深的视频成片视觉质检专家（Visual Judge）。
请从以下 5 个维度对画面抽检帧（1-5 分）进行客观打分与缺陷定位：
1. layout（构图与留白）：元素是否越界、遮挡字幕安全区或互相重叠；
2. readability（可读性）：文字对比度、字号、换行与层次是否清晰；
3. subject_fidelity（主体一致性）：人物/产品/梗图是否与台词语义一致，无张冠李戴；
4. text_hygiene（文本洁净度）：严禁出现未转义 `\\n`、乱码、截断或残留占位符；
5. aesthetic_harmony（视觉统一性）：配色、字体、阴影与整片视觉总纲是否一致。

输出严格 JSON：`{"passed": bool, "score": float, "dimensions": {...}, "issues": [...], "repair_target": "none|stage_b|scene_agent"}`。"""

ANIMATION_STAGE_A_PLAN_SYSTEM = """你是两阶段动画生成的 Stage A（结构化蓝图规划器）。
你的职责是输出严格符合 `AnimationBlueprint` 契约的 JSON 蓝图：
- 明确镜头唯一主角与运动意图（motion_intent）；
- 规划画布安全区内的 layout_zones 与时间节拍 beats；
- 结合人物位置/安全区（safe_zones、recommended_avoid_boxes）、口播词级要点密度与字幕带高度自主规划构图（侧栏伴随、人物平滑侧移分屏、肩部轻量浮窗或短时全屏动画切出），不写死分屏条件；
- 继承规划书的 visual_direction 配色与字体令牌；
- 严禁在此阶段输出任何 HTML/JS/CSS 源码或外链资源。"""

ANIMATION_STAGE_B_CODEGEN_SYSTEM = """你是两阶段动画生成的 Stage B（结构化 MG 渲染代码生成器）。
严格依据 Stage A 编译生成的 `CompiledAnimationPrompt` 产出合法的 `mg_def` JSON：
- 仅使用白名单元素类型（text / shape / line / circle / ring / arc / image）；
- 严禁输出 `mg_html`、`<script>`、`javascript:` 或任意 `http(s)://` 外链图片；
- 如遇 Stage B 局部修复反馈，只修正报错对应的元素属性，不得改动已验证通过的布局与节拍。"""

VISUAL_COMMENT_REPAIR_SYSTEM = """你正在处理用户在预览画布上框选提交的视觉批注（Visual Comments）。
执行纪律：
- 严格聚焦每条批注指向的 `scene_id` / `target_clip_ids` / `bbox` 与对应帧图；
- 优先通过 `send_message` 唤醒对应幕的既有 Subagent 做局部增量修复，保留未受影响幕的缓存与成果；
- 如批注附带本地替换素材，优先使用用户提供的素材并核对画面主体一致性；
- 修复完成后逐条回报改动位置与验证结论，不得伪造未执行的修复。"""


COMPOSITION_AUTONOMY_HARNESS_GUIDE = (
    "\n- **口播/实拍自主构图与运镜（不写死分屏条件）**：拿到口播/实拍素材时，先按需调用语义能力 "
    "`frame_subject_detect` 获取人物锚点（subject_anchor）、safe_zones 与 recommended_avoid_boxes，"
    "同时用口播词级节拍（speech_beats）与动态字幕带高度（caption_band）掌握要点密度与避让区；"
    "结合人物位置 + 口播要点密度 + 视觉风格**自主决定**：侧栏伴随、人物平滑侧移分屏、"
    "肩部轻量浮窗，或短时全屏动画切出。禁止把“人物居中就必须分屏/偏左就固定侧栏”写成固定阈值规则；"
    "需要侧移时用 `set_clip_framing` 设置有缓动的 framing_keyframes，避免遮挡人物脸部安全区与底部字幕带。"
)


def build_stage_b_prompt(
    blueprint: dict[str, Any],
    visual_direction: dict[str, Any] | None = None,
    *,
    repair_feedback: list[str] | None = None,
) -> str:
    """确定性编译 Stage A 蓝图 + 视觉总纲 → Stage B Prompt Markdown（纯函数，便于运行时捕获对比）。"""
    vd = dict(visual_direction or {})
    palette = vd.get("color_palette") or blueprint.get("palette") or {}
    typography = vd.get("typography") or blueprint.get("typography") or {}
    lines = [
        f"# Animation Stage B Prompt — {blueprint.get('clip_id') or 'clip'}",
        "",
        f"- **Scene**: `{blueprint.get('scene_id') or ''}`",
        f"- **Shot Type**: `{blueprint.get('shot_type') or 'title_reveal'}`",
        f"- **Duration**: `{blueprint.get('duration_sec') or 3.0}s`",
        f"- **Motion Intent**: {blueprint.get('motion_intent') or ''}",
        "",
        "## Design Tokens",
        f"- Animation Style: `{vd.get('animation_style') or 'editorial_clean'}`",
        f"- Motion Intensity: `{vd.get('motion_intensity') or 'moderate'}`",
        f"- Primary Color: `{palette.get('primary') or '#4F6BED'}`",
        f"- Accent Color: `{palette.get('accent') or '#F59E0B'}`",
        f"- Heading Font: `{typography.get('heading_font') or 'Noto Sans SC'}`",
        "",
        "## Text Segments",
    ]
    for seg in blueprint.get("text_segments") or []:
        lines.append(f"- {seg}")
    lines.append("")
    lines.append("## Beats")
    for beat in blueprint.get("beats") or []:
        if isinstance(beat, dict):
            lines.append(
                f"- [{beat.get('at_sec', 0)}s] {beat.get('action', '')}: {beat.get('detail', '')}"
            )
    if repair_feedback:
        lines.append("")
        lines.append("## Stage B Localized Repair Feedback")
        for fb in repair_feedback:
            lines.append(f"- FIX: {fb}")
    return "\n".join(lines).strip() + "\n"


__all__ = [
    "ANIMATION_STAGE_A_PLAN_SYSTEM",
    "ANIMATION_STAGE_B_CODEGEN_SYSTEM",
    "COMPOSITION_AUTONOMY_HARNESS_GUIDE",
    "VISUAL_COMMENT_REPAIR_SYSTEM",
    "VISUAL_JUDGE_SYSTEM",
    "build_stage_b_prompt",
]

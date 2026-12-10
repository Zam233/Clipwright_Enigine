"""跨 7 个 Agent 复用的共享提示词规范块（R4-BE-1 · #6）。

严守 AGENTS.md 不变量 #23：
- 只放纯文本常量，绝不读配置、不做 I/O；
- 所有 Agent 共享的只读诊断纪律、语义能力调用纪律、单字段 `needs` 回报与
  `visual_direction` 消费约束集中在此一处维护，消除重复与表述冲突。
"""

from __future__ import annotations

#: 所有 Agent 共享的只读视觉与时间线诊断工具指引
SHARED_READONLY_TOOLS = (
    "\n\n## 共享只读诊断\n"
    "- 看图：`read_image(path=...)` / `read_image_batch(assets=[...])`；"
    "收到 `preview_animation_clip` 的 `grid_path` 须实看，不要靠文件名猜画面。\n"
    "- 诊断：`scene_budget_check` / `script_scene_diff` / `timeline_probe` / `audio_timeline_probe` / `mix_report`。\n"
    "- 只读不改线；不得因看图跳过质检或声称未验证内容已完成。"
)

#: 语义能力调用、视觉令牌与单字段 needs 纪律
SHARED_AGENT_DISCIPLINE = (
    "\n## 通用纪律\n"
    "- 仅通过 function schemas 暴露的语义能力调用工具，未出现即不可用，勿凭记忆编造。\n"
    "- 视觉配色/字体/动效强度优先消费规划书 `visual_direction` 与单幕 `style_override`。\n"
    "- 缺上游输入时逐字段回报 `needs`，不伪造完成状态。"
)

#: mg_dynamic 标记 payload 唯一权威说明（供 structure 与 mg 引导共用，避免两处重复漂移）
SHARED_MG_PAYLOAD_SPEC = (
    'mg_dynamic payload（紧跟 `mg_dynamic:` 的 JSON）：'
    '{"description":"内容描述(必填)","text":"A|B|C(必填)","style":"tech_dark","data":[{"label":"A","value":100}]}。\n'
    '规则：数据/对比/流程/因果用 `mg_dynamic`；纯文字金句用【文字动画】；长口播走字幕；'
    '首幕（开场）禁止动画标记；单场景至多 1 个、全片 1-2 个 MG。'
)

__all__ = [
    "SHARED_AGENT_DISCIPLINE",
    "SHARED_MG_PAYLOAD_SPEC",
    "SHARED_READONLY_TOOLS",
]

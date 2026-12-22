"""声明式 CreativeSkill 只读查询工具（渐进式披露，遵守不变量 #11/#12）。

设计原则：
- 工具自声明 ``capability``、``permission_tier="read"``、``dry_run_capable=True``，
  绝不写入 ``capability_matrix.TIER_MAP``；
- ``list_creative_skills`` 返回轻量目录（id/name/summary/trigger_when/scope）；
- ``read_creative_skill`` 按需读取完整 ``SKILL.md`` 正文与 ``references/``，避免把大段方法论
  一次性塞进主 Agent 系统提示词撑爆上下文窗口。
"""

from __future__ import annotations

from clipwright.schema.tool import ToolExecResult, ToolStatus
from clipwright.services.creative_skill_store import get_creative_skill_store
from clipwright.tool.base import BaseTool


class ListCreativeSkillsTool(BaseTool):
    """列出全部可用声明式创作技能（CreativeSkill）的轻量目录摘要。"""

    name = "list_creative_skills"
    capability = "creative_skill_list"
    capability_priority = 50
    permission_tier = "read"
    dry_run_capable = True
    agent_callable = True
    dependencies: list[str] = []
    description = (
        "列出可用的声明式创作技能（CreativeSkill）目录：id、名称、适用阶段（scope）、"
        "触发时机（trigger_when）与一句话摘要。只读，可按 scope 或关键词 q 过滤。"
    )

    async def execute(self, scope: str = "", q: str = "") -> ToolExecResult:
        store = get_creative_skill_store()
        items = store.list_skills(scope=scope or None, q=q or None)
        return ToolExecResult(
            status=ToolStatus.SUCCESS,
            output={
                "total": len(items),
                "skills": [item.model_dump(mode="json") for item in items],
            },
        )


class ReadCreativeSkillTool(BaseTool):
    """按 skill_id 读取指定 CreativeSkill 的完整 SKILL.md 方法论正文与拉片范例。"""

    name = "read_creative_skill"
    capability = "creative_skill_read"
    capability_priority = 50
    permission_tier = "read"
    dry_run_capable = True
    agent_callable = True
    dependencies: list[str] = []
    description = (
        "按 skill_id 读取声明式创作技能（SKILL.md）的完整导演/剪辑/动画方法论正文、"
        "反模式禁区与拉片范例（渐进式披露，按需读取）。"
    )

    async def execute(self, skill_id: str = "") -> ToolExecResult:
        sid = str(skill_id or "").strip().lower()
        if not sid:
            return ToolExecResult(
                status=ToolStatus.ERROR,
                error="skill_id 不能为空",
                output={"found": False},
            )
        store = get_creative_skill_store()
        skill = store.get_skill(sid)
        if skill is None:
            return ToolExecResult(
                status=ToolStatus.SUCCESS,
                output={"found": False, "skill_id": sid, "reason": "未找到该 CreativeSkill"},
            )
        return ToolExecResult(
            status=ToolStatus.SUCCESS,
            output={
                "found": True,
                "skill": skill.model_dump(mode="json"),
            },
        )


__all__ = ["ListCreativeSkillsTool", "ReadCreativeSkillTool"]

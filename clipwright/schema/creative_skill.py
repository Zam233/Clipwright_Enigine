"""声明式创作技能（CreativeSkill）Schema。

采用标准 ``skills/<skill_id>/SKILL.md``（YAML Frontmatter + Markdown 方法论正文）
与可选 ``references/`` 范例目录的文件夹标准，供视频类型与 Persona 挂载、主/子 Agent
按需渐进式披露读取（``list_creative_skills`` / ``read_creative_skill``）。
"""

from __future__ import annotations

import re
from typing import Literal

from pydantic import BaseModel, Field, field_validator

SKILL_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{1,63}$")

SkillScope = Literal[
    "master",
    "structure",
    "material",
    "edit",
    "animation",
    "audio",
    "subtitle",
    "quality",
]
SkillSource = Literal["builtin", "plugin", "user_forged"]


def _validate_skill_id(value: str) -> str:
    cleaned = (value or "").strip().lower()
    if not SKILL_ID_RE.match(cleaned):
        raise ValueError(
            "skill id 必须匹配 ^[a-z0-9][a-z0-9_-]{1,63}$"
        )
    return cleaned


class CreativeSkillSummary(BaseModel):
    """用于列表展示与主 Agent 渐进式披露目录的轻量 Skill 摘要。"""

    id: str
    name: str
    summary: str = ""
    tags: list[str] = Field(default_factory=list)
    scope: list[SkillScope] = Field(default_factory=lambda: ["master"])
    trigger_when: str = ""
    required_capabilities: list[str] = Field(default_factory=list)
    source: SkillSource = "builtin"
    plugin_id: str = Field(default="", description="若由插件贡献，记录所属插件 ID")


class CreativeSkill(CreativeSkillSummary):
    """完整声明式 CreativeSkill 定义（含完整 SKILL.md 方法论正文与参考附件）。"""

    playbook_md: str = ""
    anti_patterns: list[str] = Field(default_factory=list)
    examples: list[str] = Field(default_factory=list)
    references: dict[str, str] = Field(
        default_factory=dict,
        description="references/ 目录下可读文本参考资料（文件名 -> 内容）",
    )

    @field_validator("id")
    @classmethod
    def _check_id(cls, v: str) -> str:
        return _validate_skill_id(v)

    def to_summary(self) -> CreativeSkillSummary:
        return CreativeSkillSummary(
            id=self.id,
            name=self.name,
            summary=self.summary,
            tags=list(self.tags),
            scope=list(self.scope),
            trigger_when=self.trigger_when,
            required_capabilities=list(self.required_capabilities),
            source=self.source,
            plugin_id=self.plugin_id,
        )


class CreativeSkillCreateRequest(BaseModel):
    """创建自定义 CreativeSkill 的入参（用户新建或 ChatForge 提炼）。"""

    id: str
    name: str
    summary: str = ""
    tags: list[str] = Field(default_factory=list)
    scope: list[SkillScope] = Field(default_factory=lambda: ["master"])
    trigger_when: str = ""
    required_capabilities: list[str] = Field(default_factory=list)
    playbook_md: str = ""
    anti_patterns: list[str] = Field(default_factory=list)
    examples: list[str] = Field(default_factory=list)
    references: dict[str, str] = Field(default_factory=dict)

    @field_validator("id")
    @classmethod
    def _check_id(cls, v: str) -> str:
        return _validate_skill_id(v)

    @field_validator("name")
    @classmethod
    def _check_name(cls, v: str) -> str:
        cleaned = (v or "").strip()
        if not cleaned:
            raise ValueError("skill name 不能为空")
        return cleaned


class CreativeSkillUpdateRequest(BaseModel):
    """更新用户自定义 CreativeSkill 的入参。"""

    name: str | None = None
    summary: str | None = None
    tags: list[str] | None = None
    scope: list[SkillScope] | None = None
    trigger_when: str | None = None
    required_capabilities: list[str] | None = None
    playbook_md: str | None = None
    anti_patterns: list[str] | None = None
    examples: list[str] | None = None
    references: dict[str, str] | None = None

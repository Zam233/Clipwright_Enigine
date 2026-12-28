"""Engine prompt-skill registry; type packs are plugin contributions."""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class PromptSkill:
    id: str
    when: tuple[str, ...]
    body: str
    kind: str = "builtin"  # builtin|plugin
    priority: int = 0


SKILLS: dict[str, PromptSkill] = {}
_PLUGIN_SKILLS: dict[str, PromptSkill] = {}


def register_prompt_skill(skill: PromptSkill) -> None:
    """Plugin-facing registration; builtins remain protected by id."""
    if skill.id in SKILLS and SKILLS[skill.id].kind == "builtin":
        raise ValueError(f"prompt skill {skill.id} 已存在（内置不可覆盖）")
    SKILLS[skill.id] = skill


BUILTIN_SKILLS: dict[str, PromptSkill] = {
    "core-layout": PromptSkill(
        "core-layout", ("*",),
        "坐标：text/shape/image 左上角，line 中心，bg 忽略；bbox=[x,y,x+w,y+h]；elements 顺序=层级。",
    ),
    "text-box": PromptSkill(
        "text-box",
        ("text", "title", "quote", "title_reveal", "kinetic-type", "lower-thirds", "news", "tweet", "logo-reveal"),
        "text：不写 width 单行；写 width 才换行；text_align 仅在 width 下生效；text.height 可选；文字无 border 默认。",
    ),
    "text-arrow": PromptSkill(
        "text-arrow", ("flow", "process"),
        "流程箭头优先文本 →；用 line 必须另加箭头头；n 个节点需要 n-1 个箭头；不得用无头 line。",
    ),
    "multi-line": PromptSkill(
        "multi-line",
        ("quote", "title", "text", "title_reveal", "kinetic-type", "lower-thirds", "news", "tweet", "logo-reveal"),
        "多行：每行独立 text，同 x 不同 y；y[i+1]=y[i]+font_size*line_height+24；禁止共用 y/bbox。",
    ),
    "card-labels": PromptSkill(
        "card-labels", ("comparison", "flow", "data", "data_impact", "charts", "stat"),
        "卡片标签：框不宽于卡片；同宽必须 text_align=center；否则 x=card.x+(card.width-text.width)/2；禁止贴左。",
    ),
    "duplicate-text": PromptSkill(
        "duplicate-text", ("*",),
        "同一画面同一句/关键词只能出现一个 text；重复必须删或拆成不重叠两行。",
    ),
    "image": PromptSkill(
        "image", ("image", "asset", "asset-fusion", "webpage"),
        "image：src+x/y/w/h；object-fit=contain；src 仅 data:image 或媒体白名单；不写 alt/object_fit。",
    ),
    "unsupported": PromptSkill(
        "unsupported", ("*",),
        "不支持 z_index/object_fit/alt/gradient_angle/stroke_dasharray；替代：顺序/contain/background 渐变/实线。",
    ),
}
SKILLS.update(BUILTIN_SKILLS)

_TAG_ALIASES: dict[str, tuple[str, ...]] = {
    "title_reveal": ("title", "text"),
    "data_impact": ("data",),
    "kinetic-type": ("text",),
    "kinetic_type": ("text",),
    "lower-thirds": ("text",),
    "lower_thirds": ("text",),
    "news": ("text",),
    "tweet": ("text",),
    "logo-reveal": ("text",),
    "logo_reveal": ("text",),
    "charts": ("data",),
    "chart": ("data",),
    "stat": ("data",),
    "stats": ("data",),
    "asset-fusion": ("image", "asset"),
    "asset_fusion": ("image", "asset"),
    "webpage": ("image", "asset"),
}


def _normalize_tags(
    category: str = "", shot_type: str = "", needs: set[str] | None = None,
) -> tuple[set[str], set[str]]:
    """Normalize category/shot_type/needs into canonical matching tags and raw skill-id tokens."""
    known_ids = {sid.lower() for sid in SKILLS}
    raw_tokens: set[str] = set()
    tags: set[str] = {"*"}
    for raw in (category, shot_type, *(needs or set())):
        tok = str(raw or "").strip().lower()
        if not tok:
            continue
        raw_tokens.add(tok)
        tags.add(tok)
        if tok in _TAG_ALIASES:
            tags.update(_TAG_ALIASES[tok])
        if tok not in known_ids:
            for part in tok.replace("-", "_").split("_"):
                part = part.strip()
                if part:
                    tags.add(part)
                    if part in _TAG_ALIASES:
                        tags.update(_TAG_ALIASES[part])
    return tags, raw_tokens


def load_plugin_prompt_skills(agent_names: tuple[str, ...] = ("animation", "animation_mg", "mg")) -> int:
    """Wrap plugin prompt entries into PromptSkill. Engine owns selection; plugin owns body."""
    try:
        from clipwright.plugins.prompt_registry import PluginPromptRegistry
    except Exception:
        return 0
    loaded = 0
    for agent_name in agent_names:
        for idx, entry in enumerate(PluginPromptRegistry.get_entries_for_agent(agent_name)):
            sid = f"plugin:{entry.plugin_id}:{agent_name}:{idx}"
            if sid in SKILLS:
                continue
            register_prompt_skill(PromptSkill(
                sid, ("*",), f"{entry.description}\n{entry.prompt}"[:4000],
                kind="plugin", priority=int(entry.priority),
            ))
            loaded += 1
    return loaded


def select_skills(*, category: str = "", shot_type: str = "", needs: set[str] | None = None) -> list[PromptSkill]:
    load_plugin_prompt_skills()
    tags, raw_tokens = _normalize_tags(category=category, shot_type=shot_type, needs=needs)
    out = [
        s for s in SKILLS.values()
        if s.id.lower() in raw_tokens or any(str(t).strip().lower() in tags for t in s.when)
    ]
    return sorted(out, key=lambda s: (-s.priority, s.id))


def compose_skills(*, category: str = "", shot_type: str = "", needs: set[str] | None = None) -> str:
    return "\n".join(f"## {s.id}\n{s.body}" for s in select_skills(category=category, shot_type=shot_type, needs=needs))

"""声明式 CreativeSkill 仓库（三层查找：用户自建 > 插件贡献 > 引擎内置）。

磁盘布局：
- 引擎内置：``clipwright/creative_skills/<skill_id>/SKILL.md``
- 用户自建：``<repo>/user_skills/<skill_id>/SKILL.md``（可选 ``references/``）
- 插件贡献：进程内可由插件注册 ``register_plugin_skill(...)``（优先级介于用户与内置之间）
"""

from __future__ import annotations

import shutil
from pathlib import Path
from typing import Any, Iterable, Optional

import yaml

from clipwright.config import logger
from clipwright.paths import anchor
from clipwright.schema.creative_skill import (
    CreativeSkill,
    CreativeSkillCreateRequest,
    CreativeSkillSummary,
    CreativeSkillUpdateRequest,
    SkillSource,
)

_BUILTIN_SKILLS_DIR = Path(__file__).resolve().parent.parent / "creative_skills"
_DEFAULT_USER_SKILLS_DIR = anchor("user_skills")


def _parse_skill_md(text: str) -> tuple[dict[str, Any], str]:
    """解析标准 ``--- YAML Frontmatter ---\\nMarkdown 正文`` 格式。"""
    raw = text or ""
    if raw.startswith("\ufeff"):
        raw = raw[1:]
    if raw.startswith("---"):
        parts = raw.split("---", 2)
        if len(parts) >= 3:
            fm_raw = parts[1].strip()
            body = parts[2].lstrip("\r\n")
            meta = yaml.safe_load(fm_raw) if fm_raw else {}
            if not isinstance(meta, dict):
                meta = {}
            return meta, body
    return {}, raw


def _dump_skill_md(skill: CreativeSkill) -> str:
    """将 CreativeSkill 序列化为标准 ``SKILL.md``（YAML Frontmatter + Markdown 正文）。"""
    frontmatter = {
        "id": skill.id,
        "name": skill.name,
        "summary": skill.summary,
        "tags": list(skill.tags),
        "scope": list(skill.scope),
        "trigger_when": skill.trigger_when,
        "required_capabilities": list(skill.required_capabilities),
        "anti_patterns": list(skill.anti_patterns),
        "examples": list(skill.examples),
    }
    fm_yaml = yaml.safe_dump(
        frontmatter,
        allow_unicode=True,
        sort_keys=False,
        default_flow_style=False,
    ).strip()
    body = (skill.playbook_md or "").strip()
    return f"---\n{fm_yaml}\n---\n\n{body}\n"


def _load_skill_dir(skill_dir: Path, source: SkillSource) -> Optional[CreativeSkill]:
    skill_md = skill_dir / "SKILL.md"
    if not skill_md.is_file():
        return None
    try:
        meta, body = _parse_skill_md(skill_md.read_text(encoding="utf-8"))
        # 可选 meta.yaml 补足
        meta_yaml = skill_dir / "meta.yaml"
        if meta_yaml.is_file():
            extra_meta = yaml.safe_load(meta_yaml.read_text(encoding="utf-8")) or {}
            if isinstance(extra_meta, dict):
                meta = {**extra_meta, **meta}

        references: dict[str, str] = {}
        ref_dir = skill_dir / "references"
        if ref_dir.is_dir():
            for p in sorted(ref_dir.iterdir()):
                if p.is_file() and p.suffix.lower() in (".md", ".txt", ".yaml", ".yml", ".json"):
                    try:
                        references[p.name] = p.read_text(encoding="utf-8")
                    except OSError:
                        pass

        skill_id = str(meta.get("id") or skill_dir.name).strip().lower()
        name = str(meta.get("name") or skill_id).strip()
        scope_raw = meta.get("scope") or ["master"]
        if isinstance(scope_raw, str):
            scope_raw = [scope_raw]

        return CreativeSkill(
            id=skill_id,
            name=name,
            summary=str(meta.get("summary") or "").strip(),
            tags=[str(t).strip() for t in (meta.get("tags") or []) if str(t).strip()],
            scope=list(scope_raw),
            trigger_when=str(meta.get("trigger_when") or "").strip(),
            required_capabilities=[
                str(c).strip() for c in (meta.get("required_capabilities") or []) if str(c).strip()
            ],
            playbook_md=body.strip(),
            anti_patterns=[str(a).strip() for a in (meta.get("anti_patterns") or []) if str(a).strip()],
            examples=[str(e).strip() for e in (meta.get("examples") or []) if str(e).strip()],
            references=references,
            source=source,
            plugin_id=str(meta.get("plugin_id") or "").strip(),
        )
    except Exception as exc:
        logger.warning("加载 CreativeSkill 失败 (%s): %s", skill_dir, exc)
        return None


class CreativeSkillStore:
    """声明式 CreativeSkill 管理器（支持三层优先级与 CRUD）。"""

    def __init__(
        self,
        builtin_dir: Path | None = None,
        user_dir: Path | None = None,
    ) -> None:
        self._builtin_dir = Path(builtin_dir) if builtin_dir else _BUILTIN_SKILLS_DIR
        self._user_dir = Path(user_dir) if user_dir else _DEFAULT_USER_SKILLS_DIR
        self._plugin_skills: dict[str, CreativeSkill] = {}

    @property
    def user_dir(self) -> Path:
        return self._user_dir

    def register_plugin_skill(self, skill: CreativeSkill, plugin_id: str = "") -> None:
        resolved_pid = str(plugin_id or skill.plugin_id or "").strip()
        self._plugin_skills[skill.id] = skill.model_copy(
            update={"source": "plugin", "plugin_id": resolved_pid},
        )

    def unregister_plugin_skill(self, skill_id: str) -> None:
        self._plugin_skills.pop(skill_id, None)

    def _scan_dir(self, directory: Path, source: SkillSource) -> dict[str, CreativeSkill]:
        out: dict[str, CreativeSkill] = {}
        if not directory.is_dir():
            return out
        for child in sorted(directory.iterdir()):
            if child.is_dir():
                loaded = _load_skill_dir(child, source)
                if loaded is not None:
                    out[loaded.id] = loaded
        return out

    def _load_all_map(self) -> dict[str, CreativeSkill]:
        # 优先级：用户自建 > 插件贡献 > 引擎内置
        merged: dict[str, CreativeSkill] = {}
        merged.update(self._scan_dir(self._builtin_dir, "builtin"))
        merged.update(self._plugin_skills)
        merged.update(self._scan_dir(self._user_dir, "user_forged"))
        return merged

    def list_skills(
        self,
        *,
        scope: str | None = None,
        q: str | None = None,
    ) -> list[CreativeSkillSummary]:
        items = list(self._load_all_map().values())
        scope_clean = (scope or "").strip().lower()
        q_clean = (q or "").strip().lower()

        filtered: list[CreativeSkillSummary] = []
        for s in items:
            if scope_clean and scope_clean not in [sc.lower() for sc in s.scope]:
                continue
            if q_clean:
                haystack = " ".join(
                    [s.id, s.name, s.summary, s.trigger_when, " ".join(s.tags)]
                ).lower()
                if q_clean not in haystack:
                    continue
            filtered.append(s.to_summary())

        # 用户自建在前，其次内置按 id 稳定排序
        source_rank = {"user_forged": 0, "plugin": 1, "builtin": 2}
        filtered.sort(key=lambda x: (source_rank.get(x.source, 9), x.id))
        return filtered

    def get_skill(self, skill_id: str) -> Optional[CreativeSkill]:
        sid = (skill_id or "").strip().lower()
        if not sid:
            return None
        return self._load_all_map().get(sid)

    def exists(self, skill_id: str) -> bool:
        return self.get_skill(skill_id) is not None

    def is_builtin(self, skill_id: str) -> bool:
        sid = (skill_id or "").strip().lower()
        return (self._builtin_dir / sid / "SKILL.md").is_file()

    def _write_user_skill(self, skill: CreativeSkill) -> CreativeSkill:
        target_dir = self._user_dir / skill.id
        target_dir.mkdir(parents=True, exist_ok=True)
        (target_dir / "SKILL.md").write_text(_dump_skill_md(skill), encoding="utf-8")

        ref_dir = target_dir / "references"
        if skill.references:
            ref_dir.mkdir(parents=True, exist_ok=True)
            for fname, content in skill.references.items():
                safe_name = Path(fname).name
                if safe_name:
                    (ref_dir / safe_name).write_text(str(content), encoding="utf-8")
        return skill

    def create_skill(self, req: CreativeSkillCreateRequest) -> CreativeSkill:
        if self.is_builtin(req.id):
            raise PermissionError(f"内置 Skill「{req.id}」只读，请使用新的 id 创建自定义 Skill")
        if (self._user_dir / req.id / "SKILL.md").is_file():
            raise FileExistsError(f"Skill「{req.id}」已存在")

        skill = CreativeSkill(
            id=req.id,
            name=req.name,
            summary=req.summary,
            tags=list(req.tags),
            scope=list(req.scope),
            trigger_when=req.trigger_when,
            required_capabilities=list(req.required_capabilities),
            playbook_md=req.playbook_md,
            anti_patterns=list(req.anti_patterns),
            examples=list(req.examples),
            references=dict(req.references),
            source="user_forged",
        )
        return self._write_user_skill(skill)

    def update_skill(self, skill_id: str, req: CreativeSkillUpdateRequest) -> CreativeSkill:
        sid = (skill_id or "").strip().lower()
        existing = self.get_skill(sid)
        if existing is None:
            raise KeyError(f"Skill「{sid}」不存在")
        if existing.source != "user_forged":
            raise PermissionError(f"内置或插件 Skill「{sid}」为只读，请另存为新 id 后编辑")

        patch = req.model_dump(exclude_none=True)
        updated = existing.model_copy(update=patch)
        return self._write_user_skill(updated)

    def delete_skill(self, skill_id: str) -> None:
        sid = (skill_id or "").strip().lower()
        existing = self.get_skill(sid)
        if existing is None:
            raise KeyError(f"Skill「{sid}」不存在")
        if existing.source != "user_forged":
            raise PermissionError(f"内置或插件 Skill「{sid}」不可删除")
        target_dir = self._user_dir / sid
        if target_dir.is_dir():
            shutil.rmtree(target_dir)

    def ensure_forged_skills(
        self,
        forged_list: Iterable[CreativeSkillCreateRequest | dict[str, Any]],
    ) -> list[CreativeSkill]:
        """原子确保一批 ChatForge 产出的新 Skill 落盘（已存在同名用户 Skill 则更新）。"""
        saved: list[CreativeSkill] = []
        for item in forged_list or []:
            req = (
                item
                if isinstance(item, CreativeSkillCreateRequest)
                else CreativeSkillCreateRequest.model_validate(item)
            )
            if self.is_builtin(req.id):
                # 避免覆盖内置 Skill：自动追加 _custom 后缀
                req = req.model_copy(update={"id": f"{req.id}_custom"[:64]})
            skill = CreativeSkill(
                id=req.id,
                name=req.name,
                summary=req.summary,
                tags=list(req.tags),
                scope=list(req.scope),
                trigger_when=req.trigger_when,
                required_capabilities=list(req.required_capabilities),
                playbook_md=req.playbook_md,
                anti_patterns=list(req.anti_patterns),
                examples=list(req.examples),
                references=dict(req.references),
                source="user_forged",
            )
            saved.append(self._write_user_skill(skill))
        return saved


_GLOBAL_SKILL_STORE = CreativeSkillStore()


def get_creative_skill_store() -> CreativeSkillStore:
    return _GLOBAL_SKILL_STORE

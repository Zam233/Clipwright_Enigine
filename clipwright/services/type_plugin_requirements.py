"""视频类型插件依赖清单（``user_types/<type_id>.plugins.json``）解析、落盘与运行时校验。

职责：
1. 创建/更新/Fork 视频类型时，自动检查该类型绑定的语义能力（Tool）、声明式/可执行 Skill 与素材源；
   凡是由第三方插件注册的能力或技能，统一汇总到 ``<type_id>.plugins.json``，明确声明使用该类型必须
   安装并启用对应插件（``install_required: true, enable_required: true``）。
2. 提供 ``check_type_plugin_requirements``：在切换类型、启动创作会话或前端展示类型卡片/详情时，
   对照实时 ``PluginLoader`` 校验所有必需插件是否已安装且已启用，区分 ``satisfied / disabled / missing``。
"""

from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal, Optional

from pydantic import BaseModel, Field

from clipwright.config import logger
from clipwright.paths import anchor
from clipwright.schema.creative_bundle import CreativeBundle

_DEFAULT_USER_TYPES_DIR = anchor("user_types")


RequirementKind = Literal[
    "capability",
    "tool",
    "creative_skill",
    "skill",
    "skill_capability",
    "material_source",
]


class PluginRequirementReason(BaseModel):
    """触发该插件依赖的具体绑定项。"""

    kind: RequirementKind
    id: str
    provider_name: str = ""
    binding: str = ""


class RequiredPluginEntry(BaseModel):
    """单个必需插件声明（落盘进 ``<type_id>.plugins.json``）。"""

    plugin_id: str
    plugin_name: str = ""
    min_version: str = ""
    install_required: bool = True
    enable_required: bool = True
    reasons: list[PluginRequirementReason] = Field(default_factory=list)


class TypePluginRequirementsManifest(BaseModel):
    """视频类型的独立插件依赖 JSON 清单。"""

    schema_version: int = 1
    type_id: str = ""
    type_name: str = ""
    updated_at: str = ""
    required_plugins: list[RequiredPluginEntry] = Field(default_factory=list)


class PluginRequirementStatus(BaseModel):
    """结合实时 PluginLoader 状态后的单项插件就绪度。"""

    plugin_id: str
    plugin_name: str = ""
    min_version: str = ""
    install_required: bool = True
    enable_required: bool = True
    status: Literal["satisfied", "disabled", "missing"] = "satisfied"
    installed: bool = True
    enabled: bool = True
    action: Literal["none", "enable", "install"] = "none"
    reasons: list[PluginRequirementReason] = Field(default_factory=list)


class TypePluginCheckResult(BaseModel):
    """类型使用前的插件安装/启用检查结果。"""

    ok: bool = True
    type_id: str
    manifest_file: str = ""
    required_plugins: list[PluginRequirementStatus] = Field(default_factory=list)
    missing_plugins: list[str] = Field(default_factory=list)
    disabled_plugins: list[str] = Field(default_factory=list)
    message: str = ""


# ──────────────────────────────────────────────────────────────────────────────
# 归属查询辅助
# ──────────────────────────────────────────────────────────────────────────────


def _get_active_loader(loader: Any = None) -> Any:
    if loader is not None:
        return loader
    try:
        from clipwright.api import plugin as plugin_api

        return getattr(plugin_api, "_loader", None)
    except Exception:
        return None


def _plugin_meta_map(loader: Any = None) -> dict[str, tuple[str, str]]:
    """返回 ``plugin_id -> (display_name, version)`` 映射。"""
    active = _get_active_loader(loader)
    out: dict[str, tuple[str, str]] = {}
    if active is None:
        return out
    try:
        for meta in active.list_loaded() or []:
            manifest = getattr(meta, "manifest", None)
            if manifest is not None:
                pid = str(getattr(manifest, "id", "") or "").strip()
                if pid:
                    out[pid] = (
                        str(getattr(manifest, "name", "") or pid),
                        str(getattr(manifest, "version", "") or ""),
                    )
    except Exception:
        pass
    return out


def _clean_owner(owner: str) -> str:
    val = str(owner or "").strip()
    if not val:
        return ""
    try:
        from clipwright.plugins.contribution import BUILTIN_OWNER

        if val == BUILTIN_OWNER:
            return ""
    except Exception:
        if val in ("builtin", "__builtin__"):
            return ""
    return val


def _tool_owner(tool: Any) -> str:
    direct = _clean_owner(getattr(tool, "_plugin_id", ""))
    if direct:
        return direct
    try:
        from clipwright.plugins.contribution import ContributionKind, ContributionRegistry

        return _clean_owner(ContributionRegistry.owner_of(ContributionKind.TOOL, getattr(tool, "name", "")))
    except Exception:
        return ""


def _resolve_capability_plugins(cap_or_tool: str) -> list[tuple[str, str, RequirementKind]]:
    """解析语义能力名（或工具名）是否由插件注册。

    规则：
    - 若匹配到具体插件注册的 ``tool.name``，直接归属该插件（kind=``tool``）；
    - 若匹配到 ``tool.capability == cap_or_tool``：
      - 若存在内置提供者（无插件归属），不强制要求第三方插件；
      - 若全部提供者均来自插件，则取最高优先级插件提供者作为必需插件（kind=``capability``）。
    """
    from clipwright.tool import ToolRegistry

    target = str(cap_or_tool or "").strip()
    if not target:
        return []

    tools_map = getattr(ToolRegistry, "_tools", {}) or {}
    # 1. 精确按 tool.name 命中插件工具
    direct_tool = tools_map.get(target)
    if direct_tool is not None and str(getattr(direct_tool, "capability", "") or "").strip() != target:
        owner = _tool_owner(direct_tool)
        if owner:
            return [(owner, str(getattr(direct_tool, "name", target)), "tool")]

    # 2. 按语义能力名匹配全部注册工具
    has_builtin = False
    plugin_candidates: list[tuple[int, str, str]] = []
    for tool in tools_map.values():
        t_cap = str(getattr(tool, "capability", "") or "").strip()
        t_name = str(getattr(tool, "name", "") or "").strip()
        if t_cap != target and t_name != target:
            continue
        owner = _tool_owner(tool)
        if not owner:
            has_builtin = True
        else:
            prio = int(getattr(tool, "capability_priority", 0) or 0)
            plugin_candidates.append((prio, owner, t_name))

    if has_builtin or not plugin_candidates:
        return []

    # 同能力若仅单个插件提供，直接返回；若多个插件提供同能力，仅取最高优先级活跃实现
    max_prio = max(p for p, _, _ in plugin_candidates)
    winners: list[tuple[str, str, RequirementKind]] = []
    seen: set[tuple[str, str]] = set()
    for prio, owner, t_name in sorted(plugin_candidates, key=lambda x: (-x[0], x[1], x[2])):
        if prio < max_prio:
            continue
        key = (owner, t_name)
        if key not in seen:
            seen.add(key)
            winners.append((owner, t_name, "capability"))
    return winners


def _resolve_skill_plugins(skill_id: str) -> list[tuple[str, PluginRequirementReason]]:
    """解析绑定的 Skill（声明式 CreativeSkill 或可执行 SkillRegistry）关联的插件依赖。"""
    from clipwright.services.creative_skill_store import get_creative_skill_store
    from clipwright.skill import SkillRegistry

    sid = str(skill_id or "").strip()
    if not sid:
        return []

    results: list[tuple[str, PluginRequirementReason]] = []

    # 1. 声明式 CreativeSkill
    cskill = get_creative_skill_store().get_skill(sid)
    if cskill is not None:
        owner = _clean_owner(getattr(cskill, "plugin_id", ""))
        if cskill.source == "plugin" and owner:
            results.append(
                (
                    owner,
                    PluginRequirementReason(
                        kind="creative_skill",
                        id=sid,
                        provider_name=cskill.name or sid,
                        binding="skill",
                    ),
                )
            )
        # 传递检查该 CreativeSkill 声明的 required_capabilities
        for req_cap in cskill.required_capabilities or []:
            for pid, tool_name, _kind in _resolve_capability_plugins(req_cap):
                results.append(
                    (
                        pid,
                        PluginRequirementReason(
                            kind="skill_capability",
                            id=req_cap,
                            provider_name=tool_name,
                            binding=f"skill:{sid}",
                        ),
                    )
                )

    # 2. 经典可执行 SkillRegistry
    skills_map = getattr(SkillRegistry, "_skills", {}) or {}
    exec_skill = skills_map.get(sid)
    if exec_skill is not None:
        owner = _clean_owner(getattr(exec_skill, "_plugin_id", ""))
        if not owner:
            try:
                from clipwright.plugins.contribution import ContributionKind, ContributionRegistry

                owner = _clean_owner(ContributionRegistry.owner_of(ContributionKind.SKILL, sid))
            except Exception:
                owner = ""
        if owner:
            results.append(
                (
                    owner,
                    PluginRequirementReason(
                        kind="skill",
                        id=sid,
                        provider_name=str(getattr(exec_skill, "name", sid) or sid),
                        binding="skill",
                    ),
                )
            )

    return results


def _resolve_material_source_plugin(source_id: str) -> Optional[tuple[str, PluginRequirementReason]]:
    """解析绑定的素材库源是否来自插件注册。"""
    from clipwright.material import MaterialRegistry

    mid = str(source_id or "").strip()
    if not mid:
        return None
    sources_map = getattr(MaterialRegistry, "_sources", {}) or {}
    src = sources_map.get(mid)
    owner = _clean_owner(getattr(src, "_plugin_id", "")) if src is not None else ""
    if not owner:
        try:
            from clipwright.plugins.contribution import ContributionKind, ContributionRegistry

            owner = _clean_owner(ContributionRegistry.owner_of(ContributionKind.MATERIAL_SOURCE, mid))
        except Exception:
            owner = ""
    if not owner:
        return None
    return (
        owner,
        PluginRequirementReason(
            kind="material_source",
            id=mid,
            provider_name=str(getattr(src, "name", mid) or mid),
            binding="media_source",
        ),
    )


# ──────────────────────────────────────────────────────────────────────────────
# 核心解析与 JSON 持久化
# ──────────────────────────────────────────────────────────────────────────────


def resolve_bundle_plugin_requirements(
    bundle: Optional[CreativeBundle],
    *,
    type_id: str = "",
    type_name: str = "",
    loader: Any = None,
) -> TypePluginRequirementsManifest:
    """根据类型的六元蓝图（能力 / Skill / 素材源）计算必需安装并启用的插件 JSON 清单。"""
    nb = (bundle or CreativeBundle()).normalized()
    meta_map = _plugin_meta_map(loader)

    reasons_by_plugin: dict[str, list[PluginRequirementReason]] = {}
    seen_reasons: set[tuple[str, str, str, str]] = set()

    def _add(plugin_id: str, reason: PluginRequirementReason) -> None:
        pid = _clean_owner(plugin_id)
        if not pid:
            return
        dedupe_key = (pid, reason.kind, reason.id, reason.binding)
        if dedupe_key in seen_reasons:
            return
        seen_reasons.add(dedupe_key)
        reasons_by_plugin.setdefault(pid, []).append(reason)

    # 1. 语义能力 / 工具（preferred 与 required 均纳入插件依赖；disabled 不计入）
    for binding_level, cap_list in (
        ("required", nb.capabilities.required),
        ("preferred", nb.capabilities.preferred),
    ):
        for cap_name in cap_list:
            for pid, tool_name, kind in _resolve_capability_plugins(cap_name):
                _add(
                    pid,
                    PluginRequirementReason(
                        kind=kind,
                        id=cap_name,
                        provider_name=tool_name,
                        binding=binding_level,
                    ),
                )

    # 2. 绑定的 Skill（声明式 CreativeSkill 及其 required_capabilities + 可执行 SkillRegistry）
    for skill_id in nb.skills:
        for pid, reason in _resolve_skill_plugins(skill_id):
            _add(pid, reason)

    # 3. 绑定的素材库源
    for source_id in nb.media_sources:
        resolved = _resolve_material_source_plugin(source_id)
        if resolved is not None:
            _add(resolved[0], resolved[1])

    entries: list[RequiredPluginEntry] = []
    for pid in sorted(reasons_by_plugin.keys()):
        pname, pver = meta_map.get(pid, (pid, ""))
        entries.append(
            RequiredPluginEntry(
                plugin_id=pid,
                plugin_name=pname,
                min_version=pver,
                install_required=True,
                enable_required=True,
                reasons=reasons_by_plugin[pid],
            )
        )

    return TypePluginRequirementsManifest(
        schema_version=1,
        type_id=str(type_id or "").strip(),
        type_name=str(type_name or type_id or "").strip(),
        updated_at=datetime.now(timezone.utc).isoformat(),
        required_plugins=entries,
    )


def type_plugin_requirements_path(type_id: str, base_dir: Path | None = None) -> Path:
    root = Path(base_dir) if base_dir is not None else _DEFAULT_USER_TYPES_DIR
    return root / f"{type_id}.plugins.json"


def write_type_plugin_requirements(
    type_id: str,
    manifest: TypePluginRequirementsManifest,
    *,
    base_dir: Path | None = None,
) -> Path:
    """原子落盘 ``user_types/<type_id>.plugins.json``。"""
    target = type_plugin_requirements_path(type_id, base_dir=base_dir)
    target.parent.mkdir(parents=True, exist_ok=True)
    payload = manifest.model_copy(update={"type_id": type_id}).model_dump(mode="json")
    tmp = target.with_suffix(".json.tmp")
    tmp.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    os.replace(tmp, target)
    return target


def read_type_plugin_requirements(
    type_id: str,
    *,
    base_dir: Path | None = None,
) -> Optional[TypePluginRequirementsManifest]:
    """读取已落盘的 ``<type_id>.plugins.json``；不存在或损坏返回 None。"""
    target = type_plugin_requirements_path(type_id, base_dir=base_dir)
    if not target.is_file():
        return None
    try:
        raw = json.loads(target.read_text(encoding="utf-8"))
        return TypePluginRequirementsManifest.model_validate(raw)
    except Exception as exc:
        logger.warning("读取类型插件依赖清单失败 (%s): %s", target, exc)
        return None


def delete_type_plugin_requirements(type_id: str, *, base_dir: Path | None = None) -> None:
    target = type_plugin_requirements_path(type_id, base_dir=base_dir)
    target.unlink(missing_ok=True)


# ──────────────────────────────────────────────────────────────────────────────
# 运行时插件安装/启用状态检查
# ──────────────────────────────────────────────────────────────────────────────


def check_type_plugin_requirements(
    type_id: str,
    *,
    bundle: Optional[CreativeBundle] = None,
    base_dir: Path | None = None,
    loader: Any = None,
) -> TypePluginCheckResult:
    """校验使用 ``type_id`` 所需的全部插件是否已安装并启用。

    优先级：
    1. 若磁盘存在 ``<type_id>.plugins.json``，以其为权威契约；
    2. 否则按传入的 ``bundle`` 或已注册 ``CategoryRegistry`` 实时推导。
    """
    tid = str(type_id or "").strip()
    manifest_path = type_plugin_requirements_path(tid, base_dir=base_dir)
    manifest = read_type_plugin_requirements(tid, base_dir=base_dir)
    has_disk_file = manifest is not None

    if manifest is None:
        resolved_bundle = bundle
        tname = tid
        if resolved_bundle is None:
            try:
                from clipwright.category.registry import CategoryRegistry

                cat = CategoryRegistry.get(tid)
                if cat is not None:
                    tname = str(getattr(cat, "display_name", tid) or tid)
                    if hasattr(cat, "get_creative_bundle"):
                        resolved_bundle = cat.get_creative_bundle()
            except Exception:
                pass
        manifest = resolve_bundle_plugin_requirements(
            resolved_bundle,
            type_id=tid,
            type_name=tname,
            loader=loader,
        )

    active_loader = _get_active_loader(loader)
    if active_loader is None:
        # 单元测试或无插件加载器上下文下不误拦，仅透出声明列表
        statuses = [
            PluginRequirementStatus(
                plugin_id=entry.plugin_id,
                plugin_name=entry.plugin_name or entry.plugin_id,
                min_version=entry.min_version,
                install_required=entry.install_required,
                enable_required=entry.enable_required,
                status="satisfied",
                installed=True,
                enabled=True,
                action="none",
                reasons=list(entry.reasons),
            )
            for entry in manifest.required_plugins
        ]
        return TypePluginCheckResult(
            ok=True,
            type_id=tid,
            manifest_file=str(manifest_path) if has_disk_file else "",
            required_plugins=statuses,
            missing_plugins=[],
            disabled_plugins=[],
            message="",
        )

    loaded_ids: set[str] = set()
    meta_map = _plugin_meta_map(active_loader)
    loaded_ids.update(meta_map.keys())
    try:
        discovered_ids = set(active_loader.discover() or []) | loaded_ids
    except Exception:
        discovered_ids = set(loaded_ids)

    statuses = []
    missing_plugins: list[str] = []
    disabled_plugins: list[str] = []

    for entry in manifest.required_plugins:
        pid = entry.plugin_id
        pname = entry.plugin_name or meta_map.get(pid, (pid, ""))[0] or pid
        if pid in loaded_ids:
            statuses.append(
                PluginRequirementStatus(
                    plugin_id=pid,
                    plugin_name=pname,
                    min_version=entry.min_version,
                    install_required=entry.install_required,
                    enable_required=entry.enable_required,
                    status="satisfied",
                    installed=True,
                    enabled=True,
                    action="none",
                    reasons=list(entry.reasons),
                )
            )
        elif pid in discovered_ids:
            disabled_plugins.append(pid)
            statuses.append(
                PluginRequirementStatus(
                    plugin_id=pid,
                    plugin_name=pname,
                    min_version=entry.min_version,
                    install_required=entry.install_required,
                    enable_required=entry.enable_required,
                    status="disabled",
                    installed=True,
                    enabled=False,
                    action="enable",
                    reasons=list(entry.reasons),
                )
            )
        else:
            missing_plugins.append(pid)
            statuses.append(
                PluginRequirementStatus(
                    plugin_id=pid,
                    plugin_name=pname,
                    min_version=entry.min_version,
                    install_required=entry.install_required,
                    enable_required=entry.enable_required,
                    status="missing",
                    installed=False,
                    enabled=False,
                    action="install",
                    reasons=list(entry.reasons),
                )
            )

    parts: list[str] = []
    if missing_plugins:
        parts.append(f"需安装并启用插件: {', '.join(missing_plugins)}")
    if disabled_plugins:
        parts.append(f"需启用插件: {', '.join(disabled_plugins)}")
    message = (
        f"使用视频类型「{manifest.type_name or tid}」前" + "；".join(parts)
        if parts
        else ""
    )

    return TypePluginCheckResult(
        ok=not missing_plugins and not disabled_plugins,
        type_id=tid,
        manifest_file=str(manifest_path) if has_disk_file else "",
        required_plugins=statuses,
        missing_plugins=missing_plugins,
        disabled_plugins=disabled_plugins,
        message=message,
    )

"""Subagent 统一能力边界与配额切分策略（R1-BE-1 · #7）。

核心纪律：
1. 集中声明 8 类 Subagent 角色（structure / material / edit / animation / audio /
   quality / research / scene）的 `required_capabilities`、`optional_capabilities`、
   `forbidden_tools` 与 `max_permission_tier`；
2. 严守不变量 #12：所有工具校验仅读取工具自身声明的 `capability` 与 `permission_tier`，
   绝不写死 `capability_matrix.TIER_MAP`（该表必须恒为空）；
3. 严禁任何 Subagent 调用终结主任务工具、绕过执行网关直调 `dangerous` 工具，
   或在实际复活（`send_message`）时扩大创建之初锁定的工具白名单；
4. 批量派发子配额时，从主任务剩余预算中扣除 `quality escrow` 冻结额后再切分，
   账单仍仅在单点累加，绝不双计。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Iterable, Optional

from clipwright.config import logger

#: 所有 Subagent 硬禁止调用的工具名（防越权终结主任务或绕过审核网关）
GLOBAL_FORBIDDEN_TOOLS: frozenset[str] = frozenset({
    "finish_task",
    "complete_task",
    "cancel_task",
    "run_shell",
    "run_python",
    "delete_workspace",
    "modify_settings",
})

_TIER_RANK: dict[str, int] = {
    "read": 0,
    "write_local": 1,
    "costly": 2,
    "dangerous": 3,
}


class SubagentPermissionError(PermissionError):
    """Subagent 越权调用或复活提权被策略矩阵硬拦截。"""

    def __init__(self, message: str, *, role: str = "", tool: str = "", reason: str = "policy_refused") -> None:
        super().__init__(message)
        self.role = role
        self.tool = tool
        self.reason = reason
        self.category = "policy_refused"


@dataclass(frozen=True)
class RoleCapabilityPolicy:
    """单个 Subagent 角色的能力策略声明。"""

    role: str
    required_capabilities: tuple[str, ...] = ()
    optional_capabilities: tuple[str, ...] = ()
    forbidden_tools: frozenset[str] = field(default_factory=lambda: GLOBAL_FORBIDDEN_TOOLS)
    max_permission_tier: str = "costly"


@dataclass
class ToolFilterResult:
    """按角色策略解析后的工具过滤结果。"""

    role: str
    allowed_tools: list[str] = field(default_factory=list)
    missing_required_capabilities: list[str] = field(default_factory=list)
    rejected_tools: dict[str, str] = field(default_factory=dict)


ROLE_POLICIES: dict[str, RoleCapabilityPolicy] = {
    "structure": RoleCapabilityPolicy(
        role="structure",
        required_capabilities=(),
        optional_capabilities=("workspace_read", "web_search", "fact_need"),
        forbidden_tools=GLOBAL_FORBIDDEN_TOOLS | frozenset({"render_export", "video_render"}),
        max_permission_tier="write_local",
    ),
    "material": RoleCapabilityPolicy(
        role="material",
        required_capabilities=(),
        optional_capabilities=(
            "media_search", "web_images", "media_router", "media_probe", "workspace_read",
            "image_generate", "image_generate_batch",
        ),
        forbidden_tools=GLOBAL_FORBIDDEN_TOOLS | frozenset({"render_export"}),
        max_permission_tier="costly",
    ),
    "edit": RoleCapabilityPolicy(
        role="edit",
        required_capabilities=(),
        optional_capabilities=("video_trim", "media_probe", "subtitle_import", "subtitle_export", "subtitle_segment"),
        forbidden_tools=GLOBAL_FORBIDDEN_TOOLS,
        max_permission_tier="write_local",
    ),
    "animation": RoleCapabilityPolicy(
        role="animation",
        required_capabilities=(),
        optional_capabilities=(
            "animation_plan", "animation_codegen", "visual_judge", "fact_need", "web_images",
            "image_generate", "image_generate_batch",
        ),
        forbidden_tools=GLOBAL_FORBIDDEN_TOOLS,
        max_permission_tier="costly",
    ),
    "audio": RoleCapabilityPolicy(
        role="audio",
        required_capabilities=(),
        optional_capabilities=("tts_synthesize", "bgm_search", "sfx_spotter", "subtitle_align", "audio_mix"),
        forbidden_tools=GLOBAL_FORBIDDEN_TOOLS,
        max_permission_tier="costly",
    ),
    "quality": RoleCapabilityPolicy(
        role="quality",
        required_capabilities=(),
        optional_capabilities=("frame_check", "visual_judge", "pv_audit", "media_probe"),
        forbidden_tools=GLOBAL_FORBIDDEN_TOOLS | frozenset({"write_file", "delete_file"}),
        max_permission_tier="costly",
    ),
    "research": RoleCapabilityPolicy(
        role="research",
        required_capabilities=(),
        optional_capabilities=("workspace_read", "web_search", "web_fetch"),
        forbidden_tools=GLOBAL_FORBIDDEN_TOOLS | frozenset({"write_file", "delete_file", "delegate_agent"}),
        max_permission_tier="read",
    ),
    "scene": RoleCapabilityPolicy(
        role="scene",
        required_capabilities=(),
        optional_capabilities=(
            "workspace_read", "media_probe", "media_search", "media_router",
            "video_trim", "animation_plan", "animation_codegen",
            "image_generate", "image_generate_batch",
            "subtitle_align", "subtitle_style", "sfx_spotter", "visual_judge",
        ),
        forbidden_tools=GLOBAL_FORBIDDEN_TOOLS | frozenset({"delegate_agent", "delegate_scene_batch"}),
        max_permission_tier="costly",
    ),
}


def normalize_role(role: str) -> str:
    """将 `scene:A01` / `stage:edit` 等变体归一化为 8 类标准角色名。"""
    raw = str(role or "").strip().lower()
    if ":" in raw:
        prefix, rest = raw.split(":", 1)
        if prefix == "scene":
            return "scene"
        if prefix == "stage" and rest in ROLE_POLICIES:
            return rest
        if prefix in ROLE_POLICIES:
            return prefix
    if raw in ROLE_POLICIES:
        return raw
    if raw.startswith("scene"):
        return "scene"
    return "research"


def get_policy(role: str) -> RoleCapabilityPolicy:
    return ROLE_POLICIES[normalize_role(role)]


def _tool_tier(tool_obj: Any) -> str:
    tier = str(getattr(tool_obj, "permission_tier", "") or "").strip().lower()
    return tier if tier in _TIER_RANK else "read"


def _tool_capability(tool_obj: Any) -> str:
    return str(getattr(tool_obj, "capability", "") or "").strip()


def assert_tool_permitted(
    role: str,
    tool_name: str,
    *,
    initial_whitelist: Optional[Iterable[str]] = None,
    tool_obj: Any = None,
) -> None:
    """校验某角色能否调用 `tool_name`；越权或复活提权立即抛 `SubagentPermissionError`。"""
    norm_role = normalize_role(role)
    policy = get_policy(norm_role)
    name = str(tool_name or "").strip()
    if not name:
        raise SubagentPermissionError("工具名不能为空", role=norm_role, tool=name, reason="empty_tool")

    if name in GLOBAL_FORBIDDEN_TOOLS or name in policy.forbidden_tools:
        logger.warning("Subagent 越权拦截 role=%s tool=%s reason=forbidden_tool", norm_role, name)
        raise SubagentPermissionError(
            f"子 Agent 角色 `{norm_role}` 禁止调用工具 `{name}`（硬禁止列表）",
            role=norm_role,
            tool=name,
            reason="forbidden_tool",
        )

    if initial_whitelist is not None:
        locked = {str(t).strip() for t in initial_whitelist if str(t or "").strip()}
        if locked and name not in locked:
            logger.warning(
                "Subagent 复活提权拦截 role=%s tool=%s locked=%s",
                norm_role, name, sorted(locked),
            )
            raise SubagentPermissionError(
                f"子 Agent 角色 `{norm_role}` 试图扩大工具白名单调用 `{name}`（复活期禁止提权）",
                role=norm_role,
                tool=name,
                reason="whitelist_escalation",
            )

    if tool_obj is not None:
        tier = _tool_tier(tool_obj)
        if tier == "dangerous":
            logger.warning("Subagent 越权拦截 role=%s tool=%s tier=dangerous", norm_role, name)
            raise SubagentPermissionError(
                f"子 Agent 角色 `{norm_role}` 禁止直接调用 dangerous 档工具 `{name}`",
                role=norm_role,
                tool=name,
                reason="dangerous_tier",
            )
        if _TIER_RANK.get(tier, 0) > _TIER_RANK.get(policy.max_permission_tier, 2):
            logger.warning(
                "Subagent 档位超限拦截 role=%s tool=%s tier=%s max=%s",
                norm_role, name, tier, policy.max_permission_tier,
            )
            raise SubagentPermissionError(
                f"工具 `{name}` 权限档位 `{tier}` 超出角色 `{norm_role}` 上限 `{policy.max_permission_tier}`",
                role=norm_role,
                tool=name,
                reason="tier_exceeded",
            )


def resolve_allowed_tools(
    role: str,
    tool_registry: Any = None,
    *,
    requested_tools: Optional[Iterable[str]] = None,
    initial_whitelist: Optional[Iterable[str]] = None,
) -> ToolFilterResult:
    """按工具自声明的 `capability` / `permission_tier` 过滤可用工具，不依赖 TIER_MAP。"""
    norm_role = normalize_role(role)
    policy = get_policy(norm_role)
    result = ToolFilterResult(role=norm_role)

    # 收集注册表中的工具对象（兼容 dict / ToolRegistry 对象）
    tool_map: dict[str, Any] = {}
    if isinstance(tool_registry, dict):
        tool_map = dict(tool_registry)
    elif tool_registry is not None:
        if hasattr(tool_registry, "list_tools"):
            for t in tool_registry.list_tools() or []:
                tname = str(getattr(t, "name", "") or "")
                if tname:
                    tool_map[tname] = t
        elif hasattr(tool_registry, "_tools") and isinstance(tool_registry._tools, dict):
            tool_map = dict(tool_registry._tools)

    candidates = (
        [str(t).strip() for t in requested_tools if str(t or "").strip()]
        if requested_tools is not None
        else list(tool_map.keys())
    )

    present_caps: set[str] = set()
    for name in candidates:
        obj = tool_map.get(name)
        try:
            assert_tool_permitted(norm_role, name, initial_whitelist=initial_whitelist, tool_obj=obj)
        except SubagentPermissionError as exc:
            result.rejected_tools[name] = exc.reason
            continue
        result.allowed_tools.append(name)
        if obj is not None:
            cap = _tool_capability(obj)
            if cap:
                present_caps.add(cap)

    for req_cap in policy.required_capabilities:
        if req_cap not in present_caps:
            result.missing_required_capabilities.append(req_cap)

    return result


def allocate_child_quotas(
    *,
    parent_remaining_budget: Optional[float],
    escrow_reserved: float = 0.0,
    count: int = 1,
    weights: Optional[list[float]] = None,
    parent_max_rounds: Optional[int] = None,
    parent_max_calls: Optional[int] = None,
) -> list[dict[str, Any]]:
    """按主任务剩余预算（扣除 quality escrow 冻结额）自动切分子 Agent 配额。

    不变量 #21：
    - `parent_remaining_budget is None` 表示无金额上限，子配额 `budget_usd` 保持 `None`（不凭空造上限）；
    - 切分仅作为子 Agent 预算护栏，真实费用仍在主任务 `_on_tool_call` 单点记账，绝不双计。
    """
    n = max(1, int(count or 1))
    if weights and len(weights) == n:
        clean_w = [max(0.01, float(w)) for w in weights]
    else:
        clean_w = [1.0] * n
    total_w = sum(clean_w) or float(n)

    distributable: Optional[float] = None
    if parent_remaining_budget is not None:
        distributable = max(0.0, float(parent_remaining_budget) - max(0.0, float(escrow_reserved or 0.0)))

    quotas: list[dict[str, Any]] = []
    for w in clean_w:
        ratio = w / total_w
        q: dict[str, Any] = {}
        if distributable is not None:
            q["budget_usd"] = round(distributable * ratio, 6)
        else:
            q["budget_usd"] = None
        if parent_max_rounds is not None and parent_max_rounds > 0:
            q["max_rounds"] = max(1, int(round(parent_max_rounds * ratio)))
        if parent_max_calls is not None and parent_max_calls > 0:
            q["max_calls"] = max(1, int(round(parent_max_calls * ratio)))
        quotas.append(q)
    return quotas


__all__ = [
    "GLOBAL_FORBIDDEN_TOOLS",
    "ROLE_POLICIES",
    "RoleCapabilityPolicy",
    "SubagentPermissionError",
    "ToolFilterResult",
    "allocate_child_quotas",
    "assert_tool_permitted",
    "get_policy",
    "normalize_role",
    "resolve_allowed_tools",
]

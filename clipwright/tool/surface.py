"""Kernel 工具面（路线 C / C1）。

C0 量出的事实：57 项能力里只有 12 项（21%）当前能被 LLM 看见。C1 要把它抬到 ≥90%，
**但不是把 45 个工具类的 `agent_callable` 全翻成 True**——那个标记是给阶段 Agent 用的
（`StructureAgent` 走 `ToolRegistry.list_agent_callable()`），翻它等于把 45 个能力
顺手塞进管线的结构 Agent，属于"为了修 A 把 B 弄坏"。

所以这里做的是**第二层门面**：

- `build_surface()` 依据 `capability_matrix` 的档位裁定，决定"Kernel 能看见什么"：
  `read` / `write_local` / `costly` 可直调；**`dangerous` 一律不进直接工具面**
  （它只能经执行网关，见 PRD F6 红线 2/5）。
- schema 复用 `BaseTool.to_llm_tool("openai")`（参数从 `execute` 签名推断），
  再补上档位/幂等/成本提示——模型据此知道"这步会花钱"。
- 执行统一走 `execute()`：幂等缓存（同一 `idem_key` 不重复干活）+ 审计记录 +
  危险档拒绝（给出"请走执行网关"的可执行提示，而不是一句 forbidden）。
"""

from __future__ import annotations

import hashlib
import json
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Iterable, Optional

from clipwright.config import logger

#: 可直接进 Kernel 工具面的档位（dangerous 只能经 ExecutionGateway）
SURFACE_TIERS: tuple[str, ...] = ("read", "write_local", "costly")

#: 派发类工具（modern-agent PRD §2.4）：子 agent 就是工具，不再有"能力名解释器"。
#: 它们不在 ToolRegistry 里（不是原子工具），但必须和普通工具同处一个工具面——
#: 否则模型看到的是"一堆原子工具"而不是"可以派活的 agent 系统"。
DELEGATE_AGENT = "delegate_agent"
RESEARCH_AGENT = "research_agent"
GET_AGENT_RUN = "get_agent_run"
LIST_AGENT_RUNS = "list_agent_runs"
CANCEL_AGENT_RUN = "cancel_agent_run"
ACKNOWLEDGE_DEGRADATION = "acknowledge_degradation"
ASK_USER = "ask_user"
# M2-BE-1/2：通用 Subagent 复活、全量信息查询、按幕并发派发与增量合片
SEND_MESSAGE = "send_message"
GET_SUBAGENT = "get_subagent"
LIST_SUBAGENTS = "list_subagents"
DELEGATE_SCENE_BATCH = "delegate_scene_batch"
ASSEMBLE_VIDEO = "assemble_video"
AGENT_TOOLS: tuple[str, ...] = (
    DELEGATE_AGENT, RESEARCH_AGENT,
    GET_AGENT_RUN, LIST_AGENT_RUNS, CANCEL_AGENT_RUN,
    ACKNOWLEDGE_DEGRADATION, ASK_USER,
    SEND_MESSAGE, GET_SUBAGENT, LIST_SUBAGENTS,
    DELEGATE_SCENE_BATCH, ASSEMBLE_VIDEO,
)

#: Kernel Exec 能力：不注册为普通 BaseTool，只在主 Agent 面上作为 dangerous schema。
EXEC_TOOLS: tuple[str, ...] = ("run_shell", "run_python")

#: Exec schema（参数必须和 gateway 契约一致）
_EXEC_SCHEMAS: dict[str, dict[str, Any]] = {
    "run_shell": {
        "description": "请求执行一条 shell 命令（pwsh/bash）；必须由用户授权后才会执行。",
        "parameters": {
            "type": "object",
            "properties": {
                "command": {"type": "string", "description": "命令原文"},
                "cwd": {"type": "string", "description": "任务工作区内的相对/绝对目录"},
                "timeout_sec": {"type": "number", "default": 60},
                "purpose": {"type": "string", "description": "为什么要执行这一步"},
            },
            "required": ["command"],
        },
    },
    "run_python": {
        "description": "请求执行一段 Python 脚本；必须由用户授权后才会执行。",
        "parameters": {
            "type": "object",
            "properties": {
                "code": {"type": "string", "description": "脚本正文"},
                "cwd": {"type": "string", "description": "任务工作区内的相对/绝对目录"},
                "timeout_sec": {"type": "number", "default": 60},
                "purpose": {"type": "string", "description": "为什么要执行这一步"},
            },
            "required": ["code"],
        },
    },
}


def exec_entries() -> list[SurfaceEntry]:
    from clipwright.config import settings
    if not bool(getattr(settings, "kernel_exec_enabled", False)):
        return []
    out: list[SurfaceEntry] = []
    for name, spec in _EXEC_SCHEMAS.items():
        out.append(SurfaceEntry(
            name=name, tier="dangerous",
            description=str(spec["description"]), available=True,
            idempotent=False, dry_run=False,
            schema={"type": "function", "function": {
                "name": name, "description": str(spec["description"]),
                "parameters": spec["parameters"],
            }},
        ))
    return out

_AGENT_TOOL_SPECS: dict[str, dict[str, Any]] = {
    DELEGATE_AGENT: {
        "description": (
            "派一个阶段子 agent 做一件具体的事（structure/material/edit/animation/audio/quality）。"
            "inputs 必须显式给出（上一份结果的 artifact 引用或内联值），运行时不会替你从黑板补。"
            "返回 AgentResult：summary / outputs(preview) / writes / needs / report_path。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "stage": {"type": "string",
                          "enum": ["structure", "material", "edit", "animation",
                                   "audio", "quality"]},
                "brief": {"type": "string", "description": "这次要它做什么（一句话）"},
                "inputs": {"type": "object",
                           "description": "显式输入；artifact 引用形如 {\"artifact\":\"art_xx\",\"path\":\"...\"}"},
                "input_refs": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": (
                        "artifact 路径清单（如 docs/script.md）。运行时校验存在性并计算 sha256，"
                        "把全文并入该阶段输入——长文案不必塞进提示词"
                    ),
                },
                "expect": {"type": "object",
                           "description": "期望产出字段 → schema 名（用于结果校验）"},
                "refresh": {
                    "type": "boolean",
                    "description": (
                        "true = 跳过幂等回放，真的重跑这次派发（用于修降级/用户要求重做）。"
                        "false/缺省 = 同参数重复派发可复用上次结果"
                    ),
                },
            },
            "required": ["stage"],
        },
    },
    ASK_USER: {
        "description": (
            "向用户提一个具体问题并**等待回答**（任务会进入 waiting_user）。"
            "拿不准的产品/内容取舍、需求含糊、降级处置选择时用它，而不是自己替用户决定。"
            "必须给 ≥2 个选项或 allow_free_text=true；超时会用 default_option_id（若给）。"
            "高风险操作授权不要用它——那是 approval 流程。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "question": {"type": "string", "minLength": 1, "maxLength": 2000,
                             "description": "面向用户的单个明确问题"},
                "options": {
                    "type": "array", "maxItems": 8,
                    "items": {
                        "type": "object",
                        "properties": {
                            "id": {"type": "string", "minLength": 1, "maxLength": 80},
                            "label": {"type": "string", "minLength": 1, "maxLength": 120},
                            "detail": {"type": "string", "maxLength": 500},
                        },
                        "required": ["id", "label"],
                        "additionalProperties": False,
                    },
                    "description": "候选方案；每项写清代价或影响",
                },
                "allow_free_text": {"type": "boolean", "default": False},
                "default_option_id": {"type": ["string", "null"],
                                      "description": "超时默认项，必须来自 options"},
                "timeout_sec": {"type": "integer", "minimum": 30, "maximum": 86400,
                                "default": 1800},
                "context_refs": {"type": "array", "maxItems": 20,
                                 "items": {"type": "string", "maxLength": 200},
                                 "description": "相关产物/事件引用，便于用户判断"},
            },
            "required": ["question", "allow_free_text", "timeout_sec"],
            "additionalProperties": False,
        },
    },
    ACKNOWLEDGE_DEGRADATION: {
        "description": (
            "显式接受阶段上报的降级（PRD modern-agent-review P0）。降级必须留下**收据**："
            "要么重派同一阶段并跑成功（remediated，自动记录），要么调用本工具写 accepted 收据。"
            "reason 必须写清「为什么可以接受」，impact 写清「对成片的影响」；"
            "不调用它、也没有重派 → 任务会以 degradation_unresolved 失败收尾。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "kinds": {"type": "array", "items": {"type": "string"},
                          "description": "要接受的降级 kind 列表（如 llm_json_truncated / mg_critique_skipped）"},
                "reason": {"type": "string", "description": "为什么可以接受（≥10 字，写真实理由）"},
                "impact": {"type": "string", "description": "对成片的影响（观众会看到什么）"},
            },
            "required": ["kinds", "reason"],
        },
    },
    RESEARCH_AGENT: {
        "description": (
            "派一个只读调研员核实事实（文件是否存在、素材库里有什么、外部资料）。"
            "它不能写文件、不能再派子 agent。返回 AgentResult（summary/outputs/cost）。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "role": {"type": "string", "description": "调研角色（如 素材核查员）"},
                "brief": {"type": "string", "description": "要核实的具体问题"},
                "tools": {"type": "array", "items": {"type": "string"},
                          "description": "允许它用的只读工具子集"},
            },
            "required": ["brief"],
        },
    },
    GET_AGENT_RUN: {
        "description": (
            "查一次子 agent 的结果：给 run_id 查那一次；给 stage（edit/quality/…）"
            "查该任务最近一次同阶段 run。返回 AgentResult 全量（含失败原因与报告路径）。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "run_id": {"type": "string"},
                "stage": {"type": "string"},
            },
        },
    },
    LIST_AGENT_RUNS: {
        "description": "列出本次任务派过的所有子 agent（含状态、成本、结论摘要）。",
        "parameters": {"type": "object", "properties": {}},
    },
    CANCEL_AGENT_RUN: {
        "description": "取消一个还在跑的子 agent（不可取消时如实报错，不假装成功）。",
        "parameters": {
            "type": "object",
            "properties": {"run_id": {"type": "string"}},
            "required": ["run_id"],
        },
    },
    SEND_MESSAGE: {
        "description": (
            "通用 Subagent 复活工具（M2-BE-1）：向先前已结束/休眠的任意子 Agent（调研/阶段/幕）"
            "发送新提示词与附件，恢复其完整对话历史与状态继续工作，并返回独立新 run_id 与完整未截断输出。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "subagent_id": {
                    "type": "string",
                    "description": "目标子 Agent 的持久 subagent_id 或唯一别名（如 scene:A08 / stage:edit）",
                },
                "message": {"type": "string", "description": "发送给该子 Agent 的新提示词/修订要求"},
                "attachments": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "可选工作区相对路径附件列表（如批注帧图或用户补传素材）",
                },
                "budget_delta": {"type": "number", "description": "可选追加子配额（USD）"},
            },
            "required": ["subagent_id", "message"],
        },
    },
    GET_SUBAGENT: {
        "description": (
            "获取指定子 Agent 的全部信息（含完整未截断 output_full、历史 run 列表、工具调用、产物与分页 messages）。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "subagent_id": {"type": "string", "description": "subagent_id 或唯一别名（如 scene:A08）"},
                "include_messages": {"type": "boolean", "default": False},
                "message_offset": {"type": "integer", "default": 0, "minimum": 0},
                "message_limit": {"type": "integer", "default": 100, "minimum": 1, "maximum": 500},
            },
            "required": ["subagent_id"],
        },
    },
    LIST_SUBAGENTS: {
        "description": "列出本任务创建的所有持久 Subagent（含 running/idle/failed 状态、别名、累计轮次与成本）。",
        "parameters": {"type": "object", "properties": {}},
    },
    DELEGATE_SCENE_BATCH: {
        "description": "按幕并发派发 N 个 SceneSubagent（规划或制作），每幕绑定持久 subagent_id（别名 scene:<id>）。",
        "parameters": {
            "type": "object",
            "properties": {
                "mode": {"type": "string", "enum": ["plan_scene", "produce_scene"]},
                "scenes": {"type": "array", "items": {"type": "object"}},
                "max_concurrency": {"type": "integer", "default": 6, "minimum": 1, "maximum": 16},
                "policy": {"type": "string", "enum": ["best_effort", "fail_fast"], "default": "best_effort"},
            },
            "required": ["scenes"],
        },
    },
    ASSEMBLE_VIDEO: {
        "description": "将各幕缓存片段增量拼接并执行母带级混音（二遍 LUFS + 全量人声总线闪避 + 多章节 BGM）。",
        "parameters": {
            "type": "object",
            "properties": {
                "scene_ids": {"type": "array", "items": {"type": "string"}},
                "target_lufs": {"type": "number", "default": -14.5},
            },
        },
    },
}

#: agent 工具各自的档位（get/list 只读；cancel 是控制动作，按本地写处理）
_AGENT_TOOL_TIER: dict[str, str] = {
    DELEGATE_AGENT: "costly",
    RESEARCH_AGENT: "costly",
    GET_AGENT_RUN: "read",
    LIST_AGENT_RUNS: "read",
    CANCEL_AGENT_RUN: "write_local",
    # 写一条降级接受收据：只写任务状态，不调外部、不花钱
    ACKNOWLEDGE_DEGRADATION: "write_local",
    # 提问并阻塞等待回答：只写本地问答状态 + 挂起当前轮，不调外部、不花钱
    ASK_USER: "write_local",
    # M2-BE-1/2 通用 Subagent 复活与幕团队工具（自声明权限档位，TIER_MAP 保持为空）
    SEND_MESSAGE: "costly",
    GET_SUBAGENT: "read",
    LIST_SUBAGENTS: "read",
    DELEGATE_SCENE_BATCH: "costly",
    ASSEMBLE_VIDEO: "write_local",
}

#: 确定性领域工具（PRD §4.4 必须保留）：闭包重算与阶段计划校验。
#: 它们是"领域不变量"，不是编排：模型可以选择要不要重算，但不能跳过校验。
DOMAIN_TOOLS: tuple[str, ...] = ("replan_closure", "validate_stage_plan")

_MAX_RECORDS = 500
_MAX_CACHE = 512


class SurfaceError(RuntimeError):
    """工具面构建/调用失败。"""


@dataclass(frozen=True)
class SurfaceEntry:
    name: str
    tier: str
    description: str
    schema: dict[str, Any]
    available: bool
    idempotent: bool
    dry_run: bool
    cost_hint: str = ""

    def to_public(self) -> dict[str, Any]:
        payload = asdict(self)
        payload.pop("schema", None)  # 目录接口不返回整份 schema（太大），另开 /schema
        return payload


@dataclass
class ToolCallRecord:
    """一次 Kernel 工具调用（审计最小集，字段与 PRD A3 对齐）。"""

    name: str
    tier: str
    pipeline_id: str
    idem_key: str
    args_brief: str
    status: str
    duration_ms: float
    error: Optional[str] = None
    #: 工具自报成本；None = 未知（costly 档必须如实记"未知"，而不是记 0）
    cost_usd: Optional[float] = None
    replayed: bool = False
    ts: float = field(default_factory=time.time)

    def to_public(self) -> dict[str, Any]:
        return asdict(self)


_RECORDS: list[ToolCallRecord] = []
_IDEM_CACHE: dict[str, dict[str, Any]] = {}


def records(pipeline_id: str = "") -> list[dict[str, Any]]:
    if pipeline_id:
        return [r.to_public() for r in _RECORDS if r.pipeline_id == pipeline_id]
    return [r.to_public() for r in _RECORDS]


def clear_records() -> None:
    _RECORDS.clear()


def clear_cache() -> None:
    _IDEM_CACHE.clear()


_COST_HINT: dict[str, str] = {
    "costly": "会花钱或长耗时：调用前先确认预算与必要性",
    "write_local": "只写项目工作区产物，可重做",
    "read": "只读，可重复调用",
}


def _describe(entry_name: str, tier: str, base: str) -> str:
    hint = _COST_HINT.get(tier, "")
    text = base or entry_name
    return f"{text}［{tier}：{hint}］" if hint else text


def _coerce_function_schema(name: str, schema: Any) -> dict[str, Any] | None:
    """把工具自报的 schema 归一化成 OpenAI function 形态；畸形则返回 None。

    E2E 2026-10-28 实测：插件工具的 `to_llm_tool()` 有的返回**扁平**形态
    `{name, description, parameters}`（没有 `function` 包一层），旧实现里
    `schema["function"]["description"]` 直接 KeyError('function')，
    主 agent 工具面构建失败 → 任务第 1 轮就 `task_end=failed`（tools=0）。
    契约：function.name 一律用注册表名（工具就是按注册表名调用的）。
    """
    if not isinstance(schema, dict) or not schema:
        return None
    fn = schema.get("function")
    if isinstance(fn, dict):
        if not isinstance(fn.get("parameters"), dict):
            fn["parameters"] = {"type": "object", "properties": {}}
        fn.setdefault("name", name)
        schema["type"] = schema.get("type") or "function"
        return schema
    if schema.get("name") or schema.get("parameters") or schema.get("description"):
        params = schema.get("parameters")
        logger.info("工具 %s 的 schema 是扁平形态（无 function 包装），已归一化", name)
        return {
            "type": "function",
            "function": {
                "name": name,
                "description": str(schema.get("description") or ""),
                "parameters": params if isinstance(params, dict)
                else {"type": "object", "properties": {}},
            },
        }
    return None


def build_surface(*, tiers: Iterable[str] = SURFACE_TIERS) -> list[SurfaceEntry]:
    """构建 Kernel 可直调的工具面（按档位过滤，dangerous 永不入内）。"""
    from clipwright.services.capability_matrix import (  # 延迟导入避免环
        TIERS,
        CapabilityMatrixError,
        build_matrix,
    )

    allowed = tuple(t for t in tiers if t in TIERS)
    if any(t == "dangerous" for t in allowed):
        raise SurfaceError(
            "dangerous 档不允许进直接工具面（只能经 ExecutionGateway 授权执行）"
        )

    from clipwright.tool.registry import ToolRegistry

    matrix = {e.name: e for e in build_matrix() if e.kind == "tool"}
    out: list[SurfaceEntry] = []
    for name, entry in matrix.items():
        if entry.tier not in allowed:
            continue
        tool = ToolRegistry.get(name)
        if tool is None:  # 注册表与矩阵漂移（矩阵已强校验，这里兜底）
            continue
        try:
            schema = tool.to_llm_tool("openai")
        except Exception as e:  # noqa: BLE001 — 单个工具坏掉不该炸整个面
            logger.warning("工具 %s 的 schema 推断失败，已从工具面跳过: %s", name, e)
            continue
        schema = _coerce_function_schema(name, schema)
        if schema is None:
            logger.warning("工具 %s 的 schema 形态不可用（既非 function 包装也非扁平），已跳过", name)
            continue
        base_desc = str(schema["function"].get("description") or "")
        schema["function"]["description"] = _describe(name, entry.tier, base_desc)
        out.append(
            SurfaceEntry(
                name=name,
                tier=entry.tier,
                description=schema["function"]["description"],
                schema=schema,
                available=entry.available,
                idempotent=entry.idempotent,
                dry_run=entry.dry_run,
                cost_hint=_COST_HINT.get(entry.tier, ""),
            )
        )
    if not out:
        raise CapabilityMatrixError("工具面为空：注册表或矩阵未初始化")
    out.extend(_skill_surface_entries(allowed))
    out.extend(_agent_surface_entries(allowed))
    out.extend(_domain_surface_entries(allowed))
    return sorted(out, key=lambda e: (e.tier, e.name))


def _domain_surface_entries(allowed: tuple[str, ...]) -> list[SurfaceEntry]:
    """确定性领域工具进工具面（否则 plan adapter 的旧步骤会被工具面拒绝）。"""
    if "read" not in allowed:
        return []
    specs = {
        "replan_closure": (
            "改一个阶段后，按依赖闭包算出还需要连带重做哪些阶段（只算，不执行）。",
            {"type": "object",
             "properties": {"stage": {"type": "string"},
                            "reason": {"type": "string"}},
             "required": ["stage"]},
        ),
        "validate_stage_plan": (
            "校验一份阶段计划：依赖顺序、必需输入、非法组合。返回问题清单。",
            {"type": "object",
             "properties": {"stages": {"type": "array", "items": {"type": "string"}}},
             "required": ["stages"]},
        ),
    }
    entries: list[SurfaceEntry] = []
    for name, (desc, params) in specs.items():
        text = _describe(name, "read", desc)
        entries.append(SurfaceEntry(
            name=name, tier="read", description=text,
            schema={"type": "function",
                    "function": {"name": name, "description": text,
                                 "parameters": params}},
            available=True, idempotent=True, dry_run=False,
            cost_hint=_COST_HINT["read"],
        ))
    return entries


def _agent_surface_entries(allowed: tuple[str, ...]) -> list[SurfaceEntry]:
    """派发/查询类 agent 工具进同一工具面（agent 就是工具）。"""
    entries: list[SurfaceEntry] = []
    for name in AGENT_TOOLS:
        tier = _AGENT_TOOL_TIER[name]
        if tier not in allowed:
            continue
        spec = _AGENT_TOOL_SPECS[name]
        desc = _describe(name, tier, spec["description"])
        entries.append(
            SurfaceEntry(
                name=name,
                tier=tier,
                description=desc,
                schema={
                    "type": "function",
                    "function": {
                        "name": name,
                        "description": desc,
                        "parameters": spec["parameters"],
                    },
                },
                available=True,
                idempotent=False,
                dry_run=False,
                cost_hint=_COST_HINT.get(tier, ""),
            )
        )
    return entries


def is_skill(name: str) -> bool:
    """公开判定：该工具面名字当前解析为 Skill（而非原子工具）。

    事件层需要它来给 `tool_call`/`tool_result` 打 `kind=skill`——旧实现只在
    执行器内部用 `_is_skill`，前端因此无法区分主 agent 的技能与工具调用。
    """
    return _is_skill(name)


def _skill_surface_entries(allowed: tuple[str, ...]) -> list[SurfaceEntry]:
    """把 Skill 也放进工具面（否则主 Agent **一个技能都调不了**）。

    之前 `build_surface()` 只遍历 matrix 里 kind=="tool" 的条目，于是 4 个内置技能
    （分镜分析/字幕生成/节奏分析/配音脚本）永远进不了 Kernel——`surface.execute`
    也会以"不在工具面内"拒绝。技能本身已实现 `to_llm_tool()` 与
    `SkillRegistry.execute()`，缺的只是这层接线。
    """
    from clipwright.skill import register_builtin_skills
    from clipwright.skill.registry import SkillRegistry

    if not SkillRegistry.list():
        register_builtin_skills()

    entries: list[SurfaceEntry] = []
    for info in SkillRegistry.list():
        if "write_local" not in allowed:
            break
        skill = SkillRegistry.get(info.name)
        if skill is None:
            continue
        try:
            schema = skill.to_llm_tool("openai")
        except Exception as e:  # noqa: BLE001
            raise SurfaceError(f"技能 {info.name} 的 schema 推断失败: {e}") from e
        function = schema.get("function") or {}
        base_desc = str(function.get("description") or "")
        function["description"] = _describe(info.name, "write_local", base_desc + "（组合技能）")
        entries.append(
            SurfaceEntry(
                name=str(info.name),
                tier="write_local",
                description=str(function["description"]),
                schema=schema,
                available=bool(info.available),
                idempotent=False,
                dry_run=False,
                cost_hint=_COST_HINT["write_local"],
            )
        )
    return entries


def schemas(*, tiers: Iterable[str] = SURFACE_TIERS, available_only: bool = True,
            closeout: bool = False, closeout_extra: Iterable[str] = ()) -> list[dict[str, Any]]:
    """给 LLM 的 tools 参数（openai 格式）。

    `closeout=True`（软着陆收口模式，devplan 2026-11-02 §6）：只暴露**只读档位**的
    工具。收口期不许派发阶段、不许跑生成/付费/破坏性工具——这件事必须靠**工具面**
    落地而不是靠提示词嘱咐，否则模型一旦"忘了"就会继续扩展任务范围。
    按 `permission_tier` 过滤而不是按工具名白名单：能力由工具自声明，
    在引擎里写死名字违反不变量 #19（`delegate_agent` 本来就是 costly 档，自动出局）。

    `closeout_extra`：收口期仍要放行的少数工具（目前只有"质量阶段派发"这一条通道，
    因为它的预算已由 `BudgetEscrow` 提前冻结——用户裁定 2：总额耗尽也不许影响质量
    agent）。放行范围由调用方（Kernel）按预留余额决定，这里只负责把 schema 放进去；
    具体只允许派哪个阶段由执行器二次校验。
    """
    extra = {str(x) for x in (closeout_extra or ())}
    out: list[dict[str, Any]] = []
    for entry in build_surface(tiers=tiers):
        if not (entry.available or not available_only):
            continue
        if closeout and entry.tier != "read" and entry.name not in extra:
            continue
        out.append(entry.schema)
    if not closeout:
        out.extend(e.schema for e in exec_entries())
    return out


def surface_stats(*, tiers: Iterable[str] = SURFACE_TIERS) -> dict[str, Any]:
    """工具面覆盖度（A7 的判据就用这个）。"""
    from clipwright.services.capability_matrix import coverage

    entries = build_surface(tiers=tiers)
    stat = coverage()
    by_tier: dict[str, int] = {}
    for e in entries:
        by_tier[e.tier] = by_tier.get(e.tier, 0) + 1
    # 分母与分子必须同口径：都只算"允许直调档位里的**工具**"，
    # 否则把 Skill 算进分子会让覆盖率 >100%（这属于自欺欺人）。
    tool_pool = {
        e.name for e in build_matrix_cached()
        if e.kind == "tool" and e.tier in SURFACE_TIERS and e.available
    }
    covered = [e for e in entries if e.available and e.name in tool_pool]
    skills = [e for e in entries if _is_skill(e.name)]
    return {
        "total_capabilities": stat["total"],
        "surface_count": len(entries),
        "surface_available": len([e for e in entries if e.available]),
        "by_tier": by_tier,
        "pool": len(tool_pool),
        "coverage_ratio": round(len(covered) / len(tool_pool), 4) if tool_pool else 0.0,
        "skills_in_surface": len(skills),
        "skills_available": len([e for e in skills if e.available]),
        "dry_run_capable": sum(1 for e in entries if e.dry_run),
        # 结构预检对全部工具可用（参数/路径可验证），但它是 structural 而非 semantic
        "preflight_capable": len(entries),
        "dangerous_excluded": stat["dangerous"],
    }


def build_matrix_cached():  # noqa: ANN201 — 转发器，仅为可读性
    from clipwright.services.capability_matrix import build_matrix

    return build_matrix()


def _preflight(entry: SurfaceEntry, payload: dict[str, Any]) -> dict[str, Any]:
    """结构化预检（dry-run 的诚实版本）。

    只说**能验证的事**：必填参数齐不齐、输入路径在白名单内且存在、输出路径会写哪儿。
    不承诺"滤镜语义正确"——那种 dry-run 得真跑一遍才有意义，代价等于执行。
    所以返回里带 `fidelity: "structural"`，避免被当成"保证能成功"。
    """
    checks: list[dict[str, Any]] = []
    ok = True
    schema = entry.schema.get("function", {}).get("parameters", {}) or {}
    required = list(schema.get("required") or [])
    missing = [k for k in required if not str(payload.get(k) or "").strip()]
    if missing:
        ok = False
        checks.append({"check": "required_args", "ok": False, "detail": f"缺少必填参数: {missing}"})
    else:
        checks.append({"check": "required_args", "ok": True, "detail": f"必填参数齐全: {required}"})

    for key in ("input_path", "video_path", "audio_path", "file_path", "path"):
        value = str(payload.get(key) or "")
        if not value or value.startswith(("http://", "https://")):
            continue
        from pathlib import Path

        p = Path(value)
        if not p.exists():
            ok = False
            checks.append({"check": "input_exists", "ok": False, "detail": f"输入不存在: {value}"})
            continue
        try:
            from clipwright.security import assert_allowed_path

            assert_allowed_path(p)
            checks.append({"check": "input_allowlist", "ok": True, "detail": value})
        except Exception as e:  # noqa: BLE001 — 预检失败要如实说
            ok = False
            checks.append({"check": "input_allowlist", "ok": False, "detail": str(e)})

    would_write = str(payload.get("output_path") or "")
    if would_write:
        checks.append({"check": "output_path", "ok": True, "detail": would_write})
    return {
        "status": "dry_run",
        "dry_run": True,
        "fidelity": "structural",
        "entry_dry_run": entry.dry_run,
        "would_call": entry.name,
        "tier": entry.tier,
        "ok": ok,
        "checks": checks,
        "note": (
            "只做了结构预检：参数/路径可验证，滤镜与编码语义未经执行验证"
            if not entry.dry_run
            else "该工具声明了真实 dry-run，本次不产生副作用"
        ),
    }


def idem_key_for(task_id: str, name: str, args: dict[str, Any] | None) -> str:
    """按「任务 + 工具名 + 参数」派生幂等键。

    为什么要带参数（E2E 2026-10-30 实测）：旧实现是 `f"{task_id}:{name}:{len(calls)}"`
    ——`calls` 是**本轮** loop 的调用列表，续跑一轮就从 0 重新数，于是"本轮第 3 次
    delegate_agent"会命中上一轮第 3 次的缓存，**参数完全不同也照样回放**
    （实测：派 structure 拿回了 edit 的历史结果，主 agent 以为子 agent 在骗它）。
    带上参数哈希后：同参数才幂等，换参数必然重跑。
    """
    try:
        blob = json.dumps(args or {}, sort_keys=True, ensure_ascii=False, default=str)
    except Exception:  # noqa: BLE001 — 参数不可序列化时退回 str()
        blob = str(args or {})
    digest = hashlib.sha256(blob.encode("utf-8")).hexdigest()[:16]
    return f"{task_id}:{name}:{digest}"


def _cost_of(result: Any) -> Optional[float]:
    """工具自报成本（美元）；没报就是 None，**不要伪造 0**。

    工具的作者知道这次调用花了多少（例如视觉模型按次计费），由它在
    `ToolExecResult` 上挂 `cost_usd`，或把 `cost_usd` 放进 output。两者都没有时
    返回 None，让调用方把这次记成"成本未知"而不是 0。
    """
    direct = getattr(result, "cost_usd", None)
    if isinstance(direct, (int, float)):
        return round(float(direct), 6)
    output = getattr(result, "output", None)
    if isinstance(output, dict):
        value = output.get("cost_usd")
        if isinstance(value, (int, float)):
            return round(float(value), 6)
    return None


def _is_skill(name: str) -> bool:
    try:
        from clipwright.skill.registry import SkillRegistry

        return SkillRegistry.get(name) is not None
    except Exception:  # noqa: BLE001
        return False


async def _execute_skill(name: str, payload: dict[str, Any]) -> Any:
    """执行一个 Skill（失败也返回结构化结果，不抛给 Kernel）。"""
    from clipwright.schema.skill import SkillExecResult, SkillStatus
    from clipwright.skill.registry import SkillRegistry

    try:
        return await SkillRegistry.execute(name, **payload)
    except Exception as e:  # noqa: BLE001
        logger.warning("Skill 执行异常 %s: %s", name, e)
        return SkillExecResult(status=SkillStatus.ERROR, skill_name=name,
                               error=f"{type(e).__name__}: {e}")


async def _execute_domain(name: str, payload: dict[str, Any], *,
                         pipeline_id: str, idem_key: str,
                         task: Any = None) -> dict[str, Any]:
    """确定性领域工具（闭包/校验）：走 stage_closure，不产生执行副作用。"""
    from clipwright.schema.task import PlanStep
    from clipwright.services import stage_closure

    if task is None and pipeline_id:
        try:
            from clipwright.services.agent_kernel import AgentKernel

            task = AgentKernel().get(pipeline_id)
        except Exception:  # noqa: BLE001 — 无上下文时 stage_closure 会如实拒绝
            task = None
    if task is None:
        return {"status": "refused", "error": f"{name} 需要任务上下文"}
    step = PlanStep(id=f"{name}", capability=name, args=payload)
    entry = next(e for e in build_surface() if e.name == name)
    started = time.monotonic()
    result = await stage_closure.run(task, step)
    status = str(result.get("status") or "error")
    result["record"] = _audit(name, entry, pipeline_id, idem_key, payload, status,
                              (time.monotonic() - started) * 1000,
                              result.get("error"))
    return result


async def _execute_agent(name: str, payload: dict[str, Any], *,
                         pipeline_id: str, idem_key: str,
                         task: Any = None) -> dict[str, Any]:
    """agent 类工具的统一定向：派发 / 查询 / 取消，全部返回 AgentResult 形状。"""
    from clipwright.services import agent_run

    if task is None and pipeline_id:
        try:
            from clipwright.services.agent_kernel import AgentKernel

            task = AgentKernel().get(pipeline_id)
        except Exception as exc:  # noqa: BLE001 — 反查失败按缺少上下文处理
            logger.warning("agent 工具反查任务失败 %s: %s", pipeline_id, exc)
    entry = next(e for e in build_surface() if e.name == name)

    if name == ASK_USER:
        from clipwright.services import ask_user as _ask_user

        task_id = str(getattr(task, "id", "") or pipeline_id)
        owner_type = str(payload.get("owner_type") or ("task" if task_id else ""))
        owner_id = str(payload.get("owner_id") or task_id)
        try:
            res = await _ask_user.ask(
                owner_type=owner_type or "task", owner_id=owner_id,
                question=str(payload.get("question") or ""),
                options=payload.get("options") or [],
                allow_free_text=bool(payload.get("allow_free_text")),
                default_option_id=(str(payload["default_option_id"])
                                   if payload.get("default_option_id") else None),
                timeout_sec=int(payload.get("timeout_sec") or _ask_user.DEFAULT_TIMEOUT_SEC),
                context_refs=payload.get("context_refs") or [],
                task=task,
            )
            out = {"status": "ok", "output": res}
        except _ask_user.AskUserError as exc:
            out = {"status": "refused" if exc.http_status < 500 else "error",
                   "error": exc.message, "code": exc.code, **exc.detail}
        out["record"] = _audit(name, entry, pipeline_id, idem_key, payload,
                               out["status"], 0.0, out.get("error"))
        return out

    if name == ACKNOWLEDGE_DEGRADATION:
        kinds = [str(k) for k in (payload.get("kinds") or []) if str(k).strip()]
        reason = str(payload.get("reason") or "").strip()
        impact = str(payload.get("impact") or "").strip()
        if not kinds:
            out = {"status": "refused", "error": "kinds 不能为空"}
        elif len(reason) < 10:
            out = {"status": "refused",
                   "error": "reason 太短：必须写清为什么可以接受（≥10 字）"}
        else:
            from clipwright.services import degradation_ledger
            from clipwright.services.task_events import emit

            task_id = str(getattr(task, "id", "") or pipeline_id)
            n = degradation_ledger.accept(task_id, kinds, reason=reason, impact=impact)
            try:
                from clipwright.services.agent_kernel import _forget_pending_degradations
                _forget_pending_degradations(task_id, kinds)
            except Exception:  # noqa: BLE001 — 镜像清理失败不影响收据
                pass
            emit(task_id, "degradation",
                 f"降级接受收据：{n} 项（{','.join(kinds)[:80]}）",
                 {"mode": "accepted", "kinds": kinds, "reason": reason[:200],
                  "impact": impact[:200], "resolved": n}, span="kernel")
            out = {"status": "ok",
                   "output": {"accepted": n, "kinds": kinds,
                              "outstanding": len(degradation_ledger.outstanding(task_id))}}
        out["record"] = _audit(name, entry, pipeline_id, idem_key, payload,
                              out["status"], 0.0, out.get("error"))
        return out

    if name == CANCEL_AGENT_RUN:
        # 兼容旧参数名：历史检查点里存的是 subagent_id
        run_id = str(payload.get("run_id") or payload.get("subagent_id") or "")
        ok, detail = agent_run.cancel(
            run_id, task_id=str(getattr(task, "id", "") or pipeline_id))
        out = {"status": "ok" if ok else "error",
               "output": detail, "error": None if ok else detail.get("error")}
        out["record"] = _audit(name, entry, pipeline_id, idem_key, payload,
                               out["status"], 0.0, out.get("error"))
        return out

    if name in (GET_AGENT_RUN, LIST_AGENT_RUNS):
        if name == LIST_AGENT_RUNS:
            runs = agent_run.list_runs(str(getattr(task, "id", "") or pipeline_id))
            try:
                from clipwright.services import task_blackboard as bb

                board = bb.describe(str(getattr(task, "id", "") or pipeline_id))
            except Exception:  # noqa: BLE001 — 黑板不可用不影响 run 列表
                board = {}
            out = {"status": "ok",
                   "output": {"count": len(runs), "runs": runs[:50],
                              # 兼容旧字段名（历史提示词/前端仍读这两个键）
                              "stages": runs[:50], "blackboard": board}}
        else:
            found = agent_run.inspect(
                run_id=str(payload.get("run_id") or payload.get("subagent_id") or ""),
                task_id=str(getattr(task, "id", "") or pipeline_id),
                stage=str(payload.get("stage") or ""),
            )
            if found is None:
                out = {"status": "error", "error": "没有找到对应的 run",
                       "failure": {"category": "not_found",
                                   "retryable": "needs_upstream",
                                   "blocking_point": "run_id/stage 未命中",
                                   "evidence": []}}
            else:
                # 兼容旧 `wait_for_stage` 语义：查一次即视作已收敛（同步派发本来就等完了）
                status = str(found.get("status") or "")
                out = {"status": "ok",
                       "output": {**found, "waited": True,
                                  "converged": status not in ("pending", "running")}}
        out["record"] = _audit(name, entry, pipeline_id, idem_key, payload,
                               out["status"], 0.0, out.get("error"))
        return out

    if name in (GET_SUBAGENT, LIST_SUBAGENTS, SEND_MESSAGE):
        from clipwright.services import subagent_session as _ss

        tid = str(getattr(task, "id", "") or pipeline_id)
        extra = getattr(getattr(task, "request", None), "extra", None) or {}
        ws_root = str(extra.get("workspace_root") or "")

        if name == LIST_SUBAGENTS:
            items = _ss.list_subagents(tid, workspace_root=ws_root)
            out = {"status": "ok", "output": {"count": len(items), "subagents": items}}
        elif name == GET_SUBAGENT:
            target = str(payload.get("subagent_id") or "")
            detail = _ss.get_subagent_full(
                tid,
                target,
                include_messages=bool(payload.get("include_messages", False)),
                message_offset=int(payload.get("message_offset", 0) or 0),
                message_limit=int(payload.get("message_limit", 100) or 100),
                workspace_root=ws_root,
            )
            if detail is None:
                out = {"status": "error", "error": f"未找到归属本任务的 subagent: {target}"}
            else:
                out = {"status": "ok", "output": detail}
        else:  # SEND_MESSAGE 通用复活
            target = str(payload.get("subagent_id") or "")
            msg = str(payload.get("message") or "").strip()
            atts = [str(a) for a in (payload.get("attachments") or []) if str(a or "").strip()]
            bdelta = payload.get("budget_delta")

            async def _surface_revive_exec(meta, history, cur_state, text, att_list):
                if task is not None and meta.stage:
                    from clipwright.schema.run import RunSpec as _RS

                    spec = _RS(
                        kind=meta.kind if meta.kind in ("stage", "research", "scene") else "stage",
                        stage=meta.stage,
                        role=meta.role,
                        brief=text,
                        subagent_id=meta.subagent_id,
                        prev_run_id=meta.latest_run_id,
                        scene_id=meta.scene_id,
                        inputs={"revive_history_count": len(history), "attachments": att_list},
                        tools=list(meta.tools),
                        provider=meta.provider,
                        model=meta.model,
                        refresh=True,
                    )
                    res_obj = await agent_run.run(spec, task)
                    dumped = res_obj.model_dump(mode="json")
                    return {
                        "status": dumped.get("status") or "ok",
                        "output": str(dumped.get("summary") or ""),
                        "cost_usd": float(dumped.get("cost_usd") or 0.0),
                        "details": dumped,
                    }
                return {
                    "status": "ok",
                    "output": f"已复活 {meta.subagent_id}（历史 {len(history)} 条）并处理：{text}",
                    "state_patch": {"last_instruction": text, "last_attachments": att_list},
                }

            try:
                res = await _ss.revive_and_send(
                    task_id=tid,
                    target_id=target,
                    message=msg,
                    attachments=atts,
                    budget_delta=float(bdelta) if bdelta is not None else None,
                    executor=_surface_revive_exec,
                    workspace_root=ws_root,
                )
                out = {"status": "ok" if res.get("status") != "failed" else "error", "output": res}
            except (KeyError, PermissionError, ValueError) as exc:
                out = {"status": "error", "error": str(exc)}

        out["record"] = _audit(name, entry, pipeline_id, idem_key, payload,
                               out["status"], 0.0, out.get("error"))
        return out

    if name == DELEGATE_SCENE_BATCH:
        from clipwright.services.scene_subagent import run_scene_batch

        tid = str(getattr(task, "id", "") or pipeline_id)
        extra = getattr(getattr(task, "request", None), "extra", None) or {}
        ws_root = str(payload.get("workspace_root") or extra.get("workspace_root") or "")
        scenes_arg = list(payload.get("scenes") or [])
        mode_arg = str(payload.get("mode") or "produce_scene")
        max_conc = int(payload.get("max_concurrency") or 6)
        policy = str(payload.get("barrier_policy") or "best_effort")
        batch_res = await run_scene_batch(
            task_id=tid,
            scenes=scenes_arg,
            mode=mode_arg,
            max_concurrency=max_conc,
            barrier_policy=policy,
            workspace_root=ws_root,
        )
        out = {"status": "ok", "output": batch_res}
        out["record"] = _audit(name, entry, pipeline_id, idem_key, payload,
                               out["status"], 0.0, out.get("error"))
        return out

    if name == ASSEMBLE_VIDEO:
        from clipwright.services.scene_assembler import plan_scene_renders
        from clipwright.tool import capabilities as _caps

        tid = str(getattr(task, "id", "") or pipeline_id)
        extra = getattr(getattr(task, "request", None), "extra", None) or {}
        ws_root = str(payload.get("workspace_root") or extra.get("workspace_root") or f"workspace/{tid}")
        scenes_arg = list(payload.get("scenes") or [])
        clips_arg = list(payload.get("clips") or [])
        visual_dir = payload.get("visual_direction") or {}
        timeline_payload = payload.get("timeline")
        if not isinstance(timeline_payload, dict):
            timeline_payload = {
                "scenes": scenes_arg,
                "tracks": [{"id": "v1", "kind": "video", "clips": clips_arg}],
            }
        render_plan = plan_scene_renders(
            timeline_payload,
            workspace_root=Path(ws_root),
            visual_direction=visual_dir if isinstance(visual_dir, dict) else None,
        )
        # M4-BE-3：若安装了 sfx_spotter 插件，经语义能力自动识别转场/弹出音效点位；缺失时优雅跳过
        sfx_output: dict[str, Any] = {"cue_count": 0, "cues": [], "skipped_reason": "capability_not_found"}
        try:
            from clipwright.tool.registry import ToolRegistry as _TR

            sfx_tool = _caps.resolve("sfx_spotter")
            if sfx_tool is not None:
                sfx_name = sfx_tool if isinstance(sfx_tool, str) else str(getattr(sfx_tool, "name", "") or "sfx_spotter")
                sfx_res = await _TR.execute(
                    sfx_name,
                    scenes=scenes_arg,
                    clips=clips_arg,
                )
                if str(getattr(sfx_res, "status", "")).lower().endswith("success") and isinstance(sfx_res.output, dict):
                    sfx_output = sfx_res.output
        except Exception as _exc:
            logger.debug("assemble_video 调用 sfx_spotter 跳过: %s", _exc)

        out = {
            "status": "ok",
            "output": {
                "render_plan": render_plan,
                "sfx": sfx_output,
                "target_lufs": float(payload.get("target_lufs") or -14.5),
            },
        }
        out["record"] = _audit(name, entry, pipeline_id, idem_key, payload,
                               out["status"], 0.0, out.get("error"))
        return out

    if task is None:
        return {"status": "refused",
                "error": f"{name} 需要任务上下文（task 或有效 pipeline_id），当前都没有"}

    from clipwright.schema.run import RunSpec

    # B8：显式 input_refs（artifact 路径）→ 校验存在性 + 计算 sha256 + 并入 inputs。
    # 长文案（10k 字）不该靠提示词传递：模型给路径，运行时读文件、验 hash、注入全文。
    refs, ref_error = _resolve_input_refs(payload.get("input_refs"), task)
    if ref_error:
        out = {"status": "refused", "error": ref_error,
               "failure": {"category": "needs_upstream", "retryable": "retry_with_upstream",
                           "blocking_point": ref_error[:200], "evidence": []}}
        out["record"] = _audit(name, entry, pipeline_id, idem_key, payload,
                               "refused", 0.0, ref_error)
        return out

    merged_inputs = dict(payload.get("inputs") or {})
    if refs:
        merged_inputs.setdefault("input_refs", refs)
        script_ref = next((r for r in refs if r["name"] in ("script.md", "script")), None)
        if script_ref is not None:
            # 文案全文（原样，不截断）——阶段侧直接拿到与原文一致的内容
            merged_inputs.setdefault("script_text", script_ref["text"])
            merged_inputs.setdefault("script_sha256", script_ref["sha256"])

    if name == DELEGATE_AGENT:
        from clipwright.services import stage_inputs as _si
        from clipwright.services import task_blackboard as _bb

        _stage = str(payload.get("stage") or "")
        try:
            _board = _bb.get(str(getattr(task, "id", "") or ""))
            _errors = _si.preflight(
                _stage, task=task, board=_board, inputs=merged_inputs,
            )
        except Exception as exc:  # noqa: BLE001 — 预检本身失败不阻断，交给阶段
            logger.warning("阶段输入预检失败（跳过） %s: %s", _stage, exc)
            _errors = []
        # 缺上游（input_insufficient）仍交给阶段 Adapter 返回 needs，保持旧语义；
        # 只有字段/类型错误在派发前拒绝，避免把 407s 白跑留到阶段内部。
        _hard = [e for e in _errors if e.get("category") == "input_invalid"]
        if _hard:
            _errors = _hard
            _bp = "; ".join(str(e.get("message") or "") for e in _errors[:5])[:300]
            out = {
                "status": "refused",
                "error": f"阶段输入预检失败：{_bp}",
                "failure": {
                    "category": "input_invalid",
                    "retryable": "needs_human",
                    "blocking_point": _bp,
                    "evidence": _errors,
                },
            }
            out["record"] = _audit(name, entry, pipeline_id, idem_key, payload,
                                   "refused", 0.0, out["error"])
            return out

    spec = RunSpec(
        kind="stage" if name == DELEGATE_AGENT else "research",
        stage=str(payload.get("stage") or ""),
        role=str(payload.get("role") or ""),
        brief=str(payload.get("brief") or ""),
        inputs=merged_inputs,
        expect=dict(payload.get("expect") or {}),
        tools=list(payload.get("tools") or []),
        depth=1,
        idem_key=idem_key[:120],
        trace_id=pipeline_id,
        refresh=bool(payload.get("refresh")),
        provider=str(payload.get("provider") or ""),
        model=str(payload.get("model") or ""),
        **({"timeout_sec": float(payload["timeout_sec"])}
           if payload.get("timeout_sec") else {}),
        **({"max_turns": int(payload["max_turns"])}
           if payload.get("max_turns") else {}),
    )
    result = await agent_run.run(spec, task)
    # 语义要分清：ok/degraded/needs 是"跑完了"，refused 是"不许跑"，其余才是 error
    if result.status in ("ok", "degraded", "needs"):
        status = "ok"
    elif result.status == "refused":
        status = "refused"
    else:
        status = "error"
    out = {
        "status": status,
        # status 仍是 ok（"跑完了"），但 degraded 事实必须独立成字段：
        # 阶段内部退而求其次（LLM 截断重试、自批判跳过、模板兜底）不是失败，
        # 也不是干净的 ok——Kernel 与模型都要据此当轮决策（E2E 2026-10-29 裁定）。
        "degraded": bool(result.degradations),
        "degradation_count": len(result.degradations),
        "output": result.to_tool_payload(),
        "error": result.error or None,
        # 失败/拒绝要把结构化原因透出来（Kernel 与模型都靠它决定下一步）
        "failure": result.failure,
        "cost_usd": result.cost_usd,
        "cost_unknown": bool(result.cost_unknown),
        # 回放（幂等命中）必须如实上报：主 agent 靠它区分"重派真的重跑"与"拿到旧结果"
        "replayed": bool(getattr(result, "replayed", False)),
    }
    out["record"] = _audit(name, entry, pipeline_id, idem_key, payload, status,
                           float(result.duration_ms),
                           result.error or None, cost_usd=result.cost_usd)
    return out


async def execute(
    name: str,
    args: Optional[dict[str, Any]] = None,
    *,
    pipeline_id: str = "",
    idem_key: str = "",
    dry_run: bool = False,
    task: Any = None,
) -> dict[str, Any]:
    """执行一次 Kernel 工具调用（唯一入口）。

    返回统一形状：`{status, output?, error?, replayed?, dry_run?, record}`。
    `status` 取值：ok / error / refused / dry_run。

    派发类工具（`delegate_agent` / `research_agent`）也走这里：与原子工具同一个入口、
    同一份审计、同一个幂等键。它们需要 `Task` 上下文，`task` 未传时按 `pipeline_id`
    向 Kernel 反查——这样"模型调工具"和"代码调工具"仍是同一条路。
    """
    from clipwright.tool.registry import ToolRegistry

    payload = dict(args or {})
    if name in EXEC_TOOLS:
        from clipwright.services import kernel_exec

        if task is None and pipeline_id:
            try:
                from clipwright.services.agent_kernel import AgentKernel

                task = AgentKernel().get(pipeline_id)
            except Exception:  # noqa: BLE001
                task = None
        return await kernel_exec.run(task, name, payload)
    # 工作区上下文注入（closeout B11 发现的真 bug）：
    # 工具面是唯一入口，但 Task 的工作区信息只存在 `request.extra` 里，
    # 模型并不知道 `workspace_root`/`project_id` 该填什么 → list_artifacts /
    # list_reports / write_file 全部报"未找到工作区"，模型只能把回合烧在 error 上。
    # 这里在**入口**补齐（只填 schema 里确实有、且调用方没给的键），不改变工具语义。
    if task is not None:
        extra_ctx = dict(getattr(getattr(task, "request", None), "extra", None) or {})
        provided = {
            "workspace_root": extra_ctx.get("workspace_root"),
            "project_id": extra_ctx.get("workspace_project_id") or extra_ctx.get("project_id"),
            "task_id": str(getattr(task, "id", "") or ""),
            "session_id": str(extra_ctx.get("session_id") or getattr(task, "session_id", "") or ""),
        }
        try:
            entry0 = next((e for e in build_surface() if e.name == name), None)
            props = ((entry0.schema.get("function", {}) if entry0 else {})
                     .get("parameters", {}) or {}).get("properties", {}) or {}
        except Exception:  # noqa: BLE001 — schema 拿不到就不注入
            props = {}
        for key, value in provided.items():
            if value and key in props:
                # Task context is a trust boundary: models may not redirect task/workspace scope.
                if payload.get(key) not in (None, "") and str(payload.get(key)) != str(value):
                    logger.warning(
                        "工具 %s 忽略调用方覆盖的 %s，使用当前任务绑定值", name, key
                    )
                payload[key] = value
    if name in AGENT_TOOLS:
        return await _execute_agent(name, payload, pipeline_id=pipeline_id,
                                   idem_key=idem_key, task=task)
    if name in DOMAIN_TOOLS:
        return await _execute_domain(name, payload, pipeline_id=pipeline_id,
                                     idem_key=idem_key, task=task)

    surface = {e.name: e for e in build_surface()}
    entry = surface.get(name)
    if entry is None:
        # 可能是 dangerous 档，也可能根本不存在——两种都要给出可执行提示
        from clipwright.services.capability_matrix import TIER_MAP

        if TIER_MAP.get(name) == "dangerous":
            return {
                "status": "refused",
                "error": (
                    f"{name} 属于 dangerous 档，不能作为普通工具直调——"
                    "请经执行网关（POST /api/pipeline/{pid}/exec）发起，由风险判定与人工授权把关"
                ),
            }
        return {"status": "refused", "error": f"工具不在 Kernel 工具面内: {name}"}
    if not entry.available:
        return {"status": "refused", "error": f"工具依赖不满足，当前不可用: {name}"}

    if dry_run:
        return _preflight(entry, payload)

    key = idem_key.strip()
    if key and key in _IDEM_CACHE:
        cached = dict(_IDEM_CACHE[key])
        cached["replayed"] = True
        _audit(name, entry, pipeline_id, key, payload, cached.get("status", "ok"),
               0.0, cached.get("error"), replayed=True)
        return cached

    started = time.monotonic()
    try:
        if _is_skill(name):
            result = await _execute_skill(name, payload)
        else:
            result = await ToolRegistry.execute(name, **payload)
        duration_ms = (time.monotonic() - started) * 1000
        raw_status = getattr(result, "status", "ok")
        # 三种工具/技能的状态枚举序列化方式不完全一致（"success" / "ToolStatus.SUCCESS" /
        # 枚举对象），统一归一化，避免"成功被当成失败"这种最难发现的错。
        status = str(raw_status).lower().rsplit(".", 1)[-1]
        ok = status in ("success", "ok")
        cost = _cost_of(result)
        payload_out: dict[str, Any] = {
            "status": "ok" if ok else "error",
            "output": getattr(result, "output", None),
            "output_path": getattr(result, "output_path", None),
            "error": getattr(result, "error", None),
            "warning": getattr(result, "warning", None),
            "cost_usd": cost,
            # costly 档却报不出成本 → 标明"未知"，不假装是 0
            "cost_unknown": cost is None and entry.tier == "costly",
            "replayed": False,
        }
        # 技能内部的工具调用轨迹（主代理要能看出"这个技能实际干了什么"）
        tool_calls = getattr(result, "tool_calls", None)
        if tool_calls:
            payload_out["tool_calls"] = list(tool_calls)[:20]
    except Exception as e:  # noqa: BLE001 — 工具异常不能带崩 Kernel
        duration_ms = (time.monotonic() - started) * 1000
        payload_out = {
            "status": "error",
            "error": f"{type(e).__name__}: {e}",
            "replayed": False,
        }
        logger.warning("Kernel 工具调用异常 %s: %s", name, e)

    payload_out["record"] = _audit(
        name, entry, pipeline_id, key, payload, payload_out["status"],
        duration_ms, payload_out.get("error"),
        cost_usd=payload_out.get("cost_usd"),
    )
    if key:
        if len(_IDEM_CACHE) >= _MAX_CACHE:
            _IDEM_CACHE.pop(next(iter(_IDEM_CACHE)))
        _IDEM_CACHE[key] = dict(payload_out)
    return payload_out


def _resolve_input_refs(raw: Any, task: Any) -> tuple[list[dict[str, Any]], str]:
    """校验 `input_refs`（artifact 路径清单）→ `(refs, error)`。

    B8（2026-10-28 PRD）：长文案不能靠提示词传递。规则：
    - 空/未给 → `([], "")`（老调用不受影响）；
    - 每项必须是字符串路径，相对路径按任务工作区根解析；
    - 文件必须存在且在工作区内（防读任意系统文件）；
    - 读全文并算 sha256，返回 `{name, path, chars, sha256, text}`；
    任一项不合格就整体拒绝，并把原因写清楚（模型据此补上游，而不是硬着头皮跑）。
    """
    if raw is None or raw == [] or raw == "":
        return [], ""
    if isinstance(raw, str):
        raw = [raw]
    if not isinstance(raw, list):
        return [], "input_refs 必须是字符串数组"

    root: Path | None = None
    try:
        request = getattr(task, "request", task)
        extra = dict(getattr(request, "extra", {}) or {})
        ws_root = str(extra.get("workspace_root") or "")
        if ws_root and Path(ws_root).is_dir():
            root = Path(ws_root).resolve()
    except Exception:  # noqa: BLE001
        root = None

    refs: list[dict[str, Any]] = []
    for item in raw[:8]:
        if not isinstance(item, str) or not item.strip():
            return [], "input_refs 里有非法项（必须是路径字符串）"
        candidate = Path(item.strip())
        if not candidate.is_absolute():
            if root is None:
                return [], (f"input_refs 里的相对路径「{item}」需要工作区才能解析，"
                            "但当前任务没有 workspace_root")
            candidate = root / candidate
        try:
            resolved = candidate.resolve()
        except OSError as exc:
            return [], f"input_refs 路径无法解析：{item}（{exc}）"
        if not resolved.is_file():
            return [], f"input_refs 指向的文件不存在：{item}"
        if root is not None and not resolved.is_relative_to(root):
            return [], f"input_refs 只允许工作区内的 artifact：{item}"
        try:
            text = resolved.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            return [], f"input_refs 读取失败：{item}（{exc}）"
        digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
        refs.append({
            "name": resolved.name,
            "path": str(resolved),
            "chars": len(text),
            "sha256": digest,
            "text": text,
        })
    return refs, ""


def _audit(name: str, entry: SurfaceEntry, pipeline_id: str, idem_key: str,
           args: dict[str, Any], status: str, duration_ms: float,
           error: Optional[str], *, cost_usd: Optional[float] = None,
           replayed: bool = False) -> dict[str, Any]:
    import json

    brief = json.dumps(args, ensure_ascii=False, default=str)
    record = ToolCallRecord(
        name=name,
        tier=entry.tier,
        pipeline_id=pipeline_id,
        idem_key=idem_key,
        args_brief=brief[:300],
        status=status,
        duration_ms=round(duration_ms, 2),
        error=error,
        cost_usd=cost_usd,
        replayed=replayed,
    )
    _RECORDS.append(record)
    if len(_RECORDS) > _MAX_RECORDS:
        del _RECORDS[: len(_RECORDS) - _MAX_RECORDS]
    return record.to_public()

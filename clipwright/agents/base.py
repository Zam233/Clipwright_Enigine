"""Agent 基类。

每个 Agent 是一个阶段子 Agent，包含策略注册表。
Agent 本身不写死逻辑，它只是"调度器"——根据 Persona 和视频类型选择策略。
"""

from __future__ import annotations

import asyncio
import time
import uuid
from types import SimpleNamespace
from abc import ABC, abstractmethod
from typing import Any, Generic, TypeVar

from pydantic import BaseModel

from clipwright.schema.agent import AgentContext, AgentDecision

I = TypeVar("I", bound=BaseModel)
O = TypeVar("O", bound=BaseModel)


def uid(prefix: str = "ag") -> str:
    """生成短唯一 ID，供 Agent 共用。"""
    return f"{prefix}_{uuid.uuid4().hex[:8]}"


async def unified_llm_call(
    name: str,
    coro_factory,
    retries: int = 1,
    timeout: float = 300,
    retry_delay_sec: float = 1.5,
):
    """生产加固 1.4：全仓统一的 LLM/工具调用收口 — 超时 + 瞬时失败重试（线性退避）。

    重试仅针对「请求确已失败」的瞬时错误（rate limit/429/connection/reset），
    永久错误直接抛出，由调用方决定降级。
    F7: 超时不再重试——底层请求经 asyncio.to_thread 执行，wait_for 超时无法
    真正取消线程内的 provider 请求；此时重试会造成同一请求双份并发（双份
    token 计费 + 线程泄漏）。超时直接抛出，由调用方走兜底降级。
    """
    from clipwright.config import logger

    last_exc: Exception | None = None
    for attempt in range(max(0, retries) + 1):
        try:
            from clipwright.services.timeouts import wait_or_run

            return await wait_or_run(coro_factory(), timeout)
        except asyncio.TimeoutError:
            raise
        except Exception as e:  # noqa: BLE001 — 按错误特征判定是否瞬时
            low = str(e).lower()
            transient = any(k in low for k in (
                "timeout", "rate limit", "429", "connection", "reset", "temporarily",
            ))
            if not transient:
                raise
            last_exc = e
        if attempt < retries:
            logger.warning(
                "%s: 调用失败（%s），%.1fs 后第 %d 次重试",
                name, last_exc, retry_delay_sec * (attempt + 1), attempt + 1,
            )
            await asyncio.sleep(retry_delay_sec * (attempt + 1))
    raise last_exc  # type: ignore[misc]


class BaseAgent(ABC, Generic[I, O]):
    """Agent 基类。"""

    agent_name: str = ""
    #: LLM 调用默认**不设超时**（0 = 无限；需要保护的边由调用方显式给值）
    timeout_sec: int = 0

    def __init__(self) -> None:
        self._strategy_registry: dict[str, Any] = {}

    @abstractmethod
    async def execute(self, input_data: I, context: AgentContext) -> O:
        """执行 Agent 的核心逻辑。"""
        ...

    def register_strategy(self, name: str, strategy: Any) -> None:
        """注册策略到策略注册表。"""
        self._strategy_registry[name] = strategy

    def get_strategy(self, name: str) -> Any:
        """从注册表获取策略。"""
        return self._strategy_registry.get(name)

    def build_error_output(self, error_msg: str, output_cls: type[O],
                           *, category: str = "internal_defect",
                           retryable: str = "retry_same") -> O:
        """构造执行失败输出（F9：必须携带结构化 FailureReport）。

        这是「执行失败」而非「判定失败」——后者（如质检判片子不合格）不应设置
        error，见 ``schema.agent.AgentOutputBase`` 的约定说明。
        """
        from clipwright.schema.agent import FailureReport

        return output_cls(
            decision=AgentDecision.FAIL,
            error=error_msg,
            failure=FailureReport(
                category=category,
                blocking_point=str(error_msg)[:200],
                retryable=retryable,
            ),
        )

    # ── 动态能力面：工具 / 技能实时解析（不再写死工具名）──────────────
    #
    # 背景：旧实现把 ``ToolRegistry.execute("frame_validator", ...)`` 写进 Agent，
    # 于是「谁来实现这个能力」被固化在源码里——插件新装/卸载、依赖缺失、
    # 实现换人，Agent 全都感知不到。现在 Agent 只表达**能力**，由
    # ``tool.capabilities`` 在调用时刻从注册表解析（含插件声明的 capability）。

    #: 能力名 → 优先工具名（Agent 可以在子类里覆盖，或由 Persona 配置注入）
    capability_prefer: dict[str, tuple[str, ...]] = {}
    #: 允许进入本 Agent 的 LLM tool-use 的**引擎内置**工具白名单（空 = 不强制预置引擎工具）。
    #: 严禁在此写死插件工具名：插件工具通过在插件端声明 `BaseTool.supported_agents`
    #: 经 `ToolRegistry.tool_names_for_agent(self.agent_name)` 动态并入 `effective_tool_whitelist()`。
    tool_whitelist: tuple[str, ...] = ()

    def effective_tool_whitelist(self, *, usable_only: bool = True) -> tuple[str, ...]:
        """合并本 Agent 的引擎内置白名单 + 插件工具主动声明支持本 Agent 的工具列表。"""
        from clipwright.tool.registry import ToolRegistry

        seen: set[str] = set()
        merged: list[str] = []
        for name in self.tool_whitelist:
            n = str(name or "").strip()
            if n and n not in seen:
                seen.add(n)
                merged.append(n)
        for name in ToolRegistry.tool_names_for_agent(self.agent_name, usable_only=usable_only):
            if name not in seen:
                seen.add(name)
                merged.append(name)
        return tuple(merged)

    def resolve_tool(self, capability: str):
        """按能力名解析到当前可用的工具实例（None = 该能力当前无人实现）。"""
        from clipwright.tool.capabilities import resolve

        return resolve(capability, prefer=self.capability_prefer.get(capability, ()))

    def list_agent_tools(self) -> list[Any]:
        """本 Agent 当前可见（agent_callable + 依赖/配置就绪）的全部工具，实时。"""
        from clipwright.tool.registry import ToolRegistry

        return ToolRegistry.list_agent_callable()

    def list_skills(self) -> list[Any]:
        """当前可用技能列表，实时（插件卸载后立刻消失）。"""
        from clipwright.skill.registry import SkillRegistry

        return [s for s in SkillRegistry.list() if s.available]

    def skill_schemas(self, fmt: str = "openai") -> list[dict[str, Any]]:
        """把可用 Skill 编译成 LLM tool schema（技能插件化后的统一入口）。

        技能以**裸名**出现在工具面上（与 Kernel `tool/surface.py` 同口径），
        执行时由 `run_tool_loop` 按 `SkillRegistry` 分派到 `SkillRegistry.execute`。
        """
        from clipwright.skill.registry import SkillRegistry

        out: list[dict[str, Any]] = []
        for info in self.list_skills():
            skill = SkillRegistry.get(info.name)
            if skill is None or not info.available:
                continue
            try:
                out.append(skill.to_llm_tool(fmt))
            except Exception:  # noqa: BLE001 — 单个技能 schema 失败不影响其余
                continue
        return out

    async def run_skill_round(
        self, brief: str, *, pipeline_id: str = "", max_calls: int | None = None,
    ) -> dict[str, Any]:
        """有界技能轮：让阶段 agent 自主选择 0–N 个 Skill。

        为什么需要它：material/animation/audio/quality 等阶段**没有** LLM 工具轮
        （只程序化调工具），技能因此永远只能被主 agent 或 edit/structure 调用。
        这里给它们一次轻量、可降级的自主选择机会：
        - 只暴露技能 schema（不暴露原子工具），最多 ``skill_assist_max_calls`` 次；
        - 无技能 / 未开启 / LLM 不可用 / 超时 → 返回 skipped，绝不阻塞阶段；
        - 调用轨迹写 `last_skill_calls`，由 stage_subagent 并入 StageResult。
        """
        from clipwright.config import settings

        self.last_skill_calls: list[dict[str, Any]] = []
        if not bool(getattr(settings, "skill_assist_enabled", True)):
            return {"status": "skipped", "reason": "disabled", "tool_calls": []}
        schemas = self.skill_schemas()
        if not schemas:
            return {"status": "skipped", "reason": "no_skills", "tool_calls": []}
        names = [str((s.get("function") or {}).get("name") or "") for s in schemas]
        names = [n for n in names if n]
        limit = int(max_calls or getattr(settings, "skill_assist_max_calls", 2) or 2)
        timeout = float(getattr(settings, "skill_assist_timeout_sec", 60.0) or 60.0)
        system_prompt = (
            "你是视频创作系统的阶段子 agent。只需要判断：为了完成当前阶段，是否要调用"
            f"最多 {limit} 个组合技能（它们会跑多个工具并返回聚合结果）。"
            "不需要就直接回复 SKIP；需要就调用对应技能工具，参数按 schema 填。"
            "不要调用任何原子工具，也不要编造产物。"
        )
        user_prompt = (
            f"阶段任务：{brief}\n可选技能：{', '.join(names)}\n"
            "若技能无法补齐关键输入，直接 SKIP，把问题留给主 agent。"
        )
        try:
            result = await asyncio.wait_for(
                self.run_tool_loop(
                    system_prompt=system_prompt,
                    user_prompt=user_prompt,
                    tools=(),
                    max_rounds=2,
                    max_calls=limit,
                    pipeline_id=pipeline_id,
                ),
                timeout=timeout,
            )
        except Exception as exc:  # noqa: BLE001 — 技能轮是增强，不是必需路径
            from clipwright.config import logger

            logger.debug("%s: 技能轮跳过（%s）", self.agent_name, exc)
            return {"status": "skipped", "reason": str(exc)[:160], "tool_calls": []}
        calls = list((result or {}).get("tool_calls") or [])
        for call in calls:
            if isinstance(call, dict):
                call.setdefault("kind", "skill")
                call.setdefault("skill", call.get("tool"))
        self.last_skill_calls = calls
        return {**(result or {}), "tool_calls": calls}

    def resolve_skill(self, capability: str):
        """按能力名（或技能名）解析到当前可用的技能实例。"""
        from clipwright.tool.capabilities import skill_resolve

        return skill_resolve(capability, prefer=self.capability_prefer.get(capability, ()))

    def capability_report(self) -> dict[str, Any]:
        """诊断快照：本 Agent 声明关心什么、当前落到了哪个实现。

        写进 pipeline trace 后，"为什么这次没用上 X" 一眼可查。
        """
        from clipwright.tool.capabilities import explain

        caps = sorted(set(self.capability_prefer) | set(self.effective_tool_whitelist()))
        return {
            "agent": self.agent_name,
            "tools": [explain(c) for c in caps],
            "skills": [s.name for s in self.list_skills()],
        }

    async def call_tool(
        self,
        capability: str,
        *,
        prefer: list[str] | tuple[str, ...] | None = None,
        **kwargs: Any,
    ):
        """按能力名调用工具；能力缺失时**返回结构化 NOT_FOUND**，不抛异常。

        调用方仍按 ``result.status == "success"`` 判定（与旧写法一致），
        因此把硬编码调用换成 ``await self.call_tool("video_trim", ...)``
        不会改变控制流，只是多了一条"能力不可用"的降级记录。

        可观测性（现代 agent 化）：每次调用都记进 ``self.last_tool_calls`` 并发一条
        `subagent_tool` 事件——子 agent 干活必须让主 agent 与前端实时看见，
        而不是只留一行 logger（旧实现里 material 的几十次检索/视觉调用主 agent 完全不知情）。
        """
        from clipwright.schema.tool import ToolExecResult, ToolStatus
        from clipwright.tool.capabilities import resolve
        from clipwright.tool.registry import ToolRegistry

        names = tuple(prefer) if prefer is not None else self.capability_prefer.get(capability, ())
        tool = resolve(capability, prefer=names)
        if tool is None:
            # **能力解析是唯一入口**（用户 2026-11-02 裁定）。
            # 旧实现在解析失败时还会 `fallback_name()` 按历史工具名再试一次——于是出现
            # "能力解析说不可用（例如 `enable_web_search` 关着、`is_configured()` 为假），
            # 但按名字调用照样执行成功"的两套口径。现在：解析不到就是 NOT_FOUND，
            # 不再绕过配置/插件状态执行。
            self._note_missing_capability(capability)
            missing = ToolExecResult(
                status=ToolStatus.NOT_FOUND,
                tool_name=capability,
                error=f"能力 '{capability}' 当前无可用实现（未注册 / 依赖缺失 / 未配置）",
            )
            self._note_tool_call(capability, capability, missing, time.monotonic(), kwargs)
            return missing
        started = time.monotonic()
        result = await ToolRegistry.execute(tool.name, **kwargs)
        self._note_tool_call(capability, tool.name, result, started, kwargs)
        return result

    def _note_tool_call(
        self,
        capability: str,
        tool_name: str,
        result: Any,
        started: float,
        args: dict[str, Any] | None = None,
    ) -> None:
        """记录一次工具调用（轨迹 + 实时事件）。

        轨迹进 `last_tool_calls` → `StageResult.tool_calls` → `AgentResult` → 主 agent
        的工具结果；事件走 `subagent_tool`，让 15 分钟的长阶段在事件流里**看得见进度**。
        无活跃 task_scope（单测/脚本直调）时只记账不发事件。
        """
        try:
            status = str(getattr(result, "status", "") or "")
            status = status.rsplit(".", 1)[-1].lower()
            duration_ms = int((time.monotonic() - started) * 1000)
            # `kind`：Skill 与普通工具**必须分开**（PRD §13.2）。
            # 旧实现只靠 `skill:` 前缀猜，前端要么显示成普通工具、要么显示成怪名字。
            entry = {
                "tool": tool_name,
                "capability": capability,
                "kind": "skill" if str(tool_name).startswith("skill:") else "tool",
                "status": status,
                "duration_ms": duration_ms,
                "args_brief": self._brief_args(args or {}),
                "output_brief": self._brief_output(getattr(result, "output", None)),
                "error": str(getattr(result, "error", "") or "")[:200],
            }
            calls = getattr(self, "last_tool_calls", None)
            if not isinstance(calls, list):
                calls = []
                self.last_tool_calls = calls
            # 轨迹内的序号：前端"全部可见"时用它稳定排序（不靠时间戳）
            entry["seq_in_run"] = len(calls) + 1
            calls.append(entry)
            # 任务黑板调用记录（AnimationAgent 的上下文存储；其他 Agent 没有则跳过）
            _ctx_store = getattr(self, "_ctx_store", None)
            _ctx_session = str(getattr(self, "_ctx_session_id", "") or "")
            _ctx_task = str(getattr(self, "_ctx_task_id", "") or "")
            if _ctx_store is not None and _ctx_session and _ctx_task:
                try:
                    _ctx_store.record_call(
                        _ctx_session, _ctx_task, entry["kind"], tool_name, status,
                        input_summary=entry["args_brief"], output_summary=entry["output_brief"],
                        duration_ms=duration_ms, error=entry["error"],
                    )
                except Exception:  # noqa: BLE001
                    pass
            # 有界：实时事件不需要无限增长；**全量**轨迹另有落盘文件
            # （stage_subagent._dump_tool_calls → reports/tool_calls/<stage>-<n>.json）
            if len(calls) > 200:
                del calls[: len(calls) - 200]

            from clipwright.services import agent_context

            task_id = agent_context.current_task_id()
            if not task_id or not agent_context.take_event_budget():
                return
            from clipwright.services.task_events import emit

            ok = status in ("success", "ok")
            emit(task_id, "subagent_tool",
                 f"{self.agent_name} · {tool_name} → {'ok' if ok else status}"
                 f"（{duration_ms}ms）",
                 {"agent": self.agent_name, "stage": agent_context.current_stage(),
                  "tool": tool_name, "capability": capability, "status": status,
                  "kind": entry["kind"], "duration_ms": duration_ms,
                  "args_brief": entry["args_brief"], "error": entry["error"],
                  "run_id": str(getattr(self, "_current_run_id", "") or ""),
                  "seq_in_run": entry["seq_in_run"]},
                 span="subagent")
        except Exception:  # noqa: BLE001 — 记账失败绝不能影响业务调用
            pass

    @staticmethod
    def _brief_args(args: dict[str, Any]) -> str:
        """参数摘要（只取短标量，够主 agent 判断"它在拿什么做什么"）。"""
        bits: list[str] = []
        for key, value in list(args.items())[:8]:
            if isinstance(value, (int, float, bool)):
                bits.append(f"{key}={value}")
            elif isinstance(value, str) and value and len(value) <= 60:
                bits.append(f"{key}={value}")
            elif isinstance(value, (list, tuple)):
                bits.append(f"{key}[{len(value)}]")
            if len(bits) >= 4:
                break
        return "; ".join(bits)[:160]

    @staticmethod
    def _brief_output(output: Any) -> str:
        if isinstance(output, str):
            return output[:120]
        if isinstance(output, dict):
            keys = [k for k in list(output)[:4]]
            return ("keys=" + ",".join(keys))[:120]
        if isinstance(output, (list, tuple)):
            return f"{len(output)} 项"
        if output is None:
            return ""
        return str(output)[:120]

    async def call_skill(self, capability: str, **kwargs: Any):
        """按能力名调用技能；缺失时返回结构化 NOT_FOUND。

        与 ``call_tool`` 同样记账：技能内部往往还有多次工具调用，主 agent 看不到的话
        技能就成了第二个"黑区"（PRD modern-agent-review §黑区：插件/技能调用）。
        轨迹里用 ``skill:<名>`` 前缀区分工具调用与技能调用。
        """
        from clipwright.schema.skill import SkillExecResult, SkillStatus
        from clipwright.skill.registry import SkillRegistry

        skill = self.resolve_skill(capability)
        if skill is None:
            self._note_missing_capability(f"skill:{capability}")
            missing = SkillExecResult(
                status=SkillStatus.NOT_FOUND,
                skill_name=capability,
                error=f"技能 '{capability}' 当前不可用",
            )
            self._note_tool_call(capability, f"skill:{capability}", missing,
                                 time.monotonic(), kwargs)
            return missing
        started = time.monotonic()
        result = await SkillRegistry.execute(skill.name, **kwargs)
        self._note_tool_call(capability, f"skill:{skill.name}", result, started, kwargs)
        return result

    @staticmethod
    def _note_missing_capability(capability: str) -> None:
        try:
            from clipwright.services.degradation import note_degradation

            note_degradation(
                "capability_unavailable",
                detail=f"能力 {capability} 当前无可用实现",
                scope="agent",
                impact="该步骤跳过或使用兜底，不中断管线",
            )
        except Exception:  # noqa: BLE001 — 降级记录失败不该带崩调用方
            pass

    def tool_schemas(self, names: Any = None, fmt: str = "openai",
                     *, include_skills: bool = True) -> list[dict[str, Any]]:
        """把工具编译成 LLM tool schema（按名字实时解析，缺失的静默跳过）。

        `include_skills=True`（默认）时把当前可用 Skill 一并并入——子 agent 的
        LLM 工具轮因此能自主选择技能；技能与工具重名时以工具为准。
        """
        from clipwright.tool.registry import ToolRegistry

        wanted = list(names) if names is not None else list(self.effective_tool_whitelist())
        # 所有 Agent 都能直接读图：这是跨阶段共享的观察能力，不要求各 Agent 重复声明。
        for _common in ("read_image", "read_image_batch"):
            if _common not in wanted:
                wanted.append(_common)
        out: list[dict[str, Any]] = []
        for name in wanted:
            tool = ToolRegistry.get(name)
            if tool is None:
                continue
            try:
                if not tool.is_available():
                    continue
                checker = getattr(tool, "is_configured", None)
                if callable(checker) and not checker():
                    continue
                out.append(tool.to_llm_tool(fmt))
            except Exception:  # noqa: BLE001 — 单个工具 schema 失败不影响其余
                continue
        if include_skills:
            existing = {
                str((s.get("function") or {}).get("name") or "")
                for s in out if isinstance(s, dict)
            }
            for schema in self.skill_schemas(fmt):
                name = str((schema.get("function") or {}).get("name") or "")
                if name and name not in existing:
                    out.append(schema)
        return out

    async def run_tool_loop(
        self,
        *,
        system_prompt: str,
        user_prompt: str,
        tools: Any = None,
        max_rounds: int = 3,
        max_calls: int = 6,
        pipeline_id: str = "",
        output_schema: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """一次受控的 LLM tool-use 回合（F10）。

        - **白名单**：只暴露 ``tools``（缺省=``tool_whitelist``）里解析得到的工具；
          插件卸载后该名字自然解析失败并被跳过，因此列表是"实时"的。
        - **有界**：``max_rounds`` 轮、``max_calls`` 次；超限由 ``with_tools`` 自身
          的轮数上限收口，且这里再包一层 timeout。
        - **可降级**：没有可用工具、LLM 不可用、超时 → 返回 ``{"status": "skipped"|"error"}``，
          调用方继续走原逻辑（引擎/插件缺失绝不能把管线带塌）。
        """
        # 归因（modern-agent PRD §2.4.2）：最近的工具轨迹留给调用方读
        # （`stage_subagent` 用它填 `StageResult.tool_calls`，
        # 这样"这个阶段到底调了什么工具"不再只是日志里的一句话）。
        self.last_tool_calls = []

        schemas = self.tool_schemas(tools)
        if not schemas:
            return {"status": "skipped", "reason": "no_tools", "tool_calls": []}

        # B13 灰度开关：只在打开时走公共 drive；关闭时行为与旧路径完全一致
        try:
            from clipwright.config import settings as _settings

            _shared = bool(getattr(_settings, "agent_loop_shared_driver", False))
        except Exception:  # noqa: BLE001 — 配置读不到按旧路径
            _shared = False
        if _shared:
            return await self._drive_tool_loop(
                system_prompt=system_prompt, user_prompt=user_prompt, schemas=schemas,
                max_rounds=max_rounds, max_calls=max_calls, pipeline_id=pipeline_id,
            )

        from clipwright.services.llm import LLMService

        llm = getattr(self, "_llm", None) or LLMService()
        calls: list[dict[str, Any]] = []

        async def _executor(name: str, tool_input: dict[str, Any]) -> dict[str, Any]:
            if len(calls) >= max_calls:
                return {"status": "error", "error": f"工具调用次数上限 {max_calls} 已达"}
            allowed = {s["function"]["name"] for s in schemas}
            if name not in allowed:
                return {"status": "error", "error": f"工具 {name} 不在本 Agent 的本次白名单内"}
            calls.append({"tool": name, "input": tool_input})
            from clipwright.skill.registry import SkillRegistry
            from clipwright.tool.registry import ToolRegistry

            # 技能与工具同名时以工具为准（与 tool_schemas 的合并规则一致）。
            if ToolRegistry.get(name) is None and SkillRegistry.get(name) is not None:
                result = await SkillRegistry.execute(name, **tool_input)
            else:
                result = await ToolRegistry.execute(name, **tool_input)
            if hasattr(result, "model_dump"):
                return result.model_dump(mode="json")
            return result if isinstance(result, dict) else {"result": str(result)}

        try:
            kwargs: dict[str, Any] = {}
            if output_schema:
                kwargs["output_schema"] = output_schema
            resp = await self.run_with_timeout(
                lambda: llm.with_tools(
                    system_prompt=system_prompt,
                    user_prompt=user_prompt,
                    tool_executor=_executor,
                    tools=schemas,
                    max_tool_rounds=max(1, max_rounds),
                    pipeline_id=pipeline_id,
                    **kwargs,
                )
            )
        except asyncio.TimeoutError:
            self.last_tool_calls = list(calls)
            return {"status": "error", "reason": "timeout", "tool_calls": calls}
        except Exception as e:  # noqa: BLE001 — 工具循环失败按降级处理
            from clipwright.config import logger

            logger.warning("%s: 工具循环失败（%s）", self.agent_name, e)
            self.last_tool_calls = list(calls)
            return {"status": "error", "reason": str(e)[:200], "tool_calls": calls}

        self.last_tool_calls = list(calls)
        return {
            "status": "ok",
            "content": getattr(resp, "content", "") or "",
            "tool_calls": calls,
        }

    async def _drive_tool_loop(
        self,
        *,
        system_prompt: str,
        user_prompt: str,
        schemas: list[dict[str, Any]],
        max_rounds: int,
        max_calls: int,
        pipeline_id: str = "",
    ) -> dict[str, Any]:
        """B13：把一次受控 tool 回合交给公共 `agent_loop.drive`。

        预算/闸门/事件都由公共层提供；这里只做 provider 消息与工具分发的适配。
        墙钟与 max_tokens 不在这里赋值（None = 不设上限）。
        """
        import json

        from clipwright.services import agent_loop as _loop
        from clipwright.services.llm import LLMService

        llm = getattr(self, "_llm", None) or LLMService()
        allowed = {str(s["function"]["name"]) for s in schemas}
        calls: list[dict[str, Any]] = []
        messages: list[dict[str, Any]] = [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ]
        last_text = {"value": ""}

        def _to_actions(resp: Any) -> list[Any]:
            raw = getattr(resp, "tool_calls", None) or []
            out = []
            for item in raw:
                if isinstance(item, dict):
                    fn = item.get("function") or {}
                    name = item.get("name") or fn.get("name") or ""
                    args = item.get("arguments", fn.get("arguments"))
                else:
                    name = getattr(item, "name", "") or ""
                    args = getattr(item, "arguments", None)
                if isinstance(args, str):
                    try:
                        args = json.loads(args)
                    except Exception:  # noqa: BLE001 — 坏参数按空对象
                        args = {}
                out.append(_loop.LoopAction("tool", str(name), dict(args or {})))
            return out

        async def decide(observations: list[Any]) -> Any:
            for obs in observations:
                if getattr(obs, "kind", "") == "tool":
                    messages.append({
                        "role": "tool",
                        "content": json.dumps({
                            "tool": obs.name, "ok": bool(obs.ok),
                            "result": obs.payload, "error": obs.error,
                        }, ensure_ascii=False, default=str),
                    })
            resp = await llm.generate(messages=messages, tools=schemas)
            text = str(getattr(resp, "content", "") or "")
            last_text["value"] = text or last_text["value"]
            if text:
                messages.append({"role": "assistant", "content": text})
            return SimpleNamespace(calls=_to_actions(resp), text=text)

        async def dispatch(action: Any) -> Any:
            name = str(getattr(action, "name", "") or "")
            if name not in allowed:
                return _loop.LoopObservation("tool", name, ok=False,
                                             error=f"工具 {name} 不在本次白名单内")
            payload = dict(getattr(action, "args", None) or {})
            calls.append({"tool": name, "input": payload})
            from clipwright.skill.registry import SkillRegistry
            from clipwright.tool.registry import ToolRegistry

            try:
                if ToolRegistry.get(name) is None and SkillRegistry.get(name) is not None:
                    result = await SkillRegistry.execute(name, **payload)
                else:
                    result = await ToolRegistry.execute(name, **payload)
            except Exception as exc:  # noqa: BLE001 — 工具失败是观察，不是异常出口
                return _loop.LoopObservation("tool", name, ok=False, error=str(exc)[:300])
            if hasattr(result, "model_dump"):
                data = result.model_dump(mode="json")
            elif isinstance(result, dict):
                data = result
            else:
                data = {"result": str(result)}
            return _loop.LoopObservation("tool", name, ok=True, payload=data)

        budget = _loop.LoopBudget(rounds=max(1, int(max_rounds)),
                                  actions=max(1, int(max_calls)))
        emit_round = _loop.make_round_emitter(pipeline_id) if pipeline_id else None
        exit_ = await _loop.drive(
            run_id=pipeline_id or self.agent_name, decide=decide, dispatch=dispatch,
            budget=budget, emit_round=emit_round,
        )
        self.last_tool_calls = list(calls)
        if exit_.status == "ok":
            return {"status": "ok", "content": last_text["value"], "tool_calls": calls}
        return {"status": "error", "reason": exit_.reason, "tool_calls": calls}

    async def run_with_timeout(self, coro_factory, timeout: float | None = None):
        """带统一超时的 LLM/工具调用封装（超时抛 asyncio.TimeoutError，由调用方降级）。

        用法::

            try:
                result = await agent.run_with_timeout(lambda: llm.ask(...))
            except asyncio.TimeoutError:
                result = fallback

        超时默认取 ``self.timeout_sec``（各 Agent 可覆盖）。
        """
        from clipwright.services.timeouts import wait_or_run

        return await wait_or_run(
            coro_factory(), self.timeout_sec if timeout is None else timeout
        )

    async def llm_call_with_retry(
        self,
        coro_factory,
        retries: int = 1,
        timeout: float | None = None,
        retry_delay_sec: float = 1.5,
    ):
        """生产加固 1.4：统一 LLM 调用收口（委托模块级 unified_llm_call）。"""
        return await unified_llm_call(
            self.agent_name, coro_factory,
            retries=retries, timeout=self.timeout_sec if timeout is None else timeout,
            retry_delay_sec=retry_delay_sec,
        )

    async def llm_or_fallback(self, coro_factory, fallback, timeout: float | None = None, retries: int = 1):
        """LLM 调用 + 重试 + 超时兜底：失败一律返回 fallback 并记录日志。

        F9：兜底成功≠没出事——这里必须登记降级，否则「LLM 挂了、用模板顶上」
        在下游看来与「LLM 正常产出」完全一样。
        """
        from clipwright.config import logger
        from clipwright.services.degradation import note_degradation

        try:
            return await self.llm_call_with_retry(coro_factory, retries=retries, timeout=timeout)
        except asyncio.TimeoutError:
            logger.warning("%s: LLM 调用超时，使用兜底", self.agent_name)
            note_degradation(
                "llm_timeout_fallback",
                detail=f"{self.agent_name}: LLM 调用超时（>{timeout or self.timeout_sec}s）",
                scope=self.agent_name,
                impact="该步骤使用兜底结果继续，成品质量可能下降",
            )
            return fallback
        except Exception as e:
            logger.warning("%s: LLM 调用失败（%s），使用兜底", self.agent_name, e)
            note_degradation(
                "llm_error_fallback",
                detail=f"{self.agent_name}: LLM 调用失败（{e}）",
                scope=self.agent_name,
                impact="该步骤使用兜底结果继续，成品质量可能下降",
            )
            return fallback

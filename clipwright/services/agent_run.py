"""统一 Agent 运行时（PRD §2.4）：阶段子 agent 与调研 worker 走同一契约。

对外只暴露 `run(spec, task)` → `AgentResult`。内部按 `spec.kind` 选 adapter：

- `stage`  → `services.stage_adapter.run_stage`（唯一阶段 Adapter，返回 `AgentResult`）
- `research` → `supervisor.spawn.spawn_subagent`（只读调研员，带并发/审核门）

这样主 agent 只有一个工具（`delegate_agent` / `research_agent`）两种 spec，
不再需要"能力名解释器"（那种 if/elif 已随 closeout B11 退役）。
"""

from __future__ import annotations

import asyncio
import time
import uuid
from typing import Any

from clipwright.config import logger
from clipwright.schema.run import AgentResult, RunSpec
from clipwright.services import result_assembler as _ra
from clipwright.services import run_store

#: Kernel 可直接授予子 agent 的只读/低危工具（与 supervisor.SUPERVISOR_TOOLS 的交集）。
#: 这条策略原来在 `subagent_capability` 里；适配层退役后它必须留在**运行时**——
#: 否则"子 agent 能不能开 shell"就没人管了。
READONLY_TOOLS: frozenset[str] = frozenset({
    # PRD §17.5.2：子 agent 不得写文件（报告由 runtime 落盘）
    "read_file", "list_dir", "grep_workspace", "glob_workspace", "workspace_tree",
    "read_file_range", "read_artifact", "list_subagents", "get_subagent_status",
    "web_search", "web_fetch",
})
EXEC_TOOLS: frozenset[str] = frozenset({"run_shell", "run_python"})


class RunRefused(Exception):
    """派发前的策略拒绝（调用方转成 AgentResult(status="refused")）。"""

    def __init__(self, message: str, *, category: str = "policy_refused") -> None:
        super().__init__(message)
        self.category = category


def enforce_tool_policy(spec: RunSpec) -> list[str]:
    """调研 worker 的工具策略：只读子集，禁止 shell/python 与越权工具。

    同时过 `subagent_capability.assert_tool_permitted` 集中策略矩阵。
    """
    from clipwright.services.subagent_policy import (
        SubagentPermissionError,
        assert_tool_permitted,
    )

    requested = [str(t) for t in (spec.tools or ["read_file", "list_dir"])]
    role = spec.stage or spec.role or spec.kind or "research"
    for tname in requested:
        if tname in EXEC_TOOLS:
            raise RunRefused(
                f"子 agent 不能由 Kernel 直接授予执行权限（{[tname]}）："
                "带 shell/python 的子 agent 必须经 supervisor 派发，"
                "由独立风险判定 + 人工审核把关"
            )
        try:
            assert_tool_permitted(role, tname)
        except SubagentPermissionError as exc:
            raise RunRefused(str(exc), category=exc.category) from exc
    allowed = sorted(set(requested) & READONLY_TOOLS)
    if not allowed:
        raise RunRefused("子 agent 工具集必须是非空的只读子集")
    return allowed


#: 进程内 run 表（统一视图：阶段 + 调研）
_RUNS: dict[str, AgentResult] = {}
_MAX_RUNS = 400
#: 幂等缓存：同一 idem_key 不重复干活（阶段/调研共用，不再各存一份）
_IDEM: dict[str, AgentResult] = {}
_MAX_IDEM = 200
#: **运行中的 run → 取消句柄**（这是取消契约的唯一事实来源）
#:
#: 为什么不用 supervisor tracker：tracker 按 `subagent_id` 建键，阶段子 agent 根本
#: 不注册进去（阶段执行走 `stage_adapter.run_stage`，不经过 tracker）。用 run_id 去查那个表只会永远
#: 返回"不可取消"——取消契约看着有、实际是空的。
_LIVE: dict[str, dict[str, Any]] = {}
#: R1-BE-1：统一活跃子协程注册表（覆盖 stage / scene / 复活会话全部 asyncio.Task），
#: 确保父任务 cancel() 时 100% 级联终止并把会话状态落盘为 cancelled。
_ACTIVE_CHILD_TASKS: dict[str, dict[int, dict[str, Any]]] = {}
#: 别名索引：subagent_id / idem_key / stage 名 → run_id（让旧调用方也能取消）
_ALIAS: dict[str, str] = {}
_MAX_ALIAS = 800


def register_child_task(
    task_id: str,
    handle: asyncio.Task[Any],
    *,
    run_id: str = "",
    subagent_id: str = "",
    kind: str = "stage",
    scene_id: str = "",
    workspace_root: str = "",
) -> None:
    """登记属于某父任务的活跃子协程（供父中止级联取消）。"""
    tid = str(task_id or "").strip()
    if not tid or handle is None:
        return
    bucket = _ACTIVE_CHILD_TASKS.setdefault(tid, {})
    bucket[id(handle)] = {
        "task": handle,
        "run_id": str(run_id or ""),
        "subagent_id": str(subagent_id or ""),
        "kind": str(kind or "stage"),
        "scene_id": str(scene_id or ""),
        "workspace_root": str(workspace_root or ""),
    }


def unregister_child_task(task_id: str, handle: asyncio.Task[Any]) -> None:
    """子协程结束（含正常/异常/取消）后移除登记。"""
    tid = str(task_id or "").strip()
    bucket = _ACTIVE_CHILD_TASKS.get(tid)
    if not bucket:
        return
    bucket.pop(id(handle), None)
    if not bucket:
        _ACTIVE_CHILD_TASKS.pop(tid, None)


def active_child_count(task_id: str) -> int:
    """返回某父任务当前仍在运行的已登记子协程数。"""
    tid = str(task_id or "").strip()
    bucket = _ACTIVE_CHILD_TASKS.get(tid) or {}
    return sum(
        1 for entry in bucket.values()
        if entry.get("task") is not None and not entry["task"].done()
    )


def _bind_alias(alias: str, run_id: str) -> None:
    alias = (alias or "").strip()
    if not alias or alias == run_id:
        return
    if len(_ALIAS) >= _MAX_ALIAS:
        _ALIAS.pop(next(iter(_ALIAS)))
    _ALIAS[alias] = run_id


def _resolve_run_id(run_id: str) -> str:
    key = (run_id or "").strip()
    return _ALIAS.get(key, key)


def _record(result: AgentResult) -> None:
    if len(_RUNS) >= _MAX_RUNS:
        _RUNS.pop(next(iter(_RUNS)))
    _RUNS[result.run_id] = result
    # 持久化事实源：重启后 get_for_task/list_task 仍能恢复
    run_store.save(result)


def replay(idem_key: str) -> AgentResult | None:
    cached = _IDEM.get(idem_key.strip())
    return cached.model_copy(deep=True) if cached else None


#: 给某任务某阶段的「追问/注入」便条：下一次派发该阶段时并入 brief 并逐条上报。
_PENDING_NOTES: dict[tuple[str, str], list[str]] = {}


def add_pending_note(task_id: str, stage: str, text: str) -> int:
    """记一条给阶段子 agent 的补充要求（下一次派发时消费）。"""
    body = str(text or "").strip()
    if not task_id or not stage or not body:
        return 0
    bucket = _PENDING_NOTES.setdefault((str(task_id), str(stage)), [])
    bucket.append(body[:2000])
    return len(bucket)


def take_pending_notes(task_id: str, stage: str) -> list[str]:
    """取走并清空该阶段积压的补充要求（派发时调用，只消费一次）。"""
    return list(_PENDING_NOTES.pop((str(task_id), str(stage)), []) or [])


def peek_pending_notes(task_id: str, stage: str) -> list[str]:
    return list(_PENDING_NOTES.get((str(task_id), str(stage)), []) or [])


def get_run(run_id: str) -> dict[str, Any] | None:
    r = _RUNS.get(run_id) or run_store.get(run_id)
    return r.model_dump(mode="json") if r else None


def get_run_for_task(task_id: str, run_id: str) -> dict[str, Any] | None:
    """只返回**确属该任务**的 run。

    为什么不能只在 API 层校验 task 的 owner：run_id 可能来自另一个任务，
    任务归属正确不代表这个 run 属于它。详情、追问、重放都必须过这一层，
    否则拿 A 的 URL 就能读/改 B 的子会话。
    """
    key_task = str(task_id or "")
    r = run_store.get_for_task(key_task, str(run_id or ""))
    if r is None or not key_task or r.task_id != key_task:
        return None
    return r.model_dump(mode="json")


def list_runs(task_id: str = "") -> list[dict[str, Any]]:
    """按任务列 run（含运行中的占位记录）。

    早期版本用 `run_id.startswith(task_id)` 过滤——但 run_id 是随机/幂等键，
    带前缀只是巧合。`AgentResult.task_id` 才是真字段。

    运行中的 run 只在 `_LIVE`，没有 AgentResult；列表页必须也能看见它，
    否则"子会话正在跑"这件事在整个列表里不存在。
    """
    key = str(task_id or "")
    done = {
        r.run_id: r.model_dump(mode="json")
        for r in _RUNS.values()
        if not key or r.task_id == key
    }
    if key:
        # 磁盘事实源补齐“重启后内存没有”的 run（同 run_id 以已加载结果为准）
        for stored in run_store.list_task(key):
            done.setdefault(stored.run_id, stored.model_dump(mode="json"))
    if key:
        for run_id, live in _LIVE.items():
            if run_id in done or str(live.get("task_id") or "") != key:
                continue
            done[run_id] = {
                "run_id": run_id,
                "kind": str(live.get("kind") or "stage"),
                "task_id": key,
                "parent_run_id": str(live.get("parent_run_id") or ""),
                "team_id": str(live.get("team_id") or ""),
                "scene_id": str(live.get("scene_id") or ""),
                "quota": dict(live.get("quota") or {}),
                "stage": str(live.get("stage") or ""),
                "role": str(live.get("role") or ""),
                "status": "running",
                "attempt": int(live.get("attempt") or 1),
                "summary": "",
                "duration_ms": 0,
                "cost_usd": None,
                "degradations": [],
                "tool_calls": [],
                "tool_calls_path": "",
                "report_path": "",
                "replayed": False,
                "live": True,
            }
    return list(done.values())


def _tracker_node(task_id: str, node_id: str) -> dict[str, Any] | None:
    """回落到 supervisor worker 表查一次（历史 worker 与它的 tracker 是另一套存储）。"""
    try:
        from clipwright.supervisor.tracker import get_tracker

        for pid in [task_id, ""]:
            node = get_tracker(pid).get(str(node_id))
            if node is not None:
                return {"run_id": node.id, "kind": "research", "role": node.role,
                        "status": node.status, "summary": (node.last_output or "")[:500],
                        "cost_usd": node.cost_usd, "duration_ms": node.duration_ms,
                        "source": "tracker"}
    except Exception:  # noqa: BLE001 — tracker 不可用就当没查到
        return None
    return None


def inspect(*, run_id: str = "", task_id: str = "", stage: str = "") -> dict[str, Any] | None:
    """按 run_id 或（task_id + stage）查一次结果——两条查法都只是索引，不是分支逻辑。"""
    if run_id:
        hit = run_store.get(run_id) or _RUNS.get(run_id)
        if hit is not None:
            # 归属不符就是"不存在"，不能退到别的索引继续找（那会串任务）。
            return (hit.model_dump(mode="json")
                    if not task_id or hit.task_id == task_id else None)
        if task_id:
            disk = run_store.get_for_task(task_id, run_id)
            if disk is not None:
                return disk.model_dump(mode="json")
        found = _tracker_node(task_id, run_id)
        if found is not None:
            return found
    if task_id and stage:
        from clipwright.services import stage_subagent

        legacy = stage_subagent.get_stage(task_id, stage)
        if legacy is not None:
            return legacy
        cands = [r for r in _RUNS.values()
                 if r.task_id == task_id and r.stage == stage
                 and r.status in ("ok", "degraded", "needs", "failed")]
        if cands:
            return cands[-1].model_dump(mode="json")
    return None


def cancel(run_id: str, *, task_id: str = "") -> tuple[bool, dict[str, Any]]:
    """取消一个还在跑的子 agent（阶段/调研共用）。

    三级查找：本服务的 `_LIVE` 句柄表 → 别名索引（subagent_id / idem_key）→
    supervisor tracker（历史 worker）。前两级是**唯一可靠**的路径：阶段 run 不在
    tracker 里，调研 run 的 id 也与 tracker 的键不同。
    """
    key = (run_id or "").strip()
    if not key:
        return False, {"error": "需要 run_id"}
    resolved = _resolve_run_id(key)

    live = _LIVE.get(resolved) or _LIVE.get(key)
    if live is not None:
        handle = live.get("task")
        try:
            if handle is not None and not handle.done():
                handle.cancel()
        except Exception as exc:  # noqa: BLE001 — 取消失败要如实报
            return False, {"error": f"{type(exc).__name__}: {exc}"}
        live["cancelled"] = True
        return True, {"run_id": resolved, "status": "cancelled",
                      "kind": live.get("kind", "")}

    try:
        from clipwright.supervisor.tracker import get_tracker

        # worker tracker 是按 pipeline/task 分实例的：先查本任务的那张，再兜底全局
        for pid in ([str(task_id)] if task_id else []) + [""]:
            tracker = get_tracker(pid)
            if tracker.cancel(key) or tracker.cancel(resolved):
                return True, {"run_id": resolved, "status": "cancelled",
                              "via": "tracker", "task_id": pid}
    except Exception as exc:  # noqa: BLE001
        logger.warning("tracker 取消失败 %s: %s", key, exc)

    done = _RUNS.get(resolved)
    if done is not None:
        return False, {"error": f"run 已结束（{done.status}），不可取消",
                       "run_id": resolved}
    return False, {"error": f"子 agent 不可取消或不存在: {key}"}


def _mark_session_cancelled(
    task_id: str,
    subagent_id: str,
    *,
    run_id: str = "",
    kind: str = "stage",
    scene_id: str = "",
    workspace_root: str = "",
) -> None:
    """将子会话落盘为 cancelled 并广播 subagent_state_change。"""
    if not subagent_id:
        return
    try:
        from clipwright.services import subagent_session as _ss

        _ss.record_turn(
            task_id=task_id,
            subagent_id=subagent_id,
            run_id=run_id or f"run_{subagent_id}_cancelled",
            state="cancelled",
            workspace_root=workspace_root,
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning("写回子会话 cancelled 状态失败 %s/%s: %s", task_id, subagent_id, exc)
    try:
        from clipwright.services.task_events import emit

        emit(
            task_id,
            "subagent_state_change",
            f"父任务中止，级联取消子 Agent {subagent_id}",
            {
                "subagent_id": subagent_id,
                "run_id": run_id,
                "state": "cancelled",
                "kind": kind,
                "scene_id": scene_id,
            },
            span="subagent",
        )
    except Exception:  # noqa: BLE001
        pass


def cancel_for_task(task_id: str) -> list[str]:
    """KK-03 + R1-BE-1：同步取消某任务**所有仍在飞**的子协程（stage + scene + 复活会话）。

    返回被发出取消信号的 run_id / subagent_id 列表。
    """
    tid = str(task_id or "").strip()
    if not tid:
        return []
    cancelled: list[str] = []
    for run_id, live in list(_LIVE.items()):
        if str(live.get("task_id") or "") != tid:
            continue
        handle = live.get("task")
        try:
            if handle is not None and not handle.done():
                handle.cancel()
            live["cancelled"] = True
            cancelled.append(run_id)
            if live.get("subagent_id"):
                _mark_session_cancelled(
                    tid,
                    str(live["subagent_id"]),
                    run_id=run_id,
                    kind=str(live.get("kind") or "stage"),
                    scene_id=str(live.get("scene_id") or ""),
                    workspace_root=str(live.get("workspace_root") or ""),
                )
        except Exception as exc:  # noqa: BLE001 — 单个失败不影响其它子 run
            logger.warning("取消子 run 失败 %s/%s: %s", tid, run_id, exc)

    for entry in list((_ACTIVE_CHILD_TASKS.get(tid) or {}).values()):
        handle = entry.get("task")
        label = str(entry.get("run_id") or entry.get("subagent_id") or id(handle))
        try:
            if handle is not None and not handle.done():
                handle.cancel()
            if label not in cancelled:
                cancelled.append(label)
            if entry.get("subagent_id"):
                _mark_session_cancelled(
                    tid,
                    str(entry["subagent_id"]),
                    run_id=str(entry.get("run_id") or ""),
                    kind=str(entry.get("kind") or "scene"),
                    scene_id=str(entry.get("scene_id") or ""),
                    workspace_root=str(entry.get("workspace_root") or ""),
                )
        except Exception as exc:  # noqa: BLE001
            logger.warning("级联取消子协程失败 %s/%s: %s", tid, label, exc)

    if cancelled:
        logger.info("任务 %s 级联取消 %d 个在飞子协程: %s", tid, len(cancelled), cancelled)
    return cancelled


async def cancel_children(task_id: str, *, timeout_sec: float = 1.0) -> list[str]:
    """异步等待所有已登记子协程完成收敛（R1-BE-1 级联取消强一致保证）。"""
    tid = str(task_id or "").strip()
    if not tid:
        return []
    handles: list[asyncio.Task[Any]] = []
    for live in list(_LIVE.values()):
        if str(live.get("task_id") or "") == tid and live.get("task") is not None:
            handles.append(live["task"])
    for entry in list((_ACTIVE_CHILD_TASKS.get(tid) or {}).values()):
        if entry.get("task") is not None:
            handles.append(entry["task"])

    cancelled = cancel_for_task(tid)
    pending = [h for h in handles if not h.done()]
    if pending:
        done, still_pending = await asyncio.wait(pending, timeout=max(0.05, float(timeout_sec or 1.0)))
        for h in still_pending:
            if not h.done():
                h.cancel()
    return cancelled


def reset() -> None:
    for live in list(_LIVE.values()):
        task = live.get("task")
        try:
            if task is not None and not task.done():
                task.cancel()
        except Exception:  # noqa: BLE001
            pass
    for bucket in list(_ACTIVE_CHILD_TASKS.values()):
        for entry in list(bucket.values()):
            task = entry.get("task")
            try:
                if task is not None and not task.done():
                    task.cancel()
            except Exception:  # noqa: BLE001
                pass
    _LIVE.clear()
    _ACTIVE_CHILD_TASKS.clear()
    _ALIAS.clear()
    _RUNS.clear()
    _IDEM.clear()
    run_store.clear(memory_only=True)


def _next_attempt(task: Any, spec: RunSpec) -> int:
    """该任务该阶段的第几次执行（1 起）。序号由 RunStore 原子分配（重启不重号）。"""
    task_id = str(getattr(task, "id", "") or "")
    stage = str(spec.stage or "")
    if not task_id or not stage:
        return 1
    live_max = max([int(v.get("attempt") or 1) for v in _LIVE.values()
                    if str(v.get("task_id") or "") == task_id
                    and str(v.get("stage") or "") == stage] or [0])
    mem_max = max([int(r.attempt or 1) for r in _RUNS.values()
                   if r.task_id == task_id and r.stage == stage] or [0])
    return max(run_store.next_attempt(task_id, stage), mem_max + 1, live_max + 1)


async def run(spec: RunSpec, task: Any) -> AgentResult:
    """执行一次子 agent（唯一入口）。

    身份分两层：
    - `idem_key`：同一输入复用结果的幂等键（可重复）；
    - `run_id`：**每一次真实执行**的唯一记录 id。显式重放、降级重跑都必须拿新 id，
      否则新轨迹会挂在旧 run 上，或直接覆盖上一份失败记录。
    """
    task_id = str(getattr(task, "id", "") or "")
    base_id = spec.idem_key or f"run_{uuid.uuid4().hex[:10]}"
    cached = (
        (run_store.lookup_idem(task_id, spec.idem_key) or replay(spec.idem_key))
        if (spec.idem_key and not spec.refresh) else None
    )
    must_rerun = bool(
        spec.refresh or (cached is not None and cached.degradations)
    )
    run_id = f"{base_id}#r{uuid.uuid4().hex[:6]}" if must_rerun else base_id
    started = time.monotonic()
    trace_id = spec.trace_id or str(getattr(task, "id", "") or "")
    attempt = _next_attempt(task, spec)

    # 幂等：同一 idem_key 直接复用上次结果（阶段/调研同一条规则，不再各写一份）
    #
    # 例外（E2E 2026-10-30 实测踩到）：上次结果是 **degraded** 时不回放。主 agent 重派
    # 同一阶段的**唯一目的**就是修降级，回放旧字节会造出"重派成功"的假象
    # （同一份 sha256、弱动效依旧）。宁可多跑一次，也不能给假收据。
    if spec.idem_key and not spec.refresh and cached is not None:
        if cached.degradations:
            _emit_run(task, "agent_run_update",
                      f"{spec.kind}/{spec.stage or spec.role} → 上次有降级，重跑而不是回放",
                      detail={"run_id": run_id, "status": cached.status,
                              "replayed": False, "idem_key": spec.idem_key,
                              "degradations": len(cached.degradations)},
                      run_id=run_id, span="agent", trace_id=trace_id)
        else:
            cached.replayed = True
            _emit_run(task, "agent_run_update",
                      f"{spec.kind}/{spec.stage or spec.role} → 复用上次结果",
                      detail={"run_id": cached.run_id, "status": cached.status,
                              "replayed": True, "idem_key": spec.idem_key},
                      run_id=cached.run_id, span="agent", trace_id=trace_id)
            return cached

    # P2-49：熔断真正生效——同一（阶段, 模型）连续失败达阈值后，恢复期内直接拒绝派发。
    # 旧实现只记账不拦截（`is_open()` 全仓零调用），429 风暴下仍会一路撞同一 provider。
    from clipwright.services import circuit_breaker as _cb

    _bk_key = _cb.key_of(spec.stage or spec.role or spec.kind, spec.model)
    if _cb.is_open(_bk_key):
        result = _ra.build(
            run_id=run_id, kind=spec.kind, stage=spec.stage, role=spec.role,
            status="failed", attempt=attempt, task_id=str(getattr(task, "id", "") or ""),
            trace_id=trace_id,
            error=f"熔断中：{_bk_key} 连续失败，{_cb.RECOVERY_SEC}s 内拒绝派发",
            failure={"category": "circuit_open", "retryable": "retryable",
                     "blocking_point": "circuit_breaker", "evidence": []},
        )
        _record(result)
        _emit_run(task, "agent_run_end",
                  f"{spec.kind}/{spec.stage or spec.role} → failed（熔断）",
                  detail={"run_id": run_id, "status": "failed", "error": result.error},
                  run_id=run_id, span="agent", trace_id=trace_id)
        return result

    _emit_run(task, "agent_run_start", f"派出 {spec.kind}/{spec.stage or spec.role}",
              detail={"run_id": run_id, "kind": spec.kind, "stage": spec.stage,
                      "role": spec.role, "brief": spec.brief[:200],
                      "attempt": attempt,
                      "inputs": list((spec.inputs or {}).keys())},
              run_id=run_id, span="agent", trace_id=trace_id)
    # 拓扑：星型，深度固定 1（子 agent 不得再派）
    if int(spec.depth or 1) > 1:
        result = _ra.build(
            run_id=run_id, kind=spec.kind, stage=spec.stage, role=spec.role,
            status="refused", attempt=attempt, task_id=str(getattr(task, "id", "") or ""),
            trace_id=trace_id,
            error="子 agent 不得再派子 agent（星型拓扑，深度固定 1）",
            failure={"category": "policy_refused", "retryable": "permanent",
                     "blocking_point": "depth>1", "evidence": []},
        )
        _record(result)
        return result

    try:
        # 把真正的执行放进 asyncio.Task 并登记句柄：取消要有东西可取消。
        # 旧实现只把 run_id 交给 supervisor tracker，而阶段 run 不在那张表里
        # ——"取消契约"于是写着有、实际永远返回不可取消。
        handle = asyncio.ensure_future(_dispatch(spec, task, run_id, trace_id))
        _LIVE[run_id] = {
            "task": handle, "kind": spec.kind,
            "task_id": str(getattr(task, "id", "") or ""),
            "parent_run_id": str(spec.parent_run_id or ""),
            "team_id": str(spec.team_id or ""),
            "scene_id": str(spec.scene_id or ""),
            "subagent_id": str(spec.subagent_id or ""),
            "quota": dict(spec.quota or {}),
            "stage": spec.stage, "role": spec.role,
            "attempt": attempt,
        }
        register_child_task(
            str(getattr(task, "id", "") or ""),
            handle,
            run_id=run_id,
            subagent_id=str(spec.subagent_id or ""),
            kind=spec.kind,
            scene_id=str(spec.scene_id or ""),
        )
        _bind_alias(spec.idem_key, run_id)
        try:
            result = await handle
        except asyncio.CancelledError:
            result = _ra.build(
                run_id=run_id, kind=spec.kind, stage=spec.stage, role=spec.role,
                status="cancelled", attempt=attempt, task_id=str(getattr(task, "id", "") or ""),
                trace_id=trace_id, error="子 agent 已被取消",
                failure={"category": "cancelled", "retryable": "permanent",
                         "blocking_point": "人工取消", "evidence": []},
            )
            # P1-19：取消打断的是协程，在飞的 provider 线程可能仍跑完并计费。
            # 结果一律弃用（不写回 timeline），但必须留一条 wasted_call 痕迹，
            # 否则「取消了还在烧钱」在轨迹里完全不可见。
            _emit_run(task, "agent_run_update",
                      f"{spec.kind}/{spec.stage or spec.role} → 已取消，在飞调用结果弃用",
                      detail={"run_id": run_id, "status": "cancelled",
                              "wasted_call": True, "reason": "cancelled_in_flight"},
                      run_id=run_id, span="agent", trace_id=trace_id)
        finally:
            _LIVE.pop(run_id, None)
            unregister_child_task(str(getattr(task, "id", "") or ""), handle)
        # 上游真实 subagent_id 也登记成别名，旧的 cancel_subagent(subagent_id=…) 才能取消
        if result.outputs.get("subagent_id"):
            _bind_alias(str(result.outputs["subagent_id"]), run_id)
    except Exception as exc:  # noqa: BLE001 — 派发异常也要结构化返回
        logger.warning("agent_run 失败 %s/%s: %s", spec.kind, spec.stage, exc)
        _cat = str(getattr(exc, "category", "") or "internal_defect")
        result = _ra.build(
            run_id=run_id, kind=spec.kind, stage=spec.stage, role=spec.role,
            status="failed", attempt=attempt, task_id=str(getattr(task, "id", "") or ""),
            trace_id=trace_id, error=f"{type(exc).__name__}: {exc}",
            failure={"category": _cat,
                     "retryable": "retry_same" if _cat == "provider_error" else "needs_human",
                     "blocking_point": str(exc)[:200], "evidence": []},
        )
    result.duration_ms = result.duration_ms or int((time.monotonic() - started) * 1000)
    # 这里是真实执行的收敛点：attempt 由运行时统一编号，
    # 各 adapter 的默认值（恒为 1）不能覆盖它。
    result.attempt = int(attempt)
    if spec.parent_run_id and not result.parent_run_id:
        result.parent_run_id = spec.parent_run_id
    if spec.team_id and not result.team_id:
        result.team_id = spec.team_id
    if spec.scene_id and not result.scene_id:
        result.scene_id = spec.scene_id
    if spec.quota and not result.quota:
        result.quota = dict(spec.quota)
    # B10：落一份派发快照，显式重放按原 stage/brief/inputs/路由重跑
    try:
        result.details.setdefault("spec", spec.model_dump(mode="json"))
    except Exception:  # noqa: BLE001 — 快照失败不影响结果
        pass
    _record(result)
    if result.status == "needs":
        # 等人工审核：既不是成功也不是失败，用 update 事件让前端显示"卡在哪"
        review = (result.failure or {}).get("review") or {}
        _emit_run(task, "agent_run_update",
                  f"{spec.kind}/{result.stage or result.role} → 等待人工审核",
                  detail={"run_id": result.run_id, "status": "needs_review",
                          "risk": review.get("risk"),
                          "reasons": review.get("reasons") or []},
                  run_id=result.run_id, span="agent", trace_id=trace_id)
    _after_run(result, spec, task)
    # 结束事件是前端详情/筹码的**唯一**数据源：字段必须与 AgentResult 同形，
    # 不能只发 failure.category（那会让前端看到空白的“失败原因”和永远为空的缺输入）。
    _emit_run(task, "agent_run_end",
              f"{spec.kind}/{result.stage or result.role} → {result.status}",
              detail={"run_id": result.run_id, "status": result.status,
                      "attempt": result.attempt,
                      "summary": result.summary[:300], "cost_usd": result.cost_usd,
                      "duration_ms": result.duration_ms,
                      "report_path": result.report_path,
                      "tool_calls_path": result.tool_calls_path,
                      "degradations": len(result.degradations or []),
                      "failure": result.failure,
                      "needs": [n.model_dump(mode="json") if hasattr(n, "model_dump")
                                else dict(n) for n in (result.needs or [])]},
              run_id=result.run_id, span="agent", trace_id=trace_id)
    if not result.brief and spec.brief:
        result.brief = spec.brief
    if spec.idem_key and result.status in ("ok", "degraded"):
        if len(_IDEM) >= _MAX_IDEM:
            _IDEM.pop(next(iter(_IDEM)))
        _IDEM[spec.idem_key] = result.model_copy(deep=True)
        # 持久化幂等索引（task scope）：重启后同 idem_key 仍能回放
        run_store.bind_idem(str(getattr(task, "id", "") or ""),
                            spec.idem_key, result.run_id)
    return result


async def _dispatch(spec: RunSpec, task: Any, run_id: str,
                    trace_id: str) -> AgentResult:
    if spec.kind == "stage":
        return await _run_stage(spec, task, run_id, trace_id)
    return await _run_research(spec, task, run_id, trace_id)


def _emit_run(task: Any, event_type: str, message: str, *, detail: dict[str, Any],
              run_id: str, span: str, trace_id: str) -> None:
    """统一的 run 事件（阶段与调研同一组 `agent_run_*`，前端只需认这一种）。"""
    try:
        from clipwright.services.task_events import emit

        emit(str(getattr(task, "id", "") or trace_id), event_type, message, detail,
             trace_id=trace_id, run_id=run_id, span=span)
    except Exception as exc:  # noqa: BLE001 — 事件写失败不能带崩派发
        logger.warning("agent_run 事件写入失败 %s: %s", event_type, exc)


def _after_run(result: AgentResult, spec: RunSpec, task: Any) -> None:
    """run 结束后的统一记账：指标 + 情景记忆（失败也不能跳过）。

    放在这里而不是各 adapter 里：阶段与调研必须用同一套口径，否则"成本条"
    与"失败率"永远对不上。
    """
    task_id = str(getattr(task, "id", "") or spec.trace_id)
    try:
        from clipwright.services import evaluation

        evaluation.record_run(
            task_id=task_id, run_id=result.run_id, kind=result.kind,
            status=result.status,
            tool_calls=int(result.tool_calls_total or len(result.tool_calls)),
            duration_ms=result.duration_ms, cost_usd=result.cost_usd,
            provider=result.provider, model=result.model,
            extra={"stage": result.stage, "role": result.role,
                   "tokens": result.tokens,
                   "terminal_reason": result.terminal_reason,
                   "attempt": result.attempt,
                   "needs": len(result.needs or []),
                   "report_state": result.report_state,
                   "trace_state": result.trace_state,
                   "failure": (result.failure or {}).get("category")},
        )
    except Exception as exc:  # noqa: BLE001 — 记账失败不影响返回
        logger.warning("metrics 记账失败 %s: %s", result.run_id, exc)
    try:
        from clipwright.services import circuit_breaker

        key = result.stage or result.role or result.kind
        if result.status in ("ok", "degraded"):
            circuit_breaker.record_success(key)
        elif result.status in ("failed", "refused"):
            circuit_breaker.record_failure(key)
    except Exception as exc:  # noqa: BLE001 — 熔断记账失败不影响返回
        logger.warning("熔断记账失败 %s: %s", result.run_id, exc)
    try:
        from clipwright.services import memory

        memory.remember(
            f"{result.kind}/{result.stage or result.role} → {result.status}："
            f"{result.summary or result.error or '（无结论）'}",
            task_id=task_id, layer="episodic",
            kind="outcome" if result.status in ("ok", "degraded") else "failure",
            provenance={"source": "agent_run", "run_id": result.run_id,
                        "ref": result.report_path or ""},
            tags=[result.kind, result.stage or result.role],
            pinned=result.status not in ("ok", "degraded"),
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning("episodic 写入失败 %s: %s", result.run_id, exc)


async def _run_stage(spec: RunSpec, task: Any, run_id: str, trace_id: str) -> AgentResult:
    """薄转发：阶段领域执行与 AgentResult 组装都在 `services.stage_adapter`。"""
    from clipwright.services import stage_adapter

    return await stage_adapter.run_stage(spec, task, run_id, trace_id)


async def _run_research(spec: RunSpec, task: Any, run_id: str, trace_id: str) -> AgentResult:
    from types import SimpleNamespace

    from clipwright.supervisor.spawn import SpawnError, spawn_subagent

    try:
        allowed_tools = enforce_tool_policy(spec)
    except RunRefused as exc:
        return _ra.build(
            run_id=run_id, kind="research", role=spec.role, status="refused",
            error=str(exc),
            failure={"category": exc.category, "retryable": "needs_human",
                     "blocking_point": str(exc)[:200], "evidence": []},
        )

    _task_extra = dict(getattr(getattr(task, "request", None), "extra", {}) or {})
    ctx = SimpleNamespace(
        pipeline_id=trace_id or getattr(task, "id", ""),
        # research worker 也走同一套工作区解析；丢了这个 root，read_file/list_dir
        # 只能按 CWD 解析，最终被 assert_allowed_path 拒绝（2026-11-22 实机）。
        extra_params={
            "workspace_root": str(_task_extra.get("workspace_root") or ""),
            "project_id": str(
                _task_extra.get("workspace_project_id") or _task_extra.get("project_id") or ""
            ),
        },
    )
    try:
        res = await spawn_subagent(
            ctx,
            role=spec.role or "调研员",
            system_prompt=spec.brief,
            tools=allowed_tools,
            provider=spec.provider,
            model=spec.model,
            timeout_sec=float(spec.timeout_sec or 60.0),
            max_turns=int(spec.max_turns or 5),
        )
    except SpawnError as exc:
        return _ra.build(
            run_id=run_id, kind="research", role=spec.role, status="refused",
            error=str(exc),
            failure={"category": "spawn_rejected", "retryable": "needs_human",
                     "blocking_point": str(exc)[:200], "evidence": []},
        )
    raw = str(res.get("status") or "")
    review = dict(res.get("review") or {})
    if raw == "pending_review":
        return _ra.build(
            run_id=run_id, kind="research",
            task_id=str(getattr(task, "id", "") or ""), trace_id=trace_id,
            role=spec.role, status="needs",
            summary="等待人工审核（带执行权限的子代理必须先过审核门）",
            outputs={"review": review, "worker_id": res.get("worker_id")},
            tokens=int(res.get("tokens") or 0),
            tool_calls=list(res.get("tool_calls") or []),
            cost_usd=res.get("cost_usd"), cost_unknown=res.get("cost_usd") is None,
            duration_ms=int(res.get("duration_ms") or 0),
            needs=[{"field": "review", "why": "等待人工审核（带执行权限的子代理）",
                    "from_stage": "human", "resolution": "human"}],
            failure={"category": "needs_review", "retryable": "needs_human",
                     "blocking_point": "等待人工审核", "evidence": [],
                     "review": review},
        )
    failure = res.get("failure")
    status = "failed" if failure else {"done": "ok", "failed": "failed"}.get(raw, "failed")
    return _ra.build(
        run_id=run_id, kind="research",
        task_id=str(getattr(task, "id", "") or ""), trace_id=trace_id,
        role=spec.role, status=status,  # type: ignore[arg-type]
        summary=str(res.get("output") or "")[:800],
        outputs={"conclusion": str(res.get("output") or "")[:2000],
                 "subagent_id": str(res.get("subagent_id") or "")},
        tool_calls=list(res.get("tool_calls") or []),
        tokens=int(res.get("tokens") or 0),
        cost_usd=res.get("cost_usd"), cost_unknown=res.get("cost_usd") is None,
        duration_ms=int(res.get("duration_ms") or 0),
        failure=failure,
        error=str(res.get("error") or ""),
    )


__all__ = ["EXEC_TOOLS", "READONLY_TOOLS", "RunRefused", "cancel",
           "enforce_tool_policy", "get_run", "inspect", "list_runs", "replay",
           "reset", "run"]

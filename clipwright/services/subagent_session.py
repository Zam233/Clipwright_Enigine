"""通用 Subagent 持久会话与复活引擎（M2-BE-1）。

面向所有子 Agent（`stage` / `research` / `scene`）提供统一的持久会话抽象：
1. 双层身份：`subagent_id`（长生命周期会话）vs `run_id`（单次执行，递增 attempt）；
2. 无截断落盘：`workspace/subagents/<subagent_id>/{session.json, messages.jsonl, output_full.md, result_latest.json, state.json}`；
3. 全量读取：`get_subagent_full()` 返回完整未截断输出正文、历史轮次与分页对话轨迹；
4. 通用复活：`revive_and_send()` 校验任务归属 → 单会话互斥锁 → 恢复对话与权限边界（禁止提权）→ 追加新提示词继续工作 → 再次休眠（`idle`）。
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Awaitable, Callable, Optional

from clipwright.config import logger
from clipwright.schema.run import RunKind, SubagentSessionMeta, SubagentSessionState

#: 单次送入模型的历史字符软上限（超过时仅压缩送给模型的副本；磁盘 messages.jsonl 永不截断）
DEFAULT_HISTORY_COMPACT_CHARS = 80_000
#: 单条结果内联输出阈值（超限时仍保留全文于 output_full.md，并附路径/hash 供全文读取）
DEFAULT_INLINE_OUTPUT_CHARS = 32_768

_FILE_LOCK = threading.RLock()
_SESSION_LOCKS: dict[str, asyncio.Lock] = {}


def _get_async_lock(key: str) -> asyncio.Lock:
    lock = _SESSION_LOCKS.get(key)
    if lock is None:
        lock = asyncio.Lock()
        _SESSION_LOCKS[key] = lock
    return lock


def _safe_token(raw: str, default_prefix: str = "sa") -> str:
    cleaned = "".join(ch if ch.isalnum() or ch in ("-", "_") else "_" for ch in str(raw or "").strip())
    cleaned = cleaned.strip("_")[:64]
    return cleaned or f"{default_prefix}_{uuid.uuid4().hex[:10]}"


def _base_dir(task_id: str, workspace_root: str = "") -> Path:
    if workspace_root and Path(workspace_root).is_dir():
        return Path(workspace_root) / "subagents"
    if task_id:
        try:
            from clipwright.services.workspace import Workspace

            ws = Workspace(task_id)
            if ws.exists:
                return ws.dirs().root / "subagents"
        except Exception:  # noqa: BLE001
            pass
    return Path("data") / "subagents" / _safe_token(task_id or "default", "task")


def _session_dir(task_id: str, subagent_id: str, workspace_root: str = "") -> Path:
    return _base_dir(task_id, workspace_root) / _safe_token(subagent_id, "sa")


def _atomic_write_text(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".part")
    tmp.write_text(content, encoding="utf-8")
    os.replace(tmp, path)


def _atomic_write_json(path: Path, data: Any) -> None:
    _atomic_write_text(path, json.dumps(data, ensure_ascii=False, indent=2))


def _append_jsonl(path: Path, records: list[dict[str, Any]]) -> None:
    if not records:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as fh:
        for rec in records:
            fh.write(json.dumps(rec, ensure_ascii=False) + "\n")


def _read_jsonl(path: Path) -> list[dict[str, Any]]:
    if not path.is_file():
        return []
    out: list[dict[str, Any]] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
            if isinstance(obj, dict):
                out.append(obj)
        except Exception:  # noqa: BLE001
            continue
    return out


def _read_meta(sdir: Path) -> Optional[SubagentSessionMeta]:
    p = sdir / "session.json"
    if not p.is_file():
        return None
    try:
        return SubagentSessionMeta.model_validate(json.loads(p.read_text(encoding="utf-8")))
    except Exception as exc:  # noqa: BLE001
        logger.warning("读取 subagent session.json 失败 %s: %s", p, exc)
        return None


def resolve_subagent_id(
    task_id: str,
    target_id: str,
    *,
    workspace_root: str = "",
) -> Optional[str]:
    """按 `subagent_id` 或唯一别名（如 `scene:A08` / `stage:edit`）解析出归属本任务的 `subagent_id`。"""
    key = str(target_id or "").strip()
    if not key:
        return None
    base = _base_dir(task_id, workspace_root)
    direct = base / _safe_token(key, "sa")
    meta = _read_meta(direct)
    if meta is not None and meta.task_id == str(task_id):
        return meta.subagent_id
    if not base.is_dir():
        return None
    for child in sorted(base.iterdir()):
        if not child.is_dir():
            continue
        m = _read_meta(child)
        if m is None or m.task_id != str(task_id):
            continue
        if m.subagent_id == key or key in (m.aliases or []):
            return m.subagent_id
        if m.scene_id and key in (m.scene_id, f"scene:{m.scene_id}"):
            return m.subagent_id
    return None


def create_or_get_session(
    *,
    task_id: str,
    kind: RunKind,
    role: str = "",
    stage: str = "",
    scene_id: str = "",
    parent_run_id: str = "",
    team_id: str = "",
    quota: Optional[dict[str, Any]] = None,
    subagent_id: str = "",
    aliases: Optional[list[str]] = None,
    tools: Optional[list[str]] = None,
    provider: str = "",
    model: str = "",
    system_prompt: str = "",
    workspace_root: str = "",
) -> SubagentSessionMeta:
    """创建或复用一个持久 Subagent 会话。"""
    tid = str(task_id or "").strip()
    if not tid:
        raise ValueError("task_id 不能为空")

    with _FILE_LOCK:
        existing_id = resolve_subagent_id(tid, subagent_id, workspace_root=workspace_root) if subagent_id else None
        if not existing_id and aliases:
            for al in aliases:
                existing_id = resolve_subagent_id(tid, al, workspace_root=workspace_root)
                if existing_id:
                    break
        if existing_id:
            meta = _read_meta(_session_dir(tid, existing_id, workspace_root))
            if meta is not None:
                return meta

        sid = _safe_token(subagent_id, "sa") if subagent_id else f"sa_{uuid.uuid4().hex[:12]}"
        alias_list = list(dict.fromkeys([a.strip() for a in (aliases or []) if str(a or "").strip()]))
        if scene_id and f"scene:{scene_id}" not in alias_list:
            alias_list.append(f"scene:{scene_id}")
        if stage and f"stage:{stage}" not in alias_list:
            alias_list.append(f"stage:{stage}")

        now = round(time.time(), 3)
        meta = SubagentSessionMeta(
            subagent_id=sid,
            task_id=tid,
            kind=kind,
            role=str(role or stage or scene_id or kind)[:80],
            stage=str(stage or ""),
            scene_id=str(scene_id or ""),
            parent_run_id=str(parent_run_id or ""),
            team_id=str(team_id or ""),
            quota=dict(quota or {}),
            aliases=alias_list,
            tools=list(dict.fromkeys(str(t).strip() for t in (tools or []) if str(t).strip())),
            provider=str(provider or ""),
            model=str(model or ""),
            state="running",
            created_at=now,
            updated_at=now,
        )
        sdir = _session_dir(tid, sid, workspace_root)
        _atomic_write_json(sdir / "session.json", meta.model_dump(mode="json"))
        if system_prompt:
            _append_jsonl(
                sdir / "messages.jsonl",
                [{"role": "system", "content": system_prompt, "ts": now}],
            )
        if not (sdir / "state.json").is_file():
            _atomic_write_json(sdir / "state.json", {})
        return meta


def record_turn(
    *,
    task_id: str,
    subagent_id: str,
    run_id: str,
    user_prompt: str = "",
    assistant_output: str = "",
    extra_messages: Optional[list[dict[str, Any]]] = None,
    result_dict: Optional[dict[str, Any]] = None,
    state: SubagentSessionState = "idle",
    cost_usd: float = 0.0,
    state_patch: Optional[dict[str, Any]] = None,
    workspace_root: str = "",
) -> SubagentSessionMeta:
    """无截断落盘单轮对话、完整输出 `output_full.md` 与会话状态。"""
    tid = str(task_id or "").strip()
    sdir = _session_dir(tid, subagent_id, workspace_root)
    now = round(time.time(), 3)
    with _FILE_LOCK:
        meta = _read_meta(sdir)
        if meta is None:
            meta = create_or_get_session(
                task_id=tid, kind="stage", subagent_id=subagent_id, workspace_root=workspace_root,
            )
        if meta.task_id != tid:
            raise PermissionError(f"subagent {subagent_id} 不属于任务 {tid}")

        # 1. 完整未截断输出写盘（绝不截断！）
        full_text = str(assistant_output or "")
        out_path = sdir / "output_full.md"
        _atomic_write_text(out_path, full_text)
        out_bytes = len(full_text.encode("utf-8"))
        out_sha = hashlib.sha256(full_text.encode("utf-8")).hexdigest()

        # 计算工作区相对路径（若落在工作区内）
        rel_path = str(out_path)
        if workspace_root:
            try:
                rel_path = str(out_path.relative_to(Path(workspace_root))).replace("\\", "/")
            except ValueError:
                rel_path = str(out_path)

        # 2. 追加完整多轮消息轨迹
        new_msgs: list[dict[str, Any]] = []
        if user_prompt:
            new_msgs.append({"role": "user", "content": user_prompt, "run_id": run_id, "ts": now})
        if extra_messages:
            for msg in extra_messages:
                if isinstance(msg, dict):
                    new_msgs.append({**msg, "run_id": run_id, "ts": msg.get("ts", now)})
        if full_text:
            new_msgs.append({"role": "assistant", "content": full_text, "run_id": run_id, "ts": now})
        _append_jsonl(sdir / "messages.jsonl", new_msgs)

        # 3. 更新局部结构化状态
        if state_patch:
            cur_state: dict[str, Any] = {}
            sp = sdir / "state.json"
            if sp.is_file():
                try:
                    cur_state = json.loads(sp.read_text(encoding="utf-8"))
                except Exception:  # noqa: BLE001
                    cur_state = {}
            cur_state.update(state_patch)
            _atomic_write_json(sp, cur_state)

        # 4. 保存最新完整结果对象
        if result_dict is not None:
            _atomic_write_json(sdir / "result_latest.json", result_dict)

        # 5. 更新元数据
        run_ids = list(meta.run_ids)
        if run_id and run_id not in run_ids:
            run_ids.append(run_id)
        updated = meta.model_copy(update={
            "state": state,
            "latest_run_id": run_id or meta.latest_run_id,
            "run_ids": run_ids,
            "total_attempts": max(meta.total_attempts + (1 if run_id else 0), len(run_ids)),
            "total_cost_usd": round(float(meta.total_cost_usd) + max(0.0, float(cost_usd or 0.0)), 6),
            "output_full_path": rel_path,
            "output_bytes": out_bytes,
            "output_sha256": out_sha,
            "updated_at": now,
        })
        _atomic_write_json(sdir / "session.json", updated.model_dump(mode="json"))
        return updated


def list_subagents(task_id: str, *, workspace_root: str = "") -> list[dict[str, Any]]:
    """列出某任务创建的全部持久 Subagent（含休眠 idle / 运行 running 状态）。"""
    tid = str(task_id or "").strip()
    base = _base_dir(tid, workspace_root)
    if not base.is_dir():
        return []
    rows: list[dict[str, Any]] = []
    for child in sorted(base.iterdir()):
        if not child.is_dir():
            continue
        meta = _read_meta(child)
        if meta is None or meta.task_id != tid:
            continue
        rows.append(meta.model_dump(mode="json"))
    rows.sort(key=lambda r: float(r.get("created_at") or 0.0))
    return rows


def get_subagent_full(
    task_id: str,
    target_id: str,
    *,
    include_messages: bool = False,
    message_offset: int = 0,
    message_limit: int = 100,
    workspace_root: str = "",
) -> Optional[dict[str, Any]]:
    """获取单个 Subagent 的**全部无截断信息**（严格校验 task_id 归属）。"""
    tid = str(task_id or "").strip()
    sid = resolve_subagent_id(tid, target_id, workspace_root=workspace_root)
    if not sid:
        return None
    sdir = _session_dir(tid, sid, workspace_root)
    meta = _read_meta(sdir)
    if meta is None or meta.task_id != tid:
        return None

    output_full = ""
    out_p = sdir / "output_full.md"
    if out_p.is_file():
        output_full = out_p.read_text(encoding="utf-8")

    result_latest: dict[str, Any] = {}
    res_p = sdir / "result_latest.json"
    if res_p.is_file():
        try:
            result_latest = json.loads(res_p.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            result_latest = {}

    state_data: dict[str, Any] = {}
    st_p = sdir / "state.json"
    if st_p.is_file():
        try:
            state_data = json.loads(st_p.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            state_data = {}

    payload: dict[str, Any] = {
        "session": meta.model_dump(mode="json"),
        "output_full": output_full,
        "output_bytes": len(output_full.encode("utf-8")),
        "result_latest": result_latest,
        "state": state_data,
    }
    if include_messages:
        all_msgs = _read_jsonl(sdir / "messages.jsonl")
        start = max(0, int(message_offset or 0))
        limit = max(1, min(int(message_limit or 100), 500))
        payload["messages_total"] = len(all_msgs)
        payload["messages_offset"] = start
        payload["messages"] = all_msgs[start : start + limit]
    return payload


def compact_history_for_model(
    messages: list[dict[str, Any]],
    *,
    max_chars: int = DEFAULT_HISTORY_COMPACT_CHARS,
    keep_tail: int = 8,
) -> list[dict[str, Any]]:
    """送入模型前的确定性尾部保真压缩（绝不修改磁盘原始 messages.jsonl）。"""
    total = sum(len(str(m.get("content") or "")) for m in messages)
    if total <= max_chars or len(messages) <= keep_tail + 1:
        return list(messages)
    head_sys = [m for m in messages[:2] if m.get("role") == "system"]
    tail = messages[-keep_tail:]
    middle = messages[len(head_sys) : max(len(head_sys), len(messages) - keep_tail)]
    digest_lines = [
        f"- [{m.get('role')}] {str(m.get('content') or '')[:160].replace(chr(10), ' ')}"
        for m in middle[-20:]
    ]
    summary_msg = {
        "role": "system",
        "content": (
            f"（较早的 {len(middle)} 条历史对话已压缩摘要，完整记录仍在工作区 messages.jsonl）\n"
            + "\n".join(digest_lines)
        ),
    }
    return [*head_sys, summary_msg, *tail]


ReviveExecutor = Callable[
    [SubagentSessionMeta, list[dict[str, Any]], dict[str, Any], str, list[str]],
    Awaitable[dict[str, Any]],
]


async def revive_and_send(
    *,
    task_id: str,
    target_id: str,
    message: str,
    attachments: Optional[list[str]] = None,
    budget_delta: Optional[float] = None,
    requested_tools: Optional[list[str]] = None,
    executor: Optional[ReviveExecutor] = None,
    workspace_root: str = "",
) -> dict[str, Any]:
    """通用 Subagent 复活主入口（M2-BE-1 + R1-BE-1 权限硬约束与级联取消登记）。

    校验归属 → 单会话互斥锁 → 加载完整历史与权限边界（禁止复活提权）→ 分配独立 `run_id` 与递增 `attempt`
    → 唤醒执行（登记父级联取消）→ 无截断落盘并回到 `idle` 休眠态。
    """
    tid = str(task_id or "").strip()
    body = str(message or "").strip()
    if not tid or not body:
        raise ValueError("task_id 与 message 均不能为空")

    sid = resolve_subagent_id(tid, target_id, workspace_root=workspace_root)
    if not sid:
        raise KeyError(f"任务 {tid} 下不存在子 Agent: {target_id}")

    lock = _get_async_lock(f"{tid}:{sid}")
    async with lock:
        sdir = _session_dir(tid, sid, workspace_root)
        meta = _read_meta(sdir)
        if meta is None or meta.task_id != tid:
            raise PermissionError(f"无权访问子 Agent {target_id}（归属不匹配）")

        # R1-BE-1：复活期硬校验工具白名单，禁止扩大初始 tools 或越权调用 forbidden_tools
        if requested_tools:
            from clipwright.services.subagent_policy import assert_tool_permitted

            role_key = meta.stage or meta.role or meta.kind
            for tname in requested_tools:
                assert_tool_permitted(
                    role_key,
                    str(tname),
                    initial_whitelist=meta.tools if meta.tools else None,
                )

        prev_run_id = meta.latest_run_id
        new_run_id = f"run_{uuid.uuid4().hex[:12]}"
        next_attempt = meta.total_attempts + 1

        # 标记进入 running 并广播状态变更
        with _FILE_LOCK:
            running_meta = meta.model_copy(update={
                "state": "running",
                "updated_at": round(time.time(), 3),
            })
            _atomic_write_json(sdir / "session.json", running_meta.model_dump(mode="json"))

        try:
            from clipwright.services.task_events import emit

            emit(
                tid,
                "subagent_state_change",
                f"复活子 Agent {meta.role or sid}（第 {next_attempt} 轮）",
                {
                    "subagent_id": sid,
                    "run_id": new_run_id,
                    "prev_run_id": prev_run_id,
                    "attempt": next_attempt,
                    "state": "running",
                    "kind": meta.kind,
                    "scene_id": meta.scene_id,
                },
                span="subagent",
            )
        except Exception:  # noqa: BLE001
            pass

        raw_history = _read_jsonl(sdir / "messages.jsonl")
        model_history = compact_history_for_model(raw_history)
        cur_state: dict[str, Any] = {}
        if (sdir / "state.json").is_file():
            try:
                cur_state = json.loads((sdir / "state.json").read_text(encoding="utf-8"))
            except Exception:  # noqa: BLE001
                cur_state = {}

        att_list = [str(a).strip() for a in (attachments or []) if str(a or "").strip()]
        cur_task = asyncio.current_task()
        if cur_task is not None:
            try:
                from clipwright.services import agent_run as _agent_run

                _agent_run.register_child_task(
                    tid,
                    cur_task,
                    run_id=new_run_id,
                    subagent_id=sid,
                    kind=meta.kind,
                    scene_id=meta.scene_id,
                    workspace_root=workspace_root,
                )
            except Exception:  # noqa: BLE001
                pass
        try:
            if executor is None:
                raise RuntimeError("未提供子 Agent 复活执行器")
            exec_res = await executor(running_meta, model_history, cur_state, body, att_list)
            output_text = str(exec_res.get("output") or exec_res.get("summary") or "")
            cost = float(exec_res.get("cost_usd") or 0.0)
            status_val = str(exec_res.get("status") or "ok")
            next_state: SubagentSessionState = "failed" if status_val in ("failed", "error") else "idle"

            full_result = {
                **exec_res,
                "subagent_id": sid,
                "run_id": new_run_id,
                "prev_run_id": prev_run_id,
                "attempt": next_attempt,
                "task_id": tid,
                "output": output_text,
            }
            updated_meta = record_turn(
                task_id=tid,
                subagent_id=sid,
                run_id=new_run_id,
                user_prompt=body if not att_list else f"{body}\n[attachments: {', '.join(att_list)}]",
                assistant_output=output_text,
                extra_messages=exec_res.get("extra_messages") if isinstance(exec_res.get("extra_messages"), list) else None,
                result_dict=full_result,
                state=next_state,
                cost_usd=cost,
                state_patch=exec_res.get("state_patch") if isinstance(exec_res.get("state_patch"), dict) else None,
                workspace_root=workspace_root,
            )
            full_result["output_full_path"] = updated_meta.output_full_path
            full_result["output_bytes"] = updated_meta.output_bytes
            full_result["output_sha256"] = updated_meta.output_sha256

            try:
                from clipwright.services.task_events import emit

                emit(
                    tid,
                    "subagent_state_change",
                    f"子 Agent {meta.role or sid} 完成第 {next_attempt} 轮，已休眠待命",
                    {
                        "subagent_id": sid,
                        "run_id": new_run_id,
                        "prev_run_id": prev_run_id,
                        "attempt": next_attempt,
                        "state": next_state,
                        "kind": meta.kind,
                        "scene_id": meta.scene_id,
                        "cost_usd": cost,
                        "output_bytes": updated_meta.output_bytes,
                    },
                    span="subagent",
                )
            except Exception:  # noqa: BLE001
                pass
            return full_result
        except asyncio.CancelledError:
            record_turn(
                task_id=tid,
                subagent_id=sid,
                run_id=new_run_id,
                user_prompt=body,
                assistant_output="",
                state="cancelled",
                workspace_root=workspace_root,
            )
            try:
                from clipwright.services.task_events import emit

                emit(
                    tid,
                    "subagent_state_change",
                    f"子 Agent {meta.role or sid} 已被取消",
                    {
                        "subagent_id": sid,
                        "run_id": new_run_id,
                        "prev_run_id": prev_run_id,
                        "attempt": next_attempt,
                        "state": "cancelled",
                        "kind": meta.kind,
                        "scene_id": meta.scene_id,
                    },
                    span="subagent",
                )
            except Exception:  # noqa: BLE001
                pass
            raise
        except Exception as exc:
            err_msg = f"复活执行失败: {exc}"
            record_turn(
                task_id=tid,
                subagent_id=sid,
                run_id=new_run_id,
                user_prompt=body,
                assistant_output=err_msg,
                result_dict={"status": "failed", "error": err_msg, "subagent_id": sid, "run_id": new_run_id},
                state="failed",
                workspace_root=workspace_root,
            )
            raise
        finally:
            if cur_task is not None:
                try:
                    from clipwright.services import agent_run as _agent_run

                    _agent_run.unregister_child_task(tid, cur_task)
                except Exception:  # noqa: BLE001
                    pass

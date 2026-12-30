"""任务收尾把成片时间线写回「发起它的项目」（E2E 2026-10-29）。

背景：`POST /api/requirements/proceed` 请求体里带着 `project_id`，字段注释写着
"管线完成后把 final_timeline 保存到该项目（防止内存结果 60s 清理后丢失）"，但
**Task 路径（主 Agent）从未实现这一跳**：

- 任务跑完，黑板里有 `final_timeline`（实测 art_46e831df：6 轨 / 503 片段 / 702.3s）；
- 项目 `proj_xxx` 的时间线仍是 0 轨（`updated_at` 停在 proceed 之前）；
- 前端导出页按钮因 `timeline.tracks.length === 0` 恒禁用 → 用户拿到"成片时间线已落地"
  的汇报，却没有任何地方能打开或渲染它。

`POST /api/task/{task_id}/to-project` 只能**新建**一个项目，救不了"从已有项目发起"的
场景（用户会得到两个项目：一个空的原项目 + 一个新建的）。所以这里补上回写。

约定：
- 只写 `timeline` 一个键（`ProjectManager.save` 是合并语义，其余字段不动）；
- 时间线可能是黑板里的 dict，也可能是落盘指针 `{path, sha256, bytes}` → 统一解析；
- 任何失败只记日志，绝不把已经成功的任务拖成失败。
"""

from __future__ import annotations

import hashlib
import json
import time
from pathlib import Path
from typing import Any, Optional

from clipwright.config import logger


def _signature(timeline: Any) -> str:
    """时间线内容指纹（只算 tracks，键序稳定）。

    为什么要指纹而不是"来源标记"：中间回写必须区分两种情况——
    ① 项目里这份时间线**就是我们写的**（可以继续覆盖，越写越完整）；
    ② 用户在编辑器里**自己改过**（绝不能覆盖）。
    旧实现用 `metadata.source == f"task:{id}"` 判断，但**从来没有人写过这个标记**，
    于是项目一旦有轨道（第一次回写之后）就永远跳过 → 时间轴只在第一次更新，
    之后直到任务结束都不再动（"实时同步"实际是坏的）。
    指纹写在 `metadata.agent_sig`，任何任务都能比对：与当前内容一致 = 没人动过。
    """
    tracks = (timeline or {}).get("tracks") if isinstance(timeline, dict) else None
    try:
        body = json.dumps(tracks or [], ensure_ascii=False, sort_keys=True,
                          separators=(",", ":"))
    except Exception:  # noqa: BLE001 — 序列化失败就当"不可比较"
        return ""
    return hashlib.sha256(body.encode("utf-8")).hexdigest()


def resolve_timeline(value: Any) -> Optional[dict[str, Any]]:
    """把黑板里的时间线值解析成真时间线 dict（兼容落盘指针）。"""
    if not isinstance(value, dict):
        return None
    if isinstance(value.get("tracks"), list):
        return value
    path = value.get("path")
    if isinstance(path, str) and path:
        try:
            p = Path(path)
            if p.is_file():
                data = json.loads(p.read_text(encoding="utf-8"))
                if isinstance(data, dict) and isinstance(data.get("tracks"), list):
                    return data
        except Exception as exc:  # noqa: BLE001 — 指针坏了就当没有时间线
            logger.warning("时间线指针读取失败 %s: %s", path, exc)
    return None


def project_id_of(task: Any) -> str:
    """任务归属的项目 id。

    取值顺序：`proceed_project_id` → `project_id` → **会话绑定的项目**
    （`extra.session_id` 对应的 `session_log.project_id`）。
    末位这条是 2026-11-02 的教训：续跑/派发任务没带项目 id 时，那一轮跑出的
    （带「动画轨」的）时间线**根本没写回项目** —— 用户看到"动画 agent 做了动画，
    但时间轴上没有动画轴"。会话一旦绑定了项目，就该当作兜底真相。
    """
    extra = dict(getattr(getattr(task, "request", None), "extra", {}) or {})
    for key in ("proceed_project_id", "project_id"):
        pid = str(extra.get(key) or "").strip()
        if pid:
            return pid
    sid = str(extra.get("session_id") or "").strip()
    if sid:
        try:
            from clipwright.services.session_log import get_log

            pid = str(getattr(get_log(sid), "project_id", "") or "").strip()
            if pid:
                logger.info("任务 %s 未带项目 id，按会话 %s 的项目归属写回 %s",
                            getattr(task, "id", ""), sid, pid)
                return pid
        except Exception as exc:  # noqa: BLE001 — 拿不到就当作没有归属
            logger.warning("任务 %s 的会话项目归属读取失败: %s",
                           getattr(task, "id", ""), exc)
    return ""


#: 时间线"最后写的人"取值：`agent:<task_id>` / `editor:<user_id 或空>` / `legacy`
LAST_WRITER_AGENT = "agent"
LAST_WRITER_EDITOR = "editor"


def stamp_writer(timeline: dict[str, Any], writer: str, *, sig: bool = True) -> dict[str, Any]:
    """给时间线打上「谁最后写的」语义（2026-11-02 用户要求）。

    写进 `metadata`：
    - `last_writer`：`agent:<task_id>` / `editor` / `legacy`（谁最后动的这份内容）；
    - `written_at`：ISO 时间；
    - `source`：保留旧字段（= last_writer 的值，历史代码/日志仍可读）；
    - `agent_sig`：**只有 agent 写的时候才打**。它是"内容就是 agent 上次写的那份"的指纹，
      编辑器改写后要清空——否则 agent 的中间回写会覆盖用户的手工调整。

    `sig=False` 用于编辑器写入：保留/清空指纹由调用方决定。
    """
    out = dict(timeline)
    meta = dict(out.get("metadata") or {})
    meta["last_writer"] = writer
    meta["source"] = writer
    meta["written_at"] = time.strftime("%Y-%m-%dT%H:%M:%S%z")
    if sig:
        meta["agent_sig"] = _signature(out)
    else:
        meta.pop("agent_sig", None)
    out["metadata"] = meta
    return out


def last_writer_of(timeline: Any) -> str:
    """读「谁最后写的」（老时间线没有这个字段时回落 `source`，再回落 agent_sig 的有无）。"""
    if not isinstance(timeline, dict):
        return ""
    meta = timeline.get("metadata") or {}
    writer = str(meta.get("last_writer") or "").strip()
    if writer:
        return writer
    source = str(meta.get("source") or "").strip()
    if source:
        return source
    return LAST_WRITER_AGENT if str(meta.get("agent_sig") or "").strip() else ""


def _timeline_from_board(task_id: str) -> Optional[dict[str, Any]]:
    try:
        from clipwright.services import task_blackboard as bb

        board = bb.get(task_id) or {}
    except Exception as exc:  # noqa: BLE001 — 黑板不可用不阻断
        logger.warning("读黑板失败 %s: %s", task_id, exc)
        return None
    return resolve_timeline(board.get("final_timeline") or board.get("timeline"))


def _timeline_from_results(task_id: str) -> Optional[dict[str, Any]]:
    try:
        from clipwright.services.task_results import last_result

        result = last_result(task_id) or {}
    except Exception:  # noqa: BLE001
        return None
    return resolve_timeline(result.get("timeline"))


def sync_timeline_to_project(task_id: str, task: Any, *, incremental: bool = False) -> str:
    """回写成片时间线。返回写入的项目 id（没写则空串）。

    `incremental=True`（2026-10-31，时间轴实时同步）用于**任务进行中**的中间回写：
    每派完一个阶段就把黑板里的当前时间线写进项目，编辑器那边轮询到就会即时刷新——
    旧实现只在任务收尾写一次，用户在跑片子的半小时里看到的始终是空时间线。
    """
    pid = project_id_of(task)
    if not pid:
        # 绝不能静默返回：这条出口是"动画做了但时间轴没有动画轴"的真正原因——
        # 任务没有归属项目（extra 无 proceed_project_id、会话也没绑定），
        # 时间线写到黑板就结束了，项目一个字节都没动，而日志里一片安静。
        logger.warning(
            "任务 %s 没有归属项目（extra 缺 proceed_project_id、会话未绑定），"
            "时间线未写回任何项目", task_id,
        )
        return ""
    timeline = _timeline_from_board(task_id) or _timeline_from_results(task_id)
    if timeline is None:
        logger.info("任务 %s 没有可回写的时间线（项目 %s 保持原样）", task_id, pid)
        return ""
    try:
        from clipwright.api.project import _manager
        from clipwright.services.project_manager import ProjectRevisionConflict

        expected_rev: int | None = None
        if hasattr(_manager, "load"):
            try:
                existing = _manager.load(pid) or {}
                if isinstance(existing, dict) and existing:
                    expected_rev = int(existing.get("revision") or 0)
                cur = existing.get("timeline") or {}
                if cur.get("tracks") or []:
                    writer = last_writer_of(cur)
                    if writer.startswith(LAST_WRITER_EDITOR):
                        logger.info("跳过回写：项目 %s 的时间线最后由用户（%s）写入", pid, writer)
                        return ""
                    if incremental:
                        prev_sig = str((cur.get("metadata") or {}).get("agent_sig") or "")
                        if writer.startswith(LAST_WRITER_AGENT) and prev_sig and prev_sig != _signature(cur):
                            logger.info("跳过中间回写：项目 %s 的时间线内容已变（指纹不一致）", pid)
                            return ""
                        if not writer and prev_sig != _signature(cur):
                            logger.info("跳过中间回写：项目 %s 的时间线被改过（指纹不一致）", pid)
                            return ""
            except FileNotFoundError:
                pass
        # 打标：谁最后写的 + 内容指纹（供下一次回写判断"是否被用户改过"）
        timeline = stamp_writer(timeline, f"{LAST_WRITER_AGENT}:{task_id}", sig=True)
        try:
            if expected_rev is not None:
                _manager.save(pid, {"timeline": timeline}, expect_revision=expected_rev)
            else:
                _manager.save(pid, {"timeline": timeline})
        except TypeError:
            _manager.save(pid, {"timeline": timeline})
        except ProjectRevisionConflict as exc:
            logger.warning("回写时间线冲突已跳过（避免覆盖用户编辑） %s: %s", pid, exc)
            return ""
        # `save` 会走一次 schema 归一化（补默认值），指纹要以**落盘后的内容**为准，
        # 否则下一次比对必然不一致 → 又变成"只写一次"。
        if hasattr(_manager, "load"):
            try:
                reloaded = _manager.load(pid) or {}
                saved = reloaded.get("timeline") or {}
                saved_rev = int(reloaded.get("revision") or 0)
                sig = _signature(saved)
                if sig and str((saved.get("metadata") or {}).get("agent_sig") or "") != sig:
                    saved_meta = dict(saved.get("metadata") or {})
                    saved_meta["agent_sig"] = sig
                    saved_meta["source"] = f"task:{task_id}"
                    saved["metadata"] = saved_meta
                    try:
                        _manager.save(pid, {"timeline": saved}, expect_revision=saved_rev)
                    except TypeError:
                        _manager.save(pid, {"timeline": saved})
            except Exception as exc:  # noqa: BLE001 — 补指纹失败只影响下一次能否覆盖
                logger.warning("回写时间线后补指纹失败 %s: %s", pid, exc)
    except FileNotFoundError:
        logger.warning("回写时间线失败：项目不存在 %s（task=%s）", pid, task_id)
        return ""
    except Exception as exc:  # noqa: BLE001 — 回写失败不影响任务结论
        logger.warning("回写时间线失败 %s ← %s: %s", pid, task_id, exc)
        return ""
    tracks = len(timeline.get("tracks") or [])
    clips = sum(len(t.get("clips") or []) for t in (timeline.get("tracks") or []))
    logger.info("任务 %s 的时间线已写回项目 %s（%d 轨 / %d 片段%s）",
                task_id, pid, tracks, clips, "，增量" if incremental else "")
    try:
        from clipwright.services.task_events import emit

        # 用**已有的** `artifact` 事件，不新增事件类型（契约仍是 29 种）；
        # 前端据 kind=timeline 触发时间线刷新。旧实现发的是不存在的 `project_sync`，
        # emit 直接抛错并被吞掉 —— 事件从来没出现过（所以"实时同步"根本收不到信号）。
        emit(task_id, "artifact",
             f"时间线已写回项目 {pid}（{tracks} 轨 / {clips} 片段）",
             {"kind": "timeline", "project_id": pid, "tracks": tracks, "clips": clips,
              "incremental": incremental},
             span="kernel")
    except Exception:  # noqa: BLE001 — 事件通道不可用不影响结果
        pass
    return pid


__all__ = ["project_id_of", "resolve_timeline", "sync_timeline_to_project"]

"""按幕 N 并发 Subagent 团队调度器（M2-BE-2）。

复用 `services.subagent_session` 通用持久会话底座：
- 每幕拥有唯一 `subagent_id` 并绑定可读别名 `scene:<scene_id>`；
- 按 `workspace/scenes/<scene_id>/` 隔离写入局部补丁，避免并发覆盖脏写；
- 受 `max_concurrent_scenes` 并发窗口保护，支持 `best_effort` 与 `fail_fast`；
- 广播 `scene_team_init` / `scene_status_update` / `scene_team_merge` SSE 事件。
"""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
from typing import Any, Awaitable, Callable, Literal, Optional

from clipwright.schema.scene_team import SceneMode, SceneReport, SceneTimelinePatch
from clipwright.services import subagent_session as ss

SceneWorkerFn = Callable[[dict[str, Any], str], Awaitable[SceneReport]]


def _scene_dir(task_id: str, scene_id: str, workspace_root: str = "") -> Path:
    if workspace_root and Path(workspace_root).is_dir():
        return Path(workspace_root) / "scenes" / scene_id
    return Path("data") / "scenes" / task_id / scene_id


def write_scene_patch(
    task_id: str,
    patch: SceneTimelinePatch,
    *,
    workspace_root: str = "",
) -> Path:
    sdir = _scene_dir(task_id, patch.scene_id, workspace_root)
    sdir.mkdir(parents=True, exist_ok=True)
    target = sdir / "patch.json"
    tmp = sdir / "patch.json.part"
    tmp.write_text(json.dumps(patch.model_dump(mode="json"), ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, target)
    return target


def _load_previous_completed_scenes(
    workspace_root: str = "",
    previous_scene_status: Optional[list[dict[str, Any]]] = None,
) -> set[str]:
    """从显式传入的 `scene_status` 或工作区 `reports/agent-closeout.json` 收集上一轮已完成幕。"""
    entries: list[dict[str, Any]] = []
    if isinstance(previous_scene_status, list):
        entries = [e for e in previous_scene_status if isinstance(e, dict)]
    elif workspace_root:
        closeout_file = Path(workspace_root) / "reports" / "agent-closeout.json"
        if closeout_file.is_file():
            try:
                raw = json.loads(closeout_file.read_text(encoding="utf-8"))
                if isinstance(raw, dict) and isinstance(raw.get("scene_status"), list):
                    entries = [e for e in raw["scene_status"] if isinstance(e, dict)]
            except Exception:  # noqa: BLE001
                entries = []
    done_ids: set[str] = set()
    for e in entries:
        sid = str(e.get("scene_id") or "").strip()
        if not sid:
            continue
        is_done = bool(e.get("done")) or str(e.get("state") or e.get("status") or "").lower() in ("done", "idle", "ok", "ready")
        if is_done:
            done_ids.add(sid)
    return done_ids


async def run_scene_batch(
    *,
    task_id: str,
    scenes: list[dict[str, Any]],
    mode: SceneMode = "produce_scene",
    worker: SceneWorkerFn,
    max_concurrency: int = 6,
    policy: Literal["best_effort", "fail_fast"] = "best_effort",
    workspace_root: str = "",
    parent_run_id: str = "",
    team_id: str = "",
    quotas: Optional[list[dict[str, Any]]] = None,
    parent_remaining_budget: Optional[float] = None,
    escrow_reserved: float = 0.0,
    skip_completed_scenes: bool = True,
    previous_scene_status: Optional[list[dict[str, Any]]] = None,
    dirty_scene_ids: Optional[set[str]] = None,
) -> dict[str, Any]:
    """并发运行 N 个幕 Subagent，每幕独立持久化会话与黑板分片。

    R1-BE-1 / R1-BE-2：
    - 自动登记全部子协程至 `agent_run._ACTIVE_CHILD_TASKS`，父任务 cancel 时 100% 级联终止；
    - 支持 `parent_run_id` / `team_id` / 按剩余预算扣除 escrow 切分 `quota`；
    - 支持 `skip_completed_scenes=True`：续跑时自动跳过上一轮已 `done` 且未标脏的幕。
    """
    from clipwright.services import agent_run as _agent_run
    from clipwright.services.subagent_policy import allocate_child_quotas

    total = len(scenes)
    scene_ids = [str(s.get("scene_id") or f"A{i + 1:02d}") for i, s in enumerate(scenes)]
    dirty_set = {str(x).strip() for x in (dirty_scene_ids or set()) if str(x or "").strip()}
    prev_done = (
        _load_previous_completed_scenes(workspace_root, previous_scene_status)
        if skip_completed_scenes else set()
    )
    reused_ids = [sid for sid in scene_ids if sid in prev_done and sid not in dirty_set]
    run_indices = [i for i, sid in enumerate(scene_ids) if sid not in reused_ids]

    if quotas is None and run_indices:
        allocated = allocate_child_quotas(
            parent_remaining_budget=parent_remaining_budget,
            escrow_reserved=escrow_reserved,
            count=len(run_indices),
        )
        quota_by_idx = {idx: allocated[pos] for pos, idx in enumerate(run_indices)}
    else:
        quota_by_idx = {
            i: (quotas[i] if quotas and i < len(quotas) else {})
            for i in range(total)
        }

    sem = asyncio.Semaphore(max(1, int(max_concurrency or 6)))
    completed: set[str] = set(reused_ids)
    failed: set[str] = set()
    reports: dict[str, SceneReport] = {}

    def _emit_safe(event_type: str, msg: str, detail: dict[str, Any]) -> None:
        try:
            from clipwright.services.task_events import emit

            emit(task_id, event_type, msg, detail, span="subagent")
        except Exception:  # noqa: BLE001
            pass

    if reused_ids:
        for sid in reused_ids:
            reports[sid] = SceneReport(
                scene_id=sid,
                mode=mode,
                status="ready",
                summary=f"幕 {sid} 已继承上一轮缓存产物（跳过重做）",
                cost_usd=0.0,
            )
        _emit_safe(
            "narration",
            f"已继承复用 {len(reused_ids)} 幕，仅重做 {len(run_indices)} 幕",
            {
                "kind": "scene_resume_skip",
                "reused_scene_ids": reused_ids,
                "pending_scene_ids": [scene_ids[i] for i in run_indices],
            },
        )

    _emit_safe(
        "scene_team_init",
        f"启动 {total} 幕并发团队（模式：{mode}）",
        {
            "mode": mode,
            "team_id": team_id,
            "parent_run_id": parent_run_id,
            "total_count": total,
            "completed_count": len(completed),
            "reused_count": len(reused_ids),
            "scene_ids": scene_ids,
            "pending_scene_ids": [scene_ids[i] for i in run_indices],
        },
    )

    async def _run_one(idx: int, sc: dict[str, Any]) -> SceneReport:
        sid = scene_ids[idx]
        session_meta = ss.create_or_get_session(
            task_id=task_id,
            kind="scene",
            role=f"scene:{sid}",
            scene_id=sid,
            parent_run_id=parent_run_id,
            team_id=team_id,
            quota=quota_by_idx.get(idx) or {},
            aliases=[f"scene:{sid}"],
            workspace_root=workspace_root,
        )
        cur_task = asyncio.current_task()
        if cur_task is not None:
            _agent_run.register_child_task(
                task_id,
                cur_task,
                run_id=f"run_{sid}_{idx}",
                subagent_id=session_meta.subagent_id,
                kind="scene",
                scene_id=sid,
                workspace_root=workspace_root,
            )
        try:
            async with sem:
                _emit_safe(
                    "scene_status_update",
                    f"幕 {sid} 开始执行",
                    {
                        "scene_id": sid,
                        "subagent_id": session_meta.subagent_id,
                        "parent_run_id": parent_run_id,
                        "team_id": team_id,
                        "status": "running",
                        "completed_count": len(completed),
                        "total_count": total,
                        "pending_scene_ids": [x for x in scene_ids if x not in completed and x not in failed],
                    },
                )
                try:
                    rep = await worker(sc, session_meta.subagent_id)
                    rep = rep.model_copy(update={"scene_id": sid, "subagent_id": session_meta.subagent_id})
                    if rep.patch is not None:
                        write_scene_patch(task_id, rep.patch, workspace_root=workspace_root)
                    ss.record_turn(
                        task_id=task_id,
                        subagent_id=session_meta.subagent_id,
                        run_id=rep.run_id or f"run_{sid}_{idx}",
                        user_prompt=f"[{mode}] {sc.get('title') or sid}",
                        assistant_output=rep.summary or f"{sid} completed",
                        result_dict=rep.model_dump(mode="json"),
                        state="idle" if rep.status != "failed" else "failed",
                        cost_usd=rep.cost_usd,
                        state_patch={"scene_id": sid, "mode": mode, "render_hash": rep.render_hash},
                        workspace_root=workspace_root,
                    )
                    if rep.status == "failed":
                        failed.add(sid)
                    else:
                        completed.add(sid)
                    reports[sid] = rep
                    _emit_safe(
                        "scene_status_update",
                        f"{len(completed)}/{total} 幕已完成",
                        {
                            "scene_id": sid,
                            "subagent_id": session_meta.subagent_id,
                            "status": rep.status,
                            "completed_count": len(completed),
                            "total_count": total,
                            "pending_scene_ids": [x for x in scene_ids if x not in completed and x not in failed],
                        },
                    )
                    return rep
                except asyncio.CancelledError:
                    ss.record_turn(
                        task_id=task_id,
                        subagent_id=session_meta.subagent_id,
                        run_id=f"run_{sid}_cancelled",
                        state="cancelled",
                        workspace_root=workspace_root,
                    )
                    _emit_safe(
                        "subagent_state_change",
                        f"幕 {sid} 子 Agent 已被取消",
                        {
                            "subagent_id": session_meta.subagent_id,
                            "scene_id": sid,
                            "state": "cancelled",
                            "kind": "scene",
                        },
                    )
                    raise
                except Exception as exc:
                    failed.add(sid)
                    err_rep = SceneReport(
                        scene_id=sid,
                        subagent_id=session_meta.subagent_id,
                        mode=mode,
                        status="failed",
                        summary=str(exc)[:500],
                        blocker_code="scene_worker_error",
                    )
                    reports[sid] = err_rep
                    ss.record_turn(
                        task_id=task_id,
                        subagent_id=session_meta.subagent_id,
                        run_id=f"run_{sid}_err",
                        assistant_output=str(exc),
                        result_dict=err_rep.model_dump(mode="json"),
                        state="failed",
                        workspace_root=workspace_root,
                    )
                    _emit_safe(
                        "scene_status_update",
                        f"幕 {sid} 失败：{str(exc)[:120]}",
                        {
                            "scene_id": sid,
                            "subagent_id": session_meta.subagent_id,
                            "status": "failed",
                            "completed_count": len(completed),
                            "total_count": total,
                            "pending_scene_ids": [x for x in scene_ids if x not in completed and x not in failed],
                        },
                    )
                    if policy == "fail_fast":
                        raise
                    return err_rep
        finally:
            if cur_task is not None:
                _agent_run.unregister_child_task(task_id, cur_task)

    tasks = [asyncio.create_task(_run_one(i, scenes[i])) for i in run_indices]
    try:
        if tasks:
            await asyncio.gather(*tasks)
    except Exception:
        for t in tasks:
            if not t.done():
                t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        raise

    ordered = [reports[sid] for sid in scene_ids if sid in reports]
    total_cost = round(sum(r.cost_usd for r in ordered), 6)
    _emit_safe(
        "scene_team_merge",
        f"幕团队收口：{len(completed)}/{total} 成功（复用 {len(reused_ids)} 幕），{len(failed)} 失败",
        {
            "mode": mode,
            "completed_count": len(completed),
            "reused_count": len(reused_ids),
            "failed_count": len(failed),
            "total_count": total,
            "total_cost_usd": total_cost,
        },
    )
    return {
        "mode": mode,
        "total": total,
        "completed": len(completed),
        "reused": len(reused_ids),
        "reused_scene_ids": reused_ids,
        "failed": len(failed),
        "total_cost_usd": total_cost,
        "reports": [r.model_dump(mode="json") for r in ordered],
    }


def merge_scene_patches_into_timeline(
    base_timeline: dict[str, Any],
    patches: list[SceneTimelinePatch],
) -> dict[str, Any]:
    """将各幕隔离产出的 `SceneTimelinePatch` 原子合入总时间线（仅替换对应 scene_id 的片段，零污染其余幕）。"""
    import copy

    tl = copy.deepcopy(base_timeline or {"tracks": [], "scenes": []})
    patch_by_scene = {p.scene_id: p for p in patches}
    dirty_ids = set(patch_by_scene.keys())

    # 1. 移除脏幕旧片段，保留未触及幕的所有片段原封不动
    track_by_id: dict[str, dict[str, Any]] = {}
    for tr in tl.setdefault("tracks", []):
        if isinstance(tr, dict):
            tr["clips"] = [c for c in (tr.get("clips") or []) if c.get("scene_id") not in dirty_ids]
            track_by_id[str(tr.get("id") or "")] = tr

    # 2. 按顺序合入新补丁片段
    for p in sorted(patches, key=lambda x: x.act_index):
        for raw_clip in p.clips:
            clip = dict(raw_clip)
            clip["scene_id"] = p.scene_id
            tid = str(clip.get("track_id") or f"t_{clip.get('kind', 'video')}")
            tr = track_by_id.get(tid)
            if tr is None:
                tr = {
                    "id": tid,
                    "name": tid,
                    "kind": str(clip.get("kind") or "video"),
                    "index": len(tl["tracks"]),
                    "clips": [],
                    "locked": False,
                    "muted": False,
                }
                tl["tracks"].append(tr)
                track_by_id[tid] = tr
            tr["clips"].append(clip)

    # 3. 更新一等 scenes[] 区间表
    spans_by_id = {
        str(s.get("scene_id") or ""): dict(s)
        for s in (tl.get("scenes") or [])
        if isinstance(s, dict) and s.get("scene_id")
    }
    for p in patches:
        spans_by_id[p.scene_id] = {
            "scene_id": p.scene_id,
            "act_index": p.act_index,
            "title": p.title or p.scene_id,
            "chapter_id": p.chapter_id,
            "start_sec": round(p.start_sec, 3),
            "end_sec": round(p.end_sec, 3),
            "shot_count": p.shot_count,
            "status": "ready",
            "render_hash": p.render_hash,
            "segment_path": p.segment_path,
        }
    tl["scenes"] = sorted(spans_by_id.values(), key=lambda s: (int(s.get("act_index") or 0), float(s.get("start_sec") or 0.0)))
    return tl

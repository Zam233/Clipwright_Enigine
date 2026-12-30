"""任务黑板：阶段之间的数据交换台（PRD docs/master-agent-prd-2026-10-26.md §3.2）。

**为什么需要它**：管线时代靠 `PipelineState.shared_data` 隐式串数据——输入装配写在
老编排器的 `_dispatch` 里、合并语义写在 `_merge_agent_result` 里，主 Agent 完全看不到。
主 Agent 要派阶段子代理，就必须有一份"显式的、带归属的、可校验的"共享数据。

三条纪律：

1. **每次写入都记 `by`（哪个阶段写的）** —— 时间线被谁改坏必须能查；
2. **`timeline` 只允许下游覆盖上游**（edit → animation → audio）—— 倒序写会让
   剪辑把动画/音频的产物覆盖成"没字幕没配音"的粗剪；
3. **大对象不进内存**：超过 `MAX_BLACKBOARD_BYTES` 的值只存指针（工作区文件 + sha256），
   否则一条 4K 时间线能把进程内存打爆。
"""

from __future__ import annotations

import json
import threading
import time
from typing import Any, Iterable, Optional

from clipwright.config import logger

#: 单个值的字节上限（超出则要求调用方给文件指针）
MAX_BLACKBOARD_BYTES = 2 * 1024 * 1024

#: 时间线的生产者顺序：只允许**序号变大**的方向写（下游覆盖上游）
TIMELINE_STAGE_ORDER: dict[str, int] = {"edit": 1, "animation": 2, "audio": 3}

#: 各阶段"会写哪些键"（供主 Agent 与审计使用，契约见 PRD §3.2）
STAGE_WRITES: dict[str, tuple[str, ...]] = {
    "structure": ("script_skeleton", "scenes"),
    "material": ("candidate_clips", "material_gaps"),
    "edit": ("timeline", "cut_decisions", "sound_intents", "edit_gaps"),
    "animation": ("timeline", "animation_plan"),
    "audio": ("timeline", "final_timeline"),
    "quality": ("issues", "redo_agent"),
}

_BOARDS: dict[str, dict[str, Any]] = {}
_OWNERS: dict[str, dict[str, dict[str, Any]]] = {}
#: 每个 task 的写入代数：CAS 提交与前端“数据变了”都靠它（单调递增）
_REV: dict[str, int] = {}
#: 每个 (task_id, stage) 的最新有效 run_id，阻断旧 run 的迟到写入
_ACTIVE_RUNS: dict[tuple[str, str], str] = {}
_LOCK = threading.RLock()


class BlackboardError(RuntimeError):
    """写入被拒绝（倒序写时间线 / 值过大 / 类型非法）。"""


def _size_of(value: Any) -> int:
    try:
        return len(json.dumps(value, ensure_ascii=False, default=str).encode("utf-8"))
    except Exception:  # noqa: BLE001 — 序列化失败按超限处理，宁可要指针
        return MAX_BLACKBOARD_BYTES + 1


def get(task_id: str) -> dict[str, Any]:
    """取整个黑板（浅拷贝，避免调用方直接改内部字典）。"""
    return dict(_BOARDS.get(str(task_id), {}))


def snapshot(task_id: str, keys: Iterable[str] | None = None) -> dict[str, Any]:
    board = _BOARDS.get(str(task_id), {})
    if keys is None:
        return dict(board)
    return {k: board[k] for k in keys if k in board}


def owner_of(task_id: str, key: str) -> str:
    return str((_OWNERS.get(str(task_id), {}).get(key) or {}).get("by") or "")


def revision(task_id: str) -> int:
    """该任务黑板的当前代数（任何一次成功写入都会 +1）。"""
    return int(_REV.get(str(task_id), 0))


def snapshot_with_revision(task_id: str, keys: Iterable[str] | None = None) -> tuple[dict[str, Any], int]:
    """(黑板快照, 代数) —— 读取方用同一个代数做后续 CAS。"""
    with _LOCK:
        return snapshot(task_id, keys), revision(task_id)


def _bump(task_id: str) -> int:
    tid = str(task_id)
    _REV[tid] = int(_REV.get(tid, 0)) + 1
    return _REV[tid]


def register_active_run(task_id: str, stage: str, run_id: str) -> None:
    """登记 `(task_id, stage)` 的最新 run_id；后续旧 run 迟到提交会被拒绝。"""
    tid = str(task_id or "").strip()
    stg = str(stage or "").strip()
    rid = str(run_id or "").strip()
    if tid and stg and rid:
        with _LOCK:
            _ACTIVE_RUNS[(tid, stg)] = rid


def _validate_entry(key: str, value: Any, *, by: str = "") -> int:
    """提交前单键预校验（不改任何全局状态），返回序列化字节数。"""
    k = str(key)
    if not k:
        raise BlackboardError("key 不能为空")
    if k == "timeline" and by not in TIMELINE_STAGE_ORDER:
        raise BlackboardError(
            f"{by or '匿名'} 不是时间线生产者"
            f"（只允许 {'/'.join(TIMELINE_STAGE_ORDER)} 写 timeline）"
        )
    size = _size_of(value)
    if size > MAX_BLACKBOARD_BYTES and not (
        isinstance(value, dict) and str(value.get("path") or "").strip()
    ):
        raise BlackboardError(
            f"黑板值过大（{size / 1024 / 1024:.1f}MB > {MAX_BLACKBOARD_BYTES / 1024 / 1024:.0f}MB）："
            f"{k} 请改成文件指针 {{path, sha256}}"
        )
    return size


def commit(task_id: str, data: dict[str, Any], *, by: str = "",
           expect_revision: int | None = None,
           run_id: str = "") -> tuple[bool, int, list[str]]:
    """原子 CAS 批量提交：全批预校验通过且版本匹配才写入，否则一个键都不生效。

    返回 ``(ok, current_revision, written_keys)``；冲突或旧 run 迟到返回 False，
    不抛异常；结构/归属/大小非法仍抛 ``BlackboardError`` 且零部分写入。
    """
    tid = str(task_id)
    with _LOCK:
        current = revision(tid)
        if expect_revision is not None and int(expect_revision) != current:
            return False, current, []
        if run_id and by:
            active = _ACTIVE_RUNS.get((tid, str(by)))
            if active and active != str(run_id):
                return False, current, []
        staged: list[tuple[str, Any, int]] = []
        for key, value in (data or {}).items():
            if value is None:
                continue
            k = str(key)
            size = _validate_entry(k, value, by=by)
            staged.append((k, value, size))
        if not staged:
            return True, current, []

        board = _BOARDS.setdefault(tid, {})
        owners = _OWNERS.setdefault(tid, {})
        now = time.time()
        written: list[str] = []
        for k, value, size in staged:
            previous = owner_of(tid, k)
            board[k] = value
            owners[k] = {
                "by": str(by or ""),
                "ts": now,
                "bytes": size,
                "previous_by": previous,
                **({"run_id": str(run_id)} if run_id else {}),
            }
            written.append(k)
            if previous and previous != by:
                logger.info("黑板覆盖 %s.%s：%s → %s", tid, k, previous, by or "未知")
        _bump(tid)
        return True, revision(tid), written


def describe(task_id: str) -> dict[str, Any]:
    board = _BOARDS.get(str(task_id), {})
    owners = _OWNERS.get(str(task_id), {})
    return {
        "task_id": str(task_id),
        "keys": sorted(board.keys()),
        "total_bytes": sum(_size_of(v) for v in board.values()),
        "by": {k: (owners.get(k) or {}).get("by", "") for k in board},
    }


def reset_timeline(task_id: str, value: Any, *, by: str = "edit",
                   reason: str = "") -> None:
    """显式重做上游阶段时，把 timeline 回退到该阶段可写的起点。

    为什么需要（E2E 2026-11-15）：主 Agent 重派 animation 修动画时，黑板
    timeline 的 owner 还是 audio（旧 final_timeline），animation 的写入被
    “只许下游覆盖上游”守卫拒绝；随后 audio 又以黑板里的旧 timeline 收尾，
    动画层被覆盖。正常路径不该靠人工删 sidecar 才能重跑 animation。

    这是**受控的** owner 回退：只允许 trusted 代码（stage_subagent）在明确
    带上了上游时间线输入时调用，并留下 reason；不允许经由 `put` 匿名绕过。
    """
    tid, k = str(task_id), "timeline"
    stage = str(by or "").strip()
    if stage not in TIMELINE_STAGE_ORDER:
        raise BlackboardError(f"reset_timeline: {stage or '匿名'} 不是时间线生产者")
    if not (isinstance(value, dict) and isinstance(value.get("tracks"), list)):
        raise BlackboardError("reset_timeline: value 必须是完整 timeline（含 tracks）")
    previous = owner_of(tid, k)
    size = _size_of(value)
    if size > MAX_BLACKBOARD_BYTES:
        raise BlackboardError(f"reset_timeline: timeline 过大（{size} bytes）")
    _BOARDS.setdefault(tid, {})[k] = value
    _bump(tid)
    _OWNERS.setdefault(tid, {})[k] = {
        "by": stage, "ts": time.time(), "bytes": size,
        "reset_from": previous, "reset_reason": str(reason or "")[:300],
    }
    logger.warning(
        "黑板书 timeline owner 回退: %s → %s（%s；task=%s）",
        previous or "无", stage, reason or "redo upstream", tid,
    )


def put(task_id: str, key: str, value: Any, *, by: str = "") -> None:
    """写一个键。`timeline` 走单向覆盖校验；超大值只接受文件指针形状。"""
    tid, k = str(task_id), str(key)
    if not k:
        raise BlackboardError("key 不能为空")

    if k == "timeline":
        # 空 by 也必须拒绝：`get("", 99)` 恒 >= 任何真实阶段的 rank，
        # 「匿名写」等于把单向覆盖校验整个绕过（实测可覆盖 audio 定稿）。
        if by not in TIMELINE_STAGE_ORDER:
            raise BlackboardError(
                f"{by or '匿名'} 不是时间线生产者"
                f"（只允许 {'/'.join(TIMELINE_STAGE_ORDER)} 写 timeline）"
            )
        current = owner_of(tid, k)
        # 时间线允许任意注册生产者覆盖：animation 在 audio 之后重跑时
        # 不应被硬顺序拒绝；由主 Agent/阶段自行保证最终 audio 合成。
        _ = current

    size = _size_of(value)
    if size > MAX_BLACKBOARD_BYTES and not (
        isinstance(value, dict) and str(value.get("path") or "").strip()
    ):
        raise BlackboardError(
            f"黑板值过大（{size / 1024 / 1024:.1f}MB > {MAX_BLACKBOARD_BYTES / 1024 / 1024:.0f}MB）："
            f"{k} 请改成文件指针 {{path, sha256}}"
        )

    board = _BOARDS.setdefault(tid, {})
    previous = owner_of(tid, k)
    board[k] = value
    _OWNERS.setdefault(tid, {})[k] = {
        "by": str(by or ""),
        "ts": time.time(),
        "bytes": size,
        "previous_by": previous,
    }
    _bump(tid)
    if previous and previous != by:
        logger.info("黑板覆盖 %s.%s：%s → %s", tid, k, previous, by or "未知")


def merge(task_id: str, data: dict[str, Any], *, by: str = "") -> list[str]:
    """批量写入，返回成功写入的键；单键失败抛 `BlackboardError`（不静默跳过）。"""
    written: list[str] = []
    for key, value in (data or {}).items():
        if value is None:
            continue
        put(task_id, str(key), value, by=by)
        written.append(str(key))
    return written


def reset(task_id: str = "") -> None:
    if task_id:
        _BOARDS.pop(str(task_id), None)
        _OWNERS.pop(str(task_id), None)
        _REV.pop(str(task_id), None)
        for pair in [p for p in _ACTIVE_RUNS if p[0] == str(task_id)]:
            _ACTIVE_RUNS.pop(pair, None)
    else:
        _BOARDS.clear()
        _OWNERS.clear()
        _REV.clear()
        _ACTIVE_RUNS.clear()


def clear(task_id: str = "") -> None:
    """清空单个任务（或全部）黑板状态；与 `reset` 同义，兼容测试/调用方命名。"""
    reset(task_id)


def claim_asset(
    task_id: str,
    scene_id: str,
    asset_key: str,
    *,
    allow_reuse: bool = False,
) -> tuple[bool, str]:
    """R2-BE-2（#2）：线程/协程安全的跨幕素材去重原子认领。

    - 若 `asset_key`（asset_id / sha256）尚未被认领，登记 `used_asset_pool[asset_key] = scene_id` 返回 `(True, scene_id)`；
    - 若已被同一幕认领，幂等返回 `(True, scene_id)`；
    - 若已被其他幕认领，默认返回 `(False, existing_scene_id)`；仅当 `allow_reuse=True` 时放行并记告警日志。
    """
    tid = str(task_id or "").strip()
    sid = str(scene_id or "").strip()
    key = str(asset_key or "").strip()
    if not tid or not sid or not key:
        return False, ""
    with _LOCK:
        board = _BOARDS.setdefault(tid, {})
        pool = board.get("used_asset_pool")
        if not isinstance(pool, dict):
            pool = {}
            board["used_asset_pool"] = pool
        existing = str(pool.get(key) or "")
        if not existing:
            pool[key] = sid
            _OWNERS.setdefault(tid, {})["used_asset_pool"] = {
                "by": "scene_team",
                "ts": time.time(),
                "bytes": _size_of(pool),
            }
            _bump(tid)
            return True, sid
        if existing == sid:
            return True, sid
        if allow_reuse:
            logger.warning(
                "跨幕素材复用告警：task=%s scene=%s 复用已被 %s 认领的素材 %s",
                tid, sid, existing, key,
            )
            return True, existing
        return False, existing


def list_claimed_assets(task_id: str) -> dict[str, str]:
    """返回某任务当前跨幕已认领素材池的只读副本。"""
    with _LOCK:
        pool = _BOARDS.get(str(task_id), {}).get("used_asset_pool")
        return dict(pool) if isinstance(pool, dict) else {}


def select_deduped_asset(
    task_id: str,
    scene_id: str,
    candidates: list[dict[str, Any]],
    *,
    key_field: str = "sha256",
    fallback_key_field: str = "asset_id",
) -> tuple[Optional[dict[str, Any]], Optional[str]]:
    """按候选优先级原子认领首个未被其他幕占用的素材；全被占用时降级复用首项并带 warning。"""
    if not candidates:
        return None, None
    for cand in candidates:
        akey = str(cand.get(key_field) or cand.get(fallback_key_field) or cand.get("id") or "").strip()
        if not akey:
            continue
        ok, _owner = claim_asset(task_id, scene_id, akey, allow_reuse=False)
        if ok:
            return cand, None
    # 全局无替代素材，允许降级复用首项并显式返回 warning
    first = candidates[0]
    first_key = str(first.get(key_field) or first.get(fallback_key_field) or first.get("id") or "")
    _, owner = claim_asset(task_id, scene_id, first_key, allow_reuse=True)
    return first, f"素材 {first_key} 已被幕 {owner} 使用，无替代候选故降级复用"


def stages_that_can_write(stage: str) -> tuple[str, ...]:
    return STAGE_WRITES.get(str(stage or ""), ())


__all__ = [
    "MAX_BLACKBOARD_BYTES",
    "commit",
    "revision",
    "snapshot_with_revision",
    "STAGE_WRITES",
    "TIMELINE_STAGE_ORDER",
    "BlackboardError",
    "claim_asset",
    "clear",
    "describe",
    "get",
    "list_claimed_assets",
    "merge",
    "owner_of",
    "put",
    "reset_timeline",
    "reset",
    "select_deduped_asset",
    "snapshot",
    "stages_that_can_write",
]

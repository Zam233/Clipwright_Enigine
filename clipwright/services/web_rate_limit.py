"""外部 Web 素材源限流感知与短时熔断器（M3-01 · WEB-06）。

按 ``source_id`` 维护轻状态：
- 解析 ``X-Ratelimit-Remaining`` / ``Retry-After`` 响应头；
- 连续触发 ``429``（默认 2 次）或连续 5xx/网络超时（默认 3 次）时自动短时熔断
  （默认冷却 120 秒），同任务剩余查询直接绕开故障源，由其他健康源或池内候选承接。
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Any, Mapping

_DEFAULT_CIRCUIT_COOLDOWN_SEC = 120.0
_MAX_RETRY_AFTER_SLEEP_SEC = 5.0


@dataclass
class SourceRateState:
    source_id: str
    remaining: int | None = None
    reset_at: float = 0.0
    consecutive_429: int = 0
    consecutive_errors: int = 0
    circuit_open_until: float = 0.0
    last_reason: str = ""


_STATES: dict[str, SourceRateState] = {}


def _state(source_id: str) -> SourceRateState:
    sid = str(source_id or "").strip().lower()
    st = _STATES.get(sid)
    if st is None:
        st = SourceRateState(source_id=sid)
        _STATES[sid] = st
    return st


def parse_retry_after(
    headers: Mapping[str, Any] | None,
    *,
    default_sec: float = 2.0,
    cap_sec: float = _MAX_RETRY_AFTER_SLEEP_SEC,
) -> float:
    """从响应头解析 ``Retry-After`` 秒数并做上限截断，避免长睡眠拖死任务。"""
    if not headers:
        return min(default_sec, cap_sec)
    raw = None
    for k, v in headers.items():
        if str(k).lower() == "retry-after":
            raw = v
            break
    if raw is None:
        return min(default_sec, cap_sec)
    try:
        val = float(str(raw).strip())
        if val > 0:
            return min(val, cap_sec)
    except (TypeError, ValueError):
        pass
    return min(default_sec, cap_sec)


def _header_int(headers: Mapping[str, Any] | None, *names: str) -> int | None:
    if not headers:
        return None
    wanted = {n.lower() for n in names}
    for k, v in headers.items():
        if str(k).lower() in wanted:
            try:
                return int(str(v).strip())
            except (TypeError, ValueError):
                return None
    return None


def can_query(source_id: str, *, now: float | None = None) -> tuple[bool, str]:
    """检查某外部源当前是否健康可查；熔断期间返回 ``(False, reason)``。"""
    sid = str(source_id or "").strip().lower()
    if not sid:
        return True, ""
    st = _STATES.get(sid)
    if st is None:
        return True, ""
    ts = time.monotonic() if now is None else float(now)
    if st.circuit_open_until > ts:
        remain = int(round(st.circuit_open_until - ts))
        return False, f"circuit_open({st.last_reason or 'rate_limited'}, cooldown={remain}s)"
    return True, ""


def record_success(
    source_id: str,
    headers: Mapping[str, Any] | None = None,
    *,
    now: float | None = None,
) -> None:
    """记录一次成功请求并刷新限额残余。"""
    st = _state(source_id)
    st.consecutive_429 = 0
    st.consecutive_errors = 0
    st.last_reason = ""
    rem = _header_int(headers, "x-ratelimit-remaining", "x-rate-limit-remaining")
    if rem is not None:
        st.remaining = rem
        if rem <= 0:
            ts = time.monotonic() if now is None else float(now)
            cooldown = max(30.0, parse_retry_after(headers, default_sec=60.0, cap_sec=_DEFAULT_CIRCUIT_COOLDOWN_SEC))
            st.circuit_open_until = max(st.circuit_open_until, ts + cooldown)
            st.last_reason = "ratelimit_remaining_zero"


def record_failure(
    source_id: str,
    *,
    status_code: int | None = None,
    headers: Mapping[str, Any] | None = None,
    reason: str = "",
    cooldown_sec: float = _DEFAULT_CIRCUIT_COOLDOWN_SEC,
    now: float | None = None,
) -> bool:
    """记录一次失败或 429 限流；返回是否已触发短时熔断。"""
    st = _state(source_id)
    ts = time.monotonic() if now is None else float(now)
    if status_code == 429:
        st.consecutive_429 += 1
        st.consecutive_errors += 1
        st.last_reason = reason or "http_429"
        if st.consecutive_429 >= 2:
            ra = parse_retry_after(headers, default_sec=cooldown_sec, cap_sec=max(cooldown_sec, 300.0))
            st.circuit_open_until = max(st.circuit_open_until, ts + max(30.0, ra))
            return True
        return False

    st.consecutive_errors += 1
    st.last_reason = reason or (f"http_{status_code}" if status_code else "error")
    if st.consecutive_errors >= 3:
        st.circuit_open_until = max(st.circuit_open_until, ts + float(cooldown_sec))
        return True
    return False


def open_sources(*, now: float | None = None) -> list[str]:
    """返回当前正处于熔断冷却期的源 ID 列表。"""
    ts = time.monotonic() if now is None else float(now)
    return sorted(
        sid for sid, st in _STATES.items()
        if st.circuit_open_until > ts
    )


def snapshot(*, now: float | None = None) -> dict[str, dict[str, Any]]:
    ts = time.monotonic() if now is None else float(now)
    out: dict[str, dict[str, Any]] = {}
    for sid, st in _STATES.items():
        out[sid] = {
            "remaining": st.remaining,
            "consecutive_429": st.consecutive_429,
            "consecutive_errors": st.consecutive_errors,
            "circuit_open": st.circuit_open_until > ts,
            "cooldown_remaining_sec": max(0.0, round(st.circuit_open_until - ts, 1)),
            "last_reason": st.last_reason,
        }
    return out


def reset_for_tests() -> None:
    """测试隔离用：清空全局限流与熔断状态。"""
    _STATES.clear()


__all__ = [
    "SourceRateState",
    "parse_retry_after",
    "can_query",
    "record_success",
    "record_failure",
    "open_sources",
    "snapshot",
    "reset_for_tests",
]

"""Shared beat/event grid for animation and audio."""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Any


@dataclass
class BeatGrid:
    bpm: float = 120.0
    offset_sec: float = 0.0
    events: list[dict[str, Any]] = field(default_factory=list)

    @property
    def beat_sec(self) -> float:
        return 60.0 / max(1.0, float(self.bpm))

    def at(self, beat: int) -> float:
        return round(self.offset_sec + beat * self.beat_sec, 4)

    def snap(self, sec: float) -> float:
        if self.beat_sec <= 0:
            return round(float(sec), 4)
        n = round((float(sec) - self.offset_sec) / self.beat_sec)
        return self.at(n)

    def add(self, at_sec: float, event: str, **payload: Any) -> dict[str, Any]:
        item = {"at_sec": self.snap(at_sec), "event": event, **payload}
        self.events.append(item)
        self.events.sort(key=lambda e: e["at_sec"])
        return item

    def as_dict(self) -> dict[str, Any]:
        return {"bpm": self.bpm, "beat_sec": round(self.beat_sec, 4), "events": self.events}


def beats_for_duration(duration_sec: float, bpm: float = 120.0) -> list[dict[str, Any]]:
    """Return monotonic beat events within ``[0, duration_sec]``.

    Long clips (>= 10s) use evenly spaced multi-beat progression capped at
    roughly one beat per 6s (with at least 6 events, e.g. 30s ->
    0/6/12/18/24/30). Short clips keep the legacy 4-event grid (entry/main/
    hold/exit) with duplicate/out-of-range snaps removed. Every event carries
    ``at_sec`` / ``time_sec`` / ``trigger_sec`` plus ``event`` and can be fed
    directly to ``AnimationSceneGraph.beats``.
    """
    try:
        total = float(duration_sec)
    except (TypeError, ValueError):
        return []
    if not math.isfinite(total) or total <= 0.0:
        return []

    def _make(at: float, event: str) -> dict[str, Any]:
        t = min(round(max(0.0, min(float(at), total)), 6), total)
        return {"at_sec": t, "time_sec": t, "trigger_sec": t, "event": event}

    if total >= 10.0:
        intervals = min(64, max(5, int(math.ceil(total / 6.0))))
        events: list[dict[str, Any]] = []
        last = -1.0
        for i in range(intervals + 1):
            at = 0.0 if i == 0 else (total if i == intervals else total * i / intervals)
            at = min(max(0.0, at), total)
            if at <= last + 1e-9:
                continue
            if i == 0:
                role = "entry"
            elif i == intervals:
                role = "exit"
            elif i == 1:
                role = "main"
            elif i == intervals - 1:
                role = "hold"
            else:
                role = "beat"
            events.append(_make(at, role))
            last = float(at)
        return events

    grid = BeatGrid(bpm=bpm)
    events = []
    last = -1.0
    for frac, role in ((0.0, "entry"), (0.4, "main"), (0.8, "hold"), (1.0, "exit")):
        raw = total * frac
        snapped = grid.snap(raw)
        at = snapped if 0.0 <= snapped <= total else raw
        at = max(0.0, min(float(at), total))
        if at <= last + 1e-9:
            at = max(0.0, min(float(raw), total))
        if at <= last + 1e-9:
            continue
        events.append(_make(at, role))
        last = at
    return events

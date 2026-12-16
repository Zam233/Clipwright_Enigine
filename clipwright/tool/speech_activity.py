"""语音活动/静音段检测（语义能力 ``speech_activity``）。

只产出事实片段（语音区间 + 静音/停顿区间），**不决定**哪些片段该保留/删除——
判断交模型、剪辑执行交能力（#13 不变量：不写死固定阈值规则作为主路径）。
"""

from __future__ import annotations

from typing import Any

from clipwright.schema.tool import ToolExecResult, ToolStatus
from clipwright.services.transcript_pack import silence_windows
from clipwright.tool.base import BaseTool


def _unit_spans(units: list[Any]) -> list[tuple[float, float]]:
    spans: list[tuple[float, float]] = []
    for raw in units or []:
        if not isinstance(raw, dict):
            continue
        try:
            start = float(raw.get("start_sec", raw.get("start", 0)) or 0)
            end = float(raw.get("end_sec", raw.get("end", start)) or start)
        except (TypeError, ValueError):
            continue
        if end < start:
            start, end = end, start
        spans.append((max(0.0, start), max(0.0, end)))
    spans.sort()
    merged: list[tuple[float, float]] = []
    for start, end in spans:
        if merged and start <= merged[-1][1] + 1e-6:
            merged[-1] = (merged[-1][0], max(merged[-1][1], end))
        else:
            merged.append((start, end))
    return merged


class SpeechActivityTool(BaseTool):
    name = "speech_activity"
    capability = "speech_activity"
    capability_priority = 10
    permission_tier = "read"
    agent_callable = True
    dry_run_capable = True
    supported_agents = (
        "master", "structure", "material", "edit", "animation", "audio", "quality", "scene", "research",
    )
    description = "根据转写 segments/words 计算语音区间与静音/停顿区间（只给事实，不决定剪辑）"

    async def execute(
        self,
        *,
        segments: list[dict[str, Any]] | None = None,
        words: list[dict[str, Any]] | None = None,
        total_duration_sec: float | None = None,
        min_gap: float = 0.5,
        **kwargs: Any,
    ) -> ToolExecResult:
        units = list(words or segments or [])
        if not units:
            return ToolExecResult(
                status=ToolStatus.ERROR,
                tool_name=self.name,
                error="segments 或 words 不能为空",
            )
        total = None
        try:
            if total_duration_sec is not None and float(total_duration_sec) > 0:
                total = float(total_duration_sec)
        except (TypeError, ValueError):
            total = None
        gap = float(min_gap) if isinstance(min_gap, (int, float)) and float(min_gap) > 0 else 0.5
        try:
            silences = silence_windows(units, min_gap=gap, total_duration=total)
        except Exception as exc:  # noqa: BLE001
            return ToolExecResult(status=ToolStatus.ERROR, tool_name=self.name, error=str(exc))
        spans = _unit_spans(units)
        return ToolExecResult(
            status=ToolStatus.SUCCESS,
            tool_name=self.name,
            output={
                "speech_spans": [{"start_sec": s, "end_sec": e} for s, e in spans],
                "silences": silences,
                "total_duration_sec": total or (spans[-1][1] if spans else 0.0),
                "min_gap_sec": gap,
                "unit_count": len(units),
            },
        )

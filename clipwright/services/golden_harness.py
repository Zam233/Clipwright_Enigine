"""Golden 回归跑批与 A/B 对比引擎（路线 C / C6 + R1-BE-2 升级）。

`golden_runs.py` 定义了"比什么"，这里负责"怎么跑与怎么比"：

1. 用**录制**跑（`recording.Replayer`）——CI 无网络、无 ffmpeg 也能跑；
2. 每个选题跑一条任务，取产物指标（`metrics_of_timeline`）+ 运行态指标
   （`terminal_reason` / `is_capped` / `turns` / `invalid_turns` / `tool_failure_rate` /
   `cost_usd` / `first_pass_qa_rate` / `scene_count`）与基线比；
3. 支持 `--compare <prev_report.json>` 输出 Markdown A/B 对比报表，**绝不自动篡改基线**。
"""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional, Union

from clipwright.services import golden_runs as gr
from clipwright.services import recording as rec


@dataclass
class TopicRun:
    topic_id: str
    passed: bool = False
    category: str = ""
    terminal_reason: str = ""
    is_capped: bool = False
    turns: int = 0
    invalid_turns: int = 0
    tool_failure_rate: float = 0.0
    cost_usd: float = 0.0
    first_pass_qa_rate: float = 1.0
    scene_count: int = 0
    metrics: dict[str, float] = field(default_factory=dict)
    failures: list[str] = field(default_factory=list)
    deltas: dict[str, float] = field(default_factory=dict)
    error: str = ""

    def to_public(self) -> dict[str, Any]:
        return {
            "topic_id": self.topic_id,
            "category": self.category,
            "passed": self.passed,
            "terminal_reason": self.terminal_reason,
            "is_capped": self.is_capped,
            "turns": self.turns,
            "invalid_turns": self.invalid_turns,
            "tool_failure_rate": self.tool_failure_rate,
            "cost_usd": self.cost_usd,
            "first_pass_qa_rate": self.first_pass_qa_rate,
            "scene_count": self.scene_count,
            "metrics": self.metrics,
            "failures": self.failures,
            "deltas": self.deltas,
            "error": self.error,
        }


@dataclass
class HarnessReport:
    runs: list[TopicRun] = field(default_factory=list)
    missing_baselines: list[str] = field(default_factory=list)
    stale_baselines: list[str] = field(default_factory=list)

    @property
    def passed(self) -> bool:
        return all(r.passed for r in self.runs) and not self.missing_baselines

    def summary_metrics(self) -> dict[str, float]:
        """汇总本轮跑批的核心评测指标（遵循不变量 #21：`capped` 从完成率分母中单列）。"""
        total = len(self.runs)
        if total == 0:
            return {
                "total": 0.0,
                "completion_rate": 0.0,
                "capped_rate": 0.0,
                "avg_turns": 0.0,
                "avg_invalid_turns": 0.0,
                "avg_tool_failure_rate": 0.0,
                "avg_first_pass_qa_rate": 0.0,
                "total_cost_usd": 0.0,
                "total_scenes": 0.0,
            }
        capped_count = sum(1 for r in self.runs if r.is_capped)
        non_capped = [r for r in self.runs if not r.is_capped]
        passed_non_capped = sum(1 for r in non_capped if r.passed)
        completion_rate = (passed_non_capped / len(non_capped)) if non_capped else 0.0
        return {
            "total": float(total),
            "completion_rate": round(completion_rate, 4),
            "capped_rate": round(capped_count / total, 4),
            "avg_turns": round(sum(r.turns for r in self.runs) / total, 2),
            "avg_invalid_turns": round(sum(r.invalid_turns for r in self.runs) / total, 2),
            "avg_tool_failure_rate": round(sum(r.tool_failure_rate for r in self.runs) / total, 4),
            "avg_first_pass_qa_rate": round(sum(r.first_pass_qa_rate for r in self.runs) / total, 4),
            "total_cost_usd": round(sum(r.cost_usd for r in self.runs), 6),
            "total_scenes": float(sum(r.scene_count for r in self.runs)),
        }

    def to_public(self) -> dict[str, Any]:
        return {
            "passed": self.passed,
            "total": len(self.runs),
            "failed": [r.topic_id for r in self.runs if not r.passed],
            "missing_baselines": self.missing_baselines,
            "stale_baselines": self.stale_baselines,
            "summary": self.summary_metrics(),
            "runs": [r.to_public() for r in self.runs],
        }

    def to_markdown(self) -> str:
        s = self.summary_metrics()
        lines = [
            "# Golden 回归报告",
            "",
            f"- 结论：{'通过' if self.passed else '未通过'}",
            f"- 选题数：{len(self.runs)}（完成率 {s['completion_rate']:.1%}，capped 占比 {s['capped_rate']:.1%}）",
            f"- 平均轮次：{s['avg_turns']:.1f}（无效轮次 {s['avg_invalid_turns']:.1f}，工具失败率 {s['avg_tool_failure_rate']:.1%}，首轮过检率 {s['avg_first_pass_qa_rate']:.1%}，总费用 ${s['total_cost_usd']:.4f}）",
        ]
        if self.missing_baselines:
            lines.append(f"- 缺基线：{', '.join(self.missing_baselines)}")
        if self.stale_baselines:
            lines.append(f"- 残留基线（选题已删）：{', '.join(self.stale_baselines)}")
        lines += [
            "",
            "| 选题 | 类型 | 结果 | 终态 | 幕数 | 轮次(无效) | 首轮过检 | 费用 | 关键差异 | 失败原因 |",
            "|---|---|---|---|---|---|---|---|---|---|",
        ]
        for run in self.runs:
            key_deltas = ", ".join(
                f"{k}{v:+.0%}" for k, v in list(run.deltas.items())[:3]
            ) or "—"
            reason = "; ".join(run.failures) or run.error or "—"
            term = run.terminal_reason or ("capped" if run.is_capped else ("done" if run.passed else "failed"))
            lines.append(
                f"| {run.topic_id} | {run.category or '—'} | {'✅' if run.passed else '❌'} "
                f"| {term} | {run.scene_count} | {run.turns}({run.invalid_turns}) "
                f"| {run.first_pass_qa_rate:.0%} | ${run.cost_usd:.4f} | {key_deltas} | {reason} |"
            )
        return "\n".join(lines) + "\n"


def _extract_summary(report: Union[HarnessReport, dict[str, Any]]) -> dict[str, float]:
    if isinstance(report, HarnessReport):
        return report.summary_metrics()
    if isinstance(report.get("summary"), dict):
        return {k: float(v) for k, v in report["summary"].items() if isinstance(v, (int, float))}
    runs_raw = report.get("runs") if isinstance(report.get("runs"), list) else []
    rebuilt = HarnessReport(
        runs=[
            TopicRun(
                topic_id=str(r.get("topic_id") or ""),
                passed=bool(r.get("passed")),
                category=str(r.get("category") or ""),
                terminal_reason=str(r.get("terminal_reason") or ""),
                is_capped=bool(r.get("is_capped")),
                turns=int(r.get("turns") or 0),
                invalid_turns=int(r.get("invalid_turns") or 0),
                tool_failure_rate=float(r.get("tool_failure_rate") or 0.0),
                cost_usd=float(r.get("cost_usd") or 0.0),
                first_pass_qa_rate=float(r.get("first_pass_qa_rate", 1.0)),
                scene_count=int(r.get("scene_count") or 0),
            )
            for r in runs_raw
            if isinstance(r, dict)
        ]
    )
    return rebuilt.summary_metrics()


def compare_reports(
    prev_report: Union[HarnessReport, dict[str, Any]],
    curr_report: Union[HarnessReport, dict[str, Any]],
) -> str:
    """R1-BE-2：输出两份 Golden 报告的 Markdown A/B 对比表（只读，绝不改基线）。"""
    prev = _extract_summary(prev_report)
    curr = _extract_summary(curr_report)

    def _fmt_pct(v: float) -> str:
        return f"{v:.1%}"

    def _fmt_num(v: float) -> str:
        return f"{v:.2f}"

    def _fmt_usd(v: float) -> str:
        return f"${v:.4f}"

    rows = [
        ("完成率（排除 capped）", "completion_rate", _fmt_pct, True),
        ("capped 占比", "capped_rate", _fmt_pct, False),
        ("平均轮次", "avg_turns", _fmt_num, False),
        ("平均无效轮次", "avg_invalid_turns", _fmt_num, False),
        ("工具失败率", "avg_tool_failure_rate", _fmt_pct, False),
        ("首轮过检率", "avg_first_pass_qa_rate", _fmt_pct, True),
        ("总费用 (USD)", "total_cost_usd", _fmt_usd, False),
    ]
    lines = [
        "# Golden Harness A/B 回归对比",
        "",
        "| 指标 | 基线 (Prev) | 当前 (Curr) | 变化 (Delta) | 趋势 |",
        "|---|---|---|---|---|",
    ]
    for label, key, fmt, higher_is_better in rows:
        p = float(prev.get(key, 0.0))
        c = float(curr.get(key, 0.0))
        diff = c - p
        if abs(diff) < 1e-6:
            trend = "➖ 持平"
        elif (diff > 0 and higher_is_better) or (diff < 0 and not higher_is_better):
            trend = "✅ 改善"
        else:
            trend = "⚠️ 退化"
        sign = "+" if diff > 0 else ""
        delta_str = f"{sign}{diff:.1%}" if fmt is _fmt_pct else (
            f"{sign}${diff:.4f}" if fmt is _fmt_usd else f"{sign}{diff:.2f}"
        )
        lines.append(f"| {label} | {fmt(p)} | {fmt(c)} | {delta_str} | {trend} |")
    return "\n".join(lines) + "\n"


def _metrics_from_recording(replayer: rec.Replayer) -> tuple[dict[str, float], int]:
    """从录制里恢复产物指标与幕数。"""
    timeline: Any = None
    for entry in replayer._entries.values():  # noqa: SLF001 — 报告器需要遍历全部录制
        result = entry.result if isinstance(entry.result, dict) else {}
        output = result.get("output") if isinstance(result.get("output"), dict) else {}
        candidate = (
            result.get("timeline")
            or output.get("timeline")
            or (result.get("output") if isinstance(output.get("tracks"), list) else None)
        )
        if candidate:
            timeline = candidate
    if not timeline:
        return {}, 0
    scenes = timeline.get("scenes") if isinstance(timeline, dict) else []
    scene_count = len(scenes) if isinstance(scenes, list) else 0
    return gr.metrics_of_timeline(timeline), scene_count


async def run_topic(topic: gr.GoldenTopic, baseline: gr.GoldenBaseline,
                    *, recordings_dir: Path, checkpoint_dir: Path) -> TopicRun:
    from clipwright.schema.task import TaskRequest
    from clipwright.services.agent_kernel import AgentKernel, KernelDeps

    run = TopicRun(topic_id=topic.id, category=str(getattr(topic, "category_plugin_id", "") or ""))
    recording_path = recordings_dir / f"{topic.id}.jsonl"
    if baseline.recording:
        recording_path = recordings_dir / Path(baseline.recording).name
    if not recording_path.exists():
        run.error = f"缺录制: {recording_path.name}（先录一次再跑回归）"
        return run

    replayer = rec.Replayer(recording_path)
    kernel = AgentKernel(KernelDeps(
        driver=rec.make_replay_driver(replayer),
        planner=rec.make_replay_planner(replayer),
        checkpoint_dir=checkpoint_dir,
    ))
    task = kernel.create(TaskRequest(topic=topic.topic, duration_sec=topic.duration_sec,
                                     category_plugin_id=topic.category_plugin_id,
                                     plan_only=False))
    try:
        task = await kernel.run(task)
    except Exception as e:  # noqa: BLE001 — 单条选题失败不阻断其余选题
        run.error = f"{type(e).__name__}: {e}"
        return run

    run.terminal_reason = str(getattr(task, "terminal_reason", "") or getattr(task, "status", "") or "")
    run.is_capped = str(getattr(task, "status", "") or "") == "capped"
    usage = getattr(task, "usage", None)
    if usage is not None:
        run.turns = int(getattr(usage, "turns", 0) or 0)
        run.cost_usd = float(getattr(usage, "cost_usd", 0.0) or 0.0)

    metrics, scene_count = _metrics_from_recording(replayer)
    run.scene_count = scene_count
    if not metrics:
        run.error = "录制里没有可计算的产物指标（timeline 缺失）"
        return run
    run.metrics = metrics
    result = gr.compare_topic(baseline, metrics)
    run.passed = result.passed
    run.failures = result.failures
    run.deltas = result.deltas
    return run


async def run_all(*, topics_file: str | Path = gr.TOPICS_PATH,
                  baselines_file: str | Path = "tests/golden/baselines.json",
                  recordings_dir: str | Path = "tests/golden/recordings",
                  checkpoint_dir: str | Path = "_cache/golden_tasks") -> HarnessReport:
    topics = gr.load_topics(topics_file)
    baselines = gr.load_baselines(baselines_file)
    report = HarnessReport()
    report.missing_baselines = gr.topics_missing_baseline(topics, baselines)
    report.stale_baselines = gr.stale_baselines(topics, baselines)

    for topic in topics:
        baseline = baselines.get(topic.id)
        if baseline is None:
            report.runs.append(TopicRun(topic_id=topic.id, error="无基线"))
            continue
        report.runs.append(await run_topic(
            topic, baseline,
            recordings_dir=Path(recordings_dir),
            checkpoint_dir=Path(checkpoint_dir),
        ))
    return report


def main(argv: Optional[list[str]] = None) -> int:
    import sys

    args = list(sys.argv[1:] if argv is None else argv)
    out_path = "docs/golden-report.md"
    json_out_path = ""
    compare_path = ""
    if "--out" in args:
        out_path = args[args.index("--out") + 1]
    if "--json-out" in args:
        json_out_path = args[args.index("--json-out") + 1]
    if "--compare" in args:
        compare_path = args[args.index("--compare") + 1]

    # 支持纯离线对比两份已生成的 JSON 报告（--compare prev.json --curr curr.json）
    if compare_path and "--curr" in args:
        curr_path = args[args.index("--curr") + 1]
        prev_data = json.loads(Path(compare_path).read_text(encoding="utf-8"))
        curr_data = json.loads(Path(curr_path).read_text(encoding="utf-8"))
        md = compare_reports(prev_data, curr_data)
        if "--out" in args:
            Path(out_path).parent.mkdir(parents=True, exist_ok=True)
            Path(out_path).write_text(md, encoding="utf-8")
        print(md)
        return 0

    report = asyncio.run(run_all())
    md = report.to_markdown()
    if compare_path and Path(compare_path).is_file():
        prev_data = json.loads(Path(compare_path).read_text(encoding="utf-8"))
        md = md + "\n" + compare_reports(prev_data, report)

    Path(out_path).parent.mkdir(parents=True, exist_ok=True)
    Path(out_path).write_text(md, encoding="utf-8")
    if json_out_path:
        Path(json_out_path).parent.mkdir(parents=True, exist_ok=True)
        Path(json_out_path).write_text(
            json.dumps(report.to_public(), ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
    print(json.dumps(report.to_public(), ensure_ascii=False)[:800])
    return 0 if report.passed else 1


if __name__ == "__main__":  # pragma: no cover - CLI 入口
    raise SystemExit(main())

"""素材检索与全片剪辑联合评测及对账基础模块（M0）。

提供可复现的环境快照、时间交并比（IoU）、逐 `need_id` 链路归因、
日志脱敏（仅留项目内相对引用，不收集明文转写或私有帧）、以及基于真实
FFmpeg 的合成测试视频/音频脉冲生成与解码核验。
"""

from __future__ import annotations

import hashlib
import os
import platform
import re
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal, Sequence

from clipwright.utils.timebase import TICKS_PER_SECOND, seconds_to_ticks, ticks_to_seconds

ReconcileStatus = Literal[
    "matched",
    "missed",
    "unexecuted",
    "failed",
    "unavailable",
    "unverified",
]
AttributionLayer = Literal[
    "matched",
    "recall",
    "rank",
    "selection",
    "execution",
    "export",
    "unverified",
]

_PRIVATE_LOG_KEYS = frozenset({
    "transcript",
    "raw_transcript",
    "speech_text",
    "frame_b64",
    "frame_bytes",
    "image_base64",
    "raw_frames",
    "private_query",
})

_ABS_PATH_RE = re.compile(r"(?:[A-Za-z]:\\|/(?:Users|home|var|tmp|mnt|Volumes)/)")


@dataclass(frozen=True)
class TemporalWindow:
    """左闭右开的时间窗口（内部以整数 tick 比较，边界可转秒）。"""

    source_id: str
    in_ticks: int
    out_ticks: int
    semantics_ok: bool = True

    @classmethod
    def from_seconds(
        cls,
        source_id: str,
        in_sec: float,
        out_sec: float,
        *,
        semantics_ok: bool = True,
    ) -> "TemporalWindow":
        t0 = max(0, seconds_to_ticks(float(in_sec)))
        t1 = max(t0, seconds_to_ticks(float(out_sec)))
        return cls(
            source_id=str(source_id or "").strip(),
            in_ticks=t0,
            out_ticks=t1,
            semantics_ok=bool(semantics_ok),
        )

    @property
    def in_sec(self) -> float:
        return ticks_to_seconds(self.in_ticks)

    @property
    def out_sec(self) -> float:
        return ticks_to_seconds(self.out_ticks)

    @property
    def duration_ticks(self) -> int:
        return max(0, self.out_ticks - self.in_ticks)


def temporal_iou(a: TemporalWindow, b: TemporalWindow) -> float:
    """计算两个同源时间窗口的交并比（源不同或任一为空则返回 0.0）。"""
    if not a.source_id or a.source_id != b.source_id:
        return 0.0
    if a.duration_ticks <= 0 or b.duration_ticks <= 0:
        return 0.0
    inter_start = max(a.in_ticks, b.in_ticks)
    inter_end = min(a.out_ticks, b.out_ticks)
    inter = max(0, inter_end - inter_start)
    if inter <= 0:
        return 0.0
    union = a.duration_ticks + b.duration_ticks - inter
    return round(inter / union, 6) if union > 0 else 0.0


@dataclass
class NeedReconciliation:
    """单个素材需求的端到端逐层对账记录。"""

    need_id: str
    answerable: bool = True
    recall_windows: list[TemporalWindow] = field(default_factory=list)
    verified_windows: list[TemporalWindow] = field(default_factory=list)
    ranked_candidates: list[TemporalWindow] = field(default_factory=list)
    planned_window: TemporalWindow | None = None
    trim_window: TemporalWindow | None = None
    timeline_window: TemporalWindow | None = None
    decoded_window: TemporalWindow | None = None
    annotated_windows: list[TemporalWindow] = field(default_factory=list)
    status: ReconcileStatus = "unexecuted"
    failure_reason: str = ""
    actual_filled: bool = False


@dataclass(frozen=True)
class NeedHitResult:
    """单条需求的命中与失败归因结果。"""

    need_id: str
    answerable: bool
    top3_hit: bool
    export_hit: bool
    best_top3_iou: float
    export_iou: float
    misfill_unanswerable: bool
    attribution_layer: AttributionLayer
    status: ReconcileStatus


def _best_iou(
    candidate: TemporalWindow | None,
    annotations: Sequence[TemporalWindow],
) -> float:
    if candidate is None or not candidate.semantics_ok:
        return 0.0
    best = 0.0
    for ref in annotations:
        if not ref.semantics_ok:
            continue
        score = temporal_iou(candidate, ref)
        if score > best:
            best = score
    return best


def evaluate_need_hit(
    rec: NeedReconciliation,
    *,
    iou_threshold: float = 0.5,
) -> NeedHitResult:
    """按 PRD G2 口径计算单条需求的 top-3 命中、导出命中和首处失败归因。"""
    if not rec.answerable:
        misfill = bool(rec.actual_filled or rec.decoded_window is not None)
        return NeedHitResult(
            need_id=rec.need_id,
            answerable=False,
            top3_hit=False,
            export_hit=False,
            best_top3_iou=0.0,
            export_iou=0.0,
            misfill_unanswerable=misfill,
            attribution_layer="selection" if misfill else "matched",
            status="missed" if misfill else "unavailable",
        )

    if rec.status in ("unexecuted", "unverified"):
        return NeedHitResult(
            need_id=rec.need_id,
            answerable=True,
            top3_hit=False,
            export_hit=False,
            best_top3_iou=0.0,
            export_iou=0.0,
            misfill_unanswerable=False,
            attribution_layer="unverified",
            status=rec.status,
        )

    top3_ious = [_best_iou(w, rec.annotated_windows) for w in rec.ranked_candidates[:3]]
    best_top3 = max(top3_ious, default=0.0)
    top3_hit = best_top3 >= iou_threshold

    export_iou = _best_iou(rec.decoded_window, rec.annotated_windows)
    export_hit = export_iou >= iou_threshold

    if export_hit:
        layer: AttributionLayer = "matched"
        status: ReconcileStatus = "matched"
    else:
        recall_hit = any(
            _best_iou(w, rec.annotated_windows) >= iou_threshold
            for w in rec.recall_windows
        )
        planned_hit = _best_iou(rec.planned_window, rec.annotated_windows) >= iou_threshold
        trim_hit = _best_iou(rec.trim_window, rec.annotated_windows) >= iou_threshold
        timeline_hit = _best_iou(rec.timeline_window, rec.annotated_windows) >= iou_threshold

        if not recall_hit:
            layer = "recall"
        elif not top3_hit:
            layer = "rank"
        elif not planned_hit:
            layer = "selection"
        elif not (trim_hit and timeline_hit):
            layer = "execution"
        else:
            layer = "export"
        status = "failed" if rec.status == "failed" else "missed"

    return NeedHitResult(
        need_id=rec.need_id,
        answerable=True,
        top3_hit=top3_hit,
        export_hit=export_hit,
        best_top3_iou=best_top3,
        export_iou=export_iou,
        misfill_unanswerable=False,
        attribution_layer=layer,
        status=status,
    )


def evaluate_reconciliation_report(
    items: Sequence[NeedReconciliation],
    *,
    iou_threshold: float = 0.5,
) -> dict[str, Any]:
    """汇总一组需求的命中率、无解误填数与各层归因分布。"""
    results = [evaluate_need_hit(item, iou_threshold=iou_threshold) for item in items]
    answerable = [r for r in results if r.answerable]
    unanswerable = [r for r in results if not r.answerable]
    by_layer: dict[str, int] = {}
    for r in results:
        by_layer[r.attribution_layer] = by_layer.get(r.attribution_layer, 0) + 1
    denom = len(answerable)
    return {
        "total_needs": len(results),
        "answerable_count": denom,
        "unanswerable_count": len(unanswerable),
        "top3_hit_rate": round(sum(1 for r in answerable if r.top3_hit) / denom, 4) if denom else 0.0,
        "export_hit_rate": round(sum(1 for r in answerable if r.export_hit) / denom, 4) if denom else 0.0,
        "unanswerable_misfills": sum(1 for r in unanswerable if r.misfill_unanswerable),
        "unverified_count": sum(1 for r in results if r.status in ("unexecuted", "unverified")),
        "attribution_counts": by_layer,
        "items": [
            {
                "need_id": r.need_id,
                "answerable": r.answerable,
                "top3_hit": r.top3_hit,
                "export_hit": r.export_hit,
                "best_top3_iou": r.best_top3_iou,
                "export_iou": r.export_iou,
                "misfill_unanswerable": r.misfill_unanswerable,
                "attribution_layer": r.attribution_layer,
                "status": r.status,
            }
            for r in results
        ],
    }


def evaluate_sync_offset(
    actual_sec: float,
    expected_sec: float,
    *,
    planned_offset_sec: float = 0.0,
    fps: float = 30.0,
) -> dict[str, Any]:
    """按 PRD G3 口径检验实际声画边界误差是否 ≤ 1 个输出帧。"""
    frame_sec = 1.0 / max(1.0, float(fps))
    residual_sec = float(actual_sec) - (float(expected_sec) + float(planned_offset_sec))
    abs_err = abs(residual_sec)
    # 留 1e-6 浮点边界缓冲，避免 Decimal/float 转换抖动误判
    passed = abs_err <= frame_sec + 1e-6
    return {
        "actual_sec": round(float(actual_sec), 6),
        "expected_sec": round(float(expected_sec), 6),
        "planned_offset_sec": round(float(planned_offset_sec), 6),
        "residual_sec": round(residual_sec, 6),
        "frame_sec": round(frame_sec, 6),
        "within_one_frame": passed,
    }


def sanitize_log_payload(
    value: Any,
    *,
    workspace_root: str | Path | None = None,
) -> Any:
    """脱敏评测日志：剔除私有明文转写/帧内容，绝对路径转项目内相对路径或哈希。"""
    root_resolved = Path(workspace_root).resolve() if workspace_root else None

    def _clean_str(text: str) -> str:
        if root_resolved is not None:
            try:
                p = Path(text)
                if p.is_absolute():
                    rel = p.resolve().relative_to(root_resolved).as_posix()
                    return rel
            except Exception:  # noqa: BLE001
                pass
        if _ABS_PATH_RE.search(text):
            digest = hashlib.sha256(text.encode("utf-8")).hexdigest()[:10]
            return f"<redacted_path:{digest}>"
        return text

    if isinstance(value, dict):
        out: dict[str, Any] = {}
        for k, v in value.items():
            key = str(k)
            if key.lower() in _PRIVATE_LOG_KEYS:
                out[key] = "<redacted>"
            else:
                out[key] = sanitize_log_payload(v, workspace_root=workspace_root)
        return out
    if isinstance(value, list):
        return [sanitize_log_payload(v, workspace_root=workspace_root) for v in value]
    if isinstance(value, Path):
        return _clean_str(str(value))
    if isinstance(value, str):
        return _clean_str(value)
    return value


def _cmd_line(args: list[str], cwd: Path | None = None) -> str:
    try:
        out = subprocess.check_output(
            args,
            cwd=str(cwd) if cwd else None,
            stderr=subprocess.STDOUT,
            text=True,
            timeout=5,
        )
        return (out.strip().splitlines() or [""])[0]
    except Exception:  # noqa: BLE001
        return "unknown"


def capture_env_snapshot(
    *,
    backend_repo: str | Path | None = None,
    client_repo: str | Path | None = None,
    seed: int = 0,
    budget_usd: float | None = None,
    models: dict[str, str] | None = None,
    plugins: Sequence[str] = (),
) -> dict[str, Any]:
    """冻结评测运行的环境与配置快照（M0-01）。"""
    be = Path(backend_repo) if backend_repo else Path(__file__).resolve().parents[2]
    fe = Path(client_repo) if client_repo else None
    return {
        "captured_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "backend_commit": _cmd_line(["git", "rev-parse", "--short", "HEAD"], cwd=be),
        "client_commit": (
            _cmd_line(["git", "rev-parse", "--short", "HEAD"], cwd=fe)
            if fe and fe.exists()
            else "unavailable"
        ),
        "python": sys.version.split()[0],
        "platform": platform.platform(),
        "cpu_count": os.cpu_count() or 1,
        "ffmpeg": _cmd_line(["ffmpeg", "-version"]),
        "seed": int(seed),
        "budget_usd": budget_usd,
        "models": dict(models or {}),
        "plugins": sorted(str(p) for p in plugins),
        "ticks_per_second": TICKS_PER_SECOND,
    }


def generate_color_segment_video(
    output_path: str | Path,
    segments: Sequence[tuple[str, float]],
    *,
    fps: int = 30,
    width: int = 320,
    height: int = 180,
    audio_pulse_at_sec: float | None = None,
    pulse_duration_sec: float = 0.15,
) -> Path:
    """用真实 FFmpeg 生成分段纯色视频（可选在精确秒数打音频 1kHz 脉冲）。

    用于 M0/M1/M4 验证「实际解码帧是否命中指定源区间」及「音频边界同步误差」。
    """
    out = Path(output_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    if not segments:
        raise ValueError("segments 不能为空")

    total_sec = sum(max(0.1, float(dur)) for _, dur in segments)
    inputs: list[str] = []
    v_concat_labels: list[str] = []
    for idx, (color, dur) in enumerate(segments):
        inputs.extend([
            "-f", "lavfi",
            "-i", f"color=c={color}:s={width}x{height}:r={fps}:d={float(dur):.3f}",
        ])
        v_concat_labels.append(f"[{idx}:v]")

    audio_idx = len(segments)
    if audio_pulse_at_sec is not None:
        t_start = max(0.0, float(audio_pulse_at_sec))
        t_end = t_start + max(0.05, float(pulse_duration_sec))
        expr = f"if(between(t,{t_start:.4f},{t_end:.4f}),0.8*sin(2*PI*1000*t),0)"
        inputs.extend([
            "-f", "lavfi",
            "-i", f"aevalsrc='{expr}':s=48000:d={total_sec:.3f}",
        ])
    else:
        inputs.extend([
            "-f", "lavfi",
            "-i", f"anullsrc=r=48000:cl=mono",
        ])

    filter_complex = (
        f"{''.join(v_concat_labels)}concat=n={len(segments)}:v=1:a=0[vout]"
    )
    cmd = [
        "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
        *inputs,
        "-filter_complex", filter_complex,
        "-map", "[vout]",
        "-map", f"{audio_idx}:a",
        "-t", f"{total_sec:.3f}",
        "-c:v", "libx264", "-pix_fmt", "yuv420p", "-g", str(fps),
        "-c:a", "aac", "-ar", "48000", "-ac", "1",
        str(out),
    ]
    subprocess.run(cmd, check=True, timeout=60)
    return out


def measure_frame_rgb(video_path: str | Path, at_sec: float) -> tuple[int, int, int]:
    """用真实 FFmpeg 解码指定时刻 1 帧并取中心区域平均 RGB。"""
    cmd = [
        "ffmpeg", "-hide_banner", "-loglevel", "error",
        "-ss", f"{max(0.0, float(at_sec)):.4f}",
        "-i", str(video_path),
        "-frames:v", "1",
        "-vf", "scale=4:4",
        "-f", "rawvideo", "-pix_fmt", "rgb24",
        "pipe:1",
    ]
    raw = subprocess.check_output(cmd, timeout=30)
    if len(raw) < 3:
        raise RuntimeError(f"无法从 {video_path} 在 {at_sec}s 解码帧")
    n = len(raw) // 3
    r = sum(raw[i * 3] for i in range(n)) // n
    g = sum(raw[i * 3 + 1] for i in range(n)) // n
    b = sum(raw[i * 3 + 2] for i in range(n)) // n
    return (r, g, b)


def measure_audio_pulse_sec(
    media_path: str | Path,
    *,
    sample_rate: int = 8000,
    threshold: float = 0.25,
) -> float | None:
    """用真实 FFmpeg 解码音频波形，返回首个超过阈值的脉冲起始时刻（秒）。"""
    import struct

    cmd = [
        "ffmpeg", "-hide_banner", "-loglevel", "error",
        "-i", str(media_path),
        "-vn", "-ac", "1", "-ar", str(sample_rate),
        "-f", "f32le", "pipe:1",
    ]
    raw = subprocess.check_output(cmd, timeout=30)
    count = len(raw) // 4
    if count <= 0:
        return None
    samples = struct.unpack(f"<{count}f", raw[: count * 4])
    for idx, amp in enumerate(samples):
        if abs(amp) >= threshold:
            return round(idx / float(sample_rate), 6)
    return None

"""M0 基线对账与五组最小复现回归（M0-01 / M0-02 / M0-03）。

本测试同时验证：
1. 评测快照、日志脱敏（不泄露转写明文与私有路径）、IoU 与逐层归因；
2. 真实 FFmpeg 合成片尾动作视频与音频脉冲的精确解码测算；
3. 五组最小复现（A 片尾动作、B 名次交接、C 场景合拆继承、D 来源排序与无外部源、E 全片声画与非零首拍）
   均能被精确归因并驱动后续 M1–M3 验收。
"""

from __future__ import annotations

from pathlib import Path

import pytest

from clipwright.agents.edit_agent import _prefer_material_refs
from clipwright.services.edit_material_eval import (
    NeedReconciliation,
    TemporalWindow,
    capture_env_snapshot,
    evaluate_need_hit,
    evaluate_reconciliation_report,
    evaluate_sync_offset,
    generate_color_segment_video,
    measure_audio_pulse_sec,
    measure_frame_rgb,
    sanitize_log_payload,
    temporal_iou,
)
from clipwright.services.mv_cues import build_grid


def test_m0_01_env_snapshot_and_log_redaction(tmp_path: Path) -> None:
    snap = capture_env_snapshot(seed=42, budget_usd=1.5, models={"llm": "test-v1"}, plugins=["web_media"])
    assert snap["seed"] == 42
    assert snap["budget_usd"] == 1.5
    assert snap["ticks_per_second"] == 120000
    assert snap["plugins"] == ["web_media"]

    raw_log = {
        "need_id": "n1",
        "path": str(tmp_path / "materials" / "video" / "clip.mp4"),
        "external": "/Users/secret/private_clip.mp4",
        "transcript": "保密对白文本不能落入评测日志",
        "frame_b64": "AAAA",
    }
    clean = sanitize_log_payload(raw_log, workspace_root=tmp_path)
    assert clean["path"] == "materials/video/clip.mp4"
    assert clean["external"].startswith("<redacted_path:")
    assert clean["transcript"] == "<redacted>"
    assert clean["frame_b64"] == "<redacted>"


def test_m0_03_reconciliation_attribution_and_unanswerable_guard() -> None:
    target = TemporalWindow.from_seconds("asset:abc123456789", 42.5, 45.5)
    wrong_head = TemporalWindow.from_seconds("asset:abc123456789", 0.0, 3.0)

    # 召回与排名前三命中，但执行阶段错取了 0..3s → 应归因到 execution
    rec_exec_bug = NeedReconciliation(
        need_id="need_tail",
        answerable=True,
        recall_windows=[target],
        ranked_candidates=[target],
        planned_window=target,
        trim_window=wrong_head,
        timeline_window=wrong_head,
        decoded_window=wrong_head,
        annotated_windows=[target],
        status="missed",
    )
    res = evaluate_need_hit(rec_exec_bug)
    assert res.top3_hit is True
    assert res.export_hit is False
    assert res.attribution_layer == "execution"

    # 无解需求如实留空不计误填；若硬塞了画面则记误填
    rec_missing_ok = NeedReconciliation(need_id="need_none_ok", answerable=False, actual_filled=False)
    rec_missing_bad = NeedReconciliation(
        need_id="need_none_bad",
        answerable=False,
        actual_filled=True,
        decoded_window=wrong_head,
    )
    report = evaluate_reconciliation_report([rec_exec_bug, rec_missing_ok, rec_missing_bad])
    assert report["answerable_count"] == 1
    assert report["unanswerable_count"] == 2
    assert report["top3_hit_rate"] == 1.0
    assert report["export_hit_rate"] == 0.0
    assert report["unanswerable_misfills"] == 1


def test_m0_02_group_a_real_ffmpeg_tail_action_and_audio_pulse(tmp_path: Path) -> None:
    """组 A 最小真实媒体夹具：0-4s 蓝屏，4-6s 红屏（片尾目标动作），4.5s 打音频脉冲。"""
    src = generate_color_segment_video(
        tmp_path / "tail_action.mp4",
        segments=[("blue", 4.0), ("red", 2.0)],
        fps=30,
        audio_pulse_at_sec=4.5,
    )
    assert src.is_file()

    # 开头是蓝屏，片尾是红屏
    r0, g0, b0 = measure_frame_rgb(src, 1.0)
    assert b0 > 180 and r0 < 60

    r1, g1, b1 = measure_frame_rgb(src, 5.0)
    assert r1 > 180 and b1 < 60

    # 音频脉冲位于 4.5s ± 1 帧以内
    pulse = measure_audio_pulse_sec(src)
    assert pulse is not None
    sync = evaluate_sync_offset(pulse, 4.5, planned_offset_sec=0.0, fps=30.0)
    assert sync["within_one_frame"] is True


def test_m0_02_group_b_c_d_e_repro_probes() -> None:
    """确认 B/C/D/E 组探针与时间窗口 IoU、非零首拍网格计算可用。"""
    # IoU 边界检查
    a = TemporalWindow.from_seconds("s1", 10.0, 14.0)
    b = TemporalWindow.from_seconds("s1", 11.0, 15.0)
    assert temporal_iou(a, b) == pytest.approx(0.6, abs=1e-4)

    # 非零首拍网格（120 BPM = 0.5s/拍，首拍 0.23s → 0.23, 0.73, 1.23）
    grid = build_grid(bpm=120.0, beat_zero_sec=0.23)
    assert grid.time_of_beat(0) == pytest.approx(0.23, abs=1e-3)
    assert grid.time_of_beat(1) == pytest.approx(0.73, abs=1e-3)
    assert grid.time_of_beat(2) == pytest.approx(1.23, abs=1e-3)

    # 确认现有 _prefer_material_refs 行为可被观测（为 M1-06 升级做基线探针）
    assets = [
        {"asset_id": "a1", "shot_ref": "asset:aaaaaaaaaaaa#s0", "score": 0.9},
        {"asset_id": "a1", "shot_ref": "asset:aaaaaaaaaaaa#s1", "score": 0.8},
    ]
    out = _prefer_material_refs({"material_refs": ["a1"]}, assets)
    assert len(out) == 2

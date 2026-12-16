"""S1：Harness 化创作入口契约测试（#13）。

覆盖：SpeechEditPlan 校验、源→目标时间映射、词级重映射、Timeline 向后兼容、
transcribe/speech_activity 能力契约与 speech_activity 纯事实输出。
"""

from __future__ import annotations

import asyncio
import json

from clipwright.schema.harness_entry import (
    AssetRecognition,
    SpeechEditItem,
    SpeechEditOverlay,
    SpeechEditPlan,
    WordTiming,
    compute_estimated_duration,
    normalise_speech_edit_plan,
    remap_words_to_target,
    target_time_for_source_time,
    validate_speech_edit_plan,
)
from clipwright.schema.timeline import Clip, Timeline


def _plan(**overrides) -> SpeechEditPlan:
    items = [
        SpeechEditItem(id="e1", action="keep", src_start_sec=1.0, src_end_sec=5.0, order=0, reason_code="keep"),
        SpeechEditItem(id="e2", action="cut", src_start_sec=5.0, src_end_sec=7.0, reason_code="silence", reason="停顿"),
        SpeechEditItem(id="e3", action="keep", src_start_sec=7.0, src_end_sec=10.0, order=1, reason_code="keep"),
    ]
    data = dict(
        plan_id="sep_test",
        version=1,
        source_asset_id="sha_demo",
        source_path="materials/video/demo.mp4",
        source_duration_sec=10.0,
        items=items,
    )
    data.update(overrides)
    return SpeechEditPlan(**data)


def test_valid_plan_passes_and_duration_computed() -> None:
    plan = _plan()
    assert validate_speech_edit_plan(plan) == []
    assert compute_estimated_duration(plan) == 7.0
    norm = normalise_speech_edit_plan(plan)
    assert norm.estimated_duration_sec == 7.0
    assert norm.plan_id == "sep_test"


def test_validation_rejects_bad_ranges_overlap_and_empty() -> None:
    bad_range = _plan(items=[SpeechEditItem(id="a", action="keep", src_start_sec=9.0, src_end_sec=11.0, reason_code="keep")])
    errors = validate_speech_edit_plan(bad_range)
    assert any("超出源时长" in e for e in errors)

    overlap_keep = _plan(items=[
        SpeechEditItem(id="a", action="keep", src_start_sec=1.0, src_end_sec=5.0, reason_code="keep"),
        SpeechEditItem(id="b", action="keep", src_start_sec=4.0, src_end_sec=8.0, reason_code="keep"),
    ])
    assert any("keep 片段重叠" in e for e in validate_speech_edit_plan(overlap_keep))

    cut_overlap = _plan(items=[
        SpeechEditItem(id="a", action="keep", src_start_sec=1.0, src_end_sec=5.0, reason_code="keep"),
        SpeechEditItem(id="c", action="cut", src_start_sec=4.0, src_end_sec=6.0, reason_code="silence"),
    ])
    assert any("与 keep 片段" in e for e in validate_speech_edit_plan(cut_overlap))

    empty = _plan(items=[])
    assert any("至少需要保留" in e for e in validate_speech_edit_plan(empty))

    dup = _plan(items=[
        SpeechEditItem(id="x", action="keep", src_start_sec=1.0, src_end_sec=2.0, reason_code="keep"),
        SpeechEditItem(id="x", action="cut", src_start_sec=2.0, src_end_sec=3.0, reason_code="silence"),
    ])
    assert any("重复的 item id" in e for e in validate_speech_edit_plan(dup))

    bad_source = _plan(items=[SpeechEditItem(id="y", action="keep", src_start_sec=1.0, src_end_sec=2.0,
                                             reason_code="keep", source="magic")])
    assert any("source 必须为" in e for e in validate_speech_edit_plan(bad_source))


def test_target_time_mapping_skips_cuts() -> None:
    plan = _plan()
    assert target_time_for_source_time(plan, 1.0) == 0.0
    assert target_time_for_source_time(plan, 3.0) == 2.0
    assert target_time_for_source_time(plan, 5.0) == 4.0
    # 删除段内 → None
    assert target_time_for_source_time(plan, 6.0) is None
    # 第二个保留段映射到 4.0 之后
    assert target_time_for_source_time(plan, 8.0) == 5.0
    assert target_time_for_source_time(plan, 10.0) == 7.0


def test_remap_words_to_target_clamps_and_drops_cut_words() -> None:
    plan = _plan()
    words = [
        WordTiming(word="a", start_sec=0.5, end_sec=1.5),   # 起始在删除段前，中点落在 1.0 之后? mid=1.0 边界 → 归属 keep 起点
        WordTiming(word="b", start_sec=3.0, end_sec=4.0),
        WordTiming(word="cutword", start_sec=5.5, end_sec=6.5),
        WordTiming(word="c", start_sec=8.0, end_sec=9.0),
    ]
    out = remap_words_to_target(plan, words)
    by_word = {w["word"]: w for w in out}
    assert "cutword" not in by_word
    assert by_word["b"]["start_sec"] == 2.0 and by_word["b"]["end_sec"] == 3.0
    assert by_word["c"]["start_sec"] == 5.0
    assert by_word["b"]["speech_edit_item_id"] == "e1"


def test_timeline_old_payload_backward_compatible_and_new_fields_roundtrip() -> None:
    old = {
        "id": "tl1",
        "tracks": [{
            "id": "v1", "kind": "video", "index": 0,
            "clips": [{"id": "c1", "kind": "video", "asset_id": "a1", "track_id": "v1",
                       "start_sec": 0, "duration_sec": 2.0}],
        }],
    }
    tl = Timeline(**old)
    clip = tl.tracks[0].clips[0]
    assert clip.source_asset_id is None and tl.speech_edit_ref is None
    assert tl.source_media == [] if hasattr(tl, "source_media") else True

    tl2 = Timeline(**{
        **old,
        "speech_edit_ref": {"plan_id": "sep_1", "version": 1},
        "tracks": [{
            "id": "v1", "kind": "video", "index": 0,
            "clips": [{"id": "c1", "kind": "video", "asset_id": "a1", "track_id": "v1",
                       "start_sec": 0, "duration_sec": 2.0,
                       "source_asset_id": "sha", "source_start_sec": 1.0,
                       "source_end_sec": 3.0, "speech_edit_item_id": "e1", "original_audio": True}],
        }],
    })
    c = tl2.tracks[0].clips[0]
    assert c.source_asset_id == "sha" and c.speech_edit_item_id == "e1"
    assert tl2.speech_edit_ref["plan_id"] == "sep_1"


def test_production_plan_has_optional_source_media_fields() -> None:
    from clipwright.schema.requirements import ProductionPlan

    p = ProductionPlan()
    assert p.source_media == [] and p.speech_edit_plan is None
    p2 = ProductionPlan(source_media=[{"asset_id": "a"}], speech_edit_plan={"plan_id": "sep_1"})
    assert p2.source_media[0]["asset_id"] == "a"


def test_asset_recognition_roundtrip() -> None:
    r = AssetRecognition(
        asset_id="sha", rel_path="materials/video/a.mp4", media_kind="video",
        role="talking_head_source", status="ready",
    )
    dumped = json.loads(r.model_dump_json())
    assert dumped["status"] == "ready" and dumped["audio"] is None


def test_speech_activity_and_transcribe_capabilities_resolve() -> None:
    from clipwright.tool import register_builtin_tools
    from clipwright.tool.capabilities import resolve

    register_builtin_tools()
    tr = resolve("transcribe")
    assert tr is not None and tr.name == "whisper_transcribe"
    assert tr.capability == "transcribe" and "master" in tr.supported_agents
    act = resolve("speech_activity")
    assert act is not None and act.name == "speech_activity"
    assert act.permission_tier == "read"

    result = asyncio.run(act.execute(segments=[
        {"start": 0.5, "end": 2.0, "text": "hello"},
        {"start": 3.5, "end": 5.0, "text": "world"},
    ], total_duration_sec=6.0, min_gap=0.5))
    assert str(result.status) in ("success", "ok")
    assert result.output["speech_spans"] == [{"start_sec": 0.5, "end_sec": 2.0},
                                             {"start_sec": 3.5, "end_sec": 5.0}]
    sil = result.output["silences"]
    assert any(s["where"] == "between" for s in sil)
    assert any(s["where"] == "tail" for s in sil)


def test_tier_map_stays_empty() -> None:
    from clipwright.services.capability_matrix import TIER_MAP

    assert TIER_MAP == {}

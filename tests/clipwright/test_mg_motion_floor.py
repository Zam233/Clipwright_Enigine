"""MG 动效下限：确定性补主运动，避免 mg_motion_weak 降级。"""

from __future__ import annotations

import pytest

from clipwright.animation.mg.type_generation import (
    enforce_motion_floor,
    ensure_motion_floor,
    motion_report,
    objective_motion_findings,
)
from clipwright.animation.mg.validator import validate_mg_json


def test_motion_floor_adds_shift_and_coverage():
    mg = {
        "duration_sec": 6.0, "width": 1920, "height": 1080,
        "elements": [
            {"type": "text", "content": "测试", "x": "center", "y": "center",
             "font_size": 64, "keyframes": [{"time": 0, "opacity": 0},
                                             {"time": 0.5, "opacity": 1}]},
            {"type": "shape", "shape": "rect", "x": 100, "y": 100, "width": 100, "height": 50,
             "keyframes": [{"time": 0, "opacity": 0}, {"time": 0.5, "opacity": 1}]},
        ],
    }
    out = ensure_motion_floor(mg, width=1920)
    motion = motion_report(out, 6.0)
    assert motion["max_shift"] >= 1920 * 0.04
    assert motion["coverage"] >= 0.45
    assert motion["moving_count"] >= 2


def test_motion_floor_preserves_valid_primary_element_when_secondary_is_static():
    mg = {
        "animation_id": "partial_motion",
        "width": 1920,
        "height": 1080,
        "duration_sec": 3.0,
        "elements": [
            {
                "id": "bar_big",
                "type": "shape",
                "shape": "rect",
                "x": 500,
                "y": 400,
                "width": 400,
                "height": 300,
                "background": "#3A86FF",
                "keyframes": [
                    {"time": 0.0, "opacity": 0, "scale_y": 0.0},
                    {"time": 1.8, "opacity": 1, "scale_y": 1.0},
                    {"time": 3.0, "opacity": 1, "scale_y": 1.0},
                ],
            },
            {
                "id": "label_static",
                "type": "text",
                "content": "标签",
                "x": 500,
                "y": 340,
                "width": 200,
                "font_size": 32,
                "font_color": "#FFFFFF",
                "keyframes": [
                    {"time": 0.0, "opacity": 1},
                    {"time": 3.0, "opacity": 1},
                ],
            },
        ],
    }
    out = ensure_motion_floor(mg, width=1920)
    assert out["elements"][0]["keyframes"] == mg["elements"][0]["keyframes"]
    assert out["elements"][1]["keyframes"] != mg["elements"][1]["keyframes"]
    ok, errs = validate_mg_json(out, strict_endpoints=True)
    assert ok is True, errs
    findings = objective_motion_findings(out, 3.0, width=1920)
    assert findings["ok"] is True, findings


def test_motion_floor_syncs_duration_sec_below_half_second():
    short_static = {
        "animation_id": "short_static",
        "width": 1920,
        "height": 1080,
        "duration_sec": 0.3,
        "elements": [
            {
                "id": "t1",
                "type": "text",
                "content": "短片标题",
                "x": "center",
                "y": "center",
                "font_size": 48,
                "font_color": "#FFFFFF",
                "keyframes": [{"time": 0.0, "opacity": 1}, {"time": 0.3, "opacity": 1}],
            },
            {
                "id": "s1",
                "type": "shape",
                "shape": "rect",
                "x": 100,
                "y": 100,
                "width": 200,
                "height": 100,
                "background": "#3A86FF",
                "keyframes": [{"time": 0.0, "opacity": 1}, {"time": 0.3, "opacity": 1}],
            },
        ],
    }
    out = ensure_motion_floor(short_static, width=1920)
    assert out["duration_sec"] == 0.5
    ok, errs = validate_mg_json(out, strict_endpoints=True)
    assert ok is True, errs
    assert objective_motion_findings(out, out["duration_sec"], width=1920)["ok"] is True

    short_partial = {
        "animation_id": "short_partial",
        "width": 1920,
        "height": 1080,
        "duration_sec": 0.3,
        "elements": [
            {
                "id": "bar_big",
                "type": "shape",
                "shape": "rect",
                "x": 500,
                "y": 400,
                "width": 400,
                "height": 300,
                "background": "#3A86FF",
                "keyframes": [
                    {"time": 0.0, "opacity": 0, "scale_y": 0.0},
                    {"time": 0.3, "opacity": 1, "scale_y": 1.0},
                ],
            },
            {
                "id": "label_static",
                "type": "text",
                "content": "标签",
                "x": 500,
                "y": 340,
                "width": 200,
                "font_size": 32,
                "font_color": "#FFFFFF",
                "keyframes": [{"time": 0.0, "opacity": 1}, {"time": 0.3, "opacity": 1}],
            },
        ],
    }
    out2 = ensure_motion_floor(short_partial, width=1920)
    assert out2["duration_sec"] == 0.5
    ok2, errs2 = validate_mg_json(out2, strict_endpoints=True)
    assert ok2 is True, errs2
    assert objective_motion_findings(out2, out2["duration_sec"], width=1920)["ok"] is True


@pytest.mark.parametrize("raw_dur", ["bad", -1.0, float("inf")])
def test_enforce_motion_floor_handles_invalid_and_nonfinite_duration(raw_dur):
    mg = {
        "animation_id": "bad_dur",
        "width": 1920,
        "height": 1080,
        "duration_sec": raw_dur,
        "elements": [
            {
                "id": "t1",
                "type": "text",
                "content": "标题",
                "x": "center",
                "y": "center",
                "font_size": 48,
                "font_color": "#FFFFFF",
                "keyframes": [{"time": 0.0, "opacity": 1}],
            },
            {
                "id": "s1",
                "type": "shape",
                "shape": "rect",
                "x": 100,
                "y": 100,
                "width": 200,
                "height": 100,
                "background": "#3A86FF",
                "keyframes": [{"time": 0.0, "opacity": 1}],
            },
        ],
    }
    fixed, findings, changed = enforce_motion_floor(mg, width=1920)
    direct = ensure_motion_floor(mg, width=1920)
    assert changed is True
    assert fixed == direct
    assert fixed["duration_sec"] == 3.0
    assert findings is not None and findings["ok"] is True
    assert findings == objective_motion_findings(fixed, 3.0, width=1920)
    ok, errs = validate_mg_json(fixed, strict_endpoints=True)
    assert ok is True, errs

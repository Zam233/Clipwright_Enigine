"""TextAnimationEngine + text-motion-core 插件契约。"""

from __future__ import annotations

import pytest

from clipwright.animation.text_engine import (
    TextAnimationEngine, TextMotionRegistry, TextMotionUnavailable,
)
from plugins.text_motion_core.main import TextMotionCorePlugin


@pytest.fixture(autouse=True)
def _isolate_registry():
    # conftest 的 session fixture 会注册 __test__；本模块用独立 owner，避免污染
    TextMotionRegistry.unregister_plugin("__test_engine__")
    for c in TextMotionCorePlugin().contributions():
        TextMotionRegistry.register(c.object, plugin_id="__test_engine__")
    yield
    TextMotionRegistry.unregister_plugin("__test_engine__")


def test_core_plugin_covers_all_base_motions():
    ids = {x["id"] for x in TextMotionRegistry.list()}
    assert {"fade_in", "fade_out", "slide_in", "scale_in", "typewriter",
            "word_by_word", "highlight"} <= ids


def test_unregister_removes_capability_and_fails_explicitly(monkeypatch):
    monkeypatch.setattr(TextMotionRegistry, "_providers", {})
    with pytest.raises(TextMotionUnavailable):
        TextAnimationEngine().plan(
            text="测试", style={"font_size": 56, "fill": "#ffffff"},
            motion={"type": "typewriter", "reveal_sec": 0.5},
            width=1920, height=1080, display_sec=2,
        )


def test_engine_plan_and_html_for_typewriter():
    plan = TextAnimationEngine().plan(
        text="逐字测试", style={"font_size": 64, "fill": "#ffffff"},
        motion={"type": "typewriter", "reveal_sec": 0.6},
        width=1280, height=720, display_sec=2,
    )
    assert plan.provider_id == "typewriter"
    assert plan.fidelity == "exact"
    texts = [e for e in plan.mg_def["elements"] if e.get("type") == "text"]
    assert len(texts) == 4
    assert "<!DOCTYPE html>" in TextAnimationEngine().render_html(plan)


def test_all_core_motions_have_plan_and_html():
    eng = TextAnimationEngine()
    for motion_id in ("fade_in", "fade_out", "slide_in", "scale_in",
                      "typewriter", "word_by_word", "highlight", "glitch", "neon"):
        plan = eng.plan(
            text="效果", style={"font_size": 64, "fill": "#ffffff"},
            motion={"type": motion_id, "reveal_sec": 0.4},
            width=640, height=360, display_sec=2,
        )
        assert plan.provider_id == motion_id
        assert plan.mg_def.get("elements")
        assert "<!DOCTYPE html>" in eng.render_html(plan)


def test_invalid_provider_plan_is_explicit(monkeypatch):
    class BadProvider:
        id = "bad_motion"
        version = "1"
        def supports(self, **kwargs): return True
        def plan(self, request): return {"mg_def": {"elements": []}}

    TextMotionRegistry.register(BadProvider(), plugin_id="bad")
    try:
        with pytest.raises(Exception):
            TextAnimationEngine().plan(
                text="坏", style={"font_size": 56, "fill": "#fff"},
                motion={"type": "bad_motion"}, width=640, height=360, display_sec=2,
            )
    finally:
        TextMotionRegistry.unregister_plugin("bad")


def test_b07_short_display_sec_clamps_dedupes_syncs_and_strips_text_color():
    from clipwright.animation.text_engine import MotionPlan

    class ClampingProvider:
        id = "clamp_test"
        version = "1"

        def supports(self, **kwargs):
            return True

        def plan(self, request):
            return MotionPlan(
                provider_id="clamp_test",
                fidelity="exact",
                mg_def={
                    "animation_id": "t_clamp",
                    "duration_sec": 3.0,
                    "width": request.width,
                    "height": request.height,
                    "elements": [{
                        "type": "text",
                        "content": request.text,
                        "color": "#FFD166",
                        "keyframes": [
                            {"time": 0.2, "opacity": 0},
                            {"time": 0.8, "opacity": 0.7},
                            {"time": 1.5, "opacity": 1.0},
                        ],
                    }],
                },
            )

    TextMotionRegistry.register(ClampingProvider(), plugin_id="clamp_test_plugin")
    try:
        plan = TextAnimationEngine().plan(
            text="短片段",
            style={"font_size": 48, "fill": "#ffffff"},
            motion={"type": "clamp_test"},
            width=1280,
            height=720,
            display_sec=0.5,
        )
        elem = plan.mg_def["elements"][0]
        assert elem["font_color"] == "#FFD166"
        assert "color" not in elem
        times = [kf["time"] for kf in elem["keyframes"]]
        assert times == [0.0, 0.2, 0.5]
        assert elem["keyframes"][-1]["opacity"] == 1.0
    finally:
        TextMotionRegistry.unregister_plugin("clamp_test_plugin")


def test_b07_fps_and_params_passthrough_in_engine_and_text_mg(monkeypatch):
    from types import SimpleNamespace
    from clipwright.animation.mg_renderer import MGRenderer
    from clipwright.animation.text_mg import apply_text_style_to_clip, render_text_mg_html

    rendered_calls: list[dict] = []
    orig_render = MGRenderer.render

    def _spy_render(mg_def, params=None, **kw):
        rendered_calls.append({"params": dict(params or {}), **kw})
        return orig_render(mg_def, params=params, **kw)

    monkeypatch.setattr(MGRenderer, "render", _spy_render)

    eng = TextAnimationEngine()
    base_mg = {
        "animation_id": "t_param",
        "duration_sec": 2.0,
        "width": 1920,
        "height": 1080,
        "params": {"badge": {"type": "string", "default": "DEFAULT_BADGE"}},
        "elements": [{
            "type": "text",
            "content": "主文案 {badge}",
            "font_size": 60,
            "font_color": "#ffffff",
            "keyframes": [{"time": 0, "opacity": 0}, {"time": 2.0, "opacity": 1}],
        }],
    }
    plan = eng.plan(
        text="主文案 {badge}",
        style={"font_size": 60, "fill": "#ffffff"},
        motion={"type": "fade_in", "reveal_sec": 0.4},
        width=1920,
        height=1080,
        display_sec=2.0,
        base_mg_def=base_mg,
        params={"badge": "REAL_60FPS"},
    )
    html = eng.render_html(plan, fps=60.0)
    assert "REAL_60FPS" in html and "{badge}" not in html
    assert rendered_calls[-1]["fps"] == 60.0

    html_mg = render_text_mg_html(
        base_mg,
        width=1920,
        height=1080,
        fps=60.0,
        params={"badge": "OVERRIDE_BADGE"},
    )
    assert "OVERRIDE_BADGE" in html_mg and "{badge}" not in html_mg
    assert rendered_calls[-1]["fps"] == 60.0

    clip = SimpleNamespace(
        text="主文案",
        duration_sec=2.0,
        metadata={
            "mg_def": base_mg,
            "mg_params": {"badge": "KEPT_PARAM"},
        },
    )
    updated = apply_text_style_to_clip(
        clip,
        style={"font_size": 60, "fill": "#ffffff"},
        motion={"type": "fade_in", "reveal_sec": 0.4},
        width=1920,
        height=1080,
        fps=48.0,
        params=None,
    )
    assert updated.metadata["mg_params"]["badge"] == "KEPT_PARAM"
    assert "KEPT_PARAM" in updated.metadata["mg_html"]
    assert rendered_calls[-1]["fps"] == 48.0

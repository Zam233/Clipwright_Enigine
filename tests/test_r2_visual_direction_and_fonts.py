"""R2-BE-1 单测：FontConfig 回退检测、WCAG 2.1 对比度校验、6 层视觉令牌继承与单幕 style_override。"""

from __future__ import annotations

from clipwright.schema.requirements import (
    ProductionPlan,
    VisualDirection,
    contrast_ratio,
    evaluate_visual_contrast,
    resolve_visual_direction,
    sanitize_style_override,
)
from clipwright.services.fontconfig import FontConfig


def test_wcag_contrast_ratio_and_warnings() -> None:
    """黑底白字 21:1 无告警；低对比度配色精准产出 AA 告警。"""
    assert contrast_ratio("#FFFFFF", "#000000") == 21.0
    assert contrast_ratio("#000000", "#000000") == 1.0

    # 低对比度：#222222 字配 #0E101A 底
    bad_vd = VisualDirection(
        color_palette={
            "primary": "#1A1C26",
            "secondary": "#8B5CF6",
            "accent": "#F59E0B",
            "surface": "#0E101A",
            "caption_text": "#222222",
            "caption_stroke": "#111827",
        }
    )
    warnings = evaluate_visual_contrast(bad_vd)
    pairs = {w["pair"] for w in warnings}
    assert "caption_text/surface" in pairs
    assert "primary/surface" in pairs
    assert all(w["level"] == "AA" for w in warnings)

    # 高对比度默认配色：caption_text/surface 无告警
    good_vd = VisualDirection()
    good_warnings = evaluate_visual_contrast(good_vd)
    assert all(w["pair"] != "caption_text/surface" for w in good_warnings)


def test_fontconfig_resolve_with_fallback_and_batch_check() -> None:
    """缺失字体明确返回 available=False 与 fallback_used=True。"""
    missing = FontConfig.resolve_with_fallback("__NonExistent_Font_XYZ_999__")
    assert missing["requested"] == "__NonExistent_Font_XYZ_999__"
    assert missing["available"] is False
    assert missing["fallback_used"] is True
    assert isinstance(missing["resolved_name"], str) and len(missing["resolved_name"]) > 0

    batch = FontConfig.check_fonts(["__NonExistent_A__", "__NonExistent_B__"])
    assert len(batch) == 2
    assert all(item["fallback_used"] is True for item in batch)


def test_six_tier_visual_direction_inheritance_and_scene_override_isolation() -> None:
    """验证 6 层继承优先级：内置 < Category < Persona < brief_prefs < plan < scene.style_override。"""
    plan = ProductionPlan(
        scene_count=2,
        visual_direction=VisualDirection(
            animation_style="plan_style",
            motion_intensity="moderate",
            color_palette={
                "primary": "#4F6BED",
                "secondary": "#8B5CF6",
                "accent": "#F59E0B",
                "surface": "#0E101A",
                "caption_text": "#FFFFFF",
                "caption_stroke": "#111827",
            },
        ),
        scenes=[
            {
                "scene_id": "A01",
                "title": "普通幕",
            },
            {
                "scene_id": "A02",
                "title": "高潮反转幕",
                "style_override": {
                    "motion_intensity": "high",
                    "color_palette": {"accent": "#EF4444"},
                    "unknown_garbage_key": "must_be_ignored",
                },
            },
        ],
    )

    # 普通幕 A01：继承 5 层，不受 A02 覆盖污染
    r_a01 = resolve_visual_direction(
        category={"animation_style": "cat_style", "transition_preference": "wipe"},
        persona={"transition_preference": "zoom", "motion_intensity": "low"},
        brief_prefs={"motion_intensity": "medium_brief"},
        plan=plan,
        scene_id="A01",
    )
    assert r_a01["visual_direction"]["animation_style"] == "plan_style"
    assert r_a01["visual_direction"]["motion_intensity"] == "moderate"
    assert r_a01["visual_direction"]["color_palette"]["accent"] == "#F59E0B"
    assert r_a01["scene_override_applied"] is False
    assert r_a01["applied_layers"] == ["builtin", "category", "persona", "brief_prefs", "plan"]

    # 高潮幕 A02：仅该幕覆盖 accent 与 motion_intensity
    r_a02 = resolve_visual_direction(
        category={"animation_style": "cat_style"},
        persona={"motion_intensity": "low"},
        brief_prefs={"motion_intensity": "medium_brief"},
        plan=plan,
        scene_id="A02",
    )
    assert r_a02["visual_direction"]["motion_intensity"] == "high"
    assert r_a02["visual_direction"]["color_palette"]["accent"] == "#EF4444"
    # 未被覆盖的字段仍沿用全局 plan 值
    assert r_a02["visual_direction"]["color_palette"]["primary"] == "#4F6BED"
    assert r_a02["scene_override_applied"] is True
    assert r_a02["applied_layers"][-1] == "scene:A02"

    # 老规划书（无 visual_direction）零破坏回落默认值
    legacy_resolved = resolve_visual_direction(plan={"scenes": [{"scene_id": "S1"}]})
    assert legacy_resolved["visual_direction"]["color_palette"]["caption_text"] == "#FFFFFF"

    clean, ignored = sanitize_style_override({"motion_intensity": "high", "bad_key": 123})
    assert clean == {"motion_intensity": "high"}
    assert ignored == ["bad_key"]

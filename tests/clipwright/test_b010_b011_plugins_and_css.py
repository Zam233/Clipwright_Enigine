"""B0.10 插件劫持/钩子/样式解释器/text_motion_core 与 B0.11 catalog CSS 居中测试。

覆盖：
1. StyleInterpreter: font_color/text_color 双键输出与读取、vision_prompt 守卫（非空进 LLM / 纯空白不进）、
   identity=None 防崩溃、高优先级插件弃权降级下一插件、仅 LUT 元数据底层合并 LLM 样式。
2. CustomStylePlugin 与 LutPresetsPlugin: 默认弃权返回 {} 不再劫持 Zam 风格，仅显式配置/请求时介入。
3. plugins/text_motion_core/providers/core.py: position="top" 输出数值像素 y（绝不输出 "18%"）、
   形状去重兼容 "center"/"top"/"120px"、保留副文本元素与 LLM 自定义关键帧。
4. plugins/logic_animations/main.py & plugins/diagram_style/presets.py: 钩子合并而非覆盖前序插件。
5. clipwright/animation/catalog.py (486–622): 非 MG transform @keyframes 前置 translate(-50%,-50%)、
   纯 opacity/filter/clip 不加 translate、成对 @keyframes 去重保持唯一。
"""

from __future__ import annotations

import asyncio
import copy
import re

import pytest

from clipwright.animation.builtin import register_builtin_animations
from clipwright.animation.catalog import AnimationCatalog
from clipwright.animation.mg.validator import validate_mg_json
from clipwright.plugins.hooks import HookPoint, HookRegistry
from clipwright.services.style_interpreter import StyleInterpreter
from plugins.custom_style.main import CustomStylePlugin
from plugins.diagram_style.presets import STYLE_PRESETS, register_style_presets
from plugins.logic_animations.main import register_diagrams
from plugins.lut_presets.main import LutPresetsPlugin
from plugins.text_motion_core.providers.core import build_text_mgdef


@pytest.fixture(autouse=True)
def _clean_style_interpreter():
    register_builtin_animations()
    StyleInterpreter.reset_for_tests()
    yield
    StyleInterpreter.reset_for_tests()


# ── 1. StyleInterpreter ──────────────────────────────────────────────────────


def test_style_interpreter_dual_color_keys_and_identity_none(monkeypatch) -> None:
    res1 = asyncio.run(
        StyleInterpreter.interpret(
            {"primary_color": "#000000", "text_color": "#112233"},
            {"identity": None},
        )
    )
    assert res1["font_color"] == "#112233"
    assert res1["text_color"] == "#112233"

    res2 = asyncio.run(
        StyleInterpreter.interpret(
            {"primary_color": "#000000", "font_color": "#aabbcc"},
            {},
        )
    )
    assert res2["font_color"] == "#aabbcc"
    assert res2["text_color"] == "#aabbcc"

    # _tone_fallback 也必须双键齐备
    fb = StyleInterpreter._tone_fallback("理性批判")
    assert fb["font_color"] == fb["text_color"]


def test_style_interpreter_vision_prompt_guard(monkeypatch) -> None:
    from clipwright.services.llm import LLMService

    calls: list[str] = []

    async def _fake_ask(self, prompt, **kwargs):  # noqa: ANN001, ANN003
        calls.append(prompt)
        return type(
            "R", (),
            {
                "success": True,
                "content": '<think>reasoning</think>{"primary_color":"#000000","secondary_color":"#ffffff","accent_color":"#ff0000","text_color":"#ffffff"}',
            },
        )()

    monkeypatch.setattr(LLMService, "ask", _fake_ask)

    # 非空 vision_prompt（即使 visual_config 为空）必须触发 LLM 而非走 _tone_fallback
    out = asyncio.run(StyleInterpreter.interpret({}, {"vision_prompt": "纯黑纯白底，红色强调动词"}))
    assert len(calls) == 1
    assert "纯黑纯白底" in calls[0]
    assert out["primary_color"] == "#000000"
    assert out["accent_color"] == "#ff0000"
    assert out["font_color"] == "#ffffff" and out["text_color"] == "#ffffff"

    # 纯空白 vision_prompt 不触发 LLM
    out_ws = asyncio.run(StyleInterpreter.interpret({}, {"vision_prompt": "   \n\t  "}))
    assert len(calls) == 1
    assert out_ws["font_color"] == out_ws["text_color"]


def test_style_interpreter_plugin_abstention_and_lut_merge(monkeypatch) -> None:
    from clipwright.services.llm import LLMService

    async def _fake_ask(self, prompt, **kwargs):  # noqa: ANN001, ANN003
        return type(
            "R", (),
            {
                "success": True,
                "content": '{"primary_color":"#121212","secondary_color":"#343434","accent_color":"#ff0000","text_color":"#fafafa"}',
            },
        )()

    monkeypatch.setattr(LLMService, "ask", _fake_ask)

    class _Abstain:
        manifest = type("M", (), {"id": "abstain"})()

        async def interpret(self, vc, pc):  # noqa: ANN001
            return {}

    class _LutOnly:
        manifest = type("M", (), {"id": "lut_only"})()

        async def interpret(self, vc, pc):  # noqa: ANN001
            return {"lut_path": "x.cube", "lut_name": "测试LUT"}

    StyleInterpreter.register_plugin(_Abstain(), owner="abstain", priority=200)
    StyleInterpreter.register_plugin(_LutOnly(), owner="lut_only", priority=100)

    out = asyncio.run(StyleInterpreter.interpret({"palette": "黑红高对比"}, {}))
    assert out["lut_path"] == "x.cube"
    assert out["primary_color"] == "#121212"
    assert out["font_color"] == "#fafafa" and out["text_color"] == "#fafafa"


# ── 2. CustomStylePlugin & LutPresetsPlugin ──────────────────────────────────


def test_custom_style_and_lut_abstain_by_default(monkeypatch) -> None:
    from clipwright.schema.plugin import PluginKind, PluginManifest
    from clipwright.services.llm import LLMService

    cs = CustomStylePlugin()
    cs.manifest = PluginManifest(
        id="custom_style", name="Custom Style", version="1.0.0",
        kind=PluginKind.STYLE, description="custom",
    )
    cs.config = {}
    lut = LutPresetsPlugin()
    lut.config = {}

    StyleInterpreter.register_plugin(cs, owner="custom_style", priority=100)
    StyleInterpreter.register_plugin(lut, owner="lut_presets", priority=90)

    asked: list[str] = []

    async def _fake_ask(self, prompt, **kwargs):  # noqa: ANN001, ANN003
        asked.append(prompt)
        return type(
            "R", (),
            {"success": True, "content": '{"primary_color":"#000000","accent_color":"#ff0000","text_color":"#ffffff"}'},
        )()

    monkeypatch.setattr(LLMService, "ask", _fake_ask)

    # Zam 理性批判型 + vision_prompt：custom_style 与 lut_presets 均弃权，由 LLM 解析
    out = asyncio.run(
        StyleInterpreter.interpret(
            {},
            {"identity": {"tone": "理性批判型"}, "vision_prompt": "纯黑纯白底，红色强调"},
        )
    )
    assert len(asked) == 1
    assert out["primary_color"] == "#000000"
    assert out["primary_color"] != "#2563eb"

    # 显式请求 custom_tech 时介入并输出双键
    res_explicit = asyncio.run(cs.interpret({"style_preset": "custom_tech"}, {}))
    assert res_explicit["primary_color"] == "#2563eb"
    assert res_explicit["font_color"] == res_explicit["text_color"]

    # lut_presets 默认对 tone="严肃" 也弃权
    assert asyncio.run(lut.interpret({}, {"identity": {"tone": "严肃"}})) == {}


def test_lut_presets_hook_non_destructive() -> None:
    ctx = {"presets": {"existing_preset": {"primary_color": "#abcdef"}}}
    res = LutPresetsPlugin._style_preset_hook(ctx)
    assert res == {}


# ── 3. text_motion_core/providers/core.py ────────────────────────────────────


def test_text_motion_core_top_position_numeric_and_safe_dedup() -> None:
    kfs = [{"time": 0.0, "opacity": 0}, {"time": 3.0, "opacity": 1}]
    base = {
        "animation_id": "t_top",
        "duration_sec": 3.0,
        "width": 1920,
        "height": 1080,
        "elements": [
            {"type": "text", "content": "主标题", "x": "center", "y": "center"},
            {"type": "text", "content": "副标题保留", "x": "center", "y": 640, "font_size": 32, "keyframes": list(kfs)},
            {"type": "shape", "shape": "rect", "x": "center", "y": "top", "width": "120px", "height": 40, "background": "#111111", "keyframes": list(kfs)},
            {"type": "shape", "shape": "rect", "x": "center", "y": "top", "width": "120px", "height": 40, "background": "#111111", "keyframes": list(kfs)},
        ],
    }
    mg = build_text_mgdef(
        base,
        text="主标题",
        style={"position": "top", "font_size": 64, "fill": "#ffffff"},
        motion={"type": "fade_in", "reveal_sec": 0.4},
        width=1920,
        height=1080,
        display_sec=3.0,
    )
    texts = [e for e in mg["elements"] if e.get("type") == "text"]
    assert len(texts) == 2
    assert texts[1]["content"] == "副标题保留"
    assert texts[0]["y"] == pytest.approx(194.4, abs=0.2)
    assert "%" not in str(texts[0]["y"])
    shapes = [e for e in mg["elements"] if e.get("type") == "shape"]
    assert len(shapes) == 1  # 去重成功且未因 float("center") 崩溃
    ok, issues = validate_mg_json(mg)
    assert ok, f"validate_mg_json 失败: {issues}"


def test_text_motion_core_preserves_custom_llm_keyframes() -> None:
    custom_kfs = [
        {"time": 0.0, "opacity": 0, "translate_y": 42, "scale": 0.85},
        {"time": 0.35, "opacity": 1, "translate_y": 0, "scale": 1.0, "easing": "back-out"},
        {"time": 2.6, "opacity": 1, "translate_y": 0, "scale": 1.0},
        {"time": 3.0, "opacity": 0, "translate_y": -20, "scale": 1.0},
    ]
    base = {
        "animation_id": "t_custom",
        "duration_sec": 3.0,
        "width": 1920,
        "height": 1080,
        "text_animation": {"style": {"font_size": 64}, "motion": {"type": "slide_in"}},
        "elements": [{"type": "text", "content": "定制动效", "x": 320, "y": 400, "keyframes": copy.deepcopy(custom_kfs)}],
    }
    mg = build_text_mgdef(
        base,
        text="定制动效",
        style={"font_size": 64, "fill": "#ffffff"},
        motion={"type": "slide_in", "reveal_sec": 0.4},
        width=1920,
        height=1080,
        display_sec=3.0,
    )
    main = mg["elements"][0]
    assert main["x"] == 320 and main["y"] == 400
    assert main["keyframes"] == custom_kfs


# ── 4. logic_animations & diagram_style hooks ────────────────────────────────


def test_hooks_merge_non_destructively() -> None:
    HookRegistry.clear()
    try:
        HookRegistry.register(HookPoint.DIAGRAM_RENDERER_EXTEND, register_diagrams, name="logic_test")
        r_ctx = HookRegistry.execute(
            HookPoint.DIAGRAM_RENDERER_EXTEND,
            {"renderers": [{"id": "custom_r", "name": "自定义", "desc": "x", "renderer": lambda *a: ""}]},
        )
        r_ids = [r["id"] for r in r_ctx["renderers"]]
        assert "custom_r" in r_ids and "mindmap" in r_ids

        HookRegistry.register(HookPoint.DIAGRAM_STYLE_PRESET, register_style_presets, name="style_test")
        p_ctx = HookRegistry.execute(
            HookPoint.DIAGRAM_STYLE_PRESET,
            {"presets": {"custom_p": {"primary_color": "#123456"}}},
        )
        assert "custom_p" in p_ctx["presets"]
        assert "gold_black" in p_ctx["presets"]
        p_ctx["presets"]["gold_black"]["primary_color"] = "#000000"
        assert STYLE_PRESETS["gold_black"]["primary_color"] == "#d4a843"
    finally:
        HookRegistry.clear()


# ── 5. catalog.py (B0.11): 非 MG CSS @keyframes 居中保留 ─────────────────────


_TRANSFORM_KEYS = (
    "slide_up_in", "slide_down_out", "slide_left_in", "scale_in",
    "text_slide_up", "slide_up", "slide_down", "slide_left", "slide_right",
    "zoom_in", "scale_bounce", "rotate_in", "shake", "pulse",
    "spotlight", "mg_spotlight_hero_card", "row_stagger", "mg_row_embed",
    "deal_in", "mg_deck_deal_flyin",
)
_NON_TRANSFORM_KEYS = (
    "text_fade_in", "fade_in", "fade_out", "typewriter",
    "char_by_char", "blur_in", "highlight_flash", "glow",
)


def test_catalog_css_transform_keyframes_preserve_center_translate() -> None:
    for key in _TRANSFORM_KEYS:
        kf = AnimationCatalog._CSS_ANIMATIONS[key]["keyframes"]
        transforms = re.findall(r"transform\s*:\s*([^;]+);", kf)
        assert transforms, f"{key} 应包含 transform 声明"
        for t in transforms:
            assert t.strip().startswith("translate(-50%,-50%)"), (
                f"{key} 的 transform 未以 translate(-50%,-50%) 开头: {t}"
            )

    for key in _NON_TRANSFORM_KEYS:
        kf = AnimationCatalog._CSS_ANIMATIONS[key]["keyframes"]
        assert "translate(-50%,-50%)" not in kf

    all_css = AnimationCatalog.get_css_keyframes_all()
    for name in ("hf-spotlight", "hf-row-stagger", "hf-deal-in", "hf-slide-up", "hf-fade-out"):
        assert all_css.count(f"@keyframes {name} ") == 1


def test_text_motion_core_short_display_sec_valid_and_visible() -> None:
    from clipwright.animation.text_engine import TextAnimationEngine, TextMotionRegistry
    from clipwright.animation.text_mg import apply_text_style_to_clip
    from clipwright.schema.timeline import Clip, ClipKind
    from plugins.text_motion_core.providers.core import providers

    for p in providers():
        TextMotionRegistry.register(p, plugin_id="__b010_test_core__")
    try:
        eng = TextAnimationEngine()
        for dur in (0.5, 0.3):
            for mt in ("fade_in", "fade_out", "slide_in", "scale_in", "highlight", "typewriter", "glitch", "neon"):
                mg = build_text_mgdef(
                    {"animation_id": f"t_{mt}"},
                    text="短促强调",
                    style={"font_size": 56, "fill": "#ffffff"},
                    motion={"type": mt},
                    width=1920,
                    height=1080,
                    display_sec=dur,
                )
                ok, errs = validate_mg_json(mg)
                assert ok, f"direct {mt} @ {dur}s failed: {errs}"
                plan = eng.plan(
                    text="短促强调",
                    style={"font_size": 56, "fill": "#ffffff"},
                    motion={"type": mt},
                    width=1920,
                    height=1080,
                    display_sec=dur,
                )
                assert any(
                    any(kf.get("opacity") == 1 for kf in el.get("keyframes", []))
                    for el in plan.mg_def["elements"]
                ), f"plan {mt} @ {dur}s invisible: {plan.mg_def}"

        clip = Clip(id="c_short", kind=ClipKind.TEXT, asset_id="", track_id="tt", start_sec=0.0, duration_sec=0.5, text="短促强调")
        apply_text_style_to_clip(clip, style={"font_size": 56, "fill": "#ffffff"}, motion={"type": "fade_in"}, width=1920, height=1080)
        kfs = clip.metadata["mg_def"]["elements"][0]["keyframes"]
        assert any(kf.get("opacity") == 1 for kf in kfs), kfs
    finally:
        TextMotionRegistry.unregister_plugin("__b010_test_core__")


def test_text_motion_core_px_coords_top_box_alignment_and_extra_color() -> None:
    from clipwright.animation.text_engine import TextAnimationEngine, TextMotionRegistry
    from clipwright.animation.text_mg import apply_text_style_to_clip
    from clipwright.schema.timeline import Clip, ClipKind
    from plugins.text_motion_core.providers.core import providers

    for p in providers():
        TextMotionRegistry.register(p, plugin_id="__b010_test_core2__")
    try:
        plan = TextAnimationEngine().plan(
            text="x",
            style={"font_size": 56, "fill": "#ffffff"},
            motion={"type": "fade_in"},
            width=1920,
            height=1080,
            display_sec=3.0,
            base_mg_def={"elements": [{"type": "text", "content": "x", "x": "120px", "y": "-40px"}]},
        )
        assert plan.mg_def["elements"][0]["x"] == 120.0
        assert plan.mg_def["elements"][0]["y"] == -40.0

        clip_top = Clip(
            id="c_top", kind=ClipKind.TEXT, asset_id="", track_id="tt", start_sec=0.0, duration_sec=3.0, text="顶部文本",
            metadata={"mg_def": {"elements": [{"type": "text", "content": "顶部文本", "x": "center", "y": "top"}]}},
        )
        apply_text_style_to_clip(
            clip_top,
            style={"font_size": 56, "fill": "#ffffff", "box": True, "position": "center"},
            motion={"type": "fade_in"},
            width=1920,
            height=1080,
        )
        shape = next(e for e in clip_top.metadata["mg_def"]["elements"] if e["type"] == "shape")
        assert shape["y"] < 100.0, shape

        mg_extra = build_text_mgdef(
            {
                "animation_id": "t_extra",
                "elements": [
                    {"type": "text", "content": "主"},
                    {"type": "text", "content": "副", "color": "#ff0000", "keyframes": [{"time": 0, "opacity": 0}, {"time": 2.0, "opacity": 1}]},
                ],
            },
            text="主",
            style={"font_size": 56, "fill": "#ffffff"},
            motion={"type": "fade_in"},
            width=1920,
            height=1080,
            display_sec=2.0,
        )
        ok, errs = validate_mg_json(mg_extra)
        assert ok, errs
        assert "color" not in mg_extra["elements"][1]
        assert mg_extra["elements"][1]["font_color"] == "#ff0000"
    finally:
        TextMotionRegistry.unregister_plugin("__b010_test_core2__")


def test_hooks_guard_none_and_non_dict_context() -> None:
    for bad in (None, "bad", 123, {"renderers": "bad_type"}):
        r = register_diagrams(bad)  # type: ignore[arg-type]
        assert len(r["renderers"]) == 12
    for bad in (None, "bad", 123, {"presets": "bad_type"}):
        p = register_style_presets(bad)  # type: ignore[arg-type]
        assert "gold_black" in p["presets"]


def test_style_interpreter_and_custom_style_edge_cases(monkeypatch) -> None:
    from clipwright.services.llm import LLMService

    # 1) Empty font_color must not overwrite valid text_color
    res = asyncio.run(
        StyleInterpreter.interpret({"primary_color": "#111111", "font_color": "", "text_color": "#666666"}, {})
    )
    assert res["font_color"] == "#666666" and res["text_color"] == "#666666"

    # 2) Non-dict identity must not crash
    res_bad_id = asyncio.run(StyleInterpreter.interpret({}, {"identity": "bad"}))
    assert res_bad_id["font_color"] == res_bad_id["text_color"]

    # 3) Unclosed <think> prefix before JSON
    async def _fake_ask(self, prompt, **kwargs):  # noqa: ANN001, ANN003
        return type(
            "R", (),
            {"success": True, "content": '<think>unclosed {"fake": 1}\n{"primary_color":"#bb0000","text_color":"#eeeeee"}'},
        )()

    monkeypatch.setattr(LLMService, "ask", _fake_ask)
    res_think = asyncio.run(StyleInterpreter.interpret({"palette": "红黑"}, {}))
    assert res_think["primary_color"] == "#bb0000" and res_think["font_color"] == "#eeeeee"

    # 4) CustomStylePlugin per-layer priority sync
    cs = CustomStylePlugin()
    cs.config = {"style_overrides": {"font_color": "#ff0000"}}
    res_cs = asyncio.run(cs.interpret({"custom_style": {"text_color": "#00ff00"}}, {}))
    assert res_cs["font_color"] == "#00ff00" and res_cs["text_color"] == "#00ff00"

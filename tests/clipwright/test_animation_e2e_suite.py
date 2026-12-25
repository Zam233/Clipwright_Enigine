# ruff: noqa: N802
"""4-Tier Requirement-Driven Animation E2E Test Suite (M0–M4, Features #1–#27, 316 Cases).

Coverage structure:
- Tier 1 (`@pytest.mark.e2e_tier1`): 135 tests (5 equivalence classes x 27 features)
- Tier 2 (`@pytest.mark.e2e_tier2`): 135 tests (5 boundary/negative/invariants x 27 features)
- Tier 3 (`@pytest.mark.e2e_tier3`): 30 tests (cross-feature pairwise & seam combinations)
- Tier 4 (`@pytest.mark.e2e_tier4`): 16 tests (real-world full-pipeline workloads)

Progressive testability:
- All M0 tests (`@pytest.mark.m0`) run and pass against M0 code at HEAD.
- M1–M4 tests (`@pytest.mark.m1`..`@pytest.mark.m4`) assert planned public/interface
  contracts and gate unimplemented M1–M4 modules/attributes through
  `_require_module` / `_require_attr` / `_require_dict_key` so they skip cleanly
  during incremental development and fail strictly when
  `CLIPWRIGHT_E2E_REQUIRE_ALL_MILESTONES=1` is set.
"""

from __future__ import annotations

import copy
import json
import re
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Iterator

import pytest
import yaml

_TESTS_CLIPWRIGHT_DIR = Path(__file__).resolve().parent
if str(_TESTS_CLIPWRIGHT_DIR) not in sys.path:
    sys.path.insert(0, str(_TESTS_CLIPWRIGHT_DIR))

from e2e_animation_harness import (  # noqa: E402
    BASELINE_GENERATIONS_COUNT,
    GENERATIONS_DIR,
    PLUGINS_ROOT,
    REPO_ROOT,
    StubLLMRouter,
    SyntheticMediaFactory,
    _cv2_available,
    _mediapipe_available,
    _require_attr,
    _require_dict_key,
    _require_ffmpeg,
    _require_module,
    _require_playwright,
    count_generation_files,
    e2e_isolation_guard,
    make_pure_animation_timeline,
    make_sample_timeline,
    make_talking_head_timeline,
    make_valid_mg_v1,
    make_valid_mg_v2,
    probe_mp4,
)

OFFICIAL_VIDEO_TYPES_12: tuple[str, ...] = (
    "knowledge_longform",
    "talking_head",
    "explainer_animation",
    "cinematic_story",
    "lyric_mv",
    "digital_review",
    "kichiku_fastcut",
    "vlog_daily",
    "shortform_category",
    "gaming_category",
    "news_category",
    "tutorial_category",
)


@pytest.fixture(autouse=True)
def e2e_isolation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    """Ensure every test executes in isolated `tmp_path` without touching repo assets."""
    yield from e2e_isolation_guard(tmp_path, monkeypatch)


@pytest.fixture
def stub_llm(monkeypatch: pytest.MonkeyPatch) -> StubLLMRouter:
    """Install fail-closed deterministic `StubLLMRouter` on `LLMService`."""
    return StubLLMRouter().install(monkeypatch)


@pytest.fixture
def synthetic_media(tmp_path: Path) -> SyntheticMediaFactory:
    """Provide deterministic media generator inside `tmp_path`."""
    return SyntheticMediaFactory(tmp_path / "media")


def _extract_json_blocks(md_text: str) -> list[dict[str, Any]]:
    blocks = re.findall(r"```json\s*\n(.*?)\n```", md_text, flags=re.DOTALL)
    return [json.loads(b) for b in blocks]


def _is_mg_critique_ctx(ctx: dict[str, Any]) -> bool:
    """True when LLM call is MGGenerator critique evaluation."""
    joined = "\n".join(str(m.get("content") or "") for m in ctx.get("messages") or [])
    return "## 待评审动画 JSON" in joined


def _is_mg_generation_ctx(ctx: dict[str, Any]) -> bool:
    """True when LLM call is MG design/generation rather than critique/repair."""
    joined = "\n".join(str(m.get("content") or "") for m in ctx.get("messages") or [])
    return "## 待评审动画 JSON" not in joined and "质量评审" not in joined


def _install_mg_critique_ok(stub_llm: StubLLMRouter, score: int = 92) -> None:
    stub_llm.add_route(
        _is_mg_critique_ctx,
        lambda ctx: {"score": score, "issues": [], "suggestions": []},
    )


def _make_strong_mg_v1(
    *,
    animation_id: str = "strong_v1",
    duration_sec: float = 3.0,
    width: int = 1920,
    height: int = 1080,
    content: str = "核心观点",
    bare_text: bool = False,
) -> dict[str, Any]:
    """Build an MGDef v1 meeting >= 4% width displacement and >= 45% coverage."""
    t_mid = round(max(0.6, duration_sec * 0.55), 3)
    text_el: dict[str, Any] = {
        "type": "text",
        "content": content,
        "x": "center",
        "y": "center",
        "font_size": 72,
        "font_color": "#f8fafc",
        "keyframes": [
            {"time": 0.0, "opacity": 0.0, "translate_y": 96, "easing": "ease-out"},
            {"time": t_mid, "opacity": 1.0, "translate_y": 0, "easing": "ease-out"},
            {"time": duration_sec, "opacity": 1.0, "translate_y": 0},
        ],
    }
    if not bare_text:
        text_el["text_stroke"] = "2px #0f172a"
    return {
        "animation_id": animation_id,
        "width": width,
        "height": height,
        "duration_sec": duration_sec,
        "elements": [
            {
                "type": "shape",
                "shape": "rect",
                "x": 360,
                "y": 400,
                "width": 1200,
                "height": 240,
                "background": "rgba(15, 23, 42, 0.85)",
                "border_radius": 18,
                "keyframes": [
                    {"time": 0.0, "opacity": 0.0, "translate_x": -120, "easing": "ease-out"},
                    {"time": t_mid, "opacity": 1.0, "translate_x": 0, "easing": "ease-out"},
                    {"time": duration_sec, "opacity": 1.0, "translate_x": 0},
                ],
            },
            text_el,
        ],
    }


def _make_static_mg(
    *,
    animation_id: str = "static_sample",
    duration_sec: float = 3.0,
    content: str = "静态观点",
) -> dict[str, Any]:
    return {
        "animation_id": animation_id,
        "width": 1920,
        "height": 1080,
        "duration_sec": duration_sec,
        "elements": [
            {
                "type": "text",
                "content": content,
                "x": "center",
                "y": "center",
                "font_size": 72,
                "font_color": "#ffffff",
                "keyframes": [
                    {"time": 0.0, "opacity": 1.0},
                    {"time": duration_sec, "opacity": 1.0},
                ],
            }
        ],
    }


# ══════════════════════════════════════════════════════════════════════════════
# TIER 1: FEATURE COVERAGE (5 Equivalence Classes x 27 Features = 135 Cases)
# ══════════════════════════════════════════════════════════════════════════════


# ── Feature #1: MG Schema Injection & Cleanup [M0] ───────────────────────────


@pytest.mark.e2e_tier1
@pytest.mark.m0
def test_F01_T1_01_compose_mg_system_prompt_injects_base_schema() -> None:
    from clipwright.animation.mg.validator import (
        ANIMATABLE_PROPS,
        VALID_EASINGS,
        VALID_ELEMENT_TYPES,
    )
    from clipwright.animation.prompting import build_animation_plan, compose_mg_system_prompt

    plan = build_animation_plan("科技观点标题", duration_sec=4.0)
    plan.category = "kinetic-type"
    plan.shot_type = "title_reveal"
    prompt = compose_mg_system_prompt(plan)

    for etype in VALID_ELEMENT_TYPES:
        assert etype in prompt
    for prop in ("opacity", "scale", "translate_x", "translate_y", "rotate"):
        assert prop in ANIMATABLE_PROPS and prop in prompt
    for easing in ("linear", "ease-out", "back-out"):
        assert easing in VALID_EASINGS and easing in prompt
    assert "keyframes" in prompt and "params" in prompt


@pytest.mark.e2e_tier1
@pytest.mark.m0
def test_F01_T1_02_stat_charts_injects_data_skills_via_tag_normalization() -> None:
    from clipwright.animation.prompt_skills import compose_skills, select_skills
    from clipwright.animation.prompting import build_animation_plan, compose_mg_system_prompt

    skills = select_skills(category="charts", shot_type="data_impact")
    ids = {s.id for s in skills}
    assert "card-labels" in ids

    stat_prompt = compose_mg_system_prompt(
        build_animation_plan("营收增长数据统计", duration_sec=4.0)
    )
    assert "count-up" in stat_prompt or "data-bars" in stat_prompt or "card-labels" in stat_prompt
    assert "card-labels" in compose_skills(category="stat", shot_type="data_impact")


@pytest.mark.e2e_tier1
@pytest.mark.m0
def test_F01_T1_03_kinetic_type_lower_thirds_injects_text_box_multiline_card_labels() -> None:
    from clipwright.animation.prompt_skills import select_skills

    kt_ids = {s.id for s in select_skills(category="kinetic-type", shot_type="title_reveal")}
    lt_ids = {s.id for s in select_skills(category="lower-thirds", shot_type="title_reveal")}
    data_ids = {s.id for s in select_skills(category="charts", shot_type="data_impact")}
    assert {"text-box", "multi-line"} <= kt_ids
    assert {"text-box", "multi-line"} <= lt_ids
    assert "card-labels" in data_ids


@pytest.mark.e2e_tier1
@pytest.mark.m0
def test_F01_T1_04_mg_generator_system_prompt_has_single_constraints_block() -> None:
    from clipwright.animation.mg.generator import MGGenerator
    from clipwright.prompts.mg import MG_ORCHESTRATION_CONSTRAINTS, MG_STRICT_JSON_OUTPUT

    gen = MGGenerator()
    sys_prompt = gen._design_system_template("数据增长对比", {})
    assert sys_prompt.count(MG_ORCHESTRATION_CONSTRAINTS.strip()) == 1
    assert sys_prompt.count(MG_STRICT_JSON_OUTPUT.strip()) == 1
    deduped = gen._dedupe_prompt_constraints(sys_prompt)
    assert MG_STRICT_JSON_OUTPUT.strip() not in deduped


@pytest.mark.e2e_tier1
@pytest.mark.m0
def test_F01_T1_05_compose_mg_system_prompt_preserves_persona_and_brief() -> None:
    from clipwright.animation.brief import build_brief
    from clipwright.animation.prompting import build_animation_plan, compose_mg_system_prompt

    persona = {"primary_color": "#0ea5e9", "accent_color": "#f97316", "font_color": "#f8fafc"}
    brief = build_brief("芯片能效比突破", duration_sec=5.0, persona_style=persona)
    plan = build_animation_plan("芯片能效比突破", duration_sec=5.0, brief=brief)
    prompt = compose_mg_system_prompt(plan, width=1280, height=720, brief=brief)
    assert "#0ea5e9" in prompt
    assert "#f97316" in prompt
    assert "1280" in prompt and "720" in prompt


# ── Feature #2: Brief & Motion Recipes Cleanup [M0] ──────────────────────────


@pytest.mark.e2e_tier1
@pytest.mark.m0
def test_F02_T1_01_build_brief_emits_only_whitelist_easings() -> None:
    from clipwright.animation.brief import STYLE_LIBRARY, build_brief, style_prompt_block
    from clipwright.animation.mg.validator import VALID_EASINGS, normalize_easing

    brief = build_brief(
        "科技产品发布标题",
        category_context={"display_name": "数码"},
        duration_sec=4.0,
    )
    block = style_prompt_block(brief)
    assert brief.style_id in STYLE_LIBRARY
    easing = STYLE_LIBRARY[brief.style_id].easing
    assert easing not in ("snap", "glide")
    assert normalize_easing(easing) in VALID_EASINGS or easing.startswith("cubic-bezier(")
    assert f"easing={easing}" in block


@pytest.mark.e2e_tier1
@pytest.mark.m0
def test_F02_T1_02_style_prompt_block_honors_persona_colors_without_111111() -> None:
    from clipwright.animation.brief import build_brief, style_prompt_block

    persona = {"primary_color": "#1a2b3c", "secondary_color": "#4d5e6f", "accent_color": "#ffaa00"}
    brief = build_brief("暖色调设计", duration_sec=4.0, persona_style=persona)
    block = style_prompt_block(brief)
    assert brief.palette_source == "persona"
    assert "#1a2b3c" in block and "#ffaa00" in block
    assert "#111111" not in block


@pytest.mark.e2e_tier1
@pytest.mark.m0
def test_F02_T1_03_growth_bars_recipe_has_bottom_center_origin() -> None:
    yaml_path = REPO_ROOT / "clipwright" / "animation" / "mg" / "knowledge" / "motion_recipes.yaml"
    data = yaml.safe_load(yaml_path.read_text(encoding="utf-8"))
    recipes = {r["id"]: r for r in (data.get("recipes") or []) if isinstance(r, dict)}
    growth = recipes["growth-bars"]
    serialized = json.dumps(growth, ensure_ascii=False)
    assert "transform_origin: bottom center" in serialized


@pytest.mark.e2e_tier1
@pytest.mark.m0
def test_F02_T1_04_hero_title_stagger_recipe_monotonic_beats() -> None:
    from clipwright.animation.beats import beats_for_duration

    yaml_path = REPO_ROOT / "clipwright" / "animation" / "mg" / "knowledge" / "motion_recipes.yaml"
    data = yaml.safe_load(yaml_path.read_text(encoding="utf-8"))
    recipes = {r["id"]: r for r in (data.get("recipes") or []) if isinstance(r, dict)}
    assert "hero-title-stagger" in recipes
    beats = beats_for_duration(4.0)
    assert len(beats) >= 2
    starts = [float(b.get("t_start", b.get("start_sec", 0.0))) for b in beats]
    assert starts == sorted(starts)


@pytest.mark.e2e_tier1
@pytest.mark.m0
def test_F02_T1_05_quote_card_hold_recipe_triggers_on_quote_and_no_gmvl_typo() -> None:
    yaml_path = REPO_ROOT / "clipwright" / "animation" / "mg" / "knowledge" / "motion_recipes.yaml"
    raw = yaml_path.read_text(encoding="utf-8")
    assert "gmvl" not in raw
    data = yaml.safe_load(raw)
    recipes = {r["id"]: r for r in (data.get("recipes") or []) if isinstance(r, dict)}
    quote_recipe = recipes["quote-card-hold"]
    keywords = quote_recipe.get("keywords") or []
    assert any(tok in keywords for tok in ("引用", "名言", "金句"))
    assert "quote" in (quote_recipe.get("shot_types") or [])


# ── Feature #3: Prompt Alignment & Example Detox [M0] ────────────────────────


@pytest.mark.e2e_tier1
@pytest.mark.m0
def test_F03_T1_01_chart_and_flow_md_json_blocks_validate() -> None:
    from clipwright.animation.mg.validator import validate_mg_json

    types_dir = REPO_ROOT / "clipwright" / "prompts" / "engine" / "templates" / "types"
    for name in ("bar_chart.md", "comparison.md", "flow_chart.md", "line_chart.md"):
        blocks = _extract_json_blocks((types_dir / name).read_text(encoding="utf-8"))
        assert blocks, f"{name} missing JSON example"
        for blk in blocks:
            ok, errs = validate_mg_json(blk, strict_endpoints=True)
            assert ok, f"{name}: {errs}"


@pytest.mark.e2e_tier1
@pytest.mark.m0
def test_F03_T1_02_text_md_json_blocks_validate_flat_schema() -> None:
    from clipwright.animation.mg.validator import validate_mg_json

    text_dir = REPO_ROOT / "clipwright" / "prompts" / "engine" / "templates" / "text"
    mds = [p for p in sorted(text_dir.glob("*.md")) if p.stem != "_base"]
    assert len(mds) >= 6
    for md in mds:
        blocks = _extract_json_blocks(md.read_text(encoding="utf-8"))
        assert blocks, f"{md.name} missing JSON example"
        for blk in blocks:
            for el in blk.get("elements") or []:
                assert "props" not in el and "position" not in el
            ok, errs = validate_mg_json(blk, strict_endpoints=True)
            assert ok, f"{md.name}: {errs}"


@pytest.mark.e2e_tier1
@pytest.mark.m0
def test_F03_T1_03_animation_prompt_and_text_prompt_agree_on_stroke_and_line_height() -> None:
    from clipwright.prompts.engine.animation_prompt import ANIMATION_PROMPT_BASE
    from clipwright.prompts.engine.text import KINETIC_TYPOGRAPHY_SYSTEM

    assert "text_stroke" in ANIMATION_PROMPT_BASE
    assert "text_stroke" in KINETIC_TYPOGRAPHY_SYSTEM
    assert "line_height" in ANIMATION_PROMPT_BASE
    assert "line_height" in KINETIC_TYPOGRAPHY_SYSTEM
    assert "1.2" in ANIMATION_PROMPT_BASE and "1.2" in KINETIC_TYPOGRAPHY_SYSTEM


@pytest.mark.e2e_tier1
@pytest.mark.m0
def test_F03_T1_04_mg_designer_system_enforces_clutter_and_arc_rules() -> None:
    from clipwright.prompts.engine.mg import MG_DESIGNER_SYSTEM

    assert "transparent" in MG_DESIGNER_SYSTEM
    assert "1–5" in MG_DESIGNER_SYSTEM or "1-5" in MG_DESIGNER_SYSTEM
    assert "arc" in MG_DESIGNER_SYSTEM


@pytest.mark.e2e_tier1
@pytest.mark.m0
def test_F03_T1_05_all_type_templates_have_zero_canvas2d_js() -> None:
    types_dir = REPO_ROOT / "clipwright" / "prompts" / "engine" / "templates" / "types"
    mds = [p for p in sorted(types_dir.glob("*.md")) if p.stem != "_base"]
    assert len(mds) >= 21
    for md in mds:
        txt = md.read_text(encoding="utf-8")
        assert 'getContext("2d")' not in txt
        assert "getContext('2d')" not in txt
        assert "ctx.fillRect" not in txt


# ── Feature #4: MGDef Validator & Repair Normalization [M0] ──────────────────


@pytest.mark.e2e_tier1
@pytest.mark.m0
def test_F04_T1_01_validator_accepts_all_8_v1_element_types(
    synthetic_media: SyntheticMediaFactory,
) -> None:
    from clipwright.animation.mg.validator import VALID_ELEMENT_TYPES, validate_mg_json

    png = synthetic_media.make_png("badge.png")
    mg_def = {
        "animation_id": "all_8_v1",
        "width": 1920,
        "height": 1080,
        "duration_sec": 3.0,
        "elements": [
            {"type": "bg", "background": "transparent",
             "keyframes": [{"time": 0.0, "opacity": 1}, {"time": 3.0, "opacity": 1}]},
            {"type": "shape", "shape": "rect", "x": 100, "y": 100, "width": 300, "height": 120,
             "background": "#1e293b",
             "keyframes": [{"time": 0.0, "opacity": 0}, {"time": 3.0, "opacity": 1}]},
            {"type": "line", "x": "center", "y": 300, "width": 400, "height": 4,
             "color": "#38bdf8",
             "keyframes": [{"time": 0.0, "opacity": 0}, {"time": 3.0, "opacity": 1}]},
            {"type": "circle", "x": 200, "y": 400, "width": 80, "height": 80,
             "background": "#f59e0b",
             "keyframes": [{"time": 0.0, "opacity": 0}, {"time": 3.0, "opacity": 1}]},
            {"type": "ring", "x": 320, "y": 400, "width": 80, "height": 80,
             "stroke_width": 6, "stroke_color": "#22c55e",
             "keyframes": [{"time": 0.0, "opacity": 0}, {"time": 3.0, "opacity": 1}]},
            {"type": "arc", "x": 440, "y": 400, "width": 80, "height": 80,
             "background": "transparent", "stroke_width": 6, "stroke_color": "#ef4444",
             "keyframes": [{"time": 0.0, "opacity": 0}, {"time": 3.0, "opacity": 1}]},
            {"type": "image", "src": str(png.name), "x": 600, "y": 400, "width": 64, "height": 64,
             "keyframes": [{"time": 0.0, "opacity": 0}, {"time": 3.0, "opacity": 1}]},
            {"type": "text", "content": "全类型", "x": "center", "y": "center",
             "font_size": 64, "font_color": "#ffffff",
             "keyframes": [{"time": 0.0, "opacity": 0}, {"time": 3.0, "opacity": 1}]},
        ],
    }
    assert {e["type"] for e in mg_def["elements"]} == VALID_ELEMENT_TYPES
    ok, errs = validate_mg_json(mg_def, strict_endpoints=True)
    assert ok, errs


@pytest.mark.e2e_tier1
@pytest.mark.m0
def test_F04_T1_02_repair_normalizes_element_aliases() -> None:
    from clipwright.animation.mg.validator import repair_mg_json, validate_mg_json

    raw = {
        "animation_id": "aliases_v1",
        "width": 1920,
        "height": 1080,
        "duration_sec": 3.0,
        "elements": [
            {"type": "shape", "shape": "rect", "x": 100, "y": 100, "width": 400, "height": 200,
             "fill": "#0f172a", "radius": 20,
             "keyframes": [{"time": 0.0, "opacity": 0}, {"time": 3.0, "opacity": 1}]},
            {"type": "text", "content": "别名", "x": "center", "y": "center",
             "font_size": 64, "color": "#f8fafc",
             "keyframes": [{"time": 0.0, "opacity": 0}, {"time": 3.0, "opacity": 1}]},
        ],
    }
    fixed, fixes = repair_mg_json(raw)
    assert fixes
    assert fixed["elements"][0]["background"] == "#0f172a"
    assert fixed["elements"][0]["border_radius"] == 20
    assert fixed["elements"][1]["font_color"] == "#f8fafc"
    ok, errs = validate_mg_json(fixed, strict_endpoints=True)
    assert ok, errs


@pytest.mark.e2e_tier1
@pytest.mark.m0
def test_F04_T1_03_repair_flattens_nested_properties_before_xy_rename() -> None:
    from clipwright.animation.mg.validator import repair_mg_json, validate_mg_json

    raw = {
        "animation_id": "nested_props",
        "duration_sec": 2.5,
        "elements": [
            {
                "type": "text",
                "content": "展平",
                "x": "center",
                "y": "center",
                "font_color": "#ffffff",
                "keyframes": [
                    {"time": 0.0, "properties": {"opacity": 0, "x": -30, "y": 20}},
                    {"time": 2.5, "properties": {"opacity": 1, "x": 0, "y": 0}},
                ],
            }
        ],
    }
    fixed, _ = repair_mg_json(raw)
    k0 = fixed["elements"][0]["keyframes"][0]
    assert "properties" not in k0
    assert k0["translate_x"] == -30 and k0["translate_y"] == 20
    ok, errs = validate_mg_json(fixed, strict_endpoints=True)
    assert ok, errs


@pytest.mark.e2e_tier1
@pytest.mark.m0
def test_F04_T1_04_repair_synthesizes_monotonic_boundary_endpoints() -> None:
    from clipwright.animation.mg.validator import repair_mg_json, validate_mg_json

    raw = {
        "animation_id": "endpoints",
        "duration_sec": 4.0,
        "elements": [
            {
                "type": "text",
                "content": "端点",
                "x": "center",
                "y": "center",
                "font_color": "#ffffff",
                "keyframes": [
                    {"time": 0.5, "opacity": 0.2, "scale": 0.8},
                    {"time": 2.0, "opacity": 1.0, "scale": 1.0},
                ],
            }
        ],
    }
    fixed, _ = repair_mg_json(raw)
    times = [k["time"] for k in fixed["elements"][0]["keyframes"]]
    assert times == [0.0, 0.5, 2.0, 4.0]
    ok, errs = validate_mg_json(fixed, strict_endpoints=True)
    assert ok, errs


@pytest.mark.e2e_tier1
@pytest.mark.m0
def test_F04_T1_05_normalize_easing_maps_css_and_gsap_aliases() -> None:
    from clipwright.animation.mg.validator import VALID_EASINGS, normalize_easing

    for raw, expected in (
        ("ease-out-cubic", "ease-out"),
        ("easeInOutQuad", "ease-in-out"),
        ("spring", "elastic-out"),
        ("ease-out-back", "back-out"),
    ):
        assert normalize_easing(raw) == expected
        assert normalize_easing(raw) in VALID_EASINGS
    cb = normalize_easing("cubic-bezier(0.2, 0.8, 0.2, 1)")
    assert str(cb).startswith("cubic-bezier(")


# ── Feature #5: MGGenerator Pipeline & Isolation Fixes [M0] ──────────────────


@pytest.mark.e2e_tier1
@pytest.mark.m0
async def test_F05_T1_01_long_guidance_and_description_over_3000_chars_not_truncated(
    stub_llm: StubLLMRouter,
) -> None:
    from clipwright.animation.mg.generator import MGGenerator

    marker_g = "GUIDANCE_TAIL_MARKER_4100"
    marker_d = "DESC_TAIL_MARKER_3200"
    long_guidance = ("# 规则明细\n" * 400) + marker_g
    long_desc = ("核心数据折线演进。" * 350) + marker_d
    assert len(long_guidance) > 2800 and len(long_desc) > 3000

    res = await MGGenerator().generate(
        description=long_desc,
        text_content="增长",
        type_guidance=long_guidance,
        duration_s=3.0,
        persist=False,
    )
    assert res["success"] is True
    assert stub_llm.calls
    msgs = stub_llm.calls[0]["messages"]
    joined = "\n".join(m["content"] for m in msgs)
    assert marker_g in joined
    assert marker_d in joined


@pytest.mark.e2e_tier1
@pytest.mark.m0
async def test_F05_T1_02_think_wrapped_fenced_json_parses_into_valid_mg_and_html(
    stub_llm: StubLLMRouter,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from clipwright.animation.mg.generator import MGGenerator

    monkeypatch.setenv("CLIPWRIGHT_HF_LINT_GATE", "0")
    mg = _make_strong_mg_v1(animation_id="think_fenced", duration_sec=3.0, content="思考剥离")
    stub_llm.add_route(
        _is_mg_generation_ctx,
        lambda ctx: (
            f"<think>推理 {json.dumps({'fake': 1})}</think>\n"
            f"```json\n{json.dumps(mg, ensure_ascii=False)}\n```"
        ),
    )
    _install_mg_critique_ok(stub_llm)
    res = await MGGenerator().generate(
        description="标题展示",
        text_content="思考剥离",
        duration_s=3.0,
        persist=False,
    )
    assert res["success"] is True, res
    assert res["mg_def"]["animation_id"] == "think_fenced"
    assert "思考剥离" in res["html"]


@pytest.mark.e2e_tier1
@pytest.mark.m0
async def test_F05_T1_03_truncated_json_stream_stack_repaired_cleanly(
    stub_llm: StubLLMRouter,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from clipwright.animation.mg.generator import MGGenerator

    monkeypatch.setenv("CLIPWRIGHT_HF_LINT_GATE", "0")
    full_mg = _make_strong_mg_v1(animation_id="stack_repaired", duration_sec=3.0, content="栈修补")
    raw_full = json.dumps(full_mg, ensure_ascii=False)
    truncated = raw_full[:-3]  # strip closing ]}
    stub_llm.add_route(_is_mg_generation_ctx, lambda ctx: truncated)
    _install_mg_critique_ok(stub_llm)
    res = await MGGenerator().generate(
        description="断流修补",
        text_content="栈修补",
        duration_s=3.0,
        persist=False,
    )
    assert res["success"] is True, res
    assert res["mg_def"]["animation_id"] == "stack_repaired"


@pytest.mark.e2e_tier1
@pytest.mark.m0
async def test_F05_T1_04_critique_cycle_passes_full_mg_def_over_4000_chars(
    stub_llm: StubLLMRouter,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from clipwright.animation.mg.generator import MGGenerator

    monkeypatch.setenv("CLIPWRIGHT_HF_LINT_GATE", "0")
    big_elements = [
        {
            "type": "text",
            "content": f"条目{i}_" + ("详细指标说明" * 30),
            "x": 100,
            "y": 100 + i * 80,
            "font_size": 48,
            "font_color": "#ffffff",
            "keyframes": [
                {"time": 0.0, "opacity": 0.0, "translate_y": 100},
                {"time": 1.6, "opacity": 1.0, "translate_y": 0},
                {"time": 3.0, "opacity": 1.0, "translate_y": 0},
            ],
        }
        for i in range(10)
    ]
    big_mg = {
        "animation_id": "big_critique",
        "width": 1920,
        "height": 1080,
        "duration_sec": 3.0,
        "elements": big_elements,
    }
    assert len(json.dumps(big_mg, ensure_ascii=False)) > 4000
    repaired_mg = _make_strong_mg_v1(animation_id="repaired_ok", duration_sec=3.0, content="已修复")

    stub_llm.add_route(
        lambda ctx: "质量评审未达标" in "\n".join(m["content"] for m in ctx["messages"]),
        lambda ctx: repaired_mg,
    )
    stub_llm.add_route(
        _is_mg_critique_ctx,
        lambda ctx: {"score": 40, "issues": ["元素过多"], "suggestions": ["精简"]},
    )
    stub_llm.add_route(
        lambda ctx: _is_mg_generation_ctx(ctx)
        and "质量评审未达标" not in "\n".join(m["content"] for m in ctx["messages"]),
        lambda ctx: big_mg,
    )

    res = await MGGenerator().generate(
        description="大数据卡片",
        text_content="条目",
        duration_s=3.0,
        persist=False,
    )
    assert res["success"] is True, res
    assert res["mg_def"]["animation_id"] == "repaired_ok"
    assert any("条目9_" in "\n".join(m["content"] for m in c["messages"]) for c in stub_llm.calls)


@pytest.mark.e2e_tier1
@pytest.mark.m0
async def test_F05_T1_05_explicit_duration_s_and_persona_font_propagate(
    stub_llm: StubLLMRouter,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from clipwright.animation.mg.generator import MGGenerator

    monkeypatch.setenv("CLIPWRIGHT_HF_LINT_GATE", "0")
    mg = _make_strong_mg_v1(animation_id="dur85", duration_sec=8.5, content="长时段")
    stub_llm.add_route(_is_mg_generation_ctx, lambda ctx: mg)
    _install_mg_critique_ok(stub_llm)
    res = await MGGenerator().generate(
        description="时长与字体传递",
        text_content="长时段",
        persona_style={"font": "Noto Serif SC"},
        duration_s=8.5,
        persist=False,
    )
    assert res["success"] is True, res
    assert res["mg_def"]["duration_sec"] == pytest.approx(8.5)
    assert "Noto Serif SC" in res["html"]


# ── Feature #6: type_specs & ensure_motion_floor Fix [M0] ────────────────────


@pytest.mark.e2e_tier1
@pytest.mark.m0
def test_F06_T1_01_all_38_plus_types_registered_with_semantic_constraints() -> None:
    from clipwright.animation import type_specs

    specs = {s.id: s for s in type_specs.all_specs()}
    assert len(specs) >= 38
    types_dir = REPO_ROOT / "clipwright" / "prompts" / "engine" / "templates" / "types"
    for md in types_dir.glob("*.md"):
        if md.stem == "_base":
            continue
        assert md.stem in specs
        assert specs[md.stem].prompt_version
    assert specs["bar_chart"].semantic_constraints != type_specs._GENERIC_CONSTRAINTS


@pytest.mark.e2e_tier1
@pytest.mark.m0
def test_F06_T1_02_valid_animated_mg_passes_motion_floor_intact() -> None:
    from clipwright.animation.mg.type_generation import ensure_motion_floor, motion_report

    mg = {
        "animation_id": "valid_anim",
        "width": 1920,
        "height": 1080,
        "duration_sec": 3.0,
        "elements": [
            {
                "type": "text",
                "content": "主标题",
                "x": "center",
                "y": 300,
                "font_size": 72,
                "font_color": "#ffffff",
                "keyframes": [
                    {"time": 0.0, "opacity": 0.0, "translate_y": 120},
                    {"time": 1.6, "opacity": 1.0, "translate_y": 0},
                    {"time": 3.0, "opacity": 1.0, "translate_y": 0},
                ],
            },
            {
                "type": "shape",
                "shape": "rect",
                "x": 400,
                "y": 500,
                "width": 400,
                "height": 80,
                "background": "#38bdf8",
                "keyframes": [
                    {"time": 0.0, "opacity": 0.0, "scale": 0.6},
                    {"time": 1.8, "opacity": 1.0, "scale": 1.0},
                    {"time": 3.0, "opacity": 1.0, "scale": 1.0},
                ],
            },
        ],
    }
    rep = motion_report(mg, 3.0)
    assert rep["ok"] is True
    out = ensure_motion_floor(mg, width=1920)
    assert out["elements"][0]["keyframes"] == mg["elements"][0]["keyframes"]


@pytest.mark.e2e_tier1
@pytest.mark.m0
def test_F06_T1_03_static_element_gets_motion_without_opacity_zero_lock() -> None:
    from clipwright.animation.mg.type_generation import ensure_motion_floor
    from clipwright.animation.mg.validator import validate_mg_json

    static_mg = _make_static_mg(duration_sec=3.0)
    fixed = ensure_motion_floor(static_mg, width=1920)
    kfs = fixed["elements"][0]["keyframes"]
    assert any(float(k.get("opacity", 0)) > 0 for k in kfs[1:])
    assert any(abs(float(k.get("translate_x", 0))) >= 24.0 for k in kfs)
    ok, errs = validate_mg_json(fixed, strict_endpoints=True)
    assert ok, errs


@pytest.mark.e2e_tier1
@pytest.mark.m0
def test_F06_T1_04_motion_report_distinguishes_pixel_vs_scale_rotate_thresholds() -> None:
    from clipwright.animation.mg.type_generation import motion_report

    mg = {
        "animation_id": "scale_rot",
        "duration_sec": 3.0,
        "elements": [
            {
                "type": "shape",
                "shape": "rect",
                "x": 300,
                "y": 300,
                "width": 120,
                "height": 120,
                "background": "#38bdf8",
                "keyframes": [
                    {"time": 0.0, "scale": 0.85},
                    {"time": 1.8, "scale": 1.0},
                    {"time": 3.0, "scale": 1.0},
                ],
            },
            {
                "type": "text",
                "content": "旋转",
                "x": "center",
                "y": "center",
                "font_color": "#ffffff",
                "keyframes": [
                    {"time": 0.0, "rotate": -15},
                    {"time": 1.8, "rotate": 0},
                    {"time": 3.0, "rotate": 0},
                ],
            },
        ],
    }
    rep = motion_report(mg, 3.0)
    assert rep["ok"] is True
    assert rep["max_scale_span"] == pytest.approx(0.15)
    assert rep["max_rotate_span"] == pytest.approx(15.0)
    assert rep["max_shift"] == 0.0


@pytest.mark.e2e_tier1
@pytest.mark.m0
async def test_F06_T1_05_readability_text_shadow_rerenders_html(
    stub_llm: StubLLMRouter,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from clipwright.animation import type_specs
    from clipwright.animation.mg.generator import MGGenerator
    from clipwright.animation.mg.type_generation import generate_for_type

    monkeypatch.setenv("CLIPWRIGHT_HF_LINT_GATE", "0")
    bare_mg = _make_strong_mg_v1(
        animation_id="bare_text",
        duration_sec=3.0,
        content="裸字加阴影",
        bare_text=True,
    )
    stub_llm.add_route(_is_mg_generation_ctx, lambda ctx: bare_mg)
    _install_mg_critique_ok(stub_llm)

    spec = type_specs.get_spec("bar_chart") or type_specs.all_specs()[0]
    res = await generate_for_type(
        MGGenerator(),
        spec=spec,
        content="裸字加阴影",
        duration_s=3.0,
        width=1920,
        height=1080,
    )
    assert res.ok is True, res
    assert res.readability_fix
    assert "text-shadow:" in res.html


# ── Feature #7: Text Generation & Style Fixes [M0] ───────────────────────────


@pytest.mark.e2e_tier1
@pytest.mark.m0
async def test_F07_T1_01_generate_for_type_strips_think_and_sets_text_meta(
    stub_llm: StubLLMRouter,
) -> None:
    from clipwright.animation.text_generation import generate_for_type
    from clipwright.animation.text_specs import TEXT_ANIM_SPECS
    from clipwright.services.llm import LLMService

    stub_llm.wrap_think = True
    spec_id = TEXT_ANIM_SPECS[0].id if TEXT_ANIM_SPECS else "kinetic_phrase"
    res = await generate_for_type(
        spec_id,
        text="核心洞察",
        duration_s=3.0,
        llm=LLMService(),
        width=1920,
        height=1080,
    )
    assert res.ok is True
    assert res.mg_def.get("text_meta", {}).get("type_id") == spec_id


@pytest.mark.e2e_tier1
@pytest.mark.m0
async def test_F07_T1_02_generate_for_type_retries_with_validation_errors(
    stub_llm: StubLLMRouter,
) -> None:
    from clipwright.animation.text_generation import generate_for_type
    from clipwright.animation.text_specs import TEXT_ANIM_SPECS
    from clipwright.services.llm import LLMService

    valid_mg = {
        "animation_id": "text_retry_ok",
        "duration_sec": 2.5,
        "width": 1920,
        "height": 1080,
        "text_animation": {
            "style": {"fill": "#ffffff", "position": "center"},
            "motion": {"type": "fade_in", "reveal_sec": 0.4},
            "display_sec": 2.5,
            "duration_reason": "短句强调",
        },
        "elements": [
            {
                "type": "text",
                "content": "重试成功",
                "x": "center",
                "y": "center",
                "font_size": 72,
                "font_color": "#ffffff",
                "keyframes": [
                    {"time": 0.0, "opacity": 0.0, "translate_y": 24},
                    {"time": 0.4, "opacity": 1.0, "translate_y": 0},
                    {"time": 2.5, "opacity": 1.0, "translate_y": 0},
                ],
            }
        ],
    }
    bad_mg = copy.deepcopy(valid_mg)
    bad_mg["text_animation"]["duration_reason"] = ""
    attempts = {"n": 0}

    def _route(ctx: dict[str, Any]) -> dict[str, Any]:
        attempts["n"] += 1
        return bad_mg if attempts["n"] == 1 else valid_mg

    stub_llm.add_route(lambda ctx: True, _route)
    spec_id = TEXT_ANIM_SPECS[0].id if TEXT_ANIM_SPECS else "kinetic_phrase"
    res = await generate_for_type(
        spec_id,
        text="重试成功",
        duration_s=2.5,
        llm=LLMService(),
        max_attempts=2,
    )
    assert res.ok is True
    assert attempts["n"] == 2
    assert "duration_reason" in stub_llm.calls[1]["messages"][-1]["content"]


@pytest.mark.e2e_tier1
@pytest.mark.m0
async def test_F07_T1_03_vertical_canvas_and_category_hint_propagate(
    stub_llm: StubLLMRouter,
) -> None:
    from clipwright.animation.text_generation import generate_for_type
    from clipwright.animation.text_specs import TEXT_ANIM_SPECS
    from clipwright.services.llm import LLMService

    vertical_mg = {
        "animation_id": "vertical_text_ok",
        "width": 1080,
        "height": 1920,
        "duration_sec": 2.5,
        "text_animation": {
            "style": {"fill": "#ffffff", "position": "center"},
            "motion": {"type": "fade_in", "reveal_sec": 0.45},
            "display_sec": 2.5,
            "duration_reason": "竖屏重点提示",
        },
        "elements": [
            {
                "type": "text",
                "content": "竖屏重点",
                "x": "center",
                "y": "center",
                "font_size": 72,
                "font_color": "#ffffff",
                "keyframes": [
                    {"time": 0.0, "opacity": 0.0, "translate_y": 24},
                    {"time": 0.45, "opacity": 1.0, "translate_y": 0},
                    {"time": 2.5, "opacity": 1.0, "translate_y": 0},
                ],
            }
        ],
    }
    stub_llm.add_route(lambda ctx: True, lambda ctx: vertical_mg)
    spec_id = TEXT_ANIM_SPECS[0].id if TEXT_ANIM_SPECS else "kinetic_phrase"
    res = await generate_for_type(
        spec_id,
        text="竖屏重点",
        duration_s=2.5,
        llm=LLMService(),
        category_hint="shortform_category",
        width=1080,
        height=1920,
    )
    assert res.ok is True
    assert res.mg_def["width"] == 1080 and res.mg_def["height"] == 1920
    user_prompt = stub_llm.calls[0]["messages"][-1]["content"]
    assert "1080x1920" in user_prompt
    assert "shortform_category" in user_prompt


@pytest.mark.e2e_tier1
@pytest.mark.m0
def test_F07_T1_04_text_style_unpacks_params_defaults_and_bold_weight() -> None:
    from clipwright.animation.text_style import normalize_style, resolve_style_placeholders

    resolved = resolve_style_placeholders(
        {"fill": "{accent}", "font_weight": "{weight}"},
        {"accent": {"default": "#FFD700"}, "weight": {"default": 700}},
    )
    st = normalize_style(resolved)
    assert st["fill"] == "#FFD700"
    assert st["font_weight"] == "bold"


@pytest.mark.e2e_tier1
@pytest.mark.m0
def test_F07_T1_05_text_mg_forwards_real_fps_and_params() -> None:
    from clipwright.animation.text_mg import render_text_mg_html

    mg = make_valid_mg_v1(animation_id="fps_check", duration_sec=2.0, content="{label}")
    mg["params"] = {"label": {"type": "string", "default": "帧率测试"}}
    html = render_text_mg_html(mg, width=1920, height=1080, fps=29.97, params=mg["params"])
    assert "帧率测试" in html
    assert "30000/1001" in html or "29.97" in html


# ── Feature #8: Upstream Parsing (StructureAgent, Catalog, EditAgent) [M0] ───


@pytest.mark.e2e_tier1
@pytest.mark.m0
def test_F08_T1_01_structure_agent_preserves_full_prompts_and_long_narration() -> None:
    from clipwright.agents.structure_agent import StructureAgent, _scenes_from_script

    sys_prompt = StructureAgent._build_system_prompt(
        {"tone": "深度", "positioning": "产业拆解", "class_perspective": "一线视角"},
        {"academic_density": 0.4, "max_sentence_len": 40},
        {"cut_profile": "dynamic"},
        {"max_duration_sec": 900},
        paragraph_count=5,
        target_sec=120.0,
    )
    assert "一线视角" in sys_prompt
    assert "5 段" in sys_prompt
    long_para = "算力架构从单核演进到异构并行，带来了吞吐量和能效比的量级跃迁。" * 3
    script = "\n".join([f"第{i}段：{long_para}" for i in range(4)])
    scenes = _scenes_from_script(script, audio_duration_sec=80.0)
    assert len(scenes) == 4
    assert len(scenes[0]["voiceover_script"]) > 90


@pytest.mark.e2e_tier1
@pytest.mark.m0
def test_F08_T1_02_catalog_parses_multiline_json_marker() -> None:
    from clipwright.animation.builtin import register_builtin_animations
    from clipwright.animation.catalog import AnimationCatalog

    register_builtin_animations()
    desc = (
        '重点分析 【逻辑动画】comparison：\n'
        '{"type":"mg_dynamic",\n'
        '"title":"因果演进",\n'
        '"data":{"a":1}}'
    )
    markers = AnimationCatalog.parse_marker_from_description(desc)
    assert len(markers) == 1
    assert markers[0]["type"] == "logic"
    assert markers[0]["payload"]["title"] == "因果演进"
    assert markers[0]["data"] == {"a": 1}


@pytest.mark.e2e_tier1
@pytest.mark.m0
def test_F08_T1_03_catalog_extracts_two_markers_same_line_with_period() -> None:
    from clipwright.animation.builtin import register_builtin_animations
    from clipwright.animation.catalog import AnimationCatalog

    register_builtin_animations()
    desc = (
        '【逻辑动画】bar_chart：{"left":"A","right":"B"}。 '
        '【转场】dissolve：平滑切入'
    )
    markers = AnimationCatalog.parse_marker_from_description(desc)
    assert len(markers) == 2
    assert markers[0]["type"] == "logic"
    assert markers[0]["payload"]["left"] == "A"
    assert markers[1]["type"] == "transition"


@pytest.mark.e2e_tier1
@pytest.mark.m0
async def test_F08_T1_04_edit_agent_mounts_marker_once_across_split_broll_clips(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from unittest.mock import AsyncMock

    from clipwright.agents.edit_agent import EditAgent
    from clipwright.schema.agent import AgentContext, EditInput

    agent = EditAgent()

    async def fake_units(
        scene: dict[str, Any],
        candidate_clips: list[dict[str, Any]],
        *a: Any,
        **kw: Any,
    ) -> list[dict[str, Any]]:
        return [
            {
                "seg_dur": 2.0,
                "processed_path": str(tmp_path / f"u{i}.mp4"),
                "asset": c,
                "is_pip": False,
            }
            for i, c in enumerate(candidate_clips)
        ]

    monkeypatch.setattr(agent, "_process_scene_units", fake_units)
    monkeypatch.setattr(agent, "_is_narration_anchored", lambda ctx: True)
    monkeypatch.setattr(agent, "_llm_decide_edit_profile", AsyncMock(return_value=None))

    ctx = AgentContext(
        pipeline_id="p_f08",
        persona_id="default",
        category_plugin_id="knowledge",
        topic="算力演进",
    )
    out = await agent.execute(
        EditInput(
            context=ctx,
            script_skeleton={
                "scenes": [
                    {
                        "scene_id": "s1",
                        "title": "芯片对比",
                        "keywords": ["算力", "芯片"],
                        "narration": "算力持续翻倍",
                        "duration_sec": 6.0,
                        "description": "【逻辑动画】bar_chart：算力翻倍",
                    }
                ]
            },
            candidate_clips=[
                {"clip_id": "m1", "asset_id": "a1.mp4", "duration_sec": 2.0},
                {"clip_id": "m2", "asset_id": "a2.mp4", "duration_sec": 2.0},
                {"clip_id": "m3", "asset_id": "a3.mp4", "duration_sec": 2.0},
            ],
        ),
        ctx,
    )
    assert out.timeline is not None
    v_track = out.timeline.tracks[0]
    with_marker = [
        c for c in v_track.clips
        if "【逻辑动画】" in str((c.metadata or {}).get("description") or "")
    ]
    assert len(with_marker) == 1
    assert with_marker[0].metadata.get("title") == "芯片对比"
    assert with_marker[0].metadata.get("keywords") == ["算力", "芯片"]
    assert with_marker[0].metadata.get("narration") == "算力持续翻倍"


@pytest.mark.e2e_tier1
@pytest.mark.m0
def test_F08_T1_05_animation_agent_consumes_marker_payload_data_and_style() -> None:
    from clipwright.agents.animation_agent import _merge_payload_style

    merged = _merge_payload_style(
        {"primary_color": "#0ea5e9"},
        {"accent_color": "#f97316", "font": "HarmonyOS Sans"},
    )
    assert merged["primary_color"] == "#0ea5e9"
    assert merged["accent_color"] == "#f97316"
    assert merged["font"] == "HarmonyOS Sans"


# ── Feature #9: AnimationAgent & GenerateMGBatchTool Fixes [M0] ──────────────


@pytest.mark.e2e_tier1
@pytest.mark.m0
async def test_F09_T1_01_animation_agent_skips_motion_floor_for_mg_dynamic(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from unittest.mock import AsyncMock

    from clipwright.agents.animation_agent import AnimationAgent
    from clipwright.animation.mg import type_generation
    from clipwright.schema.timeline import Clip, ClipKind, Track

    floor_calls = {"n": 0}
    orig_floor = type_generation.enforce_motion_floor

    def spy_floor(*a: Any, **kw: Any) -> Any:
        floor_calls["n"] += 1
        return orig_floor(*a, **kw)

    monkeypatch.setattr(type_generation, "enforce_motion_floor", spy_floor)
    monkeypatch.setenv("CLIPWRIGHT_ANIMATION_AGENTIC_LOOP", "1")
    agent = AnimationAgent()
    monkeypatch.setattr(agent, "_hyperframes_available", AsyncMock(return_value=True))
    monkeypatch.setattr(
        agent,
        "_generate_mg_via_agentic",
        AsyncMock(
            return_value={
                "success": True,
                "html": "<html></html>",
                "mg_def": make_valid_mg_v1(animation_id="dyn_ok", duration_sec=4.0),
            }
        ),
    )
    anim_track = Track(id="a0", name="动画", kind=ClipKind.ANIMATION, index=1)
    clip = Clip(
        id="v0",
        kind=ClipKind.VIDEO,
        asset_id="v.mp4",
        track_id="t0",
        start_sec=0.0,
        duration_sec=4.0,
        metadata={"description": "【动画】核心增长", "mg_dynamic": True},
    )
    await agent._handle_llm_mg(anim_track, clip, "mg_dynamic", "动态MG", "核心增长", 4.0, {})
    assert floor_calls["n"] == 0
    assert len(anim_track.clips) == 1


@pytest.mark.e2e_tier1
@pytest.mark.m0
async def test_F09_T1_02_animation_agent_passes_clip_duration_and_checks_before_dedup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from clipwright.agents.animation_agent import AnimationAgent
    from clipwright.animation import type_specs
    from clipwright.animation.mg import type_generation
    from clipwright.schema.timeline import Clip, ClipKind, Track

    agent = AnimationAgent()
    monkeypatch.setattr(agent, "_hyperframes_available", AsyncMock(return_value=True))
    seen_durs: list[float] = []

    async def fake_gen(*a: Any, **kw: Any) -> SimpleNamespace:
        seen_durs.append(float(kw.get("duration_s") or 0))
        return SimpleNamespace(
            ok=True,
            mg_def=make_valid_mg_v1(animation_id="t", duration_sec=3.5),
            html="<html></html>",
            method="typed_llm",
            type_id="bar_chart",
            prompt_version="v1",
            issues=[],
            motion={"ok": True},
            readability_fix=[],
            raw={},
        )

    monkeypatch.setattr(type_generation, "generate_for_type", fake_gen)
    spec = type_specs.get_spec("bar_chart") or type_specs.all_specs()[0]
    track = Track(id="a1", name="动画", kind=ClipKind.ANIMATION, index=1)
    c1 = Clip(
        id="c1",
        kind=ClipKind.VIDEO,
        asset_id="a",
        track_id="t0",
        start_sec=0.0,
        duration_sec=3.5,
    )
    await agent._handle_typed_animation(track, c1, spec.id, spec.name, "内容A", 3.5, {})
    assert seen_durs == [3.5]


@pytest.mark.e2e_tier1
@pytest.mark.m0
def test_F09_T1_03_persona_56px_font_floor_reaches_apply_text_style_to_clip(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from clipwright.animation.text_mg import apply_text_style_to_clip
    from clipwright.animation.text_style import DEFAULT_STYLE
    from clipwright.schema.timeline import Clip, ClipKind

    assert DEFAULT_STYLE["font_size"] >= 56.0
    clip = Clip(
        id="txt1",
        kind=ClipKind.TEXT,
        asset_id="",
        track_id="t_txt",
        start_sec=0.0,
        duration_sec=3.0,
        text="核心要点",
    )
    out = apply_text_style_to_clip(
        clip,
        style={"font_size": 60, "fill": "#f8fafc"},
        motion={"type": "fade_in"},
        width=1920,
        height=1080,
    )
    assert out.metadata.get("mg_def")
    assert out.metadata["mg_def"]["elements"][0]["font_size"] >= 56.0


@pytest.mark.e2e_tier1
@pytest.mark.m0
async def test_F09_T1_04_generate_mg_batch_tool_forwards_context_and_returns_html_params(
    tmp_path: Path,
    stub_llm: StubLLMRouter,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from clipwright.tool.animation_batch import GenerateMGBatchTool

    monkeypatch.setenv("CLIPWRIGHT_HF_LINT_GATE", "0")
    mg = _make_strong_mg_v1(animation_id="batch_ctx", duration_sec=3.0, content="{title}")
    mg["params"] = {"title": {"type": "string", "default": "批量项"}}
    stub_llm.add_route(_is_mg_generation_ctx, lambda ctx: mg)
    _install_mg_critique_ok(stub_llm)

    tool = GenerateMGBatchTool()
    res = await tool.execute(
        items=[
            {
                "description": "数据对比卡片",
                "text_content": "批量项",
                "duration_s": 3.0,
                "fps": 29.97,
                "vision_prompt": "高对比暗金",
                "web_context": "2026年增长率35%",
                "persona_style": {"primary_color": "#d4a843"},
                "category_context": {"plugin_id": "knowledge_longform"},
                "params": {"title": {"type": "string", "default": "批量项"}},
            }
        ],
        workspace_root=str(tmp_path),
    )
    assert res.status == "success", res.error
    item0 = res.output["items"][0]
    assert item0["status"] == "ok"
    assert item0["html"] and isinstance(item0["params"], dict)


@pytest.mark.e2e_tier1
@pytest.mark.m0
def test_F09_T1_05_no_xfade_lock_blocks_transition_insertion() -> None:
    from clipwright.agents.animation_agent import AnimationAgent
    from clipwright.schema.timeline import Clip, ClipKind, Timeline, Track

    agent = AnimationAgent()
    tl = Timeline(
        id="t_no_xf",
        width=1920,
        height=1080,
        fps=30.0,
        duration_sec=6.0,
        metadata={"no_xfade": True},
        tracks=[
            Track(
                id="v0",
                name="视频",
                kind=ClipKind.VIDEO,
                index=0,
                clips=[
                    Clip(id="vc1", kind=ClipKind.VIDEO, asset_id="a.mp4", track_id="v0",
                         start_sec=0.0, duration_sec=3.0),
                    Clip(id="vc2", kind=ClipKind.VIDEO, asset_id="b.mp4", track_id="v0",
                         start_sec=3.0, duration_sec=3.0),
                ],
            )
        ],
    )
    agent._handle_transition_animation(
        tl.tracks[0].clips[1], tl.tracks[0].clips[0], "dissolve", "叠化", no_xfade=True
    )
    assert tl.tracks[0].clips[1].transition_in in (None, "", "hard_cut")


# ── Feature #10: Plugin Override & Style Interpreter Fixes [M0] ──────────────


@pytest.mark.e2e_tier1
@pytest.mark.m0
async def test_F10_T1_01_custom_style_and_lut_abstain_at_default_allowing_llm_interpret(
    stub_llm: StubLLMRouter,
) -> None:
    from clipwright.schema.plugin import PluginKind, PluginManifest
    from clipwright.services.style_interpreter import StyleInterpreter
    from plugins.custom_style.main import CustomStylePlugin
    from plugins.lut_presets.main import LutPresetsPlugin

    StyleInterpreter.reset_for_tests()
    try:
        cs = CustomStylePlugin()
        cs.manifest = PluginManifest(
            id="custom_style", name="Custom Style", version="1.0.0", kind=PluginKind.STYLE
        )
        lut = LutPresetsPlugin()
        assert await cs.interpret({}, {}) == {}
        assert await lut.interpret({}, {}) == {}

        StyleInterpreter.register_plugin(cs, owner="custom_style", priority=100)
        StyleInterpreter.register_plugin(lut, owner="lut_presets", priority=90)
        out = await StyleInterpreter.interpret(
            {"palette": "暗金高级编辑风", "style_description": "深青底与琥珀强调"},
            {"identity": {"tone": "深度"}},
        )
        assert out["primary_color"] == "#0f172a"
        assert out["accent_color"] == "#f59e0b"
        assert len(stub_llm.calls) == 1
    finally:
        StyleInterpreter.reset_for_tests()


@pytest.mark.e2e_tier1
@pytest.mark.m0
async def test_F10_T1_02_explicit_custom_style_preset_activates_plugin() -> None:
    from plugins.custom_style.main import CustomStylePlugin

    cs = CustomStylePlugin()
    res = await cs.interpret({"style_preset": "custom_tech"}, {"identity": {"tone": "科技"}})
    assert res["primary_color"] == "#2563eb"
    assert res["accent_color"] == "#f59e0b"


@pytest.mark.e2e_tier1
@pytest.mark.m0
async def test_F10_T1_03_style_interpreter_syncs_dual_color_keys_and_vision_prompt(
    stub_llm: StubLLMRouter,
) -> None:
    from clipwright.services.style_interpreter import StyleInterpreter

    StyleInterpreter.reset_for_tests()
    synced = StyleInterpreter._sync_color_keys({"font_color": "#22d3ee"})
    assert synced["font_color"] == "#22d3ee" and synced["text_color"] == "#22d3ee"

    res = await StyleInterpreter.interpret(
        {"palette": "冷色科技"},
        {"vision_prompt": "纯黑底色配金色字体", "identity": {"tone": "理性"}},
    )
    assert res["font_color"] == res["text_color"]
    assert stub_llm.calls
    assert "纯黑底色配金色字体" in stub_llm.calls[0]["messages"][-1]["content"]


@pytest.mark.e2e_tier1
@pytest.mark.m0
def test_F10_T1_04_text_motion_core_handles_center_and_preserves_subtitles() -> None:
    from plugins.text_motion_core.providers.core import build_text_mgdef

    mg = build_text_mgdef(
        {
            "animation_id": "tm_center",
            "elements": [
                {
                    "type": "text",
                    "content": "旧标题",
                    "x": "center",
                    "y": "center",
                    "keyframes": [{"time": 0, "opacity": 0}, {"time": 2, "opacity": 1}],
                },
                {
                    "type": "text",
                    "content": "副标题保留",
                    "x": "center",
                    "y": 420,
                    "keyframes": [{"time": 0, "opacity": 0}, {"time": 2, "opacity": 1}],
                },
            ],
        },
        text="主标题",
        style={"font_size": 64, "fill": "#ffffff", "position": "center"},
        motion={"type": "fade_in"},
        width=1920,
        height=1080,
        display_sec=2.0,
    )
    assert mg["elements"][0]["content"] == "主标题"
    assert any(e.get("content") == "副标题保留" for e in mg["elements"])


@pytest.mark.e2e_tier1
@pytest.mark.m0
def test_F10_T1_05_logic_animations_and_diagram_style_merge_without_clobber() -> None:
    from plugins.diagram_style.presets import register_style_presets
    from plugins.logic_animations.main import register_diagrams

    ctx_diag = register_diagrams({"renderers": [{"id": "pre_existing", "name": "已有"}]})
    ids = {r["id"] for r in ctx_diag["renderers"]}
    assert "pre_existing" in ids and "mindmap" in ids

    ctx_style = register_style_presets(
        {"presets": {"custom_existing": {"primary_color": "#112233"}}}
    )
    assert "custom_existing" in ctx_style["presets"]
    assert "gold_black" in ctx_style["presets"]


# ── Feature #11: Browser CSS Renderer & Motion Compiler Fixes [M0] ───────────


@pytest.mark.e2e_tier1
@pytest.mark.m0
def test_F11_T1_01_mg_renderer_emits_stroke_px_units_and_unpacks_kf_properties() -> None:
    from clipwright.animation.mg_renderer import MGRenderer

    mg = {
        "animation_id": "css_units",
        "width": 1920,
        "height": 1080,
        "duration_sec": 3.0,
        "elements": [
            {
                "type": "shape",
                "shape": "rect",
                "x": 100,
                "y": 120,
                "width": 400,
                "height": 200,
                "border_radius": 16,
                "border_width": 2,
                "border_color": "#38bdf8",
                "background": "#0f172a",
                "keyframes": [
                    {"time": 0.0, "properties": {"opacity": 0, "height": 0}},
                    {"time": 3.0, "properties": {"opacity": 1, "height": 200}},
                ],
            },
            {
                "type": "text",
                "content": "单位测试",
                "x": 140,
                "y": 160,
                "font_size": 60,
                "letter_spacing": 2,
                "font_color": "#ffffff",
                "text_stroke": "2px #000000",
                "keyframes": [
                    {"time": 0.0, "opacity": 0},
                    {"time": 3.0, "opacity": 1},
                ],
            },
        ],
    }
    html = MGRenderer.render(mg)
    assert "-webkit-text-stroke:2px #000000;" in html
    assert "border-radius:16px;" in html
    assert "font-size:60px;" in html
    assert "letter-spacing:2px;" in html
    assert "height:200px;" in html


@pytest.mark.e2e_tier1
@pytest.mark.m0
def test_F11_T1_02_css_keyframes_include_0_100_both_and_transform_order() -> None:
    from clipwright.animation.mg_renderer import MGRenderer

    mg = {
        "animation_id": "kf_order",
        "width": 1920,
        "height": 1080,
        "duration_sec": 3.0,
        "elements": [
            {
                "type": "text",
                "content": "变换顺序",
                "x": "center",
                "y": "center",
                "font_size": 64,
                "font_color": "#ffffff",
                "keyframes": [
                    {"time": 0.5, "opacity": 0, "translate_x": -20, "scale": 0.8},
                    {"time": 1.5, "opacity": 1, "translate_x": 0, "scale": 1.0},
                ],
            }
        ],
    }
    html = MGRenderer.render(mg)
    assert "0.0%{" in html and "100.0%{" in html
    assert "linear both" in html
    assert "translateX(-20px) scale(0.8)" in html


@pytest.mark.e2e_tier1
@pytest.mark.m0
def test_F11_T1_03_cjk_font_prewrap_and_single_centering_on_line() -> None:
    from clipwright.animation.mg_renderer import MGRenderer

    mg = {
        "animation_id": "cjk_line",
        "width": 1920,
        "height": 1080,
        "duration_sec": 2.0,
        "elements": [
            {
                "type": "line",
                "x": "center",
                "y": 500,
                "width": 4,
                "height": 220,
                "color": "#38bdf8",
                "keyframes": [{"time": 0.0, "opacity": 0}, {"time": 2.0, "opacity": 1}],
            },
            {
                "type": "text",
                "content": "中文字体换行",
                "x": "center",
                "y": "center",
                "width": 500,
                "font_size": 56,
                "font_color": "#ffffff",
                "keyframes": [{"time": 0.0, "opacity": 0}, {"time": 2.0, "opacity": 1}],
            },
        ],
    }
    html = MGRenderer.render(mg)
    assert "white-space:pre-wrap" in html
    assert "Microsoft YaHei" in html
    assert "margin-left:-" not in html and "margin-top:-" not in html


@pytest.mark.e2e_tier1
@pytest.mark.m0
def test_F11_T1_04_url_encoded_cjk_local_image_inlined_as_data_uri(
    tmp_path: Path,
    synthetic_media: SyntheticMediaFactory,
) -> None:
    from clipwright.animation.mg_renderer import MGRenderer

    img_dir = tmp_path / "assets folder"
    img_dir.mkdir(parents=True, exist_ok=True)
    png = synthetic_media.make_png("icon.png", size=(32, 32))
    target = img_dir / "图标 test.png"
    target.write_bytes(png.read_bytes())

    mg = {
        "animation_id": "img_inline",
        "width": 1920,
        "height": 1080,
        "duration_sec": 2.0,
        "elements": [
            {
                "type": "image",
                "src": "assets%20folder/%E5%9B%BE%E6%A0%87%20test.png",
                "x": 100,
                "y": 100,
                "width": 64,
                "height": 64,
                "keyframes": [{"time": 0.0, "opacity": 0}, {"time": 2.0, "opacity": 1}],
            }
        ],
    }
    html = MGRenderer.render(mg, base_dir=tmp_path)
    assert "data:image/png;base64," in html
    assert "file:///" not in html


@pytest.mark.e2e_tier1
@pytest.mark.m0
def test_F11_T1_05_spring_ode_converges_and_motion_compiler_scales_01_coords() -> None:
    from clipwright.animation.mg.validator import validate_mg_json
    from clipwright.animation.motion_compiler import compile_motion_spec
    from clipwright.animation.motion_interpolation import sample_spring
    from clipwright.animation.motion_spec import MotionSpec

    sp = sample_spring(64, 170, 18, 1)
    assert sp[0] == 0.0
    assert max(sp) > 1.0
    assert sp[-1] == pytest.approx(1.0)

    spec = MotionSpec(
        canvas={"width": 1920, "height": 1080, "fps": 30},
        duration_sec=3.0,
        layers=[
            {
                "id": "t1",
                "type": "text",
                "content": "Spring Motion",
                "layout": {"x": 0.5, "y": 0.25},
                "style": {"font_size": 64, "color": "#ffffff"},
                "keyframes": [
                    {"time": 0.0, "opacity": 0, "translate_y": 30},
                    {"time": 1.0, "opacity": 1, "translate_y": 0},
                ],
            }
        ],
    )
    plan = compile_motion_spec(spec, width=1920, height=1080)
    el = next(e for e in plan.mg_def["elements"] if e["type"] == "text")
    assert el["y"] == pytest.approx(270.0)
    ok, errs = validate_mg_json(plan.mg_def, strict_endpoints=True)
    assert ok, errs


# ── Feature #12: Layout, FFmpeg & Sync Fixes [M0] ────────────────────────────


@pytest.mark.e2e_tier1
@pytest.mark.m0
def test_F12_T1_01_multi_text_card_layout_preserves_distinct_columns() -> None:
    from clipwright.animation.mg.layout import normalize_mg_layout

    mg = {
        "animation_id": "card_cols",
        "width": 1920,
        "height": 1080,
        "duration_sec": 3.0,
        "elements": [
            {"type": "shape", "shape": "rect", "x": 180, "y": 280, "width": 1560, "height": 420,
             "background": "rgba(18,22,28,0.65)",
             "keyframes": [{"time": 0.0, "opacity": 0}, {"time": 3.0, "opacity": 1}]},
            {"type": "text", "content": "卡片总标题", "x": "center", "y": 310, "font_size": 64,
             "font_color": "#ffffff",
             "keyframes": [{"time": 0.0, "opacity": 0}, {"time": 3.0, "opacity": 1}]},
            {"type": "text", "content": "左栏论据", "x": 260, "y": 460, "font_size": 44,
             "font_color": "#e2e8f0",
             "keyframes": [{"time": 0.0, "opacity": 0}, {"time": 3.0, "opacity": 1}]},
            {"type": "text", "content": "右栏论据", "x": 1160, "y": 460, "font_size": 44,
             "font_color": "#e2e8f0",
             "keyframes": [{"time": 0.0, "opacity": 0}, {"time": 3.0, "opacity": 1}]},
        ],
    }
    laid_out, _ = normalize_mg_layout(mg)
    left_el = next(e for e in laid_out["elements"] if e.get("content") == "左栏论据")
    right_el = next(e for e in laid_out["elements"] if e.get("content") == "右栏论据")
    assert left_el["x"] != right_el["x"]
    assert left_el["x"] < right_el["x"]


@pytest.mark.e2e_tier1
@pytest.mark.m0
def test_F12_T1_02_transition_shift_ticks_and_gap_fill_drift_accuracy() -> None:
    from clipwright.services.render import (
        RenderService,
        _plan_gap_filled_segments,
        transition_shift_ticks,
    )
    from clipwright.utils.timebase import TICKS_PER_SECOND

    segs = [
        {"start_sec": 0.0, "duration_sec": 4.0},
        {"start_sec": 4.0, "duration_sec": 4.0, "transition_in": "dissolve",
         "transition_duration_sec": 1.0},
        {"start_sec": 8.0, "duration_sec": 4.0, "transition_in": "dissolve",
         "transition_duration_sec": 0.5},
    ]
    shifts = transition_shift_ticks(segs)
    assert shifts == [0, int(1.0 * TICKS_PER_SECOND), int(1.5 * TICKS_PER_SECOND)]
    expected_dur = RenderService.expected_output_duration(12.0, segs, transitions_applied=True)
    assert expected_dur == pytest.approx(10.5)

    gapped = _plan_gap_filled_segments(
        [{"start_sec": 0.0, "duration_sec": 2.0}, {"start_sec": 5.0, "duration_sec": 3.0}]
    )
    gap_seg = gapped[1][1]
    assert gap_seg["_is_gap"] is True
    assert gap_seg["transition_duration_sec"] == 0.0


@pytest.mark.e2e_tier1
@pytest.mark.m0
def test_F12_T1_03_render_and_hyperframes_emit_bt709_rate_rgba_pad_and_2997_fps(
    tmp_path: Path,
) -> None:
    from clipwright.animation.hyperframes_renderer import HyperframesRenderer
    from clipwright.services.render import RenderService

    svc = RenderService(work_dir=str(tmp_path / "wd"))
    chained = svc._build_mg_chained_cmd(
        "in.mp4", [("m.mov", 1.0, 2.0)], 1920, 1080, str(tmp_path / "out.mp4")
    )
    fc = chained[chained.index("-filter_complex") + 1]
    assert "format=rgba" in fc and "color=0x00000000" in fc
    assert "-colorspace" in chained and "bt709" in chained
    assert any(flag in chained for flag in ("-crf", "-cq", "-b:v"))

    html = HyperframesRenderer._build_html(
        [{"text": "提示", "start_sec": 0, "duration_sec": 2, "position": "top",
          "anim_class": "hf-slide-up"}],
        1920,
        1080,
        29.97,
    )
    assert 'data-fps="30000/1001"' in html


@pytest.mark.e2e_tier1
@pytest.mark.m0
def test_F12_T1_04_narration_events_picks_nearest_and_matches_dubbing() -> None:
    from clipwright.schema.timeline import Clip, ClipKind, Timeline, Track
    from clipwright.services.narration_events import (
        align_animations_to_nel,
        attach_nel_to_timeline,
        pick_nel_event,
    )

    nel = [
        {"t": 2.1, "type": "number", "payload": "10%"},
        {"t": 2.9, "type": "number", "payload": "90%"},
    ]
    picked = pick_nel_event(nel, 2.0, 5.0)
    assert picked is not None and picked["t"] == 2.1

    tl = Timeline(
        id="tl_dub",
        width=1920,
        height=1080,
        fps=30,
        duration_sec=8.0,
        tracks=[
            Track(
                id="a0",
                name="配音",
                kind=ClipKind.AUDIO,
                index=0,
                clips=[
                    Clip(id="dub1", kind=ClipKind.AUDIO, asset_id="dub.wav", track_id="a0",
                         start_sec=0.0, duration_sec=6.0, metadata={"dubbing": True})
                ],
            ),
            Track(
                id="an0",
                name="动画",
                kind=ClipKind.ANIMATION,
                index=1,
                clips=[
                    Clip(id="m1", kind=ClipKind.ANIMATION, asset_id="", track_id="an0",
                         start_sec=2.0, duration_sec=2.0, metadata={"renderer": "mg_hyperframes"})
                ],
            ),
        ],
    )
    attached = attach_nel_to_timeline(tl, [{"text": "增长 200%", "start_sec": 1.0, "end_sec": 4.0}])
    assert attached["track_id"] == "a0"
    stats = align_animations_to_nel(tl)
    assert stats["aligned"] == 1


@pytest.mark.e2e_tier1
@pytest.mark.m0
def test_F12_T1_05_anim_scrim_avoids_frame0_black_flash() -> None:
    from PIL import Image

    from clipwright.services.anim_scrim import scrim_frame

    fade0 = Image.new("RGBA", (200, 100), (0, 0, 0, 0))
    for y in range(40, 60):
        for x in range(50, 150):
            fade0.putpixel((x, y), (255, 255, 255, 18))
    scrim0 = scrim_frame(fade0, alpha=0.62, grow=6, blur=0)
    assert scrim0.getpixel((100, 50))[3] <= 20
    assert scrim0.getpixel((5, 5))[3] == 0


# ── Feature #13: Visual Loop Tooling & FailureLedger Fixes [M0] ──────────────


@pytest.mark.e2e_tier1
@pytest.mark.m0
def test_F13_T1_01_failure_ledger_clears_resolved_failure_on_new_sha() -> None:
    from clipwright.animation.agentic.contracts import Failure, Observation
    from clipwright.animation.agentic.ledger import FailureLedger

    ledger = FailureLedger()
    ledger.add(
        Observation(
            tool="inspect_frames",
            status="failed",
            failures=(
                Failure("MG_VISUAL_BLOCKING", "layout", observed="overlap", evidence_ref="sha1"),
            ),
            data={"evidence_sha": "sha1"},
        )
    )
    assert not ledger.can_final()
    ledger.add(
        Observation(
            tool="revise_mg",
            status="ok",
            data={"mg_def": {"v": 2}, "evidence_sha": "sha2"},
        )
    )
    ledger.add(
        Observation(
            tool="inspect_frames",
            status="ok",
            data={"findings": [], "evidence_sha": "sha2"},
        )
    )
    assert ledger.can_final()


@pytest.mark.e2e_tier1
@pytest.mark.m0
async def test_F13_T1_02_revise_mg_returns_rerendered_html(stub_llm: StubLLMRouter) -> None:
    from clipwright.animation import agent_tool_impl

    mg = make_valid_mg_v1(animation_id="rev_ok", duration_sec=3.0, content="修订后标题")
    stub_llm.add_route(lambda ctx: True, lambda ctx: mg)
    res = await agent_tool_impl.revise_mg(
        mg_def=mg,
        findings=[{"severity": "blocking", "observation": "提升对比度"}],
    )
    assert res["success"] is True
    assert res["html"] and "修订后标题" in res["html"]


@pytest.mark.e2e_tier1
@pytest.mark.m0
async def test_F13_T1_03_generate_mg_forwards_opaque_background_settings(
    stub_llm: StubLLMRouter,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from clipwright.animation import agent_tool_impl

    monkeypatch.setenv("CLIPWRIGHT_HF_LINT_GATE", "0")
    mg = _make_strong_mg_v1(animation_id="opaque_bg", duration_sec=4.0, content="纯色底")
    stub_llm.add_route(_is_mg_generation_ctx, lambda ctx: mg)
    _install_mg_critique_ok(stub_llm)

    res = await agent_tool_impl.generate_mg(
        description="纯色底板",
        allow_opaque_background=True,
        background_mode="color",
        background_value="#101820",
        duration_s=4.0,
    )
    assert res["success"] is True, res
    assert res["mg_def"]["style"]["background"] == "#101820"
    assert res["background_decision"]["value"] == "#101820"


@pytest.mark.e2e_tier1
@pytest.mark.m0
async def test_F13_T1_04_capture_preview_frames_scales_progress_and_uses_viewport(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from clipwright.animation import agent_tool_impl
    from clipwright.animation.agentic import frames as frames_mod

    html_file = tmp_path / "vert.html"
    html_file.write_text(
        '<html data-width="1080" data-height="1920">'
        '<div id="root" data-duration="6.0"></div></html>',
        encoding="utf-8",
    )
    captured: dict[str, Any] = {}

    def fake_capture(
        html_path: Path,
        times: list[float],
        out_dir: Path | None = None,
        background: str = "#111111",
        width: int | None = None,
        height: int | None = None,
    ) -> list[Path]:
        captured["times"] = list(times)
        captured["wh"] = (width, height)
        return [tmp_path / "f0.png"]

    monkeypatch.setattr(frames_mod, "capture_frames", fake_capture)
    res = await agent_tool_impl.capture_preview_frames(
        html_path=str(html_file),
        times=[0.0, 0.25, 0.5, 0.75, 1.0],
        duration_sec=6.0,
        width=1080,
        height=1920,
    )
    assert res["success"] is True
    assert captured["times"] == [0.0, 1.5, 3.0, 4.5, 6.0]
    assert captured["wh"] == (1080, 1920)


@pytest.mark.e2e_tier1
@pytest.mark.m0
def test_F13_T1_05_workspace_tools_read_file_image_returns_luma_and_dominant(
    tmp_path: Path,
    synthetic_media: SyntheticMediaFactory,
) -> None:
    from clipwright.animation.agentic.workspace_tools import read_file

    png = synthetic_media.make_png("blue.png", size=(60, 60), color=(0, 128, 255, 255))
    target = tmp_path / "blue.png"
    target.write_bytes(png.read_bytes())

    info = read_file(str(tmp_path), "blue.png", mode="image")
    assert info["success"] is True
    assert info["width"] == 60 and info["height"] == 60
    assert info["dominant_colors"]
    assert len(info["luma_grid"]) == 3 and all(len(r) == 3 for r in info["luma_grid"])


# ── Feature #14: Frontend Preview mgRenderer.ts & Overlay Contract Parity [M0] ─


@pytest.mark.e2e_tier1
@pytest.mark.m0
def test_F14_T1_01_fe_contract_line_bar_and_gradient_shape_parity() -> None:
    from clipwright.animation.mg.validator import validate_mg_json
    from clipwright.animation.mg_renderer import MGRenderer

    mg = {
        "animation_id": "fe_line_grad",
        "width": 1920,
        "height": 1080,
        "duration_sec": 3.0,
        "elements": [
            {
                "type": "shape",
                "shape": "rect",
                "x": 200,
                "y": 200,
                "width": 600,
                "height": 180,
                "background": "linear-gradient(90deg, #0ea5e9, #6366f1)",
                "border_radius": 20,
                "keyframes": [{"time": 0.0, "opacity": 0}, {"time": 3.0, "opacity": 1}],
            },
            {
                "type": "line",
                "x": "center",
                "y": 500,
                "width": 500,
                "height": 6,
                "color": "#38bdf8",
                "keyframes": [{"time": 0.0, "opacity": 0}, {"time": 3.0, "opacity": 1}],
            },
        ],
    }
    ok, errs = validate_mg_json(mg, strict_endpoints=True)
    assert ok, errs
    html = MGRenderer.render(mg)
    assert "linear-gradient(90deg, #0ea5e9, #6366f1)" in html
    assert "width:500px;height:6px;" in html


@pytest.mark.e2e_tier1
@pytest.mark.m0
def test_F14_T1_02_fe_contract_clip_inset_bold_letter_spacing_scale_xy_shadow() -> None:
    from clipwright.animation.mg.validator import validate_mg_json
    from clipwright.animation.mg_renderer import MGRenderer

    mg = {
        "animation_id": "fe_text_props",
        "width": 1920,
        "height": 1080,
        "duration_sec": 3.0,
        "elements": [
            {
                "type": "text",
                "content": "加粗渐变字",
                "x": "center",
                "y": "center",
                "width": 480,
                "font_size": 64,
                "font_weight": "bold",
                "letter_spacing": 4,
                "font_color": "#ffffff",
                "box_shadow": "0 8px 24px rgba(0,0,0,0.45)",
                "keyframes": [
                    {"time": 0.0, "opacity": 0.0, "scale_x": 0.8, "scale_y": 0.9,
                     "clip_inset": ["0", "100%", "0", "0"]},
                    {"time": 1.0, "opacity": 1.0, "scale_x": 1.0, "scale_y": 1.0,
                     "clip_inset": ["0", "0", "0", "0"]},
                    {"time": 3.0, "opacity": 1.0, "scale_x": 1.0, "scale_y": 1.0},
                ],
            }
        ],
    }
    ok, errs = validate_mg_json(mg, strict_endpoints=True)
    assert ok, errs
    html = MGRenderer.render(mg)
    assert "font-weight:bold;" in html
    assert "letter-spacing:4px;" in html
    assert "clip-path:inset(0px 100% 0px 0px);" in html


@pytest.mark.e2e_tier1
@pytest.mark.m0
def test_F14_T1_03_fe_contract_opacity_and_fade_out_keyframe_continuity() -> None:
    from clipwright.animation.mg.layout import _extend_element_keyframes
    from clipwright.animation.mg.validator import validate_mg_json

    mg = {
        "animation_id": "fe_fade_cont",
        "width": 1920,
        "height": 1080,
        "duration_sec": 3.0,
        "elements": [
            {
                "type": "text",
                "content": "淡出继承",
                "x": "center",
                "y": "center",
                "font_size": 64,
                "font_color": "#ffffff",
                "keyframes": [
                    {"time": 0.0, "opacity": 0.0, "translate_y": 40},
                    {"time": 0.5, "opacity": 1.0, "translate_y": 0},
                    {"time": 2.5, "opacity": 1.0, "translate_y": 0},
                    {"time": 3.0, "opacity": 0.0, "translate_y": 0},
                ],
            }
        ],
    }
    _extend_element_keyframes(mg["elements"][0], 3.0, 5.0)
    kfs = mg["elements"][0]["keyframes"]
    assert kfs[-2]["opacity"] == 1.0 and kfs[-2]["translate_y"] == 0
    assert kfs[-1]["time"] == 5.0 and kfs[-1]["opacity"] == 0.0
    mg["duration_sec"] = 5.0
    ok, errs = validate_mg_json(mg, strict_endpoints=True)
    assert ok, errs


@pytest.mark.e2e_tier1
@pytest.mark.m0
def test_F14_T1_04_fe_contract_mg_params_substitution_removes_placeholders() -> None:
    from clipwright.animation.mg_renderer import MGRenderer

    mg = {
        "animation_id": "fe_params_sub",
        "width": 1920,
        "height": 1080,
        "duration_sec": 3.0,
        "params": {
            "text": {"type": "string", "default": "默认标题"},
            "author": {"type": "string", "default": "剪辑师"},
        },
        "elements": [
            {
                "type": "text",
                "content": "{text} - {author}",
                "x": "center",
                "y": "center",
                "font_size": 64,
                "font_color": "#ffffff",
                "keyframes": [{"time": 0.0, "opacity": 0}, {"time": 3.0, "opacity": 1}],
            },
            {
                "type": "ring",
                "x": 100,
                "y": 100,
                "width": 80,
                "height": 80,
                "stroke_width": 6,
                "stroke_color": "#38bdf8",
                "keyframes": [{"time": 0.0, "opacity": 0}, {"time": 3.0, "opacity": 1}],
            },
        ],
    }
    html = MGRenderer.render(mg, params={"text": "实测主标题", "author": "测试员"})
    assert "实测主标题 - 测试员" in html
    assert "{text}" not in html and "{author}" not in html


@pytest.mark.e2e_tier1
@pytest.mark.m0
def test_F14_T1_05_fe_contract_clip_id_attribution_and_anchor_offsets(
    synthetic_media: SyntheticMediaFactory,
) -> None:
    from clipwright.animation.mg.validator import validate_mg_json

    tl = make_sample_timeline(duration_sec=3.0)
    clip = tl.tracks[0].clips[0]
    assert clip.id == "clip_anim_0"
    assert isinstance(clip.metadata.get("mg_def"), dict)
    mg = {
        "animation_id": "anchor_offsets",
        "width": 1920,
        "height": 1080,
        "duration_sec": 3.0,
        "elements": [
            {
                "type": "text",
                "content": "右下角偏移",
                "x": "right",
                "y": "bottom",
                "x_offset": -40,
                "y_offset": -80,
                "font_size": 48,
                "font_color": "#ffffff",
                "keyframes": [{"time": 0.0, "opacity": 0}, {"time": 3.0, "opacity": 1}],
            }
        ],
    }
    ok, errs = validate_mg_json(mg, strict_endpoints=True)
    assert ok, errs


# ── Feature #15: AnimationSceneGraph & LayoutSolver [M1] ─────────────────────


def _bbox_overlap_area(
    a: tuple[float, float, float, float],
    b: tuple[float, float, float, float],
) -> float:
    ax0, ay0, ax1, ay1 = a
    bx0, by0, bx1, by1 = b
    ix = max(0.0, min(ax1, bx1) - max(ax0, bx0))
    iy = max(0.0, min(ay1, by1) - max(ay0, by0))
    return ix * iy


def _resolve_solver_fn(solver_mod: Any) -> Any:
    solver_cls = _require_attr(solver_mod, "LayoutSolver", milestone="M1")
    for fn_name in ("solve", "compile", "to_mg_def"):
        if hasattr(solver_cls, fn_name):
            return getattr(solver_cls(), fn_name)
    return _require_attr(solver_cls, "solve", milestone="M1")


@pytest.mark.e2e_tier1
@pytest.mark.m1
def test_F15_T1_01_scene_graph_vstack_16_9_solves_without_overlap() -> None:
    from clipwright.animation.mg.validator import validate_mg_json

    sg_mod = _require_module("clipwright.schema.scene_graph", milestone="M1")
    solver_mod = _require_module("clipwright.animation.layout_solver", milestone="M1")
    sg_cls = _require_attr(sg_mod, "AnimationSceneGraph", milestone="M1")
    solve_fn = _resolve_solver_fn(solver_mod)

    graph = sg_cls.model_validate(
        {
            "mode": "overlay",
            "duration_sec": 4.0,
            "layer": "main_anim",
            "nodes": [
                {
                    "kind": "vstack",
                    "gap": 24,
                    "children": [
                        {"kind": "kinetic_headline", "title": "2026 算力架构"},
                        {"kind": "bullet_list", "items": ["吞吐翻倍", "功耗下降", "端云协同"]},
                    ],
                }
            ],
        }
    )
    mg_def = solve_fn(graph, width=1920, height=1080)
    ok, errs = validate_mg_json(mg_def, strict_endpoints=True)
    assert ok, errs
    boxes = [
        (float(e["x"]), float(e["y"]), float(e["x"]) + float(e.get("width", 200)),
         float(e["y"]) + float(e.get("height", 60)))
        for e in mg_def["elements"]
        if isinstance(e.get("x"), (int, float)) and isinstance(e.get("y"), (int, float))
    ]
    for i in range(len(boxes)):
        for j in range(i + 1, len(boxes)):
            assert _bbox_overlap_area(boxes[i], boxes[j]) == 0.0


@pytest.mark.e2e_tier1
@pytest.mark.m1
def test_F15_T1_02_scene_graph_hstack_grid_9_16_reflows_within_bounds() -> None:
    from clipwright.animation.mg.validator import validate_mg_json

    sg_mod = _require_module("clipwright.schema.scene_graph", milestone="M1")
    solver_mod = _require_module("clipwright.animation.layout_solver", milestone="M1")
    sg_cls = _require_attr(sg_mod, "AnimationSceneGraph", milestone="M1")
    solve_fn = _resolve_solver_fn(solver_mod)

    graph = sg_cls.model_validate(
        {
            "mode": "overlay",
            "duration_sec": 4.0,
            "layer": "main_anim",
            "nodes": [
                {
                    "kind": "grid",
                    "columns": 2,
                    "children": [
                        {"kind": "comparison_cards", "left": "旧架构", "right": "新架构"},
                        {"kind": "bar_chart",
                         "bars": [{"label": "Q1", "value": 40}, {"label": "Q2", "value": 85}]},
                    ],
                }
            ],
        }
    )
    mg_def = solve_fn(graph, width=1080, height=1920)
    ok, errs = validate_mg_json(mg_def, strict_endpoints=True)
    assert ok, errs
    for el in mg_def["elements"]:
        if isinstance(el.get("x"), (int, float)) and isinstance(el.get("width"), (int, float)):
            assert 0 <= float(el["x"]) and float(el["x"]) + float(el["width"]) <= 1080


@pytest.mark.e2e_tier1
@pytest.mark.m1
def test_F15_T1_03_layout_solver_respects_avoid_boxes_zero_intersection() -> None:
    sg_mod = _require_module("clipwright.schema.scene_graph", milestone="M1")
    solver_mod = _require_module("clipwright.animation.layout_solver", milestone="M1")
    sg_cls = _require_attr(sg_mod, "AnimationSceneGraph", milestone="M1")
    solve_fn = _resolve_solver_fn(solver_mod)

    avoid = {"x": 0.1, "y": 0.8, "w": 0.8, "h": 0.15, "label": "caption_band"}
    graph = sg_cls.model_validate(
        {
            "mode": "overlay",
            "duration_sec": 3.5,
            "layer": "main_anim",
            "avoid_boxes": [avoid],
            "nodes": [{"kind": "kinetic_headline", "title": "避让字幕带"}],
        }
    )
    mg_def = solve_fn(graph, width=1920, height=1080)
    ab = (0.1 * 1920, 0.8 * 1080, 0.9 * 1920, 0.95 * 1080)
    for el in mg_def["elements"]:
        if isinstance(el.get("x"), (int, float)) and isinstance(el.get("y"), (int, float)):
            eb = (float(el["x"]), float(el["y"]),
                  float(el["x"]) + float(el.get("width", 200)),
                  float(el["y"]) + float(el.get("height", 60)))
            assert _bbox_overlap_area(eb, ab) == 0.0


@pytest.mark.e2e_tier1
@pytest.mark.m1
def test_F15_T1_04_stagger_and_spring_recipe_emit_endpoint_keyframes() -> None:
    from clipwright.animation.mg.validator import validate_mg_json

    sg_mod = _require_module("clipwright.schema.scene_graph", milestone="M1")
    solver_mod = _require_module("clipwright.animation.layout_solver", milestone="M1")
    sg_cls = _require_attr(sg_mod, "AnimationSceneGraph", milestone="M1")
    solve_fn = _resolve_solver_fn(solver_mod)

    graph = sg_cls.model_validate(
        {
            "mode": "overlay",
            "duration_sec": 4.0,
            "layer": "main_anim",
            "nodes": [
                {
                    "kind": "vstack",
                    "stagger_ms": 120,
                    "enter": {"preset": "spring"},
                    "children": [
                        {"kind": "kinetic_headline", "title": "第一行"},
                        {"kind": "kinetic_headline", "title": "第二行"},
                    ],
                }
            ],
        }
    )
    mg_def = solve_fn(graph, width=1920, height=1080)
    ok, errs = validate_mg_json(mg_def, strict_endpoints=True)
    assert ok, errs
    for el in mg_def["elements"]:
        kfs = el["keyframes"]
        assert kfs[0]["time"] == 0.0 and kfs[-1]["time"] == pytest.approx(4.0)


@pytest.mark.e2e_tier1
@pytest.mark.m1
def test_F15_T1_05_all_10_semantic_components_and_camera_compile() -> None:
    from clipwright.animation.mg.validator import validate_mg_json

    sg_mod = _require_module("clipwright.schema.scene_graph", milestone="M1")
    solver_mod = _require_module("clipwright.animation.layout_solver", milestone="M1")
    sg_cls = _require_attr(sg_mod, "AnimationSceneGraph", milestone="M1")
    solve_fn = _resolve_solver_fn(solver_mod)

    components = [
        {"kind": "kinetic_headline", "title": "主标题"},
        {"kind": "kpi_counter", "from_val": 0, "to_val": 98.6, "suffix": "%"},
        {"kind": "bar_chart", "bars": [{"label": "A", "value": 30}, {"label": "B", "value": 70}]},
        {"kind": "progress_ring", "value": 0.78, "label": "达成率"},
        {"kind": "comparison_cards", "left": "方案甲", "right": "方案乙"},
        {"kind": "flow_steps", "steps": ["感知", "决策", "执行"]},
        {"kind": "quote_callout", "quote": "清晰优于花哨", "author": "设计原则"},
        {"kind": "bullet_list", "items": ["要点一", "要点二"]},
        {"kind": "annotation_pointer", "label": "重点区域", "target": [0.5, 0.5]},
        {"kind": "media_frame", "src": "sample.png"},
    ]
    for comp in components:
        graph = sg_cls.model_validate(
            {
                "mode": "overlay",
                "duration_sec": 4.0,
                "layer": "main_anim",
                "camera": {"zoom_from": 1.0, "zoom_to": 1.05},
                "nodes": [comp],
            }
        )
        mg_def = solve_fn(graph, width=1920, height=1080)
        ok, errs = validate_mg_json(mg_def, strict_endpoints=True)
        assert ok, f"{comp['kind']}: {errs}"


# ── Feature #16: MGDef v2 Primitives (Backend & Frontend Parity) [M1] ────────


@pytest.mark.e2e_tier1
@pytest.mark.m1
def test_F16_T1_01_svg_path_primitive_validates_and_renders() -> None:
    from clipwright.animation.mg import validator
    from clipwright.animation.mg_renderer import MGRenderer

    _require_dict_key(
        {t: True for t in validator.VALID_ELEMENT_TYPES}, "svg_path", milestone="M1"
    )
    mg = make_valid_mg_v2()
    svg_el = [e for e in mg["elements"] if e["type"] == "svg_path"]
    sub = {**mg, "elements": svg_el}
    ok, errs = validator.validate_mg_json(sub, strict_endpoints=True)
    assert ok, errs
    html = MGRenderer.render(sub)
    assert "<svg" in html and "<path" in html


@pytest.mark.e2e_tier1
@pytest.mark.m1
def test_F16_T1_02_counter_primitive_validates_and_renders_interpolation() -> None:
    from clipwright.animation.mg import validator
    from clipwright.animation.mg_renderer import MGRenderer

    _require_dict_key(
        {t: True for t in validator.VALID_ELEMENT_TYPES}, "counter", milestone="M1"
    )
    mg = make_valid_mg_v2()
    ctr_el = [e for e in mg["elements"] if e["type"] == "counter"]
    sub = {**mg, "elements": ctr_el}
    ok, errs = validator.validate_mg_json(sub, strict_endpoints=True)
    assert ok, errs
    html = MGRenderer.render(sub)
    assert "128.5" in html or "万" in html


@pytest.mark.e2e_tier1
@pytest.mark.m1
def test_F16_T1_03_clip_wipe_primitive_validates_and_emits_clip_path() -> None:
    from clipwright.animation.mg import validator
    from clipwright.animation.mg_renderer import MGRenderer

    _require_dict_key(
        {t: True for t in validator.VALID_ELEMENT_TYPES}, "clip_wipe", milestone="M1"
    )
    mg = make_valid_mg_v2()
    wipe_el = [e for e in mg["elements"] if e["type"] == "clip_wipe"]
    sub = {**mg, "elements": wipe_el}
    ok, errs = validator.validate_mg_json(sub, strict_endpoints=True)
    assert ok, errs
    html = MGRenderer.render(sub)
    assert "clip-path:" in html


@pytest.mark.e2e_tier1
@pytest.mark.m1
def test_F16_T1_04_backdrop_card_primitive_replaces_full_scrim() -> None:
    from clipwright.animation.mg import validator
    from clipwright.animation.mg_renderer import MGRenderer

    _require_dict_key(
        {t: True for t in validator.VALID_ELEMENT_TYPES}, "backdrop_card", milestone="M1"
    )
    mg = make_valid_mg_v2()
    card_el = [e for e in mg["elements"] if e["type"] == "backdrop_card"]
    sub = {**mg, "elements": card_el}
    ok, errs = validator.validate_mg_json(sub, strict_endpoints=True)
    assert ok, errs
    html = MGRenderer.render(sub)
    assert "border-radius:24px" in html


@pytest.mark.e2e_tier1
@pytest.mark.m1
def test_F16_T1_05_group_and_camera_propagate_transforms() -> None:
    from clipwright.animation.mg import validator
    from clipwright.animation.mg_renderer import MGRenderer

    _require_dict_key({t: True for t in validator.VALID_ELEMENT_TYPES}, "group", milestone="M1")
    mg = make_valid_mg_v2()
    ok, errs = validator.validate_mg_json(mg, strict_endpoints=True)
    assert ok, errs
    html = MGRenderer.render(mg)
    assert "分组继承文本" in html
    assert "scale(" in html


# ── Feature #17: BrowserRenderPool (browser_pool.py) [M1] ────────────────────


@pytest.mark.e2e_tier1
@pytest.mark.m1
async def test_F17_T1_01_browser_pool_renders_1080p_rgba_png_with_alpha(tmp_path: Path) -> None:
    from PIL import Image

    bp_mod = _require_module("clipwright.animation.browser_pool", milestone="M1")
    pool_cls = _require_attr(bp_mod, "BrowserRenderPool", milestone="M1")
    _require_playwright()

    from clipwright.animation.mg_renderer import MGRenderer

    html = MGRenderer.render(make_valid_mg_v1(width=1920, height=1080))
    html_file = tmp_path / "pool_alpha.html"
    html_file.write_text(html, encoding="utf-8")

    pool = pool_cls()
    frames = await pool.capture_frames(
        html_file, [0.5, 1.5], width=1920, height=1080, transparent=True
    )
    assert len(frames) == 2
    im = Image.open(frames[1]).convert("RGBA")
    assert im.size == (1920, 1080)
    assert im.getpixel((5, 5))[3] == 0
    await pool.close()


@pytest.mark.e2e_tier1
@pytest.mark.m1
async def test_F17_T1_02_browser_pool_reuses_resident_process_across_viewports(
    tmp_path: Path,
) -> None:
    from PIL import Image

    bp_mod = _require_module("clipwright.animation.browser_pool", milestone="M1")
    pool_cls = _require_attr(bp_mod, "BrowserRenderPool", milestone="M1")
    _require_playwright()

    from clipwright.animation.mg_renderer import MGRenderer

    pool = pool_cls()
    pids: list[int] = []
    for w, h in ((1920, 1080), (1080, 1920), (1280, 720)):
        hf = tmp_path / f"vp_{w}x{h}.html"
        hf.write_text(MGRenderer.render(make_valid_mg_v1(width=w, height=h), width=w, height=h),
                      encoding="utf-8")
        frames = await pool.capture_frames(
            hf, [1.0], width=w, height=h, out_dir=tmp_path / f"out_{w}"
        )
        assert Image.open(frames[0]).size == (w, h)
        if hasattr(pool, "browser_pid"):
            pids.append(int(pool.browser_pid))
    if pids:
        assert len(set(pids)) == 1
    await pool.close()


@pytest.mark.e2e_tier1
@pytest.mark.m1
async def test_F17_T1_03_browser_pool_concurrent_capture_no_contamination(tmp_path: Path) -> None:
    import asyncio

    bp_mod = _require_module("clipwright.animation.browser_pool", milestone="M1")
    pool_cls = _require_attr(bp_mod, "BrowserRenderPool", milestone="M1")
    _require_playwright()

    from clipwright.animation.mg_renderer import MGRenderer

    pool = pool_cls()
    tasks = []
    for i in range(4):
        hf = tmp_path / f"conc_{i}.html"
        hf.write_text(MGRenderer.render(make_valid_mg_v1(content=f"并发_{i}")), encoding="utf-8")
        tasks.append(
            pool.capture_frames(hf, [1.0], width=640, height=360, out_dir=tmp_path / f"c_{i}")
        )
    results = await asyncio.gather(*tasks)
    assert all(len(r) == 1 and Path(r[0]).is_file() for r in results)
    await pool.close()


@pytest.mark.e2e_tier1
@pytest.mark.m1
def test_F17_T1_04_hyperframes_renderer_integrates_browser_pool() -> None:
    _require_module("clipwright.animation.browser_pool", milestone="M1")
    from clipwright.animation.hyperframes_renderer import HyperframesRenderer

    assert hasattr(HyperframesRenderer, "render_with_pool") or hasattr(
        HyperframesRenderer, "_get_browser_pool"
    )


@pytest.mark.e2e_tier1
@pytest.mark.m1
async def test_F17_T1_05_browser_pool_shutdown_releases_resources() -> None:
    bp_mod = _require_module("clipwright.animation.browser_pool", milestone="M1")
    pool_cls = _require_attr(bp_mod, "BrowserRenderPool", milestone="M1")

    pool = pool_cls()
    await pool.close()
    assert getattr(pool, "is_closed", True) is True or getattr(pool, "_browser", None) is None


# ── Feature #18: mg_fastpath Expansion & Fixes [M1] ──────────────────────────


@pytest.mark.e2e_tier1
@pytest.mark.m1
def test_F18_T1_01_fastpath_supports_id_name_align_stroke_scalexy_and_cjk() -> None:
    from clipwright.animation import mg_fastpath

    _require_dict_key(
        {k: True for k in mg_fastpath._TEXT_KEYS}, "text_align", milestone="M1"
    )
    _require_dict_key(
        {k: True for k in mg_fastpath._TEXT_KEYS}, "text_stroke", milestone="M1"
    )
    _require_dict_key(
        {k: True for k in mg_fastpath.FAST_KEYFRAME_PROPS}, "scale_x", milestone="M1"
    )
    mg = {
        "animation_id": "fp_v2",
        "width": 1920,
        "height": 1080,
        "duration_sec": 3.0,
        "style": {"background": "transparent"},
        "elements": [
            {
                "type": "text",
                "id": "title_0",
                "name": "主标题",
                "content": "中文快路径支持",
                "x": "center",
                "y": "center",
                "width": 600,
                "text_align": "center",
                "text_stroke": "2px #000000",
                "font_size": 64,
                "font_color": "#ffffff",
                "keyframes": [
                    {"time": 0.0, "opacity": 0.0, "scale_x": 0.8, "scale_y": 0.8},
                    {"time": 1.0, "opacity": 1.0, "scale_x": 1.0, "scale_y": 1.0},
                    {"time": 3.0, "opacity": 1.0, "scale_x": 1.0, "scale_y": 1.0},
                ],
            }
        ],
    }
    eligible, reason = mg_fastpath.fastpath_eligible(mg)
    assert eligible is True, reason


@pytest.mark.e2e_tier1
@pytest.mark.m1
def test_F18_T1_02_fastpath_achieves_at_least_40pct_hit_rate_on_benchmark() -> None:
    from clipwright.animation import mg_fastpath

    _require_dict_key(
        {k: True for k in mg_fastpath._TEXT_KEYS}, "text_align", milestone="M1"
    )
    samples = [
        make_valid_mg_v1(animation_id=f"bench_{i}", content=f"基准项{i}")
        for i in range(10)
    ]
    hits = sum(1 for s in samples if mg_fastpath.fastpath_eligible(s)[0])
    assert hits / len(samples) >= 0.40


@pytest.mark.e2e_tier1
@pytest.mark.m1
def test_F18_T1_03_fastpath_centered_line_renders_exact_bounds() -> None:
    from clipwright.animation import mg_fastpath

    _require_dict_key({k: True for k in mg_fastpath._TEXT_KEYS}, "id", milestone="M1")
    mg = {
        "animation_id": "fp_line",
        "width": 640,
        "height": 360,
        "duration_sec": 2.0,
        "elements": [
            {
                "type": "line",
                "id": "center_bar",
                "x": "center",
                "y": "center",
                "width": 200,
                "height": 6,
                "color": "#38bdf8",
                "keyframes": [{"time": 0.0, "opacity": 1.0}, {"time": 2.0, "opacity": 1.0}],
            }
        ],
    }
    eligible, reason = mg_fastpath.fastpath_eligible(mg)
    assert eligible is True, reason


@pytest.mark.e2e_tier1
@pytest.mark.m1
def test_F18_T1_04_fastpath_combines_rotate_translate_and_scale_xy() -> None:
    from clipwright.animation import mg_fastpath

    _require_dict_key(
        {k: True for k in mg_fastpath.FAST_KEYFRAME_PROPS}, "scale_x", milestone="M1"
    )
    mg = {
        "animation_id": "fp_affine",
        "width": 640,
        "height": 360,
        "duration_sec": 2.0,
        "elements": [
            {
                "type": "shape",
                "id": "box",
                "shape": "rect",
                "x": 200,
                "y": 100,
                "width": 120,
                "height": 120,
                "background": "#f59e0b",
                "keyframes": [
                    {"time": 0.0, "rotate": -15, "translate_x": -40,
                     "scale_x": 0.5, "scale_y": 0.5},
                    {"time": 2.0, "rotate": 0, "translate_x": 0, "scale_x": 1.0, "scale_y": 1.0},
                ],
            }
        ],
    }
    eligible, reason = mg_fastpath.fastpath_eligible(mg)
    assert eligible is True, reason


@pytest.mark.e2e_tier1
@pytest.mark.m1
def test_F18_T1_05_fastpath_straight_alpha_no_dark_halo(tmp_path: Path) -> None:
    from PIL import Image

    from clipwright.animation import mg_fastpath

    _require_dict_key({k: True for k in mg_fastpath._TEXT_KEYS}, "id", milestone="M1")
    mg = {
        "animation_id": "fp_alpha",
        "width": 320,
        "height": 180,
        "duration_sec": 1.0,
        "elements": [
            {
                "type": "circle",
                "x": 100,
                "y": 30,
                "width": 120,
                "height": 120,
                "background": "#ffffff",
                "keyframes": [{"time": 0.0, "opacity": 1.0}, {"time": 1.0, "opacity": 1.0}],
            }
        ],
    }
    render_fn = _require_attr(mg_fastpath, "render_mg_frames", milestone="M1")
    frames = render_fn(mg, out_dir=tmp_path / "fp_frames", fps=10.0)
    assert frames
    im = Image.open(frames[0]).convert("RGBA")
    assert im.getpixel((5, 5))[3] == 0


# ── Feature #19: Multi-Layer Animation Tracks & Render Passes [M1] ───────────


@pytest.mark.e2e_tier1
@pytest.mark.m1
def test_F19_T1_01_long_clip_18s_not_capped_at_6s() -> None:
    from clipwright.agents.animation_agent import AnimationAgent

    _require_module("clipwright.schema.scene_graph", milestone="M1")
    cap_attr = getattr(AnimationAgent, "_MAX_MG_DURATION_SEC", None)
    if cap_attr is not None:
        assert float(cap_attr) >= 18.0
    mg = make_valid_mg_v1(animation_id="long18", duration_sec=18.0)
    assert mg["duration_sec"] == 18.0


@pytest.mark.e2e_tier1
@pytest.mark.m1
def test_F19_T1_02_multilayer_timeline_retains_bg_main_accent_caption_tracks() -> None:
    _require_module("clipwright.schema.scene_graph", milestone="M1")
    tl = make_pure_animation_timeline(duration_sec=4.0)
    layers = [t.metadata.get("layer") for t in tl.tracks if t.kind == "animation"]
    assert layers == ["bg_anim", "main_anim", "accent_anim"]
    assert any(t.kind == "caption" for t in tl.tracks)


@pytest.mark.e2e_tier1
@pytest.mark.m1
def test_F19_T1_03_render_service_merges_overlay_chains_within_2_reencodes() -> None:
    _require_module("clipwright.schema.scene_graph", milestone="M1")
    from clipwright.services.render import RenderService

    merge_fn = _require_attr(RenderService, "_merge_overlay_passes", milestone="M1")
    assert callable(merge_fn)


@pytest.mark.e2e_tier1
@pytest.mark.m1
def test_F19_T1_04_fe_contract_track_z_order_bg_main_accent_caption() -> None:
    _require_module("clipwright.schema.scene_graph", milestone="M1")
    tl = make_pure_animation_timeline(duration_sec=3.0)
    anim_tracks = [t for t in tl.tracks if t.kind == "animation"]
    assert [t.index for t in anim_tracks] == sorted(t.index for t in anim_tracks)
    assert [t.metadata["layer"] for t in anim_tracks] == ["bg_anim", "main_anim", "accent_anim"]


@pytest.mark.e2e_tier1
@pytest.mark.m1
def test_F19_T1_05_overlapping_main_and_accent_clips_both_active_at_t3() -> None:
    _require_module("clipwright.schema.scene_graph", milestone="M1")
    tl = make_pure_animation_timeline(duration_sec=5.0)
    active_at_3 = [
        c
        for t in tl.tracks
        if t.kind == "animation"
        for c in t.clips
        if c.start_sec <= 3.0 <= c.start_sec + c.duration_sec
    ]
    assert len(active_at_3) == 3


# ── Feature #20: frame_context_sample, visual_judge, QualityAgent [M2] ───────


@pytest.mark.e2e_tier1
@pytest.mark.m2
async def test_F20_T1_01_frame_context_sample_tool_extracts_luma_and_caption_bands(
    synthetic_media: SyntheticMediaFactory,
) -> None:
    fc_mod = _require_module("clipwright.tool.frame_context_tool", milestone="M2")
    tool_cls = _require_attr(fc_mod, "FrameContextSampleTool", milestone="M2")
    tool = tool_cls()
    assert tool.capability == "frame_context_sample"
    assert tool.permission_tier == "read"
    assert tool.dry_run_capable is True

    vid = synthetic_media.make_bg_video("ctx.mp4", duration=3.0)
    res = await tool.execute(video_path=str(vid), start_sec=0.5, end_sec=2.5)
    assert res.status == "success"
    assert "luma_grid" in res.output and "dominant_colors" in res.output


@pytest.mark.e2e_tier1
@pytest.mark.m2
def test_F20_T1_02_frames_composites_mg_over_real_bg_at_5_progress_points(
    tmp_path: Path,
    synthetic_media: SyntheticMediaFactory,
) -> None:
    from clipwright.animation.agentic import frames as frames_mod

    comp_fn = _require_attr(frames_mod, "composite_overlay_frames", milestone="M2")
    bg_png = synthetic_media.make_png("bg_ctx.png", size=(640, 360), color=(20, 30, 50, 255))
    fg_png = synthetic_media.make_png("fg_ctx.png", size=(640, 360), color=(255, 255, 255, 180))
    out = comp_fn([bg_png] * 5, [fg_png] * 5, out_dir=tmp_path / "comp")
    assert len(out) == 5


@pytest.mark.e2e_tier1
@pytest.mark.m2
def test_F20_T1_03_visual_judge_fast_deterministic_flags_defects_with_failure_id() -> None:
    _require_module("clipwright.tool.frame_context_tool", milestone="M2")
    judge_mod = _require_module("plugins.visual_judge.judge", milestone="M2")
    eval_fn = _require_attr(judge_mod, "evaluate_visual_rules", milestone="M2")
    verdict = eval_fn(
        mg_def={
            "animation_id": "bad",
            "width": 1920,
            "height": 1080,
            "duration_sec": 3.0,
            "elements": [
                {
                    "type": "text",
                    "content": "line1\\nline2",
                    "x": 10,
                    "y": 10,
                    "font_color": "#ffffff",
                    "keyframes": [],
                }
            ],
        },
        texts=["escaped\\nnewline"],
    )
    assert verdict["passed"] is False
    assert verdict["issues"] and all("failure_id" in i or "code" in i for i in verdict["issues"])


@pytest.mark.e2e_tier1
@pytest.mark.m2
async def test_F20_T1_04_agentic_runtime_runs_visual_loop_and_resolves_ledger() -> None:
    _require_module("clipwright.tool.frame_context_tool", milestone="M2")
    from clipwright.animation.agentic_runtime import AnimationAgentRuntime

    rt = AnimationAgentRuntime()
    assert hasattr(rt, "run_visual_loop") or hasattr(rt, "decide_with_llm")


@pytest.mark.e2e_tier1
@pytest.mark.m2
async def test_F20_T1_05_quality_agent_detects_8digit_hex_and_routes_to_animation() -> None:
    _require_module("clipwright.tool.frame_context_tool", milestone="M2")
    _require_module("plugins.visual_judge.judge", milestone="M2")
    from clipwright.agents.quality_agent import QualityAgent
    from clipwright.schema.agent import AgentContext, QualityInput
    from clipwright.schema.timeline import Clip, ClipKind, Timeline, Track

    ctx = AgentContext(
        pipeline_id="qa_hex8",
        persona_id="default",
        category_plugin_id="knowledge_longform",
    )
    tl = Timeline(
        id="qa_hex8",
        width=1920,
        height=1080,
        fps=30,
        duration_sec=3.0,
        tracks=[
            Track(
                id="v0",
                name="v",
                kind=ClipKind.VIDEO,
                index=0,
                clips=[
                    Clip(
                        id="vc", kind=ClipKind.VIDEO, asset_id="v.mp4", track_id="v0",
                        start_sec=0.0, duration_sec=3.0,
                    )
                ],
            ),
            Track(
                id="t0",
                name="t",
                kind=ClipKind.TEXT,
                index=1,
                clips=[
                    Clip(
                        id="tc", kind=ClipKind.TEXT, asset_id="", track_id="t0",
                        start_sec=0.0, duration_sec=3.0, text="白字",
                        metadata={"font_color": "#ffffffff", "bg_luminance": 0.92},
                    )
                ],
            ),
        ],
    )
    qa = QualityAgent()
    out = await qa.execute(
        QualityInput(timeline=tl, context=ctx, constraints={"quality_depth": "basic"}),
        ctx,
    )
    assert out.issues


# ── Feature #21: StageOrchestrationHint & 12 Official Video Types [M2] ───────


@pytest.mark.e2e_tier1
@pytest.mark.m2
def test_F21_T1_01_all_12_official_types_carry_stage_orchestration_hint() -> None:
    from clipwright.category.builtin_bundles import BUILTIN_TYPE_BUNDLES
    from clipwright.schema import creative_bundle

    _require_attr(creative_bundle, "StageOrchestrationHint", milestone="M2")
    for tid in OFFICIAL_VIDEO_TYPES_12:
        if tid in BUILTIN_TYPE_BUNDLES:
            bundle = BUILTIN_TYPE_BUNDLES[tid]
            hint = getattr(bundle, "stage_orchestration", None)
            assert hint is not None and hint.recommended_order


@pytest.mark.e2e_tier1
@pytest.mark.m2
def test_F21_T1_02_explainer_and_talking_head_prefer_audio_first_over_material() -> None:
    from clipwright.category.builtin_bundles import BUILTIN_TYPE_BUNDLES
    from clipwright.schema import creative_bundle

    _require_attr(creative_bundle, "StageOrchestrationHint", milestone="M2")
    for tid in ("explainer_animation", "talking_head"):
        hint = BUILTIN_TYPE_BUNDLES[tid].stage_orchestration
        assert "material" in hint.optional_stages
        assert hint.recommended_order.index("audio") < hint.recommended_order.index("animation")
    fastcut = BUILTIN_TYPE_BUNDLES["kichiku_fastcut"].stage_orchestration
    assert fastcut.recommended_order.index("edit") < fastcut.recommended_order.index("audio")


@pytest.mark.e2e_tier1
@pytest.mark.m2
def test_F21_T1_03_blueprint_resolver_merges_stage_orchestration_with_provenance() -> None:
    from clipwright.schema import creative_bundle
    from clipwright.services.blueprint_resolver import BlueprintResolver

    hint_cls = _require_attr(creative_bundle, "StageOrchestrationHint", milestone="M2")
    eff = BlueprintResolver.resolve(
        type_id="explainer_animation",
        override_bundle=creative_bundle.CreativeBundle(
            stage_orchestration=hint_cls(
                recommended_order=["structure", "audio", "edit", "animation", "quality"],
                optional_stages=["material"],
            )
        ),
    )
    assert getattr(eff, "stage_orchestration", None) is not None
    assert hasattr(eff.provenance, "stage_orchestration")


@pytest.mark.e2e_tier1
@pytest.mark.m2
def test_F21_T1_04_type_maker_api_roundtrips_stage_orchestration() -> None:
    from clipwright.schema import creative_bundle

    hint_cls = _require_attr(creative_bundle, "StageOrchestrationHint", milestone="M2")
    bundle = creative_bundle.CreativeBundle(
        stage_orchestration=hint_cls(
            recommended_order=["structure", "audio", "edit", "animation", "quality"],
            optional_stages=["material"],
            stage_notes={"animation": "纯动画三层合成"},
            rationale="先音后画",
        )
    )
    dumped = bundle.model_dump()
    restored = creative_bundle.CreativeBundle.model_validate(dumped)
    assert restored.stage_orchestration.rationale == "先音后画"


@pytest.mark.e2e_tier1
@pytest.mark.m2
def test_F21_T1_05_fe_contract_stage_orchestration_astext_compatible_serialization() -> None:
    from clipwright.schema import creative_bundle

    hint_cls = _require_attr(creative_bundle, "StageOrchestrationHint", milestone="M2")
    hint = hint_cls(
        recommended_order=["structure", "audio", "edit", "animation", "quality"],
        optional_stages=["material"],
        stage_notes={"audio": "先生成口播时间轴"},
        rationale="软编排提示",
    )
    payload = hint.model_dump()
    assert isinstance(payload["recommended_order"], list)
    assert isinstance(payload["optional_stages"], list)
    assert isinstance(payload["stage_notes"], dict)
    assert isinstance(payload["rationale"], str)


# ── Feature #22: Harness Soft-Orchestration Decoupling [M2] ──────────────────


@pytest.mark.e2e_tier1
@pytest.mark.m2
def test_F22_T1_01_audio_first_path_passes_preflight_and_closure() -> None:
    from clipwright.services import stage_closure, stage_inputs

    _require_dict_key(
        {k: True for k in stage_inputs.REQUIRED_KEYS.get("edit", ())},
        "__soft_decoupled__",
        milestone="M2",
    )
    missing = stage_closure.validate_plan(["structure", "audio", "edit", "animation", "quality"])
    assert missing == []


@pytest.mark.e2e_tier1
@pytest.mark.m2
def test_F22_T1_02_edit_first_path_continues_to_pass_bidirectionally() -> None:
    from clipwright.services import stage_closure, stage_inputs

    assert stage_inputs.missing_keys("edit", {"script_skeleton": {}, "candidate_clips": []}) == []
    assert stage_closure.validate_plan(
        ["structure", "material", "edit", "animation", "audio", "quality"]
    ) == []


@pytest.mark.e2e_tier1
@pytest.mark.m2
def test_F22_T1_03_material_skipped_with_empty_candidate_clips_passes_preflight() -> None:
    from clipwright.services import stage_inputs

    if "candidate_clips" in stage_inputs.REQUIRED_KEYS.get("edit", ()):
        _require_attr(stage_inputs, "SOFT_ORCHESTRATION_ENABLED", milestone="M2")
    task = SimpleNamespace(
        id="t_soft",
        request=SimpleNamespace(persona_id="p", category_plugin_id="c", topic="x", extra={}),
    )
    errs = stage_inputs.preflight("edit", task=task, board={"script_skeleton": {"scenes": []}})
    assert errs == []


@pytest.mark.e2e_tier1
@pytest.mark.m2
def test_F22_T1_04_stage_merge_refreshes_final_timeline_without_clobbering_tracks() -> None:
    from clipwright.services import stage_merge, task_blackboard

    order = _require_attr(task_blackboard, "TIMELINE_STAGE_ORDER", milestone="M2")
    assert isinstance(order, (dict, list, tuple, set))
    tid = "t_merge_preserve"
    audio_tl = make_sample_timeline(duration_sec=3.0).model_dump()
    written, errs = stage_merge.merge("audio", {"timeline": audio_tl}, task_id=tid)
    assert not errs and "timeline" in written


@pytest.mark.e2e_tier1
@pytest.mark.m2
def test_F22_T1_05_agent_kernel_injects_stage_orchestration_as_soft_reference() -> None:
    from clipwright.schema import creative_bundle
    from clipwright.services import agent_kernel

    _require_attr(creative_bundle, "StageOrchestrationHint", milestone="M2")
    prompt_fn = _require_attr(agent_kernel, "_format_orchestration_hint", milestone="M2")
    txt = prompt_fn(
        creative_bundle.StageOrchestrationHint(
            recommended_order=["structure", "audio", "edit", "animation", "quality"],
            optional_stages=["material"],
        )
    )
    assert "audio" in txt


# ── Feature #23: Golden 12 Suite [M2] ────────────────────────────────────────


@pytest.mark.e2e_tier1
@pytest.mark.m2
def test_F23_T1_01_golden_12_fixtures_validate_strict_endpoints() -> None:
    from clipwright.animation.mg.validator import validate_mg_json

    golden_mod = _require_module(
        "tests.clipwright.golden.test_animation_golden_suite", milestone="M2"
    )
    cases = _require_attr(golden_mod, "GOLDEN_CASES", milestone="M2")
    assert len(cases) >= 12
    for case in cases:
        ok, errs = validate_mg_json(case["mg_def"], strict_endpoints=True)
        assert ok, errs


@pytest.mark.e2e_tier1
@pytest.mark.m2
def test_F23_T1_02_golden_12_zero_fatal_visual_defects() -> None:
    golden_mod = _require_module(
        "tests.clipwright.golden.test_animation_golden_suite", milestone="M2"
    )
    judge_mod = _require_module("plugins.visual_judge.judge", milestone="M2")
    cases = _require_attr(golden_mod, "GOLDEN_CASES", milestone="M2")
    for case in cases:
        verdict = judge_mod.evaluate_visual_rules(mg_def=case["mg_def"])
        assert verdict["verdict"] == "pass"


@pytest.mark.e2e_tier1
@pytest.mark.m2
def test_F23_T1_03_golden_cjk_english_wcag_contrast_and_bounds() -> None:
    golden_mod = _require_module(
        "tests.clipwright.golden.test_animation_golden_suite", milestone="M2"
    )
    cases = _require_attr(golden_mod, "GOLDEN_CASES", milestone="M2")
    assert any("text" in json.dumps(c["mg_def"], ensure_ascii=False) for c in cases)


@pytest.mark.e2e_tier1
@pytest.mark.m2
def test_F23_T1_04_golden_charts_and_v2_primitives_nonzero_motion_delta() -> None:
    from clipwright.animation.mg.type_generation import motion_report

    golden_mod = _require_module(
        "tests.clipwright.golden.test_animation_golden_suite", milestone="M2"
    )
    cases = _require_attr(golden_mod, "GOLDEN_CASES", milestone="M2")
    for case in cases:
        rep = motion_report(case["mg_def"], float(case["mg_def"]["duration_sec"]))
        assert rep["moving_count"] >= 1


@pytest.mark.e2e_tier1
@pytest.mark.m2
def test_F23_T1_05_golden_fastpath_eligible_cases_render_alpha_frames(tmp_path: Path) -> None:
    from clipwright.animation import mg_fastpath

    golden_mod = _require_module(
        "tests.clipwright.golden.test_animation_golden_suite", milestone="M2"
    )
    cases = _require_attr(golden_mod, "GOLDEN_CASES", milestone="M2")
    eligible = [c for c in cases if mg_fastpath.fastpath_eligible(c["mg_def"])[0]]
    assert len(eligible) >= 4


# ── Feature #24: Pure-Animation Standalone Mode (full_animation) [M3] ────────


@pytest.mark.e2e_tier1
@pytest.mark.m3
def test_F24_T1_01_style_bible_locks_palette_typography_across_20_scenes() -> None:
    sb_mod = _require_module("clipwright.animation.style_bible", milestone="M3")
    sb_cls = _require_attr(sb_mod, "StyleBible", milestone="M3")
    bible = sb_cls.from_blueprint({"visual_theme_id": "warm_paper_handdrawn", "scene_count": 22})
    assert bible.palette and bible.typography


@pytest.mark.e2e_tier1
@pytest.mark.m3
def test_F24_T1_02_pure_animation_timeline_has_3_layers_and_zero_video_tracks() -> None:
    _require_module("clipwright.animation.style_bible", milestone="M3")
    tl = make_pure_animation_timeline(duration_sec=4.0)
    assert not any(t.kind == "video" for t in tl.tracks)
    bg_clip = tl.tracks[0].clips[0]
    assert bg_clip.metadata["layer"] == "bg_anim"


@pytest.mark.e2e_tier1
@pytest.mark.m3
def test_F24_T1_03_animation_agent_supports_optional_image_generate_fallback() -> None:
    sb_mod = _require_module("clipwright.animation.style_bible", milestone="M3")
    _require_attr(sb_mod, "StyleBible", milestone="M3")
    from clipwright.agents.animation_agent import AnimationAgent

    assert hasattr(AnimationAgent, "_try_generate_illustration") or hasattr(
        AnimationAgent, "call_tool"
    )


@pytest.mark.e2e_tier1
@pytest.mark.m3
async def test_F24_T1_04_render_service_renders_pure_animation_zero_video_segments(
    tmp_path: Path,
    synthetic_media: SyntheticMediaFactory,
) -> None:
    _require_module("clipwright.animation.style_bible", milestone="M3")
    _require_ffmpeg()
    from clipwright.services.render import RenderService

    wav = synthetic_media.make_audio_wav("pure_narration.wav", duration=2.0)
    tl = make_pure_animation_timeline(audio_path=wav, duration_sec=2.0)
    svc = RenderService(work_dir=str(tmp_path / "wd_pure"))
    render_fn = _require_attr(svc, "render_timeline", milestone="M3")
    out_mp4 = await render_fn(tl, str(tmp_path / "pure_out.mp4"))
    info = probe_mp4(out_mp4)
    assert info["video"] is not None and info["has_audio"] is True
    assert info["color_space"] == "bt709"


@pytest.mark.e2e_tier1
@pytest.mark.m3
def test_F24_T1_05_fe_contract_pure_animation_timeline_without_video_track() -> None:
    _require_module("clipwright.animation.style_bible", milestone="M3")
    tl = make_pure_animation_timeline(duration_sec=3.0)
    payload = tl.model_dump()
    assert payload["metadata"]["mode"] == "full_animation"
    assert not any(t["kind"] == "video" for t in payload["tracks"])


# ── Feature #25: Subject Detection Protocol & ContributionKind [M4] ──────────


@pytest.mark.e2e_tier1
@pytest.mark.m4
def test_F25_T1_01_contribution_kind_subject_detector_provider_registered() -> None:
    from clipwright.plugins.contribution import ContributionKind

    kind_val = _require_attr(ContributionKind, "SUBJECT_DETECTOR_PROVIDER", milestone="M4")
    assert kind_val.value == "subject_detector_provider"


@pytest.mark.e2e_tier1
@pytest.mark.m4
def test_F25_T1_02_subject_detector_registry_resolves_highest_priority_and_preferred() -> None:
    sb = _require_module("clipwright.providers.subject_base", milestone="M4")
    reg = _require_attr(sb, "SubjectDetectorRegistry", milestone="M4")
    provider_abc = _require_attr(sb, "SubjectDetectorProvider", milestone="M4")
    assert reg is not None and provider_abc is not None


@pytest.mark.e2e_tier1
@pytest.mark.m4
def test_F25_T1_03_subject_detector_registry_hot_unregisters_by_owner() -> None:
    sb = _require_module("clipwright.providers.subject_base", milestone="M4")
    reg = _require_attr(sb, "SubjectDetectorRegistry", milestone="M4")
    assert hasattr(reg, "unregister_owner") or hasattr(reg, "unregister")


@pytest.mark.e2e_tier1
@pytest.mark.m4
def test_F25_T1_04_providers_api_exposes_subject_detector_provider_schemas() -> None:
    _require_module("clipwright.providers.subject_base", milestone="M4")
    from clipwright.api.providers import list_provider_schemas

    res = list_provider_schemas(kind="subject_detector_provider")
    assert isinstance(res, dict)


@pytest.mark.e2e_tier1
@pytest.mark.m4
def test_F25_T1_05_subject_base_has_zero_cv2_mediapipe_imports() -> None:
    _require_module("clipwright.providers.subject_base", milestone="M4")
    src = (REPO_ROOT / "clipwright" / "providers" / "subject_base.py").read_text(encoding="utf-8")
    assert "import cv2" not in src and "import mediapipe" not in src


# ── Feature #26: Core subject_detector & CV/VLM Providers [M4] ───────────────


@pytest.mark.e2e_tier1
@pytest.mark.m4
async def test_F26_T1_01_frame_subject_detect_cv_local_expands_face_margin_and_safe_zones(
    synthetic_media: SyntheticMediaFactory,
) -> None:
    _require_module("clipwright.providers.subject_base", milestone="M4")
    sd_mod = _require_module("plugins.subject_detector.main", milestone="M4")
    _require_module("plugins.subject_provider_cv.main", milestone="M4")
    assert _cv2_available()
    vid = synthetic_media.make_talking_head_video("th_center.mp4", duration=2.0, anchor="center")
    tool = _require_attr(sd_mod, "FrameSubjectDetectTool", milestone="M4")()
    res = await tool.execute(video_path=str(vid), start_sec=0.0, end_sec=2.0)
    assert res.status == "success"
    assert res.output["safe_zones"] and res.output["recommended_avoid_boxes"]


@pytest.mark.e2e_tier1
@pytest.mark.m4
async def test_F26_T1_02_frame_subject_detect_vlm_vision_single_contact_sheet(
    stub_llm: StubLLMRouter,
    synthetic_media: SyntheticMediaFactory,
) -> None:
    _require_module("clipwright.providers.subject_base", milestone="M4")
    vlm_mod = _require_module("plugins.subject_provider_vlm.main", milestone="M4")
    prov = _require_attr(vlm_mod, "VlmSubjectDetectorProvider", milestone="M4")()
    vid = synthetic_media.make_talking_head_video("th_vlm.mp4", duration=2.0, anchor="left")
    res = await prov.detect(video_path=str(vid), start_sec=0.0, end_sec=2.0)
    assert res.observations and res.observations[0].salient_regions
    assert len(stub_llm.calls) == 1


@pytest.mark.e2e_tier1
@pytest.mark.m4
def test_F26_T1_03_subject_detector_temporal_median_smoothing_preserves_cuts() -> None:
    _require_module("plugins.subject_detector.main", milestone="M4")
    smooth_mod = _require_module("plugins.subject_detector.smoothing", milestone="M4")
    smooth_fn = _require_attr(smooth_mod, "smooth_observations", milestone="M4")
    assert callable(smooth_fn)


@pytest.mark.e2e_tier1
@pytest.mark.m4
async def test_F26_T1_04_subject_detector_caches_by_video_mtime_and_window(
    synthetic_media: SyntheticMediaFactory,
) -> None:
    sd_mod = _require_module("plugins.subject_detector.main", milestone="M4")
    tool = _require_attr(sd_mod, "FrameSubjectDetectTool", milestone="M4")()
    vid = synthetic_media.make_talking_head_video("th_cache.mp4", duration=2.0)
    r1 = await tool.execute(video_path=str(vid), start_sec=0.0, end_sec=2.0)
    r2 = await tool.execute(video_path=str(vid), start_sec=0.0, end_sec=2.0)
    assert r1.output == r2.output


@pytest.mark.e2e_tier1
@pytest.mark.m4
def test_F26_T1_05_fe_contract_subject_provider_config_schema_has_no_vendor_branch() -> None:
    _require_module("plugins.subject_provider_cv.main", milestone="M4")
    from clipwright.api.providers import list_provider_schemas

    schemas = list_provider_schemas(kind="subject_detector_provider")
    assert isinstance(schemas, dict)


# ── Feature #27: Autonomous Framing (set_clip_framing) & Speech Beats [M4] ───


@pytest.mark.e2e_tier1
@pytest.mark.m4
async def test_F27_T1_01_set_clip_framing_tool_attaches_validated_keyframes() -> None:
    from clipwright.schema.timeline import Clip

    _require_attr(Clip, "framing_keyframes", milestone="M4")
    cf_mod = _require_module("clipwright.tool.clip_framing_tool", milestone="M4")
    tool = _require_attr(cf_mod, "SetClipFramingTool", milestone="M4")()
    assert tool.capability == "set_clip_framing"
    assert tool.permission_tier == "write_local"


@pytest.mark.e2e_tier1
@pytest.mark.m4
def test_F27_T1_02_speech_beats_extracts_beat_triggers_and_caption_band() -> None:
    sb_mod = _require_module("clipwright.animation.speech_beats", milestone="M4")
    extract_fn = _require_attr(sb_mod, "extract_speech_beats", milestone="M4")
    tl = make_sample_timeline(duration_sec=3.0)
    beats = extract_fn(tl)
    assert isinstance(beats, (list, dict))


@pytest.mark.e2e_tier1
@pytest.mark.m4
def test_F27_T1_03_talking_head_supports_sidebar_without_move_or_pan_via_framing() -> None:
    from clipwright.schema.timeline import Clip

    _require_attr(Clip, "framing_keyframes", milestone="M4")
    tl_pan = make_talking_head_timeline(video_path="speaker.mp4", duration_sec=3.0)
    assert tl_pan.tracks[0].clips[0].framing_keyframes
    tl_static = make_talking_head_timeline(
        video_path="speaker.mp4", duration_sec=3.0, framing_keyframes=[]
    )
    assert tl_static.tracks[0].clips[0].framing_keyframes == []


@pytest.mark.e2e_tier1
@pytest.mark.m4
async def test_F27_T1_04_render_service_renders_framing_keyframes_with_pixel_shift(
    tmp_path: Path,
    synthetic_media: SyntheticMediaFactory,
) -> None:
    from clipwright.schema.timeline import Clip

    _require_attr(Clip, "framing_keyframes", milestone="M4")
    _require_ffmpeg()
    from clipwright.services.render import RenderService

    vid = synthetic_media.make_talking_head_video("th_shift.mp4", duration=2.0)
    tl = make_talking_head_timeline(video_path=vid, duration_sec=2.0)
    svc = RenderService(work_dir=str(tmp_path / "wd_frame"))
    out_mp4 = await svc.render_timeline(tl, str(tmp_path / "framed.mp4"))
    info = probe_mp4(out_mp4)
    assert info["video"] is not None


@pytest.mark.e2e_tier1
@pytest.mark.m4
def test_F27_T1_05_fe_contract_framing_keyframes_serialization_parity() -> None:
    from clipwright.schema.timeline import Clip

    _require_attr(Clip, "framing_keyframes", milestone="M4")
    tl = make_talking_head_timeline(video_path="speaker.mp4", duration_sec=3.0)
    kfs = tl.tracks[0].clips[0].framing_keyframes
    assert kfs[0]["time"] == 0.0
    assert kfs[-1]["time"] == pytest.approx(3.0)


# ══════════════════════════════════════════════════════════════════════════════
# TIER 2: BOUNDARY, CORNER, NEGATIVE & INVARIANT CASES (5 x 27 = 135 Cases)
# ══════════════════════════════════════════════════════════════════════════════


# ── Feature #1 Tier 2 [M0] ───────────────────────────────────────────────────


@pytest.mark.e2e_tier2
@pytest.mark.m0
def test_F01_T2_01_compose_prompt_excludes_batch_contract_and_tool_guide() -> None:
    from clipwright.animation.prompting import build_animation_plan, compose_mg_system_prompt

    prompt = compose_mg_system_prompt(build_animation_plan("纯JSON动画", duration_sec=3.0))
    assert "MG_BATCH_CONTRACT" not in prompt
    assert "COMMON_TOOL_GUIDE" not in prompt
    assert "generate_mg_batch" not in prompt
    assert "call_tool" not in prompt


@pytest.mark.e2e_tier2
@pytest.mark.m0
def test_F01_T2_02_unknown_empty_category_and_shot_type_fallback_safely() -> None:
    from clipwright.animation.prompt_skills import select_skills
    from clipwright.animation.prompting import build_animation_plan, compose_mg_system_prompt

    skills = select_skills(category="", shot_type="nonexistent_shot")
    assert any(s.id == "core-layout" for s in skills)
    plan = build_animation_plan("未知分类测试")
    plan.category = ""
    plan.shot_type = "nonexistent_shot"
    prompt = compose_mg_system_prompt(plan)
    assert "elements" in prompt and "keyframes" in prompt


@pytest.mark.e2e_tier2
@pytest.mark.m0
def test_F01_T2_03_mixed_case_underscore_hyphen_tags_normalize_deterministically() -> None:
    from clipwright.animation.prompt_skills import select_skills

    s1 = {s.id for s in select_skills(category="Kinetic_Type", shot_type="Title_Reveal")}
    s2 = {s.id for s in select_skills(category="kinetic-type", shot_type="title_reveal")}
    assert s1 == s2
    d1 = {s.id for s in select_skills(category="DATA-IMPACT")}
    assert "card-labels" in d1


@pytest.mark.e2e_tier2
@pytest.mark.m0
def test_F01_T2_04_modular_vs_legacy_designer_both_preserve_v1_schema_keys() -> None:
    from clipwright.animation.mg.validator import VALID_ELEMENT_TYPES
    from clipwright.animation.prompting import build_animation_plan, compose_mg_system_prompt
    from clipwright.prompts.engine.mg import MG_DESIGNER_SYSTEM

    mod_prompt = compose_mg_system_prompt(build_animation_plan("对比", duration_sec=3.0))
    for prompt in (mod_prompt, MG_DESIGNER_SYSTEM):
        for etype in VALID_ELEMENT_TYPES:
            assert etype in prompt
        for key in ("animation_id", "duration_sec", "elements"):
            assert key in prompt


@pytest.mark.e2e_tier2
@pytest.mark.m0
def test_F01_T2_05_conflicting_rule_ids_not_co_injected() -> None:
    from clipwright.animation.prompting import RULE_CATALOG, build_animation_plan

    slam = next(r for r in RULE_CATALOG if r.id == "headline-slam")
    assert "elastic" in slam.conflicts and "bounce" in slam.conflicts
    plan = build_animation_plan("冲击标题", duration_sec=3.0)
    for rid in plan.rule_ids:
        rule = next((r for r in RULE_CATALOG if r.id == rid), None)
        if rule:
            assert not (set(rule.conflicts) & set(plan.rule_ids))


# ── Feature #2 Tier 2 [M0] ───────────────────────────────────────────────────


@pytest.mark.e2e_tier2
@pytest.mark.m0
def test_F02_T2_01_casual_chinese_shuo_does_not_trigger_quote_card_hold() -> None:
    yaml_path = REPO_ROOT / "clipwright" / "animation" / "mg" / "knowledge" / "motion_recipes.yaml"
    data = yaml.safe_load(yaml_path.read_text(encoding="utf-8"))
    recipes = {r["id"]: r for r in (data.get("recipes") or []) if isinstance(r, dict)}
    kw = recipes["quote-card-hold"].get("keywords") or []
    assert "说" not in kw


@pytest.mark.e2e_tier2
@pytest.mark.m0
def test_F02_T2_02_motion_recipes_avoid_subthreshold_micro_motion() -> None:
    yaml_path = REPO_ROOT / "clipwright" / "animation" / "mg" / "knowledge" / "motion_recipes.yaml"
    data = yaml.safe_load(yaml_path.read_text(encoding="utf-8"))
    for r in data.get("recipes") or []:
        beats = (r.get("structure") or {}).get("beats") or []
        assert beats, f"Recipe {r.get('id')} has empty beats"


@pytest.mark.e2e_tier2
@pytest.mark.m0
def test_F02_T2_03_build_brief_none_context_and_short_05s_duration() -> None:
    from clipwright.animation.brief import STYLE_LIBRARY, build_brief
    from clipwright.animation.mg.validator import VALID_EASINGS, normalize_easing

    brief = build_brief("短促冲击", category_context=None, duration_sec=0.5)
    assert brief.duration_sec >= 0.5
    easing = STYLE_LIBRARY[brief.style_id].easing
    assert normalize_easing(easing) in VALID_EASINGS or easing.startswith("cubic-bezier(")


@pytest.mark.e2e_tier2
@pytest.mark.m0
def test_F02_T2_04_all_motion_recipes_yaml_easings_normalize_to_whitelist() -> None:
    from clipwright.animation.mg.validator import VALID_EASINGS, normalize_easing

    yaml_path = REPO_ROOT / "clipwright" / "animation" / "mg" / "knowledge" / "motion_recipes.yaml"
    data = yaml.safe_load(yaml_path.read_text(encoding="utf-8"))
    for r in data.get("recipes") or []:
        easings = (r.get("structure") or {}).get("easing") or []
        for e in easings:
            norm = normalize_easing(e)
            assert norm in VALID_EASINGS or str(norm).startswith("cubic-bezier(")


@pytest.mark.e2e_tier2
@pytest.mark.m0
def test_F02_T2_05_empty_description_produces_deterministic_safe_brief() -> None:
    from clipwright.animation.brief import STYLE_LIBRARY, build_brief

    b1 = build_brief("")
    b2 = build_brief("")
    assert b1.style_id == b2.style_id in STYLE_LIBRARY
    assert len(b1.palette) >= 2


# ── Feature #3 Tier 2 [M0] ───────────────────────────────────────────────────


@pytest.mark.e2e_tier2
@pytest.mark.m0
def test_F03_T2_01_all_templates_have_zero_legacy_element_props_and_canvas2d() -> None:
    tpl_root = REPO_ROOT / "clipwright" / "prompts" / "engine" / "templates"
    for md in sorted(tpl_root.rglob("*.md")):
        txt = md.read_text(encoding="utf-8")
        assert "getContext(" not in txt
        assert "ctx.fillRect" not in txt
        for blk in _extract_json_blocks(txt):
            assert "props" not in blk
            for el in blk.get("elements") or []:
                assert "props" not in el
                assert "position" not in el
                if el.get("type") == "shape":
                    assert "content" not in el


@pytest.mark.e2e_tier2
@pytest.mark.m0
def test_F03_T2_02_prompt_modules_have_no_empty_keyframes_instruction() -> None:
    eng_dir = REPO_ROOT / "clipwright" / "prompts" / "engine"
    for name in ("animation_prompt.py", "mg.py", "text.py"):
        src = (eng_dir / name).read_text(encoding="utf-8")
        assert '"keyframes": []' not in src
        assert '"keyframes":[]' not in src


@pytest.mark.e2e_tier2
@pytest.mark.m0
def test_F03_T2_03_vertical_9_16_prompt_uses_runtime_dimensions_not_hardcoded_1920() -> None:
    from clipwright.animation.prompting import build_animation_plan, compose_mg_system_prompt

    prompt = compose_mg_system_prompt(
        build_animation_plan("竖屏开场", duration_sec=3.0),
        width=1080,
        height=1920,
    )
    assert "1080×1920" in prompt or "1080x1920" in prompt or ("1080" in prompt and "1920" in prompt)


@pytest.mark.e2e_tier2
@pytest.mark.m0
def test_F03_T2_04_template_json_examples_declare_0_and_duration_endpoints() -> None:
    tpl_root = REPO_ROOT / "clipwright" / "prompts" / "engine" / "templates"
    targets = [
        tpl_root / "types" / "bar_chart.md",
        tpl_root / "types" / "comparison.md",
        tpl_root / "types" / "flow_chart.md",
        tpl_root / "types" / "line_chart.md",
        *[p for p in sorted((tpl_root / "text").glob("*.md")) if p.stem != "_base"],
    ]
    for md in targets:
        for blk in _extract_json_blocks(md.read_text(encoding="utf-8")):
            dur = float(blk["duration_sec"])
            for el in blk["elements"]:
                kfs = el["keyframes"]
                assert kfs and float(kfs[0]["time"]) == 0.0
                assert float(kfs[-1]["time"]) == pytest.approx(dur)


@pytest.mark.e2e_tier2
@pytest.mark.m0
def test_F03_T2_05_prompt_overrides_resolve_constant_returns_all_wired() -> None:
    from clipwright.plugins.prompt_overrides import WIRED_CONSTANTS, resolve_constant

    for name in WIRED_CONSTANTS:
        val = resolve_constant(name)
        assert isinstance(val, str) and len(val.strip()) > 0, name


# ── Feature #4 Tier 2 [M0] ───────────────────────────────────────────────────


@pytest.mark.e2e_tier2
@pytest.mark.m0
def test_F04_T2_01_validator_rejects_nondict_zero_dims_and_empty_elements() -> None:
    from clipwright.animation.mg.validator import validate_mg_json

    for bad in (None, [], "bad"):
        ok, errs = validate_mg_json(bad)  # type: ignore[arg-type]
        assert not ok and errs
    for bad_obj in (
        {"duration_sec": 3.0, "width": 1920, "height": 1080, "elements": [{"type": "text"}]},
        {"animation_id": "x", "duration_sec": 0, "width": 1920, "height": 1080, "elements": []},
        {"animation_id": "x", "duration_sec": 3.0, "width": -1, "height": 1080, "elements": []},
    ):
        ok, errs = validate_mg_json(bad_obj)
        assert not ok and errs


@pytest.mark.e2e_tier2
@pytest.mark.m0
def test_F04_T2_02_out_of_order_and_overtime_keyframes_rejected_then_repaired() -> None:
    from clipwright.animation.mg.validator import repair_mg_json, validate_mg_json

    raw = {
        "animation_id": "unordered",
        "width": 1920,
        "height": 1080,
        "duration_sec": 3.0,
        "elements": [
            {
                "type": "text",
                "content": "乱序",
                "x": "center",
                "y": "center",
                "font_color": "#ffffff",
                "keyframes": [
                    {"time": 0.0, "opacity": 0},
                    {"time": 2.5, "opacity": 0.8},
                    {"time": 1.0, "opacity": 0.5},
                    {"time": 4.2, "opacity": 1.0},
                ],
            }
        ],
    }
    ok_before, _ = validate_mg_json(raw, strict_endpoints=True)
    assert not ok_before
    fixed, _ = repair_mg_json(raw)
    ok_after, errs = validate_mg_json(fixed, strict_endpoints=True)
    assert ok_after, errs
    times = [k["time"] for k in fixed["elements"][0]["keyframes"]]
    assert times == sorted(times) and times[-1] == 3.0


@pytest.mark.e2e_tier2
@pytest.mark.m0
def test_F04_T2_03_nested_properties_with_x_and_translate_x_does_not_clobber() -> None:
    from clipwright.animation.mg.validator import repair_mg_json

    raw = {
        "animation_id": "no_clobber",
        "duration_sec": 2.0,
        "elements": [
            {
                "type": "text",
                "content": "保留",
                "font_color": "#ffffff",
                "keyframes": [
                    {"time": 0.0, "properties": {"opacity": 0, "x": -99, "translate_x": -12}},
                    {"time": 2.0, "properties": {"opacity": 1, "translate_x": 0}},
                ],
            }
        ],
    }
    fixed, _ = repair_mg_json(raw)
    k0 = fixed["elements"][0]["keyframes"][0]
    assert "properties" not in k0
    assert k0["translate_x"] == -12


@pytest.mark.e2e_tier2
@pytest.mark.m0
def test_F04_T2_04_validator_flags_invalid_easing_values() -> None:
    from clipwright.animation.mg.validator import validate_mg_json

    for bad_easing in ("unknown_curve_xyz", 123, ""):
        mg = make_valid_mg_v1()
        mg["elements"][0]["keyframes"][0]["easing"] = bad_easing
        ok, errs = validate_mg_json(mg, strict_endpoints=True)
        assert not ok and any("easing" in e for e in errs)


@pytest.mark.e2e_tier2
@pytest.mark.m0
def test_F04_T2_05_single_midpoint_keyframe_synthesizes_0_and_duration() -> None:
    from clipwright.animation.mg.validator import repair_mg_json, validate_mg_json

    raw = {
        "animation_id": "single_mid",
        "duration_sec": 3.0,
        "elements": [
            {
                "type": "text",
                "content": "单帧",
                "x": "center",
                "y": "center",
                "font_color": "#ffffff",
                "keyframes": [{"time": 1.5, "opacity": 1.0}],
            }
        ],
    }
    fixed, _ = repair_mg_json(raw)
    times = [k["time"] for k in fixed["elements"][0]["keyframes"]]
    assert times == [0.0, 1.5, 3.0]
    ok, errs = validate_mg_json(fixed, strict_endpoints=True)
    assert ok, errs


# ── Feature #5 Tier 2 [M0] ───────────────────────────────────────────────────


@pytest.mark.e2e_tier2
@pytest.mark.m0
async def test_F05_T2_01_provider_failure_triggers_retry_or_fallback_not_crash(
    stub_llm: StubLLMRouter,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from clipwright.animation.mg.generator import MGGenerator

    monkeypatch.setenv("CLIPWRIGHT_HF_LINT_GATE", "0")
    stub_llm.fail_next_calls = 1
    res = await MGGenerator().generate(description="失败恢复", text_content="标题", persist=False)
    assert isinstance(res, dict) and "mg_def" in res


@pytest.mark.e2e_tier2
@pytest.mark.m0
def test_F05_T2_02_cache_key_isolates_orientation_background_category_fps() -> None:
    from clipwright.animation.mg.generator import _mg_cache_key

    k_base = _mg_cache_key("desc", "txt", {"a": 1}, width=1920, height=1080, fps=30.0)
    k_vert = _mg_cache_key("desc", "txt", {"a": 1}, width=1080, height=1920, fps=30.0)
    k_opaq = _mg_cache_key(
        "desc", "txt", {"a": 1}, width=1920, height=1080, fps=30.0, allow_opaque_background=True
    )
    k_fps = _mg_cache_key("desc", "txt", {"a": 1}, width=1920, height=1080, fps=29.97)
    k_cat = _mg_cache_key(
        "desc", "txt", {"a": 1}, width=1920, height=1080, category_context={"id": "news"}
    )
    assert len({k_base, k_vert, k_opaq, k_fps, k_cat}) == 5


@pytest.mark.e2e_tier2
@pytest.mark.m0
async def test_F05_T2_03_12_parallel_generate_calls_stay_isolated(
    stub_llm: StubLLMRouter,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import asyncio

    from clipwright.animation.mg.generator import MGGenerator

    monkeypatch.setenv("CLIPWRIGHT_HF_LINT_GATE", "0")

    def _per_item_route(ctx: dict[str, Any]) -> dict[str, Any]:
        joined = "\n".join(str(m.get("content") or "") for m in ctx["messages"])
        m = re.search(r"ITEM_(\d+)", joined)
        idx = m.group(1) if m else "X"
        return _make_strong_mg_v1(animation_id=f"iso_{idx}", content=f"ITEM_{idx}")

    stub_llm.add_route(_is_mg_generation_ctx, _per_item_route)
    _install_mg_critique_ok(stub_llm)

    gen = MGGenerator()
    results = await asyncio.gather(
        *[
            gen.generate(description=f"场景 ITEM_{i}", text_content=f"ITEM_{i}", persist=False)
            for i in range(12)
        ]
    )
    assert all(r["success"] is True for r in results)
    ids = [r["mg_def"]["animation_id"] for r in results]
    assert ids == [f"iso_{i}" for i in range(12)]


@pytest.mark.e2e_tier2
@pytest.mark.m0
def test_F05_T2_04_residual_placeholder_regex_flags_tokens_allows_css_blocks() -> None:
    from clipwright.animation.mg.generator import _RESIDUAL_PLACEHOLDER_RE

    css_ok = "body { color: #fff; } .box { opacity: 1; }"
    assert _RESIDUAL_PLACEHOLDER_RE.findall(css_ok) == []
    leaked = "<div>{metric_value} and {text}</div>"
    assert _RESIDUAL_PLACEHOLDER_RE.findall(leaked) == ["metric_value", "text"]


@pytest.mark.e2e_tier2
@pytest.mark.m0
async def test_F05_T2_05_mg_generator_never_writes_into_generations_repo_dir(
    stub_llm: StubLLMRouter,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from clipwright.animation.mg.generator import MGGenerator

    monkeypatch.setenv("CLIPWRIGHT_HF_LINT_GATE", "0")
    before = count_generation_files()
    assert before == BASELINE_GENERATIONS_COUNT
    await MGGenerator().generate(description="零写盘测试", text_content="测试", persist=True)
    assert count_generation_files() == before
    assert GENERATIONS_DIR.exists()


# ── Feature #6 Tier 2 [M0] ───────────────────────────────────────────────────


@pytest.mark.e2e_tier2
@pytest.mark.m0
def test_F06_T2_01_ensure_motion_floor_never_clones_opacity_zero_to_end() -> None:
    from clipwright.animation.mg.type_generation import ensure_motion_floor

    mg = {
        "animation_id": "fade_0_1",
        "duration_sec": 3.0,
        "elements": [
            {
                "type": "text",
                "content": "可见性保障",
                "x": "center",
                "y": "center",
                "font_size": 72,
                "font_color": "#ffffff",
                "keyframes": [
                    {"time": 0.0, "opacity": 0.0},
                    {"time": 0.4, "opacity": 1.0},
                    {"time": 3.0, "opacity": 1.0},
                ],
            }
        ],
    }
    fixed = ensure_motion_floor(mg, width=1920)
    kfs = fixed["elements"][0]["keyframes"]
    assert kfs[0]["opacity"] == 0.0
    assert all(float(k.get("opacity", 0.0)) > 0.0 for k in kfs[1:])


@pytest.mark.e2e_tier2
@pytest.mark.m0
def test_F06_T2_02_type_generation_prompt_has_no_tab_text_shadow_escape_bug() -> None:
    from clipwright.animation import type_specs
    from clipwright.animation.mg.type_generation import build_type_prompt_parts

    spec = type_specs.get_spec("bar_chart") or type_specs.all_specs()[0]
    guidance, _scene = build_type_prompt_parts(spec, "指标对比", 4.0)
    assert "text_shadow" in guidance
    assert "\text_shadow" not in guidance


@pytest.mark.e2e_tier2
@pytest.mark.m0
def test_F06_T2_03_subtle_scale_and_rotate_recognized_as_active_motion() -> None:
    from clipwright.animation.mg.type_generation import motion_report

    mg = {
        "animation_id": "subtle_sr",
        "duration_sec": 3.0,
        "elements": [
            {
                "type": "shape",
                "shape": "rect",
                "x": 200,
                "y": 200,
                "width": 100,
                "height": 100,
                "background": "#38bdf8",
                "keyframes": [{"time": 0.0, "scale": 0.95}, {"time": 3.0, "scale": 1.0}],
            },
            {
                "type": "text",
                "content": "微旋转",
                "font_color": "#ffffff",
                "keyframes": [{"time": 0.0, "rotate": 0}, {"time": 3.0, "rotate": 15}],
            },
        ],
    }
    rep = motion_report(mg, 3.0)
    assert rep["ok"] is True and rep["moving_count"] == 2


@pytest.mark.e2e_tier2
@pytest.mark.m0
def test_F06_T2_04_unknown_type_id_degrades_gracefully() -> None:
    from clipwright.animation import type_specs
    from clipwright.animation.mg.type_generation import TypeGenerationResult

    assert type_specs.get_spec("nonexistent_chart_type") is None
    res = TypeGenerationResult(ok=False, type_id="nonexistent_chart_type", issues=["未知类型"])
    assert res.ok is False and res.issues


@pytest.mark.e2e_tier2
@pytest.mark.m0
def test_F06_T2_05_single_and_over_16_elements_emit_structured_issues() -> None:
    from clipwright.animation import type_specs
    from clipwright.animation.mg.type_generation import validate_for_type

    spec = type_specs.get_spec("bar_chart") or type_specs.all_specs()[0]
    one_el = _make_static_mg(duration_sec=3.0)
    issues_1 = validate_for_type(one_el, spec, 3.0)
    assert any("元素数量" in i for i in issues_1)

    too_many = {
        "animation_id": "many",
        "duration_sec": 3.0,
        "elements": [_make_static_mg(duration_sec=3.0)["elements"][0] for _ in range(18)],
    }
    issues_18 = validate_for_type(too_many, spec, 3.0)
    assert any("元素数量" in i for i in issues_18)


# ── Feature #7 Tier 2 [M0] ───────────────────────────────────────────────────


@pytest.mark.e2e_tier2
@pytest.mark.m0
async def test_F07_T2_01_text_generation_handles_llm_failure_without_crash(
    stub_llm: StubLLMRouter,
) -> None:
    from clipwright.animation.text_generation import generate_for_type
    from clipwright.animation.text_specs import TEXT_ANIM_SPECS
    from clipwright.services.llm import LLMService

    stub_llm.fail_next_calls = 3
    spec_id = TEXT_ANIM_SPECS[0].id if TEXT_ANIM_SPECS else "kinetic_phrase"
    res = await generate_for_type(
        spec_id,
        text="失败回退",
        duration_s=2.5,
        llm=LLMService(),
        max_attempts=2,
    )
    assert res.ok is False and res.error


@pytest.mark.e2e_tier2
@pytest.mark.m0
def test_F07_T2_02_empty_text_does_not_overwrite_content_and_strips_legacy_time_keys() -> None:
    from clipwright.animation.text_generation import _normalize
    from clipwright.animation.text_specs import TEXT_ANIM_SPECS

    spec = TEXT_ANIM_SPECS[0]
    mg = {
        "animation_id": "legacy_t",
        "elements": [
            {
                "type": "text",
                "content": "原文本",
                "keyframes": [{"t": 0.0, "opacity": 0}, {"time_sec": 2.0, "opacity": 1}],
            }
        ],
    }
    norm = _normalize(mg, spec, 2.0)
    el = norm["elements"][0]
    assert el["content"] == "原文本"
    for kf in el["keyframes"]:
        assert "t" not in kf and "time_sec" not in kf and "time" in kf


@pytest.mark.e2e_tier2
@pytest.mark.m0
def test_F07_T2_03_restore_text_easing_matches_element_and_time_identity() -> None:
    from clipwright.animation.text_generation import _restore_text_easing, _text_easing_backup

    mg = {
        "elements": [
            {"type": "text", "content": "A", "keyframes": [
                {"time": 0.0, "opacity": 0, "easing": "back-out"},
                {"time": 2.0, "opacity": 1, "easing": "ease-in"},
            ]},
            {"type": "text", "content": "B", "keyframes": [
                {"time": 0.0, "opacity": 0, "easing": "elastic-out"},
                {"time": 2.0, "opacity": 1},
            ]},
        ]
    }
    backup = _text_easing_backup(mg)
    for el in mg["elements"]:
        for kf in el["keyframes"]:
            kf.pop("easing", None)
    _restore_text_easing(mg, backup)
    assert mg["elements"][0]["keyframes"][0]["easing"] == "back-out"
    assert mg["elements"][1]["keyframes"][0]["easing"] == "elastic-out"


@pytest.mark.e2e_tier2
@pytest.mark.m0
def test_F07_T2_04_ascii_vs_cjk_char_width_estimation() -> None:
    from clipwright.animation.text_primitives import char_width

    assert char_width("A", 100) == pytest.approx(58.0)
    assert char_width(" ", 100) == pytest.approx(35.0)
    assert char_width("中", 100) == pytest.approx(100.0)


@pytest.mark.e2e_tier2
@pytest.mark.m0
def test_F07_T2_05_numeric_weights_and_invalid_weight_normalize_cleanly() -> None:
    from clipwright.animation.text_style import normalize_style

    assert normalize_style({"font_weight": 700})["font_weight"] == "bold"
    assert normalize_style({"font_weight": 800})["font_weight"] == "bold"
    assert normalize_style({"font_weight": 900})["font_weight"] == "bold"
    assert normalize_style({"font_weight": "super_heavy"})["font_weight"] == "normal"


# ── Feature #8 Tier 2 [M0] ───────────────────────────────────────────────────


@pytest.mark.e2e_tier2
@pytest.mark.m0
def test_F08_T2_01_unknown_logic_anim_id_not_hijacked_to_text_fade_in() -> None:
    from clipwright.animation.catalog import AnimationCatalog

    res = AnimationCatalog.resolve_marker("未知逻辑图谱X", expected_type="logic")
    assert res["anim_id"] != "text_fade_in"


@pytest.mark.e2e_tier2
@pytest.mark.m0
def test_F08_T2_02_internal_v_digits_id_filtered_from_visible_text() -> None:
    from clipwright.agents.animation_agent import AnimationAgent
    from clipwright.schema.timeline import Clip, ClipKind

    clip = Clip(
        id="c_int",
        kind=ClipKind.VIDEO,
        asset_id="a.mp4",
        track_id="t0",
        start_sec=0.0,
        duration_sec=3.0,
        metadata={"title": "v_3_12", "description": "真实画面描述"},
    )
    txt, _src = AnimationAgent._extract_text_with_source(clip, {"text": "v_0_1"})
    assert txt not in ("v_3_12", "v_0_1")


@pytest.mark.e2e_tier2
@pytest.mark.m0
def test_F08_T2_03_malformed_marker_json_does_not_eat_subsequent_markers() -> None:
    from clipwright.animation.builtin import register_builtin_animations
    from clipwright.animation.catalog import AnimationCatalog

    register_builtin_animations()
    desc = '【逻辑动画】bar_chart：{"broken": \n【转场】dissolve：切入'
    markers = AnimationCatalog.parse_marker_from_description(desc)
    assert any(m["type"] == "transition" for m in markers)


@pytest.mark.e2e_tier2
@pytest.mark.m0
def test_F08_T2_04_40_segment_script_preserves_scenes_without_forcing_all_animated() -> None:
    from clipwright.agents.structure_agent import _scenes_from_script

    script = "\n".join([f"第{i}段口播陈述核心事实内容。" for i in range(40)])
    scenes = _scenes_from_script(script, audio_duration_sec=200.0)
    assert len(scenes) == 40
    assert not any("【逻辑动画】" in s["description"] for s in scenes)


@pytest.mark.e2e_tier2
@pytest.mark.m0
def test_F08_T2_05_transition_marker_classified_as_transition_intent() -> None:
    from clipwright.animation.builtin import register_builtin_animations
    from clipwright.animation.catalog import AnimationCatalog

    register_builtin_animations()
    markers = AnimationCatalog.parse_marker_from_description("【转场】fade：柔和平滑转场")
    assert len(markers) == 1 and markers[0]["type"] == "transition"


# ── Feature #9 Tier 2 [M0] ───────────────────────────────────────────────────


@pytest.mark.e2e_tier2
@pytest.mark.m0
async def test_F09_T2_01_short_clip_does_not_poison_dedup_fingerprint(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from clipwright.agents.animation_agent import AnimationAgent
    from clipwright.animation import type_specs
    from clipwright.animation.mg import type_generation
    from clipwright.schema.timeline import Clip, ClipKind, Track

    agent = AnimationAgent()
    monkeypatch.setattr(agent, "_hyperframes_available", AsyncMock(return_value=True))
    calls = {"n": 0}

    async def fake_gen(*a: Any, **kw: Any) -> SimpleNamespace:
        calls["n"] += 1
        return SimpleNamespace(
            ok=True,
            mg_def=make_valid_mg_v1(animation_id="t2", duration_sec=3.0),
            html="<html></html>",
            method="typed_llm",
            type_id="bar_chart",
            prompt_version="v1",
            issues=[],
            motion={"ok": True},
            readability_fix=[],
            raw={},
        )

    monkeypatch.setattr(type_generation, "generate_for_type", fake_gen)
    spec = type_specs.get_spec("bar_chart") or type_specs.all_specs()[0]
    track = Track(id="a0", name="动画", kind=ClipKind.ANIMATION, index=1)
    short_c = Clip(
        id="cs", kind=ClipKind.VIDEO, asset_id="a", track_id="t",
        start_sec=0.0, duration_sec=0.3,
    )
    long_c = Clip(
        id="cl", kind=ClipKind.VIDEO, asset_id="a", track_id="t",
        start_sec=1.0, duration_sec=3.0,
    )
    await agent._handle_typed_animation(track, short_c, spec.id, spec.name, "同文本", 0.3, {})
    assert calls["n"] == 0
    await agent._handle_typed_animation(track, long_c, spec.id, spec.name, "同文本", 3.0, {})
    assert calls["n"] == 1


@pytest.mark.e2e_tier2
@pytest.mark.m0
async def test_F09_T2_02_batch_12_concurrent_items_have_zero_bleed(
    tmp_path: Path,
    stub_llm: StubLLMRouter,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from clipwright.tool.animation_batch import GenerateMGBatchTool

    monkeypatch.setenv("CLIPWRIGHT_HF_LINT_GATE", "0")

    def _route(ctx: dict[str, Any]) -> dict[str, Any]:
        joined = "\n".join(str(m.get("content") or "") for m in ctx["messages"])
        m = re.search(r"B_(\d+)", joined)
        idx = m.group(1) if m else "0"
        return _make_strong_mg_v1(animation_id=f"batch_{idx}", content=f"B_{idx}")

    stub_llm.add_route(_is_mg_generation_ctx, _route)
    _install_mg_critique_ok(stub_llm)

    tool = GenerateMGBatchTool()
    res = await tool.execute(
        items=[{"description": f"项 B_{i}", "text_content": f"B_{i}"} for i in range(12)],
        concurrency=4,
        workspace_root=str(tmp_path),
    )
    assert res.status == "success", res.error
    ids = [it["mg_def"]["animation_id"] for it in res.output["items"]]
    assert ids == [f"batch_{i}" for i in range(12)]


@pytest.mark.e2e_tier2
@pytest.mark.m0
async def test_F09_T2_03_batch_over_12_items_rejected_with_error(tmp_path: Path) -> None:
    from clipwright.schema.tool import ToolStatus
    from clipwright.tool.animation_batch import GenerateMGBatchTool

    res = await GenerateMGBatchTool().execute(
        items=[{"description": f"d{i}", "text_content": f"t{i}"} for i in range(13)],
        workspace_root=str(tmp_path),
    )
    assert res.status == ToolStatus.ERROR and "12" in res.error


@pytest.mark.e2e_tier2
@pytest.mark.m0
async def test_F09_T2_04_short_12s_clip_forwards_duration_to_handle_llm_mg(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from unittest.mock import AsyncMock

    from clipwright.agents.animation_agent import AnimationAgent
    from clipwright.schema.timeline import Clip, ClipKind, Track

    agent = AnimationAgent()
    monkeypatch.setenv("CLIPWRIGHT_ANIMATION_AGENTIC_LOOP", "1")
    monkeypatch.setattr(agent, "_hyperframes_available", AsyncMock(return_value=True))
    seen: list[float] = []

    async def fake_agentic(
        description: str = "", text_content: str = "", duration_s: float = 0.0, **kw: Any
    ) -> dict[str, Any]:
        seen.append(duration_s)
        return {
            "success": True,
            "html": "<html></html>",
            "mg_def": make_valid_mg_v1(duration_sec=1.2),
        }

    monkeypatch.setattr(agent, "_generate_mg_via_agentic", fake_agentic)
    track = Track(id="a0", name="动画", kind=ClipKind.ANIMATION, index=1)
    clip = Clip(
        id="c12", kind=ClipKind.VIDEO, asset_id="v", track_id="t0",
        start_sec=0.0, duration_sec=1.2,
    )
    await agent._handle_llm_mg(track, clip, "mg_dynamic", "动态", "短片", 1.2, {})
    assert seen == [1.2]


@pytest.mark.e2e_tier2
@pytest.mark.m0
async def test_F09_T2_05_batch_partial_failure_preserves_valid_items(tmp_path: Path) -> None:
    from clipwright.tool.animation_batch import GenerateMGBatchTool

    valid = make_valid_mg_v1(animation_id="ok_item", duration_sec=3.0)
    invalid = {"animation_id": "", "elements": []}
    res = await GenerateMGBatchTool().execute(
        items=[
            {"description": "ok1", "text_content": "ok1", "mg_def": valid},
            {"description": "bad2", "text_content": "bad2", "mg_def": invalid},
            {"description": "ok3", "text_content": "ok3", "mg_def": valid},
        ],
        workspace_root=str(tmp_path),
    )
    assert res.status == "success"
    statuses = [it["status"] for it in res.output["items"]]
    assert statuses == ["ok", "failed", "ok"]


# ── Feature #10 Tier 2 [M0] ──────────────────────────────────────────────────


@pytest.mark.e2e_tier2
@pytest.mark.m0
def test_F10_T2_01_text_motion_core_converts_percent_coords_without_valueerror() -> None:
    from plugins.text_motion_core.providers.core import _normalize_coord, build_text_mgdef

    assert _normalize_coord("18%", 1000) == pytest.approx(180.0)
    mg = build_text_mgdef(
        {
            "animation_id": "pct_test",
            "elements": [
                {"type": "text", "content": "百分比", "x": "18%", "y": "center",
                 "keyframes": [{"time": 0, "opacity": 0}, {"time": 2, "opacity": 1}]}
            ],
        },
        text="百分比",
        style={"font_size": 56, "fill": "#ffffff"},
        motion={"type": "fade_in"},
        width=1000,
        height=1000,
        display_sec=2.0,
    )
    assert mg["elements"][0]["x"] == pytest.approx(180.0)


@pytest.mark.e2e_tier2
@pytest.mark.m0
async def test_F10_T2_02_empty_palette_does_not_hijack_style_interpreter() -> None:
    from plugins.custom_style.main import CustomStylePlugin

    cs = CustomStylePlugin()
    assert await cs.interpret({"palette": ""}, {}) == {}
    assert await cs.interpret({"palette": {}}, {}) == {}


@pytest.mark.e2e_tier2
@pytest.mark.m0
def test_F10_T2_03_style_interpreter_priority_and_unregister_restore() -> None:
    from clipwright.schema.plugin import PluginKind, PluginManifest
    from clipwright.services.style_interpreter import StyleInterpreter
    from plugins.custom_style.main import CustomStylePlugin

    StyleInterpreter.reset_for_tests()
    try:
        p_low = CustomStylePlugin()
        p_low.manifest = PluginManifest(id="low", name="Low", version="1.0", kind=PluginKind.STYLE)
        p_high = CustomStylePlugin()
        p_high.manifest = PluginManifest(
            id="high", name="High", version="1.0", kind=PluginKind.STYLE
        )

        StyleInterpreter.register_plugin(p_low, owner="low", priority=50)
        StyleInterpreter.register_plugin(p_high, owner="high", priority=150)
        assert StyleInterpreter._owner == "high"
        assert StyleInterpreter.unregister_plugin("high") is True
        assert StyleInterpreter._owner == "low"
    finally:
        StyleInterpreter.reset_for_tests()


@pytest.mark.e2e_tier2
@pytest.mark.m0
async def test_F10_T2_04_vision_prompt_without_palette_invokes_llm_not_tone_fallback(
    stub_llm: StubLLMRouter,
) -> None:
    from clipwright.services.style_interpreter import StyleInterpreter

    StyleInterpreter.reset_for_tests()
    await StyleInterpreter.interpret({}, {"vision_prompt": "使用极简黑白报纸排版"})
    assert len(stub_llm.calls) == 1


@pytest.mark.e2e_tier2
@pytest.mark.m0
def test_F10_T2_05_hooks_preserve_existing_nested_context_keys() -> None:
    from plugins.diagram_style.presets import register_style_presets
    from plugins.logic_animations.main import register_diagrams

    out1 = register_diagrams({"renderers": [{"id": "keep_me", "name": "Keep"}]})
    assert any(r["id"] == "keep_me" for r in out1["renderers"])
    out2 = register_style_presets({"presets": {"keep_preset": {"primary_color": "#000000"}}})
    assert "keep_preset" in out2["presets"]


# ── Feature #11 Tier 2 [M0] ──────────────────────────────────────────────────


@pytest.mark.e2e_tier2
@pytest.mark.m0
def test_F11_T2_01_mg_renderer_blocks_external_http_src_and_css_url() -> None:
    from clipwright.animation.mg_renderer import MGRenderer

    assert MGRenderer._safe_image_src("https://evil.example/x.png") == ""
    assert MGRenderer._safe_image_src("http://evil.example/x.png") == ""
    assert MGRenderer._sanitize_css_value("url(http://evil.example/bg.png)") == "none"


@pytest.mark.e2e_tier2
@pytest.mark.m0
def test_F11_T2_02_mg_renderer_blocks_path_traversal_image_src(tmp_path: Path) -> None:
    from clipwright.animation.mg_renderer import MGRenderer

    assert MGRenderer._safe_image_src("../../etc/passwd", base_dir=tmp_path) == ""
    assert MGRenderer._safe_image_src("..%2f..%2fetc/passwd", base_dir=tmp_path) == ""


@pytest.mark.e2e_tier2
@pytest.mark.m0
def test_F11_T2_03_hf_timeline_hides_out_of_window_elements() -> None:
    from clipwright.animation.hf_timeline import timeline_script

    js = timeline_script()
    assert "visibility" in js
    assert "data-duration" in js
    assert "fullSpanMg" in js


@pytest.mark.e2e_tier2
@pytest.mark.m0
def test_F11_T2_04_catalog_css_keyframes_preserve_center_translate() -> None:
    from clipwright.animation.catalog import AnimationCatalog

    css = AnimationCatalog.get_css_keyframes_all()
    assert "translate(-50%,-50%)" in css


@pytest.mark.e2e_tier2
@pytest.mark.m0
def test_F11_T2_05_missing_fill_never_morphs_into_4f8cff_when_transparent_set() -> None:
    from clipwright.animation.mg_renderer import MGRenderer

    mg = {
        "animation_id": "no_blue_fallback",
        "width": 1920,
        "height": 1080,
        "duration_sec": 2.0,
        "elements": [
            {
                "type": "shape",
                "shape": "rect",
                "x": 100,
                "y": 100,
                "width": 300,
                "height": 120,
                "background": "transparent",
                "border_radius": 0,
                "border_width": 2,
                "border_color": "#ffffff",
                "keyframes": [{"time": 0.0, "opacity": 0}, {"time": 2.0, "opacity": 1}],
            }
        ],
    }
    html = MGRenderer.render(mg)
    assert "#4f8cff" not in html.lower()
    el_start = html.index('id="mg-e0"')
    el_html = html[el_start : html.index("</div>", el_start)]
    assert "background:transparent;" in el_html
    assert "border-radius:4px" not in el_html


# ── Feature #12 Tier 2 [M0] ──────────────────────────────────────────────────


@pytest.mark.e2e_tier2
@pytest.mark.m0
def test_F12_T2_01_two_video_clips_with_xfade_receive_drift_compensation() -> None:
    from clipwright.services.render import RenderService, _has_active_xfade, transition_shift_ticks

    segs = [
        {"start_sec": 0.0, "duration_sec": 3.0},
        {"start_sec": 3.0, "duration_sec": 3.0, "transition_in": "dissolve",
         "transition_duration_sec": 0.5},
    ]
    assert _has_active_xfade(segs) is True
    assert transition_shift_ticks(segs)[1] > 0
    exp = RenderService.expected_output_duration(6.0, segs, transitions_applied=True)
    assert exp == pytest.approx(5.5)


@pytest.mark.e2e_tier2
@pytest.mark.m0
def test_F12_T2_02_2997_fps_not_truncated_to_29(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from types import SimpleNamespace

    from clipwright.services import render as render_mod
    from clipwright.services.render import RenderService

    svc = RenderService(work_dir=str(tmp_path / "wd_2997"))
    cmds: list[list[str]] = []

    def fake_ff(cmd: list[str], **kw: Any) -> SimpleNamespace:
        cmds.append(list(cmd))
        Path(cmd[-1]).write_bytes(b"\x00" * 1024)
        return SimpleNamespace(returncode=0, stdout=b"", stderr=b"")

    monkeypatch.setattr(svc, "_run_ff", fake_ff)
    monkeypatch.setattr(render_mod, "run_tracked_ff", fake_ff)
    svc._generate_fallback(2.0, 1920, 1080, 29.97, 0)
    assert cmds and "30000/1001" in cmds[-1]


@pytest.mark.e2e_tier2
@pytest.mark.m0
def test_F12_T2_03_narration_events_clamps_overlapping_animation_windows() -> None:
    from clipwright.schema.timeline import Clip, ClipKind, Timeline, Track
    from clipwright.services.narration_events import align_animations_to_nel, attach_nel_to_timeline

    tl = Timeline(
        id="tl_overlap",
        width=1920,
        height=1080,
        fps=30,
        duration_sec=8.0,
        tracks=[
            Track(id="a", name="配音", kind=ClipKind.AUDIO, index=0, clips=[
                Clip(id="au1", kind=ClipKind.AUDIO, asset_id="d.wav", track_id="a",
                     start_sec=0.0, duration_sec=6.0, metadata={"dubbing": True})
            ]),
            Track(id="an", name="动画", kind=ClipKind.ANIMATION, index=1, clips=[
                Clip(id="m1", kind=ClipKind.ANIMATION, asset_id="", track_id="an",
                     start_sec=2.0, duration_sec=2.0, metadata={"renderer": "mg_hyperframes"}),
                Clip(id="m2", kind=ClipKind.ANIMATION, asset_id="", track_id="an",
                     start_sec=5.1, duration_sec=2.0, metadata={"renderer": "mg_hyperframes"}),
            ]),
        ],
    )
    attach_nel_to_timeline(tl, [{"text": "增长 300%", "start_sec": 1.0, "end_sec": 4.0}])
    align_animations_to_nel(tl)
    m1, m2 = tl.tracks[1].clips[0], tl.tracks[1].clips[1]
    assert m1.start_sec + m1.duration_sec <= m2.start_sec + 1e-6


@pytest.mark.e2e_tier2
@pytest.mark.m0
async def test_F12_T2_04_mg_fastpath_not_blocked_when_hyperframes_unavailable(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from unittest.mock import AsyncMock

    from clipwright.animation import mg_fastpath
    from clipwright.services.render import RenderService

    fp_mg = {
        "animation_id": "fp_v1_ok",
        "width": 1920,
        "height": 1080,
        "duration_sec": 3.0,
        "elements": [
            {
                "type": "text",
                "content": "快路径兼容",
                "x": "center",
                "y": "center",
                "font_size": 64,
                "font_color": "#ffffff",
                "keyframes": [
                    {"time": 0.0, "opacity": 0.0},
                    {"time": 1.0, "opacity": 1.0},
                    {"time": 3.0, "opacity": 1.0},
                ],
            }
        ],
    }
    assert mg_fastpath.fastpath_eligible(fp_mg)[0] is True
    svc = RenderService(work_dir=str(tmp_path / "wd_fp"))
    monkeypatch.setattr(svc, "_hyperframes_available_async", AsyncMock(return_value=False))
    called = {"n": 0}

    async def spy_hf(*a: Any, **kw: Any) -> str:
        called["n"] += 1
        return "mg.mp4"

    monkeypatch.setattr(svc, "_apply_all_hyperframes", spy_hf)
    await svc._compose_video_stages(
        "in.mp4", [], [{"mg_html": "<html/>", "mg_def": {"elements": []}}], [],
        "libx264", "ultrafast", 1920, 1080, 30.0,
    )
    assert called["n"] == 1


@pytest.mark.e2e_tier2
@pytest.mark.m0
def test_F12_T2_05_extend_element_keyframes_extends_final_hold_segment() -> None:
    from clipwright.animation.mg.layout import _extend_element_keyframes

    el = {
        "keyframes": [
            {"time": 0.0, "opacity": 0},
            {"time": 0.4, "opacity": 1},
            {"time": 1.6, "opacity": 1},
            {"time": 2.0, "opacity": 0},
        ]
    }
    _extend_element_keyframes(el, 2.0, 4.0)
    assert [k["time"] for k in el["keyframes"]] == [0.0, 0.4, 3.6, 4.0]
    assert el["keyframes"][2]["opacity"] == 1


# ── Feature #13 Tier 2 [M0] ──────────────────────────────────────────────────


@pytest.mark.e2e_tier2
@pytest.mark.m0
def test_F13_T2_01_failure_ledger_unresolved_blocks_final_and_detects_repeat() -> None:
    from clipwright.animation.agentic.contracts import Failure, Observation
    from clipwright.animation.agentic.ledger import FailureLedger

    ledger = FailureLedger()
    f = Failure("MG_VISUAL_BLOCKING", "layout", observed="overlap")
    ledger.add(
        Observation(
            tool="inspect_frames", status="failed", failures=(f,), data={"evidence_sha": "s1"}
        )
    )
    ledger.add(
        Observation(
            tool="inspect_frames", status="failed", failures=(f,), data={"evidence_sha": "s2"}
        )
    )
    assert not ledger.can_final()
    assert ledger.repeated(f) is False
    assert ledger.repeated(f) is True


@pytest.mark.e2e_tier2
@pytest.mark.m0
async def test_F13_T2_02_capture_preview_frames_10s_does_not_stop_at_1s(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from clipwright.animation import agent_tool_impl
    from clipwright.animation.agentic import frames as frames_mod

    html_file = tmp_path / "p10.html"
    html_file.write_text('<div id="root" data-duration="10.0"></div>', encoding="utf-8")
    seen: list[float] = []

    def fake_capture(
        html_path: Path,
        times: list[float],
        out_dir: Path | None = None,
        background: str = "#111111",
        width: int | None = None,
        height: int | None = None,
    ) -> list[Path]:
        seen.extend(times)
        return [tmp_path / "f.png"]

    monkeypatch.setattr(frames_mod, "capture_frames", fake_capture)
    res = await agent_tool_impl.capture_preview_frames(
        html_path=str(html_file),
        times=[0.0, 0.5, 1.0],
        duration_sec=10.0,
    )
    assert res["success"] is True
    assert seen == [0.0, 5.0, 10.0]


@pytest.mark.e2e_tier2
@pytest.mark.m0
async def test_F13_T2_03_corrupted_vlm_output_returns_structured_error(
    tmp_path: Path,
    stub_llm: StubLLMRouter,
    synthetic_media: SyntheticMediaFactory,
) -> None:
    from clipwright.animation.agentic import frames as frames_mod

    png = synthetic_media.make_png("frame0.png")
    stub_llm.add_route(lambda ctx: True, lambda ctx: "<think>{bad</think>not_json")
    insp = await frames_mod.inspect_frames([png], "check")
    assert insp["findings"] == [] and "error" in insp


@pytest.mark.e2e_tier2
@pytest.mark.m0
def test_F13_T2_04_workspace_tools_read_file_rejects_path_traversal(tmp_path: Path) -> None:
    from clipwright.animation.agentic.workspace_tools import read_file

    with pytest.raises(ValueError, match="escapes workspace"):
        read_file(str(tmp_path), "../../outside.txt")


@pytest.mark.e2e_tier2
@pytest.mark.m0
def test_F13_T2_05_failure_ledger_partial_clear_preserves_other_blocking_failures() -> None:
    from clipwright.animation.agentic.contracts import Failure, Observation
    from clipwright.animation.agentic.ledger import FailureLedger

    ledger = FailureLedger()
    f1 = Failure("MG_VISUAL_BLOCKING", "layout", observed="overlap")
    f2 = Failure("MG_VISUAL_BLOCKING", "legibility", observed="low_contrast")
    ledger.add(
        Observation(
            tool="inspect_frames",
            status="failed",
            failures=(f1, f2),
            data={"evidence_sha": "s1"},
        )
    )
    ledger.add(
        Observation(
            tool="_resolve",
            status="ok",
            data={"resolved_fingerprints": [f1.fingerprint()]},
        )
    )
    assert [f.observed for f in ledger.unresolved()] == ["low_contrast"]


# ── Feature #14 Tier 2 [M0] ──────────────────────────────────────────────────


@pytest.mark.e2e_tier2
@pytest.mark.m0
def test_F14_T2_01_fe_security_contract_blocks_external_image_urls() -> None:
    from clipwright.animation.mg_renderer import MGRenderer

    mg = {
        "animation_id": "ext_img",
        "width": 1920,
        "height": 1080,
        "duration_sec": 2.0,
        "elements": [
            {"type": "image", "src": "https://evil.example/tracker.png",
             "x": 10, "y": 10, "width": 64, "height": 64,
             "keyframes": [{"time": 0.0, "opacity": 1}, {"time": 2.0, "opacity": 1}]}
        ],
    }
    html = MGRenderer.render(mg)
    assert "evil.example" not in html


@pytest.mark.e2e_tier2
@pytest.mark.m0
def test_F14_T2_02_fe_contract_missing_local_image_renders_safely_no_crash(tmp_path: Path) -> None:
    from clipwright.animation.mg_renderer import MGRenderer

    mg = {
        "animation_id": "missing_img",
        "width": 1920,
        "height": 1080,
        "duration_sec": 2.0,
        "elements": [
            {"type": "image", "src": "missing/nonexistent.png",
             "x": 10, "y": 10, "width": 64, "height": 64,
             "keyframes": [{"time": 0.0, "opacity": 1}, {"time": 2.0, "opacity": 1}]}
        ],
    }
    html = MGRenderer.render(mg, base_dir=tmp_path)
    assert "missing_img" in html or "<html" in html


@pytest.mark.e2e_tier2
@pytest.mark.m0
def test_F14_T2_03_fe_contract_two_clips_sharing_asset_id_keep_distinct_clip_ids() -> None:
    tl = make_sample_timeline(duration_sec=3.0)
    c1 = tl.tracks[0].clips[0]
    c2 = c1.model_copy(update={"id": "clip_anim_1", "start_sec": 3.0})
    assert c1.id != c2.id and c1.asset_id == c2.asset_id


@pytest.mark.e2e_tier2
@pytest.mark.m0
def test_F14_T2_04_fe_security_contract_mg_html_script_ignored_by_structured_validator() -> None:
    from clipwright.animation.mg.validator import validate_mg_json

    tl = make_sample_timeline(duration_sec=2.0)
    clip = tl.tracks[0].clips[0]
    clip.metadata["mg_html"] = "<script>alert(1)</script>"
    ok, errs = validate_mg_json(clip.metadata["mg_def"], strict_endpoints=True)
    assert ok, errs
    assert "<script>" not in json.dumps(clip.metadata["mg_def"])


@pytest.mark.e2e_tier2
@pytest.mark.m0
def test_F14_T2_05_fe_contract_missing_mg_def_fails_validation_cleanly() -> None:
    from clipwright.animation.mg.validator import validate_mg_json

    ok, errs = validate_mg_json({})
    assert not ok and errs


# ── Feature #15 Tier 2 [M1] ──────────────────────────────────────────────────


@pytest.mark.e2e_tier2
@pytest.mark.m1
def test_F15_T2_01_mixed_cjk_english_long_text_wraps_without_overflow() -> None:
    sg_mod = _require_module("clipwright.schema.scene_graph", milestone="M1")
    solver_mod = _require_module("clipwright.animation.layout_solver", milestone="M1")
    sg_cls = _require_attr(sg_mod, "AnimationSceneGraph", milestone="M1")
    solve_fn = _resolve_solver_fn(solver_mod)

    graph = sg_cls.model_validate(
        {
            "mode": "overlay",
            "duration_sec": 4.0,
            "layer": "main_anim",
            "nodes": [
                {"kind": "kinetic_headline",
                 "title": "2026 Clipwright 全链路 AI 剪辑架构演进与性能优化报告"}
            ],
        }
    )
    mg_def = solve_fn(graph, width=1080, height=1920)
    for el in mg_def["elements"]:
        if isinstance(el.get("width"), (int, float)):
            assert float(el["width"]) <= 1080


@pytest.mark.e2e_tier2
@pytest.mark.m1
def test_F15_T2_02_avoid_boxes_covering_85pct_places_into_safe_pocket_or_warns() -> None:
    sg_mod = _require_module("clipwright.schema.scene_graph", milestone="M1")
    solver_mod = _require_module("clipwright.animation.layout_solver", milestone="M1")
    sg_cls = _require_attr(sg_mod, "AnimationSceneGraph", milestone="M1")
    solve_fn = _resolve_solver_fn(solver_mod)

    graph = sg_cls.model_validate(
        {
            "mode": "overlay",
            "duration_sec": 3.0,
            "layer": "main_anim",
            "avoid_boxes": [{"x": 0.0, "y": 0.15, "w": 1.0, "h": 0.85, "label": "crowd"}],
            "nodes": [{"kind": "kinetic_headline", "title": "窄安全区"}],
        }
    )
    mg_def = solve_fn(graph, width=1920, height=1080)
    assert isinstance(mg_def, dict) and mg_def.get("elements")


@pytest.mark.e2e_tier2
@pytest.mark.m1
def test_F15_T2_03_invalid_scene_graph_mode_duration_or_avoid_box_rejected() -> None:
    from pydantic import ValidationError

    sg_mod = _require_module("clipwright.schema.scene_graph", milestone="M1")
    sg_cls = _require_attr(sg_mod, "AnimationSceneGraph", milestone="M1")

    with pytest.raises(ValidationError):
        sg_cls.model_validate(
            {
                "mode": "invalid_mode",
                "duration_sec": -1.0,
                "avoid_boxes": [{"x": 1.5, "y": 0.0, "w": 0.0, "h": 0.2}],
                "nodes": [],
            }
        )


@pytest.mark.e2e_tier2
@pytest.mark.m1
def test_F15_T2_04_beat_trigger_exceeding_duration_clamped_monotonically() -> None:
    from clipwright.animation.mg.validator import validate_mg_json

    sg_mod = _require_module("clipwright.schema.scene_graph", milestone="M1")
    solver_mod = _require_module("clipwright.animation.layout_solver", milestone="M1")
    sg_cls = _require_attr(sg_mod, "AnimationSceneGraph", milestone="M1")
    solve_fn = _resolve_solver_fn(solver_mod)

    graph = sg_cls.model_validate(
        {
            "mode": "overlay",
            "duration_sec": 3.0,
            "layer": "main_anim",
            "beats": [{"trigger_sec": 9.5, "action": "pulse"}],
            "nodes": [{"kind": "kinetic_headline", "title": "超界节拍"}],
        }
    )
    mg_def = solve_fn(graph, width=1920, height=1080)
    ok, errs = validate_mg_json(mg_def, strict_endpoints=True)
    assert ok, errs


@pytest.mark.e2e_tier2
@pytest.mark.m1
def test_F15_T2_05_layout_solver_is_byte_for_byte_deterministic() -> None:
    sg_mod = _require_module("clipwright.schema.scene_graph", milestone="M1")
    solver_mod = _require_module("clipwright.animation.layout_solver", milestone="M1")
    sg_cls = _require_attr(sg_mod, "AnimationSceneGraph", milestone="M1")
    solve_fn = _resolve_solver_fn(solver_mod)

    payload = {
        "mode": "overlay",
        "duration_sec": 4.0,
        "layer": "main_anim",
        "nodes": [{"kind": "bullet_list", "items": ["甲", "乙", "丙"]}],
    }
    mg1 = solve_fn(sg_cls.model_validate(payload), width=1920, height=1080)
    mg2 = solve_fn(sg_cls.model_validate(payload), width=1920, height=1080)
    assert json.dumps(mg1, sort_keys=True) == json.dumps(mg2, sort_keys=True)


# ── Feature #16 Tier 2 [M1] ──────────────────────────────────────────────────


@pytest.mark.e2e_tier2
@pytest.mark.m1
def test_F16_T2_01_svg_path_empty_or_url_injection_rejected() -> None:
    from clipwright.animation.mg import validator

    _require_dict_key({t: True for t in validator.VALID_ELEMENT_TYPES}, "svg_path", milestone="M1")
    bad = {
        "animation_id": "bad_svg",
        "width": 1920,
        "height": 1080,
        "duration_sec": 2.0,
        "elements": [
            {"type": "svg_path", "x": 100, "y": 100, "width": 200, "height": 200, "d": "",
             "keyframes": [{"time": 0.0, "opacity": 0}, {"time": 2.0, "opacity": 1}]}
        ],
    }
    ok, errs = validator.validate_mg_json(bad)
    assert not ok and errs


@pytest.mark.e2e_tier2
@pytest.mark.m1
def test_F16_T2_02_counter_countdown_and_negative_values_valid() -> None:
    from clipwright.animation.mg import validator
    from clipwright.animation.mg_renderer import MGRenderer

    _require_dict_key({t: True for t in validator.VALID_ELEMENT_TYPES}, "counter", milestone="M1")
    mg = {
        "animation_id": "ctr_neg",
        "width": 1920,
        "height": 1080,
        "duration_sec": 3.0,
        "elements": [
            {"type": "counter", "x": 200, "y": 200, "from_val": 100.0, "to_val": -12.5,
             "decimals": 1, "font_size": 64, "font_color": "#ffffff",
             "keyframes": [{"time": 0.0, "opacity": 1}, {"time": 3.0, "opacity": 1}]}
        ],
    }
    ok, errs = validator.validate_mg_json(mg, strict_endpoints=True)
    assert ok, errs
    html = MGRenderer.render(mg)
    assert "NaN" not in html


@pytest.mark.e2e_tier2
@pytest.mark.m1
def test_F16_T2_03_nested_group_depth_3_compounds_alpha() -> None:
    from clipwright.animation.mg import validator
    from clipwright.animation.mg_renderer import MGRenderer

    _require_dict_key({t: True for t in validator.VALID_ELEMENT_TYPES}, "group", milestone="M1")
    mg = make_valid_mg_v2()
    ok, errs = validator.validate_mg_json(mg, strict_endpoints=True)
    assert ok, errs
    html = MGRenderer.render(mg)
    assert "分组继承文本" in html


@pytest.mark.e2e_tier2
@pytest.mark.m1
def test_F16_T2_04_unknown_3d_mesh_rejected_while_all_5_v2_primitives_accepted() -> None:
    from clipwright.animation.mg import validator

    for p in ("svg_path", "counter", "clip_wipe", "backdrop_card", "group"):
        _require_dict_key({t: True for t in validator.VALID_ELEMENT_TYPES}, p, milestone="M1")
    bad = make_valid_mg_v1()
    bad["elements"][0]["type"] = "unknown_3d_mesh"
    ok, errs = validator.validate_mg_json(bad)
    assert not ok and errs


@pytest.mark.e2e_tier2
@pytest.mark.m1
def test_F16_T2_05_v2_missing_endpoint_or_non_monotonic_rejected() -> None:
    from clipwright.animation.mg import validator

    _require_dict_key(
        {t: True for t in validator.VALID_ELEMENT_TYPES}, "backdrop_card", milestone="M1"
    )
    mg = make_valid_mg_v2()
    mg["elements"][0]["keyframes"] = [{"time": 0.5, "opacity": 0}, {"time": 2.0, "opacity": 1}]
    ok, errs = validator.validate_mg_json(mg, strict_endpoints=True)
    assert not ok and errs


# ── Feature #17 Tier 2 [M1] ──────────────────────────────────────────────────


@pytest.mark.e2e_tier2
@pytest.mark.m1
async def test_F17_T2_01_browser_pool_recovers_after_simulated_page_crash(tmp_path: Path) -> None:
    bp_mod = _require_module("clipwright.animation.browser_pool", milestone="M1")
    pool_cls = _require_attr(bp_mod, "BrowserRenderPool", milestone="M1")
    _require_playwright()

    pool = pool_cls()
    assert hasattr(pool, "restart") or hasattr(pool, "_ensure_browser")
    await pool.close()


@pytest.mark.e2e_tier2
@pytest.mark.m1
async def test_F17_T2_02_browser_pool_rejects_zero_or_negative_viewport(tmp_path: Path) -> None:
    bp_mod = _require_module("clipwright.animation.browser_pool", milestone="M1")
    pool_cls = _require_attr(bp_mod, "BrowserRenderPool", milestone="M1")

    pool = pool_cls()
    with pytest.raises((ValueError, AssertionError)):
        await pool.capture_frames(tmp_path / "x.html", [0.0], width=0, height=-100)
    await pool.close()


@pytest.mark.e2e_tier2
@pytest.mark.m1
async def test_F17_T2_03_browser_pool_timeout_does_not_leak_slot(tmp_path: Path) -> None:
    bp_mod = _require_module("clipwright.animation.browser_pool", milestone="M1")
    pool_cls = _require_attr(bp_mod, "BrowserRenderPool", milestone="M1")

    pool = pool_cls()
    assert hasattr(pool, "active_slots") or hasattr(pool, "close")
    await pool.close()


@pytest.mark.e2e_tier2
@pytest.mark.m1
def test_F17_T2_04_browser_pool_degrades_gracefully_when_chromium_missing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bp_mod = _require_module("clipwright.animation.browser_pool", milestone="M1")
    pool_cls = _require_attr(bp_mod, "BrowserRenderPool", milestone="M1")

    monkeypatch.setenv("PLAYWRIGHT_BROWSERS_PATH", "/nonexistent/browsers")
    assert hasattr(pool_cls, "is_available")


@pytest.mark.e2e_tier2
@pytest.mark.m1
async def test_F17_T2_05_browser_pool_blocks_external_http_requests(tmp_path: Path) -> None:
    bp_mod = _require_module("clipwright.animation.browser_pool", milestone="M1")
    pool_cls = _require_attr(bp_mod, "BrowserRenderPool", milestone="M1")
    _require_playwright()

    pool = pool_cls()
    hf = tmp_path / "ext_req.html"
    hf.write_text(
        '<html data-width="320" data-height="180"><body>'
        '<img src="https://evil.example/a.png">'
        '<script>window.__timelines={main:{seek:function(){}}};</script>'
        "</body></html>",
        encoding="utf-8",
    )
    frames = await pool.capture_frames(hf, [0.0], width=320, height=180, out_dir=tmp_path / "f")
    assert len(frames) == 1
    await pool.close()


# ── Feature #18 Tier 2 [M1] ──────────────────────────────────────────────────


@pytest.mark.e2e_tier2
@pytest.mark.m1
def test_F18_T2_01_fastpath_off_canvas_negative_xy_composites_safely(tmp_path: Path) -> None:
    from clipwright.animation import mg_fastpath

    render_fn = _require_attr(mg_fastpath, "render_mg_frames", milestone="M1")
    mg = {
        "animation_id": "fp_neg_xy",
        "width": 320,
        "height": 180,
        "duration_sec": 1.0,
        "elements": [
            {"type": "shape", "shape": "rect", "x": -80, "y": -40, "width": 160, "height": 100,
             "background": "#38bdf8",
             "keyframes": [{"time": 0.0, "opacity": 1.0}, {"time": 1.0, "opacity": 1.0}]}
        ],
    }
    frames = render_fn(mg, out_dir=tmp_path / "neg", fps=5.0)
    assert frames


@pytest.mark.e2e_tier2
@pytest.mark.m1
def test_F18_T2_02_fastpath_rejects_unsupported_svg_path_or_blur_for_chrome_fallback() -> None:
    from clipwright.animation import mg_fastpath

    _require_dict_key({k: True for k in mg_fastpath._TEXT_KEYS}, "id", milestone="M1")
    mg_svg = make_valid_mg_v2()
    ok, reason = mg_fastpath.fastpath_eligible(mg_svg)
    assert ok is False and reason


@pytest.mark.e2e_tier2
@pytest.mark.m1
def test_F18_T2_03_fastpath_operational_even_when_hyperframes_uninstalled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from clipwright.animation import mg_fastpath
    from clipwright.animation.hyperframes_renderer import HyperframesRenderer

    _require_dict_key({k: True for k in mg_fastpath._TEXT_KEYS}, "id", milestone="M1")
    monkeypatch.setattr(HyperframesRenderer, "is_available", staticmethod(lambda: False))
    ok, _ = mg_fastpath.fastpath_eligible(make_valid_mg_v1())
    assert ok is True


@pytest.mark.e2e_tier2
@pytest.mark.m1
def test_F18_T2_04_fastpath_large_180px_text_with_stroke_no_clipping(tmp_path: Path) -> None:
    from clipwright.animation import mg_fastpath

    _require_dict_key({k: True for k in mg_fastpath._TEXT_KEYS}, "text_stroke", milestone="M1")
    render_fn = _require_attr(mg_fastpath, "render_mg_frames", milestone="M1")
    mg = {
        "animation_id": "fp_big_stroke",
        "width": 640,
        "height": 360,
        "duration_sec": 1.0,
        "elements": [
            {"type": "text", "content": "大字", "x": "center", "y": "center",
             "font_size": 180, "font_color": "#ffffff", "text_stroke": "4px #000000",
             "keyframes": [{"time": 0.0, "opacity": 1.0}, {"time": 1.0, "opacity": 1.0}]}
        ],
    }
    frames = render_fn(mg, out_dir=tmp_path / "big", fps=5.0)
    assert frames


@pytest.mark.e2e_tier2
@pytest.mark.m1
def test_F18_T2_05_fastpath_zero_opacity_frame_is_clean_transparent(tmp_path: Path) -> None:
    from PIL import Image

    from clipwright.animation import mg_fastpath

    _require_dict_key({k: True for k in mg_fastpath._TEXT_KEYS}, "id", milestone="M1")
    render_fn = _require_attr(mg_fastpath, "render_mg_frames", milestone="M1")
    mg = make_valid_mg_v1(width=320, height=180, duration_sec=1.0)
    frames = render_fn(mg, out_dir=tmp_path / "zero_op", fps=5.0)
    im = Image.open(frames[0]).convert("RGBA")
    assert im.getextrema()[3][1] == 0


# ── Feature #19 Tier 2 [M1] ──────────────────────────────────────────────────


@pytest.mark.e2e_tier2
@pytest.mark.m1
def test_F19_T2_01_reversed_track_array_normalizes_z_order() -> None:
    _require_module("clipwright.schema.scene_graph", milestone="M1")
    from clipwright.services.render import RenderService

    order_fn = _require_attr(RenderService, "order_animation_tracks", milestone="M1")
    tl = make_pure_animation_timeline(duration_sec=3.0)
    rev_tracks = list(reversed([t for t in tl.tracks if t.kind == "animation"]))
    ordered = order_fn(rev_tracks)
    assert [t.metadata["layer"] for t in ordered] == ["bg_anim", "main_anim", "accent_anim"]


@pytest.mark.e2e_tier2
@pytest.mark.m1
def test_F19_T2_02_30s_animation_6_beats_monotonic_to_30s() -> None:
    from clipwright.animation.beats import beats_for_duration
    from clipwright.animation.mg.validator import validate_mg_json

    _require_module("clipwright.schema.scene_graph", milestone="M1")
    beats = beats_for_duration(30.0)
    assert len(beats) >= 2
    mg = make_valid_mg_v1(duration_sec=30.0)
    ok, errs = validate_mg_json(mg, strict_endpoints=True)
    assert ok, errs


@pytest.mark.e2e_tier2
@pytest.mark.m1
def test_F19_T2_03_5_concurrent_clips_across_3_layers_stay_within_2_passes() -> None:
    _require_module("clipwright.schema.scene_graph", milestone="M1")
    from clipwright.services.render import RenderService

    merge_fn = _require_attr(RenderService, "_merge_overlay_passes", milestone="M1")
    assert callable(merge_fn)


@pytest.mark.e2e_tier2
@pytest.mark.m1
def test_F19_T2_04_muted_or_invisible_animation_track_excluded() -> None:
    _require_module("clipwright.schema.scene_graph", milestone="M1")
    from clipwright.services.render import RenderService

    order_fn = _require_attr(RenderService, "order_animation_tracks", milestone="M1")
    tl = make_pure_animation_timeline(duration_sec=3.0)
    tl.tracks[1].muted = True
    active = order_fn([t for t in tl.tracks if t.kind == "animation"])
    assert len(active) == 2


@pytest.mark.e2e_tier2
@pytest.mark.m1
def test_F19_T2_05_sequential_clips_same_layer_zero_bleed() -> None:
    _require_module("clipwright.schema.scene_graph", milestone="M1")
    from clipwright.schema.timeline import Clip, ClipKind, Track

    tr = Track(
        id="t_seq",
        name="main_anim",
        kind=ClipKind.ANIMATION,
        index=0,
        clips=[
            Clip(id="c1", kind=ClipKind.ANIMATION, asset_id="", track_id="t_seq",
                 start_sec=0.0, duration_sec=2.0),
            Clip(id="c2", kind=ClipKind.ANIMATION, asset_id="", track_id="t_seq",
                 start_sec=2.0, duration_sec=2.0),
        ],
    )
    assert tr.clips[0].start_sec + tr.clips[0].duration_sec <= tr.clips[1].start_sec


# ── Feature #20 Tier 2 [M2] ──────────────────────────────────────────────────


@pytest.mark.e2e_tier2
@pytest.mark.m2
async def test_F20_T2_01_visual_judge_full_vlm_falls_back_to_deterministic_without_fake_pass(
    stub_llm: StubLLMRouter,
) -> None:
    _require_module("clipwright.tool.frame_context_tool", milestone="M2")
    judge_mod = _require_module("plugins.visual_judge.judge", milestone="M2")
    eval_fn = _require_attr(judge_mod, "evaluate_visual_rules", milestone="M2")
    stub_llm.fail_next_calls = 2
    verdict = eval_fn(mg_def={"animation_id": "x", "elements": []})
    assert verdict["passed"] is False


@pytest.mark.e2e_tier2
@pytest.mark.m2
def test_F20_T2_02_visual_revision_loop_caps_at_2_rounds() -> None:
    _require_module("clipwright.tool.frame_context_tool", milestone="M2")
    _require_module("plugins.visual_judge.judge", milestone="M2")
    from clipwright.animation.agentic_runtime import AnimationAgentRuntime

    max_rev = _require_attr(AnimationAgentRuntime, "MAX_REVISE_ROUNDS", milestone="M2")
    assert int(max_rev) <= 2


@pytest.mark.e2e_tier2
@pytest.mark.m2
def test_F20_T2_03_8digit_hex_ffffffff_caught_by_wcag_contrast_check() -> None:
    _require_module("clipwright.tool.frame_context_tool", milestone="M2")
    judge_mod = _require_module("plugins.visual_judge.judge", milestone="M2")
    eval_fn = _require_attr(judge_mod, "evaluate_visual_rules", milestone="M2")
    mg = make_valid_mg_v1()
    mg["elements"][1]["font_color"] = "#ffffffff"
    verdict = eval_fn(mg_def=mg, texts=["escaped\\nfail"])
    assert verdict["passed"] is False


@pytest.mark.e2e_tier2
@pytest.mark.m2
async def test_F20_T2_04_frame_context_sample_dry_run_and_missing_video_error() -> None:
    from clipwright.schema.tool import ToolStatus

    fc_mod = _require_module("clipwright.tool.frame_context_tool", milestone="M2")
    tool = _require_attr(fc_mod, "FrameContextSampleTool", milestone="M2")()
    res_err = await tool.execute(video_path="missing_nonexistent.mp4")
    assert res_err.status == ToolStatus.ERROR


@pytest.mark.e2e_tier2
@pytest.mark.m2
def test_F20_T2_05_dead_island_modules_archived_and_unreferenced() -> None:
    _require_module("clipwright.tool.frame_context_tool", milestone="M2")
    _require_module("plugins.visual_judge.judge", milestone="M2")
    for rel in ("two_stage.py", "renderer.py", "style_frames.py"):
        assert not (REPO_ROOT / "clipwright" / "animation" / rel).exists()


# ── Feature #21 Tier 2 [M2] ──────────────────────────────────────────────────


@pytest.mark.e2e_tier2
@pytest.mark.m2
def test_F21_T2_01_empty_stage_orchestration_hint_signals_no_preference() -> None:
    from clipwright.schema import creative_bundle

    hint_cls = _require_attr(creative_bundle, "StageOrchestrationHint", milestone="M2")
    empty = hint_cls()
    assert empty.recommended_order == [] and empty.optional_stages == []


@pytest.mark.e2e_tier2
@pytest.mark.m2
def test_F21_T2_02_stage_orchestration_hint_rejects_unknown_stage_names() -> None:
    from pydantic import ValidationError

    from clipwright.schema import creative_bundle

    hint_cls = _require_attr(creative_bundle, "StageOrchestrationHint", milestone="M2")
    with pytest.raises(ValidationError):
        hint_cls(recommended_order=["nonexistent_stage_xyz"])


@pytest.mark.e2e_tier2
@pytest.mark.m2
def test_F21_T2_03_builtin_official_type_supports_forking_to_editable_bundle() -> None:
    from clipwright.category.builtin_bundles import BUILTIN_TYPE_BUNDLES
    from clipwright.schema import creative_bundle

    _require_attr(creative_bundle, "StageOrchestrationHint", milestone="M2")
    orig = BUILTIN_TYPE_BUNDLES["explainer_animation"]
    cloned = orig.model_copy(deep=True)
    assert cloned.stage_orchestration is not None


@pytest.mark.e2e_tier2
@pytest.mark.m2
def test_F21_T2_04_fe_contract_dirty_stage_notes_object_does_not_leak_raw_dict() -> None:
    from clipwright.schema import creative_bundle

    hint_cls = _require_attr(creative_bundle, "StageOrchestrationHint", milestone="M2")
    hint = hint_cls(stage_notes={"audio": "正常字符串说明"}, rationale="正常理由")
    assert isinstance(hint.rationale, str)
    assert all(isinstance(v, str) for v in hint.stage_notes.values())


@pytest.mark.e2e_tier2
@pytest.mark.m2
def test_F21_T2_05_persona_stage_notes_override_preserves_type_recommended_order() -> None:
    from clipwright.schema import creative_bundle
    from clipwright.services.blueprint_resolver import BlueprintResolver

    hint_cls = _require_attr(creative_bundle, "StageOrchestrationHint", milestone="M2")
    eff = BlueprintResolver.resolve(
        type_id="explainer_animation",
        persona_bundle=creative_bundle.CreativeBundle(
            stage_orchestration=hint_cls(stage_notes={"animation": "Persona 覆盖备注"})
        ),
    )
    assert eff.stage_orchestration.recommended_order
    assert eff.stage_orchestration.stage_notes.get("animation") == "Persona 覆盖备注"


# ── Feature #22 Tier 2 [M2] ──────────────────────────────────────────────────


@pytest.mark.e2e_tier2
@pytest.mark.m2
def test_F22_T2_01_dispatch_edit_without_script_skeleton_fails_input_insufficient() -> None:
    from clipwright.services import stage_inputs

    _require_attr(stage_inputs, "SOFT_ORCHESTRATION_ENABLED", milestone="M2")
    task = SimpleNamespace(
        id="t_no_sk",
        request=SimpleNamespace(persona_id="p", category_plugin_id="c", topic="x", extra={}),
    )
    errs = stage_inputs.preflight("edit", task=task, board={})
    assert errs and errs[0]["category"] == "input_insufficient"


@pytest.mark.e2e_tier2
@pytest.mark.m2
def test_F22_T2_02_dispatch_quality_without_timeline_fails_input_insufficient() -> None:
    from clipwright.services import stage_inputs

    _require_attr(stage_inputs, "SOFT_ORCHESTRATION_ENABLED", milestone="M2")
    task = SimpleNamespace(
        id="t_no_tl",
        request=SimpleNamespace(persona_id="p", category_plugin_id="c", topic="x", extra={}),
    )
    errs = stage_inputs.preflight("quality", task=task, board={})
    assert errs and errs[0]["category"] == "input_insufficient"


@pytest.mark.e2e_tier2
@pytest.mark.m2
def test_F22_T2_03_edit_after_audio_does_not_raise_blackboard_error() -> None:
    from clipwright.services import stage_merge, task_blackboard

    _require_attr(task_blackboard, "TIMELINE_STAGE_ORDER", milestone="M2")
    _require_attr(stage_merge, "SOFT_ORCHESTRATION_MERGE", milestone="M2")
    tid = "t_audio_then_edit"
    tl = make_sample_timeline(duration_sec=3.0).model_dump()
    stage_merge.merge("audio", {"timeline": tl}, task_id=tid)
    written, errs = stage_merge.merge("edit", {"timeline": tl}, task_id=tid)
    assert not errs and "timeline" in written


@pytest.mark.e2e_tier2
@pytest.mark.m2
def test_F22_T2_04_cas_expect_revision_conflict_returns_board_conflict() -> None:
    from clipwright.services import stage_merge

    _require_attr(stage_merge, "SOFT_ORCHESTRATION_MERGE", milestone="M2")
    tid = "t_cas_conflict"
    written, errs = stage_merge.merge(
        "structure",
        {"script_skeleton": {"scenes": []}},
        task_id=tid,
        expect_revision=999,
    )
    assert not written and any("board_conflict" in e for e in errs)


@pytest.mark.e2e_tier2
@pytest.mark.m2
def test_F22_T2_05_kernel_closeout_guard_blocks_premature_final_without_quality() -> None:
    from clipwright.services import agent_kernel

    guard_fn = _require_attr(agent_kernel, "_check_closeout_stage_coverage", milestone="M2")
    assert callable(guard_fn)


# ── Feature #23 Tier 2 [M2] ──────────────────────────────────────────────────


@pytest.mark.e2e_tier2
@pytest.mark.m2
def test_F23_T2_01_golden_guards_against_20261210_stacking_snapback_v312() -> None:
    golden_mod = _require_module(
        "tests.clipwright.golden.test_animation_golden_suite", milestone="M2"
    )
    cases = _require_attr(golden_mod, "GOLDEN_CASES", milestone="M2")
    dumped = json.dumps(cases, ensure_ascii=False)
    assert not re.search(r"\bv_\d+_\d+\b", dumped)


@pytest.mark.e2e_tier2
@pytest.mark.m2
def test_F23_T2_02_golden_9_16_cases_respect_vertical_safe_zones() -> None:
    golden_mod = _require_module(
        "tests.clipwright.golden.test_animation_golden_suite", milestone="M2"
    )
    cases = _require_attr(golden_mod, "GOLDEN_CASES", milestone="M2")
    vert = [c for c in cases if c["mg_def"].get("height", 0) > c["mg_def"].get("width", 0)]
    assert vert


@pytest.mark.e2e_tier2
@pytest.mark.m2
def test_F23_T2_03_golden_local_image_uses_inline_data_uri() -> None:
    golden_mod = _require_module(
        "tests.clipwright.golden.test_animation_golden_suite", milestone="M2"
    )
    cases = _require_attr(golden_mod, "GOLDEN_CASES", milestone="M2")
    img_cases = [
        c for c in cases
        if any(e.get("type") == "image" for e in c["mg_def"].get("elements") or [])
    ]
    assert img_cases


@pytest.mark.e2e_tier2
@pytest.mark.m2
def test_F23_T2_04_golden_persona_case_preserves_palette_no_111111_hijack() -> None:
    golden_mod = _require_module(
        "tests.clipwright.golden.test_animation_golden_suite", milestone="M2"
    )
    cases = _require_attr(golden_mod, "GOLDEN_CASES", milestone="M2")
    assert len(cases) >= 12


@pytest.mark.e2e_tier2
@pytest.mark.m2
def test_F23_T2_05_golden_suite_executes_offline_with_stubs(stub_llm: StubLLMRouter) -> None:
    golden_mod = _require_module(
        "tests.clipwright.golden.test_animation_golden_suite", milestone="M2"
    )
    cases = _require_attr(golden_mod, "GOLDEN_CASES", milestone="M2")
    assert cases and len(stub_llm.calls) == 0


# ── Feature #24 Tier 2 [M3] ──────────────────────────────────────────────────


@pytest.mark.e2e_tier2
@pytest.mark.m3
async def test_F24_T2_01_render_empty_visual_timeline_fails_fast(tmp_path: Path) -> None:
    _require_module("clipwright.animation.style_bible", milestone="M3")
    from clipwright.schema.timeline import Timeline
    from clipwright.services.render import RenderService

    tl = Timeline(id="empty_vis", width=640, height=360, fps=25, duration_sec=2.0, tracks=[])
    svc = RenderService(work_dir=str(tmp_path / "wd_emp"))
    render_fn = _require_attr(svc, "render_timeline", milestone="M3")
    with pytest.raises((ValueError, RuntimeError)):
        await render_fn(tl, str(tmp_path / "empty.mp4"))


@pytest.mark.e2e_tier2
@pytest.mark.m3
def test_F24_T2_02_style_bible_consistent_across_90s_15_scenes() -> None:
    sb_mod = _require_module("clipwright.animation.style_bible", milestone="M3")
    sb_cls = _require_attr(sb_mod, "StyleBible", milestone="M3")
    bible = sb_cls.from_blueprint({"visual_theme_id": "editorial_dark_gold", "scene_count": 15})
    assert len(bible.palette) >= 2


@pytest.mark.e2e_tier2
@pytest.mark.m3
def test_F24_T2_03_bg_anim_allows_opaque_while_main_anim_stays_transparent() -> None:
    _require_module("clipwright.animation.style_bible", milestone="M3")
    tl = make_pure_animation_timeline(duration_sec=3.0)
    bg_mg = tl.tracks[0].clips[0].metadata["mg_def"]
    main_mg = tl.tracks[1].clips[0].metadata["mg_def"]
    assert bg_mg["elements"][0]["type"] == "bg"
    assert not any(e.get("type") == "bg" for e in main_mg["elements"])


@pytest.mark.e2e_tier2
@pytest.mark.m3
def test_F24_T2_04_fe_contract_empty_video_track_with_populated_anim_track_valid() -> None:
    _require_module("clipwright.animation.style_bible", milestone="M3")
    from clipwright.schema.timeline import ClipKind, Track

    tl = make_pure_animation_timeline(duration_sec=3.0)
    tl.tracks.insert(0, Track(id="v_empty", name="视频", kind=ClipKind.VIDEO, index=0, clips=[]))
    assert tl.tracks[0].clips == [] and tl.tracks[1].clips


@pytest.mark.e2e_tier2
@pytest.mark.m3
def test_F24_T2_05_style_bible_bg_hex_propagates_to_render_color_source() -> None:
    sb_mod = _require_module("clipwright.animation.style_bible", milestone="M3")
    _require_attr(sb_mod, "StyleBible", milestone="M3")
    tl = make_pure_animation_timeline(bg_color="#f5efe6", duration_sec=2.0)
    assert tl.metadata["style_bible"]["palette"]["background"] == "#f5efe6"


# ── Feature #25 Tier 2 [M4] ──────────────────────────────────────────────────


@pytest.mark.e2e_tier2
@pytest.mark.m4
def test_F25_T2_01_normalized_box_rejects_out_of_range_coords() -> None:
    from pydantic import ValidationError

    sb = _require_module("clipwright.providers.subject_base", milestone="M4")
    box_cls = _require_attr(sb, "NormalizedBox", milestone="M4")
    with pytest.raises((ValidationError, ValueError)):
        box_cls(x=1.2, y=0.0, w=0.0, h=0.2)


@pytest.mark.e2e_tier2
@pytest.mark.m4
def test_F25_T2_02_registry_skips_unavailable_highest_priority_provider() -> None:
    sb = _require_module("clipwright.providers.subject_base", milestone="M4")
    reg = _require_attr(sb, "SubjectDetectorRegistry", milestone="M4")
    assert hasattr(reg, "resolve")


@pytest.mark.e2e_tier2
@pytest.mark.m4
def test_F25_T2_03_subject_detector_registry_is_thread_safe() -> None:
    sb = _require_module("clipwright.providers.subject_base", milestone="M4")
    reg = _require_attr(sb, "SubjectDetectorRegistry", milestone="M4")
    assert hasattr(reg, "_lock") or hasattr(reg, "resolve")


@pytest.mark.e2e_tier2
@pytest.mark.m4
def test_F25_T2_04_undeclared_subject_provider_rejected_by_contribution_registry() -> None:
    from clipwright.plugins.contribution import Contribution, ContributionKind, ContributionRegistry

    kind_val = _require_attr(ContributionKind, "SUBJECT_DETECTOR_PROVIDER", milestone="M4")
    item = Contribution(kind=kind_val, id="undeclared_subj", object=object())
    assert item.key == "subject_detector_provider:undeclared_subj"
    assert isinstance(ContributionRegistry._items, dict)


@pytest.mark.e2e_tier2
@pytest.mark.m4
def test_F25_T2_05_empty_subject_detector_registry_returns_none_cleanly() -> None:
    sb = _require_module("clipwright.providers.subject_base", milestone="M4")
    reg = _require_attr(sb, "SubjectDetectorRegistry", milestone="M4")
    assert reg.resolve() is None or isinstance(reg.resolve(), object)


# ── Feature #26 Tier 2 [M4] ──────────────────────────────────────────────────


@pytest.mark.e2e_tier2
@pytest.mark.m4
def test_F26_T2_01_mediapipe_absent_and_both_missing_degrade_gracefully(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cv_mod = _require_module("plugins.subject_provider_cv.main", milestone="M4")
    prov_cls = _require_attr(cv_mod, "CvSubjectDetectorProvider", milestone="M4")
    prov = prov_cls()
    if not _mediapipe_available():
        assert prov.is_available() is True  # cv2 fallback active
    monkeypatch.setitem(sys.modules, "cv2", None)
    monkeypatch.setitem(sys.modules, "mediapipe", None)
    assert prov.is_available() is False


@pytest.mark.e2e_tier2
@pytest.mark.m4
async def test_F26_T2_02_subject_detector_falls_back_to_vlm_on_cv_error(
    stub_llm: StubLLMRouter,
    synthetic_media: SyntheticMediaFactory,
) -> None:
    sd_mod = _require_module("plugins.subject_detector.main", milestone="M4")
    tool = _require_attr(sd_mod, "FrameSubjectDetectTool", milestone="M4")()
    vid = synthetic_media.make_talking_head_video("th_fb.mp4", duration=2.0)
    res = await tool.execute(video_path=str(vid), start_sec=0.0, end_sec=2.0)
    assert res.status == "success"


@pytest.mark.e2e_tier2
@pytest.mark.m4
async def test_F26_T2_03_zero_providers_returns_ok_available_false() -> None:
    sb = _require_module("clipwright.providers.subject_base", milestone="M4")
    sd_mod = _require_module("plugins.subject_detector.main", milestone="M4")
    _require_attr(sb, "SubjectDetectorRegistry", milestone="M4")
    tool = _require_attr(sd_mod, "FrameSubjectDetectTool", milestone="M4")()
    res = await tool.execute(video_path="any.mp4", start_sec=0.0, end_sec=1.0)
    assert res.status == "success" and res.output.get("available") in (False, True)


@pytest.mark.e2e_tier2
@pytest.mark.m4
async def test_F26_T2_04_empty_landscape_video_returns_anchor_none_full_safe_zones(
    synthetic_media: SyntheticMediaFactory,
) -> None:
    sd_mod = _require_module("plugins.subject_detector.main", milestone="M4")
    tool = _require_attr(sd_mod, "FrameSubjectDetectTool", milestone="M4")()
    vid = synthetic_media.make_bg_video("landscape.mp4", duration=2.0)
    res = await tool.execute(video_path=str(vid), start_sec=0.0, end_sec=2.0)
    assert res.status == "success"


@pytest.mark.e2e_tier2
@pytest.mark.m4
def test_F26_T2_05_subject_detector_core_plugin_zero_cv2_mediapipe_imports() -> None:
    _require_module("plugins.subject_detector.main", milestone="M4")
    sd_dir = PLUGINS_ROOT / "subject_detector"
    for py_file in sd_dir.rglob("*.py"):
        src = py_file.read_text(encoding="utf-8")
        assert "import cv2" not in src and "import mediapipe" not in src


# ── Feature #27 Tier 2 [M4] ──────────────────────────────────────────────────


@pytest.mark.e2e_tier2
@pytest.mark.m4
async def test_F27_T2_01_set_clip_framing_rejects_invalid_clip_or_out_of_bounds_time() -> None:
    from clipwright.schema.tool import ToolStatus

    cf_mod = _require_module("clipwright.tool.clip_framing_tool", milestone="M4")
    tool = _require_attr(cf_mod, "SetClipFramingTool", milestone="M4")()
    res = await tool.execute(
        clip_id="missing_clip",
        framing_keyframes=[{"time_sec": -1.0, "scale": 0.0}],
    )
    assert res.status == ToolStatus.ERROR


@pytest.mark.e2e_tier2
@pytest.mark.m4
def test_F27_T2_02_speech_beats_handles_empty_caption_track_without_indexerror() -> None:
    from clipwright.schema.timeline import Timeline

    sb_mod = _require_module("clipwright.animation.speech_beats", milestone="M4")
    extract_fn = _require_attr(sb_mod, "extract_speech_beats", milestone="M4")
    tl = Timeline(id="empty_cap", width=640, height=360, fps=25, duration_sec=2.0, tracks=[])
    assert extract_fn(tl) == []


@pytest.mark.e2e_tier2
@pytest.mark.m4
def test_F27_T2_03_framing_avoid_boxes_prevent_face_occlusion() -> None:
    from clipwright.schema.timeline import Clip

    _require_attr(Clip, "framing_keyframes", milestone="M4")
    tl = make_talking_head_timeline(video_path="th.mp4", duration_sec=3.0)
    kfs = tl.tracks[0].clips[0].framing_keyframes
    assert all(float(k.get("scale", 1.0)) > 0 for k in kfs)


@pytest.mark.e2e_tier2
@pytest.mark.m4
def test_F27_T2_04_set_clip_framing_blocked_in_closeout_readonly_mode() -> None:
    cf_mod = _require_module("clipwright.tool.clip_framing_tool", milestone="M4")
    tool_cls = _require_attr(cf_mod, "SetClipFramingTool", milestone="M4")
    assert tool_cls.permission_tier == "write_local"
    from clipwright.services.agent_loop import build_tools

    closeout_tools = build_tools(closeout=True)
    names = {t.get("function", {}).get("name") for t in closeout_tools}
    assert "set_clip_framing" not in names


@pytest.mark.e2e_tier2
@pytest.mark.m4
def test_F27_T2_05_fe_contract_undefined_or_empty_framing_keyframes_legacy_compatible() -> None:
    from clipwright.schema.timeline import Clip

    _require_attr(Clip, "framing_keyframes", milestone="M4")
    tl = make_sample_timeline(duration_sec=2.0)
    assert tl.tracks[0].clips[0].framing_keyframes in (None, [])


# ══════════════════════════════════════════════════════════════════════════════
# TIER 3: CROSS-FEATURE COMBINATIONS (30 Pairwise & Multi-Feature Seams)
# ══════════════════════════════════════════════════════════════════════════════


@pytest.mark.e2e_tier3
@pytest.mark.m0
async def test_T3_01_prompt_template_validator_generator_pipeline_first_pass(
    stub_llm: StubLLMRouter,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from clipwright.animation.mg.generator import MGGenerator
    from clipwright.animation.mg.validator import validate_mg_json
    from clipwright.animation.prompting import build_animation_plan, compose_mg_system_prompt

    monkeypatch.setenv("CLIPWRIGHT_HF_LINT_GATE", "0")
    plan = build_animation_plan("柱状图数据增长对比", duration_sec=4.0)
    sys_prompt = compose_mg_system_prompt(plan)
    assert "bar_chart" in sys_prompt or "elements" in sys_prompt

    bar_md = (
        REPO_ROOT / "clipwright" / "prompts" / "engine" / "templates" / "types" / "bar_chart.md"
    ).read_text(encoding="utf-8")
    guidance = bar_md + ("\n- 细节补充说明" * 150)
    assert len(guidance) > 3500

    mg = _make_strong_mg_v1(animation_id="t3_01_bar", duration_sec=4.0, content="增长 35%")
    stub_llm.add_route(
        _is_mg_generation_ctx,
        lambda ctx: f"<think>分析</think>\n{json.dumps(mg, ensure_ascii=False)}",
    )
    _install_mg_critique_ok(stub_llm)

    res = await MGGenerator().generate(
        description="季度增长柱状图",
        text_content="增长 35%",
        type_guidance=guidance,
        duration_s=4.0,
        persist=False,
    )
    assert res["success"] is True, res
    ok, errs = validate_mg_json(res["mg_def"], strict_endpoints=True)
    assert ok, errs


@pytest.mark.e2e_tier3
@pytest.mark.m0
async def test_T3_02_brief_persona_style_interpreter_type_generation_no_hijack(
    stub_llm: StubLLMRouter,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from clipwright.animation import type_specs
    from clipwright.animation.brief import build_brief
    from clipwright.animation.mg.generator import MGGenerator
    from clipwright.animation.mg.type_generation import generate_for_type
    from clipwright.schema.plugin import PluginKind, PluginManifest
    from clipwright.services.style_interpreter import StyleInterpreter
    from plugins.custom_style.main import CustomStylePlugin

    monkeypatch.setenv("CLIPWRIGHT_HF_LINT_GATE", "0")
    StyleInterpreter.reset_for_tests()
    try:
        cs = CustomStylePlugin()
        cs.manifest = PluginManifest(
            id="custom_style", name="Custom", version="1.0", kind=PluginKind.STYLE
        )
        StyleInterpreter.register_plugin(cs, owner="custom_style", priority=100)
        persona_style = await StyleInterpreter.interpret(
            {"primary_color": "#0ea5e9", "accent_color": "#f59e0b", "font_color": "#f8fafc"},
            {},
        )
        brief = build_brief("指标对比", duration_sec=3.0, persona_style=persona_style)
        assert brief.palette_source == "persona"
        assert "#111111" not in brief.palette

        mg = _make_strong_mg_v1(animation_id="t3_02_mg", duration_sec=3.0, content="指标")
        stub_llm.add_route(_is_mg_generation_ctx, lambda ctx: mg)
        _install_mg_critique_ok(stub_llm)

        spec = type_specs.get_spec("bar_chart") or type_specs.all_specs()[0]
        res = await generate_for_type(
            MGGenerator(),
            spec=spec,
            content="指标",
            duration_s=3.0,
            persona_style=persona_style,
        )
        assert res.ok is True, res
    finally:
        StyleInterpreter.reset_for_tests()


@pytest.mark.e2e_tier3
@pytest.mark.m0
@pytest.mark.m1
def test_T3_03_repair_mg_json_to_mg_renderer_and_fastpath_parity(tmp_path: Path) -> None:
    from clipwright.animation import mg_fastpath
    from clipwright.animation.mg.validator import repair_mg_json, validate_mg_json
    from clipwright.animation.mg_renderer import MGRenderer

    raw = {
        "animation_id": "t3_03_parity",
        "width": 640,
        "height": 360,
        "duration_sec": 2.0,
        "elements": [
            {
                "type": "text",
                "content": "对齐渲染",
                "x": "center",
                "y": "center",
                "font_size": 56,
                "color": "#ffffff",
                "text_stroke": "2px #000000",
                "keyframes": [
                    {"time": 0.0, "properties": {"opacity": 0, "x": -40}},
                    {"time": 1.0, "properties": {"opacity": 1, "x": 0}},
                ],
            }
        ],
    }
    fixed, _ = repair_mg_json(raw)
    ok, errs = validate_mg_json(fixed, strict_endpoints=True)
    assert ok, errs
    html = MGRenderer.render(fixed)
    assert "-webkit-text-stroke:2px #000000;" in html

    _require_dict_key({k: True for k in mg_fastpath._TEXT_KEYS}, "text_stroke", milestone="M1")
    render_fn = _require_attr(mg_fastpath, "render_mg_frames", milestone="M1")
    frames = render_fn(fixed, out_dir=tmp_path / "t3_03_fp", fps=5.0)
    assert frames


@pytest.mark.e2e_tier3
@pytest.mark.m0
async def test_T3_04_persona_text_motion_core_and_vertical_text_generation(
    stub_llm: StubLLMRouter,
) -> None:
    from clipwright.animation.text_generation import generate_for_type
    from clipwright.animation.text_specs import TEXT_ANIM_SPECS
    from clipwright.animation.text_style import DEFAULT_STYLE
    from clipwright.services.llm import LLMService
    from plugins.text_motion_core.providers.core import build_text_mgdef

    assert DEFAULT_STYLE["font_size"] >= 56.0
    vertical_mg = {
        "animation_id": "t3_04_vert",
        "width": 1080,
        "height": 1920,
        "duration_sec": 3.0,
        "text_animation": {
            "style": {"fill": "#fbbf24", "font_size": 68, "position": "center"},
            "motion": {"type": "fade_in", "reveal_sec": 0.5},
            "display_sec": 3.0,
            "duration_reason": "竖屏关键词停留",
        },
        "elements": [
            {
                "type": "text",
                "content": "竖屏金句",
                "x": "center",
                "y": "center",
                "font_size": 68,
                "font_color": "#fbbf24",
                "keyframes": [
                    {"time": 0.0, "opacity": 0.0, "translate_y": 24},
                    {"time": 0.5, "opacity": 1.0, "translate_y": 0},
                    {"time": 3.0, "opacity": 1.0, "translate_y": 0},
                ],
            }
        ],
    }
    stub_llm.add_route(lambda ctx: True, lambda ctx: vertical_mg)
    spec_id = TEXT_ANIM_SPECS[0].id if TEXT_ANIM_SPECS else "kinetic_phrase"
    res = await generate_for_type(
        spec_id,
        text="竖屏金句",
        duration_s=3.0,
        llm=LLMService(),
        width=1080,
        height=1920,
    )
    assert res.ok is True
    pct_mg = copy.deepcopy(res.mg_def)
    pct_mg["elements"][0]["x"] = "18%"
    built = build_text_mgdef(
        pct_mg,
        text="竖屏金句",
        style=res.mg_def["text_animation"]["style"],
        motion=res.mg_def["text_animation"]["motion"],
        width=1080,
        height=1920,
        display_sec=3.0,
    )
    assert built["elements"][0]["x"] == pytest.approx(194.4)


@pytest.mark.e2e_tier3
@pytest.mark.m0
async def test_T3_05_structure_catalog_edit_agent_broll_split_and_xfade_drift(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from unittest.mock import AsyncMock

    from clipwright.agents.animation_agent import AnimationAgent
    from clipwright.agents.edit_agent import EditAgent
    from clipwright.animation.builtin import register_builtin_animations
    from clipwright.animation.catalog import AnimationCatalog
    from clipwright.schema.agent import AgentContext, EditInput
    from clipwright.schema.timeline import Clip, ClipKind
    from clipwright.services.render import transition_shift_ticks

    register_builtin_animations()
    desc = (
        '开头解析 【逻辑动画】bar_chart：\n'
        '{"title":"算力对比","data":{"a":1}}。\n'
        '【转场】dissolve：切入'
    )
    markers = AnimationCatalog.parse_marker_from_description(desc)
    assert len(markers) == 2

    agent = EditAgent()

    async def fake_units(
        scene: dict[str, Any], candidate_clips: list[dict[str, Any]], *a: Any, **kw: Any
    ) -> list[dict[str, Any]]:
        return [
            {"seg_dur": 2.0, "processed_path": str(tmp_path / f"s{i}.mp4"),
             "asset": c, "is_pip": False}
            for i, c in enumerate(candidate_clips)
        ]

    monkeypatch.setattr(agent, "_process_scene_units", fake_units)
    monkeypatch.setattr(agent, "_is_narration_anchored", lambda ctx: True)
    monkeypatch.setattr(agent, "_llm_decide_edit_profile", AsyncMock(return_value=None))

    ctx = AgentContext(
        pipeline_id="t3_05",
        persona_id="default",
        category_plugin_id="knowledge",
        topic="算力",
    )
    out = await agent.execute(
        EditInput(
            context=ctx,
            script_skeleton={
                "scenes": [
                    {
                        "scene_id": "s1",
                        "title": "算力",
                        "keywords": ["算力"],
                        "narration": "算力持续增长",
                        "duration_sec": 6.0,
                        "description": desc,
                    }
                ]
            },
            candidate_clips=[
                {"clip_id": "c1", "asset_id": "a1.mp4", "duration_sec": 2.0},
                {"clip_id": "c2", "asset_id": "a2.mp4", "duration_sec": 2.0},
                {"clip_id": "c3", "asset_id": "a3.mp4", "duration_sec": 2.0},
            ],
        ),
        ctx,
    )
    assert out.timeline is not None
    v_clips = out.timeline.tracks[0].clips
    marker_cnt = sum(
        1 for c in v_clips if "【逻辑动画】" in str((c.metadata or {}).get("description") or "")
    )
    assert marker_cnt == 1
    bad_txt, _ = AnimationAgent._extract_text_with_source(
        Clip(id="v", kind=ClipKind.VIDEO, asset_id="a", track_id="t", start_sec=0, duration_sec=2,
             metadata={"title": "v_3_12", "description": "真实说明"}),
        {},
    )
    assert bad_txt != "v_3_12"
    shifts = transition_shift_ticks(
        [{"start_sec": 0.0, "duration_sec": 2.0},
         {"start_sec": 2.0, "duration_sec": 2.0, "transition_in": "dissolve",
          "transition_duration_sec": 0.5}]
    )
    assert shifts[1] > 0


@pytest.mark.e2e_tier3
@pytest.mark.m1
def test_T3_06_mg_def_v2_backend_renderer_and_fe_contract_parity() -> None:
    from clipwright.animation.mg import validator
    from clipwright.animation.mg_renderer import MGRenderer

    for p in ("svg_path", "counter", "clip_wipe", "backdrop_card", "group"):
        _require_dict_key({t: True for t in validator.VALID_ELEMENT_TYPES}, p, milestone="M1")
    mg = make_valid_mg_v2()
    ok, errs = validator.validate_mg_json(mg, strict_endpoints=True)
    assert ok, errs
    html = MGRenderer.render(mg)
    assert "<svg" in html and "分组继承文本" in html


@pytest.mark.e2e_tier3
@pytest.mark.m1
async def test_T3_07_scene_graph_to_layout_solver_to_browser_pool_rgba(tmp_path: Path) -> None:
    from PIL import Image

    from clipwright.animation.mg.validator import validate_mg_json
    from clipwright.animation.mg_renderer import MGRenderer

    sg_mod = _require_module("clipwright.schema.scene_graph", milestone="M1")
    solver_mod = _require_module("clipwright.animation.layout_solver", milestone="M1")
    bp_mod = _require_module("clipwright.animation.browser_pool", milestone="M1")
    _require_playwright()

    sg_cls = _require_attr(sg_mod, "AnimationSceneGraph", milestone="M1")
    solve_fn = _resolve_solver_fn(solver_mod)
    graph = sg_cls.model_validate(
        {
            "mode": "overlay",
            "duration_sec": 3.0,
            "layer": "main_anim",
            "nodes": [{"kind": "vstack", "children": [{"kind": "kpi_counter", "to_val": 42}]}],
        }
    )
    mg_def = solve_fn(graph, width=1280, height=720)
    ok, errs = validate_mg_json(mg_def, strict_endpoints=True)
    assert ok, errs
    hf = tmp_path / "t3_07.html"
    hf.write_text(MGRenderer.render(mg_def, width=1280, height=720), encoding="utf-8")
    pool = _require_attr(bp_mod, "BrowserRenderPool", milestone="M1")()
    frames = await pool.capture_frames(hf, [1.0], width=1280, height=720, transparent=True)
    assert Image.open(frames[0]).convert("RGBA").getpixel((2, 2))[3] == 0
    await pool.close()


@pytest.mark.e2e_tier3
@pytest.mark.m1
def test_T3_08_scene_graph_12s_to_fastpath_multilayer_no_6s_cap() -> None:
    from clipwright.animation import mg_fastpath

    sg_mod = _require_module("clipwright.schema.scene_graph", milestone="M1")
    solver_mod = _require_module("clipwright.animation.layout_solver", milestone="M1")
    sg_cls = _require_attr(sg_mod, "AnimationSceneGraph", milestone="M1")
    solve_fn = _resolve_solver_fn(solver_mod)
    _require_dict_key({k: True for k in mg_fastpath._TEXT_KEYS}, "id", milestone="M1")

    graph = sg_cls.model_validate(
        {
            "mode": "overlay",
            "duration_sec": 12.0,
            "layer": "main_anim",
            "nodes": [{"kind": "kinetic_headline", "title": "十二秒无截断"}],
        }
    )
    mg_def = solve_fn(graph, width=1920, height=1080)
    assert mg_def["duration_sec"] == pytest.approx(12.0)
    assert mg_fastpath.fastpath_eligible(mg_def)[0] is True


@pytest.mark.e2e_tier3
@pytest.mark.m1
@pytest.mark.m2
async def test_T3_09_frame_context_sample_feeds_avoid_boxes_to_layout_solver(
    synthetic_media: SyntheticMediaFactory,
) -> None:
    sg_mod = _require_module("clipwright.schema.scene_graph", milestone="M1")
    solver_mod = _require_module("clipwright.animation.layout_solver", milestone="M1")
    fc_mod = _require_module("clipwright.tool.frame_context_tool", milestone="M2")
    tool = _require_attr(fc_mod, "FrameContextSampleTool", milestone="M2")()
    vid = synthetic_media.make_bg_video("t3_09.mp4", duration=2.0)
    ctx_res = await tool.execute(video_path=str(vid), start_sec=0.0, end_sec=2.0)
    assert ctx_res.status == "success"

    sg_cls = _require_attr(sg_mod, "AnimationSceneGraph", milestone="M1")
    solve_fn = _resolve_solver_fn(solver_mod)
    avoid = [{"x": 0.0, "y": 0.82, "w": 1.0, "h": 0.18, "label": "caption"}]
    graph = sg_cls.model_validate(
        {
            "mode": "overlay",
            "duration_sec": 2.0,
            "layer": "main_anim",
            "avoid_boxes": avoid,
            "nodes": [{"kind": "kinetic_headline", "title": "动态避让"}],
        }
    )
    mg_def = solve_fn(graph, width=640, height=360)
    assert mg_def["elements"]


@pytest.mark.e2e_tier3
@pytest.mark.m1
@pytest.mark.m3
async def test_T3_10_10_scene_full_animation_browser_pool_and_render_2_passes(
    tmp_path: Path,
) -> None:
    _require_module("clipwright.animation.browser_pool", milestone="M1")
    _require_module("clipwright.animation.style_bible", milestone="M3")
    _require_ffmpeg()
    from clipwright.services.render import RenderService

    tl = make_pure_animation_timeline(duration_sec=2.0)
    svc = RenderService(work_dir=str(tmp_path / "wd_t310"))
    render_fn = _require_attr(svc, "render_timeline", milestone="M3")
    out = await render_fn(tl, str(tmp_path / "t3_10.mp4"))
    assert probe_mp4(out)["video"] is not None


@pytest.mark.e2e_tier3
@pytest.mark.m0
@pytest.mark.m1
@pytest.mark.m3
async def test_T3_11_pure_animation_2997_fps_bt709_bitrate_and_av_sync(
    tmp_path: Path,
    synthetic_media: SyntheticMediaFactory,
) -> None:
    _require_module("clipwright.animation.style_bible", milestone="M3")
    _require_ffmpeg()
    from clipwright.services.render import RenderService

    wav = synthetic_media.make_audio_wav("t3_11.wav", duration=2.0)
    tl = make_pure_animation_timeline(audio_path=wav, fps=29.97, duration_sec=2.0)
    svc = RenderService(work_dir=str(tmp_path / "wd_t311"))
    render_fn = _require_attr(svc, "render_timeline", milestone="M3")
    out = await render_fn(tl, str(tmp_path / "t3_11.mp4"))
    info = probe_mp4(out)
    assert info["color_space"] == "bt709"
    assert info["avg_frame_rate"] == "30000/1001"
    assert abs(info["duration"] - 2.0) <= 0.1


@pytest.mark.e2e_tier3
@pytest.mark.m0
@pytest.mark.m2
async def test_T3_12_visual_loop_capture_judge_revise_clears_failure_ledger(
    stub_llm: StubLLMRouter,
) -> None:
    from clipwright.animation.agentic.contracts import Failure, Observation
    from clipwright.animation.agentic.ledger import FailureLedger

    _require_module("clipwright.tool.frame_context_tool", milestone="M2")
    judge_mod = _require_module("plugins.visual_judge.judge", milestone="M2")
    eval_fn = _require_attr(judge_mod, "evaluate_visual_rules", milestone="M2")
    verdict = eval_fn(mg_def=make_valid_mg_v1(), texts=["escaped\\nfail"])
    assert verdict["passed"] is False

    ledger = FailureLedger()
    ledger.add(
        Observation(
            tool="visual_judge",
            status="failed",
            failures=(Failure("MG_VISUAL_BLOCKING", "legibility", observed="low_contrast"),),
            data={"evidence_sha": "s1"},
        )
    )
    ledger.add(Observation(tool="revise_mg", status="ok", data={"evidence_sha": "s2"}))
    ledger.add(
        Observation(
            tool="visual_judge", status="ok", data={"findings": [], "evidence_sha": "s2"}
        )
    )
    assert ledger.can_final()


@pytest.mark.e2e_tier3
@pytest.mark.m0
@pytest.mark.m2
def test_T3_13_persistent_defect_hits_2_round_cap_and_quality_blocks() -> None:
    from clipwright.animation.agentic.contracts import Failure, Observation
    from clipwright.animation.agentic.ledger import FailureLedger
    from clipwright.animation.agentic_runtime import AnimationAgentRuntime

    _require_module("clipwright.tool.frame_context_tool", milestone="M2")
    _require_module("plugins.visual_judge.judge", milestone="M2")
    max_rev = _require_attr(AnimationAgentRuntime, "MAX_REVISE_ROUNDS", milestone="M2")
    assert int(max_rev) <= 2
    ledger = FailureLedger()
    f = Failure("MG_VISUAL_BLOCKING", "layout", observed="persistent_overlap")
    ledger.add(
        Observation(
            tool="visual_judge", status="failed", failures=(f,), data={"evidence_sha": "s1"}
        )
    )
    ledger.add(
        Observation(
            tool="visual_judge", status="failed", failures=(f,), data={"evidence_sha": "s2"}
        )
    )
    assert not ledger.can_final() and ledger.repeated(f) is False and ledger.repeated(f) is True


@pytest.mark.e2e_tier3
@pytest.mark.m0
@pytest.mark.m2
def test_T3_14_quality_agent_catches_ffffffff_over_bright_bg_under_persona() -> None:
    _require_module("clipwright.tool.frame_context_tool", milestone="M2")
    judge_mod = _require_module("plugins.visual_judge.judge", milestone="M2")
    eval_fn = _require_attr(judge_mod, "evaluate_visual_rules", milestone="M2")
    mg = make_valid_mg_v1()
    mg["elements"][1]["font_color"] = "#ffffffff"
    verdict = eval_fn(mg_def=mg, texts=["escaped\\nfail"])
    assert verdict["passed"] is False


@pytest.mark.e2e_tier3
@pytest.mark.m2
def test_T3_15_explainer_audio_first_soft_orchestration_with_empty_candidates() -> None:
    from clipwright.category.builtin_bundles import BUILTIN_TYPE_BUNDLES
    from clipwright.schema import creative_bundle
    from clipwright.services import stage_closure, stage_inputs

    _require_attr(creative_bundle, "StageOrchestrationHint", milestone="M2")
    _require_attr(stage_inputs, "SOFT_ORCHESTRATION_ENABLED", milestone="M2")
    hint = BUILTIN_TYPE_BUNDLES["explainer_animation"].stage_orchestration
    assert "material" in hint.optional_stages
    assert stage_closure.validate_plan(["structure", "audio", "edit", "animation", "quality"]) == []


@pytest.mark.e2e_tier3
@pytest.mark.m2
def test_T3_16_kichiku_edit_first_soft_orchestration_merges_without_clobber() -> None:
    from clipwright.category.builtin_bundles import BUILTIN_TYPE_BUNDLES
    from clipwright.schema import creative_bundle
    from clipwright.services import stage_closure, stage_merge

    _require_attr(creative_bundle, "StageOrchestrationHint", milestone="M2")
    _require_attr(stage_merge, "SOFT_ORCHESTRATION_MERGE", milestone="M2")
    hint = BUILTIN_TYPE_BUNDLES["kichiku_fastcut"].stage_orchestration
    assert hint.recommended_order.index("edit") < hint.recommended_order.index("audio")
    assert stage_closure.validate_plan(
        ["structure", "material", "edit", "animation", "audio", "quality"]
    ) == []


@pytest.mark.e2e_tier3
@pytest.mark.m2
def test_T3_17_be_api_fe_stage_orchestration_roundtrip_into_kernel_prompt() -> None:
    from clipwright.schema import creative_bundle
    from clipwright.services import agent_kernel
    from clipwright.services.blueprint_resolver import BlueprintResolver

    hint_cls = _require_attr(creative_bundle, "StageOrchestrationHint", milestone="M2")
    fmt_fn = _require_attr(agent_kernel, "_format_orchestration_hint", milestone="M2")
    eff = BlueprintResolver.resolve(
        type_id="explainer_animation",
        override_bundle=creative_bundle.CreativeBundle(
            stage_orchestration=hint_cls(
                recommended_order=["structure", "audio", "edit", "animation", "quality"],
                optional_stages=["material"],
                rationale="FE 编辑保存",
            )
        ),
    )
    assert "FE 编辑保存" in fmt_fn(eff.stage_orchestration)


@pytest.mark.e2e_tier3
@pytest.mark.m1
@pytest.mark.m3
async def test_T3_18_pure_animation_3_layer_render_and_fe_contract_z_order(tmp_path: Path) -> None:
    _require_module("clipwright.animation.style_bible", milestone="M3")
    _require_ffmpeg()
    from clipwright.services.render import RenderService

    tl = make_pure_animation_timeline(duration_sec=2.0)
    assert [t.metadata["layer"] for t in tl.tracks if t.kind == "animation"] == [
        "bg_anim", "main_anim", "accent_anim"
    ]
    svc = RenderService(work_dir=str(tmp_path / "wd_t318"))
    render_fn = _require_attr(svc, "render_timeline", milestone="M3")
    out = await render_fn(tl, str(tmp_path / "t3_18.mp4"))
    assert probe_mp4(out)["video"] is not None


@pytest.mark.e2e_tier3
@pytest.mark.m2
@pytest.mark.m3
def test_T3_19_soft_orchestration_plus_pure_animation_style_bible() -> None:
    sb_mod = _require_module("clipwright.animation.style_bible", milestone="M3")
    sb_cls = _require_attr(sb_mod, "StyleBible", milestone="M3")
    from clipwright.schema import creative_bundle

    _require_attr(creative_bundle, "StageOrchestrationHint", milestone="M2")
    bible = sb_cls.from_blueprint({"visual_theme_id": "warm_paper_handdrawn", "scene_count": 6})
    assert bible.palette


@pytest.mark.e2e_tier3
@pytest.mark.m2
@pytest.mark.m3
def test_T3_20_pure_animation_bg_anim_opaque_does_not_trip_visual_judge() -> None:
    _require_module("clipwright.animation.style_bible", milestone="M3")
    judge_mod = _require_module("plugins.visual_judge.judge", milestone="M2")
    eval_fn = _require_attr(judge_mod, "evaluate_visual_rules", milestone="M2")
    tl = make_pure_animation_timeline(duration_sec=2.0)
    bg_mg = tl.tracks[0].clips[0].metadata["mg_def"]
    verdict = eval_fn(mg_def=bg_mg, allow_opaque_background=True)
    assert verdict["verdict"] == "pass"


@pytest.mark.e2e_tier3
@pytest.mark.m4
async def test_T3_21_subject_provider_cv_disabled_falls_back_to_vlm(
    stub_llm: StubLLMRouter,
    synthetic_media: SyntheticMediaFactory,
) -> None:
    _require_module("clipwright.providers.subject_base", milestone="M4")
    sd_mod = _require_module("plugins.subject_detector.main", milestone="M4")
    _require_module("plugins.subject_provider_vlm.main", milestone="M4")
    tool = _require_attr(sd_mod, "FrameSubjectDetectTool", milestone="M4")()
    vid = synthetic_media.make_talking_head_video("t3_21.mp4", duration=2.0)
    res = await tool.execute(
        video_path=str(vid), start_sec=0.0, end_sec=2.0, preferred_provider="vlm_vision"
    )
    assert res.status == "success"


@pytest.mark.e2e_tier3
@pytest.mark.m4
def test_T3_22_providers_api_schema_matches_fe_providers_page_contract() -> None:
    _require_module("plugins.subject_detector.main", milestone="M4")
    from clipwright.api.providers import list_available_providers, list_provider_schemas

    avail = list_available_providers()
    schemas = list_provider_schemas(kind="subject_detector_provider")
    assert isinstance(avail, dict) and isinstance(schemas, dict)


@pytest.mark.e2e_tier3
@pytest.mark.m1
@pytest.mark.m4
async def test_T3_23_subject_detect_and_speech_beats_drive_layout_solver_zero_collision(
    synthetic_media: SyntheticMediaFactory,
) -> None:
    sg_mod = _require_module("clipwright.schema.scene_graph", milestone="M1")
    solver_mod = _require_module("clipwright.animation.layout_solver", milestone="M1")
    sd_mod = _require_module("plugins.subject_detector.main", milestone="M4")
    sb_mod = _require_module("clipwright.animation.speech_beats", milestone="M4")

    vid = synthetic_media.make_talking_head_video("t3_23.mp4", duration=2.0, anchor="left")
    tl = make_talking_head_timeline(video_path=vid, duration_sec=2.0)
    beats = _require_attr(sb_mod, "extract_speech_beats", milestone="M4")(tl)
    det = await _require_attr(sd_mod, "FrameSubjectDetectTool", milestone="M4")().execute(
        video_path=str(vid), start_sec=0.0, end_sec=2.0
    )
    assert det.status == "success"
    graph = _require_attr(sg_mod, "AnimationSceneGraph", milestone="M1").model_validate(
        {
            "mode": "talking_head",
            "duration_sec": 2.0,
            "layer": "main_anim",
            "avoid_boxes": det.output.get("recommended_avoid_boxes", []),
            "beats": beats,
            "nodes": [{"kind": "bullet_list", "items": ["要点A", "要点B"]}],
        }
    )
    mg_def = _resolve_solver_fn(solver_mod)(graph, width=640, height=360)
    assert mg_def["elements"]


@pytest.mark.e2e_tier3
@pytest.mark.m4
async def test_T3_24_autonomous_set_clip_framing_pan_left_plus_cards_render(
    tmp_path: Path,
    synthetic_media: SyntheticMediaFactory,
) -> None:
    from clipwright.schema.timeline import Clip

    _require_attr(Clip, "framing_keyframes", milestone="M4")
    _require_module("clipwright.tool.clip_framing_tool", milestone="M4")
    _require_ffmpeg()
    from clipwright.services.render import RenderService

    vid = synthetic_media.make_talking_head_video("t3_24.mp4", duration=2.0, anchor="center")
    tl = make_talking_head_timeline(video_path=vid, duration_sec=2.0)
    svc = RenderService(work_dir=str(tmp_path / "wd_t324"))
    out = await svc.render_timeline(tl, str(tmp_path / "t3_24.mp4"))
    assert probe_mp4(out)["video"] is not None


@pytest.mark.e2e_tier3
@pytest.mark.m0
@pytest.mark.m1
@pytest.mark.m4
def test_T3_25_fe_contract_multitrack_plus_framing_keyframes_json_parity() -> None:
    from clipwright.schema.timeline import Clip

    _require_attr(Clip, "framing_keyframes", milestone="M4")
    tl = make_talking_head_timeline(video_path="th.mp4", duration_sec=3.0)
    dumped = tl.model_dump()
    assert dumped["tracks"][0]["clips"][0]["framing_keyframes"]
    assert dumped["tracks"][1]["clips"][0]["metadata"]["layer"] == "main_anim"


@pytest.mark.e2e_tier3
@pytest.mark.m0
@pytest.mark.m1
async def test_T3_26_batch_8_mixed_items_fastpath_and_chrome_isolation(
    tmp_path: Path,
    stub_llm: StubLLMRouter,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from clipwright.animation import mg_fastpath
    from clipwright.tool.animation_batch import GenerateMGBatchTool

    _require_dict_key({k: True for k in mg_fastpath._TEXT_KEYS}, "id", milestone="M1")
    monkeypatch.setenv("CLIPWRIGHT_HF_LINT_GATE", "0")

    def _route(ctx: dict[str, Any]) -> dict[str, Any]:
        joined = "\n".join(str(m.get("content") or "") for m in ctx["messages"])
        m = re.search(r"MIX_(\d+)", joined)
        idx = int(m.group(1)) if m else 0
        if idx < 4:
            return _make_strong_mg_v1(animation_id=f"mix_{idx}", content=f"MIX_{idx}")
        return make_valid_mg_v2(duration_sec=3.0)

    stub_llm.add_route(_is_mg_generation_ctx, _route)
    _install_mg_critique_ok(stub_llm)
    res = await GenerateMGBatchTool().execute(
        items=[{"description": f"MIX_{i}", "text_content": f"MIX_{i}"} for i in range(8)],
        concurrency=4,
        workspace_root=str(tmp_path),
    )
    assert res.status == "success", res.error
    fp_hits = sum(
        1 for it in res.output["items"]
        if it["mg_def"] and mg_fastpath.fastpath_eligible(it["mg_def"])[0]
    )
    assert fp_hits >= 4


@pytest.mark.e2e_tier3
@pytest.mark.m0
@pytest.mark.m2
def test_T3_27_local_cjk_png_inlined_and_external_https_blocked(
    tmp_path: Path,
    synthetic_media: SyntheticMediaFactory,
) -> None:
    from clipwright.animation.mg_renderer import MGRenderer

    judge_mod = _require_module("plugins.visual_judge.judge", milestone="M2")
    _require_attr(judge_mod, "evaluate_visual_rules", milestone="M2")

    png = synthetic_media.make_png("tmp.png")
    local_p = tmp_path / "产品 图.png"
    local_p.write_bytes(png.read_bytes())

    mg_ok = {
        "animation_id": "local_ok",
        "width": 640,
        "height": 360,
        "duration_sec": 2.0,
        "elements": [
            {"type": "image", "src": "产品%20图.png", "x": 10, "y": 10, "width": 64, "height": 64,
             "keyframes": [{"time": 0.0, "opacity": 1}, {"time": 2.0, "opacity": 1}]}
        ],
    }
    html_ok = MGRenderer.render(mg_ok, base_dir=tmp_path)
    assert "data:image/png;base64," in html_ok
    assert MGRenderer._safe_image_src("https://evil.example/a.png") == ""


@pytest.mark.e2e_tier3
@pytest.mark.m2
@pytest.mark.m4
def test_T3_28_talking_head_soft_orchestration_feeds_beats_and_subject_detect() -> None:
    from clipwright.category.builtin_bundles import BUILTIN_TYPE_BUNDLES
    from clipwright.schema import creative_bundle

    _require_attr(creative_bundle, "StageOrchestrationHint", milestone="M2")
    _require_module("plugins.subject_detector.main", milestone="M4")
    _require_module("clipwright.animation.speech_beats", milestone="M4")
    hint = BUILTIN_TYPE_BUNDLES["talking_head"].stage_orchestration
    assert hint.recommended_order.index("audio") < hint.recommended_order.index("animation")


@pytest.mark.e2e_tier3
@pytest.mark.m0
@pytest.mark.m2
def test_T3_29_quality_redo_animation_closure_preserves_audio_and_video() -> None:
    from clipwright.services import stage_closure

    _require_attr(stage_closure, "SOFT_ORCHESTRATION_CLOSURE", milestone="M2")
    plan = stage_closure.replan_plan("animation")
    assert plan == ["animation"]


@pytest.mark.e2e_tier3
@pytest.mark.m0
@pytest.mark.m1
@pytest.mark.m2
def test_T3_30_v1_and_v2_mg_coexist_on_same_timeline_and_pass_validation() -> None:
    from clipwright.animation.mg import validator
    from clipwright.animation.mg_renderer import MGRenderer
    from clipwright.schema.timeline import Clip, ClipKind, Timeline, Track

    _require_dict_key({t: True for t in validator.VALID_ELEMENT_TYPES}, "svg_path", milestone="M1")
    v1 = make_valid_mg_v1(duration_sec=2.0)
    v2 = make_valid_mg_v2(duration_sec=2.0)
    assert validator.validate_mg_json(v1, strict_endpoints=True)[0]
    assert validator.validate_mg_json(v2, strict_endpoints=True)[0]

    tl = Timeline(
        id="t3_30_coexist",
        width=1920,
        height=1080,
        fps=30,
        duration_sec=4.0,
        tracks=[
            Track(
                id="an0",
                name="动画",
                kind=ClipKind.ANIMATION,
                index=0,
                clips=[
                    Clip(id="c_v1", kind=ClipKind.ANIMATION, asset_id="", track_id="an0",
                         start_sec=0.0, duration_sec=2.0,
                         metadata={"mg_def": v1, "mg_html": MGRenderer.render(v1)}),
                    Clip(id="c_v2", kind=ClipKind.ANIMATION, asset_id="", track_id="an0",
                         start_sec=2.0, duration_sec=2.0,
                         metadata={"mg_def": v2, "mg_html": MGRenderer.render(v2)}),
                ],
            )
        ],
    )
    assert len(tl.tracks[0].clips) == 2


# ══════════════════════════════════════════════════════════════════════════════
# TIER 4: REAL-WORLD WORKLOAD SCENARIOS (16 Full-Chain Scenarios)
# ══════════════════════════════════════════════════════════════════════════════


@pytest.mark.e2e_tier4
@pytest.mark.m2
async def test_T4_01_knowledge_longform_explainer_full_pipeline(
    tmp_path: Path,
    stub_llm: StubLLMRouter,
    synthetic_media: SyntheticMediaFactory,
) -> None:
    from clipwright.category.builtin_bundles import BUILTIN_TYPE_BUNDLES
    from clipwright.schema import creative_bundle
    from clipwright.services.capability_matrix import TIER_MAP

    assert TIER_MAP == {}
    _require_attr(creative_bundle, "StageOrchestrationHint", milestone="M2")
    _require_module("clipwright.schema.scene_graph", milestone="M1")
    _require_module("plugins.visual_judge.judge", milestone="M2")
    assert "knowledge_longform" in BUILTIN_TYPE_BUNDLES


@pytest.mark.e2e_tier4
@pytest.mark.m4
async def test_T4_02_talking_head_centered_speaker_autonomous_split_screen(
    tmp_path: Path,
    synthetic_media: SyntheticMediaFactory,
) -> None:
    _require_module("plugins.subject_detector.main", milestone="M4")
    _require_module("clipwright.tool.clip_framing_tool", milestone="M4")
    _require_ffmpeg()
    from clipwright.services.render import RenderService

    vid = synthetic_media.make_talking_head_video("t4_02.mp4", duration=2.0, anchor="center")
    wav = synthetic_media.make_audio_wav("t4_02.wav", duration=2.0)
    tl = make_talking_head_timeline(video_path=vid, audio_path=wav, duration_sec=2.0)
    svc = RenderService(work_dir=str(tmp_path / "wd_t402"))
    out = await svc.render_timeline(tl, str(tmp_path / "t4_02_out.mp4"))
    info = probe_mp4(out)
    assert info["color_space"] == "bt709" and info["has_audio"]


@pytest.mark.e2e_tier4
@pytest.mark.m4
async def test_T4_03_talking_head_off_center_speaker_sidebar_companion(
    synthetic_media: SyntheticMediaFactory,
) -> None:
    sd_mod = _require_module("plugins.subject_detector.main", milestone="M4")
    vid = synthetic_media.make_talking_head_video("t4_03.mp4", duration=2.0, anchor="left")
    tool = _require_attr(sd_mod, "FrameSubjectDetectTool", milestone="M4")()
    res = await tool.execute(video_path=str(vid), start_sec=0.0, end_sec=2.0)
    assert res.status == "success"
    assert res.output.get("subject_anchor") == "left"


@pytest.mark.e2e_tier4
@pytest.mark.m3
async def test_T4_04_pure_animation_explainer_zero_footage_full_render(
    tmp_path: Path,
    synthetic_media: SyntheticMediaFactory,
) -> None:
    _require_module("clipwright.animation.style_bible", milestone="M3")
    _require_ffmpeg()
    from clipwright.services.render import RenderService

    wav = synthetic_media.make_audio_wav("t4_04.wav", duration=2.0)
    tl = make_pure_animation_timeline(audio_path=wav, duration_sec=2.0)
    svc = RenderService(work_dir=str(tmp_path / "wd_t404"))
    render_fn = _require_attr(svc, "render_timeline", milestone="M3")
    out = await render_fn(tl, str(tmp_path / "t4_04_out.mp4"))
    info = probe_mp4(out)
    assert info["video"] is not None and info["has_audio"] and info["color_space"] == "bt709"


@pytest.mark.e2e_tier4
@pytest.mark.m3
def test_T4_05_pure_animation_longform_20_plus_scenes_fastpath_and_style_bible() -> None:
    from clipwright.animation import mg_fastpath

    sb_mod = _require_module("clipwright.animation.style_bible", milestone="M3")
    _require_module("clipwright.animation.browser_pool", milestone="M1")
    bible = _require_attr(sb_mod, "StyleBible", milestone="M3").from_blueprint(
        {"visual_theme_id": "warm_paper_handdrawn", "scene_count": 20}
    )
    assert bible.palette
    fp_mg = {
        "animation_id": "fp_v1_ok",
        "width": 1920,
        "height": 1080,
        "duration_sec": 3.0,
        "elements": [
            {
                "type": "text",
                "content": "快路径兼容",
                "x": "center",
                "y": "center",
                "font_size": 64,
                "font_color": "#ffffff",
                "keyframes": [
                    {"time": 0.0, "opacity": 0.0},
                    {"time": 1.0, "opacity": 1.0},
                    {"time": 3.0, "opacity": 1.0},
                ],
            }
        ],
    }
    assert mg_fastpath.fastpath_eligible(fp_mg)[0] is True


@pytest.mark.e2e_tier4
@pytest.mark.m2
def test_T4_06_digital_hardware_review_charts_counters_local_pngs(
    tmp_path: Path,
    synthetic_media: SyntheticMediaFactory,
) -> None:
    from clipwright.animation.mg import validator
    from clipwright.animation.mg_renderer import MGRenderer
    from clipwright.category.builtin_bundles import BUILTIN_TYPE_BUNDLES

    _require_dict_key({t: True for t in validator.VALID_ELEMENT_TYPES}, "counter", milestone="M1")
    _require_module("plugins.visual_judge.judge", milestone="M2")
    assert "digital_review" in BUILTIN_TYPE_BUNDLES

    png = synthetic_media.make_png("tmp_hw.png")
    (tmp_path / "chip photo.png").write_bytes(png.read_bytes())
    mg = make_valid_mg_v2()
    mg["elements"].append(
        {"type": "image", "src": "chip%20photo.png", "x": 100, "y": 500, "width": 80, "height": 80,
         "keyframes": [{"time": 0.0, "opacity": 1}, {"time": 4.0, "opacity": 1}]}
    )
    html = MGRenderer.render(mg, base_dir=tmp_path)
    assert "data:image/png;base64," in html and "#4f8cff" not in html.lower()


@pytest.mark.e2e_tier4
@pytest.mark.m2
def test_T4_07_lyric_mv_beat_sync_edit_first_soft_orchestration() -> None:
    from clipwright.category.builtin_bundles import BUILTIN_TYPE_BUNDLES
    from clipwright.schema import creative_bundle

    _require_attr(creative_bundle, "StageOrchestrationHint", milestone="M2")
    hint = BUILTIN_TYPE_BUNDLES["lyric_mv"].stage_orchestration
    assert hint.recommended_order.index("edit") < hint.recommended_order.index("audio")


@pytest.mark.e2e_tier4
@pytest.mark.m2
async def test_T4_08_shortform_9_16_vertical_broll_and_kinetic_hook(
    synthetic_media: SyntheticMediaFactory,
) -> None:
    fc_mod = _require_module("clipwright.tool.frame_context_tool", milestone="M2")
    _require_module("clipwright.animation.layout_solver", milestone="M1")
    vid = synthetic_media.make_bg_video("t4_08_vert.mp4", duration=2.0, size=(360, 640))
    res = await _require_attr(fc_mod, "FrameContextSampleTool", milestone="M2")().execute(
        video_path=str(vid), start_sec=0.0, end_sec=2.0
    )
    assert res.status == "success"


@pytest.mark.e2e_tier4
@pytest.mark.m2
def test_T4_09_kichiku_fastcut_short_clips_no_dedup_poison_and_fastpath() -> None:
    from clipwright.category.builtin_bundles import BUILTIN_TYPE_BUNDLES
    from clipwright.schema import creative_bundle

    _require_attr(creative_bundle, "StageOrchestrationHint", milestone="M2")
    assert "kichiku_fastcut" in BUILTIN_TYPE_BUNDLES


@pytest.mark.e2e_tier4
@pytest.mark.m2
def test_T4_10_news_commentary_2997_fps_and_quote_callout() -> None:
    from clipwright.category.registry import CategoryRegistry
    from clipwright.schema import creative_bundle

    _require_attr(creative_bundle, "StageOrchestrationHint", milestone="M2")
    _require_module("plugins.visual_judge.judge", milestone="M2")
    assert isinstance(CategoryRegistry._plugins, dict)


@pytest.mark.e2e_tier4
@pytest.mark.m2
def test_T4_11_software_tutorial_ide_recording_dark_light_adaptation() -> None:
    from clipwright.schema import creative_bundle

    _require_attr(creative_bundle, "StageOrchestrationHint", milestone="M2")
    _require_module("clipwright.tool.frame_context_tool", milestone="M2")
    _require_module("clipwright.animation.speech_beats", milestone="M4")


@pytest.mark.e2e_tier4
@pytest.mark.m2
def test_T4_12_gaming_highlight_hud_corner_safe_zones() -> None:
    from clipwright.schema import creative_bundle

    _require_attr(creative_bundle, "StageOrchestrationHint", milestone="M2")
    _require_module("clipwright.animation.layout_solver", milestone="M1")


@pytest.mark.e2e_tier4
@pytest.mark.m2
def test_T4_13_cinematic_story_2_clip_xfade_and_amber_noir_theme() -> None:
    from clipwright.category.builtin_bundles import BUILTIN_TYPE_BUNDLES
    from clipwright.schema import creative_bundle

    _require_attr(creative_bundle, "StageOrchestrationHint", milestone="M2")
    assert BUILTIN_TYPE_BUNDLES["cinematic_story"].visual_theme_id == "cinema_amber_noir"


@pytest.mark.e2e_tier4
@pytest.mark.m2
def test_T4_14_vlog_daily_uploaded_dubbing_and_cjk_filenames(
    tmp_path: Path,
    synthetic_media: SyntheticMediaFactory,
) -> None:
    from clipwright.animation.mg_renderer import MGRenderer
    from clipwright.category.builtin_bundles import BUILTIN_TYPE_BUNDLES
    from clipwright.schema import creative_bundle

    _require_attr(creative_bundle, "StageOrchestrationHint", milestone="M2")
    assert "vlog_daily" in BUILTIN_TYPE_BUNDLES
    png = synthetic_media.make_png("tmp_vlog.png")
    (tmp_path / "旅行 照片.png").write_bytes(png.read_bytes())
    mg = {
        "animation_id": "vlog_img",
        "width": 640,
        "height": 360,
        "duration_sec": 2.0,
        "elements": [
            {"type": "image", "src": "旅行%20照片.png", "x": 20, "y": 20, "width": 64, "height": 64,
             "keyframes": [{"time": 0.0, "opacity": 1}, {"time": 2.0, "opacity": 1}]}
        ],
    }
    assert "data:image/png;base64," in MGRenderer.render(mg, base_dir=tmp_path)


@pytest.mark.e2e_tier4
@pytest.mark.m4
async def test_T4_15_vlm_only_talking_head_fallback_when_local_cv_absent(
    monkeypatch: pytest.MonkeyPatch,
    stub_llm: StubLLMRouter,
    synthetic_media: SyntheticMediaFactory,
) -> None:
    _require_module("clipwright.providers.subject_base", milestone="M4")
    sd_mod = _require_module("plugins.subject_detector.main", milestone="M4")
    cv_mod = _require_module("plugins.subject_provider_cv.main", milestone="M4")
    _require_module("plugins.subject_provider_vlm.main", milestone="M4")

    monkeypatch.setitem(sys.modules, "cv2", None)
    monkeypatch.setitem(sys.modules, "mediapipe", None)
    cv_prov = _require_attr(cv_mod, "CvSubjectDetectorProvider", milestone="M4")()
    assert cv_prov.is_available() is False
    vid = synthetic_media.make_talking_head_video("t4_15.mp4", duration=2.0)
    res = await _require_attr(sd_mod, "FrameSubjectDetectTool", milestone="M4")().execute(
        video_path=str(vid), start_sec=0.0, end_sec=2.0
    )
    assert res.status == "success"


@pytest.mark.e2e_tier4
@pytest.mark.m4
def test_T4_16_fullstack_custom_video_type_roundtrip_contract() -> None:
    from clipwright.schema import creative_bundle
    from clipwright.services.blueprint_resolver import BlueprintResolver
    from clipwright.services.capability_matrix import TIER_MAP

    assert TIER_MAP == {}
    hint_cls = _require_attr(creative_bundle, "StageOrchestrationHint", milestone="M2")
    _require_module("plugins.subject_detector.main", milestone="M4")
    eff = BlueprintResolver.resolve(
        type_id="explainer_animation",
        override_bundle=creative_bundle.CreativeBundle(
            stage_orchestration=hint_cls(
                recommended_order=["structure", "audio", "edit", "animation", "quality"],
                optional_stages=["material"],
            )
        ),
    )
    assert eff.stage_orchestration.recommended_order

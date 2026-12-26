"""M0 全链路止血回归测试套件 (B0.14)。

覆盖 M0 (`B0.1`–`B0.13`) 全部 P0/P1 修复：
- B0.1: compose_mg_system_prompt 注入 Schema 契约且剔除工具调用诱导；prompt_skills 标签归一化
- B0.2: brief.py 清理非法 easing/硬编码调色板；motion_recipes.yaml 拼写/触发修复
- B0.3: prompts/engine/templates/{types,text}/*.md 示例合法性及无 Canvas 2D 残留
- B0.4: validator 别名映射、kf.properties 先展平、首尾 [0, duration_sec] 单调端点
- B0.5: MGGenerator 解除 2000 字截断、<think> 剥离、栈式 JSON 修补、缓存隔离、零写盘
- B0.6: type_specs 加载 .md Semantic constraints 与 38+ 类型；ensure_motion_floor 不再写死 opacity=0
- B0.7: text_generation/text_style/text_primitives 修复（params 解包、700->bold、0.58 ASCII 宽度、反馈重试）
- B0.8: catalog 多行 JSON / 【转场】/ 禁 hijack；EditAgent B-roll 挂载与 v_0_1 内部代号过滤
- B0.9: mg_dynamic 跳过 ensure_motion_floor、短片不毒害去重、GenerateMGBatchTool 隔离、no_xfade
- B0.10: custom_style/lut_presets 不默认劫持、StyleInterpreter 双色键、text_motion_core 坐标、hook 合并
- B0.11: 2026-12-10 样本修复渲染（描边/px/0%-100%/transform序/CJK换行/去line双偏移/图片内联/hf_timeline/spring/motion_compiler）
- B0.12: layout 多文本卡片与层级、xfade 漂移、6 处 video_rate_args + bt709 + rgba pad + 有理数帧率 + fastpath 解绑、anim_scrim、narration_events
- B0.13: FailureLedger 消解、revise_mg 返回 html、generate_mg 透传背景、capture_preview_frames 进度缩放/视口/JSON 容错、workspace_tools 亮度/主色
"""

from __future__ import annotations

import asyncio
import base64
import copy
import json
import re
import subprocess
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest


# ── B0.1 ───────────────────────────────────────────────────────


def test_b01_compose_mg_system_prompt_injects_schema_and_strips_tools() -> None:
    from clipwright.animation.prompting import build_animation_plan, compose_mg_system_prompt

    plan = build_animation_plan("展示产品增长数据")
    prompt = compose_mg_system_prompt(plan)
    assert "elements" in prompt
    assert "keyframes" in prompt
    assert "translate_x" in prompt
    assert "generate_mg_batch" not in prompt
    assert "COMMON_TOOL_GUIDE" not in prompt
    assert "call_tool" not in prompt


def test_b01_prompt_skills_alias_matching() -> None:
    from clipwright.animation.prompt_skills import select_skills

    skills = select_skills(category="kinetic-type", shot_type="title_reveal")
    ids = {s.id for s in skills}
    assert "text-box" in ids
    assert "multi-line" in ids
    assert "text-arrow" not in ids

    data_skills = select_skills(category="data_impact")
    assert "card-labels" in {s.id for s in data_skills}


# ── B0.2 ───────────────────────────────────────────────────────


def test_b02_brief_no_illegal_easing_or_hardcoded_palette() -> None:
    from clipwright.animation.brief import STYLE_LIBRARY, build_brief
    from clipwright.animation.mg.validator import VALID_EASINGS

    for sid, st in STYLE_LIBRARY.items():
        easing = st.easing
        ok = easing in VALID_EASINGS or easing.startswith("cubic-bezier(")
        assert ok, f"Style {sid} uses non-whitelist easing: {easing!r}"
        assert easing not in ("snap", "glide")

    b = build_brief(
        "测试主题",
        persona_style={"primary_color": "#050505", "font_color": "#ff2233"},
    )
    assert "#050505" in b.palette
    assert "#ff2233" in b.palette
    assert b.palette_source == "persona"


def test_b02_motion_recipes_yaml_fixed() -> None:
    import yaml

    yaml_path = Path("clipwright/animation/mg/knowledge/motion_recipes.yaml")
    raw = yaml_path.read_text(encoding="utf-8")
    assert "gmvl" not in raw
    data = yaml.safe_load(raw)
    recipes = {r["id"]: r for r in (data.get("recipes") or []) if isinstance(r, dict) and "id" in r}
    quote_triggers = recipes.get("quote-card-hold", {}).get("triggers") or []
    assert "说" not in quote_triggers
    growth = recipes.get("growth-bars") or {}
    growth_text = json.dumps(growth, ensure_ascii=False)
    assert "transform_origin: bottom center" in growth_text


# ── B0.3 ───────────────────────────────────────────────────────


def test_b03_templates_json_examples_valid_and_no_canvas2d() -> None:
    from clipwright.animation.mg.validator import validate_mg_json

    types_dir = Path("clipwright/prompts/engine/templates/types")
    text_dir = Path("clipwright/prompts/engine/templates/text")

    for md_path in sorted(types_dir.glob("*.md")):
        txt = md_path.read_text(encoding="utf-8")
        assert 'getContext("2d")' not in txt
        assert "getContext('2d')" not in txt
        assert "fillRect(" not in txt

    target_mds = [
        types_dir / "bar_chart.md",
        types_dir / "comparison.md",
        types_dir / "flow_chart.md",
        types_dir / "line_chart.md",
        *[p for p in sorted(text_dir.glob("*.md")) if p.stem != "_base"],
    ]
    for md_path in target_mds:
        txt = md_path.read_text(encoding="utf-8")
        blocks = re.findall(r"```json\s*\n(.*?)\n```", txt, flags=re.DOTALL)
        assert blocks, f"{md_path} 应包含 ```json 示例"
        for blk in blocks:
            obj = json.loads(blk)
            assert "props" not in obj
            for el in obj.get("elements") or []:
                assert "props" not in el
                if el.get("type") == "shape":
                    assert "content" not in el
            ok, errs = validate_mg_json(obj, strict_endpoints=True)
            assert ok, f"{md_path} JSON 示例未通过 strict_endpoints 校验: {errs}"


# ── B0.4 ───────────────────────────────────────────────────────


def test_b04_validator_aliases_nested_properties_and_endpoints() -> None:
    from clipwright.animation.mg.validator import repair_mg_json, validate_mg_json

    raw = {
        "animation_id": "b04_test",
        "duration_sec": 4.0,
        "elements": [
            {
                "type": "shape",
                "shape": "rect",
                "x": 100,
                "y": 100,
                "width": 300,
                "height": 120,
                "fill": "#1e293b",
                "radius": 16,
                "keyframes": [
                    {"time": 0.5, "properties": {"opacity": 0, "x": -40}},
                    {"time": 1.2, "properties": {"opacity": 1, "translateX": 0}},
                ],
            },
            {
                "type": "text",
                "content": "标题",
                "x": "center",
                "y": "center",
                "font_size": 64,
                "color": "#ffffff",
                "keyframes": [
                    {"time": 0.4, "opacity": 0},
                    {"time": 3.5, "opacity": 1},
                ],
            },
        ],
    }
    fixed, _fixes = repair_mg_json(raw)
    shape_el, text_el = fixed["elements"][0], fixed["elements"][1]
    assert shape_el["background"] == "#1e293b"
    assert shape_el["border_radius"] == 16
    assert text_el["font_color"] == "#ffffff"
    for el in fixed["elements"]:
        kfs = el["keyframes"]
        assert kfs[0]["time"] == 0.0
        assert kfs[-1]["time"] == 4.0
        times = [k["time"] for k in kfs]
        assert times == sorted(times)
        assert len(set(times)) == len(times)
        for kf in kfs:
            assert "properties" not in kf
            assert "x" not in kf
            assert "translateX" not in kf
    ok, errs = validate_mg_json(fixed, strict_endpoints=True)
    assert ok, errs


# ── B0.5 ───────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_b05_generator_no_2000_truncation_think_strip_and_stack_repair() -> None:
    from clipwright.animation.mg.generator import MGGenerator, _mg_cache_key

    gen_dir = Path("clipwright/animation/mg/generations")
    before_count = sum(1 for p in gen_dir.iterdir() if p.is_file())

    captured_messages: list[list[dict[str, str]]] = []
    marker = "UNIQUE_MARKER_AT_CHAR_2450"
    long_desc = ("背景视觉描述。" * 350) + f" {marker}"
    assert len(long_desc) > 2400

    truncated_json = (
        "<think>内部推理过程 {忽略花括号}</think>\n"
        '{"animation_id":"b05_t","duration_sec":3.0,"elements":['
        '{"type":"text","content":"核心词","x":"center","y":"center",'
        '"font_size":72,"font_color":"#ffffff","keyframes":['
        '{"time":0.0,"opacity":0,"translate_y":30},'
        '{"time":0.5,"opacity":1,"translate_y":0},'
        '{"time":3.0,"opacity":1,"translate_y":0}'
    )  # 故意缺少 ] } ] }

    class FakeLLM:
        async def generate(self, messages, **kwargs):
            captured_messages.append(messages)
            return SimpleNamespace(success=True, content=truncated_json)

    gen = MGGenerator()
    gen._llm = FakeLLM()
    res = await gen.generate(
        description=long_desc,
        text_content="核心词",
        type_guidance="TYPE_GUIDANCE_BLOCK",
        width=1920,
        height=1080,
        fps=30.0,
        duration_s=3.0,
        persist=False,
    )
    assert res["success"] is True, res
    assert res["mg_def"]["duration_sec"] == 3.0
    assert captured_messages
    sys_msg = next(m["content"] for m in captured_messages[0] if m["role"] == "system")
    user_msg = next(m["content"] for m in captured_messages[0] if m["role"] == "user")
    assert "TYPE_GUIDANCE_BLOCK" in sys_msg
    assert marker in user_msg

    k1 = _mg_cache_key("d", "t", {}, width=1920, height=1080)
    k2 = _mg_cache_key("d", "t", {}, width=1080, height=1920)
    assert k1 != k2

    after_count = sum(1 for p in gen_dir.iterdir() if p.is_file())
    assert after_count == before_count == 11747


# ── B0.6 ───────────────────────────────────────────────────────


def test_b06_type_specs_loads_md_constraints_and_all_38_types() -> None:
    from clipwright.animation import type_specs

    specs = {s.id: s for s in type_specs.all_specs()}
    assert len(specs) >= 38
    types_dir = Path("clipwright/prompts/engine/templates/types")
    for md in types_dir.glob("*.md"):
        if md.stem == "_base":
            continue
        assert md.stem in specs, f"缺少注册类型 {md.stem}"
        assert specs[md.stem].prompt_version

    bar = specs["bar_chart"]
    assert bar.semantic_constraints != type_specs._GENERIC_CONSTRAINTS


def test_b06_ensure_motion_floor_no_opacity_zero_bug() -> None:
    from clipwright.animation.mg.type_generation import ensure_motion_floor
    from clipwright.animation.mg.validator import validate_mg_json

    static_mg = {
        "animation_id": "static_fade",
        "width": 1920,
        "height": 1080,
        "duration_sec": 3.0,
        "elements": [
            {
                "type": "text",
                "content": "静止标题",
                "x": "center",
                "y": "center",
                "font_size": 72,
                "font_color": "#ffffff",
                "keyframes": [
                    {"time": 0.0, "opacity": 0},
                    {"time": 0.3, "opacity": 1},
                    {"time": 3.0, "opacity": 1},
                ],
            }
        ],
    }
    fixed = ensure_motion_floor(static_mg, width=1920)
    kfs = fixed["elements"][0]["keyframes"]
    assert any(float(k.get("opacity", 0)) > 0 for k in kfs[1:])
    ok, errs = validate_mg_json(fixed, strict_endpoints=True)
    assert ok, errs

    # 已有合格 scale_y 主运动（柱状图）不得被粗暴覆盖
    bar_mg = {
        "animation_id": "bar_growth",
        "duration_sec": 3.0,
        "elements": [
            {
                "type": "shape",
                "shape": "rect",
                "x": 400,
                "y": 500,
                "width": 120,
                "height": 300,
                "background": "#38bdf8",
                "keyframes": [
                    {"time": 0.0, "opacity": 0, "scale_y": 0.0},
                    {"time": 0.8, "opacity": 1, "scale_y": 1.0},
                    {"time": 3.0, "opacity": 1, "scale_y": 1.0},
                ],
            }
        ],
    }
    preserved = ensure_motion_floor(bar_mg, width=1920)
    assert any("scale_y" in k for k in preserved["elements"][0]["keyframes"])


# ── B0.7 ───────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_b07_text_generation_and_style_fixes() -> None:
    from clipwright.animation.text_generation import generate_for_type
    from clipwright.animation.text_primitives import char_width
    from clipwright.animation.text_style import normalize_style, resolve_style_placeholders

    resolved_st = resolve_style_placeholders({"fill": "{accent}"}, {"accent": {"default": "#ff0000"}})
    assert resolved_st["fill"] == "#ff0000"
    st = normalize_style({"fill": resolved_st["fill"], "font_weight": 700})
    assert st["fill"] == "#ff0000"
    assert st["font_weight"] == "bold"
    assert char_width("A", 100) == pytest.approx(58.0)

    prompts_seen: list[str] = []
    valid_mg = {
        "animation_id": "text_hero",
        "duration_sec": 2.5,
        "width": 1080,
        "height": 1920,
        "text_animation": {
            "style": {"fill": "#ffffff", "position": "center"},
            "motion": {"type": "fade_in", "reveal_sec": 0.4},
            "display_sec": 2.5,
            "duration_reason": "短标题强调",
        },
        "elements": [
            {
                "type": "text",
                "content": "重点突出",
                "x": "center",
                "y": "center",
                "font_size": 72,
                "font_color": "#ffffff",
                "keyframes": [
                    {"time": 0.0, "opacity": 0, "translate_y": 24},
                    {"time": 0.4, "opacity": 1, "translate_y": 0},
                    {"time": 2.5, "opacity": 1, "translate_y": 0},
                ],
            }
        ],
    }
    bad_mg = copy.deepcopy(valid_mg)
    bad_mg["text_animation"]["duration_reason"] = ""  # 第 1 次触发语义错误重试

    class FakeTextLLM:
        def __init__(self) -> None:
            self.n = 0

        async def generate(self, messages, **kwargs):
            self.n += 1
            prompts_seen.append(messages[-1]["content"])
            payload = bad_mg if self.n == 1 else valid_mg
            return SimpleNamespace(
                success=True,
                content=f"<think>思考中</think>{json.dumps(payload, ensure_ascii=False)}",
            )

    from clipwright.animation.text_specs import TEXT_ANIM_SPECS
    spec_id = TEXT_ANIM_SPECS[0].id if TEXT_ANIM_SPECS else "kinetic_phrase"
    res = await generate_for_type(
        spec_id,
        text="重点突出",
        duration_s=2.5,
        llm=FakeTextLLM(),
        width=1080,
        height=1920,
        max_attempts=2,
    )
    assert res.ok is True, res
    assert len(prompts_seen) == 2
    assert "duration_reason" in prompts_seen[1]
    assert "1080" in prompts_seen[0] and "1920" in prompts_seen[0]


# ── B0.8 ───────────────────────────────────────────────────────


def test_b08_catalog_multiline_json_and_transition_no_hijack() -> None:
    from clipwright.animation.builtin import register_builtin_animations
    from clipwright.animation.catalog import AnimationCatalog

    register_builtin_animations()
    desc = (
        "开头介绍 【逻辑动画】comparison：\n"
        '{"left": "传统方案",\n "right": "新方案"}。\n'
        "【转场】dissolve：平滑切入下一幕"
    )
    markers = AnimationCatalog.parse_marker_from_description(desc)
    assert len(markers) >= 2
    assert markers[0]["type"] == "logic"
    assert markers[0]["payload"]["left"] == "传统方案"
    assert any(m["type"] == "transition" for m in markers)

    # 未知逻辑类型不得强行劫持成 text_fade_in
    unknown = AnimationCatalog.resolve_marker("未知逻辑图谱X", expected_type="logic")
    assert unknown["anim_id"] != "text_fade_in"


@pytest.mark.asyncio
async def test_b08_structure_and_edit_broll_and_internal_id_filter(tmp_path, monkeypatch) -> None:
    from clipwright.agents.animation_agent import AnimationAgent
    from clipwright.agents.edit_agent import EditAgent
    from clipwright.schema.agent import AgentContext, EditInput
    from clipwright.schema.timeline import Clip, ClipKind

    agent = EditAgent()
    async def fake_process_units(scene, candidate_clips, *args, **kwargs):
        return [
            {"seg_dur": 2.0, "processed_path": str(tmp_path / f"u{i}.mp4"), "asset": c, "is_pip": False}
            for i, c in enumerate(candidate_clips)
        ]

    monkeypatch.setattr(agent, "_process_scene_units", fake_process_units)
    monkeypatch.setattr(agent, "_is_narration_anchored", lambda ctx: True)
    monkeypatch.setattr(agent, "_llm_decide_edit_profile", AsyncMock(return_value=None))

    ctx = AgentContext(
        pipeline_id="p_b08",
        persona_id="default",
        category_plugin_id="knowledge",
        topic="算力增长",
    )
    edit_in = EditInput(
        context=ctx,
        script_skeleton={
            "scenes": [{
                "scene_id": "s1",
                "title": "核心观点",
                "keywords": ["算力", "增长"],
                "narration": "算力持续翻倍",
                "duration_sec": 6.0,
                "description": "【逻辑动画】data_impact：算力翻倍",
            }],
        },
        candidate_clips=[
            {"clip_id": "m1", "asset_id": "a1.mp4", "duration_sec": 2.0},
            {"clip_id": "m2", "asset_id": "a2.mp4", "duration_sec": 2.0},
            {"clip_id": "m3", "asset_id": "a3.mp4", "duration_sec": 2.0},
        ],
    )
    out = await agent.execute(edit_in, ctx)
    timeline = out.timeline
    assert timeline is not None
    v_track = timeline.tracks[0]
    with_marker = [c for c in v_track.clips if "【逻辑动画】" in str((c.metadata or {}).get("description") or "")]
    assert len(with_marker) == 1
    assert with_marker[0].metadata.get("scene_duration_sec") == pytest.approx(6.0, abs=0.1)
    assert with_marker[0].metadata.get("title") == "核心观点"
    assert with_marker[0].metadata.get("narration") == "算力持续翻倍"

    bad_clip = Clip(
        id="c_bad", kind=ClipKind.VIDEO, asset_id="a.mp4", track_id="t0",
        start_sec=0.0, duration_sec=3.0,
        metadata={"title": "v_0_1", "description": "画面描述"},
    )
    txt, src = AnimationAgent._extract_text_with_source(bad_clip, {"text": "v_12_3"})
    assert txt != "v_0_1" and txt != "v_12_3"


# ── B0.9 ───────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_b09_mg_dynamic_no_floor_short_clip_no_poison_and_batch_isolation(
    tmp_path, monkeypatch,
) -> None:
    from clipwright.agents.animation_agent import AnimationAgent
    from clipwright.animation import type_specs
    from clipwright.animation.mg import type_generation
    from clipwright.schema.timeline import Clip, ClipKind, Timeline, Track
    from clipwright.tool.animation_batch import GenerateMGBatchTool

    called_floor = {"n": 0}
    orig_floor = type_generation.enforce_motion_floor

    def spy_floor(*a, **kw):
        called_floor["n"] += 1
        return orig_floor(*a, **kw)

    monkeypatch.setattr(type_generation, "enforce_motion_floor", spy_floor)
    # _mg_dynamic 路径：不走 ensure_motion_floor
    agent = AnimationAgent()
    anim_track = Track(id="a0", name="动画", kind=ClipKind.ANIMATION, index=1)
    c_dyn = Clip(
        id="v0", kind=ClipKind.VIDEO, asset_id="v.mp4", track_id="t0",
        start_sec=0.0, duration_sec=4.0,
        metadata={"description": "【动画】核心增长", "mg_dynamic": True},
    )
    monkeypatch.setenv("CLIPWRIGHT_ANIMATION_AGENTIC_LOOP", "1")
    monkeypatch.setattr(agent, "_hyperframes_available", AsyncMock(return_value=True))
    monkeypatch.setattr(
        agent,
        "_generate_mg_via_agentic",
        AsyncMock(return_value={
            "success": True,
            "html": "<html></html>",
            "mg_def": {
                "animation_id": "dyn", "duration_sec": 4.0,
                "elements": [{"type": "text", "content": "核心", "keyframes": [{"time": 0, "opacity": 0}, {"time": 4, "opacity": 1}]}],
            },
        }),
    )
    await agent._handle_llm_mg(anim_track, c_dyn, "mg_dynamic", "动态MG", "核心增长", 4.0, {})
    assert called_floor["n"] == 0

    # 短片 (<0.45s) 不应毒害后续同内容长片的去重
    agent2 = AnimationAgent()
    anim_track2 = Track(id="a2", name="动画2", kind=ClipKind.ANIMATION, index=1)
    monkeypatch.setattr(agent2, "_hyperframes_available", AsyncMock(return_value=True))
    short_clip = Clip(id="cs", kind=ClipKind.VIDEO, asset_id="a", track_id="t0", start_sec=0.0, duration_sec=0.3)
    long_clip = Clip(id="cl", kind=ClipKind.VIDEO, asset_id="a", track_id="t0", start_sec=2.0, duration_sec=3.0)
    spec = type_specs.get_spec("bar_chart") or list(type_specs.all_specs().values())[0]
    gen_calls = {"n": 0}

    async def fake_gen_for_type(*a, **kw):
        gen_calls["n"] += 1
        return SimpleNamespace(
            ok=True,
            mg_def={"animation_id": "t", "duration_sec": 3.0, "elements": [{"type": "text", "content": "数据", "keyframes": [{"time": 0, "opacity": 0}, {"time": 3, "opacity": 1}]}]},
            html="<html></html>",
            method="typed_llm",
            type_id=spec.id,
            prompt_version="v1",
            issues=[],
            motion={"ok": True},
            readability_fix=[],
            raw={},
        )

    monkeypatch.setattr(type_generation, "generate_for_type", fake_gen_for_type)
    await agent2._handle_typed_animation(anim_track2, short_clip, spec.id, spec.name, "同样内容", 0.3, {})
    assert gen_calls["n"] == 0
    assert not getattr(agent2, "_anim_fingerprints", {})
    await agent2._handle_typed_animation(anim_track2, long_clip, spec.id, spec.name, "同样内容", 3.0, {})
    assert gen_calls["n"] == 1

    # no_xfade 时不添加 transition_in
    tl = Timeline(
        id="t_no_xf", width=1920, height=1080, fps=30.0, duration_sec=6.0,
        metadata={"no_xfade": True},
        tracks=[
            Track(id="v0", name="视频", kind=ClipKind.VIDEO, index=0, clips=[
                Clip(id="vc1", kind=ClipKind.VIDEO, asset_id="a.mp4", track_id="v0", start_sec=0, duration_sec=3.0),
                Clip(id="vc2", kind=ClipKind.VIDEO, asset_id="b.mp4", track_id="v0", start_sec=3.0, duration_sec=3.0),
            ]),
        ],
    )
    agent._handle_transition_animation(
        tl.tracks[0].clips[1], tl.tracks[0].clips[0], "dissolve", "叠化", no_xfade=True,
    )
    assert tl.tracks[0].clips[1].transition_in in (None, "", "hard_cut")

    # GenerateMGBatchTool 返回 html + params
    tool = GenerateMGBatchTool()
    monkeypatch.setattr(
        "clipwright.animation.mg.generator.MGGenerator.generate",
        AsyncMock(return_value={
            "success": True,
            "html": "<html><body>mg</body></html>",
            "method": "llm",
            "params": {"title": {"type": "string", "default": "A"}},
            "mg_def": {
                "animation_id": "b1",
                "width": 1920,
                "height": 1080,
                "duration_sec": 3.0,
                "params": {"title": {"type": "string", "default": "A"}},
                "elements": [
                    {
                        "type": "text",
                        "content": "{title}",
                        "x": "center",
                        "y": "center",
                        "font_size": 64,
                        "font_color": "#ffffff",
                        "keyframes": [{"time": 0.0, "opacity": 0}, {"time": 3.0, "opacity": 1}],
                    }
                ],
            },
        }),
    )
    batch_res = await tool.execute(
        items=[{"description": "展示A", "text_content": "A", "duration_s": 3.0}],
        workspace_root=str(tmp_path),
    )
    assert batch_res.status == "success", batch_res.error
    item0 = batch_res.output["items"][0]
    assert item0.get("html") and isinstance(item0.get("params"), dict)


# ── B0.10 ──────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_b010_plugins_no_hijack_and_text_motion_core() -> None:
    from clipwright.services.style_interpreter import StyleInterpreter
    from plugins.custom_style.main import CustomStylePlugin
    from plugins.lut_presets.main import LutPresetsPlugin
    from plugins.text_motion_core.providers.core import build_text_mgdef

    cs = CustomStylePlugin()
    lut = LutPresetsPlugin()
    assert await cs.interpret({"palette": ""}, {}) == {}
    assert await lut.interpret({"palette": ""}, {}) == {}

    synced = StyleInterpreter._sync_color_keys({"font_color": "#11aaee"})
    assert synced["text_color"] == "#11aaee" and synced["font_color"] == "#11aaee"

    mg = build_text_mgdef(
        {
            "animation_id": "tm_top",
            "elements": [
                {"type": "text", "content": "旧", "x": "center", "y": "center",
                 "keyframes": [{"time": 0, "opacity": 0}, {"time": 2, "opacity": 1}]},
                {"type": "text", "content": "副标题保留", "x": "center", "y": 400,
                 "keyframes": [{"time": 0, "opacity": 0}, {"time": 2, "opacity": 1}]},
            ],
        },
        text="主标题",
        style={"font_size": 60, "fill": "#ffffff", "position": "top"},
        motion={"type": "fade_in"},
        width=1920,
        height=1080,
        display_sec=2.0,
    )
    main_el = mg["elements"][0]
    assert isinstance(main_el["y"], (int, float))
    assert any(e.get("content") == "副标题保留" for e in mg["elements"])


# ── B0.11 ──────────────────────────────────────────────────────


def test_b011_gen_20261210_samples_rendered_cleanly(tmp_path) -> None:
    from PIL import Image
    from clipwright.animation.mg.layout import normalize_mg_layout
    from clipwright.animation.mg.validator import repair_mg_json
    from clipwright.animation.mg_renderer import MGRenderer

    img_dir = tmp_path / "assets folder"
    img_dir.mkdir(parents=True, exist_ok=True)
    img_file = img_dir / "icon test.png"
    Image.new("RGBA", (32, 32), (255, 80, 20, 255)).save(img_file)
    encoded_path = "assets%20folder/icon%20test.png"

    mg_sample = {
        "animation_id": "sample_20261210",
        "width": 1920,
        "height": 1080,
        "duration_sec": 4.1,
        "elements": [
            {
                "type": "shape",
                "id": "plate",
                "shape": "rect",
                "x": 180,
                "y": 300,
                "width": 1560,
                "height": 420,
                "radius": 24,
                "fill": "rgba(18,22,28,0.55)",
                "keyframes": [
                    {"time": 0.4, "opacity": 0, "height": 0},
                    {"time": 1.2, "opacity": 1, "height": 420},
                ],
            },
            {
                "type": "line",
                "x": "center",
                "y": 500,
                "width": 4,
                "height": 300,
                "color": "#38bdf8",
                "keyframes": [
                    {"time": 0.9, "opacity": 0},
                    {"time": 3.5, "opacity": 1},
                ],
            },
            {
                "type": "text",
                "content": "标题对比",
                "x": "center",
                "y": 330,
                "font_size": 72,
                "font_color": "#ffffff",
                "text_stroke": "2px #000000",
                "keyframes": [
                    {"time": 0.5, "opacity": 0, "translate_x": -20, "scale": 0.8},
                    {"time": 1.2, "opacity": 1, "translate_x": 0, "scale": 1.0},
                ],
            },
            {
                "type": "text",
                "content": "左侧方案",
                "x": 260,
                "y": 460,
                "font_size": 48,
                "font_color": "#e2e8f0",
                "keyframes": [{"time": 0.6, "opacity": 0}, {"time": 3.6, "opacity": 1}],
            },
            {
                "type": "text",
                "content": "右侧方案",
                "x": 1160,
                "y": 460,
                "font_size": 48,
                "font_color": "#e2e8f0",
                "keyframes": [{"time": 0.6, "opacity": 0}, {"time": 3.6, "opacity": 1}],
            },
            {
                "type": "image",
                "src": encoded_path,
                "x": 200,
                "y": 320,
                "width": 64,
                "height": 64,
                "keyframes": [{"time": 0.0, "opacity": 0}, {"time": 4.1, "opacity": 1}],
            },
        ],
    }
    repaired, _ = repair_mg_json(mg_sample)
    laid_out, _ = normalize_mg_layout(repaired)
    left_el = next(e for e in laid_out["elements"] if e.get("content") == "左侧方案")
    right_el = next(e for e in laid_out["elements"] if e.get("content") == "右侧方案")
    assert left_el["x"] != right_el["x"], "多文本卡片不得被合并居中到相同 x"

    html = MGRenderer.render(laid_out, base_dir=tmp_path)
    assert "-webkit-text-stroke:2px #000000;" in html
    assert "border-radius:24px;" in html
    assert "height:420px;" in html
    assert "0.0%{" in html and "100.0%{" in html
    assert "linear both" in html
    assert "translateX(-20px) scale(0.8)" in html
    assert "white-space:pre-wrap" in html
    assert "Microsoft YaHei" in html
    assert "width:max-content" in html
    assert "margin-left:-" not in html and "margin-top:-" not in html
    assert "data:image/png;base64," in html


def test_b011_hf_timeline_hides_out_of_window_preserving_100pct() -> None:
    from clipwright.animation.hf_timeline import timeline_script

    js = timeline_script()
    assert "data-duration" in js
    assert "visibility" in js
    assert "fullSpanMg" in js


def test_b011_spring_ode_and_motion_compiler_01_coords() -> None:
    from clipwright.animation.mg.validator import validate_mg_json
    from clipwright.animation.motion_compiler import compile_motion_spec
    from clipwright.animation.motion_interpolation import sample_spring
    from clipwright.animation.motion_spec import MotionSpec

    sp = sample_spring(64, 170, 18, 1)
    assert sp[0] == 0.0
    assert max(sp) > 1.0
    assert sp[-1] == pytest.approx(1.0)
    assert any(v > 0.1 for v in sp)

    stiff = sample_spring(64, 1000, 2, 0.2)
    assert all(abs(v) < 10.0 for v in stiff)

    spec = MotionSpec(
        canvas={"width": 1920, "height": 1080, "fps": 30},
        duration_sec=3.0,
        layers=[{
            "id": "t1",
            "type": "text",
            "content": "Hello World",
            "layout": {"x": 0.5, "y": 0.25},
            "style": {"font_size": 64, "color": "#ffffff"},
            "text_motion": {"unit": "word", "stagger": 0.12},
            "effects": [{"type": "blur", "radius": 4}],
            "keyframes": [
                {"time": 0.2, "opacity": 0, "translate_y": 20},
                {"time": 1.0, "opacity": 1, "translate_y": 0},
            ],
        }],
    )
    plan = compile_motion_spec(spec, width=1920, height=1080)
    els = [e for e in plan.mg_def["elements"] if e["type"] == "text"]
    assert len(els) == 2
    assert els[0]["y"] == pytest.approx(270.0)
    assert els[0]["x"] < els[1]["x"]
    assert all("filter" in e for e in els)
    ok, errs = validate_mg_json(plan.mg_def, strict_endpoints=True)
    assert ok, errs


# ── B0.12 ──────────────────────────────────────────────────────


def test_b012_xfade_transition_shift_ticks_and_two_clip_drift() -> None:
    from clipwright.services.render import (
        _has_active_xfade,
        _plan_gap_filled_segments,
        transition_shift_ticks,
    )
    from clipwright.utils.timebase import TICKS_PER_SECOND

    segs = [
        {"start_sec": 0.0, "duration_sec": 5.0},
        {"start_sec": 5.0, "duration_sec": 5.0, "transition_in": "dissolve", "transition_duration_sec": 1.0},
        {"start_sec": 10.0, "duration_sec": 5.0, "transition_in": "dissolve", "transition_duration_sec": 0.5},
    ]
    shifts = transition_shift_ticks(segs)
    assert shifts == [0, int(1.0 * TICKS_PER_SECOND), int(1.5 * TICKS_PER_SECOND)]
    assert _has_active_xfade(segs[:2]) is True

    gapped = _plan_gap_filled_segments([
        {"start_sec": 0.0, "duration_sec": 2.0},
        {"start_sec": 5.0, "duration_sec": 3.0},
    ])
    gap_seg = gapped[1][1]
    assert gap_seg["_is_gap"] is True
    assert gap_seg["transition_in"] is None
    assert gap_seg["transition_duration_sec"] == 0.0


@pytest.mark.asyncio
async def test_b012_render_video_rate_args_bt709_rgba_pad_and_rational_fps(tmp_path, monkeypatch) -> None:
    from clipwright.animation.hyperframes_renderer import HyperframesRenderer
    from clipwright.services import render as render_mod
    from clipwright.services.render import RenderService

    svc = RenderService(work_dir=str(tmp_path / "wd"))
    cmds: list[list[str]] = []

    def fake_ff(cmd, **kw):
        cmds.append(list(cmd))
        Path(cmd[-1]).write_bytes(b"\x00" * 4096)
        return SimpleNamespace(returncode=0, stdout=b"", stderr=b"")

    async def fake_async_ff(cmd, **kw):
        return fake_ff(cmd, **kw)

    monkeypatch.setattr(render_mod, "run_tracked_ff", fake_ff)
    monkeypatch.setattr(render_mod, "_is_valid_video", lambda p, **k: True)
    monkeypatch.setattr(svc, "_run_ff", fake_ff)
    monkeypatch.setattr(svc, "_ff", fake_async_ff)

    # Site 1: _apply_production_subtitles_and_chapters
    monkeypatch.setattr(
        render_mod,
        "resolve_subtitle_burn_style",
        AsyncMock(return_value={"ass_content": "[Script Info]\n[Events]\nDialogue: 0,0:00:00.00,0:00:01.00,Default,,0,0,0,,hi\n"}),
    )
    await svc._apply_production_subtitles_and_chapters(
        "in.mp4", {"segments": [{"start_sec": 0, "end_sec": 1, "text": "hi"}]}, "libx264", "ultrafast"
    )
    # Site 2: _apply_text_ass
    await svc._apply_text_ass(
        "in.mp4", [{"text": "你好", "start_sec": 0.0, "duration_sec": 1.0}], "libx264", "ultrafast"
    )
    # Site 3: _apply_text_concat_drawtext
    await svc._apply_text_concat_drawtext(
        "in.mp4", [{"text": "Hello", "start_sec": 0.0, "duration_sec": 1.0}], "libx264", "ultrafast"
    )
    # Site 4: _build_mg_chained_cmd
    chained_cmd = svc._build_mg_chained_cmd("in.mp4", [("m.mov", 1.0, 2.0)], 1920, 1080, str(tmp_path / "c.mp4"))
    cmds.append(chained_cmd)
    fc_chained = chained_cmd[chained_cmd.index("-filter_complex") + 1]
    assert "format=rgba" in fc_chained and "color=0x00000000" in fc_chained

    # Site 5: _apply_overlays
    pip = tmp_path / "pip.mp4"
    pip.write_bytes(b"\x00" * 128)
    await svc._apply_overlays("in.mp4", [{"source_path": str(pip), "start_sec": 0, "duration_sec": 1}], str(tmp_path / "ov.mp4"), 1920, 1080)

    # Site 6: HyperframesRenderer.render_overlay_on_video
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: SimpleNamespace(returncode=0, stdout="1", stderr=""))
    monkeypatch.setattr(render_mod, "_resolve_encoder", lambda: "libx264")
    HyperframesRenderer.render_overlay_on_video("a.mov", "b.mp4", str(tmp_path / "s6.mp4"), start_sec=1, duration_sec=2)

    # All 6 encode commands include video_rate_args and BT.709 tags
    assert len(cmds) >= 6
    for cmd in cmds[-6:]:
        assert any(flag in cmd for flag in ("-crf", "-cq", "-b:v")), cmd
        assert "-colorspace" in cmd and "bt709" in cmd, cmd

    # Fractional 29.97 -> 30000/1001
    svc._generate_fallback(2.0, 1920, 1080, 29.97, 0)
    assert "30000/1001" in cmds[-1]
    html_2997 = HyperframesRenderer._build_html(
        [{"text": "顶部提示", "start_sec": 0, "duration_sec": 2, "position": "top", "anim_class": "hf-slide-up"}],
        1920, 1080, 29.97,
    )
    assert 'data-fps="30000/1001"' in html_2997
    assert "hf-slide-up-nc" in html_2997
    assert 'data-anim-subtree="1"' in html_2997

    # mg_fastpath un-gated when Hyperframes unavailable
    monkeypatch.setattr(svc, "_hyperframes_available_async", AsyncMock(return_value=False))
    called_hf = {"n": 0}

    async def spy_hf(*a, **kw):
        called_hf["n"] += 1
        return "mg.mp4"

    monkeypatch.setattr(svc, "_apply_all_hyperframes", spy_hf)
    await svc._compose_video_stages("in.mp4", [], [{"mg_html": "<html/>", "mg_def": {"elements": []}}], [], "libx264", "ultrafast", 1920, 1080, 30.0)
    assert called_hf["n"] == 1


def test_b012_anim_scrim_and_narration_events() -> None:
    from PIL import Image
    from clipwright.schema.timeline import Clip, ClipKind, Timeline, Track
    from clipwright.services.anim_scrim import scrim_frame
    from clipwright.services.narration_events import (
        align_animations_to_nel,
        attach_nel_to_timeline,
        pick_nel_event,
    )

    # 1. Low-alpha frame-0 scaled smoothly (no full-strength flash)
    fade0 = Image.new("RGBA", (200, 100), (0, 0, 0, 0))
    for y in range(40, 60):
        for x in range(50, 150):
            fade0.putpixel((x, y), (255, 255, 255, 20))
    scrim0 = scrim_frame(fade0, alpha=0.62, grow=6, blur=0)
    assert scrim0.getpixel((100, 50))[3] <= 20

    # 2. Distant top & bottom text split into separate cards (middle remains transparent)
    split = Image.new("RGBA", (300, 300), (0, 0, 0, 0))
    for y in range(20, 40):
        for x in range(100, 200):
            split.putpixel((x, y), (255, 255, 255, 255))
    for y in range(250, 270):
        for x in range(100, 200):
            split.putpixel((x, y), (255, 255, 255, 255))
    scrim_split = scrim_frame(split, alpha=0.7, grow=4, blur=0)
    assert scrim_split.getpixel((150, 150))[3] == 0

    # 3. narration_events: dubbing=True + nearest tie + overlap guard
    nel = [
        {"t": 2.1, "type": "number", "payload": "10%"},
        {"t": 2.9, "type": "number", "payload": "90%"},
    ]
    picked = pick_nel_event(nel, 2.0, 5.0)
    assert picked is not None and picked["t"] == 2.1

    tl = Timeline(
        id="t_nel", width=1920, height=1080, fps=30, duration_sec=8.0,
        tracks=[
            Track(id="a", name="配音", kind=ClipKind.AUDIO, index=0, clips=[
                Clip(id="au1", kind=ClipKind.AUDIO, asset_id="dub.wav", track_id="a",
                     start_sec=0.0, duration_sec=6.0, metadata={"dubbing": True}),
            ]),
            Track(id="an", name="动画", kind=ClipKind.ANIMATION, index=1, clips=[
                Clip(id="m1", kind=ClipKind.ANIMATION, asset_id="", track_id="an",
                     start_sec=2.0, duration_sec=2.0, metadata={"renderer": "mg_hyperframes"}),
                Clip(id="m2", kind=ClipKind.ANIMATION, asset_id="", track_id="an",
                     start_sec=5.1, duration_sec=2.5, metadata={"renderer": "mg_hyperframes"}),
            ]),
        ],
    )
    attached = attach_nel_to_timeline(tl, [{"text": "增长 300%", "start_sec": 1.0, "end_sec": 4.0}], bpm=120.0)
    assert attached["track_id"] == "a"
    stats = align_animations_to_nel(tl)
    assert stats["aligned"] == 1
    m1, m2 = tl.tracks[1].clips[0], tl.tracks[1].clips[1]
    assert m1.start_sec + m1.duration_sec <= m2.start_sec + 1e-6


# ── B0.13 ──────────────────────────────────────────────────────


def test_b013_failure_ledger_resolves_on_new_sha_and_passing_inspect() -> None:
    from clipwright.animation.agentic.contracts import Failure, Observation
    from clipwright.animation.agentic.ledger import FailureLedger

    ledger = FailureLedger()
    ledger.add(Observation(
        tool="inspect_frames",
        status="failed",
        failures=(Failure("MG_VISUAL_BLOCKING", "layout", observed="overlap", evidence_ref="sha1"),),
        data={"evidence_sha": "sha1"},
    ))
    assert not ledger.can_final()

    # Unchanged sha revise_mg MUST NOT clear inspect_frames failure
    ledger.add(Observation(tool="revise_mg", status="ok", data={"mg_def": {"a": 1}, "evidence_sha": "sha1"}))
    assert not ledger.can_final()

    # New sha2 revise_mg resolves sha1 failures
    ledger.add(Observation(tool="revise_mg", status="ok", data={"mg_def": {"a": 2}, "evidence_sha": "sha2"}))
    assert ledger.can_final()

    # New blocking inspect on sha2 blocks again, passing inspect on sha2 clears it
    ledger.add(Observation(
        tool="inspect_frames",
        status="failed",
        failures=(Failure("MG_VISUAL_BLOCKING", "legibility", observed="low contrast", evidence_ref="sha2"),),
        data={"evidence_sha": "sha2"},
    ))
    assert not ledger.can_final()
    ledger.add(Observation(tool="inspect_frames", status="ok", data={"findings": [], "evidence_sha": "sha2"}))
    assert ledger.can_final()


@pytest.mark.asyncio
async def test_b013_revise_mg_renders_html_and_generate_mg_passes_background(monkeypatch) -> None:
    from clipwright.animation import agent_tool_impl

    valid_mg = {
        "animation_id": "rev1",
        "duration_sec": 3.0,
        "width": 1920,
        "height": 1080,
        "elements": [{
            "type": "text", "content": "修改后文字", "x": "center", "y": "center",
            "font_size": 72, "font_color": "#ffffff",
            "keyframes": [{"time": 0.0, "opacity": 0}, {"time": 3.0, "opacity": 1}],
        }],
    }

    class FakeLLM:
        async def generate(self, **kwargs):
            return SimpleNamespace(success=True, content=json.dumps(valid_mg, ensure_ascii=False))

    monkeypatch.setattr("clipwright.services.llm.LLMService", lambda: FakeLLM())
    rev = await agent_tool_impl.revise_mg(mg_def=valid_mg, findings=[{"severity": "blocking", "observation": "fix"}])
    assert rev["success"] is True
    assert rev["html"] and "修改后文字" in rev["html"]

    captured_gen_kw: dict = {}

    async def fake_gen(self, **kwargs):
        captured_gen_kw.update(kwargs)
        return {"success": True, "mg_def": copy.deepcopy(valid_mg), "html": "<html></html>"}

    monkeypatch.setattr("clipwright.animation.mg.generator.MGGenerator.generate", fake_gen)
    gen_res = await agent_tool_impl.generate_mg(
        description="纯色底板",
        allow_opaque_background=True,
        background_mode="color",
        background_value="#123456",
        duration_s=4.5,
    )
    assert captured_gen_kw["allow_opaque_background"] is True
    assert captured_gen_kw["duration_s"] == 4.5
    assert gen_res["mg_def"]["style"]["background"] == "#123456"
    assert gen_res["background_decision"]["value"] == "#123456"


@pytest.mark.asyncio
async def test_b013_capture_preview_frames_scaling_viewport_and_json_resilience(tmp_path, monkeypatch) -> None:
    from clipwright.animation import agent_tool_impl
    from clipwright.animation.agentic import frames as frames_mod
    from clipwright.animation.agentic_runtime import AnimationAgentRuntime

    html_file = tmp_path / "p.html"
    html_file.write_text('<html data-width="1080" data-height="1920"><div id="root" data-duration="4.0"></div></html>', encoding="utf-8")

    captured: dict = {}

    def fake_capture(html_path, times, out_dir=None, background="#111111", width=None, height=None):
        from PIL import Image
        captured["times"] = list(times)
        captured["width"] = width
        captured["height"] = height
        result = []
        for idx, _t in enumerate(times):
            frame = tmp_path / f"f0_{idx}.png"
            Image.new("RGBA", (16, 16), (20, 40, 60, 255)).save(frame)
            result.append(frame)
        return result

    monkeypatch.setattr(frames_mod, "capture_frames", fake_capture)
    res = await agent_tool_impl.capture_preview_frames(
        html_path=str(html_file),
        times=[0, 0.25, 0.5, 0.75, 1.0],
        duration_sec=4.0,
        width=1080,
        height=1920,
    )
    assert res["success"] is True
    assert captured["times"] == [0.0, 1.0, 2.0, 3.0, 4.0]
    assert (captured["width"], captured["height"]) == (1080, 1920)

    png = tmp_path / "f.png"
    png.write_bytes(base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+ip1sAAAAASUVORK5CYII="))

    class BadVLM:
        async def generate(self, **kwargs):
            return SimpleNamespace(success=True, content="<think>{broken</think>not json")

    monkeypatch.setattr("clipwright.services.llm.LLMService", lambda: BadVLM())
    insp = await frames_mod.inspect_frames([png], "check")
    assert insp["findings"] == [] and "error" in insp

    class BadToolLLM:
        async def generate(self, **kwargs):
            return SimpleNamespace(
                tool_calls=[SimpleNamespace(name="qa_mg", arguments="null")],
                content="<think>{bad}</think>",
            )

    act = await AnimationAgentRuntime().decide_with_llm(BadToolLLM(), "goal", [])
    assert act.kind == "tool" and act.name == "generate_mg"


def test_b013_workspace_tools_image_luma_dominant_and_edge_cases(tmp_path) -> None:
    from PIL import Image
    from clipwright.animation.agentic.workspace_tools import read_file, workspace_tree

    (tmp_path / "nested").mkdir()
    Image.new("RGBA", (60, 60), (255, 0, 0, 255)).save(tmp_path / "red.png")
    Image.new("RGBA", (1, 1), (255, 255, 255, 255)).save(tmp_path / "tiny.png")
    Image.new("RGBA", (30, 30), (0, 0, 0, 0)).save(tmp_path / "empty.png")
    Image.new("RGBA", (16, 16), (0, 255, 0, 255)).save(tmp_path / "nested" / "sub.png")
    (tmp_path / "bad.png").write_bytes(b"not a png")

    tree = workspace_tree(str(tmp_path))
    assert tree["success"] is True
    listed = {e["path"] for e in tree["entries"]}
    assert {"red.png", "tiny.png", "empty.png", "nested/sub.png", "bad.png"} <= listed

    png_tree = workspace_tree(str(tmp_path), glob="**/*.png")
    assert {e["path"] for e in png_tree["entries"]} == {
        "red.png", "tiny.png", "empty.png", "nested/sub.png", "bad.png",
    }

    missing = read_file(str(tmp_path), "does_not_exist.txt")
    assert missing["success"] is False and "not found" in missing["error"].lower()

    corrupt = read_file(str(tmp_path), "bad.png", mode="image")
    assert corrupt["success"] is False and "error" in corrupt

    red = read_file(str(tmp_path), "red.png", mode="image")
    assert red["success"] is True
    assert red["width"] == 60 and red["height"] == 60
    assert red["dominant_colors"] == ["#ff0000"]
    assert len(red["luma_grid"]) == 3 and all(len(r) == 3 for r in red["luma_grid"])
    assert 0.15 < red["luminance"] < 0.30

    tiny = read_file(str(tmp_path), "tiny.png", mode="image")
    assert tiny["success"] is True and tiny["luminance"] == pytest.approx(1.0, abs=0.01)

    empty = read_file(str(tmp_path), "empty.png", mode="image")
    assert empty["success"] is True and empty["is_transparent"] is True and empty["dominant_colors"] == []


def test_b011_sample_path_line_polyline_and_compile_endpoints() -> None:
    from clipwright.animation.mg.validator import validate_mg_json
    from clipwright.animation.motion_compiler import compile_motion_spec
    from clipwright.animation.motion_interpolation import sample_path
    from clipwright.animation.motion_spec import MotionSpec

    pts2 = [{"x": 0.2, "y": 0.5}, {"x": 0.8, "y": 0.3}]
    pts3 = [{"x": 0.1, "y": 0.1}, {"x": 0.5, "y": 0.9}, {"x": 0.9, "y": 0.2}]
    assert sample_path("line", pts2, 1.0) == pytest.approx((0.8, 0.3))
    assert sample_path("polyline", pts3, 1.0) == pytest.approx((0.9, 0.2))
    assert sample_path("circle", [{"x": 0.4, "y": 0.6}], 1.0) == pytest.approx((0.4, 0.6))

    for ptype, pts in (("line", pts2), ("polyline", pts3)):
        spec = MotionSpec.model_validate({
            "duration_sec": 2.0,
            "layers": [{
                "id": "t",
                "type": "text",
                "content": "PathTest",
                "motion_path": {"type": ptype, "points": pts},
                "keyframes": [{"time": 0, "opacity": 0}, {"time": 1, "opacity": 1}],
            }],
        })
        plan = compile_motion_spec(spec)
        kfs = plan.mg_def["elements"][0]["keyframes"]
        assert kfs[-1]["time"] == pytest.approx(2.0)
        ok, errs = validate_mg_json(plan.mg_def, strict_endpoints=True)
        assert ok, errs


def test_b011_mg_renderer_css_px_covers_position_transform_blur_clip_inset() -> None:
    from clipwright.animation.mg_renderer import MGRenderer

    mg = {
        "duration_sec": 2.0,
        "elements": [{
            "type": "text",
            "content": "UnitCheck",
            "x": "100px",
            "y": "200px",
            "keyframes": [
                {
                    "time": 0.0,
                    "perspective": "800px",
                    "translate_x": "10px",
                    "translate_y": "20%",
                    "translate_z": "5px",
                    "blur": "2px",
                    "clip_inset": ["10px", "5%", "0", 0],
                },
                {
                    "time": 2.0,
                    "translate_x": "50%",
                    "blur": 0,
                },
            ],
        }],
    }
    html = MGRenderer.render(mg)
    assert "pxpx" not in html and "%px" not in html
    assert "left:100px;top:200px;" in html
    assert "perspective(800px)" in html
    assert "translateX(10px)" in html
    assert "translateY(20%)" in html
    assert "translateZ(5px)" in html
    assert "translateX(50%)" in html
    assert "filter:blur(2px);" in html
    assert "filter:blur(0px);" in html
    assert "clip-path:inset(10px 5% 0px 0px);" in html


def test_b012_transition_duration_none_and_short_hard_cut_alignment() -> None:
    from clipwright.services.render import (
        RenderService,
        _has_active_xfade,
        transition_shift_ticks,
    )

    segs = [
        {"start_sec": 0.0, "duration_sec": 3.0},
        {"start_sec": 3.0, "duration_sec": 3.0, "transition_in": "dissolve", "transition_duration_sec": None},
    ]
    assert _has_active_xfade(segs) is True
    assert transition_shift_ticks(segs) == [0, 48_000]
    assert RenderService.expected_output_duration(6.0, segs, transitions_applied=True) == pytest.approx(5.6)

    mixed = [
        {"start_sec": 0.0, "duration_sec": 4.0},
        {"start_sec": 4.0, "duration_sec": 4.0, "transition_in": "dissolve", "transition_duration_sec": 0.5},
        {"start_sec": 8.0, "duration_sec": 4.0, "transition_in": "dissolve", "transition_duration_sec": 0.1},
        {"start_sec": 12.0, "duration_sec": 4.0, "transition_in": "none", "transition_duration_sec": None},
        {"start_sec": 16.0, "duration_sec": 4.0, "transition_in": "cut", "transition_duration_sec": 0.5},
    ]
    assert transition_shift_ticks(mixed) == [0, 60_000, 60_000, 60_000, 60_000]
    assert RenderService.expected_output_duration(20.0, mixed, transitions_applied=True) == pytest.approx(19.5)


def test_b012_extend_element_keyframes_tight_fade_and_nested_properties() -> None:
    from clipwright.animation.mg.layout import _extend_element_keyframes

    tight = {
        "keyframes": [
            {"time": 0.0, "opacity": 0},
            {"time": 0.3, "opacity": 1},
            {"time": 1.975, "opacity": 1},
            {"time": 1.98, "opacity": 1},
            {"time": 2.0, "opacity": 0},
        ]
    }
    _extend_element_keyframes(tight, 2.0, 2.02)
    times = [k["time"] for k in tight["keyframes"]]
    assert times[-1] == pytest.approx(2.02)
    assert all(times[i] < times[i + 1] for i in range(len(times) - 1)), times

    nested_hold = {
        "keyframes": [
            {"time": 0.0, "properties": {"opacity": 0}},
            {"time": 0.4, "properties": {"opacity": 1}},
            {"time": 1.6, "properties": {"opacity": 1}},
            {"time": 2.0, "properties": {"opacity": 0}},
        ]
    }
    _extend_element_keyframes(nested_hold, 2.0, 4.0)
    assert [k["time"] for k in nested_hold["keyframes"]] == [0.0, 0.4, 3.6, 4.0]
    assert nested_hold["keyframes"][2]["properties"]["opacity"] == 1
    assert nested_hold["keyframes"][3]["properties"]["opacity"] == 0

    nested_clone = {
        "keyframes": [
            {"time": 0.0, "properties": {"opacity": 0}},
            {"time": 0.4, "properties": {"opacity": 1}},
            {"time": 2.0, "properties": {"opacity": 0}},
        ]
    }
    _extend_element_keyframes(nested_clone, 2.0, 4.0)
    assert [k["time"] for k in nested_clone["keyframes"]] == [0.0, 0.4, 2.4, 4.0]
    assert nested_clone["keyframes"][1]["properties"] is not nested_clone["keyframes"][2]["properties"]


def test_b013_failure_ledger_clear_resolved_findings_and_multi_sha_same_fp() -> None:
    from clipwright.animation.agentic.contracts import Failure, Observation
    from clipwright.animation.agentic.ledger import FailureLedger

    # 1. Findings-only inspect_frames failure must not be stripped by clear_resolved()
    ledger_findings = FailureLedger()
    ledger_findings.add(Observation(
        tool="inspect_frames",
        status="ok",
        failures=(),
        data={"evidence_sha": "s1", "findings": [{"severity": "blocking", "category": "layout", "observation": "clipped"}]},
    ))
    assert len(ledger_findings.unresolved()) == 1 and not ledger_findings.can_final()
    assert ledger_findings.clear_resolved() == 0
    assert len(ledger_findings.unresolved()) == 1 and not ledger_findings.can_final()

    # 2. Same fingerprint across resolved sha1 and unresolved sha2 must not resurrect sha1
    ledger_sha = FailureLedger()
    f_dup = Failure("MG_VISUAL_BLOCKING", "layout", observed="overlap")
    ledger_sha.add(Observation(tool="inspect_frames", status="failed", failures=(f_dup,), data={"evidence_sha": "sha1"}))
    ledger_sha.add(Observation(tool="revise_mg", status="ok", data={"mg_def": {"v": 2}, "evidence_sha": "sha2"}))
    ledger_sha.add(Observation(tool="inspect_frames", status="failed", failures=(f_dup,), data={"evidence_sha": "sha2"}))
    before = ledger_sha.unresolved()
    removed = ledger_sha.clear_resolved()
    after = ledger_sha.unresolved()
    assert removed == 2
    assert len(before) == 1 and len(after) == 1
    assert len(ledger_sha.observations) == 1
    assert ledger_sha.observations[0].data["evidence_sha"] == "sha2"
    assert after == before
    roundtrip = FailureLedger.from_dict(ledger_sha.to_dict())
    assert roundtrip.unresolved() == before

    # 3. Partial resolution of a multi-failure observation keeps its resolving observation
    ledger_partial = FailureLedger()
    f1 = Failure("MG_VISUAL_BLOCKING", "layout", observed="a")
    f2 = Failure("MG_VISUAL_BLOCKING", "legibility", observed="b")
    ledger_partial.add(Observation(tool="inspect_frames", status="failed", failures=(f1, f2), data={"evidence_sha": "sha1"}))
    ledger_partial.add(Observation(tool="_resolve", status="ok", data={"resolved_fingerprints": [f1.fingerprint()]}))
    ledger_partial.add(Observation(tool="inspect_frames", status="ok", data={"evidence_sha": "sha9"}))
    assert [f.observed for f in ledger_partial.unresolved()] == ["b"]
    assert ledger_partial.clear_resolved() == 1
    assert [f.observed for f in ledger_partial.unresolved()] == ["b"]


@pytest.mark.asyncio
async def test_b013_capture_preview_frames_parses_data_duration_after_large_style(tmp_path, monkeypatch) -> None:
    from clipwright.animation import agent_tool_impl
    from clipwright.animation.agentic import frames as frames_mod

    html_file = tmp_path / "large_style.html"
    big_css = "/* " + ("a" * 9500) + " */"
    html_file.write_text(
        f'<html data-width="1080" data-height="1920"><head><style>{big_css}</style></head>'
        f'<body><div id="root" data-duration="6.0"></div></body></html>',
        encoding="utf-8",
    )
    captured: dict = {}

    def fake_capture(html_path, times, out_dir=None, background="#111111", width=None, height=None):
        from PIL import Image
        captured["times"] = list(times)
        result = []
        for idx, _t in enumerate(times):
            frame = tmp_path / f"large_style_{idx}.png"
            Image.new("RGBA", (16, 16), (20, 40, 60, 255)).save(frame)
            result.append(frame)
        return result

    monkeypatch.setattr(frames_mod, "capture_frames", fake_capture)
    res = await agent_tool_impl.capture_preview_frames(
        html_path=str(html_file),
        times=[0, 0.5, 1.0],
    )
    assert res["success"] is True
    assert res["duration_sec"] == pytest.approx(6.0)
    assert captured["times"] == [0.0, 3.0, 6.0]

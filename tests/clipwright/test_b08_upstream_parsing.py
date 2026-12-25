"""B0.8 上游解析与元数据透传单元测试。

覆盖：
1. StructureAgent: _annotate_segments 保留完整 system_prompt / extra_context / 长段与动画指南、
   解除“每段必含动画”、_enrich_scene_animations 传入口播、_ensure_outro_animation 附真实文案、
   _strip_opening_animation_markers 多行 JSON 与 【转场】、覆盖度兜底顺序。
2. AnimationCatalog: 多行 JSON、尾随句号、同行多标记、【转场】、不把未命中逻辑/转场改写为 text_fade_in。
3. EditAgent: 多段 B-roll 与 split_to_ceiling 仅挂载一次标记、写入 scene_duration_sec、透传 title/keywords/narration。
4. AnimationAgent: _extract_text_with_source 过滤 v_\\d+_\\d+、消费 payload["data"] 与 payload["style"]。
"""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import pytest

from clipwright.agents.animation_agent import AnimationAgent
from clipwright.agents.edit_agent import EditAgent
from clipwright.agents.structure_agent import StructureAgent
from clipwright.animation.builtin import register_builtin_animations
from clipwright.animation.catalog import AnimationCatalog
from clipwright.schema.agent import AgentContext, AgentDecision, EditInput, StructureInput
from clipwright.schema.timeline import Clip, ClipKind, Track


@pytest.fixture(autouse=True)
def _builtins() -> None:
    register_builtin_animations()


# ── 1. StructureAgent ────────────────────────────────────────────────────────


def test_annotate_segments_preserves_prompts_and_no_forced_marker() -> None:
    captured: dict = {}

    class _FakeLLM:
        async def structured_output(self, **kwargs):  # noqa: ANN003
            captured.update(kwargs)
            return {
                "scenes": [
                    {"index": 0, "title": "第一段", "description": "纯口播画面", "keywords": ["k1"]},
                    {"index": 1, "title": "第二段", "description": "图表 【文字动画】淡入：核心", "keywords": ["k2"]},
                ]
            }

    agent = StructureAgent.__new__(StructureAgent)
    agent._llm = _FakeLLM()
    agent.timeout_sec = 30

    long_seg = "甲" * 160 + "，这是超长段落结尾。"
    sys_prompt = "PERSONA_RULE_MARKER_" + ("X" * 200)
    extra_ctx = "BRIEF_CONSTRAINT_MARKER_必须黑底红字"
    ctx = AgentContext(
        pipeline_id="p_b08", persona_id="Zam", category_plugin_id="knowledge_longform",
        topic="测试", extra_params={},
    )

    scenes = asyncio.run(
        agent._annotate_segments([long_seg, "第二段内容"], sys_prompt, ctx, 20.0, extra_context=extra_ctx)
    )
    assert len(scenes) == 2
    assert sys_prompt in captured["system_prompt"]
    assert "必须包含一个动画标记" not in captured["system_prompt"]
    assert "必须包含一个动画标记" not in captured["user_prompt"]
    assert long_seg in captured["user_prompt"]  # 不再被 [:120] 截断
    assert extra_ctx in captured["user_prompt"]
    # anim_guide 不再被 [:1500] 腰斩（包含完整尾部）
    assert "list_animations" in captured["system_prompt"]


def test_enrich_scene_animations_passes_voiceover_script() -> None:
    captured: dict = {}

    class _FakeLLM:
        async def structured_output(self, **kwargs):  # noqa: ANN003
            captured.update(kwargs)
            return {"markers": []}

    agent = StructureAgent()
    agent._llm = _FakeLLM()  # type: ignore[assignment]
    scenes = [{
        "title": "论据一",
        "description": "讲解数据趋势",
        "voiceover_script": "2024 年营收同比暴涨 180%，远超行业均值。",
        "duration_sec": 6.0,
    }]
    ctx = AgentContext(pipeline_id="p_vo", persona_id="", category_plugin_id="", topic="t")
    asyncio.run(agent._enrich_scene_animations(scenes, ctx))
    assert "2024 年营收同比暴涨 180%" in captured["user_prompt"]


def test_ensure_outro_animation_appends_real_copy() -> None:
    scenes = [
        {"title": "开场", "description": "开场口播", "duration_sec": 5.0},
        {
            "title": "场景 2",
            "description": "总结画面",
            "voiceover_script": "归根结底，效率决定上限。感谢大家观看。",
            "duration_sec": 5.0,
        },
    ]
    idx = StructureAgent._ensure_outro_animation(scenes, "knowledge_longform")
    assert idx == 1
    desc = scenes[-1]["description"]
    assert "【文字动画】text_fade_in：" in desc
    markers = AnimationCatalog.parse_marker_from_description(desc)
    assert markers and markers[0].get("text")
    assert "效率决定上限" in markers[0]["text"]


def test_strip_opening_handles_multiline_json_and_transition() -> None:
    multiline = (
        '开场引入 【逻辑动画】mg_dynamic:{\n'
        '  "description": "开场图",\n'
        '  "text": "A|B"\n'
        '}\n'
        '【转场】左推\n'
        '后续正常画面说明'
    )
    scenes = [{"title": "开场", "description": multiline, "duration_sec": 5.0}]
    out = StructureAgent._strip_opening_animation_markers(scenes, "knowledge_longform")
    assert "【逻辑动画】" not in out[0]["description"]
    assert "mg_dynamic" not in out[0]["description"]
    assert "【转场】" not in out[0]["description"]
    assert "开场引入" in out[0]["description"]
    assert "后续正常画面说明" in out[0]["description"]


def test_coverage_fallback_runs_before_enrichment_and_opening_strip(monkeypatch) -> None:
    from clipwright.config import settings

    monkeypatch.setattr(settings, "llm_api_key", "fake-key")
    agent = StructureAgent()

    # 覆盖 _enrich_scene_animations 记录调用顺序与标记注入
    enrich_calls: list[int] = []

    async def _fake_enrich(scenes, ctx):  # noqa: ANN001
        enrich_calls.append(len(scenes))
        for i, s in enumerate(scenes):
            s["description"] = f"{s.get('description', '')} 【文字动画】淡入：第{i}段重点"
        return scenes

    agent._enrich_scene_animations = _fake_enrich  # type: ignore[method-assign]
    monkeypatch.setattr(agent, "_build_system_prompt", lambda *a, **kw: "sys")

    class _FakeLLMClient:
        last_usage = None

        async def structured_output(self, **kwargs):  # noqa: ANN003
            return {
                "scenes": [{
                    "index": 0, "title": "残缺", "description": "只有一句",
                    "keywords": ["k"],
                }]
            }

        async def with_tools(self, *args, **kwargs):  # noqa: ANN002, ANN003
            return SimpleNamespace(
                content=json.dumps({
                    "scenes": [{
                        "title": "残缺", "description": "只有一句", "duration_sec": 3.0,
                        "keywords": ["k"], "voiceover_script": "第一段开场。",
                    }]
                }, ensure_ascii=False),
                tool_calls=[],
                usage=None,
            )

    agent._llm = _FakeLLMClient()  # type: ignore[assignment]
    # 使用 3 段长文稿（< _SEGMENT_ANNOTATE_MIN=4 走一次性生成 → 覆盖度不足触发兜底切分）
    long_script = "\n".join(
        f"第{i}段独立口播内容，包含足够多的文字以保证覆盖度远低于接受阈值。" * 3
        for i in range(3)
    )
    ctx = AgentContext(
        pipeline_id="p_cov_order",
        persona_id="",
        category_plugin_id="knowledge_longform",
        topic="测试主题",
        extra_params={
            "video_mode": "voiceover",
            "script_text": long_script,
            "audio_duration_sec": 30.0,
        },
    )
    out = asyncio.run(agent.execute(StructureInput(context=ctx), ctx))
    assert out.decision == AgentDecision.PASS
    assert len(out.scenes) >= 3
    assert enrich_calls and enrich_calls[0] >= 3
    # 开场 scene 0 被剥离，中段场景保留丰富后的动画标记
    assert "【文字动画】" not in out.scenes[0]["description"]
    assert any("【文字动画】" in s["description"] for s in out.scenes[1:])


# ── 2. AnimationCatalog ──────────────────────────────────────────────────────


def test_catalog_multiline_json_and_trailing_punctuation() -> None:
    desc = (
        '【逻辑动画】mg_dynamic:{\n'
        '  "description": "多行柱状图",\n'
        '  "text": "2023|2024|2025",\n'
        '  "data": {"values": [10, 20, 30]},\n'
        '  "style": "tech_dark"\n'
        '}。后面还有正常解说文字'
    )
    markers = AnimationCatalog.parse_marker_from_description(desc)
    assert len(markers) == 1
    m = markers[0]
    assert m["type"] == "logic"
    assert m["anim_id"] == "mg_dynamic"
    assert m["text"] == "2023|2024|2025"
    assert m["data"] == {"values": [10, 20, 30]}
    assert m["style"] == "tech_dark"


def test_catalog_same_line_multi_markers_no_swallow() -> None:
    desc1 = '【逻辑动画】mg_dynamic:{"description":"图","text":"A|B"} 【文字动画】淡入：重点结论'
    m1 = AnimationCatalog.parse_marker_from_description(desc1)
    assert len(m1) == 2
    assert m1[0]["anim_id"] == "mg_dynamic" and m1[0]["text"] == "A|B"
    assert m1[1]["type"] == "text" and m1[1]["text"] == "重点结论"

    desc2 = "【文字动画】淡入：第一个 【文字动画】打字：第二个"
    m2 = AnimationCatalog.parse_marker_from_description(desc2)
    assert len(m2) == 2
    assert m2[0]["text"] == "第一个"
    assert m2[1]["text"] == "第二个"


def test_catalog_transition_short_tag_and_legacy_mixed() -> None:
    m_trans = AnimationCatalog.parse_marker_from_description("【转场】左推")
    assert len(m_trans) == 1
    assert m_trans[0]["type"] == "transition"
    assert m_trans[0]["anim_id"] == "push_left"

    m_mix = AnimationCatalog.parse_marker_from_description("【动画】淡入：标题 【转场】左推")
    assert len(m_mix) == 2
    assert m_mix[0]["type"] == "text" and m_mix[0]["text"] == "标题"
    assert m_mix[1]["type"] == "transition" and m_mix[1]["anim_id"] == "push_left"


def test_catalog_unmatched_logic_and_transition_never_hijacked_to_text_fade_in() -> None:
    m_logic = AnimationCatalog.parse_marker_from_description("【逻辑动画】不存在的逻辑图：A→B")
    assert len(m_logic) == 1
    assert m_logic[0]["type"] == "logic"
    assert m_logic[0]["anim_id"] == "mg_dynamic"

    m_trans = AnimationCatalog.parse_marker_from_description("【转场】未知转场方式")
    assert len(m_trans) == 1
    assert m_trans[0]["type"] == "transition"
    assert m_trans[0]["anim_id"] == "crossfade"

    legacy = AnimationCatalog.resolve_marker("不存在的动画")
    assert legacy["type"] == "text"
    assert legacy["anim_id"] == "text_fade_in"


# ── 3. EditAgent ─────────────────────────────────────────────────────────────


def test_edit_agent_mounts_marker_once_per_scene_and_passes_metadata(monkeypatch) -> None:
    from clipwright.config import settings
    from clipwright.tool.registry import ToolRegistry

    monkeypatch.setattr(settings, "llm_api_key", "")

    async def _fake_exec(name, **kwargs):  # noqa: ANN001, ANN003
        if name == "video_trim":
            return SimpleNamespace(status="success", output={"output_path": kwargs.get("output_path", "")})
        return SimpleNamespace(status="success", output={})

    monkeypatch.setattr(ToolRegistry, "execute", staticmethod(_fake_exec))
    monkeypatch.setattr(
        "clipwright.category.registry.CategoryRegistry.get",
        staticmethod(lambda _pid: None),
        raising=False,
    )

    # 强制单场景切分出多个 B-roll 单元
    agent = EditAgent()

    async def _fake_process(*args, **kwargs):  # noqa: ANN002, ANN003
        return [
            {"asset": {"asset_id": "a1", "title": "素材1", "duration_sec": 2.0}, "seg_dur": 2.0, "processed_path": "p1.mp4", "is_pip": False, "placeholder_note": ""},
            {"asset": {"asset_id": "a2", "title": "素材2", "duration_sec": 2.0}, "seg_dur": 2.0, "processed_path": "p2.mp4", "is_pip": False, "placeholder_note": ""},
        ]

    agent._process_scene_units = _fake_process  # type: ignore[method-assign]
    ctx = AgentContext(
        pipeline_id="p_edit_b08",
        persona_id="",
        category_plugin_id="",
        topic="测试",
        extra_params={"video_mode": "voiceover", "disable_shot_rhythm": True},
    )
    inp = EditInput(
        context=ctx,
        script_skeleton={
            "scenes": [{
                "title": "核心结论",
                "description": "展示增长对比 【文字动画】淡入：核心增长",
                "duration_sec": 4.0,
                "keywords": ["增长", "对比"],
                "voiceover_script": "今年整体增长超过两倍。",
            }]
        },
        candidate_clips=[
            {"asset_id": "a1", "title": "素材1", "duration_sec": 2.0},
            {"asset_id": "a2", "title": "素材2", "duration_sec": 2.0},
        ],
    )
    out = asyncio.run(agent.execute(inp, ctx))
    assert out.timeline is not None
    vid_track = next(t for t in out.timeline.tracks if str(t.kind) == "video")
    assert len(vid_track.clips) == 2
    c0, c1 = vid_track.clips
    assert "【文字动画】" in c0.metadata.get("description", "")
    assert "description" not in c1.metadata
    assert c0.metadata.get("scene_duration_sec") == pytest.approx(4.0, abs=0.05)
    for c in (c0, c1):
        assert c.metadata.get("title") == "核心结论"
        assert c.metadata.get("keywords") == ["增长", "对比"]
        assert c.metadata.get("narration") == "今年整体增长超过两倍。"


# ── 4. AnimationAgent ────────────────────────────────────────────────────────


def test_extract_text_with_source_filters_internal_clip_labels() -> None:
    clip_internal = Clip(
        id="c1", kind=ClipKind.VIDEO, asset_id="a1", track_id="t1",
        start_sec=0.0, duration_sec=3.0,
        metadata={"label": "v_3_12", "title": "场景标题"},
    )
    txt, src = AnimationAgent._extract_text_with_source(clip_internal, {})
    assert txt == "场景标题"
    assert src == "metadata"

    clip_only_internal = Clip(
        id="c2", kind=ClipKind.VIDEO, asset_id="a1", track_id="t1",
        start_sec=0.0, duration_sec=3.0,
        metadata={"label": "v_0_1"},
    )
    txt2, src2 = AnimationAgent._extract_text_with_source(clip_only_internal, {})
    assert txt2 == ""
    assert src2 == ""

    # 非内部代号的真实 label（>50 字）仍保留用于 caption routing
    long_label = "这是一段很长的真实口播字幕内容，超过五十个字符用于验证字幕路由兼容不被破坏，确保原有测试全部通过。"
    clip_real = Clip(
        id="c3", kind=ClipKind.VIDEO, asset_id="a1", track_id="t1",
        start_sec=0.0, duration_sec=3.0,
        metadata={"label": long_label},
    )
    txt3, src3 = AnimationAgent._extract_text_with_source(clip_real, {})
    assert txt3 == long_label
    assert src3 == "metadata"


def test_animation_agent_consumes_payload_data_and_style(monkeypatch) -> None:
    from clipwright.animation.hyperframes_renderer import HyperframesRenderer
    from clipwright.animation.type_specs import all_specs

    async def _true(*_a, **_kw):
        return True

    monkeypatch.setattr(HyperframesRenderer, "await_available", staticmethod(_true))

    # 1) _handle_llm_mg
    captured_llm: dict = {}

    class _FakeGen:
        async def generate(self, **kwargs):  # noqa: ANN003
            captured_llm.update(kwargs)
            return {
                "success": True,
                "method": "llm",
                "html": "<html>ok</html>",
                "mg_def": {"duration_sec": 3.0, "elements": []},
            }

    monkeypatch.setattr("clipwright.animation.mg.MGGenerator", lambda: _FakeGen())

    agent = AnimationAgent()
    agent._tl_width, agent._tl_height, agent._tl_fps = 1920, 1080, 30.0
    agent._mg_category_context = {}
    agent._fact_clip_ids = set()
    caller_style = {"primary_color": "#000000"}
    vid = Clip(
        id="vc1", kind=ClipKind.VIDEO, asset_id="a1", track_id="tv",
        start_sec=0.0, duration_sec=4.0, metadata={"title": "收入对比"},
    )
    marker = {
        "type": "logic",
        "anim_id": "mg_dynamic",
        "text": "2023|2024",
        "payload": {
            "description": "收入对比柱状图",
            "text": "2023|2024",
            "style": "cyber",
            "data": [{"year": 2023, "val": 100}, {"year": 2024, "val": 240}],
        },
    }
    track = Track(id="ta", kind=ClipKind.ANIMATION, index=1)
    asyncio.run(
        agent._handle_llm_mg(track, vid, "mg_dynamic", "动态", "2023|2024", 3.0, marker, caller_style)
    )
    assert "style_preset" not in caller_style  # 不修改调用方字典
    assert captured_llm["persona_style"]["style_preset"] == "cyber"
    assert captured_llm["scene_context"]["data"] == [{"year": 2023, "val": 100}, {"year": 2024, "val": 240}]
    assert "240" in captured_llm["description"]

    # 2) _handle_typed_animation
    captured_typed: dict = {}

    class _FakeTypedGen:
        async def generate_for_type(self, **kwargs):  # noqa: ANN003
            captured_typed.update(kwargs)
            return SimpleNamespace(
                ok=True, html="<html>t</html>",
                mg_def={"duration_sec": 3.0, "elements": []},
                raw={"params": {}}, prompt_version="v1",
                motion={"moving_count": 1}, issues=[], method="typed",
            )

    monkeypatch.setattr("clipwright.animation.mg.generator.MGGenerator", lambda: _FakeTypedGen())
    type_id = all_specs()[0].id
    vid2 = Clip(
        id="vc2", kind=ClipKind.VIDEO, asset_id="a1", track_id="tv",
        start_sec=5.0, duration_sec=4.0, metadata={"title": "结构"},
    )
    marker2 = {
        "type": "logic", "anim_id": type_id, "text": "A|B",
        "payload": {"style": "gold_black", "data": {"a": 1, "b": 2}},
    }
    ok = asyncio.run(
        agent._handle_typed_animation(track, vid2, type_id, "类型", "A|B", 3.0, marker2, caller_style)
    )
    assert ok is True
    assert "style_preset" not in caller_style
    assert captured_typed["persona_style"]["style_preset"] == "gold_black"
    assert captured_typed["scene_context"]["data"] == {"a": 1, "b": 2}
    assert '"b": 2' in captured_typed["content"]


def test_strip_opening_preserves_same_line_trailing_prose() -> None:
    scenes = [{"title": "开场", "description": "开场口播引入 【转场】左推 后续正常画面说明", "duration_sec": 5.0}]
    out = StructureAgent._strip_opening_animation_markers(scenes, "knowledge_longform")
    assert "【转场】" not in out[0]["description"]
    assert "开场口播引入" in out[0]["description"]
    assert "后续正常画面说明" in out[0]["description"]


def test_catalog_newline_colon_json_and_punctuation_boundaries() -> None:
    m_nl = AnimationCatalog.parse_marker_from_description(
        '【逻辑动画】mg_dynamic:\n  {\n    "description": "多行图",\n    "text": "X|Y"\n  }'
    )
    assert len(m_nl) == 1
    assert m_nl[0]["anim_id"] == "mg_dynamic" and m_nl[0]["text"] == "X|Y"

    m_non_json_nl = AnimationCatalog.parse_marker_from_description("【文字动画】淡入：\n下一行正常描述")
    assert len(m_non_json_nl) == 1
    assert m_non_json_nl[0].get("text", "") == ""

    m_p1 = AnimationCatalog.parse_marker_from_description("【转场】左推，接着进入下一幕")
    assert m_p1[0]["full_match"] == "【转场】左推" and m_p1[0]["anim_id"] == "push_left"

    m_p2 = AnimationCatalog.parse_marker_from_description("【转场】未知方式，画面淡入展示")
    assert m_p2[0]["full_match"] == "【转场】未知方式" and m_p2[0]["anim_id"] == "crossfade"


def test_edit_agent_split_duration_scale_scene_window(monkeypatch) -> None:
    from clipwright.config import settings
    from clipwright.tool.registry import ToolRegistry

    monkeypatch.setattr(settings, "llm_api_key", "")

    async def _fake_exec(name, **kwargs):  # noqa: ANN001, ANN003
        return SimpleNamespace(status="success", output={"output_path": kwargs.get("output_path", "")})

    monkeypatch.setattr(ToolRegistry, "execute", staticmethod(_fake_exec))
    monkeypatch.setattr(
        "clipwright.category.registry.CategoryRegistry.get",
        staticmethod(lambda _pid: None),
        raising=False,
    )

    for scale, raw_dur, max_shot_ms, expected_total in (
        (2.0, 6.0, 4000, 12.0),
        (0.5, 12.0, 2500, 6.0),
    ):
        agent = EditAgent()

        async def _fake_process(i, scene, *, scene_duration, **kwargs):  # noqa: ANN001, ANN003
            return [{"asset": {"asset_id": "a1", "duration_sec": scene_duration}, "seg_dur": scene_duration, "processed_path": "p.mp4", "is_pip": False, "placeholder_note": ""}]

        agent._process_scene_units = _fake_process  # type: ignore[method-assign]
        ctx = AgentContext(
            pipeline_id=f"p_scale_{scale}",
            persona_id="",
            category_plugin_id="",
            topic="测试",
            extra_params={
                "video_mode": "voiceover",
                "audio_duration_sec": raw_dur * scale,
                "shot_params": {"base_shot_ms": 5000, "min_shot_ms": 0, "max_shot_ms": max_shot_ms},
                "shot_cap_policy": "split",
                "shot_floor_policy": "off",
            },
        )
        inp = EditInput(
            context=ctx,
            script_skeleton={
                "scenes": [{
                    "title": "主幕",
                    "description": "展示重点 【文字动画】淡入：核心",
                    "duration_sec": raw_dur,
                    "keywords": ["k"],
                }]
            },
            candidate_clips=[{"asset_id": "a1", "duration_sec": 30.0}],
        )
        out = asyncio.run(agent.execute(inp, ctx))
        vid_track = next(t for t in out.timeline.tracks if str(t.kind) == "video")
        actual_total = sum(c.duration_sec for c in vid_track.clips)
        assert actual_total == pytest.approx(expected_total, abs=0.05)
        assert vid_track.clips[0].metadata["scene_duration_sec"] == pytest.approx(expected_total, abs=0.05)


def test_internal_label_filtered_across_text_logic_and_prefetch(monkeypatch) -> None:
    from clipwright.animation.hyperframes_renderer import HyperframesRenderer
    from clipwright.animation.type_specs import all_specs

    async def _true(*_a, **_kw):
        return True

    monkeypatch.setattr(HyperframesRenderer, "await_available", staticmethod(_true))

    # 1) _handle_text_animation_async must NOT re-admit marker['text']='v_0_1'
    captured_text: list[str] = []
    agent = AnimationAgent()
    agent._tl_width, agent._tl_height, agent._tl_fps = 1920, 1080, 30.0
    agent._text_llm_enabled = lambda: True  # type: ignore[method-assign]

    async def _spy_llm_text(vid_clip, text_content, clip_duration, persona_style, **kwargs):  # noqa: ANN001, ANN003
        captured_text.append(text_content)
        return Clip(
            id="tc_spy", kind=ClipKind.TEXT, asset_id="", track_id="tt",
            start_sec=0.0, duration_sec=clip_duration, text=text_content,
        )

    agent._build_text_clip_llm = _spy_llm_text  # type: ignore[method-assign]
    t_track = Track(id="tt", kind=ClipKind.TEXT, index=2)
    vid = Clip(id="v1", kind=ClipKind.VIDEO, asset_id="a1", track_id="tv", start_sec=0.0, duration_sec=3.0)
    asyncio.run(agent._handle_text_animation_async(t_track, vid, "text_fade_in", "淡入", {"text": "v_0_1"}, {}))
    assert captured_text == [""]

    # 2) _handle_logic_animation filters marker['text']='v_0_1' and empty ''
    logic_captured: list[str] = []

    class _FakeGen:
        async def generate_for_type(self, **kwargs):  # noqa: ANN003
            logic_captured.append(kwargs["content"])
            return SimpleNamespace(
                ok=True, html="<html>ok</html>", mg_def={"duration_sec": 3.0, "elements": []},
                raw={"params": {}}, prompt_version="v1", motion={}, issues=[], method="typed",
            )

    monkeypatch.setattr("clipwright.animation.mg.generator.MGGenerator", lambda: _FakeGen())
    agent2 = AnimationAgent()
    agent2._tl_width, agent2._tl_height, agent2._tl_fps = 1920, 1080, 30.0
    agent2._mg_category_context = {}
    agent2._fact_clip_ids = set()
    a_track = Track(id="ta", kind=ClipKind.ANIMATION, index=1)
    type_id = all_specs()[0].id
    vid2 = Clip(id="v2", kind=ClipKind.VIDEO, asset_id="a1", track_id="tv", start_sec=0.0, duration_sec=3.0, metadata={"title": "真实标题"})
    asyncio.run(agent2._handle_logic_animation(a_track, vid2, type_id, "类型", {"text": "v_0_1"}, {}))
    assert logic_captured == ["真实标题"]

    # 3) _prefetch_typed_mg filters marker['text']='v_0_1'
    pf_items: list[dict] = []

    async def _fake_call(name, **kwargs):  # noqa: ANN001, ANN003
        pf_items.extend(kwargs.get("items") or [])
        return SimpleNamespace(status="success", output={"items": []})

    agent2.call_tool = _fake_call  # type: ignore[method-assign]
    agent2._mg_typed_cache = {}
    agent2._typed_generation_enabled = lambda: True  # type: ignore[method-assign]
    vid3 = Clip(id="v3", kind=ClipKind.VIDEO, asset_id="a1", track_id="tv", start_sec=4.0, duration_sec=3.0, metadata={"title": "预取标题"})
    asyncio.run(agent2._prefetch_typed_mg([(None, vid3, type_id, "类型", {"text": "v_0_1"}, {})], SimpleNamespace(pipeline_id="p")))
    assert pf_items and pf_items[0]["text_content"] == "预取标题"

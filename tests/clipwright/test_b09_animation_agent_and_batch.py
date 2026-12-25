"""B0.9 AnimationAgent 与 GenerateMGBatchTool 单元测试。

覆盖：
1. mg_dynamic 不再无条件调用 ensure_motion_floor；
2. _handle_typed_animation 先判窗口时长再写指纹（防止短片段毒害后续同内容片段），并支持 post-gen 回滚；
3. split B-roll 片段尊重 metadata["scene_duration_sec"]；
4. _handle_llm_mg 与 execute()._animation_plans 传递 duration_s 与 persona_style；
5. _build_text_clip_llm 合并 Persona 样式 + 56px（按 width/1920 缩放）下限传入 apply_text_style_to_clip；
6. EditAgent 写入 timeline.metadata["no_xfade"] / ["narration_anchored"] 且 _handle_transition_animation 尊重；
7. _prefetch_mg_dynamic 与 _prefetch_typed_mg 透传完整上下文、html 与 params；
8. GenerateMGBatchTool 空/超 12 校验、每项独立 MGGenerator() 实例、深拷贝隔离、完整参数/上下文透传与 params/html 返回。
"""

from __future__ import annotations

import asyncio
import copy
from types import SimpleNamespace

import pytest

from clipwright.agents.animation_agent import AnimationAgent
from clipwright.agents.edit_agent import EditAgent
from clipwright.animation.builtin import register_builtin_animations
from clipwright.animation.mg import generator as gen_mod
from clipwright.animation.type_specs import all_specs
from clipwright.schema.agent import AgentContext, AnimationInput, EditInput
from clipwright.schema.timeline import Clip, ClipKind, Timeline, Track
from clipwright.tool.animation_batch import GenerateMGBatchTool


@pytest.fixture(autouse=True)
def _builtins() -> None:
    register_builtin_animations()


def _mock_hf_true(monkeypatch) -> None:
    from clipwright.animation.hyperframes_renderer import HyperframesRenderer

    async def _true(*_a, **_kw):
        return True

    monkeypatch.setattr(HyperframesRenderer, "await_available", staticmethod(_true))


def test_mg_dynamic_skips_ensure_motion_floor(monkeypatch) -> None:
    _mock_hf_true(monkeypatch)

    def _boom(*_a, **_kw):  # noqa: ANN002, ANN003
        raise AssertionError("mg_dynamic 不得再调用 ensure_motion_floor")

    monkeypatch.setattr("clipwright.animation.mg.type_generation.ensure_motion_floor", _boom)

    custom_mg = {
        "animation_id": "custom_dyn",
        "duration_sec": 3.0,
        "elements": [{"type": "text", "content": "Hello", "x": "center", "y": "center"}],
    }
    custom_html = "<html><body>custom-mg-html</body></html>"

    class _FakeGen:
        async def generate(self, **kwargs):  # noqa: ANN003
            return {"success": True, "method": "llm", "html": custom_html, "mg_def": custom_mg, "params": {"k": "v"}}

    monkeypatch.setattr("clipwright.animation.mg.MGGenerator", lambda: _FakeGen())

    agent = AnimationAgent()
    agent._tl_width, agent._tl_height, agent._tl_fps = 1920, 1080, 30.0
    agent._mg_category_context = {}
    agent._fact_clip_ids = set()
    track = Track(id="ta", kind=ClipKind.ANIMATION, index=1)
    vid = Clip(id="v1", kind=ClipKind.VIDEO, asset_id="a1", track_id="tv", start_sec=0.0, duration_sec=4.0)

    asyncio.run(agent._handle_llm_mg(track, vid, "mg_dynamic", "动态", "Hello", 3.0, {"text": "Hello"}, {}))
    assert len(track.clips) == 1
    assert track.clips[0].metadata["mg_html"] == custom_html
    assert track.clips[0].metadata["mg_def"] == custom_mg


def test_short_clip_does_not_poison_dedup_fingerprint(monkeypatch) -> None:
    _mock_hf_true(monkeypatch)
    type_id = all_specs()[0].id
    calls: list[str] = []

    class _FakeGen:
        async def generate_for_type(self, **kwargs):  # noqa: ANN003
            calls.append(kwargs["scene_context"]["clip_id"])
            return SimpleNamespace(
                ok=True,
                html="<html>ok</html>",
                mg_def={"duration_sec": 3.0, "elements": []},
                raw={"params": {}},
                prompt_version="v1",
                motion={"moving_count": 1},
                issues=[],
                method="typed",
            )

    monkeypatch.setattr("clipwright.animation.mg.generator.MGGenerator", lambda: _FakeGen())

    agent = AnimationAgent()
    agent._tl_width, agent._tl_height, agent._tl_fps = 1920, 1080, 30.0
    agent._mg_category_context = {}
    agent._fact_clip_ids = set()
    track = Track(id="ta", kind=ClipKind.ANIMATION, index=1)

    short_vid = Clip(id="short1", kind=ClipKind.VIDEO, asset_id="a1", track_id="tv", start_sec=0.0, duration_sec=0.3)
    long_vid = Clip(id="long1", kind=ClipKind.VIDEO, asset_id="a2", track_id="tv", start_sec=1.0, duration_sec=5.0)

    ok_short = asyncio.run(
        agent._handle_typed_animation(track, short_vid, type_id, "类型", "相同文案", 0.3, {"text": "相同文案"}, {})
    )
    assert ok_short is True
    assert calls == []  # <0.45s 不调用生成器且不写指纹
    ok_long = asyncio.run(
        agent._handle_typed_animation(track, long_vid, type_id, "类型", "相同文案", 5.0, {"text": "相同文案"}, {})
    )
    assert ok_long is True
    assert calls == ["long1"]
    assert len(track.clips) == 1

    # post-gen mg_dur > window_dur 时同样回滚指纹，后续更长同文案片段仍能渲染
    calls2: list[str] = []

    class _FakeGen2:
        async def generate_for_type(self, **kwargs):  # noqa: ANN003
            calls2.append(kwargs["scene_context"]["clip_id"])
            return SimpleNamespace(
                ok=True, html="<html>ok2</html>",
                mg_def={"duration_sec": 4.0, "elements": []},
                raw={"params": {}}, prompt_version="v1", motion={}, issues=[], method="typed",
            )

    monkeypatch.setattr("clipwright.animation.mg.generator.MGGenerator", lambda: _FakeGen2())
    agent2 = AnimationAgent()
    agent2._tl_width, agent2._tl_height, agent2._tl_fps = 1920, 1080, 30.0
    agent2._mg_category_context = {}
    agent2._fact_clip_ids = set()
    track2 = Track(id="ta2", kind=ClipKind.ANIMATION, index=1)
    med = Clip(id="med", kind=ClipKind.VIDEO, asset_id="a1", track_id="tv", start_sec=0.0, duration_sec=2.0)
    full = Clip(id="full", kind=ClipKind.VIDEO, asset_id="a2", track_id="tv", start_sec=3.0, duration_sec=5.0)
    asyncio.run(agent2._handle_typed_animation(track2, med, type_id, "类型", "A|B", 2.0, {"text": "A|B"}, {}))
    asyncio.run(agent2._handle_typed_animation(track2, full, type_id, "类型", "A|B", 5.0, {"text": "A|B"}, {}))
    assert calls2 == ["med", "full"]
    assert len(track2.clips) == 1 and track2.clips[0].start_sec == 3.0


def test_split_broll_scene_duration_sec_respected(monkeypatch) -> None:
    _mock_hf_true(monkeypatch)
    type_id = all_specs()[0].id

    class _FakeGen:
        async def generate_for_type(self, **kwargs):  # noqa: ANN003
            return SimpleNamespace(
                ok=True, html="<html>split</html>",
                mg_def={"duration_sec": 4.0, "elements": []},
                raw={"params": {}}, prompt_version="v1", motion={}, issues=[], method="typed",
            )

    monkeypatch.setattr("clipwright.animation.mg.generator.MGGenerator", lambda: _FakeGen())
    agent = AnimationAgent()
    agent._tl_width, agent._tl_height, agent._tl_fps = 1920, 1080, 30.0
    agent._mg_category_context = {}
    agent._fact_clip_ids = set()
    track = Track(id="ta", kind=ClipKind.ANIMATION, index=1)
    vid = Clip(
        id="broll1", kind=ClipKind.VIDEO, asset_id="a1", track_id="tv",
        start_sec=0.0, duration_sec=1.5,
        metadata={"scene_duration_sec": 5.0},
    )
    asyncio.run(agent._handle_logic_animation(track, vid, type_id, "类型", {"text": "整幕内容"}, {}))
    assert len(track.clips) == 1
    assert track.clips[0].duration_sec == pytest.approx(4.0, abs=0.01)


def test_handle_llm_mg_passes_duration_s_and_persona_style_plan(monkeypatch) -> None:
    _mock_hf_true(monkeypatch)
    captured_gen: dict = {}
    captured_plan: list[dict] = []

    from clipwright.animation import prompting as prompting_mod

    orig_build = prompting_mod.build_animation_plan

    def _spy_build(desc, cat_ctx, dur, **kwargs):  # noqa: ANN001, ANN003
        captured_plan.append({"desc": desc, "dur": dur, "persona_style": kwargs.get("persona_style")})
        return orig_build(desc, cat_ctx, dur, **kwargs)

    monkeypatch.setattr(prompting_mod, "build_animation_plan", _spy_build)

    class _FakeGen:
        async def generate(self, **kwargs):  # noqa: ANN003
            captured_gen.update(kwargs)
            return {
                "success": True, "method": "llm", "html": "<html>ok</html>",
                "mg_def": {"duration_sec": 4.5, "elements": []},
            }

    monkeypatch.setattr("clipwright.animation.mg.MGGenerator", lambda: _FakeGen())

    agent = AnimationAgent()
    agent._tl_width, agent._tl_height, agent._tl_fps = 1920, 1080, 30.0
    agent._mg_category_context = {"plugin_id": "knowledge_longform"}
    agent._fact_clip_ids = set()
    track = Track(id="ta", kind=ClipKind.ANIMATION, index=1)
    vid = Clip(id="v_plan", kind=ClipKind.VIDEO, asset_id="a1", track_id="tv", start_sec=0.0, duration_sec=4.5)
    p_style = {"primary_color": "#ff0000", "font": "Noto Sans CJK"}

    asyncio.run(agent._handle_llm_mg(track, vid, "mg_dynamic", "动态", "趋势图", 4.5, {"text": "趋势图"}, p_style))
    assert captured_gen["duration_s"] == pytest.approx(4.5)
    assert captured_plan and captured_plan[0]["persona_style"]["primary_color"] == "#ff0000"


def test_build_text_clip_llm_forwards_merged_persona_and_56px_floor(monkeypatch) -> None:
    from clipwright.animation import text_generation as tg

    async def _fake_gen(type_id, **kwargs):  # noqa: ANN001, ANN003
        return SimpleNamespace(
            ok=True,
            method="text_llm",
            prompt_version="p1",
            error="",
            mg_def={
                "duration_sec": 3.0,
                "params": {"accent": {"default": "#ff0000"}},
                "elements": [{
                    "type": "text", "content": "关键结论", "font_size": 24,
                    "keyframes": [{"time": 0.0, "opacity": 0}, {"time": 0.5, "opacity": 1}],
                }],
                "text_animation": {
                    "display_sec": 3.0,
                    "style": {"font_size": 24},
                    "motion": {"type": "fade_in"},
                },
            },
        )

    monkeypatch.setattr(tg, "generate_for_type", _fake_gen)

    captured_apply: dict = {}

    def _spy_apply(clip, *, style, motion, width, height, fps=30.0, params=None):  # noqa: ANN001
        captured_apply["style"] = dict(style)
        captured_apply["fps"] = fps
        captured_apply["params"] = params
        return clip

    monkeypatch.setattr("clipwright.animation.text_mg.apply_text_style_to_clip", _spy_apply)

    agent = AnimationAgent()
    agent._tl_width, agent._tl_height, agent._tl_fps = 3840, 2160, 60.0
    vid = Clip(id="v_txt", kind=ClipKind.VIDEO, asset_id="a1", track_id="tv", start_sec=0.0, duration_sec=4.0)
    persona_style = {
        "font": "Source Han Sans",
        "text_color": "#f5e6c8",
        "stroke_width": 2,
        "stroke_color": "#111111",
    }
    clip = asyncio.run(
        agent._build_text_clip_llm(
            vid, "关键结论", 3.0, persona_style, anim_id="text_fade_in", anim_name="淡入",
        )
    )
    assert clip is not None
    assert captured_apply["fps"] == 60.0
    assert captured_apply["style"]["font"] == "Source Han Sans"
    assert captured_apply["style"]["fill"] == "#f5e6c8"
    assert captured_apply["style"]["stroke_width"] == 2
    assert captured_apply["style"]["font_size"] >= 112.0  # 56 * (3840 / 1920)
    assert captured_apply["params"] == {"accent": {"default": "#ff0000"}}


def test_transition_respects_no_xfade_and_narration_anchored(monkeypatch) -> None:
    # 1) EditAgent 在 narration_anchored 时写入 timeline.metadata["no_xfade"] = True
    from clipwright.tool.registry import ToolRegistry

    async def _fake_exec(name, **kwargs):  # noqa: ANN001, ANN003
        return SimpleNamespace(status="success", output={"output_path": kwargs.get("output_path", "")})

    monkeypatch.setattr(ToolRegistry, "execute", staticmethod(_fake_exec))
    edit_agent = EditAgent()
    ctx = AgentContext(
        pipeline_id="p_no_xfade", persona_id="", category_plugin_id="", topic="t",
        extra_params={"video_mode": "voiceover", "disable_shot_rhythm": True},
    )
    edit_inp = EditInput(
        context=ctx,
        script_skeleton={
            "scenes": [
                {"title": "s1", "description": "第一幕", "duration_sec": 3.0, "keywords": ["a"]},
                {"title": "s2", "description": "第二幕 【转场】左推", "duration_sec": 3.0, "keywords": ["b"]},
            ]
        },
        candidate_clips=[{"asset_id": "a1", "duration_sec": 6.0}],
    )
    edit_out = asyncio.run(edit_agent.execute(edit_inp, ctx))
    assert edit_out.timeline is not None
    assert edit_out.timeline.metadata.get("no_xfade") is True
    assert edit_out.timeline.metadata.get("narration_anchored") is True

    # 2) AnimationAgent._handle_transition_animation & execute() 均跳过 xfade
    anim_agent = AnimationAgent()
    anim_agent._timeline_meta = {"no_xfade": True}
    anim_agent._no_xfade = True
    c1 = Clip(id="c1", kind=ClipKind.VIDEO, asset_id="a1", track_id="tv", start_sec=0.0, duration_sec=3.0)
    c2 = Clip(id="c2", kind=ClipKind.VIDEO, asset_id="a1", track_id="tv", start_sec=3.0, duration_sec=3.0)
    assert anim_agent._handle_transition_animation(c2, c1, "push_left", "左推") is False
    assert c2.transition_in is None

    # execute() 整链路验证
    async def _no_style(*_a, **_kw):
        return {}

    anim_agent2 = AnimationAgent()
    anim_agent2._resolve_style = _no_style  # type: ignore[method-assign]
    anim_out = asyncio.run(anim_agent2.execute(AnimationInput(context=ctx, timeline=edit_out.timeline), ctx))
    assert anim_out.timeline is not None
    vtrack = next(t for t in anim_out.timeline.tracks if str(t.kind) == "video")
    assert all(c.transition_in is None for c in vtrack.clips)


def test_prefetch_forwards_full_context_html_and_params() -> None:
    type_id = all_specs()[0].id
    agent = AnimationAgent.__new__(AnimationAgent)
    agent._mg_batch_cache = {}
    agent._mg_typed_cache = {}
    agent._fact_clip_ids = set()
    agent._tl_width, agent._tl_height, agent._tl_fps = 1920, 1080, 60.0
    agent._mg_category_context = {"plugin_id": "knowledge_longform"}
    agent._vision_prompt = "黑底红字"
    agent._persona_prompt = "理性克制"
    agent._image_index = []
    agent._typed_generation_enabled = lambda: True  # type: ignore[method-assign]

    calls: list[dict] = []

    async def _fake_call(name, **kwargs):  # noqa: ANN001, ANN003
        calls.append({"name": name, **kwargs})
        items = kwargs.get("items") or []
        return SimpleNamespace(
            status="success",
            output={
                "items": [
                    {
                        "index": i,
                        "status": "ok",
                        "mg_def": {"duration_sec": 3.0, "elements": []},
                        "html": f"<html>{i}</html>",
                        "params": {"accent": "#ff0000"},
                        "prompt_version": "v2",
                        "readability_fix": ["shadow"],
                        "method": "batch",
                    }
                    for i in range(len(items))
                ]
            },
        )

    agent.call_tool = _fake_call  # type: ignore[method-assign]
    ctx = SimpleNamespace(pipeline_id="p_pf")
    c_dyn = Clip(id="cd", kind=ClipKind.VIDEO, asset_id="a1", track_id="tv", start_sec=0.0, duration_sec=4.0, metadata={"title": "动态"})
    c_typ = Clip(id="ct", kind=ClipKind.VIDEO, asset_id="a2", track_id="tv", start_sec=4.0, duration_sec=4.0, metadata={"title": "类型"})
    jobs = [
        (None, c_dyn, "mg_dynamic", "动态", {"payload": {"description": "图", "text": "A|B"}}, {"primary_color": "#000"}),
        (None, c_typ, type_id, "类型", {"text": "X|Y"}, {"primary_color": "#000"}),
    ]
    asyncio.run(agent._prefetch_mg_dynamic(jobs, ctx))
    asyncio.run(agent._prefetch_typed_mg(jobs, ctx))

    assert len(calls) == 2
    dyn_item = calls[0]["items"][0]
    assert dyn_item["duration_s"] == pytest.approx(4.0)
    assert dyn_item["fps"] == 60.0
    assert dyn_item["vision_prompt"] == "黑底红字"
    assert "理性克制" in dyn_item["description"]
    assert agent._mg_batch_cache["cd"]["html"] == "<html>0</html>"
    assert agent._mg_batch_cache["cd"]["params"] == {"accent": "#ff0000"}

    typ_item = calls[1]["items"][0]
    assert typ_item["fps"] == 60.0
    assert typ_item["vision_prompt"] == "黑底红字"
    assert typ_item["category"]["plugin_id"] == "knowledge_longform"
    assert agent._mg_typed_cache["ct"]["params"] == {"accent": "#ff0000"}
    assert agent._mg_typed_cache["ct"]["prompt_version"] == "v2"


def test_generate_mg_batch_isolation_context_and_max12(monkeypatch) -> None:
    tool = GenerateMGBatchTool()

    # 1) 空列表 / >12 报错
    res_empty = asyncio.run(tool.execute(items=[]))
    assert str(res_empty.status) == "error"
    res_over = asyncio.run(tool.execute(items=[{"description": f"d{i}", "text_content": "t"} for i in range(13)]))
    assert str(res_over.status) == "error"
    assert "12" in res_over.error

    # 2) 每项独立 MGGenerator 实例 + 深拷贝隔离 + 完整上下文透传 + params/html 返回
    instances: list[object] = []
    seen_kwargs: list[dict] = []

    class _IsolatedMG:
        def __init__(self) -> None:
            instances.append(self)

        async def generate(self, **kwargs):  # noqa: ANN003
            seen_kwargs.append(kwargs)
            # 试图污染传入字典，验证不会影响调用方或兄弟项
            kwargs["persona_style"]["mutated"] = True
            if "fail" in kwargs["description"]:
                raise RuntimeError("boom")
            return {
                "success": True,
                "method": "llm",
                "html": "<html>gen</html>",
                "params": {"title": kwargs["text_content"]},
                "mg_def": {
                    "animation_id": "a", "duration_sec": 3.0, "width": 1920, "height": 1080,
                    "elements": [{
                        "type": "text", "content": "A", "x": "center", "y": "center",
                        "font_size": 80, "font_color": "#fff",
                        "keyframes": [{"time": 0, "opacity": 0}, {"time": 3, "opacity": 1}],
                    }],
                },
            }

    monkeypatch.setattr(gen_mod, "MGGenerator", _IsolatedMG)
    shared_persona = {"primary_color": "#111111", "nested": {"k": 1}}
    res = asyncio.run(
        tool.execute(
            items=[
                {
                    "description": "ok item",
                    "text_content": "标题1",
                    "duration_s": 3.5,
                    "fps": 60.0,
                    "vision_prompt": "高对比",
                    "web_context": "事实参考",
                    "type_guidance": "规范",
                    "allow_opaque_background": True,
                    "persona_style": shared_persona,
                    "category_context": {"plugin_id": "knowledge_longform"},
                },
                {
                    "description": "fail item",
                    "text_content": "标题2",
                    "persona_style": shared_persona,
                },
            ],
            concurrency=2,
        )
    )
    assert str(res.status) == "success"
    assert len(instances) == 2 and instances[0] is not instances[1]
    assert "mutated" not in shared_persona
    ok_item = next(x for x in res.output["items"] if x["index"] == 0)
    assert ok_item["status"] == "ok"
    assert ok_item["html"] == "<html>gen</html>"
    assert ok_item["params"] == {"title": "标题1"}
    ok_call = next(k for k in seen_kwargs if k["description"] == "ok item")
    assert ok_call["duration_s"] == pytest.approx(3.5)
    assert ok_call["fps"] == 60.0
    assert ok_call["vision_prompt"] == "高对比"
    assert ok_call["web_context"] == "事实参考"
    assert ok_call["allow_opaque_background"] is True
    assert res.output["items"][1]["status"] == "failed"


def test_concurrent_typed_fingerprint_handoff_and_cache_persona(monkeypatch) -> None:
    _mock_hf_true(monkeypatch)
    type_id = all_specs()[0].id
    calls: list[str] = []
    lookup_styles: list[dict] = []
    store_styles: list[dict] = []

    class _FakeGen:
        async def generate_for_type(self, **kwargs):  # noqa: ANN003
            calls.append(kwargs["scene_context"]["clip_id"])
            await asyncio.sleep(0.03)
            return SimpleNamespace(
                ok=True,
                html="<html>ok</html>",
                mg_def={"duration_sec": 4.0, "elements": []},
                raw={"params": {}},
                prompt_version="v1",
                motion={},
                issues=[],
                method="typed",
            )

    monkeypatch.setattr("clipwright.animation.mg.generator.MGGenerator", lambda: _FakeGen())

    agent = AnimationAgent()
    agent._tl_width, agent._tl_height, agent._tl_fps = 1920, 1080, 30.0
    agent._mg_category_context = {}
    agent._fact_clip_ids = set()
    agent._mg_cache_lookup = lambda _tid, _txt, _dur, ps: (lookup_styles.append(dict(ps or {})) or None)  # type: ignore[method-assign]
    agent._mg_cache_store = lambda _tid, _txt, _dur, ps, _res: store_styles.append(dict(ps or {}))  # type: ignore[method-assign]

    track = Track(id="ta", kind=ClipKind.ANIMATION, index=1)
    c1 = Clip(id="c1", kind=ClipKind.VIDEO, asset_id="a1", track_id="tv", start_sec=0.0, duration_sec=2.0)
    c2 = Clip(id="c2", kind=ClipKind.VIDEO, asset_id="a2", track_id="tv", start_sec=3.0, duration_sec=5.0)
    marker = {"text": "SAME_TEXT", "payload": {"style": "cyber"}}

    async def _run() -> None:
        await asyncio.gather(
            agent._handle_typed_animation(track, c1, type_id, "类型", "SAME_TEXT", 2.0, marker, {"primary_color": "#000"}),
            agent._handle_typed_animation(track, c2, type_id, "类型", "SAME_TEXT", 5.0, marker, {"primary_color": "#000"}),
        )

    asyncio.run(_run())
    assert calls == ["c1", "c2"]
    assert len(track.clips) == 1 and track.clips[0].start_sec == 3.0
    assert lookup_styles and lookup_styles[0].get("style_preset") == "cyber"
    assert store_styles and store_styles[0].get("style_preset") == "cyber"

    # When c_ok succeeds first, concurrent duplicate c_dup skips without calling generator twice
    calls_dup: list[str] = []

    class _FakeGen2:
        async def generate_for_type(self, **kwargs):  # noqa: ANN003
            calls_dup.append(kwargs["scene_context"]["clip_id"])
            await asyncio.sleep(0.03)
            return SimpleNamespace(
                ok=True, html="<html>ok</html>", mg_def={"duration_sec": 3.0, "elements": []},
                raw={"params": {}}, prompt_version="v1", motion={}, issues=[], method="typed",
            )

    monkeypatch.setattr("clipwright.animation.mg.generator.MGGenerator", lambda: _FakeGen2())
    agent2 = AnimationAgent()
    agent2._tl_width, agent2._tl_height, agent2._tl_fps = 1920, 1080, 30.0
    agent2._mg_category_context = {}
    agent2._fact_clip_ids = set()
    track2 = Track(id="ta2", kind=ClipKind.ANIMATION, index=1)
    c_ok = Clip(id="c_ok", kind=ClipKind.VIDEO, asset_id="a1", track_id="tv", start_sec=0.0, duration_sec=4.0)
    c_dup = Clip(id="c_dup", kind=ClipKind.VIDEO, asset_id="a2", track_id="tv", start_sec=5.0, duration_sec=4.0)

    async def _run2() -> None:
        await asyncio.gather(
            agent2._handle_typed_animation(track2, c_ok, type_id, "类型", "DUP_TEXT", 3.0, {"text": "DUP_TEXT"}, {}),
            agent2._handle_typed_animation(track2, c_dup, type_id, "类型", "DUP_TEXT", 3.0, {"text": "DUP_TEXT"}, {}),
        )

    asyncio.run(_run2())
    assert len(calls_dup) == 1
    assert len(track2.clips) == 1


def test_execute_global_plan_uses_effective_anim_window(monkeypatch) -> None:
    _mock_hf_true(monkeypatch)
    from clipwright.animation import prompting as prompting_mod

    captured_plan_durs: list[float] = []
    orig_build_tl = prompting_mod.build_timeline_plan

    def _spy_tl(scenes):  # noqa: ANN001
        captured_plan_durs.extend(float(s["duration_sec"]) for s in scenes)
        return orig_build_tl(scenes)

    monkeypatch.setattr(prompting_mod, "build_timeline_plan", _spy_tl)

    class _FakeTyped:
        async def generate_for_type(self, **kwargs):  # noqa: ANN003
            return SimpleNamespace(
                ok=True, html="<html>ok</html>", mg_def={"duration_sec": 4.0, "elements": []},
                raw={"params": {}}, prompt_version="v1", motion={}, issues=[], method="typed",
            )

    monkeypatch.setattr("clipwright.animation.mg.generator.MGGenerator", lambda: _FakeTyped())

    type_id = all_specs()[0].id
    vid = Clip(
        id="v_split", kind=ClipKind.VIDEO, asset_id="a1", track_id="tv",
        start_sec=0.0, duration_sec=1.5,
        metadata={
            "description": f"展示 【逻辑动画】{type_id}：分片窗口",
            "scene_duration_sec": 5.0,
        },
    )
    tl = Timeline(tracks=[Track(id="tv", kind=ClipKind.VIDEO, index=0, clips=[vid])])
    ctx = AgentContext(pipeline_id="p_plan_win", persona_id="", category_plugin_id="", topic="t")
    agent = AnimationAgent()

    async def _no_style(*_a, **_kw):
        return {}

    agent._resolve_style = _no_style  # type: ignore[method-assign]
    asyncio.run(agent.execute(AnimationInput(context=ctx, timeline=tl), ctx))
    assert captured_plan_durs == [pytest.approx(5.0)]


def test_generate_mg_batch_does_not_cache_all_failed_idempotency(monkeypatch) -> None:
    tool = GenerateMGBatchTool()
    attempts = {"n": 0}

    class _FailThenSucceedMG:
        async def generate(self, **kwargs):  # noqa: ANN003
            attempts["n"] += 1
            if attempts["n"] == 1:
                raise RuntimeError("transient error")
            return {
                "success": True,
                "method": "llm",
                "html": "<html>ok</html>",
                "mg_def": {
                    "animation_id": "a", "duration_sec": 3.0, "width": 1920, "height": 1080,
                    "elements": [{
                        "type": "text", "content": "A", "x": "center", "y": "center",
                        "font_size": 80, "font_color": "#fff",
                        "keyframes": [{"time": 0, "opacity": 0}, {"time": 3, "opacity": 1}],
                    }],
                },
            }

    monkeypatch.setattr(gen_mod, "MGGenerator", _FailThenSucceedMG)
    idem = "b09_fail_idem_test_key"
    from clipwright.tool import animation_batch as ab_mod
    ab_mod._BATCH_CACHE.pop(idem, None)

    res1 = asyncio.run(
        tool.execute(items=[{"description": "d", "text_content": "t"}], idempotency_key=idem)
    )
    assert str(res1.status) == "error"
    assert idem not in ab_mod._BATCH_CACHE

    res2 = asyncio.run(
        tool.execute(items=[{"description": "d", "text_content": "t"}], idempotency_key=idem)
    )
    assert str(res2.status) == "success"
    assert res2.output["summary"]["ok"] == 1
    assert attempts["n"] == 2
    ab_mod._BATCH_CACHE.pop(idem, None)

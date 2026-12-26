"""M4 后端与插件单测：VLM 视觉体检 / 两阶段动画生成与安全门禁 / SFX 自动打点 / 集中提示词。"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any


def test_visual_judge_plugin_catches_newline_leak_and_external_url():
    from plugins.visual_judge.main import VisualJudgePlugin

    plugin = VisualJudgePlugin()
    contribs = plugin.contributions()
    assert len(contribs) == 1
    judge = contribs[0].object

    bad_mg = {
        "width": 1920,
        "height": 1080,
        "elements": [
            {"type": "text", "content": "降格：第一行\\n第二行", "x": 100, "y": 200, "width": 800, "font_size": 48},
            {"type": "image", "src": "https://evil.example/img.png", "x": 100, "y": 400, "width": 400, "height": 300},
        ],
    }
    res_bad = asyncio.run(judge.execute(mg_def=bad_mg))
    assert res_bad.status == "success"
    out = res_bad.output
    assert out["passed"] is False
    codes = {it["code"] for it in out["issues"]}
    assert "escaped_newline_leak" in codes
    assert "external_image_url_blocked" in codes
    assert out["repair_target"] == "scene_agent"

    good_mg = {
        "width": 1920,
        "height": 1080,
        "elements": [
            {"type": "text", "content": "降格：第一行\n第二行", "x": 160, "y": 320, "width": 1600, "font_size": 64},
        ],
    }
    res_good = asyncio.run(judge.execute(mg_def=good_mg))
    assert res_good.status == "success"
    assert res_good.output["passed"] is True
    assert res_good.output["score"] == 5.0


def test_visual_loop_repairs_escaped_newline_and_safety(monkeypatch):
    """两阶段孤岛归档后，视觉修复闭环迁移到主路径 visual_judge + revise_mg。"""
    from types import SimpleNamespace

    from clipwright.animation import agent_tool_impl
    from plugins.visual_judge.judge import VisualJudgeTool

    bad_mg = {
        "animation_id": "mg_q1",
        "width": 1920,
        "height": 1080,
        "duration_sec": 3.0,
        "elements": [
            {
                "type": "text",
                "content": "降格：第一行\\n第二行",
                "x": 160,
                "y": 360,
                "width": 1600,
                "font_size": 60,
                "keyframes": [
                    {"time": 0.0, "opacity": 1.0},
                    {"time": 3.0, "opacity": 1.0},
                ],
            },
            {
                "type": "image",
                "src": "https://cdn.example.com/a.png",
                "x": 100,
                "y": 500,
                "width": 120,
                "height": 120,
                "keyframes": [
                    {"time": 0.0, "opacity": 1.0},
                    {"time": 3.0, "opacity": 1.0},
                ],
            },
        ],
    }
    first = asyncio.run(VisualJudgeTool().execute(mg_def=bad_mg)).output
    assert first["passed"] is False
    codes = {it["code"] for it in first["issues"]}
    assert "escaped_newline_leak" in codes
    assert "external_image_url_blocked" in codes

    fixed_mg = {
        "animation_id": "mg_q1",
        "width": 1920,
        "height": 1080,
        "duration_sec": 3.0,
        "elements": [
            {
                "type": "text",
                "content": "降格：第一行\n第二行",
                "x": 160,
                "y": 360,
                "width": 1600,
                "font_size": 60,
                "keyframes": [
                    {"time": 0.0, "opacity": 1.0},
                    {"time": 3.0, "opacity": 1.0},
                ],
            }
        ],
    }

    class FakeLLM:
        async def generate(self, **kwargs):
            return SimpleNamespace(
                success=True, content=json.dumps(fixed_mg, ensure_ascii=False)
            )

    monkeypatch.setattr("clipwright.services.llm.LLMService", lambda: FakeLLM())
    rev = asyncio.run(
        agent_tool_impl.revise_mg(
            mg_def=bad_mg,
            findings=[{"observation": "escaped_newline_leak"}, {"observation": "external_image_url_blocked"}],
        )
    )
    assert rev["success"] is True and rev["mg_def"] and rev["html"]
    second = asyncio.run(VisualJudgeTool().execute(mg_def=rev["mg_def"])).output
    assert second["passed"] is True


def test_sfx_spotter_plugin_cooldown_and_priority():
    from plugins.sfx_spotter.main import SfxSpotterPlugin

    plugin = SfxSpotterPlugin()
    contribs = plugin.contributions()
    assert len(contribs) == 1
    tool = contribs[0].object

    res = asyncio.run(
        tool.execute(
            scenes=[
                {"scene_id": "A01", "title": "开场", "start_sec": 0.0},
                {"scene_id": "A02", "title": "转折", "start_sec": 10.0},
                {"scene_id": "A03", "title": "收尾", "start_sec": 25.0},
            ],
            clips=[
                {"id": "c1", "start_sec": 10.1, "kind": "animation", "metadata": {"shot_type": "data_impact"}, "scene_id": "A02"},
                {"id": "c2", "start_sec": 15.0, "kind": "animation", "metadata": {"shot_type": "data_impact"}, "scene_id": "A02"},
                {"id": "c3", "start_sec": 16.0, "kind": "text", "metadata": {}, "scene_id": "A02"},
            ],
            min_gap_sec=2.5,
        )
    )
    assert res.status == "success"
    cues = res.output["cues"]
    assert len(cues) == 4  # 0.0 riser, 10.0 whoosh (beats 10.1), 15.0 impact (drops 16.0), 25.0 whoosh
    assert res.output["skipped_crowded"] >= 2
    for prev, cur in zip(cues, cues[1:]):
        assert cur["time_sec"] - prev["time_sec"] >= 2.5


def test_m4_prompts_exported_and_pure():
    from clipwright import prompts

    assert "Visual Judge" in prompts.VISUAL_JUDGE_SYSTEM
    assert "AnimationBlueprint" in prompts.ANIMATION_STAGE_A_PLAN_SYSTEM
    assert "mg_html" in prompts.ANIMATION_STAGE_B_CODEGEN_SYSTEM
    assert "send_message" in prompts.VISUAL_COMMENT_REPAIR_SYSTEM

    md = prompts.build_stage_b_prompt(
        {"clip_id": "c_demo", "scene_id": "A01", "text_segments": ["标题"]},
        {"animation_style": "kinetic_typo"},
        repair_feedback=["修正换行"],
    )
    assert "c_demo" in md
    assert "kinetic_typo" in md
    assert "修正换行" in md

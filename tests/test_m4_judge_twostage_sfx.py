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


def test_two_stage_animation_safety_and_stage_b_local_repair(tmp_path: Path):
    from clipwright.animation.two_stage import run_two_stage_animation, validate_mg_def_safety
    from plugins.visual_judge.judge import VisualJudgeTool

    # 1. 安全门禁拦截 mg_html / <script> / 外链
    errs = validate_mg_def_safety({
        "mg_html": "<script>alert(1)</script>",
        "elements": [{"type": "image", "src": "https://cdn.example.com/a.png"}],
    })
    assert len(errs) >= 3

    # 2. 两阶段编排：首次 Stage B 输出带字面 \n，被 visual_judge 拦住后只重跑 Stage B，不重跑 Stage A
    stage_a_calls = 0
    stage_b_calls = 0

    async def fake_stage_a(**kwargs: Any) -> dict[str, Any]:
        nonlocal stage_a_calls
        stage_a_calls += 1
        return {
            "clip_id": kwargs["clip_id"],
            "scene_id": kwargs["scene_id"],
            "shot_type": "quote",
            "motion_intent": "居中引文卡淡入",
            "duration_sec": 4.0,
            "text_segments": ["巴赫金：降格"],
        }

    async def fake_stage_b(*, compiled: Any, repair_feedback: list[str]) -> dict[str, Any]:
        nonlocal stage_b_calls
        stage_b_calls += 1
        if stage_b_calls == 1:
            return {
                "animation_id": "mg_q1",
                "width": 1920,
                "height": 1080,
                "elements": [
                    {"type": "text", "content": "降格：第一行\\n第二行", "x": 160, "y": 360, "width": 1600, "font_size": 60},
                ],
            }
        # 第二次收到反馈，修复为真实换行
        assert len(repair_feedback) >= 1
        return {
            "animation_id": "mg_q1",
            "width": 1920,
            "height": 1080,
            "elements": [
                {"type": "text", "content": "降格：第一行\n第二行", "x": 160, "y": 360, "width": 1600, "font_size": 60},
            ],
        }

    judge_tool = VisualJudgeTool()

    async def judge_fn(*, mg_def: dict[str, Any], blueprint: dict[str, Any]) -> dict[str, Any]:
        r = await judge_tool.execute(mg_def=mg_def)
        return r.output

    result = asyncio.run(
        run_two_stage_animation(
            workspace_root=tmp_path,
            clip_id="quote_01",
            scene_id="A08",
            text_segments=["巴赫金：降格"],
            duration_sec=4.0,
            shot_type="quote",
            visual_direction={"animation_style": "editorial_clean", "color_palette": {"primary": "#4F6BED"}},
            stage_a_planner=fake_stage_a,
            stage_b_generator=fake_stage_b,
            judge_callable=judge_fn,
            max_stage_b_repairs=2,
        )
    )

    assert stage_a_calls == 1
    assert stage_b_calls == 2
    assert result.repair_attempts == 1
    assert result.safe_validated is True
    assert result.judge_verdict is not None
    assert result.judge_verdict["passed"] is True

    plan_file = tmp_path / result.plan_artifact_path
    prompt_file = tmp_path / result.prompt_artifact_path
    assert plan_file.exists()
    assert prompt_file.exists()
    bp_json = json.loads(plan_file.read_text(encoding="utf-8"))
    assert bp_json["clip_id"] == "quote_01"
    assert "Stage B Localized Repair Feedback" in prompt_file.read_text(encoding="utf-8")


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

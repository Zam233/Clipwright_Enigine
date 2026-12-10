"""R3-BE-1 单测：双角色绑定与回落 main、两阶段动画切默认开关、text_motion_llm 能力对齐。"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

from clipwright.agents.animation_agent import AnimationAgent
from clipwright.config import settings
from clipwright.services import provider_sources


def test_dual_animation_roles_fallback_to_main_and_independent_binding(tmp_path: Path, monkeypatch) -> None:
    """未绑定 animation_planner/animation_codegen 时无缝回落 main；独立绑定后互不干扰。"""
    assert "animation_planner" in provider_sources.ROLES
    assert "animation_codegen" in provider_sources.ROLES
    assert provider_sources.ROLE_EXPECTED_KINDS["animation_planner"] == ("llm",)
    assert provider_sources.ROLE_EXPECTED_KINDS["animation_codegen"] == ("llm",)

    store_file = tmp_path / "provider_sources.json"
    monkeypatch.setattr(provider_sources, "_STORE_PATH", store_file)

    src = provider_sources.create_source({
        "name": "Test OpenAI",
        "kind": "llm",
        "provider": "openai",
        "api_keys": ["sk-test-1234"],
        "models": [
            {"id": "gpt-main", "enabled": True},
            {"id": "gpt-planner", "enabled": True},
            {"id": "gpt-codegen", "enabled": True},
        ],
    })
    sid = src["id"]
    provider_sources.set_role("main", sid, "gpt-main")

    # 1. 未绑定专用角色 → 自动回落 main
    fb_plan = provider_sources.resolve("animation_planner")
    fb_code = provider_sources.resolve("animation_codegen")
    assert fb_plan is not None and fb_plan["model"] == "gpt-main"
    assert fb_plan.get("fallback_from") == "animation_planner"
    assert fb_code is not None and fb_code["model"] == "gpt-main"
    assert fb_code.get("fallback_from") == "animation_codegen"

    # 2. 独立绑定两个专用角色 → 各自解析对应模型
    provider_sources.set_role("animation_planner", sid, "gpt-planner")
    provider_sources.set_role("animation_codegen", sid, "gpt-codegen")
    bound_plan = provider_sources.resolve("animation_planner")
    bound_code = provider_sources.resolve("animation_codegen")
    assert bound_plan is not None and bound_plan["model"] == "gpt-planner"
    assert bound_code is not None and bound_code["model"] == "gpt-codegen"


@pytest.mark.asyncio
async def test_animation_agent_defaults_to_two_stage_and_supports_ab_toggle(tmp_path: Path) -> None:
    """animation_two_stage_enabled 默认为 True；开启走两阶段落盘产物，关闭可回落单步对比。"""
    assert settings.animation_two_stage_enabled is True

    agent = AnimationAgent()
    plan = {
        "visual_direction": {
            "animation_style": "editorial_clean",
            "color_palette": {"primary": "#4F6BED", "accent": "#F59E0B", "surface": "#0E101A", "caption_text": "#FFFFFF"},
        },
        "scenes": [
            {"scene_id": "A02", "style_override": {"color_palette": {"accent": "#EF4444"}}},
        ],
    }

    res_two = await agent.generate_animation_clip(
        workspace_root=tmp_path,
        clip_id="clip_two",
        scene_id="A02",
        text_segments=["核心结论"],
        duration_sec=3.0,
        plan=plan,
    )
    assert res_two["mode"] == "two_stage"
    assert res_two["plan_artifact_path"]
    assert res_two["prompt_artifact_path"]
    assert (tmp_path / res_two["plan_artifact_path"]).is_file()
    assert (tmp_path / res_two["prompt_artifact_path"]).is_file()
    import json

    saved_plan = json.loads((tmp_path / res_two["plan_artifact_path"]).read_text(encoding="utf-8"))
    assert saved_plan["palette"]["accent"] == "#EF4444"

    res_single = await agent.generate_animation_clip(
        workspace_root=tmp_path,
        clip_id="clip_single",
        scene_id="A02",
        text_segments=["核心结论"],
        duration_sec=3.0,
        plan=plan,
        two_stage=False,
    )
    assert res_single["mode"] == "single_step"
    assert res_single["passed"] is True
    assert isinstance(res_single["mg_def"].get("elements"), list)


@pytest.mark.asyncio
async def test_text_motion_llm_plugin_contributes_two_stage_capabilities() -> None:
    """plugins/text_motion_llm 贡献保留原 llm_motion 且新增 animation_plan / animation_codegen。"""
    plugins_dir = Path(__file__).resolve().parents[1] / "plugins"
    if str(plugins_dir) not in sys.path:
        sys.path.insert(0, str(plugins_dir))
    from text_motion_llm.main import TextMotionLlmPlugin

    plugin = TextMotionLlmPlugin()
    contribs = plugin.contributions()
    ids = {c.id for c in contribs}
    assert {"llm_motion", "text_motion_animation_plan", "text_motion_animation_codegen"}.issubset(ids)

    plan_tool = next(c.object for c in contribs if c.id == "text_motion_animation_plan")
    code_tool = next(c.object for c in contribs if c.id == "text_motion_animation_codegen")
    assert plan_tool.capability == "animation_plan"
    assert code_tool.capability == "animation_codegen"

    p_res = await plan_tool.execute(clip_id="c1", text_segments=["一行金句"], duration_sec=2.5)
    c_res = await code_tool.execute(blueprint=p_res.output)
    assert c_res.output["meta"]["plugin"] == "text_motion_llm"
    assert len(c_res.output["elements"]) >= 2

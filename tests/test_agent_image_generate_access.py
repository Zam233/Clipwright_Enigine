"""验证 MaterialAgent 与 AnimationAgent 可经语义能力调用 image_generate / image_generate_batch。"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from clipwright.agents.animation_agent import AnimationAgent
from clipwright.agents.material_agent import MaterialAgent
from clipwright.schema.agent import AgentContext, MaterialInput
from clipwright.schema.tool import ToolExecResult, ToolStatus
from clipwright.services import subagent_policy
from clipwright.services.capability_matrix import TIER_MAP


def test_subagent_policy_grants_image_generate_to_material_animation_scene() -> None:
    assert TIER_MAP == {}
    for role in ("material", "animation", "scene"):
        policy = subagent_policy.get_policy(role)
        assert "image_generate" in policy.optional_capabilities
        assert "image_generate_batch" in policy.optional_capabilities
        assert policy.max_permission_tier == "costly"

    # 只读调研角色不允许越权调用 costly 生图
    research_policy = subagent_policy.get_policy("research")
    assert "image_generate" not in research_policy.optional_capabilities
    assert research_policy.max_permission_tier == "read"


def test_agent_whitelists_include_image_generate_tools() -> None:
    assert "image_generate" in MaterialAgent.tool_whitelist
    assert "image_generate_batch" in MaterialAgent.tool_whitelist
    assert "image_generate" in AnimationAgent.tool_whitelist
    assert "image_generate_batch" in AnimationAgent.tool_whitelist


@pytest.mark.asyncio
async def test_material_agent_fills_missing_scene_via_image_generate(tmp_path: Path) -> None:
    agent = MaterialAgent()
    fake_tool = SimpleNamespace(name="image_generate", capability="image_generate")
    agent.resolve_tool = lambda cap: fake_tool if cap == "image_generate" else None  # type: ignore[method-assign]
    agent.call_tool = AsyncMock(  # type: ignore[method-assign]
        return_value=ToolExecResult(
            status=ToolStatus.SUCCESS,
            tool_name="image_generate",
            output={
                "ok": True,
                "rel_path": "materials/image/mc_launcher.png",
                "sha256": "abcdef1234567890",
                "provider": "openai",
                "model": "gpt-image-1",
                "workspace": str(tmp_path),
            },
        )
    )

    ctx = AgentContext(
        pipeline_id="task_mat_1",
        project_id="proj_1",
        persona_id="zam",
        category_plugin_id="knowledge_longform",
        topic="Minecraft 启动器演进",
        extra_params={"workspace_root": str(tmp_path)},
    )
    input_data = MaterialInput(context=ctx, script_skeleton={"scenes": []}, material_plugin_config={"max_ai_images": 2})
    scenes = [
        {"title": "开场对比", "material_intent": "像素方块与现代桌面窗口对比", "narration": "很多人从 PCL 开始"},
        {"title": "已有本地素材场景", "material_intent": "实拍画面"},
    ]
    candidate_clips = [
        {"scene_index": 0, "scene_title": "开场对比", "suggested_assets": [], "score": 0.0},
        {
            "scene_index": 1,
            "scene_title": "已有本地素材场景",
            "suggested_assets": [{"asset_id": "v1", "local_path": str(tmp_path / "ok.mp4")}],
            "score": 0.9,
        },
    ]

    notes = await agent._fill_missing_scenes_with_ai_images(
        candidate_clips, scenes, input_data=input_data, context=ctx, persona_style_keywords=["editorial clean"]
    )
    assert len(notes) == 1
    assert agent.call_tool.await_count == 1
    assert agent.call_tool.await_args.args == ("image_generate",)
    assert len(candidate_clips[0]["suggested_assets"]) == 1
    gen_asset = candidate_clips[0]["suggested_assets"][0]
    assert gen_asset["source"] == "image_generate"
    assert gen_asset["rel_path"] == "materials/image/mc_launcher.png"
    assert str(tmp_path) in gen_asset["local_path"]
    # 已有本地素材的场景不重复生图
    assert len(candidate_clips[1]["suggested_assets"]) == 1


@pytest.mark.asyncio
async def test_material_agent_respects_forbid_ai_image_and_not_found(tmp_path: Path) -> None:
    agent = MaterialAgent()
    agent.resolve_tool = lambda cap: SimpleNamespace(name="image_generate")  # type: ignore[method-assign]
    agent.call_tool = AsyncMock(  # type: ignore[method-assign]
        return_value=ToolExecResult(status=ToolStatus.NOT_FOUND, tool_name="image_generate", error="missing")
    )

    ctx = AgentContext(
        pipeline_id="task_mat_2",
        project_id="proj_1",
        persona_id="zam",
        category_plugin_id="knowledge_longform",
        topic="测试",
        extra_params={"workspace_root": str(tmp_path)},
    )
    forbid_input = MaterialInput(
        context=ctx,
        script_skeleton={"scenes": []},
        creative_brief={"material_requirements": {"preference": "全部用实拍，禁止AI生图"}},
    )
    clips = [{"scene_index": 0, "scene_title": "幕1", "suggested_assets": [], "score": 0.0}]
    notes = await agent._fill_missing_scenes_with_ai_images(
        clips, [{"title": "幕1"}], input_data=forbid_input, context=ctx
    )
    assert notes == []
    assert agent.call_tool.await_count == 0

    # 能力缺失时 generate_image_asset 返回 None 且不抛异常
    res = await agent.generate_image_asset("测试画面", context=ctx)
    assert res is None
    assert agent.call_tool.await_count == 1


@pytest.mark.asyncio
async def test_animation_agent_ingest_and_batch_image_generate(tmp_path: Path) -> None:
    agent = AnimationAgent()
    agent._image_index = []
    fake_tool = SimpleNamespace(name="image_generate", capability="image_generate")
    agent.resolve_tool = lambda cap: fake_tool if cap == "image_generate" else None  # type: ignore[method-assign]

    async def _fake_call(cap: str, **kwargs):
        if cap == "image_generate":
            return ToolExecResult(
                status=ToolStatus.SUCCESS,
                tool_name="image_generate",
                output={
                    "ok": True,
                    "rel_path": "materials/image/anim_bg.png",
                    "sha256": "112233445566",
                    "provider": "openai",
                    "model": "gpt-image-1",
                    "workspace": str(tmp_path),
                },
            )
        if cap == "image_generate_batch":
            return ToolExecResult(
                status=ToolStatus.SUCCESS,
                tool_name="image_generate_batch",
                output={
                    "workspace": str(tmp_path),
                    "items": [
                        {"ok": True, "rel_path": "materials/image/b1.png", "provider": "openai", "model": "gpt-image-1"},
                        {"ok": True, "rel_path": "materials/image/b2.png", "provider": "openai", "model": "gpt-image-1"},
                    ],
                },
            )
        return ToolExecResult(status=ToolStatus.NOT_FOUND, tool_name=cap)

    agent.call_tool = AsyncMock(side_effect=_fake_call)  # type: ignore[method-assign]
    ctx = AgentContext(
        pipeline_id="task_anim_1",
        project_id="proj_1",
        persona_id="zam",
        category_plugin_id="knowledge_longform",
        topic="社区平台化变迁",
        extra_params={"workspace_root": str(tmp_path)},
    )
    input_data = SimpleNamespace(
        creative_brief={},
        script_skeleton={"scenes": [{"title": "图解对比", "ai_image_prompt": "扁平矢量风社区节点拓扑插图"}]},
    )

    added = await agent._ingest_ai_images(ctx, input_data, topic="社区平台化变迁")
    assert added == 1
    assert len(agent._image_index) == 1
    assert agent._image_index[0]["source"] == "image_generate"
    assert agent._image_index[0]["rel_path"] == "materials/image/anim_bg.png"

    batch_entries = await agent.generate_image_assets_batch(["插画A", "插画B"], context=ctx)
    assert len(batch_entries) == 2
    assert len(agent._image_index) == 3

    # 显式禁止生图时不调用
    agent.call_tool.reset_mock()
    forbid_ctx = AgentContext(
        pipeline_id="task_anim_2",
        project_id="proj_1",
        persona_id="zam",
        category_plugin_id="knowledge_longform",
        topic="社区平台化变迁",
        extra_params={"workspace_root": str(tmp_path), "allow_ai_image": False},
    )
    assert await agent._ingest_ai_images(forbid_ctx, input_data, topic="社区平台化变迁") == 0
    assert agent.call_tool.await_count == 0

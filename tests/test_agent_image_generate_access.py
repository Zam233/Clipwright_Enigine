"""验证插件工具反向声明 `supported_agents` 机制、引擎 Agent 白名单纯净性，以及 Material/Animation 的生图调用。"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from clipwright.agents.animation_agent import AnimationAgent
from clipwright.agents.edit_agent import EditAgent
from clipwright.agents.material_agent import MaterialAgent
from clipwright.agents.quality_agent import QualityAgent
from clipwright.schema.agent import AgentContext, MaterialInput
from clipwright.schema.tool import ToolExecResult, ToolStatus
from clipwright.services import subagent_policy
from clipwright.services.capability_matrix import TIER_MAP
from clipwright.tool.base import BaseTool, normalize_agent_target
from clipwright.tool.registry import ToolRegistry


def test_engine_agent_whitelists_contain_no_plugin_tools() -> None:
    """引擎层 Agent 的静态 tool_whitelist 严禁写死任何插件工具名。"""
    assert TIER_MAP == {}
    forbidden_plugin_prefixes = ("pv_engine_", "image_generate", "web_images", "visual_judge", "sfx_spotter")
    for cls in (MaterialAgent, AnimationAgent, EditAgent, QualityAgent):
        for name in cls.tool_whitelist:
            assert not name.startswith(forbidden_plugin_prefixes), (
                f"{cls.__name__}.tool_whitelist 不得硬编码插件工具 {name}"
            )
    assert MaterialAgent.tool_whitelist == ()
    assert EditAgent.tool_whitelist == ()
    assert QualityAgent.tool_whitelist == ()
    assert set(AnimationAgent.tool_whitelist) == {"list_animations", "describe_llm_mg", "preview_animation_clip"}


def test_plugin_tools_declare_supported_agents_and_engine_discovers_dynamically() -> None:
    """插件端通过 BaseTool.supported_agents 主动声明支持哪些 Agent，引擎实时聚合与卸载。"""
    assert normalize_agent_target("material_agent") == "material"
    assert normalize_agent_target("stage:animation") == "animation"
    assert normalize_agent_target("scene:A01") == "scene"
    assert normalize_agent_target("main") == "master"

    class _DummyPluginImageTool(BaseTool):
        name = "_test_plugin_image_gen"
        description = "测试插件生图工具"
        capability = "image_generate"
        capability_priority = 99
        permission_tier = "costly"
        agent_callable = True
        supported_agents = ("master", "material", "animation", "scene")

        async def execute(self, **kwargs):
            return ToolExecResult(status=ToolStatus.SUCCESS, tool_name=self.name, output={"ok": True})

    tool = _DummyPluginImageTool()
    ToolRegistry.register(tool, plugin_id="_test_plugin_img")
    try:
        # 1. ToolRegistry 引擎接口按插件声明返回
        assert "_test_plugin_image_gen" in ToolRegistry.tool_names_for_agent("material_agent")
        assert "_test_plugin_image_gen" in ToolRegistry.tool_names_for_agent("animation_agent")
        assert "_test_plugin_image_gen" in ToolRegistry.tool_names_for_agent("scene:A01")
        assert "_test_plugin_image_gen" not in ToolRegistry.tool_names_for_agent("edit_agent")
        assert "_test_plugin_image_gen" not in ToolRegistry.tool_names_for_agent("audio_agent")
        assert "image_generate" in ToolRegistry.capabilities_for_agent("material")

        # 2. BaseAgent.effective_tool_whitelist 动态合并引擎内置 + 插件反向声明
        assert "_test_plugin_image_gen" in MaterialAgent().effective_tool_whitelist()
        assert "_test_plugin_image_gen" in AnimationAgent().effective_tool_whitelist()
        assert "_test_plugin_image_gen" not in EditAgent().effective_tool_whitelist()
        assert "_test_plugin_image_gen" not in QualityAgent().effective_tool_whitelist()

        # 3. subagent_policy 动态聚合可选能力，同时反向校验未声明角色
        assert "image_generate" in subagent_policy.effective_optional_capabilities("material")
        assert "image_generate" in subagent_policy.effective_optional_capabilities("animation")
        assert "image_generate" not in subagent_policy.effective_optional_capabilities("research")

        subagent_policy.assert_tool_permitted("material", tool.name, tool_obj=tool)
        subagent_policy.assert_tool_permitted("animation", tool.name, tool_obj=tool)
        with pytest.raises(subagent_policy.SubagentPermissionError) as exc:
            subagent_policy.assert_tool_permitted("audio", tool.name, tool_obj=tool)
        assert exc.value.reason == "unsupported_agent"
    finally:
        ToolRegistry.unregister_by_plugin("_test_plugin_img")

    # 卸载后立即从有效白名单消失
    assert "_test_plugin_image_gen" not in MaterialAgent().effective_tool_whitelist()
    assert "_test_plugin_image_gen" not in AnimationAgent().effective_tool_whitelist()


def test_real_image_generate_plugin_declares_supported_agents() -> None:
    """内置插件 plugins/image_generate 工具在插件端声明支持 master/material/animation/scene。"""
    import importlib

    mod = importlib.import_module("plugins.image_generate.tool")
    for cls in (mod.ImageGenerateTool, mod.ImageGenerateBatchTool):
        tool = cls()
        assert tool.supports_agent("master")
        assert tool.supports_agent("material_agent")
        assert tool.supports_agent("animation_agent")
        assert tool.supports_agent("scene:A01")
        assert not tool.supports_agent("audio_agent")
        assert not tool.supports_agent("research")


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

"""视频类型插件依赖清单（<type_id>.plugins.json）解析、持久化与运行时拦截测试。"""

from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from clipwright.api import plugin as plugin_api
from clipwright.api import type_maker as tm
from clipwright.category.registry import CategoryRegistry
from clipwright.schema.creative_bundle import CapabilityPrefs, CreativeBundle
from clipwright.schema.creative_skill import CreativeSkill
from clipwright.services.creative_skill_store import get_creative_skill_store
from clipwright.services import type_plugin_requirements as tpr
from clipwright.services.type_plugin_requirements import (
    check_type_plugin_requirements,
    resolve_bundle_plugin_requirements,
)
from clipwright.skill import SkillRegistry
from clipwright.tool import ToolRegistry
from clipwright.tool.base import BaseTool, ToolExecResult, ToolStatus


class _DummyTool(BaseTool):
    def __init__(self, name: str, capability: str, plugin_id: str = "") -> None:
        self.name = name
        self.description = f"dummy {name}"
        self.capability = capability
        self.capability_priority = 10
        self.permission_tier = "read"
        self.dry_run_capable = True
        self._plugin_id = plugin_id

    async def execute(self, **kwargs):
        return ToolExecResult(status=ToolStatus.SUCCESS, tool_name=self.name, output={})


class _FakeLoader:
    def __init__(self, loaded: dict[str, str], discovered: list[str]) -> None:
        self._loaded_map = loaded
        self._discovered = discovered

    def list_loaded(self):
        return [
            SimpleNamespace(
                manifest=SimpleNamespace(id=pid, name=pname, version="1.2.0"),
            )
            for pid, pname in self._loaded_map.items()
        ]

    def discover(self):
        return list(self._discovered)


@pytest.fixture
def isolated_type_env(tmp_path, monkeypatch):
    monkeypatch.setattr(tm, "_USER_TYPES_DIR", tmp_path)
    monkeypatch.setattr(tm, "_USER_COVERS_DIR", tmp_path / "covers")
    monkeypatch.setattr(tpr, "_DEFAULT_USER_TYPES_DIR", tmp_path)
    created_types: list[str] = []
    registered_tools: list[str] = []
    registered_skills: list[str] = []
    registered_cskills: list[str] = []

    def _register_tool(name: str, capability: str, plugin_id: str = ""):
        tool = _DummyTool(name=name, capability=capability, plugin_id=plugin_id)
        ToolRegistry._tools[name] = tool
        registered_tools.append(name)
        return tool

    def _register_exec_skill(name: str, plugin_id: str = ""):
        sk = SimpleNamespace(name=name, _plugin_id=plugin_id)
        SkillRegistry._skills[name] = sk
        registered_skills.append(name)
        return sk

    def _register_cskill(skill_id: str, plugin_id: str = "", req_caps: list[str] | None = None):
        store = get_creative_skill_store()
        store.register_plugin_skill(
            CreativeSkill(
                id=skill_id,
                name=f"Plugin Skill {skill_id}",
                required_capabilities=list(req_caps or []),
                playbook_md="## Playbook",
            ),
            plugin_id=plugin_id,
        )
        registered_cskills.append(skill_id)

    yield SimpleNamespace(
        tmp_path=tmp_path,
        register_tool=_register_tool,
        register_exec_skill=_register_exec_skill,
        register_cskill=_register_cskill,
        created_types=created_types,
    )

    for tid in created_types:
        CategoryRegistry.unregister(tid)
    for tname in registered_tools:
        ToolRegistry._tools.pop(tname, None)
    for sname in registered_skills:
        SkillRegistry._skills.pop(sname, None)
    store = get_creative_skill_store()
    for cid in registered_cskills:
        store.unregister_plugin_skill(cid)


def test_resolve_requires_plugins_for_plugin_tools_and_skills_only(isolated_type_env):
    env = isolated_type_env
    env.register_tool("builtin_trim_probe", "cap_builtin_probe", plugin_id="")
    env.register_tool("web_images_probe", "cap_web_images_probe", plugin_id="web_media")
    env.register_tool("mg_plan_probe", "cap_mg_plan_probe", plugin_id="mg_animations")
    env.register_exec_skill("exec_sub_translate_probe", plugin_id="subtitle_translate")
    env.register_cskill(
        "plugin_motion_playbook",
        plugin_id="motion_pack",
        req_caps=["cap_mg_plan_probe"],
    )

    loader = _FakeLoader(
        loaded={
            "web_media": "网页媒体与事实判断",
            "mg_animations": "MG 动效插件",
            "subtitle_translate": "字幕翻译",
            "motion_pack": "高级动效方法论包",
        },
        discovered=["web_media", "mg_animations", "subtitle_translate", "motion_pack"],
    )

    bundle = CreativeBundle(
        capabilities=CapabilityPrefs(
            preferred=["cap_builtin_probe", "cap_web_images_probe"],
            disabled=["cap_mg_plan_probe"],  # disabled 不触发直接能力依赖，但会由 skill 传递触发
        ),
        skills=["plugin_motion_playbook", "exec_sub_translate_probe"],
    )

    manifest = resolve_bundle_plugin_requirements(
        bundle,
        type_id="demo_plugin_type",
        type_name="插件演示类型",
        loader=loader,
    )

    ids = [p.plugin_id for p in manifest.required_plugins]
    assert ids == ["mg_animations", "motion_pack", "subtitle_translate", "web_media"]
    by_id = {p.plugin_id: p for p in manifest.required_plugins}
    assert by_id["web_media"].install_required is True
    assert by_id["web_media"].enable_required is True
    assert by_id["web_media"].plugin_name == "网页媒体与事实判断"
    assert by_id["web_media"].reasons[0].kind == "capability"
    assert by_id["motion_pack"].reasons[0].kind == "creative_skill"
    assert by_id["mg_animations"].reasons[0].kind == "skill_capability"
    assert by_id["subtitle_translate"].reasons[0].kind == "skill"


@pytest.mark.asyncio
async def test_create_update_fork_delete_lifecycle_manages_plugins_json(isolated_type_env, monkeypatch):
    env = isolated_type_env
    env.register_tool("web_images_probe2", "cap_web_images_probe2", plugin_id="web_media")
    env.register_tool("sfx_probe2", "cap_sfx_probe2", plugin_id="sfx_spotter")
    loader = _FakeLoader(
        loaded={"web_media": "网页媒体", "sfx_spotter": "音效点位"},
        discovered=["web_media", "sfx_spotter"],
    )
    monkeypatch.setattr(plugin_api, "_loader", loader)

    # 1. Create -> writes <id>.plugins.json
    td = tm.TypeDefinition(
        id="my_plugin_type",
        name="需要网页媒体插件的类型",
        bundle=CreativeBundle(
            capabilities=CapabilityPrefs(preferred=["cap_web_images_probe2"]),
        ),
    )
    env.created_types.append("my_plugin_type")
    res = await tm.create_type(td)
    req_file = env.tmp_path / "my_plugin_type.plugins.json"
    assert req_file.is_file()
    raw_json = json.loads(req_file.read_text(encoding="utf-8"))
    assert raw_json["type_id"] == "my_plugin_type"
    assert [p["plugin_id"] for p in raw_json["required_plugins"]] == ["web_media"]
    assert raw_json["required_plugins"][0]["install_required"] is True
    assert raw_json["required_plugins"][0]["enable_required"] is True
    assert res["plugin_requirements"]["required_plugins"][0]["plugin_id"] == "web_media"

    # 2. Update -> refreshes <id>.plugins.json
    td_updated = tm.TypeDefinition(
        id="my_plugin_type",
        name="需要音效插件的类型",
        bundle=CreativeBundle(
            capabilities=CapabilityPrefs(required=["cap_sfx_probe2"]),
        ),
    )
    await tm.update_type("my_plugin_type", td_updated)
    raw_json_2 = json.loads(req_file.read_text(encoding="utf-8"))
    assert [p["plugin_id"] for p in raw_json_2["required_plugins"]] == ["sfx_spotter"]

    # 3. Fork -> writes <fork_id>.plugins.json
    env.created_types.append("my_plugin_type_fork")
    fork_res = await tm.fork_type(
        "my_plugin_type",
        tm.TypeForkRequest(new_id="my_plugin_type_fork", new_name="克隆版"),
    )
    fork_req_file = env.tmp_path / "my_plugin_type_fork.plugins.json"
    assert fork_req_file.is_file()
    assert fork_res["plugin_requirements"]["required_plugins"][0]["plugin_id"] == "sfx_spotter"

    # 4. Delete -> cleans up <id>.plugins.json
    await tm.delete_type("my_plugin_type_fork")
    assert not fork_req_file.exists()


@pytest.mark.asyncio
async def test_runtime_gate_blocks_when_required_plugin_disabled_or_missing(isolated_type_env, monkeypatch):
    env = isolated_type_env
    env.register_tool("web_images_probe3", "cap_web_images_probe3", plugin_id="web_media")
    env.register_tool("sfx_probe3", "cap_sfx_probe3", plugin_id="sfx_spotter")

    # 创建时两个插件都已启用 -> 成功生成 .plugins.json
    loader_all_on = _FakeLoader(
        loaded={"web_media": "网页媒体", "sfx_spotter": "音效点位"},
        discovered=["web_media", "sfx_spotter"],
    )
    monkeypatch.setattr(plugin_api, "_loader", loader_all_on)

    td = tm.TypeDefinition(
        id="gated_plugin_type",
        name="严格插件门控类型",
        bundle=CreativeBundle(
            capabilities=CapabilityPrefs(preferred=["cap_web_images_probe3", "cap_sfx_probe3"]),
        ),
    )
    env.created_types.append("gated_plugin_type")
    await tm.create_type(td)

    # 模拟运行时：web_media 已安装但被禁用，sfx_spotter 未安装
    loader_partial = _FakeLoader(
        loaded={},
        discovered=["web_media"],
    )
    monkeypatch.setattr(plugin_api, "_loader", loader_partial)

    check = check_type_plugin_requirements("gated_plugin_type", base_dir=env.tmp_path)
    assert check.ok is False
    assert check.disabled_plugins == ["web_media"]
    assert check.missing_plugins == ["sfx_spotter"]
    assert "sfx_spotter" in check.message and "web_media" in check.message

    # GET /{type_id}/plugin-requirements 返回完整清单一览 + 拦截状态
    api_req = await tm.get_type_plugin_requirements("gated_plugin_type")
    assert api_req["check"]["ok"] is False
    assert api_req["check"]["disabled_plugins"] == ["web_media"]
    assert api_req["check"]["missing_plugins"] == ["sfx_spotter"]

    # run_switch 拒绝切换到缺失必需插件的类型
    with pytest.raises(ValueError, match="sfx_spotter"):
        tm.run_switch(
            {
                "from_type": "knowledge_longform",
                "to_type": "gated_plugin_type",
                "allow_unknown": True,
            }
        )

    # start_harness_session 同样拒绝启动
    from clipwright.services.requirements_service import RequirementsService

    svc = RequirementsService.__new__(RequirementsService)
    with pytest.raises(ValueError, match="web_media"):
        await svc.start_harness_session(
            project_id="proj_gate_test",
            intake_text="帮我做一期科普视频",
            category_plugin_id="gated_plugin_type",
            schedule_task=False,
        )

    # 恢复两个插件启用后，校验全部通过
    monkeypatch.setattr(plugin_api, "_loader", loader_all_on)
    ok_check = check_type_plugin_requirements("gated_plugin_type", base_dir=env.tmp_path)
    assert ok_check.ok is True
    assert ok_check.missing_plugins == []
    assert ok_check.disabled_plugins == []


@pytest.mark.asyncio
async def test_capabilities_api_exposes_plugin_attribution(isolated_type_env, monkeypatch):
    env = isolated_type_env
    env.register_tool("custom_plug_tool", "cap_custom_plug_only", plugin_id="custom_demo_plug")
    monkeypatch.setattr(
        plugin_api,
        "_loader",
        _FakeLoader(
            loaded={"custom_demo_plug": "自定义演示插件"},
            discovered=["custom_demo_plug"],
        ),
    )
    data = await plugin_api.get_capabilities()
    details = {d["name"]: d for d in data["semantic_capability_details"]}
    assert "cap_custom_plug_only" in details
    assert details["cap_custom_plug_only"]["plugin_id"] == "custom_demo_plug"
    assert details["cap_custom_plug_only"]["plugin_name"] == "自定义演示插件"
    assert details["cap_custom_plug_only"]["builtin"] is False

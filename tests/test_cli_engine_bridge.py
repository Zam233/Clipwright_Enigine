"""M1-02：Engine 层 CLI_EXTENSION、通用插件自有工具代理与单阶段自由调度 API 测试。"""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from clipwright import cli as engine_cli
from clipwright.api import plugin as plugin_api
from clipwright.api import task as task_api
from clipwright.plugins.cli_registry import CliExtensionRegistry
from clipwright.plugins.contribution import (
    Contribution,
    ContributionKind,
    ContributionRegistry,
)
from clipwright.schema.stage import make_stage_result
from clipwright.schema.tool import ToolExecResult, ToolStatus
from clipwright.services import capability_matrix, task_blackboard
from clipwright.tool.base import BaseTool
from clipwright.tool.registry import ToolRegistry


@pytest.fixture(autouse=True)
def _isolate_registries():
    CliExtensionRegistry.clear()
    yield
    CliExtensionRegistry.clear()


def test_cli_extension_registration_and_teardown():
    class _DummyCliExt:
        def __init__(self) -> None:
            self.seen: list[list[str]] = []

        def dispatch(self, argv: list[str]) -> int:
            self.seen.append(list(argv))
            return 0

        def list_commands(self) -> list[str]:
            return ["doctor", "agent"]

    ext = _DummyCliExt()
    ContributionRegistry.declared_scope("plug_cli_demo", ["cli_extension:demo_cli"])
    rep = ContributionRegistry.register(
        "plug_cli_demo",
        [Contribution(ContributionKind.CLI_EXTENSION, "demo_cli", ext, meta={"priority": 50})],
    )
    assert rep.ok, rep.rejected
    assert CliExtensionRegistry.primary() is not None
    assert CliExtensionRegistry.primary().owner == "plug_cli_demo"
    assert engine_cli.main(["doctor", "--json"]) == 0
    assert ext.seen == [["doctor", "--json"]]

    # 卸载插件后同步回收
    ContributionRegistry.unregister_plugin("plug_cli_demo")
    assert CliExtensionRegistry.primary() is None
    assert capability_matrix.TIER_MAP == {}


def test_engine_cli_returns_exit_5_when_no_extension_enabled(monkeypatch, capsys):
    monkeypatch.setattr(engine_cli, "_bootstrap_cli_extensions", lambda: None)
    code = engine_cli.main(["status", "--json"])
    assert code == 5
    out = json.loads(capsys.readouterr().out)
    assert out["ok"] is False
    assert out["error"]["code"] == "cli_extension_unavailable"


@pytest.mark.asyncio
async def test_generic_self_owned_tool_proxy_and_contributions_passthrough(monkeypatch):
    class _ReadTool(BaseTool):
        name = "demo_dyn_read"
        permission_tier = "read"
        description = "read tool"

        async def execute(self, **kwargs):
            return ToolExecResult(status=ToolStatus.SUCCESS, tool_name=self.name, output={"pong": True})

    class _WriteTool(BaseTool):
        name = "demo_dyn_write"
        permission_tier = "write_local"
        description = "write tool"

        async def execute(self, **kwargs):
            return ToolExecResult(status=ToolStatus.SUCCESS, tool_name=self.name, output={"written": True})

    class _DangerTool(BaseTool):
        name = "demo_dyn_danger"
        permission_tier = "dangerous"
        description = "danger tool"

        async def execute(self, **kwargs):
            return ToolExecResult(status=ToolStatus.SUCCESS, tool_name=self.name, output={})

    class _Loader:
        @staticmethod
        def discover():
            return ["demo_dyn_plug"]

        @staticmethod
        def is_enabled(pid):
            return pid == "demo_dyn_plug"

        @staticmethod
        def get(pid):
            return object() if pid == "demo_dyn_plug" else None

    monkeypatch.setattr(plugin_api, "_loader", _Loader())
    ContributionRegistry.declared_scope(
        "demo_dyn_plug",
        [
            "tool:demo_dyn_read",
            "tool:demo_dyn_write",
            "tool:demo_dyn_danger",
            "ui_slot:demo_dyn_btn",
        ],
    )
    rep = ContributionRegistry.register(
        "demo_dyn_plug",
        [
            Contribution(ContributionKind.TOOL, "demo_dyn_read", _ReadTool()),
            Contribution(ContributionKind.TOOL, "demo_dyn_write", _WriteTool()),
            Contribution(ContributionKind.TOOL, "demo_dyn_danger", _DangerTool()),
            Contribution(
                ContributionKind.UI_SLOT,
                "demo_dyn_btn",
                {},
                meta={
                    "slot": "shell.topbar-actions",
                    "title": "Demo Topbar",
                    "presentation": "button-popover",
                    "routePattern": "*",
                    "trigger": {"icon": "CliBadge", "label": "CLI"},
                    "panel": {"width": 420},
                    "onOpenAction": {"endpoint": "/api/tool/execute", "method": "POST", "readOnly": True},
                },
            ),
        ],
    )
    assert rep.ok, rep.rejected
    try:
        # 1. 不在 _PLUGIN_PROXY_ALLOWED 硬编码清单中，也能经通用代理执行自有 read 工具
        assert "demo_dyn_plug" not in plugin_api._PLUGIN_PROXY_ALLOWED
        res = await plugin_api.plugin_proxy(
            "demo_dyn_plug",
            "post",
            plugin_api._PluginProxyBody(
                action="tool_read",
                payload={"name": "demo_dyn_read", "params": {}},
                contribution_id="demo_dyn_btn",
            ),
            None,
        )
        assert res["status"] == "success"
        assert res["output"]["pong"] is True

        # 2. tool_read 拒绝 write_local 工具（403）
        with pytest.raises(HTTPException) as ei_w:
            await plugin_api.plugin_proxy(
                "demo_dyn_plug",
                "post",
                plugin_api._PluginProxyBody(
                    action="tool_read",
                    payload={"name": "demo_dyn_write", "params": {}},
                ),
                None,
            )
        assert ei_w.value.status_code == 403

        # 3. dangerous 工具一律 403
        with pytest.raises(HTTPException) as ei_d:
            await plugin_api.plugin_proxy(
                "demo_dyn_plug",
                "post",
                plugin_api._PluginProxyBody(
                    action="tool",
                    payload={"name": "demo_dyn_danger", "params": {}},
                ),
                None,
            )
        assert ei_d.value.status_code == 403

        # 4. /api/plugin/contributions 透传新前端扩展字段
        listing = await plugin_api.list_contributions(kind="ui_slot", slot="shell.topbar-actions", owner="demo_dyn_plug")
        assert listing["total"] == 1
        item = listing["contributions"][0]
        assert item["presentation"] == "button-popover"
        assert item["trigger"]["icon"] == "CliBadge"
        assert item["panel"]["width"] == 420
        assert item["routePattern"] == "*"
        assert item["onOpenAction"]["readOnly"] is True
    finally:
        ContributionRegistry.unregister_plugin("demo_dyn_plug")
        ToolRegistry.unregister("demo_dyn_read")
        ToolRegistry.unregister("demo_dyn_write")
        ToolRegistry.unregister("demo_dyn_danger")


def test_direct_stage_dispatch_and_blackboard_endpoints(monkeypatch):
    app = FastAPI()
    app.include_router(task_api.router)
    client = TestClient(app)

    fake_task = SimpleNamespace(id="task_cli_01")

    class _FakeKernel:
        def get(self, tid: str):
            return fake_task if tid == "task_cli_01" else None

    monkeypatch.setattr(task_api, "_kernel", lambda: _FakeKernel())
    task_blackboard.put("task_cli_01", "script_skeleton", {"scenes": [{"title": "S1"}]})

    # 1. GET /api/task/stages 静态匹配在 /{task_id} 之前
    r_stages = client.get("/api/task/stages")
    assert r_stages.status_code == 200
    stages = {s["stage"] for s in r_stages.json()["stages"]}
    assert {"structure", "material", "edit", "animation", "audio", "quality"} <= stages

    # 2. GET /api/task/{id}/blackboard
    r_bb = client.get("/api/task/task_cli_01/blackboard?include_values=true")
    assert r_bb.status_code == 200
    bb_data = r_bb.json()
    assert bb_data["task_id"] == "task_cli_01"
    assert any(e["key"] == "script_skeleton" for e in bb_data["entries"])

    # 3. POST /api/task/{id}/stages/{stage}/run 自由调度单阶段
    seen_specs = []

    async def _fake_run_stage(task, spec):
        seen_specs.append((task.id, spec))
        return make_stage_result(
            stage=spec.stage,
            status="ok",
            summary="结构拆解完成",
            artifacts={"script_skeleton": {"scenes": [{"title": "S1"}]}},
            writes=["script_skeleton"],
            task_id=task.id,
            run_id=spec.run_id,
            attempt=spec.attempt,
        )

    from clipwright.services import stage_subagent
    monkeypatch.setattr(stage_subagent, "run_stage", _fake_run_stage)

    r_run = client.post(
        "/api/task/task_cli_01/stages/structure/run",
        json={"brief": "拆分成 3 个场景", "inputs": {"topic": "AI 视频"}, "merge": True},
    )
    assert r_run.status_code == 200, r_run.text
    body = r_run.json()
    assert body["stage"] == "structure"
    assert body["run_id"].startswith("cli_structure_")
    assert body["attempt"] >= 1
    assert body["result"]["status"] == "ok"
    assert seen_specs and seen_specs[0][1].args.get("brief") == "拆分成 3 个场景"

    # 4. 非法阶段返回 400
    r_bad = client.post("/api/task/task_cli_01/stages/unknown_stage/run", json={})
    assert r_bad.status_code == 400

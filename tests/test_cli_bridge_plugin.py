"""M3-06：cli_bridge 插件全生命周期、12 命令域、SSE 流式输出、退出码与顶部栏贡献测试。"""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest

from clipwright.plugins.cli_registry import CliExtensionRegistry
from clipwright.plugins.contribution import ContributionKind, ContributionRegistry
from clipwright.plugins.loader import PluginLoader
from clipwright.tool.registry import ToolRegistry
from plugins.cli_bridge.client import (
    EXIT_AUTH_DENIED,
    EXIT_CONNECTION_ERROR,
    EXIT_INVALID_ARGS,
    EXIT_OK,
    EXIT_TASK_FAILED,
)
from plugins.cli_bridge.commands import CliBridgeExtension
from plugins.cli_bridge.main import CliBridgeInfoTool


def _mock_transport(seen_requests: list[tuple[str, str, dict]]):
    def handler(req: httpx.Request) -> httpx.Response:
        seen_requests.append((req.method, req.url.path, dict(req.headers)))
        path = req.url.path
        if path == "/health":
            return httpx.Response(200, json={"status": "ok", "version": "0.1.0"})
        if path == "/api/task/stages":
            return httpx.Response(200, json={
                "count": 7,
                "stages": [{"stage": s} for s in ("requirements", "structure", "material", "edit", "animation", "audio", "quality")],
            })
        if path == "/api/plugin/health":
            return httpx.Response(200, json={"overall": "ok"})
        if path == "/api/tools":
            return httpx.Response(200, json={"count": 48, "items": []})
        if path == "/api/task" and req.method == "POST":
            return httpx.Response(200, json={"task": {"id": "t_100"}, "planned": True, "started": False})
        if path == "/api/task/t_100/stages/material/run":
            return httpx.Response(200, json={
                "task_id": "t_100", "stage": "material", "run_id": "cli_material_abc",
                "attempt": 1, "result": {"status": "ok", "summary": "素材匹配完成"},
            })
        if path == "/api/task/t_100/blackboard":
            return httpx.Response(200, json={"task_id": "t_100", "revision": 2, "count": 1, "entries": [{"key": "candidate_clips"}]})
        if path == "/api/task/t_100/events/stream":
            sse = (
                ": ping\n\n"
                'data: {"seq": 1, "kind": "progress", "message": "working"}\n\n'
                'data: {"seq": 2, "kind": "task_end", "detail": {"completed": ["edit"], "unfinished": []}}\n\n'
            )
            return httpx.Response(200, content=sse.encode("utf-8"), headers={"content-type": "text/event-stream"})
        if path == "/api/task/t_wait/events/stream":
            sse = 'data: {"seq": 1, "kind": "waiting_user", "message": "需要确认风格"}\n\n'
            return httpx.Response(200, content=sse.encode("utf-8"), headers={"content-type": "text/event-stream"})
        if path == "/api/tool/execute":
            body = json.loads(req.content.decode("utf-8"))
            return httpx.Response(200, json={"status": "success", "tool_name": body["name"], "output": {"total_cells": 16}})
        if path == "/api/project" and req.method == "GET":
            return httpx.Response(401, json={"detail": "invalid token"})
        if path == "/api/render/presets":
            raise httpx.ConnectError("connection refused")
        return httpx.Response(200, json={"ok": True, "path": path})

    return httpx.MockTransport(handler)


def test_cli_bridge_plugin_load_contributions_and_teardown():
    plugins_dir = Path(__file__).resolve().parents[1] / "plugins"
    loader = PluginLoader(plugin_dir=plugins_dir)
    # 确保测试前未残留
    if loader.get("cli_bridge") is not None:
        loader.unload("cli_bridge")

    inst = loader.load("cli_bridge")
    assert inst is not None
    try:
        # 1. CLI_EXTENSION 已注册
        rec = CliExtensionRegistry.get("cli_bridge")
        assert rec is not None and rec.owner == "cli_bridge"
        assert "agent" in rec.list_commands()

        # 2. 只读工具 cli_bridge_info 已注册
        tool = ToolRegistry.get("cli_bridge_info")
        assert tool is not None and tool.permission_tier == "read"

        # 3. 前端顶部栏 ui_slot 贡献完整（挂载在最上方顶部栏 shell.topbar-actions，图标带 CLI 字样）
        ui_items = [
            item for owner, item in ContributionRegistry.list(ContributionKind.UI_SLOT)
            if owner == "cli_bridge" and item.id == "cli_bridge_launcher"
        ]
        assert len(ui_items) == 1
        meta = ui_items[0].meta
        assert meta["slot"] == "shell.topbar-actions"
        assert meta["presentation"] == "button-popover"
        assert meta["trigger"]["icon"] == "CliBadge"
        assert meta["onOpenAction"]["readOnly"] is True
    finally:
        loader.unload("cli_bridge")

    # 卸载/禁用后三项贡献全部回收，零残留
    assert CliExtensionRegistry.get("cli_bridge") is None
    assert ToolRegistry.get("cli_bridge_info") is None
    remaining_ui = [
        item for owner, item in ContributionRegistry.list(ContributionKind.UI_SLOT)
        if owner == "cli_bridge"
    ]
    assert remaining_ui == []


@pytest.mark.asyncio
async def test_cli_bridge_info_inlines_url_and_token_or_omits_empty_token(monkeypatch):
    tool = CliBridgeInfoTool()
    res_with_tok = await tool.execute(
        client_api_url="http://127.0.0.1:8080",
        client_api_token="my-local-secret-token",
    )
    assert res_with_tok.status == "success"
    out = res_with_tok.output
    assert out["api_url"] == "http://127.0.0.1:8080"
    assert out["api_token"] == "my-local-secret-token"
    assert "--token my-local-secret-token" in out["prompt_generic"]
    assert "SKILL.md" in out["prompt_generic"]

    # 未配置令牌时自然省略 --token
    monkeypatch.delenv("CLIPWRIGHT_API_TOKEN", raising=False)
    from clipwright.config import settings
    monkeypatch.setattr(settings, "api_token", "")
    res_no_tok = await tool.execute(client_api_url="http://127.0.0.1:8080", client_api_token="")
    assert "--token" not in res_no_tok.output["prompt_generic"]


def test_cli_commands_json_sse_exit_codes_and_dangerous_block(tmp_path: Path, capsys):
    seen: list[tuple[str, str, dict]] = []
    ext = CliBridgeExtension(transport=_mock_transport(seen))

    # 1. doctor（全局参数放子命令前/后均可）
    rc = ext.dispatch(["--url", "http://test.local", "--token", "tok123", "doctor", "--json"])
    assert rc == EXIT_OK
    doc = json.loads(capsys.readouterr().out)
    assert doc["ok"] is True
    assert doc["data"]["stages_count"] == 7
    assert any(h.get("authorization") == "Bearer tok123" for _, _, h in seen)

    # 2. 单阶段子 Agent 自由调度 + 黑板查询
    rc = ext.dispatch([
        "agent", "run", "material", "--task", "t_100", "--brief", "优先本地实拍",
        "--url", "http://test.local", "--json",
    ])
    assert rc == EXIT_OK
    run_out = json.loads(capsys.readouterr().out)
    assert run_out["data"]["run_id"] == "cli_material_abc"

    rc = ext.dispatch(["agent", "blackboard", "--task", "t_100", "--url", "http://test.local", "--json"])
    assert rc == EXIT_OK
    assert json.loads(capsys.readouterr().out)["data"]["revision"] == 2

    # 3. 原子工具调用（@file.json 参数文件）
    pf = tmp_path / "grid_params.json"
    pf.write_text(json.dumps({"video_path": "materials/video/demo.mp4"}), encoding="utf-8")
    rc = ext.dispatch([
        "tool", "run", "video_timeline_grid", "--params", f"@{pf}",
        "--url", "http://test.local", "--json",
    ])
    assert rc == EXIT_OK
    assert json.loads(capsys.readouterr().out)["data"]["output"]["total_cells"] == 16

    # 4. dangerous 工具被拦截（退出码 3）
    rc = ext.dispatch(["tool", "run", "run_shell", "--params", '{"command":"ls"}', "--json"])
    assert rc == EXIT_AUTH_DENIED
    err_d = json.loads(capsys.readouterr().out)
    assert err_d["ok"] is False and err_d["error"]["code"] == "dangerous_tool_blocked"

    # 5. SSE 流式 task wait（正常终态 -> 0；waiting_user -> 5）
    rc = ext.dispatch(["task", "wait", "t_100", "--stream", "--url", "http://test.local", "--json"])
    assert rc == EXIT_OK
    lines = [json.loads(line) for line in capsys.readouterr().out.strip().splitlines()]
    assert lines[0]["kind"] == "progress"
    assert lines[-1]["ok"] is True

    rc = ext.dispatch(["task", "wait", "t_wait", "--url", "http://test.local", "--json"])
    assert rc == EXIT_TASK_FAILED
    assert json.loads(capsys.readouterr().out)["ok"] is False

    # 6. 鉴权失败 -> 3；连接失败 -> 4；非法 JSON -> 2
    assert ext.dispatch(["project", "list", "--url", "http://test.local", "--json"]) == EXIT_AUTH_DENIED
    capsys.readouterr()
    assert ext.dispatch(["render", "presets", "--url", "http://test.local", "--json"]) == EXIT_CONNECTION_ERROR
    capsys.readouterr()
    assert ext.dispatch(["tool", "run", "media_probe", "--params", "{bad_json", "--json"]) == EXIT_INVALID_ARGS
    capsys.readouterr()

    # 7. skill-doc install（复制 SKILL.md + REFERENCE.md，默认不覆盖，--force 覆盖）
    target_dir = tmp_path / "installed_skill"
    assert ext.dispatch(["skill-doc", "install", "--target", str(target_dir), "--json"]) == EXIT_OK
    ins = json.loads(capsys.readouterr().out)
    assert (target_dir / "SKILL.md").is_file()
    assert (target_dir / "REFERENCE.md").is_file()
    assert len(ins["data"]["installed_files"]) == 2

    assert ext.dispatch(["skill-doc", "install", "--target", str(target_dir), "--json"]) == EXIT_INVALID_ARGS
    capsys.readouterr()
    assert ext.dispatch(["skill-doc", "install", "--target", str(target_dir), "--force", "--json"]) == EXIT_OK
    capsys.readouterr()

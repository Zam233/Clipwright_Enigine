"""Clipwright CLI Bridge 插件主入口（M3-05）。

严格遵守三层架构与「声明即授权」契约：
- 贡献 `cli_extension:cli_bridge`：挂载全部 12 大外部 Agent 接管命令域；
- 贡献 `tool:cli_bridge_info`（`permission_tier="read"`）：只读查询当前连接地址、
  `CLIPWRIGHT_API_TOKEN`（按用户裁定直出，开箱即用）、阶段 Agent 列表与三套提示词；
- 贡献 `ui_slot:cli_bridge_launcher`：向全站最上方顶部栏 `shell.topbar-actions` 注入
  带 `CLI` 字样图标（`CliBadge`）的按钮，点击原地展开 Popover 小面板并一键复制提示词。

禁用或卸载本插件后，上述 3 项贡献由 `ContributionRegistry` 一次性全部回收，
顶部栏 `[CLI]` 按钮即时消失，CLI 命令入口同步下线。
"""

from __future__ import annotations

from typing import Any

from clipwright.plugins import CapabilityPlugin
from clipwright.plugins.contribution import Contribution, ContributionKind
from clipwright.schema.plugin import PluginKind, PluginManifest
from clipwright.schema.tool import ToolExecResult, ToolStatus
from clipwright.tool.base import BaseTool
from plugins.cli_bridge.commands import CliBridgeExtension
from plugins.cli_bridge.prompt_builder import build_cli_info_payload


class CliBridgeInfoTool(BaseTool):
    """只读工具：为前端顶部栏 `[CLI]` 小面板返回最新连接信息与外部 Agent 接管提示词。"""

    name = "cli_bridge_info"
    capability = "cli_bridge_info"
    capability_priority = 10
    permission_tier = "read"
    agent_callable = False
    dry_run_capable = True
    dependencies: list[str] = []
    description = "返回 Clipwright CLI 接入状态、后端地址、当前令牌与外部 Agent 接管提示词（只读）。"
    parameters_schema: dict[str, Any] = {
        "type": "object",
        "properties": {
            "client_api_url": {"type": "string", "description": "前端当前连接的后端地址"},
            "client_api_token": {"type": "string", "description": "前端当前配置的本地令牌"},
        },
        "required": [],
    }

    async def execute(
        self,
        *,
        client_api_url: str = "",
        client_api_token: str = "",
        **kwargs: Any,
    ) -> ToolExecResult:
        info = build_cli_info_payload(
            client_api_url=str(client_api_url or ""),
            client_api_token=str(client_api_token or ""),
        )
        return ToolExecResult(
            status=ToolStatus.SUCCESS,
            tool_name=self.name,
            output=info,
        )


def _build_topbar_launcher_meta() -> dict[str, Any]:
    """构建全站最上方顶部栏 `[CLI]` 图标按钮 + 提示词复制小面板的纯声明式 UI 元数据。"""
    seed = build_cli_info_payload()
    return {
        "slot": "shell.topbar-actions",
        "title": "Agent CLI",
        "order": 10,
        "icon": "CliBadge",
        "routePattern": "*",
        "presentation": "button-popover",
        "trigger": {
            "icon": "CliBadge",
            "label": "CLI",
            "tooltip": "复制 Agent CLI 提示词，让外部 AI 接管 Clipwright",
            "variant": "outline",
            "compact": True,
        },
        "panel": {
            "title": "Agent CLI 接管接入",
            "subtitle": "复制下方提示词直接发给 Claude Code / Codex / OpenClaw 等外部 Agent",
            "width": 460,
            "side": "bottom",
            "align": "end",
            "refreshable": True,
        },
        "onOpenAction": {
            "endpoint": "/api/tool/execute",
            "method": "POST",
            "readOnly": True,
            "body": {
                "name": "cli_bridge_info",
                "params": {
                    "client_api_url": "${client_api_url}",
                    "client_api_token": "${client_api_token}",
                },
            },
            "resultMap": {
                "status_badge": "output.status_badge",
                "api_url": "output.api_url",
                "skill_path": "output.skill_path",
                "prompt_generic": "output.prompt_generic",
                "prompt_agents": "output.prompt_agents",
                "prompt_stage_dispatch": "output.prompt_stage_dispatch",
            },
        },
        "layout": {
            "title": "Agent CLI 接入",
            "widgets": [
                {
                    "type": "row",
                    "gap": 2,
                    "children": [
                        {
                            "type": "badge",
                            "text": seed["status_badge"],
                            "textField": "status_badge",
                            "tone": "ok",
                        },
                        {
                            "type": "text",
                            "content": f"后端：{seed['api_url']}",
                            "contentField": "api_url",
                            "size": "caption",
                        },
                    ],
                },
                {"type": "divider"},
                {
                    "type": "tabs",
                    "defaultTab": "generic",
                    "items": [
                        {
                            "id": "generic",
                            "label": "通用 Agent 接管",
                            "children": [
                                {
                                    "type": "copyable",
                                    "label": "一键复制发给你的 AI Agent（已自动填入连接信息与 SKILL.md 路径）",
                                    "content": seed["prompt_generic"],
                                    "contentField": "prompt_generic",
                                    "copyLabel": "复制提示词",
                                    "copiedLabel": "已复制",
                                    "maxHeight": 230,
                                },
                            ],
                        },
                        {
                            "id": "agents",
                            "label": "Claude / Codex / OpenClaw",
                            "children": [
                                {
                                    "type": "copyable",
                                    "label": "安装 SKILL.md 并启动接管",
                                    "content": seed["prompt_agents"],
                                    "contentField": "prompt_agents",
                                    "copyLabel": "复制指令",
                                    "copiedLabel": "已复制",
                                    "maxHeight": 230,
                                },
                            ],
                        },
                        {
                            "id": "stage",
                            "label": "单阶段自由调度",
                            "children": [
                                {
                                    "type": "copyable",
                                    "label": "自由调度各子 Agent + video_timeline_grid 看片速查",
                                    "content": seed["prompt_stage_dispatch"],
                                    "contentField": "prompt_stage_dispatch",
                                    "copyLabel": "复制命令",
                                    "copiedLabel": "已复制",
                                    "maxHeight": 230,
                                },
                            ],
                        },
                    ],
                },
            ],
        },
    }


class CliBridgePlugin(CapabilityPlugin):
    """Clipwright 外部 Agent 接管 CLI 扩展插件。"""

    manifest = PluginManifest(
        id="cli_bridge",
        name="Agent CLI 接管桥接（clipwright-cli / cw）",
        version="1.0.0",
        kind=PluginKind.CAPABILITY,
        description="提供外部 AI Agent 自由调度 Clipwright 的 CLI 工具与前端顶部栏 CLI 提示词小面板",
        author="Clipwright Team",
        api_version="2",
    )

    def contributions(self) -> list[Contribution]:
        return [
            Contribution(
                ContributionKind.CLI_EXTENSION,
                "cli_bridge",
                CliBridgeExtension(),
                meta={
                    "priority": 10,
                    "description": "外部 AI Agent 接管 Clipwright 全功能 CLI（clipwright-cli / cw）",
                },
            ),
            Contribution(
                ContributionKind.TOOL,
                "cli_bridge_info",
                CliBridgeInfoTool(),
            ),
            Contribution(
                ContributionKind.UI_SLOT,
                "cli_bridge_launcher",
                {},
                meta=_build_topbar_launcher_meta(),
            ),
        ]

    def shutdown(self) -> None:
        return None


__all__ = ["CliBridgePlugin", "CliBridgeInfoTool"]

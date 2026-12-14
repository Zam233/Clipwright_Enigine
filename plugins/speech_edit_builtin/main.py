"""speech_edit_builtin 插件入口（#13）：口播剪辑执行能力。"""

from __future__ import annotations

import json
from typing import Any

from clipwright.plugins import CapabilityPlugin
from clipwright.plugins.contribution import Contribution, ContributionKind
from clipwright.schema.harness_entry import SpeechEditPlan
from clipwright.schema.plugin import PluginKind, PluginManifest
from clipwright.schema.tool import ToolExecResult, ToolStatus
from clipwright.services import speech_edit as se
from clipwright.tool.base import BaseTool


class SpeechEditApplyTool(BaseTool):
    """把模型的 SpeechEditPlan（口播剪辑决策）落到时间线。

    - 判断（保留/删除）由主 Agent 的模型生成，本工具不替模型决策；
    - 本工具只做校验 + 执行（源内裁切、原声同步、字幕重映射）；
    - 可被第三方插件以更高 capability_priority 接管（不改 Agent 源码）。
    """

    name = "speech_edit_apply"
    capability = "speech_edit_apply"
    capability_priority = 10
    permission_tier = "write_local"
    agent_callable = True
    dry_run_capable = True
    supported_agents = ("master", "edit", "audio", "scene", "quality")
    dependencies: list[str] = []
    description = (
        "把口播剪辑决策（SpeechEditPlan）落到时间线：按保留片段对原视频/原声音频同步源内裁切、"
        "删除段跳剪、字幕按保留语音时间重映射。需传 plan（或 task 黑板已有最新 plan）；"
        "dry_run=true 只校验不写入。"
    )
    parameters_schema = {
        "type": "object",
        "properties": {
            "task_id": {"type": "string", "description": "任务 ID（宿主自动注入）"},
            "project_id": {"type": "string", "description": "项目/工作区 ID（宿主自动注入）"},
            "workspace_root": {"type": "string", "description": "工作区根（宿主自动注入）"},
            "plan": {
                "type": "object",
                "description": "SpeechEditPlan：{plan_id, version, source_asset_id, source_path, source_duration_sec, items:[{id,action,src_start_sec,src_end_sec,order,reason_code,reason,text,source}], overlays:[], ...}",
            },
            "dry_run": {"type": "boolean", "default": False},
            "idempotency_key": {"type": "string"},
        },
        "required": [],
    }

    async def execute(
        self,
        *,
        plan: Any = None,
        task_id: str = "",
        project_id: str = "",
        workspace_root: str = "",
        dry_run: bool = False,
        idempotency_key: str = "",
        **kwargs: Any,
    ) -> ToolExecResult:
        raw_plan: Any = plan
        if isinstance(raw_plan, str):
            try:
                raw_plan = json.loads(raw_plan)
            except Exception as exc:  # noqa: BLE001
                return ToolExecResult(status=ToolStatus.ERROR, tool_name=self.name,
                                      error=f"plan 不是有效 JSON: {exc}")
        if raw_plan is None and task_id:
            raw_plan = se.load_latest_plan(task_id)
        if not isinstance(raw_plan, dict):
            return ToolExecResult(
                status=ToolStatus.ERROR, tool_name=self.name,
                error="缺少口播剪辑决策 plan（请先生成 SpeechEditPlan，或任务黑板已有最新 plan）",
            )
        try:
            sp_plan = SpeechEditPlan.model_validate(raw_plan)
        except Exception as exc:  # noqa: BLE001
            return ToolExecResult(status=ToolStatus.ERROR, tool_name=self.name,
                                  error=f"SpeechEditPlan 校验失败: {exc}")

        timeline = se.load_task_timeline(task_id) if task_id else None
        if timeline is None and project_id:
            timeline = se.load_project_timeline(project_id) or None
        if timeline is None:
            from clipwright.schema.timeline import Timeline

            timeline = Timeline()

        try:
            res = se.apply_speech_edit_plan(
                timeline, sp_plan,
                task_id=str(task_id or ""), project_id=str(project_id or ""),
                workspace_root=str(workspace_root or ""),
                dry_run=bool(dry_run), idempotency_key=str(idempotency_key or ""),
            )
        except Exception as exc:  # noqa: BLE001
            return ToolExecResult(status=ToolStatus.ERROR, tool_name=self.name, error=str(exc))
        if not res.ok:
            return ToolExecResult(status=ToolStatus.ERROR, tool_name=self.name,
                                  error=res.error or "口播剪辑应用失败", output=res.to_public())
        if not dry_run and res.timeline is not None:
            # 让紧随其后的工具能看到最新黑板时间线（服务已写入；这里确保本地缓存一致）
            pass
        return ToolExecResult(
            status=ToolStatus.SUCCESS, tool_name=self.name,
            output=res.to_public(),
        )


class SpeechEditBuiltinPlugin(CapabilityPlugin):
    manifest = PluginManifest(
        id="speech_edit_builtin",
        name="口播剪辑执行能力",
        version="1.0.0",
        kind=PluginKind.CAPABILITY,
        description=SpeechEditApplyTool.description,
        author="Clipwright Team",
    )

    def contributions(self) -> list[Any]:
        return [Contribution(ContributionKind.TOOL, "speech_edit_apply", SpeechEditApplyTool())]

    def shutdown(self) -> None:
        pass


__all__ = ["SpeechEditApplyTool", "SpeechEditBuiltinPlugin"]

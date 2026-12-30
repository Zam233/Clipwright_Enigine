"""`video_timeline_grid` —— 视频时间轴网格（Contact-Sheet Grid）只读原子工具（M1-02）。

把任意本地视频（或指定区间 ``[start_sec, end_sec)``）按固定间隔或自适应间隔切成多页
高对比度接触表网格，每格压印格号（``#01..#NN``）与时间码（``MM:SS.d``），并输出带精确
整数 ``timestamp_ticks``（120000 tick/s）的结构化清单，供 LLM 做两阶段全片视觉把握：
- 阶段一：全片粗览（默认 4×4，自适应间隔）掌握整体叙事与事件分布；
- 阶段二：局部放大（传入 ``start_sec`` / ``end_sec`` + 细粒度 ``interval_sec``）精准定位切点。

同时支持 ``frames`` 参数（``frames_mode``），可将多张本地图或策略允许的 Web 候选
故事板预览帧（如 Pexels ``video_pictures``）免下载合成对比网格。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from clipwright.schema.edit_material import MaterialScopePolicy
from clipwright.schema.tool import ToolExecResult, ToolStatus
from clipwright.services.timeline_grid import (
    generate_frames_contact_sheet,
    generate_video_timeline_grid,
)
from clipwright.tool.base import BaseTool


def _resolve_workspace_dir(workspace_root: str = "", project_id: str = "") -> Path | None:
    raw = str(workspace_root or "").strip()
    if raw:
        p = Path(raw).expanduser().resolve()
        if p.is_dir():
            return p
    pid = str(project_id or "").strip()
    if pid:
        try:
            from clipwright.services.workspace import Workspace

            ws = Workspace(pid)
            if ws.exists:
                root = ws.dirs().root.expanduser().resolve()
                if root.is_dir():
                    return root
        except Exception:  # noqa: BLE001
            pass
    return None


def _resolve_safe_video_path(
    video_path: str,
    *,
    workspace_dir: Path | None,
) -> Path:
    raw = str(video_path or "").strip()
    if not raw:
        raise ValueError("video_path 不能为空")
    candidate = Path(raw).expanduser()
    if not candidate.is_absolute():
        if workspace_dir is not None:
            resolved = (workspace_dir / candidate).resolve()
            try:
                resolved.relative_to(workspace_dir)
            except ValueError as exc:
                raise PermissionError(f"路径越出工作区边界: {video_path}") from exc
            return resolved
        return candidate.resolve()
    resolved = candidate.resolve()
    if workspace_dir is not None:
        # 绝对路径位于工作区内或临时目录允许通过；拒绝跨工作区穿越的相对段已由 resolve 处理
        if not resolved.is_file():
            raise FileNotFoundError(f"视频文件不存在: {resolved}")
    return resolved


def _coerce_policy(
    policy: Any = None,
    *,
    local_only: bool = False,
    project_only: bool = False,
    project_id: str = "",
) -> MaterialScopePolicy:
    base = MaterialScopePolicy(
        project_id=str(project_id or ""),
        local_only=bool(local_only),
        project_only=bool(project_only),
    )
    if isinstance(policy, MaterialScopePolicy):
        return base.intersect(policy)
    if isinstance(policy, dict):
        try:
            return base.intersect(MaterialScopePolicy.model_validate(policy))
        except Exception:  # noqa: BLE001
            return base
    return base


class VideoTimelineGridTool(BaseTool):
    """按时间轴间隔生成带时间戳与格号标注的接触表网格（只读确定性原子工具）。"""

    name = "video_timeline_grid"
    capability = "video_timeline_grid"
    capability_priority = 10
    permission_tier = "read"
    agent_callable = True
    dry_run_capable = True
    supported_agents: tuple[str, ...] = (
        "master_agent",
        "material_agent",
        "edit_agent",
        "quality_agent",
    )
    dependencies: list[str] = ["ffmpeg"]
    description = (
        "按固定或自适应时间轴间隔将视频切成多宫格接触表图片，每格压印高对比度格号(#01..)与"
        "时间戳(MM:SS.d)，并返回精确到整数 tick 的单元格清单；支持 start_sec/end_sec 局部放大、"
        "分页翻页、dry_run 仅规划以及 frames 模式拼合候选预览图。"
    )
    parameters_schema: dict[str, Any] = {
        "type": "object",
        "properties": {
            "video_path": {
                "type": "string",
                "description": "视频路径（支持工作区相对路径或本地绝对路径；frames 模式可省略）",
            },
            "asset_id": {"type": "string", "description": "可选资产 ID（写入清单便于溯源）"},
            "start_sec": {"type": "number", "default": 0.0, "minimum": 0.0},
            "end_sec": {"type": "number", "description": "结束秒数（省略则到片尾）"},
            "interval_sec": {
                "type": "number",
                "minimum": 0.1,
                "description": "固定采样间隔（秒）；省略时按 target_frames 自动吸附易读步长",
            },
            "target_frames": {
                "type": "integer",
                "default": 16,
                "minimum": 1,
                "maximum": 64,
                "description": "自适应模式下期望总帧数（默认 16）",
            },
            "cols": {"type": "integer", "default": 4, "minimum": 1, "maximum": 8},
            "rows": {"type": "integer", "default": 4, "minimum": 1, "maximum": 8},
            "max_pages": {"type": "integer", "default": 4, "minimum": 1, "maximum": 8},
            "page": {"type": "integer", "minimum": 1, "description": "指定返回单页（1-indexed）"},
            "cell_width": {"type": "integer", "default": 320, "minimum": 160, "maximum": 640},
            "image_format": {"type": "string", "enum": ["jpeg", "png"], "default": "jpeg"},
            "show_timestamps": {"type": "boolean", "default": True},
            "show_cell_index": {"type": "boolean", "default": True},
            "show_header": {"type": "boolean", "default": True},
            "dry_run": {"type": "boolean", "default": False},
            "frames": {
                "type": "array",
                "items": {"type": "object"},
                "description": "frames 模式输入：[{path_or_url, label, timestamp_sec?, source_ref?}]",
            },
            "title": {"type": "string", "description": "frames 模式页眉标题"},
            "workspace_root": {"type": "string"},
            "project_id": {"type": "string"},
            "local_only": {"type": "boolean", "default": False},
            "project_only": {"type": "boolean", "default": False},
        },
        "required": [],
    }

    async def execute(
        self,
        *,
        video_path: str = "",
        asset_id: str = "",
        start_sec: float = 0.0,
        end_sec: float | None = None,
        interval_sec: float | None = None,
        target_frames: int = 16,
        cols: int = 4,
        rows: int = 4,
        max_pages: int = 4,
        page: int | None = None,
        cell_width: int = 320,
        image_format: str = "jpeg",
        show_timestamps: bool = True,
        show_cell_index: bool = True,
        show_header: bool = True,
        dry_run: bool = False,
        frames: list[dict[str, Any]] | None = None,
        title: str = "frames_preview",
        workspace_root: str = "",
        project_id: str = "",
        local_only: bool = False,
        project_only: bool = False,
        policy: Any = None,
        **kwargs: Any,
    ) -> ToolExecResult:
        ws_dir = _resolve_workspace_dir(workspace_root, project_id)
        eff_policy = _coerce_policy(
            policy,
            local_only=local_only,
            project_only=project_only,
            project_id=project_id,
        )

        # frames_mode：拼合多张本地图或策略允许的 Web 预览帧
        if frames is not None:
            try:
                manifest = await generate_frames_contact_sheet(
                    frames,
                    title=str(title or "frames_preview"),
                    cols=cols,
                    rows=rows,
                    max_pages=max_pages,
                    cell_width=cell_width,
                    image_format=image_format,
                    policy=eff_policy,
                    workspace_root=ws_dir,
                )
            except PermissionError as exc:
                return ToolExecResult(
                    status=ToolStatus.ERROR,
                    tool_name=self.name,
                    error=str(exc),
                )
            except Exception as exc:  # noqa: BLE001
                return ToolExecResult(
                    status=ToolStatus.ERROR,
                    tool_name=self.name,
                    error=f"frames 模式网格生成失败: {exc}",
                )
            return ToolExecResult(
                status=ToolStatus.SUCCESS,
                tool_name=self.name,
                output=manifest.model_dump(mode="json"),
            )

        # video 模式
        try:
            resolved_path = _resolve_safe_video_path(video_path, workspace_dir=ws_dir)
            manifest = await generate_video_timeline_grid(
                resolved_path,
                asset_id=str(asset_id or ""),
                start_sec=float(start_sec or 0.0),
                end_sec=float(end_sec) if end_sec is not None else None,
                interval_sec=float(interval_sec) if interval_sec is not None else None,
                target_frames=int(target_frames or 16),
                cols=int(cols or 4),
                rows=int(rows or 4),
                max_pages=int(max_pages or 4),
                page=int(page) if page is not None else None,
                cell_width=int(cell_width or 320),
                image_format=str(image_format or "jpeg"),
                show_timestamps=bool(show_timestamps),
                show_cell_index=bool(show_cell_index),
                show_header=bool(show_header),
                dry_run=bool(dry_run),
                workspace_root=ws_dir,
            )
        except (ValueError, FileNotFoundError, PermissionError) as exc:
            return ToolExecResult(
                status=ToolStatus.ERROR,
                tool_name=self.name,
                error=str(exc),
            )
        except Exception as exc:  # noqa: BLE001
            return ToolExecResult(
                status=ToolStatus.ERROR,
                tool_name=self.name,
                error=f"视频时间轴网格生成失败: {exc}",
            )

        return ToolExecResult(
            status=ToolStatus.SUCCESS,
            tool_name=self.name,
            output=manifest.model_dump(mode="json"),
        )


__all__ = ["VideoTimelineGridTool"]

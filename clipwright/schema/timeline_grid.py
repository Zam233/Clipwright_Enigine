"""视频时间轴网格（Timeline Contact-Sheet Grid）与两阶段解读数据契约（M0-01）。

内部时间戳同步提供秒（float）与整数 tick（120000 tick/s），用于：
1. ``video_timeline_grid`` 原子工具输出确定性单元格清单 ``TimelineGridManifest``；
2. ``VisionService.analyze_timeline_grid`` 输出严格绑定格号的全片宏观图 ``GridOverviewSummary``；
3. ``frames_mode`` 下将外部图库多帧预览图（如 Pexels ``video_pictures``）拼为对比接触表。
"""

from __future__ import annotations

from typing import Any, Literal, Optional

from pydantic import BaseModel, Field

SCHEMA_VERSION = 1


class GridCell(BaseModel):
    """接触表网格中的单个帧单元。"""

    cell_index: int = Field(ge=1, description="全局 1-indexed 格号 (#01..#NN)")
    page_index: int = Field(ge=1, description="所属 1-indexed 页码")
    row: int = Field(ge=0, description="页内 0-indexed 行号")
    col: int = Field(ge=0, description="页内 0-indexed 列号")
    timestamp_sec: float = Field(ge=0.0, description="实际采样时间点（秒）")
    timestamp_ticks: int = Field(ge=0, description="整数时间戳（120000 tick/s）")
    timecode: str = Field(default="00:00.0", description="可读时间码 MM:SS.d 或 HH:MM:SS")
    bbox_norm: list[float] = Field(
        default_factory=lambda: [0.0, 0.0, 0.0, 0.0],
        description="单元格在所属页图片中的归一化包围盒 [x, y, w, h]",
    )
    luma_mean: Optional[float] = Field(
        default=None, ge=0.0, le=1.0, description="灰度亮度均值 (0..1)"
    )
    is_black_frame: bool = Field(default=False, description="确定性黑帧标记")
    decode_error: bool = Field(default=False, description="该格抽帧/读图是否失败")
    label: str = Field(default="", description="frames_mode 候选标签（如 C03 #02）")
    source_ref: str = Field(default="", description="frames_mode 关联的 asset_id 或来源路径")


class GridPage(BaseModel):
    """接触表网格单页元信息。"""

    page_index: int = Field(ge=1)
    image_path: str = Field(default="", description="本页网格图片路径")
    image_width: int = Field(default=0, ge=0)
    image_height: int = Field(default=0, ge=0)
    start_sec: float = Field(default=0.0, ge=0.0)
    end_sec: float = Field(default=0.0, ge=0.0)
    cell_start: int = Field(default=1, ge=1)
    cell_end: int = Field(default=1, ge=1)


class TimelineGridManifest(BaseModel):
    """时间轴网格完整结构化清单（支持 video 与 frames 两种模式）。"""

    schema_version: int = SCHEMA_VERSION
    mode: Literal["video", "frames"] = "video"
    source_path: str = ""
    asset_id: str = ""
    content_digest: str = ""
    duration_sec: float = Field(default=0.0, ge=0.0)
    duration_ticks: int = Field(default=0, ge=0)
    width: int = Field(default=0, ge=0)
    height: int = Field(default=0, ge=0)
    fps: float = Field(default=0.0, ge=0.0)
    rotation_deg: int = 0
    start_sec: float = Field(default=0.0, ge=0.0)
    end_sec: float = Field(default=0.0, ge=0.0)
    interval_sec: float = Field(default=0.0, ge=0.0)
    cols: int = Field(default=4, ge=1, le=8)
    rows: int = Field(default=4, ge=1, le=8)
    cell_width: int = Field(default=320, ge=64, le=1024)
    cell_height: int = Field(default=180, ge=64, le=1024)
    total_cells: int = Field(default=0, ge=0)
    total_pages: int = Field(default=0, ge=0)
    returned_pages: list[int] = Field(default_factory=list)
    truncated: bool = False
    next_page: Optional[int] = None
    dry_run: bool = False
    cached: bool = False
    cache_key: str = ""
    manifest_path: str = ""
    pages: list[GridPage] = Field(default_factory=list)
    cells: list[GridCell] = Field(default_factory=list)
    diagnostics: list[str] = Field(default_factory=list)


class GridSegmentFinding(BaseModel):
    """VLM 解读出的单个视觉分段（时间区间由后端按格号反查 Manifest 锁定）。"""

    label: str = ""
    cell_start: int = Field(ge=1)
    cell_end: int = Field(ge=1)
    start_sec: float = Field(default=0.0, ge=0.0)
    end_sec: float = Field(default=0.0, ge=0.0)
    start_ticks: int = Field(default=0, ge=0)
    end_ticks: int = Field(default=0, ge=0)
    summary: str = ""
    subjects: list[str] = Field(default_factory=list)
    visual_mood: str = ""
    usable_for_roles: list[str] = Field(default_factory=list)


class GridOverviewSummary(BaseModel):
    """基于时间轴网格产出的全片/局部宏观视觉理解结果。"""

    schema_version: int = SCHEMA_VERSION
    mode: Literal["overview", "zoom"] = "overview"
    source_path: str = ""
    asset_id: str = ""
    overall_arc: str = ""
    visual_style: str = ""
    segments: list[GridSegmentFinding] = Field(default_factory=list)
    recommended_zoom_ranges: list[dict[str, Any]] = Field(default_factory=list)
    black_or_unusable_cells: list[int] = Field(default_factory=list)
    cloud_blocked: bool = False
    grounding_warnings: list[str] = Field(default_factory=list)


__all__ = [
    "SCHEMA_VERSION",
    "GridCell",
    "GridPage",
    "TimelineGridManifest",
    "GridSegmentFinding",
    "GridOverviewSummary",
]

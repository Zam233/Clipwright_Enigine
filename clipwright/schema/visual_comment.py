"""预览画布框选批注（Visual Region Comment）数据契约（M1-BE-1）。

对应 PRD §4.1.2：前后端共享的归一化 BBox、帧图引用与批注状态模型。
所有路径均为相对工作区根的路径（遵守 AGENTS.md 不变量 #18）。
"""

from __future__ import annotations

import time
import uuid
from typing import Literal, Optional

from pydantic import BaseModel, Field, model_validator

VisualCommentStatus = Literal[
    "draft",
    "submitted",
    "resolving",
    "resolved",
    "needs_user_input",
]


class NormalizedBBox(BaseModel):
    """相对视频有效渲染区（扣除黑边与缩放）的归一化矩形框，范围 0.0~1.0。"""

    x: float = Field(ge=0.0, le=1.0, description="左上角 X（0~1）")
    y: float = Field(ge=0.0, le=1.0, description="左上角 Y（0~1）")
    w: float = Field(gt=0.0, le=1.0, description="宽度占比（0~1）")
    h: float = Field(gt=0.0, le=1.0, description="高度占比（0~1）")

    @model_validator(mode="after")
    def _check_bounds(self) -> "NormalizedBBox":
        if self.x + self.w > 1.001:
            raise ValueError(f"bbox x+w 超出右边界: {self.x + self.w:.4f}")
        if self.y + self.h > 1.001:
            raise ValueError(f"bbox y+h 超出下边界: {self.y + self.h:.4f}")
        return self


class CanvasSize(BaseModel):
    """视频画布逻辑分辨率。"""

    width: int = Field(default=1920, ge=1)
    height: int = Field(default=1080, ge=1)


class VisualComment(BaseModel):
    """单条预览画面框选批注。"""

    comment_id: str = Field(
        default_factory=lambda: f"vc_{uuid.uuid4().hex[:12]}",
        min_length=1,
        max_length=64,
    )
    project_id: str = Field(default="", max_length=128)
    session_id: str = Field(default="", max_length=128)
    time_sec: float = Field(ge=0.0, description="批注对应的时间线秒数")
    timecode: str = Field(default="", max_length=32, description="可读时间码（如 08:51.20）")
    scene_id: str = Field(default="", max_length=64, description="所属幕/场景 ID（如 A08）")
    target_clip_ids: list[str] = Field(default_factory=list, description="命中的时间线片段 ID")
    target_asset_ids: list[str] = Field(default_factory=list, description="关联素材 ID")
    bbox: NormalizedBBox = Field(description="预览框内归一化框选区域")
    canvas_size: CanvasSize = Field(default_factory=CanvasSize)
    comment: str = Field(min_length=1, max_length=4000, description="用户批注说明")
    annotated_frame_path: str = Field(
        default="", max_length=512, description="工作区相对路径：带红框标注的整帧图"
    )
    crop_frame_path: str = Field(
        default="", max_length=512, description="工作区相对路径：框选区高清裁剪图"
    )
    attached_material_paths: list[str] = Field(
        default_factory=list, description="批注附带的本地替换素材工作区相对路径"
    )
    status: VisualCommentStatus = Field(default="submitted")
    resolution_note: str = Field(default="", max_length=2000, description="AI 修改完成后的回执说明")
    created_at: float = Field(default_factory=lambda: round(time.time(), 3))
    updated_at: float = Field(default_factory=lambda: round(time.time(), 3))


class VisualCommentBatchRequest(BaseModel):
    """批量提交多条预览批注。"""

    project_id: str = Field(default="", max_length=128)
    message: str = Field(default="", max_length=4000, description="附带的总体补充指令（可选）")
    comments: list[VisualComment] = Field(min_length=1, max_length=30)
    trigger_agent: bool = Field(default=False, description="是否立即触发主 Agent 续跑处理批注")


class VisualCommentPatchRequest(BaseModel):
    """局部更新单条批注状态、文案或回执。"""

    project_id: str = Field(default="", max_length=128)
    comment: Optional[str] = Field(default=None, min_length=1, max_length=4000)
    status: Optional[VisualCommentStatus] = Field(default=None)
    resolution_note: Optional[str] = Field(default=None, max_length=2000)
    scene_id: Optional[str] = Field(default=None, max_length=64)
    target_clip_ids: Optional[list[str]] = Field(default=None)


class VisualCommentResolution(BaseModel):
    """单条批注的处理回执（随 SSE 或响应返回前端）。"""

    comment_id: str
    status: VisualCommentStatus
    resolution_note: str = ""
    scene_id: str = ""
    time_sec: float = 0.0

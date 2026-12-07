"""按幕并发 Subagent 团队契约（M2-BE-2）。"""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, Field

SceneMode = Literal["plan_scene", "produce_scene"]
SceneStatus = Literal["pending", "running", "ready", "failed"]


class SceneTimelinePatch(BaseModel):
    """单幕 Subagent 产出的隔离局部时间线补丁（由主 Agent 原子合入）。"""

    scene_id: str = Field(min_length=1, max_length=64)
    act_index: int = Field(default=0, ge=0)
    title: str = Field(default="", max_length=200)
    chapter_id: str = Field(default="", max_length=64)
    start_sec: float = Field(default=0.0, ge=0.0)
    end_sec: float = Field(default=0.0, ge=0.0)
    clips: list[dict[str, Any]] = Field(default_factory=list)
    shot_count: int = Field(default=0, ge=0)
    render_hash: str = Field(default="")
    segment_path: str = Field(default="")


class SceneReport(BaseModel):
    """单幕 Subagent 向主 Agent 汇报的结构化结果。"""

    scene_id: str
    subagent_id: str = ""
    run_id: str = ""
    mode: SceneMode = "produce_scene"
    status: SceneStatus = "ready"
    summary: str = ""
    artifacts: list[str] = Field(default_factory=list)
    needs: list[str] = Field(default_factory=list)
    blocker_code: str = ""
    cost_usd: float = 0.0
    render_hash: str = ""
    patch: SceneTimelinePatch | None = None

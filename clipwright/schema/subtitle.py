"""全链路字幕与章节生产数据模型（Engine 中立契约）。

覆盖规划书阶段（ProductionPlan）、编辑器阶段（Timeline）与渲染烧录端的统一配置与持久状态：
- SubtitleProductionConfig：总开关、字体/字重/字号/每行字数、字色/描边、位置/Y偏移、双语、关键词高亮、逐字高亮
- ChapterProductionConfig：章节标签、章节卡与章节列表
- SubtitleFeatureState：惰性按需生成与永久留存状态账本（关则不生、开则生成并永存、再开零二次生成）
"""

from __future__ import annotations

import hashlib
from typing import Literal, Optional

from pydantic import BaseModel, Field

BilingualLang = Literal["off", "en", "ja", "ko", "es"]
SubtitlePosition = Literal["bottom", "high", "top"]
ChapterTagPosition = Literal["top_left", "top_right"]
FeatureGenStatus = Literal["not_generated", "generating", "ready", "error"]


def caption_text_hash(text: str) -> str:
    """规范化字幕正文的短哈希（SHA-256 前 12 位），用于增量脏检测。"""
    normalized = " ".join(str(text or "").strip().split())
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()[:12]


class SubtitleProductionConfig(BaseModel):
    """全局字幕外观、双语、关键词高亮与逐字高亮配置。"""

    enabled: bool = Field(
        default=True,
        description="字幕总开关：关闭后预览隐藏且成片不烧录，但已生成的字幕与配置永久保留",
    )
    font_family: str = Field(default="Noto Sans SC", max_length=120)
    font_weight: int = Field(default=700, ge=100, le=900)
    font_size: int = Field(default=60, ge=20, le=120)
    max_chars_per_line: int = Field(default=18, ge=8, le=36)
    font_color: str = Field(default="#FFFFFF", max_length=64)
    stroke_color: str = Field(default="rgba(14, 20, 16, 0.9)", max_length=64)
    stroke_width: float = Field(default=2.0, ge=0.0, le=10.0)
    position: SubtitlePosition = Field(default="bottom")
    offset_y_px: int = Field(default=0, ge=-300, le=300)
    bilingual_lang: BilingualLang = Field(default="off")
    bilingual_font_scale: float = Field(default=0.72, ge=0.5, le=1.0)
    keyword_highlight: bool = Field(default=False)
    keyword_color: str = Field(default="#FACC15", max_length=64)
    keyword_scale: float = Field(default=1.15, ge=1.0, le=1.5)
    word_highlight: bool = Field(default=False)
    word_highlight_color: str = Field(default="#4ADE80", max_length=64)
    word_dim_opacity: float = Field(default=0.55, ge=0.2, le=0.9)

    model_config = {"extra": "ignore"}


class ChapterItem(BaseModel):
    """单个视频章节定义（供章节标签角标与章节过渡卡消费）。"""

    id: str = Field(min_length=1, max_length=64)
    scene_id: str = Field(default="", max_length=64)
    index: int = Field(default=0, ge=0)
    title: str = Field(default="", max_length=200)
    start_sec: float = Field(default=0.0, ge=0.0)
    end_sec: float = Field(default=0.0, ge=0.0)
    card_duration_sec: float = Field(default=2.2, ge=0.5, le=8.0)

    model_config = {"extra": "ignore"}


class ChapterProductionConfig(BaseModel):
    """章节标签与章节卡配置。"""

    chapter_tag_enabled: bool = Field(default=False, description="章节标签角标开关")
    chapter_card_enabled: bool = Field(default=True, description="章节过渡卡开关")
    chapter_tag_position: ChapterTagPosition = Field(default="top_left")
    chapters: list[ChapterItem] = Field(default_factory=list)

    model_config = {"extra": "ignore"}


class SubtitleFeatureRecord(BaseModel):
    """单个惰性生成特性的持久状态记录。"""

    status: FeatureGenStatus = Field(default="not_generated")
    generated_at: str = Field(default="")
    count: int = Field(default=0, ge=0)
    source: str = Field(default="")
    error: str = Field(default="")

    model_config = {"extra": "ignore"}


class SubtitleFeatureState(BaseModel):
    """项目级字幕与章节惰性生成状态账本。"""

    subtitles: SubtitleFeatureRecord = Field(default_factory=SubtitleFeatureRecord)
    bilingual: dict[str, SubtitleFeatureRecord] = Field(default_factory=dict)
    keyword_highlight: SubtitleFeatureRecord = Field(default_factory=SubtitleFeatureRecord)
    word_highlight: SubtitleFeatureRecord = Field(default_factory=SubtitleFeatureRecord)
    chapters: SubtitleFeatureRecord = Field(default_factory=SubtitleFeatureRecord)

    model_config = {"extra": "ignore"}


__all__ = [
    "BilingualLang",
    "ChapterItem",
    "ChapterProductionConfig",
    "ChapterTagPosition",
    "FeatureGenStatus",
    "SubtitleFeatureRecord",
    "SubtitleFeatureState",
    "SubtitlePosition",
    "SubtitleProductionConfig",
    "caption_text_hash",
]

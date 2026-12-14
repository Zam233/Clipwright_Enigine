"""subtitle_builtin 插件入口（Contribution v2 · R3-BE-2 · #1）。"""

from __future__ import annotations

from typing import Any

from clipwright.plugins import CapabilityPlugin
from clipwright.plugins.contribution import Contribution, ContributionKind
from clipwright.schema.plugin import PluginKind, PluginManifest
from clipwright.schema.tool import ToolExecResult, ToolStatus
from clipwright.tool.base import BaseTool

from .ass_style import build_ass_document, resolve_ass_style_params
from .codec import export_subtitles, parse_subtitles
from .keyword_highlight import SubtitleKeywordHighlightTool
from .segmenter import segment_script_text


class SubtitleImportTool(BaseTool):
    name = "subtitle_import"
    description = "解析 SRT / VTT / ASS / JSON 字幕为标准片段列表"
    capability = "subtitle_import"
    capability_priority = 10
    permission_tier = "read"
    supported_agents: tuple[str, ...] = ("master", "edit", "audio", "scene")

    async def execute(self, *, content: str = "", format: str = "auto", **_kwargs: Any) -> ToolExecResult:
        segs = parse_subtitles(content, fmt=format)
        return ToolExecResult(status=ToolStatus.SUCCESS, output={"segments": segs, "count": len(segs)})


class SubtitleExportTool(BaseTool):
    name = "subtitle_export"
    description = "将标准字幕片段列表导出为 SRT / VTT / ASS / JSON"
    capability = "subtitle_export"
    capability_priority = 10
    permission_tier = "read"
    supported_agents: tuple[str, ...] = ("master", "edit", "audio", "scene")

    async def execute(
        self,
        *,
        segments: list[dict[str, Any]] | None = None,
        format: str = "srt",
        include_bilingual: bool = False,
        bilingual_lang: str = "off",
        styled: bool = False,
        subtitle_config: dict[str, Any] | None = None,
        chapter_config: dict[str, Any] | None = None,
        **_kwargs: Any,
    ) -> ToolExecResult:
        segs = list(segments or [])
        fmt_l = str(format or "srt").strip().lower()
        if fmt_l == "ass" and styled:
            cfg = dict(subtitle_config or {})
            if include_bilingual and bilingual_lang and bilingual_lang != "off":
                cfg["bilingual_lang"] = bilingual_lang
            text = build_ass_document(segs, subtitle_config=cfg, chapter_config=chapter_config)
            return ToolExecResult(status=ToolStatus.SUCCESS, output={"content": text, "format": "ass", "count": len(segs)})

        prepared = segs
        if include_bilingual and bilingual_lang and bilingual_lang != "off":
            prepared = []
            for seg in segs:
                item = dict(seg)
                meta = item.get("metadata") if isinstance(item.get("metadata"), dict) else {}
                bi_map = item.get("bilingual") or meta.get("bilingual") or {}
                bi_txt = str(bi_map.get(bilingual_lang) or "").strip() if isinstance(bi_map, dict) else ""
                if bi_txt:
                    item["text"] = f"{str(item.get('text') or '').strip()}\n{bi_txt}"
                prepared.append(item)
        text = export_subtitles(prepared, fmt=fmt_l)
        return ToolExecResult(status=ToolStatus.SUCCESS, output={"content": text, "format": fmt_l, "count": len(segs)})


class SubtitleSegmentTool(BaseTool):
    name = "subtitle_segment"
    description = "按中英文标点与行宽自动切分文稿并分配基础时间戳"
    capability = "subtitle_segment"
    capability_priority = 10
    permission_tier = "read"
    supported_agents: tuple[str, ...] = ("master", "edit", "audio", "scene")

    async def execute(
        self,
        *,
        text: str = "",
        total_duration_sec: float = 0.0,
        max_chars_per_line: int = 20,
        start_offset_sec: float = 0.0,
        split_mode: str = "punctuation",
        words: list[dict[str, Any]] | None = None,
        **_kwargs: Any,
    ) -> ToolExecResult:
        segs = segment_script_text(
            text,
            total_duration_sec=total_duration_sec,
            max_chars_per_line=max_chars_per_line,
            start_offset_sec=start_offset_sec,
            split_mode=split_mode,
            words=words,
        )
        return ToolExecResult(status=ToolStatus.SUCCESS, output={"segments": segs, "count": len(segs)})


class SubtitleStyleTool(BaseTool):
    name = "subtitle_style"
    description = "消费规划书视觉令牌生成标准 ASS 样式与 FFmpeg 烧录滤镜参数"
    capability = "subtitle_style"
    capability_priority = 10
    permission_tier = "read"
    supported_agents: tuple[str, ...] = ("master", "edit", "animation", "scene")

    async def execute(
        self,
        *,
        segments: list[dict[str, Any]] | None = None,
        visual_direction: dict[str, Any] | None = None,
        plan: dict[str, Any] | None = None,
        scene_id: str | None = None,
        style_overrides: dict[str, Any] | None = None,
        subtitle_config: dict[str, Any] | None = None,
        chapter_config: dict[str, Any] | None = None,
        play_res_x: int = 1920,
        play_res_y: int = 1080,
        **_kwargs: Any,
    ) -> ToolExecResult:
        segs = list(segments or [])
        style_params = resolve_ass_style_params(
            visual_direction=visual_direction,
            plan=plan,
            scene_id=scene_id,
            style_overrides=style_overrides,
            subtitle_config=subtitle_config,
            chapter_config=chapter_config,
        )
        ass_content = build_ass_document(
            segs,
            visual_direction=visual_direction,
            plan=plan,
            scene_id=scene_id,
            style_overrides=style_overrides,
            subtitle_config=subtitle_config,
            chapter_config=chapter_config,
            play_res_x=play_res_x,
            play_res_y=play_res_y,
        )
        return ToolExecResult(
            status=ToolStatus.SUCCESS,
            output={
                "plugin_id": "subtitle_builtin",
                "style": style_params,
                "ass_content": ass_content,
                "filter_template": "ass='{ass_path}'",
            },
        )


class SubtitleBuiltinPlugin(CapabilityPlugin):
    manifest = PluginManifest(
        id="subtitle_builtin",
        name="内置字幕编解码、断句、关键词高亮与样式烧录",
        version="1.1.0",
        kind=PluginKind.CAPABILITY,
        description="提供 subtitle_import / subtitle_export / subtitle_segment / subtitle_style / subtitle_keyword_highlight 默认能力",
        author="Clipwright Team",
    )

    def contributions(self) -> list[Any]:
        return [
            Contribution(ContributionKind.TOOL, "subtitle_import", SubtitleImportTool()),
            Contribution(ContributionKind.TOOL, "subtitle_export", SubtitleExportTool()),
            Contribution(ContributionKind.TOOL, "subtitle_segment", SubtitleSegmentTool()),
            Contribution(ContributionKind.TOOL, "subtitle_style", SubtitleStyleTool()),
            Contribution(ContributionKind.TOOL, "subtitle_keyword_highlight", SubtitleKeywordHighlightTool()),
        ]

    def shutdown(self) -> None:
        pass


__all__ = [
    "SubtitleBuiltinPlugin",
    "SubtitleExportTool",
    "SubtitleImportTool",
    "SubtitleSegmentTool",
    "SubtitleStyleTool",
]

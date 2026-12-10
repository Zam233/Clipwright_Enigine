"""字幕服务薄门面与中立数据契约（R3-BE-2 · #1）。

架构纪律（AGENTS.md 不变量 #11 / #12 / #19）：
- 核心层只保留中立契约（`DEFAULT_CAPTION_STYLE` / `DEFAULT_TEXT_STYLE` / `SubtitleSegment`
  与 Timeline clip 转换）及薄门面函数；
- 实际的 SRT/VTT/ASS/JSON 编解码、标点断句与 ASS 样式烧录均归属默认插件
  `plugins/subtitle_builtin/`，调用方一律经 `capabilities.resolve(...)` 委派给当前
  最高优先级插件（第三方高优先级插件零改源码即可热接管）；
- 当字幕插件被禁用/卸载且无替代插件时，显式返回 `ToolStatus.NOT_FOUND` /
  抛出 `SubtitleCapabilityUnavailableError`（API 映射为 503 `capability_missing`），
  绝不绕过能力层偷调旧硬编码实现，也不让核心剪辑/无字幕导出崩溃。
"""

from __future__ import annotations

import asyncio
from typing import Any, Optional

from clipwright.schema.tool import ToolStatus
from clipwright.tool import capabilities

# 字幕/文字 clip 的默认样式（与前端 PreviewPanel 回退值对齐，任务 32）
# shadow / glow 全关（null 表示关闭）；stroke_width=0 表示无描边。
DEFAULT_CAPTION_STYLE: dict[str, Any] = {
    "font_size": 48,
    "font_color": "#ffffff",
    "font_weight": "normal",
    "font_italic": False,
    "letter_spacing": 0,
    "text_align": "center",
    "stroke_width": 0,
    "stroke_color": "#000000",
    "shadow_x": None,
    "shadow_y": None,
    "shadow_color": None,
    "shadow_blur": None,
    "glow_color": None,
    "glow_width": None,
}

# text clip 默认样式：仅对齐方式不同（文字左对齐）
DEFAULT_TEXT_STYLE: dict[str, Any] = {**DEFAULT_CAPTION_STYLE, "text_align": "left"}

_BUILTIN_BOOTSTRAPPED = False


class SubtitleCapabilityUnavailableError(RuntimeError):
    """字幕语义能力缺失（插件已禁用或未安装，不变量 #12/#19）。"""

    def __init__(self, capability: str, message: str = "") -> None:
        self.capability = str(capability)
        self.status = ToolStatus.NOT_FOUND
        self.code = "capability_missing"
        super().__init__(
            message
            or f"字幕能力 `{self.capability}` 不可用：请在「插件管理」中启用 `subtitle_builtin` 或第三方字幕插件。"
        )


class SubtitleSegment:
    """一个中立字幕片段。"""

    def __init__(self, index: int, start_sec: float, end_sec: float, text: str):
        self.index = index
        self.start_sec = start_sec
        self.end_sec = end_sec
        self.text = text

    def to_dict(self) -> dict[str, Any]:
        return {
            "index": self.index,
            "start_sec": self.start_sec,
            "end_sec": self.end_sec,
            "text": self.text,
        }


def _bootstrap_builtin_if_never_loaded() -> None:
    """仅在进程从未加载插件且用户未禁用 `subtitle_builtin` 时懒注册默认字幕插件一次。"""
    global _BUILTIN_BOOTSTRAPPED
    if _BUILTIN_BOOTSTRAPPED:
        return
    _BUILTIN_BOOTSTRAPPED = True
    try:
        import sys
        from pathlib import Path

        from clipwright.tool.registry import ToolRegistry

        plugins_root = Path(__file__).resolve().parents[2] / "plugins"
        if plugins_root.is_dir() and str(plugins_root) not in sys.path:
            sys.path.insert(0, str(plugins_root))
        from subtitle_builtin.main import SubtitleBuiltinPlugin

        plugin = SubtitleBuiltinPlugin()
        for contrib in plugin.contributions():
            tool = contrib.object
            if getattr(tool, "name", "") and ToolRegistry.get(tool.name) is None:
                ToolRegistry.register(tool)
    except Exception:  # noqa: BLE001 — 找不到内置插件时按缺失处理
        pass


def mark_subtitle_plugins_managed() -> None:
    """标记字幕插件已由 PluginLoader 或测试显式管理，禁止自动回填默认实现。"""
    global _BUILTIN_BOOTSTRAPPED
    _BUILTIN_BOOTSTRAPPED = True


def _resolve_tool(capability: str, *, strict: bool = False) -> Any:
    tool = capabilities.resolve(capability)
    if tool is not None:
        return tool
    if not strict:
        _bootstrap_builtin_if_never_loaded()
        tool = capabilities.resolve(capability)
    if tool is None:
        raise SubtitleCapabilityUnavailableError(capability)
    return tool


def _run_coro_sync(coro: Any) -> Any:
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(coro)
    import concurrent.futures

    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
        return pool.submit(asyncio.run, coro).result()


# ── 异步语义能力委派入口（供 FastAPI / RenderService / Agent 使用）──

async def parse_subtitles_async(
    content: str,
    *,
    fmt: str = "auto",
    strict: bool = False,
) -> list[SubtitleSegment]:
    tool = _resolve_tool("subtitle_import", strict=strict)
    res = await tool.execute(content=content, format=fmt)
    if getattr(res, "status", None) != ToolStatus.SUCCESS:
        raise RuntimeError(str(getattr(res, "error", "") or "subtitle_import failed"))
    raw_segs = (res.output or {}).get("segments") if isinstance(res.output, dict) else []
    return [
        SubtitleSegment(
            int(s.get("index", i + 1)),
            float(s.get("start_sec", 0.0)),
            float(s.get("end_sec", 0.0)),
            str(s.get("text") or ""),
        )
        for i, s in enumerate(raw_segs or [])
        if isinstance(s, dict)
    ]


async def export_subtitles_async(
    segments: list[SubtitleSegment],
    *,
    fmt: str = "srt",
    strict: bool = False,
) -> str:
    tool = _resolve_tool("subtitle_export", strict=strict)
    payload = [s.to_dict() if isinstance(s, SubtitleSegment) else dict(s) for s in segments]
    res = await tool.execute(segments=payload, format=fmt)
    if getattr(res, "status", None) != ToolStatus.SUCCESS:
        raise RuntimeError(str(getattr(res, "error", "") or "subtitle_export failed"))
    return str((res.output or {}).get("content") or "")


async def segment_text_async(
    text: str,
    *,
    total_duration_sec: float = 0.0,
    max_chars_per_line: int = 20,
    start_offset_sec: float = 0.0,
    strict: bool = False,
) -> list[SubtitleSegment]:
    tool = _resolve_tool("subtitle_segment", strict=strict)
    res = await tool.execute(
        text=text,
        total_duration_sec=total_duration_sec,
        max_chars_per_line=max_chars_per_line,
        start_offset_sec=start_offset_sec,
    )
    if getattr(res, "status", None) != ToolStatus.SUCCESS:
        raise RuntimeError(str(getattr(res, "error", "") or "subtitle_segment failed"))
    raw_segs = (res.output or {}).get("segments") if isinstance(res.output, dict) else []
    return [
        SubtitleSegment(
            int(s.get("index", i + 1)),
            float(s.get("start_sec", 0.0)),
            float(s.get("end_sec", 0.0)),
            str(s.get("text") or ""),
        )
        for i, s in enumerate(raw_segs or [])
        if isinstance(s, dict)
    ]


async def build_subtitle_style_async(
    segments: list[SubtitleSegment] | list[dict[str, Any]],
    *,
    visual_direction: Optional[dict[str, Any]] = None,
    plan: Optional[dict[str, Any]] = None,
    scene_id: Optional[str] = None,
    style_overrides: Optional[dict[str, Any]] = None,
    strict: bool = False,
) -> dict[str, Any]:
    tool = _resolve_tool("subtitle_style", strict=strict)
    payload = [s.to_dict() if isinstance(s, SubtitleSegment) else dict(s) for s in segments]
    res = await tool.execute(
        segments=payload,
        visual_direction=visual_direction,
        plan=plan,
        scene_id=scene_id,
        style_overrides=style_overrides,
    )
    if getattr(res, "status", None) != ToolStatus.SUCCESS:
        raise RuntimeError(str(getattr(res, "error", "") or "subtitle_style failed"))
    return dict(res.output or {})


# ── 同步兼容门面（保留全部历史函数签名，内部同样只走能力解析）──

def parse_srt(content: str, *, strict: bool = False) -> list[SubtitleSegment]:
    """将 SRT/VTT/ASS 格式文本解析为字幕片段列表（经 `subtitle_import` 能力委派）。"""
    return _run_coro_sync(parse_subtitles_async(content, fmt="auto", strict=strict))


def to_srt(segments: list[SubtitleSegment], *, strict: bool = False) -> str:
    """将字幕片段列表导出为 SRT 格式（经 `subtitle_export` 能力委派）。"""
    return _run_coro_sync(export_subtitles_async(segments, fmt="srt", strict=strict))


def segments_to_timeline_clips(
    segments: list[SubtitleSegment],
    track_id: str = "caption_track",
    *,
    visual_direction: Optional[dict[str, Any]] = None,
    plan: Optional[dict[str, Any]] = None,
    scene_id: Optional[str] = None,
) -> list[dict[str, Any]]:
    """将字幕片段转为 Timeline clip 格式（可选消费规划书 `visual_direction`）。"""
    style = dict(DEFAULT_CAPTION_STYLE)
    font_name = "sans-serif"
    if visual_direction or plan:
        from clipwright.schema.requirements import resolve_visual_direction

        vd = resolve_visual_direction(
            brief_prefs=visual_direction,
            plan=plan,
            scene_id=scene_id,
        )["visual_direction"]
        palette = vd.get("color_palette") or {}
        typo = vd.get("typography") or {}
        if palette.get("caption_text"):
            style["font_color"] = str(palette["caption_text"])
        if palette.get("caption_stroke"):
            style["stroke_color"] = str(palette["caption_stroke"])
        if typo.get("caption_font"):
            font_name = str(typo["caption_font"])

    clips: list[dict[str, Any]] = []
    for i, seg in enumerate(segments):
        clips.append({
            "id": f"cap_{i}",
            "kind": "caption",
            "asset_id": "",
            "track_id": track_id,
            "start_sec": seg.start_sec,
            "duration_sec": round(seg.end_sec - seg.start_sec, 2),
            "text": seg.text,
            "font": font_name,
            **style,
            "metadata": {
                "category": "caption",
                "position": "bottom",
                "renderer": "ass",
                "source": "imported",
            },
        })
    return clips


def timeline_clips_to_segments(clips: list[dict[str, Any]]) -> list[SubtitleSegment]:
    """将 Timeline caption clip 列表导出为字幕片段。"""
    segments: list[SubtitleSegment] = []
    for i, clip in enumerate(clips):
        if clip.get("kind") not in ("caption", "text"):
            continue
        text = clip.get("text", "")
        if not text:
            continue
        start = clip.get("start_sec", 0)
        dur = clip.get("duration_sec", 2)
        segments.append(SubtitleSegment(i + 1, start, start + dur, text))
    return segments

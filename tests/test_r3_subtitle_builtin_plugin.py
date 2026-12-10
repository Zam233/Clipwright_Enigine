"""R3-BE-2 单测：plugins/subtitle_builtin 插件化、卸载优雅降级零崩溃、第三方高优先级热接管。"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

import pytest

from clipwright.schema.tool import ToolExecResult, ToolStatus
from clipwright.services import render, subtitle
from clipwright.tool.base import BaseTool
from clipwright.tool.registry import ToolRegistry


def _load_builtin_plugin_tools() -> list[Any]:
    plugins_dir = Path(__file__).resolve().parents[1] / "plugins"
    if str(plugins_dir) not in sys.path:
        sys.path.insert(0, str(plugins_dir))
    from subtitle_builtin.main import SubtitleBuiltinPlugin

    return [c.object for c in SubtitleBuiltinPlugin().contributions()]


def _unregister_subtitle_tools() -> None:
    for name in ("subtitle_import", "subtitle_export", "subtitle_segment", "subtitle_style", "custom_karaoke_style"):
        ToolRegistry._tools.pop(name, None)


@pytest.mark.asyncio
async def test_subtitle_builtin_roundtrip_and_visual_direction_consumption() -> None:
    """加载 subtitle_builtin 后，SRT/VTT/ASS 编解码、断句与 ASS 样式均正常并消费 visual_direction。"""
    _unregister_subtitle_tools()
    for tool in _load_builtin_plugin_tools():
        ToolRegistry.register(tool)
    subtitle.mark_subtitle_plugins_managed()

    sample_srt = "1\n00:00:00,000 --> 00:00:02,500\n你好 Clipwright\n\n2\n00:00:02,500 --> 00:00:05,000\n插件化字幕测试\n"
    segs = await subtitle.parse_subtitles_async(sample_srt)
    assert len(segs) == 2
    assert segs[0].text == "你好 Clipwright"

    exported_vtt = await subtitle.export_subtitles_async(segs, fmt="vtt")
    assert exported_vtt.startswith("WEBVTT")
    reparsed = await subtitle.parse_subtitles_async(exported_vtt)
    assert len(reparsed) == 2

    # 标点断句
    cut_segs = await subtitle.segment_text_async("第一句话。第二句话！第三句话？", total_duration_sec=6.0)
    assert len(cut_segs) == 3

    # render.py 字幕烧录钩子消费规划书单幕视觉令牌
    plan = {
        "visual_direction": {
            "color_palette": {"caption_text": "#FACC15", "caption_stroke": "#111827", "surface": "#0E101A"},
            "typography": {"caption_font": "Source Han Sans SC"},
        },
        "scenes": [
            {"scene_id": "A03", "style_override": {"color_palette": {"caption_text": "#22D3EE"}}},
        ],
    }
    degs: list[dict[str, Any]] = []
    burn = await render.resolve_subtitle_burn_style(
        [s.to_dict() for s in segs],
        plan=plan,
        scene_id="A03",
        degradations=degs,
    )
    assert burn["available"] is True
    assert burn["skipped"] is False
    assert burn["style"]["font_color_hex"] == "#22D3EE"
    assert "Source Han Sans SC" in burn["ass_content"]
    assert degs == []


@pytest.mark.asyncio
async def test_disable_subtitle_builtin_degrades_gracefully_without_crash() -> None:
    """禁用/卸载 subtitle_builtin 后：字幕门面报 NOT_FOUND，render.py 如实降级跳过烧录不崩溃。"""
    _unregister_subtitle_tools()
    subtitle.mark_subtitle_plugins_managed()

    with pytest.raises(subtitle.SubtitleCapabilityUnavailableError) as exc_info:
        await subtitle.parse_subtitles_async("1\n00:00:00,000 --> 00:00:01,000\nhi\n", strict=True)
    assert exc_info.value.status == ToolStatus.NOT_FOUND
    assert exc_info.value.code == "capability_missing"
    assert exc_info.value.capability == "subtitle_import"

    degs: list[dict[str, Any]] = []
    burn = await render.resolve_subtitle_burn_style(
        [{"index": 1, "start_sec": 0.0, "end_sec": 1.5, "text": "hello"}],
        degradations=degs,
    )
    assert burn["available"] is False
    assert burn["skipped"] is True
    assert len(degs) == 1 and degs[0]["capability"] == "subtitle_style"


@pytest.mark.asyncio
async def test_third_party_higher_priority_subtitle_style_hot_takeover() -> None:
    """第三方插件声明更高 capability_priority=50，无需修改 Engine 即热接管 render.py 字幕样式。"""
    _unregister_subtitle_tools()
    for tool in _load_builtin_plugin_tools():
        ToolRegistry.register(tool)
    subtitle.mark_subtitle_plugins_managed()

    class MockKaraokeStyleTool(BaseTool):
        name = "custom_karaoke_style"
        description = "第三方卡拉 OK 逐词字幕插件"
        capability = "subtitle_style"
        capability_priority = 50
        permission_tier = "read"

        async def execute(self, **_kwargs: Any) -> ToolExecResult:
            return ToolExecResult(
                status=ToolStatus.SUCCESS,
                output={
                    "plugin_id": "third_party_karaoke",
                    "ass_content": "[Script Info]\n; KARAOKE_PRO_TAKEOVER\n",
                },
            )

    ToolRegistry.register(MockKaraokeStyleTool())
    try:
        burn = await render.resolve_subtitle_burn_style(
            [{"index": 1, "start_sec": 0.0, "end_sec": 2.0, "text": "逐词高亮"}],
        )
        assert burn["available"] is True
        assert burn["plugin_id"] == "third_party_karaoke"
        assert "KARAOKE_PRO_TAKEOVER" in burn["ass_content"]
    finally:
        ToolRegistry._tools.pop("custom_karaoke_style", None)

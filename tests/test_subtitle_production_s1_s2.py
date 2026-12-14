"""S1 + S2 后端全量单测：字幕/章节 Schema、惰性按需生成与永久留存状态机、ASS 渲染、REST API 与 4 个主 Agent 工具。"""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock

import pytest

from clipwright.schema.subtitle import (
    ChapterItem,
    ChapterProductionConfig,
    SubtitleProductionConfig,
    caption_text_hash,
)
from clipwright.schema.timeline import Clip, ClipKind, Timeline, Track
from clipwright.schema.tool import ToolExecResult, ToolStatus
from clipwright.services import render as render_svc
from clipwright.services import subtitle_production as sp
from clipwright.services.capability_matrix import TIER_MAP
from clipwright.tool.base import BaseTool
from clipwright.tool.registry import ToolRegistry
from clipwright.tool.subtitle_agent_tools import (
    ChapterManageTool,
    SubtitleBatchEditTool,
    SubtitleConfigUpdateTool,
    SubtitlePipelineActionTool,
)
from plugins.subtitle_builtin.ass_style import build_ass_document, resolve_ass_style_params
from plugins.subtitle_builtin.main import SubtitleBuiltinPlugin


def _sample_timeline() -> Timeline:
    tr = Track(
        id="track_cap_1",
        name="字幕轨",
        kind=ClipKind.CAPTION.value,
        index=0,
        clips=[
            Clip(
                id="c1",
                kind=ClipKind.CAPTION.value,
                asset_id="cap",
                track_id="track_cap_1",
                start_sec=0.0,
                duration_sec=2.5,
                text="很多人第一次接触 Minecraft 都是从 PCL 开始的。",
                metadata={"source_text_hash": caption_text_hash("很多人第一次接触 Minecraft 都是从 PCL 开始的。")},
            ),
            Clip(
                id="c2",
                kind=ClipKind.CAPTION.value,
                asset_id="cap",
                track_id="track_cap_1",
                start_sec=2.5,
                duration_sec=2.5,
                text="利润同比暴增 1091.5%，社区生态正在改变。",
                metadata={"source_text_hash": caption_text_hash("利润同比暴增 1091.5%，社区生态正在改变。")},
            ),
        ],
    )
    return Timeline(id="tl_sub_test", tracks=[tr])


def test_plan_gate_off_means_zero_generation() -> None:
    """规则 1：规划书关闭项在生产阶段严禁触发生成。"""
    plan_off = {
        "subtitle_config": {"enabled": False, "bilingual_lang": "en", "keyword_highlight": True},
        "chapter_config": {"chapter_tag_enabled": False, "chapter_card_enabled": False},
    }
    assert sp.should_generate_subtitle_feature(plan_off, "subtitles") is False
    assert sp.should_generate_subtitle_feature(plan_off, "bilingual") is False
    assert sp.should_generate_subtitle_feature(plan_off, "keyword_highlight") is False
    assert sp.should_generate_subtitle_feature(plan_off, "chapters") is False

    plan_partial = {
        "subtitle_config": {"enabled": True, "bilingual_lang": "off", "keyword_highlight": False},
        "chapter_config": {"chapter_tag_enabled": True, "chapter_card_enabled": False},
    }
    assert sp.should_generate_subtitle_feature(plan_partial, "subtitles") is True
    assert sp.should_generate_subtitle_feature(plan_partial, "bilingual") is False
    assert sp.should_generate_subtitle_feature(plan_partial, "keyword_highlight") is False
    assert sp.should_generate_subtitle_feature(plan_partial, "chapters") is True


@pytest.mark.asyncio
async def test_lazy_generation_permanent_persistence_and_incremental_dirty_sync() -> None:
    """规则 2/3/4/5：编辑器首开实时生成 → 永久留存 → 关再开 0 次生成 → 改 1 条仅增量补 1 条 → 多语种独立缓存。"""
    assert TIER_MAP == {}
    translate_calls: list[tuple[str, list[str]]] = []
    kw_calls: list[list[str]] = []

    class _MockTranslateTool(BaseTool):
        name = "_test_sub_translate"
        capability = "subtitle_translate"
        capability_priority = 999
        permission_tier = "costly"
        supported_agents = ("master", "edit", "audio", "scene")

        async def execute(self, *, items: list[dict[str, Any]] | None = None, target_lang: str = "en", **_kw):
            ids = [str(it["id"]) for it in (items or [])]
            translate_calls.append((target_lang, ids))
            return ToolExecResult(
                status=ToolStatus.SUCCESS,
                tool_name=self.name,
                output={"translations": {it["id"]: f"[{target_lang}] {it['text']}" for it in (items or [])}},
            )

    class _MockKeywordTool(BaseTool):
        name = "_test_sub_kw"
        capability = "subtitle_keyword_highlight"
        capability_priority = 999
        permission_tier = "costly"
        supported_agents = ("master", "edit", "audio", "scene")

        async def execute(self, *, items: list[dict[str, Any]] | None = None, **_kw):
            ids = [str(it["id"]) for it in (items or [])]
            kw_calls.append(ids)
            out = {}
            for it in (items or []):
                txt = str(it["text"])
                out[it["id"]] = [{"text": txt[:2], "start": 0, "end": min(2, len(txt))}]
            return ToolExecResult(status=ToolStatus.SUCCESS, tool_name=self.name, output={"keywords_by_id": out})

    ToolRegistry.register(_MockTranslateTool(), plugin_id="_test_sub_plug")
    ToolRegistry.register(_MockKeywordTool(), plugin_id="_test_sub_plug")
    try:
        tl = _sample_timeline()
        # 1. 首次打开英文双语 + 关键词高亮 → 实时调用各 1 次并永久落盘
        res1 = await sp.apply_subtitle_and_chapter_config(
            tl,
            project_id="proj_lazy_1",
            subtitle_patch={"bilingual_lang": "en", "keyword_highlight": True, "word_highlight": True},
        )
        assert len(translate_calls) == 1 and translate_calls[0] == ("en", ["c1", "c2"])
        assert len(kw_calls) == 1 and kw_calls[0] == ["c1", "c2"]
        assert tl.tracks[0].clips[0].metadata["bilingual"]["en"].startswith("[en]")
        assert len(tl.tracks[0].clips[0].metadata["keywords"]) == 1
        assert len(tl.tracks[0].clips[0].metadata["words"]) > 0
        assert res1["feature_state"]["bilingual"]["en"]["status"] == "ready"

        # 2. 关闭字幕、双语与关键词 → 数据永久留存，绝不销毁
        await sp.apply_subtitle_and_chapter_config(
            tl,
            project_id="proj_lazy_1",
            subtitle_patch={"enabled": False, "bilingual_lang": "off", "keyword_highlight": False},
        )
        assert tl.subtitle_config.enabled is False
        assert len(tl.tracks[0].clips) == 2
        assert "en" in tl.tracks[0].clips[0].metadata["bilingual"]
        assert len(tl.tracks[0].clips[0].metadata["keywords"]) == 1

        # 3. 再次打开 → 命中缓存，0 次二次生成
        res3 = await sp.apply_subtitle_and_chapter_config(
            tl,
            project_id="proj_lazy_1",
            subtitle_patch={"enabled": True, "bilingual_lang": "en", "keyword_highlight": True},
        )
        assert len(translate_calls) == 1  # 零二次调用
        assert len(kw_calls) == 1  # 零二次调用
        assert all(a["status"] == "cached" for a in res3["ensured_actions"])

        # 4. 修改其中 1 条字幕正文 → 仅对脏条目 c1 增量重生成（不重跑 c2）
        sp.batch_edit_captions(tl, edits=[{"clip_id": "c1", "text": "修改后的第一句 Minecraft 文案"}])
        r_inc = await sp.ensure_subtitle_feature(tl, project_id="proj_lazy_1", feature="bilingual", lang="en")
        assert r_inc.status == "incremental_updated"
        assert r_inc.updated_count == 1
        assert translate_calls[-1] == ("en", ["c1"])

        # 5. 切到日语 → 仅生成 ja，同时 en 缓存永久保留；切回 en 0 次调用
        await sp.apply_subtitle_and_chapter_config(tl, project_id="proj_lazy_1", subtitle_patch={"bilingual_lang": "ja"})
        assert translate_calls[-1] == ("ja", ["c1", "c2"])
        assert "en" in tl.tracks[0].clips[0].metadata["bilingual"]
        assert "ja" in tl.tracks[0].clips[0].metadata["bilingual"]
        count_before = len(translate_calls)
        await sp.apply_subtitle_and_chapter_config(tl, project_id="proj_lazy_1", subtitle_patch={"bilingual_lang": "en"})
        assert len(translate_calls) == count_before
    finally:
        ToolRegistry.unregister_by_plugin("_test_sub_plug")


@pytest.mark.asyncio
async def test_ass_generation_and_render_burn_supports_all_new_features() -> None:
    """验证 ASS 样式与烧录钩子完整支持总开关/字重/描边rgba/位置偏移/双语/关键词/逐字/章节标签。"""
    plugin = SubtitleBuiltinPlugin()
    for contrib in plugin.contributions():
        ToolRegistry.register(contrib.object, plugin_id="subtitle_builtin")
    try:
        segs = [
            {
                "start_sec": 0.0,
                "end_sec": 2.0,
                "text": "利润暴增 1091.5%",
                "metadata": {
                    "bilingual": {"en": "Profit surged 1091.5%"},
                    "keywords": [{"text": "1091.5%", "start": 5, "end": 12}],
                    "words": [
                        {"word": "利润", "start_sec": 0.0, "end_sec": 0.6},
                        {"word": "暴增", "start_sec": 0.6, "end_sec": 1.2},
                        {"word": "1091.5%", "start_sec": 1.2, "end_sec": 2.0},
                    ],
                },
            }
        ]
        chapters = {"chapter_tag_enabled": True, "chapter_card_enabled": True, "chapters": [
            {"id": "ch1", "title": "第一章 增长奇迹", "start_sec": 0.0, "end_sec": 10.0}
        ]}

        # 1. enabled=False 且无章节标签 → 跳过烧录
        skipped = await render_svc.resolve_subtitle_burn_style(
            segs,
            subtitle_config={"enabled": False},
            chapter_config={"chapter_tag_enabled": False},
        )
        assert skipped["skipped"] is True and skipped["ass_content"] == ""

        # 2. 双语 + 关键词高亮 + 位置偏高 + rgba 描边 + 章节标签
        sub_kw = SubtitleProductionConfig(
            enabled=True,
            font_weight=700,
            position="high",
            offset_y_px=-20,
            stroke_color="rgba(14, 20, 16, 0.9)",
            bilingual_lang="en",
            keyword_highlight=True,
            keyword_color="#FACC15",
            keyword_scale=1.2,
        ).model_dump(mode="json")
        params = resolve_ass_style_params(subtitle_config=sub_kw, chapter_config=chapters)
        assert params["bold"] == -1
        assert params["margin_v"] == 220
        ass_kw = build_ass_document(segs, subtitle_config=sub_kw, chapter_config=chapters)
        assert "Style: Bilingual" in ass_kw
        assert "Style: ChapterTag" in ass_kw
        assert "\\fscx120\\fscy120" in ass_kw
        assert "Profit surged 1091.5%" in ass_kw
        assert "第一章 增长奇迹" in ass_kw

        # 3. 逐字高亮（卡拉 OK \kf）
        sub_word = SubtitleProductionConfig(enabled=True, word_highlight=True, word_highlight_color="#4ADE80").model_dump(mode="json")
        ass_word = build_ass_document(segs, subtitle_config=sub_word)
        assert "{\\kf60}利润{\\kf60}暴增{\\kf80}1091.5%" in ass_word
    finally:
        ToolRegistry.unregister_by_plugin("subtitle_builtin")


@pytest.mark.asyncio
async def test_master_agent_subtitle_tools_end_to_end(monkeypatch: pytest.MonkeyPatch) -> None:
    """验证 4 个主 Agent 内置工具全链路可用（配置/批量替换/样式/校对重切/章节管理）。"""
    plugin = SubtitleBuiltinPlugin()
    for contrib in plugin.contributions():
        ToolRegistry.register(contrib.object, plugin_id="subtitle_builtin")

    store: dict[str, dict[str, Any]] = {
        "proj_agent_1": {
            "id": "proj_agent_1",
            "timeline": _sample_timeline().model_dump(mode="json"),
            "agent_state": {"script_text": "很多人第一次接触 Minecraft 都是从 PCL 开始的。"},
        }
    }

    monkeypatch.setattr("clipwright.services.project_manager.ProjectManager.load", lambda self, pid: store.get(pid))
    monkeypatch.setattr("clipwright.services.project_manager.ProjectManager.save", lambda self, pid, data: store.__setitem__(pid, data) or data)

    try:
        cfg_tool = SubtitleConfigUpdateTool()
        assert cfg_tool.supports_agent("master")
        r_cfg = await cfg_tool.execute(project_id="proj_agent_1", font_size=68, position="top", keyword_highlight=True)
        assert r_cfg.status == ToolStatus.SUCCESS
        assert r_cfg.output["subtitle_config"]["font_size"] == 68
        assert r_cfg.output["subtitle_config"]["position"] == "top"

        batch_tool = SubtitleBatchEditTool()
        r_batch = await batch_tool.execute(
            project_id="proj_agent_1",
            find_replace={"find": "PCL", "replace": "HMCL"},
            shift_ms=500,
        )
        assert r_batch.status == ToolStatus.SUCCESS
        assert r_batch.output["hit_count"] == 1
        assert "HMCL" in r_batch.output["clips"][0]["text"]
        assert r_batch.output["clips"][0]["start_sec"] == pytest.approx(0.5)

        act_tool = SubtitlePipelineActionTool()
        r_exp = await act_tool.execute(project_id="proj_agent_1", action="export", format="srt")
        assert r_exp.status == ToolStatus.SUCCESS
        assert "HMCL" in r_exp.output["content"]

        r_reseg = await act_tool.execute(project_id="proj_agent_1", action="resegment", max_chars_per_line=12, apply=True)
        assert r_reseg.status == ToolStatus.SUCCESS
        assert r_reseg.output["after_count"] >= 2

        chap_tool = ChapterManageTool()
        r_ch = await chap_tool.execute(
            project_id="proj_agent_1",
            action="upsert",
            chapters=[{"id": "ch_1", "title": "开篇", "start_sec": 0.0, "end_sec": 5.0}],
        )
        assert r_ch.status == ToolStatus.SUCCESS
        assert len(r_ch.output["chapters"]) == 1
        r_tog = await chap_tool.execute(project_id="proj_agent_1", action="toggle", chapter_tag_enabled=True)
        assert r_tog.status == ToolStatus.SUCCESS
        assert r_tog.output["chapter_tag_enabled"] is True
    finally:
        ToolRegistry.unregister_by_plugin("subtitle_builtin")


@pytest.mark.asyncio
async def test_sync_plan_enabled_features_respects_plan_toggles():
    """#1 规划书门控：关闭项 0 调用并标 not_generated，开启项自动同步落盘。"""
    from clipwright.services import subtitle_production as sp

    tl = _sample_timeline()
    plan_off = {
        "subtitle_config": {"enabled": False, "bilingual_lang": "off", "keyword_highlight": False},
        "chapter_config": {"chapter_tag_enabled": False, "chapter_card_enabled": False},
    }
    res = await sp.sync_plan_enabled_features(tl, project_id="p_plan_off", plan=plan_off)
    assert tl.subtitle_config.enabled is False
    assert tl.subtitle_feature_state.subtitles.status == "not_generated"
    assert "subtitles" in res["skipped"]
    assert "bilingual" in res["skipped"]
    assert "keyword_highlight" in res["skipped"]
    assert "chapters" in res["skipped"]
    assert res["actions"] == []


def test_inject_chapter_cards_into_ass_standalone_and_merged():
    """#2 成片渲染章节过渡卡：字幕关闭仍可单独渲染章节卡，开启时合并注入。"""
    from clipwright.services.render import inject_chapter_cards_into_ass

    chapters = [
        {"id": "ch_1", "index": 0, "title": "第一章 核心拆解", "start_sec": 0.0, "end_sec": 30.0, "card_duration_sec": 2.2},
    ]
    standalone = inject_chapter_cards_into_ass("", chapters, play_res_x=1920, play_res_y=1080)
    assert "Style: ChapterCard," in standalone
    assert "Style: ChapterCardBg," in standalone
    assert "CHAPTER 01" in standalone
    assert "第一章 核心拆解" in standalone

    merged = inject_chapter_cards_into_ass(
        "[Script Info]\nPlayResX: 1920\n\n[V4+ Styles]\nStyle: Default,Arial,48\n\n[Events]\nDialogue: 0,0:00:00.00,0:00:02.00,Default,,0,0,0,,Hi\n",
        chapters,
    )
    assert "Style: Default," in merged
    assert "Style: ChapterCard," in merged
    assert "第一章 核心拆解" in merged


def test_segmenter_word_remapping_and_align_fixed_count():
    """#8 插件细节：按标点重切优先映射 words[] 精确时间戳；对轴返回 fixed_count。"""
    from plugins.subtitle_align.align import align_segments_with_words
    from plugins.subtitle_builtin.segmenter import segment_script_text

    words = [
        {"word": "你好", "start_sec": 0.0, "end_sec": 0.6},
        {"word": "世界，", "start_sec": 0.6, "end_sec": 1.3},
        {"word": "今天", "start_sec": 1.5, "end_sec": 2.1},
        {"word": "真棒。", "start_sec": 2.1, "end_sec": 3.0},
    ]
    segs = segment_script_text("你好世界，今天真棒。", max_chars_per_line=10, split_mode="punctuation", words=words)
    assert len(segs) == 2
    assert segs[0]["start_sec"] == 0.0
    assert segs[0]["end_sec"] == 1.3
    assert len(segs[0]["words"]) == 2
    assert segs[1]["start_sec"] == 1.5
    assert segs[1]["end_sec"] == 3.0

    aligned = align_segments_with_words([
        {"start_sec": 0.0, "end_sec": 2.0, "text": "A"},
        {"start_sec": 1.5, "end_sec": 3.0, "text": "B"},  # overlaps -> clamped
    ])
    assert aligned["monotonic_ok"] is True
    assert aligned["fixed_count"] == 1
    assert aligned["segments"][1]["start_sec"] == 2.0


@pytest.mark.asyncio
async def test_subtitle_agent_tool_emits_timeline_artifact_event(monkeypatch):
    """#3 主 Agent 字幕工具保存后推送 artifact(kind=timeline) 事件以热刷新编辑器。"""
    from clipwright.services import project_manager as pm_mod
    from clipwright.services import task_events as te_mod
    from clipwright.tool.subtitle_agent_tools import SubtitleConfigUpdateTool

    tl = _sample_timeline()
    store = {"p_emit": {"timeline": tl.model_dump(mode="json")}}

    class _FakePM:
        def load(self, pid):
            return store.get(pid)

        def save(self, pid, data):
            store[pid] = data

    emitted: list[tuple] = []
    monkeypatch.setattr(pm_mod, "ProjectManager", _FakePM)
    monkeypatch.setattr("clipwright.tool.subtitle_agent_tools.ProjectManager", _FakePM)
    monkeypatch.setattr(te_mod, "emit", lambda *a, **kw: emitted.append((a, kw)))

    tool = SubtitleConfigUpdateTool()
    res = await tool.execute(project_id="p_emit", task_id="task_999", enabled=False)
    assert res.status in (ToolStatus.SUCCESS, ToolStatus.SUCCESS.value)
    assert len(emitted) == 1
    args, kwargs = emitted[0]
    assert args[0] == "task_999"
    assert args[1] == "artifact"
    assert args[3]["kind"] == "timeline"
    assert args[3]["project_id"] == "p_emit"

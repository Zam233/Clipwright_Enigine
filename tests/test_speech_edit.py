"""S3：口播剪辑执行服务 / speech_edit_builtin 插件 / 任务 API / 自主编排守卫测试（#13）。"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from clipwright.schema.harness_entry import (
    SpeechEditItem,
    SpeechEditOverlay,
    SpeechEditPlan,
    target_time_for_source_time,
    validate_speech_edit_plan,
)
from clipwright.schema.timeline import Clip, ClipKind, Timeline, Track
from clipwright.services import speech_edit as se


def _plan(source: str, **overrides) -> SpeechEditPlan:
    items = [
        SpeechEditItem(id="e1", action="keep", src_start_sec=1.0, src_end_sec=5.0, order=0,
                       reason_code="keep", text="第一句"),
        SpeechEditItem(id="e2", action="cut", src_start_sec=5.0, src_end_sec=7.0,
                       reason_code="silence", reason="停顿"),
        SpeechEditItem(id="e3", action="keep", src_start_sec=7.0, src_end_sec=10.0, order=1,
                       reason_code="keep", text="第二句"),
    ]
    data = dict(
        plan_id="sep_test", version=1, source_asset_id="sha_demo", source_path=source,
        source_duration_sec=10.0, items=items,
    )
    data.update(overrides)
    return SpeechEditPlan(**data)


def _source(tmp_path: Path) -> str:
    p = tmp_path / "talk.mp4"
    p.write_bytes(b"fake-video")
    return str(p)


def test_apply_creates_synced_video_audio_captions(tmp_path) -> None:
    plan = _plan(_source(tmp_path))
    tl = Timeline()
    res = se.apply_speech_edit_plan(tl, plan)
    assert res.ok, res.error
    assert res.duration_sec == 7.0
    assert res.clip_count == 4 and res.caption_count == 2
    out = res.timeline
    assert out is not None and out.duration_sec == 7.0
    assert out.speech_edit_ref["plan_id"] == "sep_test"
    tracks = {str(t.kind): t for t in out.tracks}
    assert {"video", "audio", "caption"} <= set(tracks)
    vclips = tracks["video"].clips
    aclips = tracks["audio"].clips
    cclips = tracks["caption"].clips
    assert len(vclips) == 2 and len(aclips) == 2 and len(cclips) == 2
    # 保留段映射：e1 源 1-5 → 目标 0-4；e3 源 7-10 → 目标 4-7（删除段 5-7 不残留）
    assert [c.start_sec for c in vclips] == [0.0, 4.0]
    assert [c.duration_sec for c in vclips] == [4.0, 3.0]
    assert [c.source_offset_sec for c in vclips] == [1.0, 7.0]
    assert [c.source_start_sec for c in vclips] == [1.0, 7.0]
    assert [c.source_end_sec for c in vclips] == [5.0, 10.0]
    assert all(c.original_audio is True for c in vclips)
    assert [c.start_sec for c in aclips] == [0.0, 4.0]
    assert all(c.metadata.get("original_audio") is True for c in aclips)
    assert [c.text for c in cclips] == ["第一句", "第二句"]
    # 轨道 kind
    assert str(tracks["video"].kind).lower() == "video"
    assert str(tracks["audio"].kind).lower() == "audio"
    assert str(tracks["caption"].kind).lower() == "caption"


def test_reapply_is_idempotent_no_duplicate_clips(tmp_path) -> None:
    plan = _plan(_source(tmp_path))
    res1 = se.apply_speech_edit_plan(Timeline(), plan)
    assert res1.ok
    tl2 = res1.timeline
    res2 = se.apply_speech_edit_plan(tl2, plan)
    assert res2.ok
    out = res2.timeline
    vclips = [c for t in out.tracks if str(t.kind) == "video" for c in t.clips]
    aclips = [c for t in out.tracks if str(t.kind) == "audio" for c in t.clips]
    cclips = [c for t in out.tracks if str(t.kind) == "caption" for c in t.clips]
    assert len(vclips) == 2 and len(aclips) == 2 and len(cclips) == 2


def test_invalid_plan_does_not_modify_timeline(tmp_path) -> None:
    bad = _plan(_source(tmp_path))
    bad.items[0].src_end_sec = 12.0  # 越界
    tl = Timeline(id="keep_me")
    before = tl.model_dump()
    res = se.apply_speech_edit_plan(tl, bad)
    assert res.ok is False and res.error
    assert tl.model_dump() == before


def test_dry_run_does_not_write_timeline(tmp_path) -> None:
    plan = _plan(_source(tmp_path))
    tl = Timeline()
    res = se.apply_speech_edit_plan(tl, plan, dry_run=True)
    assert res.ok and res.dry_run and res.duration_sec == 7.0
    assert tl.tracks == []


def test_caption_words_remapped_to_target(tmp_path) -> None:
    plan = _plan(_source(tmp_path))
    tl = Timeline()
    track = Track(id="cap_track", name="字幕轨", kind=ClipKind.CAPTION, index=2)
    track.clips.append(Clip(
        id="cap1", kind=ClipKind.CAPTION, asset_id="", track_id="cap_track",
        start_sec=0.0, duration_sec=10.0, text="旧字幕",
        metadata={"words": [
            {"word": "一", "start_sec": 1.0, "end_sec": 2.0},
            {"word": "删", "start_sec": 5.2, "end_sec": 6.0},
            {"word": "二", "start_sec": 8.0, "end_sec": 9.0},
        ]},
    ))
    tl.tracks.append(track)
    res = se.apply_speech_edit_plan(tl, plan)
    assert res.ok
    caps = [c for t in res.timeline.tracks if str(t.kind) == "caption" for c in t.clips]
    words = [w for c in caps for w in (c.metadata.get("words") or [])]
    by_word = {w["word"]: w for w in words}
    assert "删" not in by_word
    assert by_word["一"]["start_sec"] == 0.0
    assert by_word["二"]["start_sec"] == 5.0


def test_overlay_after_item_inserts_into_timeline_and_shifts_following(tmp_path) -> None:
    source = _source(tmp_path)
    ov_asset = tmp_path / "broll.png"
    ov_asset.write_bytes(b"image-bytes")
    plan = _plan(source, overlays=[SpeechEditOverlay(
        type="b_roll", after_item_id="e1", asset_id=str(ov_asset), duration_sec=1.5,
    )])
    res = se.apply_speech_edit_plan(Timeline(), plan)
    assert res.ok, res.error
    assert res.duration_sec == 8.5
    assert res.clip_count == 5
    out = res.timeline
    tracks = {str(t.kind): t for t in out.tracks if not (t.metadata or {}).get("speech_edit_overlay")}
    vclips = sorted(tracks["video"].clips, key=lambda c: c.start_sec)
    assert [round(c.start_sec, 3) for c in vclips] == [0.0, 5.5]
    ov_tracks = [t for t in out.tracks if (t.metadata or {}).get("speech_edit_overlay")]
    assert len(ov_tracks) == 1 and ov_tracks[0].index > 0
    ov_clip = ov_tracks[0].clips[0]
    assert ov_clip.start_sec == 4.0 and ov_clip.duration_sec == 1.5
    assert ov_clip.metadata.get("overlay_type") == "b_roll"
    caps = sorted([c for t in out.tracks if str(t.kind) == "caption" for c in t.clips],
                  key=lambda c: c.start_sec)
    assert [round(c.start_sec, 3) for c in caps] == [0.0, 5.5]
    # 源→目标映射也把 overlay 时长算进后续保留段
    assert target_time_for_source_time(plan, 8.0) == 6.5
    # 缺素材的 overlay 只警告，不破坏基础时间线
    bad_overlay = _plan(source, overlays=[SpeechEditOverlay(
        type="b_roll", after_item_id="e1", asset_id=str(tmp_path / "missing.png"), duration_sec=1.0,
    )])
    res2 = se.apply_speech_edit_plan(Timeline(), bad_overlay)
    assert res2.ok and res2.duration_sec == 7.0
    assert any("overlay_skipped_missing_asset" in w for w in res2.warnings)


def test_blackboard_plan_update_and_patch_optimistic_lock(tmp_path) -> None:
    from clipwright.services import task_blackboard as bb

    tid = "task_plan_test"
    plan = _plan(_source(tmp_path))
    se.save_speech_edit_plan(plan, task_id=tid)
    loaded = se.load_latest_plan(tid)
    assert loaded and loaded["plan_id"] == "sep_test"
    # 版本不匹配 → 409
    p, err, status = se.patch_speech_edit_plan(tid, {"version": 99, "items": [{"id": "e2", "action": "keep"}]})
    assert p is None and status == 409 and "版本冲突" in err
    # 正确版本：把 e2 从 cut 改为 keep（与 e3 相邻不重叠）→ v2
    p, err, status = se.patch_speech_edit_plan(tid, {"version": 1, "items": [{"id": "e2", "action": "keep", "reason_code": "keep"}]})
    assert status == 200 and p is not None and p.version == 2
    assert any(i.id == "e2" and i.action == "keep" for i in p.items)
    from clipwright.services import task_events as te

    ev_types = [e.type for e in te.events(tid)]
    assert "speech_edit_plan_updated" in ev_types
    te.clear(tid)
    # 改成与 e1 重叠的 keep → 422 且不改版本
    p2, err2, status2 = se.patch_speech_edit_plan(tid, {"version": 2, "items": [{"id": "e2", "src_start_sec": 4.5, "action": "keep"}]})
    assert p2 is None and status2 == 422
    assert (se.load_latest_plan(tid) or {}).get("version") == 2
    bb.reset(tid)


def test_plugin_tool_and_capability_resolution(tmp_path) -> None:
    from clipwright.tool import register_builtin_tools
    from clipwright.tool.capabilities import resolve
    from clipwright.tool.registry import ToolRegistry
    from plugins.speech_edit_builtin.main import SpeechEditApplyTool, SpeechEditBuiltinPlugin

    register_builtin_tools()
    plugin = SpeechEditBuiltinPlugin()
    contribs = plugin.contributions()
    assert contribs and contribs[0].kind.value == "tool"
    tool = SpeechEditApplyTool()
    assert tool.capability == "speech_edit_apply" and tool.permission_tier == "write_local"
    assert tool.dry_run_capable is True and "master" in tool.supported_agents
    ToolRegistry.register(tool)
    try:
        found = resolve("speech_edit_apply")
        assert found is not None and found.name == "speech_edit_apply"

        # 能力替换：更高优先级的第三方实现接管（不改 Agent 源码）
        from clipwright.tool.base import BaseTool

        class _AltSpeechEdit(BaseTool):
            name = "alt_speech_edit"
            capability = "speech_edit_apply"
            capability_priority = 99
            permission_tier = "write_local"
            agent_callable = True
            supported_agents = ("master",)

            async def execute(self, **kwargs):  # noqa: ANN003
                raise NotImplementedError

        ToolRegistry.register(_AltSpeechEdit())
        try:
            assert resolve("speech_edit_apply").name == "alt_speech_edit"
        finally:
            # 移除替代件，避免污染后续测试的能力解析
            ToolRegistry.unregister("alt_speech_edit")

        import asyncio

        plan = _plan(_source(tmp_path))
        result = asyncio.run(tool.execute(plan=plan.model_dump(), dry_run=True))
        assert str(result.status) in ("success", "ok")
        assert result.output["dry_run"] is True and result.output["duration_sec"] == 7.0
    finally:
        # 不给后续测试留下无 plugin_id 的同名工具（否则真实 loader 加载插件会被内置优先拦下）
        ToolRegistry.unregister("speech_edit_apply")


def test_task_speech_edit_api_get_patch(tmp_path) -> None:
    from clipwright.api import task as task_api
    from clipwright.services import task_blackboard as bb

    tid = "task_api_plan"
    plan = _plan(_source(tmp_path))
    se.save_speech_edit_plan(plan, task_id=tid)
    app = FastAPI()
    app.include_router(task_api.router)
    c = TestClient(app)
    got = c.get(f"/api/task/{tid}/speech-edit-plan")
    assert got.status_code == 200 and got.json()["plan"]["plan_id"] == "sep_test"
    patched = c.patch(f"/api/task/{tid}/speech-edit-plan",
                      json={"version": 1, "items": [{"id": "e2", "action": "keep", "reason_code": "keep"}]})
    assert patched.status_code == 200 and patched.json()["plan"]["version"] == 2
    conflict = c.patch(f"/api/task/{tid}/speech-edit-plan",
                       json={"version": 1, "items": [{"id": "e3", "action": "cut"}]})
    assert conflict.status_code == 409
    assert c.get("/api/task/no_such_task/speech-edit-plan").status_code == 404
    bb.reset(tid)


def test_autonomy_prompt_guard_no_fixed_stage_sequence() -> None:
    from clipwright import prompts

    normal = prompts.LOOP_NORMAL_SYSTEM
    plan_only = prompts.LOOP_PLAN_ONLY_SYSTEM
    assert "依次派阶段（structure→material→edit→animation→audio）" not in normal
    assert "必须派发 structure" not in normal
    assert "阶段顺序是硬约束" not in normal
    assert "HARNESS_AUTONOMY_NOTE" in dir(prompts) or "自主能力使用" in normal
    assert "自主能力使用" in normal and "自主能力使用" in plan_only
    assert "固定阶段序列" in normal or "固定阶段序列" in plan_only
    assert "speech_edit_apply" not in normal  # 不在提示词写死工具名
    assert "speech_edit_apply" not in plan_only


def test_tier_map_empty_and_surface_contains_new_capability() -> None:
    from clipwright.services.capability_matrix import TIER_MAP
    from clipwright.tool import register_builtin_tools
    from clipwright.tool.capabilities import catalog
    from plugins.speech_edit_builtin.main import SpeechEditApplyTool
    from clipwright.tool.registry import ToolRegistry

    register_builtin_tools()
    ToolRegistry.register(SpeechEditApplyTool())
    try:
        assert TIER_MAP == {}
        cat = catalog()
        assert "speech_edit_apply" in cat["tools"]
        assert "speech_activity" in cat["tools"]
    finally:
        ToolRegistry.unregister("speech_edit_apply")


def test_missing_overlay_does_not_drift_subsequent_word_timings(tmp_path) -> None:
    """回归：overlay 素材缺失被跳过时，后续字幕词级时间戳不得提前漂移 ov_dur。"""
    from clipwright.schema.harness_entry import SpeechEditOverlay
    from clipwright.schema.timeline import Clip, ClipKind, Timeline, Track

    src = _source(tmp_path)
    plan = _plan(src)
    plan.overlays = [
        SpeechEditOverlay(
            type="broll",
            asset_id="nonexistent_missing_broll.mp4",
            after_item_id="e1",
            duration_sec=5.0,
        )
    ]
    tl = Timeline(
        tracks=[
            Track(
                id="t_cap",
                name="字幕轨",
                kind=ClipKind.CAPTION,
                index=2,
                clips=[
                    Clip(
                        id="old_cap",
                        kind=ClipKind.CAPTION,
                        asset_id=str(src),
                        track_id="t_cap",
                        start_sec=0.0,
                        duration_sec=10.0,
                        text="你好世界",
                        metadata={
                            "speech_edit": True,
                            "words": [
                                {"word": "你好", "start_sec": 0.5, "end_sec": 1.5},
                                {"word": "世界", "start_sec": 7.5, "end_sec": 8.5},
                            ],
                        },
                    )
                ],
            )
        ]
    )

    res = se.apply_speech_edit_plan(tl, plan, dry_run=False)
    assert res.ok is True
    assert any("overlay_skipped_missing_asset" in w for w in res.warnings)
    assert res.timeline is not None

    # e1=[0,4] (dur 4.0), missing overlay skipped (0s), e3=[7,10] -> placed at [4.0, 7.0]
    cap_track = next(t for t in res.timeline.tracks if t.kind == ClipKind.CAPTION)
    assert len(cap_track.clips) == 2
    second_cap = cap_track.clips[1]
    assert second_cap.start_sec == 4.0
    words = second_cap.metadata.get("words") or []
    assert len(words) == 1
    # 源时间 7.5..8.5 在 e3([7,10]) 内偏移 +0.5..+1.5，故目标时间必须是 4.5..5.5（而非漂移到 9.5..10.5）
    assert words[0]["start_sec"] == 4.5
    assert words[0]["end_sec"] == 5.5

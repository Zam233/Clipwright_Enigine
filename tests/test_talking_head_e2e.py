"""S6：纯口播原片自动剪成片端到端（识别 → 剪辑决策 → speech_edit_apply → Timeline）（#13）。"""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from clipwright.config import settings
from clipwright.schema.harness_entry import SpeechEditItem, SpeechEditPlan
from clipwright.services import recognition as rec_mod
from clipwright.services import speech_edit as se
from clipwright.services import workspace as ws_mod
from clipwright.services.workspace import Workspace
from plugins.speech_edit_builtin.main import SpeechEditApplyTool


@pytest.fixture(autouse=True)
def _isolated_roots(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "workspace_dir", tmp_path / "workspaces")
    monkeypatch.setattr(settings, "project_dir", tmp_path / "projects")
    ws_mod.clear_events()
    yield
    ws_mod.clear_events()


def _setup_talking_head_workspace() -> tuple[Workspace, Path, str]:
    pid = "proj_e2e_talk"
    ws = Workspace(pid)
    meta = ws.ensure(name="e2e", vision=False)
    root = Path(meta["root"])
    video = root / "materials" / "video" / "talking_head.mp4"
    video.parent.mkdir(parents=True, exist_ok=True)
    video.write_bytes(b"fake-talking-head" * 32)
    sha = "b" * 64
    reg = ws.load_registry()
    reg.setdefault("materials", {})[sha] = {
        "sha256": sha, "path": str(video), "rel": "video/talking_head.mp4", "kind": "video",
        "size": video.stat().st_size, "mtime": round(video.stat().st_mtime, 3), "status": "indexed",
        "meta": {"duration": 8.0, "width": 1080, "height": 1920, "fps": 30, "sample_rate": 48000, "codec": "aac"},
        "vision": {"status": "ok", "summary": {"text": "竖屏口播画面"}, "tags": ["口播"], "provider": "llm"},
    }
    reg.setdefault("paths", {})["video/talking_head.mp4"] = {
        "sha256": sha, "size": video.stat().st_size, "mtime": round(video.stat().st_mtime, 3),
    }
    ws.save_registry(reg)
    return ws, video, sha


def _patch_caps(monkeypatch) -> None:
    async def _call(cap, **kwargs):  # noqa: ANN001
        if cap == "audio_extract":
            out = Path(kwargs["output_path"])
            out.write_bytes(b"wav")
            return {"output_path": str(out), "format": "wav"}, ""
        if cap == "transcribe":
            return {
                "text": "开场白停留太久了重来一次今天讲讲剪辑",
                "language": "zh", "duration_sec": 8.0,
                "segments": [
                    {"start": 0.2, "end": 1.8, "text": "开场白"},
                    {"start": 3.0, "end": 5.0, "text": "今天讲讲剪辑"},
                    {"start": 6.0, "end": 7.6, "text": "重来一次"},
                ],
                "silences": [
                    {"start": 1.8, "end": 3.0, "where": "between"},
                    {"start": 5.0, "end": 6.0, "where": "between"},
                ],
            }, ""
        if cap == "scene_detect":
            return {"scene_changes": [{"timestamp_sec": 2.4}]}, ""
        return None, f"能力缺失: {cap}"

    monkeypatch.setattr(rec_mod, "_call_capability", _call)


def test_talking_head_e2e_recognize_decide_apply_timeline(monkeypatch) -> None:
    ws, video, sha = _setup_talking_head_workspace()
    _patch_caps(monkeypatch)

    # 1) 上传后的自动识别（无需外部文稿/TTS）
    rec = asyncio.run(rec_mod.run_recognition_inline(ws.project_id, sha, force=True))
    assert rec.status == "ready"
    assert rec.audio and len(rec.audio.segments) == 3
    assert rec.audio.transcript == "开场白停留太久了重来一次今天讲讲剪辑"
    assert len(rec.audio.silences) == 2
    assert rec.video and rec.video.scene_cuts_sec == [2.4]

    # 2) 主 Agent（模型）给出的口播剪辑决策：删停顿/重说，保留口播主体
    plan = SpeechEditPlan(
        plan_id="sep_e2e", version=1,
        source_asset_id=sha, source_path="video/talking_head.mp4", source_duration_sec=8.0,
        status="draft",
        decided_by={"agent": "master", "prompt_version": "test"},
        provenance={"planner": "model", "fallback_used": False},
        items=[
            SpeechEditItem(id="k1", action="keep", src_start_sec=0.2, src_end_sec=1.8,
                           order=0, reason_code="keep", text="开场白"),
            SpeechEditItem(id="c1", action="cut", src_start_sec=1.8, src_end_sec=3.0,
                           reason_code="silence", reason="停顿"),
            SpeechEditItem(id="k2", action="keep", src_start_sec=3.0, src_end_sec=5.0,
                           order=1, reason_code="keep", text="今天讲讲剪辑"),
            SpeechEditItem(id="c2", action="cut", src_start_sec=5.0, src_end_sec=6.0,
                           reason_code="retake", reason="重说/口误"),
            SpeechEditItem(id="k3", action="keep", src_start_sec=6.0, src_end_sec=7.6,
                           order=2, reason_code="keep", text="重来一次"),
        ],
    )

    # 3) 通过插件语义能力 speech_edit_apply 落到时间线（黑板）
    task_id = "task_e2e_talk"
    from clipwright.services import task_blackboard as bb

    bb.reset(task_id)
    tool = SpeechEditApplyTool()
    result = asyncio.run(tool.execute(
        plan=plan.model_dump(), task_id=task_id, project_id="",
        workspace_root=str(ws.dirs().root), dry_run=False, idempotency_key="e2e-1",
    ))
    assert str(result.status) in ("success", "ok"), result.error
    out = result.output
    assert out["ok"] and out["duration_sec"] == 5.2  # 1.6 + 2.0 + 1.6
    assert out["clip_count"] == 6 and out["caption_count"] == 3

    # 4) 校验时间线：删除段不残留；视频/原声同步；字幕重映射到目标时间
    tl = se.load_task_timeline(task_id)
    assert tl is not None and tl.duration_sec == 5.2
    assert tl.speech_edit_ref and tl.speech_edit_ref["plan_id"] == "sep_e2e"
    tracks = {str(t.kind): t for t in tl.tracks}
    vclips = sorted(tracks["video"].clips, key=lambda c: c.start_sec)
    aclips = sorted(tracks["audio"].clips, key=lambda c: c.start_sec)
    cclips = sorted(tracks["caption"].clips, key=lambda c: c.start_sec)
    # 源内映射
    assert [c.source_start_sec for c in vclips] == [0.2, 3.0, 6.0]
    assert [c.source_end_sec for c in vclips] == [1.8, 5.0, 7.6]
    assert [round(c.start_sec, 3) for c in vclips] == [0.0, 1.6, 3.6]
    assert [round(c.start_sec, 3) for c in aclips] == [0.0, 1.6, 3.6]
    assert [c.source_start_sec for c in aclips] == [0.2, 3.0, 6.0]
    assert all(c.original_audio is True for c in vclips + aclips)
    # 删除段 [1.8,3.0] / [5.0,6.0] 不残留
    for clip in vclips:
        if clip.speech_edit_item_id == "c1":
            raise AssertionError("cut clip leaked into timeline")
        assert clip.speech_edit_item_id in ("k1", "k2", "k3")
    assert [c.text for c in cclips] == ["开场白", "今天讲讲剪辑", "重来一次"]
    assert [round(c.start_sec, 3) for c in cclips] == [0.0, 1.6, 3.6]

    # 5) 幂等重放不重复写
    result2 = asyncio.run(tool.execute(
        plan=plan.model_dump(), task_id=task_id, project_id="",
        workspace_root=str(ws.dirs().root), dry_run=False, idempotency_key="e2e-1",
    ))
    assert str(result2.status) in ("success", "ok")
    assert "idempotent_replay" in result2.output.get("warnings", [])
    tl2 = se.load_task_timeline(task_id)
    assert sum(len(t.clips) for t in tl2.tracks if str(t.kind) == "video") == 3

    # 6) 黑板计划状态 = applied；任务事件流产出语义事件（speech_edit_plan_applied）
    latest = se.load_latest_plan(task_id)
    assert latest and latest["status"] == "applied" and latest["version"] == 1
    from clipwright.services import task_events as te

    ev_types = [e.type for e in te.events(task_id)]
    assert "speech_edit_plan_applied" in ev_types
    assert "artifact" in ev_types  # timeline artifact 事件仍保留
    te.clear(task_id)
    bb.reset(task_id)


def test_talking_head_e2e_dry_run_and_invalid_plan_safe(monkeypatch) -> None:
    ws, _video, sha = _setup_talking_head_workspace()
    plan = SpeechEditPlan(
        plan_id="sep_bad", version=1, source_asset_id=sha,
        source_path="video/talking_head.mp4", source_duration_sec=8.0,
        items=[SpeechEditItem(id="k", action="keep", src_start_sec=0.0, src_end_sec=99.0, reason_code="keep")],
    )
    tool = SpeechEditApplyTool()
    result = asyncio.run(tool.execute(
        plan=plan.model_dump(), task_id="", project_id="", workspace_root=str(ws.dirs().root), dry_run=True,
    ))
    assert str(result.status) == "error"
    assert "超出源时长" in str(result.error or "")

"""S2：素材识别服务 / 工作区识别 API / 入口复合输入解构测试（#13）。"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from clipwright.config import settings
from clipwright.services import recognition as rec_mod
from clipwright.services import workspace as ws_mod
from clipwright.services.workspace import Workspace


@pytest.fixture(autouse=True)
def _isolated_roots(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "workspace_dir", tmp_path / "workspaces")
    monkeypatch.setattr(settings, "project_dir", tmp_path / "projects")
    ws_mod.clear_events()
    yield
    ws_mod.clear_events()


def _make_video_workspace(pid: str = "proj_rec123", *, with_meta: bool = True) -> tuple[Workspace, Path, str]:
    ws = Workspace(pid)
    meta = ws.ensure(name="rec", vision=False)
    root = Path(meta["root"])
    p = root / "materials" / "video" / "talk.mp4"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(b"fake-video-bytes" * 16)
    sha = "a" * 64
    reg = ws.load_registry()
    entry = {
        "sha256": sha, "path": str(p), "rel": "video/talk.mp4", "kind": "video",
        "size": p.stat().st_size, "mtime": round(p.stat().st_mtime, 3),
        "status": "indexed", "tags": ["video"], "asset_id": "legacy_a1",
        "vision": {"status": "ok", "summary": {"text": "演示画面"}, "tags": ["夜景"], "provider": "llm"},
        "indexed_at": "2026-12-14T00:00:00Z",
    }
    if with_meta:
        entry["meta"] = {"duration": 10.0, "width": 1920, "height": 1080, "fps": 30,
                         "sample_rate": 48000, "codec": "aac"}
    reg.setdefault("materials", {})[sha] = entry
    reg.setdefault("paths", {})["video/talk.mp4"] = {
        "sha256": sha, "size": p.stat().st_size, "mtime": round(p.stat().st_mtime, 3),
    }
    ws.save_registry(reg)
    return ws, p, sha


def _fake_capabilities(monkeypatch, *, missing: set[str] | None = None, tmp_dir: Path | None = None):
    missing = missing or set()

    async def _call(cap, **kwargs):
        if cap in missing:
            return None, f"能力缺失: {cap}"
        if cap == "media_probe":
            return {
                "duration_sec": 10.0,
                "streams": [
                    {"codec_type": "video", "width": 1920, "height": 1080, "codec": "h264", "fps": "30/1"},
                    {"codec_type": "audio", "codec": "aac", "sample_rate": "48000", "channels": 2},
                ],
            }, ""
        if cap == "audio_extract":
            out = Path(kwargs.get("output_path") or (tmp_dir or Path(kwargs["input_path"]).parent) / "a.wav")
            out.write_bytes(b"wav")
            return {"output_path": str(out), "format": "wav"}, ""
        if cap == "transcribe":
            return {
                "text": "你好世界", "language": "zh", "duration_sec": 10.0,
                "segments": [
                    {"start": 0.5, "end": 2.0, "text": "你好",
                     "words": [{"word": "你", "start": 0.5, "end": 1.0}]},
                    {"start": 3.0, "end": 5.0, "text": "世界"},
                ],
                "silences": [{"start": 2.0, "end": 3.0, "where": "between"},
                             {"start": 5.0, "end": 10.0, "where": "tail"}],
            }, ""
        if cap == "speech_activity":
            return {"silences": [{"start_sec": 2.0, "end_sec": 3.0, "where": "between"}]}, ""
        if cap == "scene_detect":
            return {"scene_changes": [{"timestamp_sec": 2.5}, {"timestamp_sec": 7.0}]}, ""
        if cap == "bpm_detect":
            return {"bpm": 120.0}, ""
        return None, f"能力缺失: {cap}"

    monkeypatch.setattr(rec_mod, "_call_capability", _call)


def test_run_recognition_inline_builds_structured_result(monkeypatch) -> None:
    ws, _p, sha = _make_video_workspace("proj_rec_api1")
    _fake_capabilities(monkeypatch)
    rec = asyncio.run(rec_mod.run_recognition_inline("proj_rec_api1", "video/talk.mp4", force=True))
    assert rec.asset_id == sha
    assert rec.status == "ready"
    assert rec.probe and rec.probe.width == 1920 and rec.probe.height == 1080
    assert rec.vision and rec.vision.summary == "演示画面" and rec.vision.tags == ["夜景"]
    assert rec.audio and rec.audio.transcript == "你好世界"
    assert rec.audio.has_speech is True
    assert len(rec.audio.segments) == 2 and rec.audio.segments[0].words[0].word == "你"
    assert len(rec.audio.silences) == 2
    assert rec.video and rec.video.scene_cuts_sec == [2.5, 7.0]
    assert rec.sources.get("transcribe") == "transcribe"
    assert rec.sources.get("scene_detect") == "scene_detect"
    assert rec.sources.get("vision") == "workspace_index"
    # 持久化
    saved = rec_mod.load_recognition(ws, sha)
    assert saved is not None and saved.status == "ready"
    path = rec_mod.recognition_path(ws, sha)
    assert path.is_file() and json.loads(path.read_text(encoding="utf-8"))["status"] == "ready"
    # 事件
    evs = ws_mod.events("proj_rec_api1")
    types = [str((e.get("detail") or {}).get("type")) for e in evs]
    assert "recognition_started" in types and "recognition_ready" in types


def test_recognition_missing_capability_is_partial_not_crash(monkeypatch) -> None:
    _ws, _p, sha = _make_video_workspace("proj_rec_api2")
    _fake_capabilities(monkeypatch, missing={"transcribe"})
    rec = asyncio.run(rec_mod.run_recognition_inline("proj_rec_api2", sha, force=True))
    assert rec.status == "partial"
    assert "能力缺失: transcribe" in rec.error
    assert rec.probe is not None  # 其他识别结果仍保留


def test_recognition_api_get_post_and_list(monkeypatch) -> None:
    from clipwright.api import workspace as workspace_api

    pid = "proj_rec_api3"
    ws, _p, sha = _make_video_workspace(pid)
    _fake_capabilities(monkeypatch)
    asyncio.run(rec_mod.run_recognition_inline(pid, sha, force=True))

    app = FastAPI()
    app.include_router(workspace_api.router)
    c = TestClient(app)
    # 列表追加识别摘要
    lst = c.get(f"/api/workspace/{pid}/materials")
    assert lst.status_code == 200
    item = lst.json()["items"][0]
    assert item["recognition_summary"]["status"] == "ready"
    assert item["recognition_summary"]["summary"]["transcript_preview"].startswith("你好世界")
    # GET 识别结果
    got = c.get(f"/api/workspace/{pid}/materials/{sha}/recognition")
    assert got.status_code == 200 and got.json()["audio"]["transcript"] == "你好世界"
    # 404
    assert c.get(f"/api/workspace/{pid}/materials/nope/recognition").status_code == 404

    async def _fake_submit(project_id, asset_ref="", **kwargs):
        return {"asset_id": sha, "status": "ready", "recognition": {"asset_id": sha, "status": "ready"}}

    monkeypatch.setattr(rec_mod, "submit_recognition", _fake_submit)
    post = c.post(f"/api/workspace/{pid}/materials/{sha}/recognize", json={"force": True})
    assert post.status_code == 200 and post.json()["status"] == "ready"


def test_requirements_intake_parse_and_fallback(monkeypatch) -> None:
    from clipwright.services.requirements_service import RequirementsService

    class _FakeLLM:
        async def structured_output(self, **kwargs):  # noqa: ANN003
            return {
                "topic": "AI 工具测评", "script": "第一句。第二句。", "visual_plan": "实拍开场",
                "material_constraints": "只用真实产品画面", "avoid_rules": ["不要标题党"],
                "instructions": ["剪掉停顿和口误"], "source_roles": {"sha_a": "talking_head_source"},
                "notes": "",
            }

    svc = RequirementsService()
    svc._llm = _FakeLLM()
    raw = "做一期 AI 工具测评，实拍开场，只用真实产品画面，不要标题党，剪掉停顿和口误。"
    intake = asyncio.run(svc.parse_intake(raw, [{"asset_id": "sha_a", "role": "talking_head_source"}]))
    assert intake["parse_status"] == "ready"
    assert intake["raw"] == raw  # 原文完整保留
    assert intake["parsed"]["topic"] == "AI 工具测评"
    assert intake["parsed"]["avoid_rules"] == ["不要标题党"]
    assert intake["source_assets"][0]["asset_id"] == "sha_a"

    class _BoomLLM:
        async def structured_output(self, **kwargs):  # noqa: ANN003
            raise RuntimeError("llm offline")

    svc._llm = _BoomLLM()
    failed = asyncio.run(svc.parse_intake("保留这句话", []))
    assert failed["parse_status"] == "failed"
    assert failed["raw"] == "保留这句话" and failed["parsed"] == {}

    # apply_intake 合并 + 回填旧字段
    user_inputs = {"intake": {"raw": "旧输入", "parsed": {}, "source_assets": [], "parse_status": "ready"}}
    svc._llm = _FakeLLM()
    merged = asyncio.run(svc.apply_intake(user_inputs, "新需求：实拍开场", []))
    assert "旧输入" in merged["raw"] and "新需求：实拍开场" in merged["raw"]
    assert user_inputs["topic"] == "AI 工具测评"
    assert user_inputs["script_text"] == "第一句。第二句。"


def test_context_loader_injects_intake_and_source_media() -> None:
    from clipwright.services import context_loader

    task = SimpleNamespace(
        id="task_x", request=SimpleNamespace(extra={
            "intake": {"raw": "剪掉停顿", "parsed": {"topic": "口播"}, "source_assets": []},
            "source_media": [{"asset_id": "sha_a", "role": "talking_head_source",
                              "recognition": {"status": "ready", "summary": {"transcript_preview": "你好"}}}],
        })
    )
    text, count = context_loader._harness_intake_digest(task)
    assert "剪掉停顿" in text and "sha_a" in text and "你好" in text
    assert count == 1

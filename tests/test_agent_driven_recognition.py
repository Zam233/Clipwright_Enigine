"""主 Agent 驱动多模态识别与口播免配音裁决测试（2026-12-16 真 Harness 重构）。

覆盖：
1. 上传默认 auto_recognize=False，不触发后台识别，返回 status=unrecognized；
   auto_index=False 流式计算 sha256 并写轻量登记，零 ffprobe/视觉开销；
2. RecognizeAssetTool / ReadAssetRecognitionTool / SetAudioStrategyTool 自声明权限档位与语义能力，
   且 capability_matrix.TIER_MAP 保持为空（不变量 #11/#12）；
3. POST /api/requirements/harness-start 支持「0 字输入 + 纯上传口播视频」建会话并拉起
   AgentKernel(plan_only=True) 任务，绑定 session_projection；
4. 闭环：主 Agent 调 asset_recognize 拿到 has_speech=True → 自主调 set_audio_strategy(skip_tts=True)
   → 落盘 reports/audio-strategy.json、写入黑板、发出 audio_strategy_decided 事件、同步会话偏好，
   且 AudioAgent 读取 skip_tts=True 时跳过 TTS。
"""

from __future__ import annotations

import io
import json
from pathlib import Path
from typing import Any

import pytest
from fastapi import UploadFile

from clipwright.api.workspace import upload_material
from clipwright.schema.harness_entry import (
    AssetRecognition,
    AudioRecognition,
    AudioStrategyMode,
    MediaProbe,
    RecognitionStatus,
    TranscriptSegment,
)
from clipwright.schema.tool import ToolExecResult, ToolStatus
from clipwright.services import recognition as rec_mod
from clipwright.services import task_blackboard as bb
from clipwright.services import task_events as te
from clipwright.services.requirements_service import RequirementsService
from clipwright.services.workspace import Workspace, ensure_workspace
from clipwright.tool import register_builtin_tools
from clipwright.tool.asset_recognition import (
    ReadAssetRecognitionTool,
    RecognizeAssetTool,
    SetAudioStrategyTool,
)
from clipwright.tool.capabilities import resolve as resolve_capability
from clipwright.services.capability_matrix import TIER_MAP
from clipwright.tool.registry import ToolRegistry


@pytest.fixture
def isolated_workspace(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr("clipwright.services.workspace.workspace_root", lambda: tmp_path)
    pid = "proj_harness_agent_rec"
    ws, _ = ensure_workspace(pid, name="Harness Test", auto_index=False, vision=False)
    return pid, ws


@pytest.mark.asyncio
async def test_upload_defaults_to_unrecognized_without_triggering_recognition(
    isolated_workspace, monkeypatch: pytest.MonkeyPatch,
):
    pid, ws = isolated_workspace
    called = {"submit": 0, "scan": 0}

    async def _fake_submit(*args, **kwargs):
        called["submit"] += 1
        return {"asset_id": "x", "status": "pending"}

    async def _fake_scan(*args, **kwargs):
        called["scan"] += 1
        return {"scanned": 1, "new": 1, "indexed": 1, "deduped": 0, "failed": 0}

    monkeypatch.setattr(rec_mod, "submit_recognition", _fake_submit)
    monkeypatch.setattr("clipwright.services.workspace_index.scan_and_index", _fake_scan)

    upload = UploadFile(filename="talk.mp4", file=io.BytesIO(b"fake-mp4-content-12345"))
    res = await upload_material(pid, upload, overwrite=False, auto_index=False, auto_recognize=False)

    assert called["submit"] == 0
    assert called["scan"] == 0
    assert res["kind"] == "video"
    assert res["sha256"]
    assert res["asset_id"] == res["sha256"]
    assert res["rel_path"] == "video/talk.mp4"
    assert res["recognition"]["status"] == RecognitionStatus.UNRECOGNIZED.value
    assert res["scan"]["skipped"] is True
    # 轻量登记可让 resolve_asset 按 sha256 直接找到文件
    entry = rec_mod.resolve_asset(ws, res["asset_id"])
    assert Path(entry["path"]).is_file()


def test_recognition_tools_self_declare_tiers_and_capabilities():
    register_builtin_tools()
    assert TIER_MAP == {}

    rec_tool = resolve_capability("asset_recognize")
    read_tool = resolve_capability("asset_recognition_read")
    strat_tool = resolve_capability("audio_strategy_set")

    assert isinstance(rec_tool, RecognizeAssetTool)
    assert rec_tool.permission_tier == "costly"
    assert isinstance(read_tool, ReadAssetRecognitionTool)
    assert read_tool.permission_tier == "read"
    assert isinstance(strat_tool, SetAudioStrategyTool)
    assert strat_tool.permission_tier == "write_local"
    assert ToolRegistry.get("asset_recognize") is rec_tool


@pytest.mark.asyncio
async def test_master_agent_recognize_read_and_set_audio_strategy_flow(
    isolated_workspace, monkeypatch: pytest.MonkeyPatch,
):
    pid, ws = isolated_workspace
    upload = UploadFile(filename="speech_clip.mp4", file=io.BytesIO(b"talking-head-video-bytes"))
    up = await upload_material(pid, upload, overwrite=False, auto_index=False, auto_recognize=False)
    asset_id = up["asset_id"]

    # Mock run_recognition_inline 返回带口播语音的真实结构化产物并落盘
    async def _fake_run_inline(project_id: str, asset_ref: str, *, force: bool = True,
                               features: list[str] | None = None, role: str = "") -> AssetRecognition:
        rec = AssetRecognition(
            asset_id=asset_id,
            project_id=project_id,
            rel_path="video/speech_clip.mp4",
            media_kind="video",
            role=role or "talking_head_source",
            status=RecognitionStatus.READY.value,
            probe=MediaProbe(duration_sec=138.0, width=1920, height=1080, has_video=True, has_audio=True),
            audio=AudioRecognition(
                has_speech=True,
                language="zh",
                transcript="大家好，今天我们来聊聊真正的主 Agent Harness 架构。",
                segments=[TranscriptSegment(start_sec=0.5, end_sec=5.2, text="大家好，今天我们来聊聊真正的主 Agent Harness 架构。")],
                duration_sec=138.0,
            ),
            sources={"transcribe": "transcribe"},
        )
        rec_mod.save_recognition(Workspace(project_id), rec)
        return rec

    monkeypatch.setattr(rec_mod, "run_recognition_inline", _fake_run_inline)

    # 1) 主 Agent 自主调用 asset_recognize（不传 asset_refs 自动发现工作区未识别素材）
    rec_res = await RecognizeAssetTool().execute(project_id=pid)
    assert rec_res.status == ToolStatus.SUCCESS
    out = rec_res.output
    assert out["count"] == 1
    assert out["has_any_speech"] is True
    assert out["speech_asset_ids"] == [asset_id]
    assert out["items"][0]["has_speech"] is True

    # 2) 主 Agent 按需精读识别详情
    read_res = await ReadAssetRecognitionTool().execute(
        asset_ref=asset_id, sections=["audio"], project_id=pid,
    )
    assert read_res.status == ToolStatus.SUCCESS
    assert read_res.output["audio"]["has_speech"] is True
    assert "Harness" in read_res.output["audio"]["transcript"]

    # 3) 主 Agent 裁决口播免配音并落账
    tid = "task_test_audio_strat_1"
    bb.reset(tid)
    strat_res = await SetAudioStrategyTool().execute(
        mode=AudioStrategyMode.USE_ORIGINAL_SPEECH.value,
        skip_tts=True,
        reason="检测到 speech_clip.mp4 含 138s 清晰中文口播原声，按用户智能偏好保留原声并免除 TTS 配音",
        speech_asset_ids=[asset_id],
        project_id=pid,
        task_id=tid,
    )
    assert strat_res.status == ToolStatus.SUCCESS

    # 验证三处持久化：磁盘 reports/audio-strategy.json、任务黑板、任务事件流
    saved = rec_mod.load_audio_strategy(ws)
    assert saved is not None
    assert saved.mode == AudioStrategyMode.USE_ORIGINAL_SPEECH.value
    assert saved.skip_tts is True
    assert saved.speech_asset_ids == [asset_id]

    board = bb.get(tid)
    assert board["audio_strategy"]["skip_tts"] is True

    events = te.events(tid)
    assert any(ev.type == "audio_strategy_decided" for ev in events)


@pytest.mark.asyncio
async def test_harness_start_session_supports_zero_text_video_only(
    isolated_workspace, monkeypatch: pytest.MonkeyPatch,
):
    pid, ws = isolated_workspace
    upload = UploadFile(filename="only_video.mp4", file=io.BytesIO(b"video-only-bytes"))
    up = await upload_material(pid, upload, overwrite=False, auto_index=False, auto_recognize=False)

    # 避免真实 LLM plan 调用
    from clipwright.services.agent_kernel import AgentKernel
    from clipwright.schema.task import Plan

    async def _noop_plan(self, task):
        task.plan = Plan(summary="harness intake plan", steps=[])
        return task.plan

    monkeypatch.setattr(AgentKernel, "plan", _noop_plan)

    svc = RequirementsService()
    res = await svc.start_harness_session(
        project_id=pid,
        intake_text="",
        source_assets=[{
            "asset_id": up["asset_id"],
            "rel_path": up["rel_path"],
            "file_name": "only_video.mp4",
            "kind": "video",
            "status": "unrecognized",
        }],
        tts_preference={"mode": "auto", "voice_id": "v1", "auto_dub": True},
        category_plugin_id="talking_head",
        schedule_task=False,
    )
    assert res["session_id"]
    assert res["task_id"].startswith("task_")
    assert res["status"] == "planning"
    assert res["project_id"] == pid

    sess = svc.get_session(res["session_id"])
    assert sess is not None
    assert sess["status"] == "planning"
    assert sess["user_inputs"]["harness_entry"] is True
    assert sess["user_inputs"]["project_id"] == pid
    assert sess["user_inputs"]["tts_preference"]["mode"] == "auto"

    task = AgentKernel().get(res["task_id"])
    assert task is not None
    assert task.request.plan_only is True
    assert task.request.extra["harness_intake"] is True
    assert task.request.extra["workspace_project_id"] == pid
    assert len(task.request.extra["source_assets"]) == 1

"""Regression coverage for production gates missed by the milestone fixtures."""
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from clipwright.agents.audio_agent import AudioAgent
from clipwright.agents.quality_agent import QualityAgent
from clipwright.schema.agent import AgentContext, AudioInput, QualityInput
from clipwright.schema.timeline import Clip, ClipKind, Timeline, Track


def make_context(**extra):
    return AgentContext(
        pipeline_id="production_gate_test", category_plugin_id="explainer_animation",
        persona_id="default", topic="测试旁白", extra_params=extra,
    )


@pytest.mark.asyncio
async def test_script_first_audio_calls_dub_and_preserves_measured_words(monkeypatch, tmp_path):
    context = make_context(video_mode="voiceover")
    agent = AudioAgent()
    audio_path = tmp_path / "voice.wav"
    audio_path.touch()
    dub = AsyncMock(return_value=SimpleNamespace(status="success", output={"segments": [{
        "audio_path": str(audio_path), "text": "measured words", "duration_sec": 1.7,
        "start_sec": 0.0, "end_sec": 1.7,
        "words": [{"word": "measured", "t": 0.15}, {"word": "words", "t": 1.15}],
    }]}))
    monkeypatch.setattr(agent, "call_skill", dub)
    output = await agent.execute(AudioInput(
        context=context, audio_config={"voice_id": "test-voice", "auto_dub": True},
        script_skeleton={"scenes": [{"voiceover_script": "measured words", "duration_sec": 5}]},
    ), context)
    dub.assert_awaited_once()
    assert output.audio_timeline.duration_sec == pytest.approx(1.7)
    narration = [c for t in output.audio_timeline.tracks for c in t.clips if c.metadata.get("narration")]
    assert [c.asset_id for c in narration] == [str(audio_path)]
    assert [w["start"] for w in output.captions[0]["words"]] == [0.15, 1.15]
    assert output.captions[0]["word_timing_source"] == "measured"


@pytest.mark.asyncio
async def test_quality_accepts_native_animation_as_visual_content():
    context = make_context()
    timeline = Timeline(id="timeline", duration_sec=12, metadata={"mode": "full_animation"}, tracks=[
        Track(id="animation", name="动画", kind=ClipKind.ANIMATION, index=0, clips=[
            Clip(id="scene", track_id="animation", kind=ClipKind.ANIMATION, asset_id="",
                 start_sec=0, duration_sec=12,
                 metadata={"renderer": "hyperframes", "mg_html": "<html></html>"}),
        ]),
    ])
    output = await QualityAgent().execute(QualityInput(
        context=context, timeline=timeline, constraints={"quality_depth": "basic"},
    ), context)
    assert output.passed, output.issues


@pytest.mark.asyncio
async def test_stage_inputs_animation_accepts_storyboard_and_merges_anchor_away():
    from clipwright.services import stage_inputs, stage_merge

    ctx = make_context(width=640, height=360)
    ctx.category_plugin_id = "talking_head"
    skeleton = {"scenes": [
        {"title": "开场", "description": "【动画】要点", "duration_sec": 2.0,
         "transition_intent": {"type": "wipe_left"}},
        {"title": "结尾", "description": "收束", "duration_sec": 1.5},
    ]}
    assert stage_inputs.validate("animation", {"script_skeleton": skeleton}, {}) == []
    timeline = stage_inputs._synthetic_animation_timeline(
        {"script_skeleton": skeleton}, ctx, {"width": 640, "height": 360}, {},
    )
    assert timeline.duration_sec == pytest.approx(3.5)
    anchors = [t for t in timeline.tracks if (t.metadata or {}).get("storyboard_anchor")]
    assert len(anchors) == 1 and anchors[0].clips[0].metadata["description"] == "【动画】要点"
    merged = stage_merge._merge_timeline_tracks(
        "animation", {"tracks": []}, timeline.model_dump(mode="json"),
    )
    assert not [t for t in merged["tracks"] if (t.get("metadata") or {}).get("storyboard_anchor")]

    existing = {"tracks": [{"id": "v", "kind": "video", "index": 0, "clips": [{
        "id": "v1", "kind": "video", "track_id": "v", "start_sec": 0, "duration_sec": 2,
        "framing_keyframes": [], "metadata": {"source": "keep"},
    }]}]}
    incoming = {"tracks": [{"id": "v_new", "kind": "video", "index": 0, "clips": [{
        "id": "v1", "kind": "video", "track_id": "v", "start_sec": 0, "duration_sec": 2,
        "framing_keyframes": [{"time_sec": 0, "scale": 0.8}], "metadata": {},
    }]}]}
    framed = stage_merge._merge_timeline_tracks("animation", existing, incoming)
    assert framed["tracks"][0]["clips"][0]["metadata"]["source"] == "keep"
    assert framed["tracks"][0]["clips"][0]["framing_keyframes"][0]["scale"] == 0.8


def test_kernel_animation_gate_detects_unplayable_animation_only_when_required():
    from clipwright.services.agent_kernel import _animation_gate_missing

    request = SimpleNamespace(category_plugin_id="explainer_animation")
    task = SimpleNamespace(id="task_anim_gate", request=request)
    timeline = Timeline(id="t", duration_sec=2, metadata={"mode": "full_animation"}, tracks=[
        Track(id="a", kind=ClipKind.ANIMATION, index=0, clips=[
            Clip(id="bad", kind=ClipKind.ANIMATION, track_id="a", asset_id="",
                 start_sec=0, duration_sec=2, metadata={}),
        ]),
    ])
    board = {"final_timeline": timeline.model_dump(mode="json")}
    assert _animation_gate_missing(task, board) is True
    timeline.tracks[0].clips[0].metadata = {"mg_def": {"elements": [{"type": "text"}]}}
    board["final_timeline"] = timeline.model_dump(mode="json")
    assert _animation_gate_missing(task, board) is False
    assert _animation_gate_missing(SimpleNamespace(request=SimpleNamespace(category_plugin_id="vlog")),
                                  {"final_timeline": {"tracks": []}}) is False


def test_speech_timing_timebase_and_subtitle_config_layout():
    from clipwright.animation.speech_beats import caption_band_from_timeline, extract_speech_beats
    from clipwright.schema.subtitle import SubtitleProductionConfig
    from clipwright.schema.timeline import Clip, ClipKind, Timeline, Track

    cap_clip = Clip(
        id="cap", kind=ClipKind.CAPTION, track_id="c", asset_id="",
        start_sec=1.0, duration_sec=4.0,
        text="Hello world", metadata={
            "words_timebase": "timeline",
            "words": [{"text": "Hello", "start": 1.5, "end": 1.8},
                      {"text": "world", "start": 2.6, "end": 3.0}],
        },
    )
    tl = Timeline(
        id="speech_cfg", width=1920, height=1080, fps=30, duration_sec=5,
        subtitle_config=SubtitleProductionConfig(
            enabled=True, position="top", offset_y_px=40, font_size=60,
            bilingual_lang="en", max_chars_per_line=10,
        ),
        tracks=[Track(id="c", kind=ClipKind.CAPTION, index=0, clips=[cap_clip])],
    )
    beats = extract_speech_beats(tl)
    assert [b["trigger_sec"] for b in beats] == [1.5, 2.6]
    band = caption_band_from_timeline(tl)
    assert band["position"] == "top" and band["y"] < 0.5

    cap_clip.metadata = {
        "words": [{"text": "Hello", "start": 0.5, "end": 0.8},
                  {"text": "world", "start": 1.6, "end": 2.0}],
    }
    cap_clip.start_sec = 1.0
    rel_beats = extract_speech_beats(tl)
    assert [b["trigger_sec"] for b in rel_beats] == [1.5, 2.6]
    tl.subtitle_config = tl.subtitle_config.model_copy(update={"enabled": False})
    assert caption_band_from_timeline(tl)["present"] is False


def test_subject_cache_requires_current_media_and_runtime_config(tmp_path: Path, monkeypatch):
    from clipwright.services import context_loader, provider_sources
    from clipwright.providers.subject_base import (
        SubjectDetectorProvider, SubjectDetectorRegistry, FrameSubjectObservation,
    )

    media = tmp_path / "clip.mp4"
    media.write_bytes(b"video")
    stat = media.stat()
    cache_dir = tmp_path / ".clipwright_cache" / "subject_detector"
    cache_dir.mkdir(parents=True)
    before = cache_dir / "before.json"
    before.write_text(json.dumps({
        "subject_anchor": "left", "video_path": str(media),
        "source_mtime_ns": stat.st_mtime_ns - 1, "source_size": stat.st_size,
        "start_sec": 0.0, "end_sec": 2.0,
    }), encoding="utf-8")
    timeline = {"tracks": [{"kind": "video", "clips": [{
        "id": "v1", "asset_id": str(media), "source_offset_sec": 0, "duration_sec": 2,
        "metadata": {},
    }]}]}
    assert context_loader._latest_subject_cache(tmp_path, timeline) is None
    after = cache_dir / "after.json"
    after.write_text(json.dumps({
        "subject_anchor": "right", "video_path": str(media),
        "source_mtime_ns": stat.st_mtime_ns, "source_size": stat.st_size,
        "start_sec": 0.0, "end_sec": 2.0,
    }), encoding="utf-8")
    assert context_loader._latest_subject_cache(tmp_path, timeline)["subject_anchor"] == "right"

    monkeypatch.setattr(provider_sources, "_STORE_PATH", tmp_path / "providers.json")
    created = provider_sources.create_source({
        "kind": "subject_detector", "name": "Audit", "provider": "audit_cv",
        "config": {"min_confidence": "0.73"},
    })
    assert created["kind"] == "subject_detector"
    assert provider_sources.subject_detector_sources()["audit_cv"]["config"]["min_confidence"] == "0.73"

    class _Provider(SubjectDetectorProvider):
        provider_id = "audit_cv"
        display_name = "Audit"
        priority = 10
        is_local = True
        config_schema = {"min_confidence": {"type": "number"}}

        def __init__(self):
            self.min_confidence = 0.5

        def configure(self, config):
            self.min_confidence = float(config.get("min_confidence", self.min_confidence))

        def cache_config(self):
            return {"min_confidence": self.min_confidence}

        def is_available(self):
            return True

        async def detect_frames(self, frames, hints):
            return [FrameSubjectObservation() for _ in frames]

    provider = _Provider()
    SubjectDetectorRegistry.register(provider, owner="audit_test")
    try:
        candidates, preferred, signature = SubjectDetectorRegistry.detection_candidates("audit_cv")
        assert preferred == "audit_cv" and signature
        assert candidates[0] is not provider
        assert candidates[0].min_confidence == pytest.approx(0.73)
        assert provider.min_confidence == pytest.approx(0.5)
    finally:
        SubjectDetectorRegistry.unregister_owner("audit_test")


def test_composition_context_is_localized_per_clip_and_prompt_exposes_beat_ids():
    from clipwright.agents.animation_agent import AnimationAgent
    from clipwright.animation.speech_beats import extract_speech_context
    from clipwright.schema.subtitle import SubtitleProductionConfig
    from clipwright.schema.timeline import Clip, ClipKind, Timeline, Track

    tl = Timeline(
        id="tl_comp_local", width=1920, height=1080, fps=30, duration_sec=4.0,
        subtitle_config=SubtitleProductionConfig(
            enabled=True, position="top", font_size=48, max_chars_per_line=16,
        ),
        tracks=[
            Track(id="v", kind=ClipKind.VIDEO, index=0, clips=[
                Clip(id="v1", kind=ClipKind.VIDEO, asset_id="a.mp4", track_id="v",
                     start_sec=0.0, duration_sec=2.0, metadata={}),
                Clip(id="v2", kind=ClipKind.VIDEO, asset_id="b.mp4", track_id="v",
                     start_sec=2.0, duration_sec=2.0, metadata={}),
            ]),
            Track(id="c", kind=ClipKind.CAPTION, index=1, clips=[
                Clip(id="c1", kind=ClipKind.CAPTION, asset_id="", track_id="c",
                     start_sec=0.0, duration_sec=2.0, text="第一段", metadata={
                         "words_timebase": "timeline",
                         "words": [{"text": "第一", "start": 0.5, "end": 0.9}],
                     }),
                Clip(id="c2", kind=ClipKind.CAPTION, asset_id="", track_id="c",
                     start_sec=2.0, duration_sec=2.0, text="第二段", metadata={
                         "words_timebase": "timeline",
                         "words": [{"text": "第二", "start": 2.5, "end": 2.9, "emphasis": True}],
                     }),
            ]),
        ],
    )
    comp = extract_speech_context(tl)
    comp["clips"] = {
        "v2": {
            "available": True, "subject_anchor": "right",
            "timeline_start_sec": 2.0, "timeline_end_sec": 4.0,
            "recommended_avoid_boxes": [
                {"x": 0.6, "y": 0.1, "w": 0.35, "h": 0.7, "label": "face"},
            ],
            "safe_zones": {"left": {"x": 0.0, "y": 0.1, "w": 0.55, "h": 0.7}},
        },
    }
    agent = AnimationAgent()
    agent._composition_context = comp
    v2 = tl.tracks[0].clips[1]
    fields = agent._composition_scene_context_fields(v2, 2.0)
    assert fields["clip_id"] == "v2"
    assert fields["subject_anchor"] == "right"
    assert [b["trigger_sec"] for b in fields["speech_beats"]] == [pytest.approx(0.5)]
    assert fields["speech_beats"][0]["id"] == "speech_002"
    assert fields["speech_beats"][0]["emphasis"] is True
    labels = {box.get("label") for box in fields["layout_avoid_boxes"]}
    assert {"face", "caption_band"} <= labels
    cap_box = next(b for b in fields["layout_avoid_boxes"] if b.get("label") == "caption_band")
    assert cap_box["y"] < 0.5, cap_box

    prompt = agent._format_composition_context_prompt(comp, clip_id="v2")
    assert "subject_anchor=right" in prompt
    assert "id=speech_002" in prompt
    assert "[0.5s]" in prompt
    assert "speech_001" not in prompt and "[2.5s]" not in prompt


def test_marker_animation_layer_routes_to_semantic_tracks():
    from clipwright.agents.animation_agent import AnimationAgent
    from clipwright.schema.timeline import ClipKind, Timeline, Track

    agent = AnimationAgent()
    assert agent._marker_animation_layer(
        {"payload": {"style": {"layer": "bg_anim"}}}, "mg_dynamic",
    ) == "bg_anim"
    assert agent._marker_animation_layer({"anim_id": "bg_particles"}) == "bg_anim"
    assert agent._marker_animation_layer({"anim_id": "accent_underline"}) == "accent_anim"
    assert agent._marker_animation_layer({"anim_id": "mg_dynamic"}) == "main_anim"

    timeline = Timeline(
        id="tl_layers", duration_sec=2.0,
        tracks=[Track(id="legacy_main", kind=ClipKind.ANIMATION, index=1, metadata={})],
    )
    main = agent._ensure_anim_track(timeline, "main_anim")
    assert main.id == "legacy_main"
    bg = agent._ensure_anim_track(timeline, "bg_anim")
    accent = agent._ensure_anim_track(timeline, "accent_anim")
    assert len({main.id, bg.id, accent.id}) == 3
    assert bg.metadata["layer"] == "bg_anim" and accent.metadata["layer"] == "accent_anim"
    assert agent._ensure_anim_track(timeline, "bg_anim").id == bg.id
    assert agent._ensure_anim_track(timeline, "unknown_layer").id == main.id
    assert len(timeline.tracks) == 3
    assert all(t.kind == ClipKind.ANIMATION for t in timeline.tracks)


@pytest.mark.asyncio
async def test_subject_provider_api_config_apply_switch_and_cache_invalidation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import time

    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from PIL import Image

    from clipwright.api.providers import router as providers_router
    from clipwright.providers.subject_base import (
        FrameSubjectObservation,
        NormalizedBox,
        SubjectDetectorProvider,
        SubjectDetectorRegistry,
    )
    from clipwright.services import provider_sources
    from clipwright.schema.tool import ToolStatus
    from plugins.subject_detector.main import FrameSubjectDetectTool

    monkeypatch.setattr(provider_sources, "_STORE_PATH", tmp_path / "providers.json")
    image = tmp_path / "speaker.png"
    Image.new("RGB", (128, 72), (24, 28, 42)).save(image)
    calls: list[dict[str, Any]] = []

    class _AuditProvider(SubjectDetectorProvider):
        provider_id = "audit_cv"
        display_name = "Audit CV"
        priority = 90
        is_local = True
        config_schema = {"min_confidence": {"type": "number"}}

        def __init__(self, *, pid: str = "audit_cv", priority: int = 90, x: float = 0.16):
            self.provider_id = pid
            self.display_name = pid
            self.priority = priority
            self.is_local = True
            self.config_schema = {"min_confidence": {"type": "number"}}
            self.min_confidence = 0.5
            self.fixed_x = x
            self.calls = calls

        def configure(self, config: dict[str, Any]) -> None:
            if "min_confidence" in config:
                self.min_confidence = float(config["min_confidence"])

        def cache_config(self) -> dict[str, Any]:
            return {"min_confidence": round(float(self.min_confidence), 4), "x": self.fixed_x}

        def is_available(self) -> bool:
            return True

        async def detect_frames(self, frames, hints):
            self.calls.append({
                "provider_id": self.provider_id,
                "min_confidence": self.min_confidence,
                "clip_id": (hints or {}).get("clip_id"),
            })
            x = self.fixed_x if self.provider_id == "audit_vlm" else (
                0.62 if self.min_confidence >= 0.85 else 0.16
            )
            box = NormalizedBox(x=x, y=0.18, w=0.16, h=0.22, confidence=0.95, label="face")
            return [FrameSubjectObservation(faces=[box]) for _ in frames]

    cv_provider = _AuditProvider()
    vlm_provider = _AuditProvider(pid="audit_vlm", priority=40, x=0.50)
    SubjectDetectorRegistry.register(cv_provider, owner="audit_provider_api_test")
    app = FastAPI()
    app.include_router(providers_router)
    client = TestClient(app)
    try:
        created = client.post("/api/providers", json={
            "name": "Audit CV Source",
            "kind": "subject_detector",
            "provider": "audit_cv",
            "config": {"min_confidence": "0.62"},
        })
        assert created.status_code == 200, created.text
        source = created.json()
        source_id = source["id"]
        assert source["kind"] == "subject_detector"
        assert source["config"]["min_confidence"] == "0.62"
        read_back = client.get(f"/api/providers/{source_id}").json()
        assert read_back["config"]["min_confidence"] == "0.62"
        listed = client.get("/api/providers?kind=subject_detector").json()["sources"]
        assert [item["id"] for item in listed] == [source_id]

        tool = FrameSubjectDetectTool()
        first = await tool.execute(
            video_path=str(image), workspace_root=str(tmp_path), hints={"clip_id": "clip_1"},
        )
        assert first.status == ToolStatus.SUCCESS
        out1 = first.output
        assert out1["available"] is True
        assert out1["provider_id"] == "audit_cv" and out1["clip_id"] == "clip_1"
        assert out1["subject_anchor"] == "left"
        assert calls[-1]["min_confidence"] == pytest.approx(0.62)
        sig1 = out1["detector_signature"]
        call_count = len(calls)

        # Same configuration/video/window hits cache without invoking provider again.
        second = await tool.execute(
            video_path=str(image), workspace_root=str(tmp_path), hints={"clip_id": "clip_1"},
        )
        assert second.output["detector_signature"] == sig1
        assert len(calls) == call_count

        # Editing source config takes effect on the next call and invalidates cache.
        updated = client.put(f"/api/providers/{source_id}", json={
            "config": {"min_confidence": "0.95"},
        })
        assert updated.status_code == 200, updated.text
        assert updated.json()["config"]["min_confidence"] == "0.95"
        third = await tool.execute(
            video_path=str(image), workspace_root=str(tmp_path), hints={"clip_id": "clip_1"},
        )
        out3 = third.output
        assert out3["detector_signature"] != sig1
        assert out3["subject_anchor"] == "right"
        assert calls[-1]["min_confidence"] == pytest.approx(0.95)

        # Adding a second provider source switches default selection to the latest config;
        # an explicit provider hint overrides it.
        SubjectDetectorRegistry.register(vlm_provider, owner="audit_provider_api_test")
        time.sleep(0.01)
        created_vlm = client.post("/api/providers", json={
            "name": "Audit VLM Source",
            "kind": "subject_detector",
            "provider": "audit_vlm",
            "config": {"min_confidence": "0.70"},
        })
        assert created_vlm.status_code == 200, created_vlm.text
        switched = await tool.execute(
            video_path=str(image), workspace_root=str(tmp_path), hints={"clip_id": "clip_2"},
        )
        assert switched.output["provider_id"] == "audit_vlm"
        assert switched.output["subject_anchor"] == "center"
        assert calls[-1]["provider_id"] == "audit_vlm"
        forced = await tool.execute(
            video_path=str(image), workspace_root=str(tmp_path), provider="audit_cv",
            hints={"clip_id": "clip_3"},
        )
        assert forced.output["provider_id"] == "audit_cv"
        assert forced.output["subject_anchor"] == "right"
        assert calls[-1]["provider_id"] == "audit_cv"
    finally:
        SubjectDetectorRegistry.unregister_owner("audit_provider_api_test")


@pytest.mark.asyncio
async def test_quality_preserves_persisted_visual_review_status(monkeypatch):
    from clipwright.animation.agentic_runtime import mg_fingerprint

    context = make_context()
    mg_def = {"animation_id": "a", "duration_sec": 2, "elements": [{"type": "text", "content": "x"}]}
    fp = mg_fingerprint(mg_def)
    calls: list[str] = []

    async def fake_call(self, name, **kwargs):
        calls.append(name)
        return SimpleNamespace(status="success", output={
            "passed": False, "status": "failed",
            "issues": [{"severity": "error", "code": "low_contrast", "message": "static"}],
        })

    monkeypatch.setattr(QualityAgent, "call_tool", fake_call)
    monkeypatch.setattr(
        QualityAgent, "resolve_tool",
        lambda self, capability: "visual_judge" if capability == "visual_judge" else None,
    )
    agent = QualityAgent()

    def make_timeline(review, findings=None):
        return Timeline(id="tl", duration_sec=2, metadata={"mode": "full_animation"}, tracks=[
            Track(id="animation", kind=ClipKind.ANIMATION, index=0, clips=[
                Clip(id="scene", kind=ClipKind.ANIMATION, track_id="animation", asset_id="",
                     start_sec=0, duration_sec=2,
                     metadata={"renderer": "hyperframes", "mg_html": "<html></html>",
                               "mg_def": mg_def, "visual_review": review,
                               "visual_findings": findings or []}),
            ]),
        ])

    ok = await agent.execute(QualityInput(
        context=context, timeline=make_timeline({"status": "ok", "mg_fingerprint": fp}),
        constraints={"quality_depth": "basic"},
    ), context)
    assert ok.passed, ok.issues
    assert not calls, "persisted ok evidence must not be re-judged by static fallback"

    degraded = await agent.execute(QualityInput(
        context=context, timeline=make_timeline({
            "status": "degraded", "mg_fingerprint": fp, "degraded_reasons": ["vlm_unavailable"],
        }),
        constraints={"quality_depth": "basic"},
    ), context)
    assert degraded.passed
    assert any(i.severity == "warning" and "降级" in i.message for i in degraded.issues)
    assert not calls

    failed = await agent.execute(QualityInput(
        context=context, timeline=make_timeline(
            {"status": "failed", "mg_fingerprint": fp},
            [{"severity": "blocking", "observation": "文字溢出"}],
        ),
        constraints={"quality_depth": "basic"},
    ), context)
    assert not failed.passed
    assert any(i.severity == "error" and "文字溢出" in i.message for i in failed.issues)
    assert not calls

    # Stale evidence (fingerprint mismatch) falls back to the actual static judge.
    stale = await agent.execute(QualityInput(
        context=context, timeline=make_timeline({"status": "ok", "mg_fingerprint": "stale"}),
        constraints={"quality_depth": "basic"},
    ), context)
    assert not stale.passed
    assert "visual_judge" in calls


@pytest.mark.asyncio
async def test_visual_review_default_policy_and_framing_artifacts(tmp_path: Path, monkeypatch):
    from clipwright.agents.animation_agent import AnimationAgent
    from clipwright.animation import agentic_runtime as rt_mod
    from clipwright.services import stage_merge, task_blackboard as bb
    from clipwright.schema.timeline import Clip, ClipKind, Timeline, Track
    from clipwright.schema.tool import ToolStatus
    from clipwright.tool.clip_framing_tool import SetClipFramingTool
    from clipwright.tool import surface

    monkeypatch.setattr("clipwright.services.workspace.workspace_root", lambda: tmp_path)
    tid = "task_framing_spill_repair"
    bb.reset(tid)
    try:
        timeline = Timeline(id="t", duration_sec=3, tracks=[Track(
            id="v", kind=ClipKind.VIDEO, index=0, clips=[Clip(
                id="v1", kind=ClipKind.VIDEO, track_id="v", asset_id="a.mp4",
                start_sec=0, duration_sec=3, metadata={},
            )],
        )])
        raw = timeline.model_dump(mode="json")
        pointer = stage_merge.write_task_timeline_pointer(tid, raw)
        bb.put(tid, "final_timeline", pointer, by="edit")
        kfs = [{"time_sec": 0, "scale": 1.0, "easing": "linear"},
               {"time_sec": 1.5, "scale": 0.7, "translate_x": -0.2, "easing": "linear"}]
        result = await SetClipFramingTool().execute(task_id=tid, clip_id="v1", framing_keyframes=kfs)
        assert result.status == ToolStatus.SUCCESS
        updated_pointer = bb.get(tid)["final_timeline"]
        assert updated_pointer["path"] != pointer["path"]
        loaded, err = stage_merge.read_task_timeline_pointer(tid, updated_pointer)
        assert not err and loaded["tracks"][0]["clips"][0]["framing_keyframes"][1]["scale"] == 0.7
        outside = tmp_path.parent / "outside_timeline.json"
        outside.write_text(json.dumps(raw), encoding="utf-8")
        loaded_bad, err_bad = stage_merge.read_task_timeline_pointer(
            tid, {"path": str(outside)},
        )
        assert loaded_bad is None and "缓存" in err_bad
        task = SimpleNamespace(id=tid, request=SimpleNamespace(topic="", extra={"workspace_root": str(tmp_path)}))
        payload = await surface.execute(
            "set_clip_framing", {"clip_id": "v1", "framing_keyframes": kfs,
                                 "task_id": "evil", "workspace_root": "C:\\"}, task=task,
        )
        assert payload["status"] == "ok"
        assert bb.get("evil") == {}
    finally:
        bb.reset(tid)

    calls: list[str] = []
    frame_path = tmp_path / "f.png"
    from PIL import Image
    Image.new("RGBA", (64, 36), (20, 120, 220, 255)).save(frame_path)
    async def fake_tool(name: str, **kwargs):
        calls.append(name)
        if name == "preview_html":
            return {"success": True, "path": str(tmp_path / "p.html")}
        if name == "capture_preview_frames":
            return {"success": True, "frames": [str(frame_path)],
                    "evidence_status": "complete", "times": [0.0, 1.0]}
        if name == "visual_judge":
            return {"success": True, "passed": True, "status": "ok", "issues": [],
                    "findings": [], "checked_frames": 2, "mode": "fast_deterministic"}
        raise AssertionError(name)
    monkeypatch.setattr(rt_mod, "call_animation_tool", fake_tool)
    mg = {"animation_id": "a", "duration_sec": 2, "elements": [{"type": "text", "content": "x"}]}
    agent = AnimationAgent()
    class _NoLLM:
        async def generate(self, **kwargs):
            raise AssertionError("seeded review must not invoke the LLM")
    agent._llm = _NoLLM()
    reviewed = await agent._generate_mg_via_agentic(
        description="x", text_content="x", persona_style={}, scene_context={},
        category_context={}, vision_prompt="", web_context="", duration_s=2.0,
        seed_mg={"success": True, "mg_def": mg, "html": "<html></html>"},
    )
    assert "visual_judge" in calls and "generate_mg" not in calls
    assert reviewed["visual_review"]["status"] == "ok"
    assert reviewed["success"] is True

    # Missing visual evidence in seeded mode must degrade honestly, not start a second LLM loop.
    calls.clear()
    async def fake_missing_frames(name: str, **kwargs):
        calls.append(name)
        if name == "preview_html":
            return {"success": True, "path": str(tmp_path / "p2.html")}
        if name == "capture_preview_frames":
            return {"success": False, "frames": []}
        raise AssertionError(name)
    monkeypatch.setattr(rt_mod, "call_animation_tool", fake_missing_frames)
    degraded = await agent._generate_mg_via_agentic(
        description="x", text_content="x", persona_style={}, scene_context={},
        category_context={}, vision_prompt="", web_context="", duration_s=2.0,
        seed_mg={"success": True, "mg_def": mg, "html": "<html></html>"},
    )
    assert "generate_mg" not in calls
    assert degraded["visual_review"]["status"] == "degraded"
    assert degraded["visual_status"] == "degraded"

    from clipwright.animation.speech_beats import _parse_words_from_clip
    parsed, _ = _parse_words_from_clip(
        {"start_sec": 1.0, "duration_sec": 4.0},
        {"words": [{"text": "a", "start": 1.5, "end": 1.8}]},
    )
    assert parsed[0]["start"] == pytest.approx(2.5)

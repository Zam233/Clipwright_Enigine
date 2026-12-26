"""Regression coverage for production gates missed by the milestone fixtures."""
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

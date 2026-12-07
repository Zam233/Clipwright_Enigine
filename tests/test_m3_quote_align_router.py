"""M3 后端与插件单测：执行前报价 / 规划书局部修订 / 字幕纠错对轴 / 多图归幕路由 / STTResult 兼容。"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from typing import Any

from fastapi import FastAPI
from fastapi.testclient import TestClient


def test_estimate_plan_quote_plugin_prices_and_unknowns():
    from clipwright.services.cost_estimator import estimate_plan_quote

    plan = {
        "scene_count": 3,
        "total_duration_sec": 120.0,
        "scenes": [
            {"scene_id": "A01", "shot_count": 4, "duration_sec": 40.0, "needs_animation": True},
            {"scene_id": "A02", "shot_count": 5, "duration_sec": 45.0},
            {"scene_id": "A03", "shot_count": 3, "duration_sec": 35.0},
        ],
    }

    # 无插件声明单价时，全部进入 unknown_cost_items，绝不伪造单价
    q_unknown = estimate_plan_quote(plan, plugin_unit_prices={})
    assert q_unknown.scene_count == 3
    assert q_unknown.shot_count == 12
    assert q_unknown.estimated_cost_usd_min == 0.0
    assert set(q_unknown.unknown_cost_items) == {
        "scene_plan_llm",
        "scene_produce_llm",
        "visual_judge",
        "animation_codegen",
    }

    # 部分插件声明单价时，按单价估算且其余仍标记 unknown
    q_partial = estimate_plan_quote(
        plan,
        plugin_unit_prices={
            "scene_plan_llm": 0.05,
            "visual_judge": 0.01,
        },
    )
    assert q_partial.estimated_cost_usd_min > 0
    assert q_partial.estimated_cost_usd_max > q_partial.estimated_cost_usd_min
    assert "scene_plan_llm" not in q_partial.unknown_cost_items
    assert "visual_judge" not in q_partial.unknown_cost_items
    assert "scene_produce_llm" in q_partial.unknown_cost_items


def test_requirements_plan_quote_and_patch_endpoints():
    from clipwright.api import requirements as req_api
    from clipwright.services import requirements_service as req_svc

    app = FastAPI()
    app.include_router(req_api.router)
    client = TestClient(app)

    sid = "sess_m3_plan_test"
    req_svc._memory_sessions[sid] = {
        "session_id": sid,
        "status": "plan_ready",
        "messages": [],
        "creative_brief": {"topic": "测试专题"},
        "production_plan": {
            "scene_count": 2,
            "total_duration_sec": 60.0,
            "music_suggestion": "轻快电音",
            "transition_style": "cut",
            "scenes": [
                {"scene_id": "A01", "title": "开场", "duration_sec": 30.0, "shot_count": 3},
                {"scene_id": "A02", "title": "高潮", "duration_sec": 30.0, "shot_count": 4},
            ],
        },
        "user_inputs": {"topic": "测试专题"},
    }
    try:
        r_quote = client.get(f"/api/requirements/{sid}/plan/quote")
        assert r_quote.status_code == 200
        q = r_quote.json()["quote"]
        assert q["scene_count"] == 2
        assert q["shot_count"] == 7

        r_patch = client.patch(
            f"/api/requirements/{sid}/plan",
            json={
                "transition_style": "crossfade",
                "music_suggestion": "电影感弦乐",
                "visual_direction": {
                    "animation_style": "kinetic_typo",
                    "motion_intensity": "high",
                    "transition_preference": "crossfade",
                    "color_palette": {"primary": "#E11D48", "accent": "#F59E0B"},
                    "typography": {"heading_font": "Source Han Sans SC"},
                },
                "scene_patches": [
                    {"scene_id": "A02", "title": "核心反转"},
                ],
            },
        )
        assert r_patch.status_code == 200
        body = r_patch.json()
        plan = body["production_plan"]
        assert plan["transition_style"] == "crossfade"
        assert plan["music_suggestion"] == "电影感弦乐"
        assert plan["visual_direction"]["animation_style"] == "kinetic_typo"
        assert plan["scenes"][1]["title"] == "核心反转"
        assert body["quote"]["scene_count"] == 2
    finally:
        req_svc._memory_sessions.pop(sid, None)


def test_subtitle_align_plugin_proofread_and_word_align():
    from plugins.subtitle_align.main import SubtitleAlignPlugin

    plugin = SubtitleAlignPlugin()
    contribs = plugin.contributions()
    assert len(contribs) == 2

    proofread_tool = contribs[0].object
    align_tool = contribs[1].object

    res_p = asyncio.run(
        proofread_tool.execute(
            segments=[
                {"index": 1, "start": 0.0, "end": 2.5, "text": "冰红茶真好用"},
                {"index": 2, "start": 2.6, "end": 5.0, "text": "欢迎关注频道"},
            ],
            reference_script="冰红茶真好喝\n欢迎关注频道",
        )
    )
    assert res_p.status == "success"
    assert res_p.output["segments"][0]["text"] == "冰红茶真好喝"
    assert res_p.output["corrected_count"] >= 1

    res_a = asyncio.run(
        align_tool.execute(
            segments=[
                {
                    "start": 0.5,
                    "end": 2.0,
                    "text": "冰红茶真好喝",
                    "words": [
                        {"word": "冰红茶", "start": 0.12, "end": 0.72, "prob": 0.95},
                        {"word": "真好喝", "start": 0.74, "end": 1.62, "prob": 0.93},
                    ],
                },
                {
                    "start": 1.5,
                    "end": 4.0,
                    "text": "欢迎关注",
                    "words": [
                        {"word": "欢迎", "start": 2.05, "end": 2.55, "prob": 0.96},
                        {"word": "关注", "start": 2.58, "end": 3.12, "prob": 0.94},
                    ],
                },
            ],
            max_scene_drift_sec=0.15,
        )
    )
    assert res_a.status == "success"
    aligned = res_a.output["segments"]
    assert res_a.output["used_word_timestamps"] is True
    assert res_a.output["monotonic_ok"] is True
    assert abs(aligned[0]["start"] - 0.12) <= 0.15
    assert abs(aligned[0]["end"] - 1.62) <= 0.15
    assert aligned[1]["start"] >= aligned[0]["end"]
    assert abs(aligned[1]["end"] - 3.12) <= 0.15


def test_media_router_plugin_assigns_and_reports_unassigned():
    from plugins.media_router.main import MediaRouterPlugin

    plugin = MediaRouterPlugin()
    contribs = plugin.contributions()
    assert len(contribs) == 1
    tool = contribs[0].object

    res = asyncio.run(
        tool.execute(
            material_paths=[
                "materials/images/kobe_tea.png",
                "materials/images/unrelated_xyz.png",
            ],
            descriptions={
                "materials/images/kobe_tea.png": "科比穿冰红茶战衣",
                "materials/images/unrelated_xyz.png": "mountains sunset",
            },
            scenes=[
                {"scene_id": "A04", "title": "牢大冰红茶", "narration": "科比 冰红茶 爆火"},
                {"scene_id": "A06", "title": "黄仁勋魔爪", "narration": "老黄 魔爪 英伟达"},
            ],
            max_per_scene=4,
        )
    )
    assert res.status == "success"
    data = res.output
    assert data["assigned_count"] == 1
    assert data["affected_scene_ids"] == ["A04"]
    assert len(data["unassigned"]) == 1
    assert data["unassigned"][0]["path"] == "materials/images/unrelated_xyz.png"
    assert data["unassigned"][0]["reason"]


def test_whisper_transcribe_tool_handles_stt_result_object(monkeypatch, tmp_path):
    from clipwright.tool.transcribe import WhisperTranscribeTool

    audio_file = tmp_path / "demo.wav"
    audio_file.write_bytes(b"RIFF....WAVE")

    @dataclass
    class FakeSTTResult:
        text: str = "hello world"
        language: str = "en"
        duration_sec: float = 1.5
        segments: list[dict[str, Any]] = field(
            default_factory=lambda: [
                {
                    "start": 0.0,
                    "end": 1.5,
                    "text": "hello world",
                    "words": [
                        {"word": "hello", "start": 0.0, "end": 0.6, "prob": 0.98},
                        {"word": "world", "start": 0.65, "end": 1.45, "prob": 0.97},
                    ],
                }
            ]
        )

    class FakeSTTService:
        async def transcribe(self, *args, **kwargs):
            return FakeSTTResult()

    monkeypatch.setattr("clipwright.services.stt.STTService", FakeSTTService)

    tool = WhisperTranscribeTool()
    res = asyncio.run(tool.execute(audio_path=str(audio_file), language="en"))
    assert res.status == "success"
    assert res.output["text"] == "hello world"
    assert len(res.output["segments"]) == 1
    assert len(res.output["segments"][0]["words"]) == 2

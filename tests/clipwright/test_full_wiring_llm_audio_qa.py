"""全链路接线验收：LLM 全片规划、多帧复验、放量影子、P2 实测同步、Audio/Finalize/Quality 消费新契约。"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from clipwright.agents.audio_agent import AudioAgent, apply_sound_intents_to_timeline
from clipwright.agents.edit_agent import EditAgent
from clipwright.agents.material_agent import MaterialAgent
from clipwright.agents.quality_agent import QualityAgent
from clipwright.schema.agent import (
    AgentContext,
    AgentDecision,
    AudioInput,
    EditInput,
    MaterialInput,
    QualityInput,
)
from clipwright.schema.content import ContentIndex, ShotRecord, ShotVisual
from clipwright.schema.edit_material import MaterialNeed, MaterialScopePolicy
from clipwright.schema.timeline import Clip, ClipKind, Timeline, Track
from clipwright.services import content_index as ci
from clipwright.services.edit_material_eval import generate_color_segment_video
from clipwright.services.edit_planner import (
    measure_audio_sync_correlation,
    measure_music_beat_grid,
    plan_whole_film_with_llm,
)
from clipwright.services.material_retrieval import (
    extract_material_needs_with_llm,
    sample_window_keyframes,
    verify_candidate_temporal_frames,
)
from clipwright.services.timeline_finalize import check_cross_track_anchor_versions, finalize
from clipwright.utils.timebase import seconds_to_ticks


class _FakeLLM:
    def __init__(self, reply: str, vision_reply: str = "") -> None:
        self.reply = reply
        self.vision_reply = vision_reply or reply
        self.calls = 0
        self.vision_calls = 0

    async def ask(self, **kwargs) -> str:
        self.calls += 1
        return self.reply

    async def ask_vision(self, **kwargs) -> str:
        self.vision_calls += 1
        return self.vision_reply


# ── 1. LLM 全片需求拆解 + 反幻觉 + 仅本地零调用 + 多帧时序复验 ──


@pytest.mark.asyncio
async def test_llm_whole_film_needs_and_temporal_frame_verify(tmp_path: Path) -> None:
    scenes = [
        {"scene_id": "s1", "title": "对比测试", "description": "关闭防抖后经过路标"},
        {"scene_id": "s2", "title": "总结", "description": "展示最终结果"},
    ]
    fake_llm = _FakeLLM(
        json.dumps([
            {"scene_id": "s1", "role": "proof", "must_show": ["关闭防抖开关", "经过路标"], "exclusions": ["开启防抖"]},
            {"scene_id": "invented_scene", "role": "ambient", "must_show": ["幻觉"]},
        ], ensure_ascii=False),
        vision_reply=json.dumps({"status": "verified", "confidence": 0.91, "summary": "三帧依次可见关闭开关并经过路标"}),
    )

    # 仅本地模式：零次调用 LLM
    _, meta_local = await extract_material_needs_with_llm(
        scenes,
        scope_policy=MaterialScopePolicy(project_id="p1", local_only=True),
        llm=fake_llm,
    )
    assert meta_local["used_llm"] is False and fake_llm.calls == 0

    # 正常模式：细化有效场景并丢弃编造的 invented_scene
    needs, meta_ok = await extract_material_needs_with_llm(
        scenes,
        scope_policy=MaterialScopePolicy(project_id="p1", local_only=False),
        llm=fake_llm,
    )
    assert meta_ok["used_llm"] is True and meta_ok["refined_scenes"] == 1
    assert "关闭防抖开关" in needs[0].must_show and "开启防抖" in needs[0].exclusions

    # 真实 FFmpeg 抽 3 帧做多帧时序复验
    vid = generate_color_segment_video(tmp_path / "action.mp4", segments=[("blue", 1.5), ("red", 1.5)], fps=24)
    cand = {"window_id": "win_act", "local_path": str(vid), "source_in_sec": 0.5, "source_out_sec": 2.8, "duration_sec": 2.3}
    frames = sample_window_keyframes(cand, tmp_path / "kf", frame_count=3)
    assert len(frames) == 3

    # proof 无帧图不得晋升 verified；有真实帧图调用 ask_vision 晋升 verified；local_only 跳过且 confidence=None
    st_no_frame, _, _ = await verify_candidate_temporal_frames(cand, needs[0], llm=fake_llm, frame_paths=[])
    assert st_no_frame == "unverified"

    st_ok, conf_ok, _ = await verify_candidate_temporal_frames(cand, needs[0], llm=fake_llm, frame_paths=frames)
    assert st_ok == "verified" and conf_ok == pytest.approx(0.91, abs=1e-3)
    assert fake_llm.vision_calls == 1

    st_loc, conf_loc, _ = await verify_candidate_temporal_frames(cand, needs[0], llm=fake_llm, local_only=True, frame_paths=frames)
    assert st_loc == "unverified" and conf_loc is None


# ── 2. LLM 全片导演规划 + 反幻觉 + EditAgent 影子/启用分流 ──


@pytest.mark.asyncio
async def test_llm_whole_film_edit_plan_and_shadow_on_modes(tmp_path: Path) -> None:
    scenes = [
        {"scene_id": "s0", "title": "开头", "duration_sec": 2.0},
        {"scene_id": "s1", "title": "结论", "duration_sec": 2.0, "hard_locked": True},
    ]
    cands = {
        0: [{"window_id": "win_a", "asset_id": "a", "rank": 1}, {"window_id": "win_b", "asset_id": "b", "rank": 2}],
        1: [{"window_id": "win_c", "asset_id": "c", "rank": 1}],
    }
    llm = _FakeLLM(
        json.dumps({
            "preferred_windows": {"0": "win_b", "1": "win_fake"},
            "intentional_callbacks": [0],
            "j_l_cuts": [{"scene_index": 0, "edge": "out", "offset_sec": 0.4}],
            "chapter_notes": ["开头用 B 铺垫，L-cut 延续声音"],
        }, ensure_ascii=False)
    )
    plan = await plan_whole_film_with_llm(scenes, cands, llm=llm)
    assert plan["used_llm"] is True
    assert plan["preferred_windows"] == {0: "win_b"}  # 硬锁的 scene 1 不被覆盖
    assert plan["j_l_cuts"] == {0: ("out", 0.4)}

    # 测试幻觉拦截：非硬锁场景返回不存在的 window_id 必须进入 rejected_hallucinations
    llm_hallu = _FakeLLM(json.dumps({"preferred_windows": {"0": "win_hallucinated"}}))
    plan_h = await plan_whole_film_with_llm(scenes, cands, llm=llm_hallu)
    assert plan_h["preferred_windows"] == {}
    assert "scene_0:win_hallucinated" in plan_h["rejected_hallucinations"]

    # EditAgent shadow 模式写 reports/shadow-edit.json
    ws_root = tmp_path / "ws"
    ws_root.mkdir()
    ctx = AgentContext(
        pipeline_id="shadow_edit",
        persona_id="default",
        category_plugin_id="knowledge_longform",
        topic="影子测试",
        extra_params={
            "workspace_root": str(ws_root),
            "edit_planning_mode": "shadow",
            "shot_floor_policy": "off",
            "shot_cap_policy": "off",
        },
    )
    agent = EditAgent()
    agent._llm = llm  # type: ignore[assignment]
    out = await agent.execute(EditInput(context=ctx, script_skeleton={"scenes": scenes}, candidate_clips=[]), ctx)
    assert out.decision == AgentDecision.PASS
    assert (ws_root / "reports" / "shadow-edit.json").is_file()


# ── 3. P2 真实音频互相关同步与音乐拍点周期测量 ──


def test_p2_real_audio_sync_correlation_and_music_beat_grid(tmp_path: Path) -> None:
    # 生成两段带相同 3 脉冲序列的音频，第二段精确延迟 0.2s
    p1 = tmp_path / "cam1.wav"
    p2 = tmp_path / "cam2.wav"
    p_noise = tmp_path / "unrelated.wav"
    expr_1 = "if(between(t,1.0,1.15)+between(t,2.5,2.65)+between(t,4.0,4.15),0.9*sin(2*PI*800*t),0)"
    expr_2 = "if(between(t,1.2,1.35)+between(t,2.7,2.85)+between(t,4.2,4.35),0.9*sin(2*PI*800*t),0)"
    expr_n = "if(between(t,0.3,0.4)+between(t,3.4,3.5),0.9*sin(2*PI*400*t),0)"
    for dst, expr in ((p1, expr_1), (p2, expr_2), (p_noise, expr_n)):
        subprocess.run(
            ["ffmpeg", "-y", "-hide_banner", "-loglevel", "error", "-f", "lavfi", "-i", f"aevalsrc='{expr}':s=8000:d=5.5", str(dst)],
            check=True,
            timeout=20,
        )

    sync_ok = measure_audio_sync_correlation(str(p1), str(p2), fps=30.0)
    assert sync_ok["use_multicam"] is True
    assert sync_ok["correlation_score"] >= 0.85
    assert sync_ok["offset_sec"] == pytest.approx(0.2, abs=0.06)

    sync_bad = measure_audio_sync_correlation(str(p1), str(p_noise), fps=30.0)
    assert sync_bad["use_multicam"] is False

    # 生成 120 BPM（0.5s/拍）、首拍偏移 0.20s 的周期节拍音频
    beat_wav = tmp_path / "beat120.wav"
    beat_terms = "+".join(f"between(t,{0.20 + 0.5 * k:.2f},{0.26 + 0.5 * k:.2f})" for k in range(16))
    subprocess.run(
        ["ffmpeg", "-y", "-hide_banner", "-loglevel", "error", "-f", "lavfi", "-i", f"aevalsrc='if({beat_terms},0.9*sin(2*PI*600*t),0)':s=8000:d=8.5", str(beat_wav)],
        check=True,
        timeout=20,
    )
    grid_res = measure_music_beat_grid(str(beat_wav), has_authorized_music=True)
    assert grid_res["bpm"] == pytest.approx(120.0, abs=6.0)
    assert grid_res["beat_confidence"] >= 0.7
    assert grid_res["use_music_phrases"] is True


# ── 4. Audio 落实 sound_intents、Finalize 跨轨锚点校验、Quality 真解码复核 ──


@pytest.mark.asyncio
async def test_audio_intents_finalize_anchor_and_quality_export_qa(tmp_path: Path) -> None:
    tl = Timeline(
        id="tl_wire",
        width=1280,
        height=720,
        fps=24.0,
        tracks=[
            Track(
                id="t_v",
                name="视频轨",
                kind=ClipKind.VIDEO,
                index=0,
                clips=[
                    Clip(id="v1", kind=ClipKind.VIDEO, asset_id="a.mp4", track_id="t_v", start_sec=0.0, duration_sec=2.0, metadata={"decision_id": "d1"}),
                    Clip(id="v2", kind=ClipKind.VIDEO, asset_id="b.mp4", track_id="t_v", start_sec=2.0, duration_sec=2.0, metadata={"decision_id": "d2"}),
                ],
            ),
            Track(
                id="t_a",
                name="音频轨",
                kind=ClipKind.AUDIO,
                index=1,
                clips=[
                    Clip(id="a1", kind=ClipKind.AUDIO, asset_id="v.wav", source_asset_id="v_src", source_start_sec=0.0, source_end_sec=2.0, track_id="t_a", start_sec=0.0, duration_sec=2.0),
                    # 刻意放入一条重复原声片段检验去重
                    Clip(id="a1_dup", kind=ClipKind.AUDIO, asset_id="v.wav", source_asset_id="v_src", source_start_sec=0.0, source_end_sec=2.0, track_id="t_a", start_sec=0.0, duration_sec=2.0),
                    Clip(id="a2", kind=ClipKind.AUDIO, asset_id="v2.wav", source_asset_id="v2_src", source_start_sec=1.0, source_end_sec=3.0, source_offset_sec=1.0, track_id="t_a", start_sec=2.0, duration_sec=2.0),
                ],
            ),
            Track(
                id="t_anim",
                name="动画轨",
                kind=ClipKind.ANIMATION,
                index=2,
                clips=[
                    Clip(id="an1", kind=ClipKind.ANIMATION, asset_id="mg", track_id="t_anim", start_sec=0.0, duration_sec=2.0, metadata={"anchor_version": 0}),
                ],
            ),
        ],
    )
    intents = [
        {"decision_id": "d1", "anchor_edge": "out", "offset_ticks": seconds_to_ticks(0.4), "mute_embedded": False, "transition": "l_cut"},
        {"decision_id": "d2", "anchor_edge": "in", "offset_ticks": -seconds_to_ticks(0.3), "mute_embedded": True, "transition": "j_cut"},
    ]
    notes: list[str] = []
    stats = apply_sound_intents_to_timeline(tl, intents, notes=notes)
    assert stats == {"muted_video": 1, "jl_applied": 2, "deduped_voice": 1}
    assert tl.tracks[0].clips[1].volume == 0.0
    assert tl.tracks[0].clips[1].metadata["muted_for_primary_voice"] is True
    assert len(tl.tracks[1].clips) == 2  # 重复原声已移除
    assert tl.tracks[1].clips[0].duration_sec == pytest.approx(2.4, abs=1e-3)
    assert tl.tracks[1].clips[1].start_sec == pytest.approx(1.7, abs=1e-3)

    # 模拟局部重排推进 local_retime_version=1 → finalize 检出 anchor_version=0 的过期动画
    tl.metadata["local_retime_version"] = 1
    degradations: list[str] = []
    tl_dict = finalize(
        tl.model_dump(mode="json"),
        on_degradation=lambda kind, *_: degradations.append(kind),
    )
    assert "stale_anchor_version" in degradations
    assert tl_dict["tracks"][2]["clips"][0]["metadata"]["stale_anchor"] is True

    # QualityAgent 真实解码含意外黑屏的导出成片 → 产出 error 且 delivery_status="failed"
    exported_bad = generate_color_segment_video(tmp_path / "bad_export.mp4", segments=[("black", 2.0), ("blue", 2.0)], fps=24)
    q_ctx = AgentContext(
        pipeline_id="qa_wire",
        persona_id="default",
        category_plugin_id="knowledge_longform",
        topic="真解码质检",
        extra_params={"quality_depth": "basic"},
    )
    qa = QualityAgent()
    q_out = await qa.execute(
        QualityInput(context=q_ctx, timeline=tl, exported_video_path=str(exported_bad)),
        q_ctx,
    )
    assert q_out.delivery_status == "failed"
    assert any("unexpected_black_frame" in i.message for i in q_out.issues)

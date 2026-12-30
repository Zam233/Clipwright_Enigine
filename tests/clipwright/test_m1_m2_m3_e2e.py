"""M1–M3 端到端与契约验收测试（覆盖 MAT-01..06、EDT-01..07 及 Coding Plan 首条端到端用例）。"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from clipwright.agents.edit_agent import EditAgent, _prefer_material_refs
from clipwright.agents.material_agent import MaterialAgent, annotate_mv_placement
from clipwright.material.base import MaterialSource
from clipwright.material.registry import MaterialRegistry
from clipwright.schema.agent import AgentContext, AgentDecision, EditInput, MaterialInput
from clipwright.schema.content import ContentIndex, ShotRecord, ShotSpeech, ShotVisual, format_shot_ref
from clipwright.schema.edit_material import (
    CutDecision,
    MaterialNeed,
    MaterialScopePolicy,
    SourceWindow,
    resolve_shot_window,
)
from clipwright.schema.material import MaterialAsset, MaterialType
from clipwright.services import content_index as ci
from clipwright.services import content_query as cq
from clipwright.services import task_blackboard as bb
from clipwright.services import workspace_index as wi
from clipwright.services.edit_material_eval import (
    generate_color_segment_video,
    measure_frame_rgb,
)
from clipwright.services.edit_planner import (
    allocate_film_candidates,
    build_scene_cut_decisions,
    build_sound_intents,
    evaluate_multicam_sync,
    evaluate_music_phrase_gate,
    merge_scenes_preserving_lineage,
    retime_local_for_dub,
    snap_cut_time_preserving_speech,
    split_scenes_preserving_lineage,
)
from clipwright.services.material_retrieval import (
    GapBudgetTracker,
    fuse_and_deduplicate_candidates,
    gap_fingerprint,
    recall_from_project_indexes,
    verify_and_rank_candidates,
)
from clipwright.services.workspace import Workspace
from clipwright.utils.timebase import TICKS_PER_SECOND, seconds_to_ticks


class _DummySource(MaterialSource):
    def __init__(self, sid: str, name: str, rows: list[tuple[MaterialAsset, float]], *, is_local: bool = False) -> None:
        self.source_id = sid
        self.source_name = name
        self.is_local = is_local
        self._rows = rows
        self.calls = 0

    async def search(self, query: str, top_k: int = 10, **kwargs):
        self.calls += 1
        return list(self._rows)[:top_k]

    async def count(self) -> int:
        return len(self._rows)


# ── MAT-01: 空项目上传真实片尾动作视频 → 自动建镜头索引 → 删除即失效 ──


@pytest.mark.asyncio
async def test_mat01_fresh_upload_tail_and_invalidation(tmp_path: Path, monkeypatch) -> None:
    from clipwright.config import settings

    monkeypatch.setattr(settings, "project_dir", tmp_path / "projects")
    monkeypatch.setattr(settings, "library_dir", tmp_path / "library")
    monkeypatch.setattr(settings, "workspace_dir", tmp_path / "workspaces")

    ws = Workspace("proj_mat01")
    ws.ensure()
    vid = generate_color_segment_video(
        ws.dirs().materials / "video" / "C0001.mp4",
        segments=[("blue", 2.0), ("red", 2.0)],
        fps=24,
    )

    report = await wi.scan_and_index(ws, vision=False, local_only=True)
    assert report["new"] == 1
    assert report["indexed"] == 1

    # 同内容再扫一次直接去重，不重复构建
    report2 = await wi.scan_and_index(ws, vision=False, local_only=True)
    assert report2["changed"] == 0

    reg = ws.load_registry()
    sha = next(iter(reg["materials"].keys()))
    entry = reg["materials"][sha]
    assert entry["shot_index"]["status"] == "ready"
    assert entry["shot_index"]["shot_count"] >= 1
    dto = wi.analysis_entry_dto(entry)
    assert "shots" in dto["completed_dimensions"]

    # 删除/失效后旧索引文件消失，且项目查询不再返回旧镜头
    inv = wi.invalidate_asset_index(ws, sha, registry=reg, save=True)
    assert inv["index_deleted"] is True
    assert cq.load_indexes("proj_mat01", include_library=False) == []
    assert vid.is_file()


# ── MAT-02: 权限矩阵（project_only × local_only）与跨项目隔离 ──


@pytest.mark.asyncio
async def test_mat02_scope_matrix_and_cross_project_isolation(tmp_path: Path, monkeypatch) -> None:
    from clipwright.config import settings

    monkeypatch.setattr(settings, "project_dir", tmp_path / "projects")
    monkeypatch.setattr(settings, "library_dir", tmp_path / "library")

    idx_a = ContentIndex(
        sha256="a" * 64,
        asset_id="asset_a",
        filename="secret_a.mp4",
        duration_sec=10.0,
        sources={"project_id": "proj_A"},
        shots=[ShotRecord(index=0, t0=0.0, t1=5.0, visual=ShotVisual(description="防抖对比"))],
    )
    idx_b = ContentIndex(
        sha256="b" * 64,
        asset_id="asset_b",
        filename="secret_b.mp4",
        duration_sec=10.0,
        sources={"project_id": "proj_B"},
        shots=[ShotRecord(index=0, t0=0.0, t1=5.0, visual=ShotVisual(description="防抖对比"))],
    )
    ci.save_index(idx_a, "proj_A")
    ci.save_index(idx_b, "proj_B")

    pol_a = MaterialScopePolicy(project_id="proj_A", project_only=True, local_only=True)
    loaded_a = cq.load_indexes("proj_A", policy=pol_a)
    assert [x.asset_id for x in loaded_a] == ["asset_a"]

    # 策略交集：任一方收紧即生效
    merged = MaterialScopePolicy(project_id="proj_A", project_only=True).intersect(
        MaterialScopePolicy(project_id="proj_A", local_only=True)
    )
    assert merged.project_only is True and merged.local_only is True
    assert merged.allow_external_sources is False and merged.allow_cloud_processing is False

    # 注册本地与远端两个源，验证 local_only=True 零次调用远端源，且 source_ids=[] 为空允许集
    old_sources = dict(MaterialRegistry._sources)
    try:
        MaterialRegistry.clear()
        local_src = _DummySource(
            "local_folder",
            "Local",
            [(MaterialAsset(id="loc1", title="local", type=MaterialType.VIDEO, local_path="/loc.mp4"), 0.7)],
            is_local=True,
        )
        remote_src = _DummySource(
            "pexels",
            "Pexels",
            [(MaterialAsset(id="rem1", title="remote", type=MaterialType.VIDEO, url="https://x/r.mp4"), 0.9)],
            is_local=False,
        )
        MaterialRegistry.register(local_src)
        MaterialRegistry.register(remote_src)

        res_local = await MaterialRegistry.search("walk", local_only=True)
        assert [r.asset.id for r in res_local] == ["loc1"]
        assert remote_src.calls == 0

        res_empty = await MaterialRegistry.search("walk", source_ids=[])
        assert res_empty == []
    finally:
        MaterialRegistry._sources = old_sources


# ── MAT-03: 区分画面证实、仅语音提到与反义状态拒绝 ──


def test_mat03_spoken_not_shown_and_opposite_state_rejected(tmp_path: Path) -> None:
    vid = tmp_path / "walk.mp4"
    vid.write_bytes(b"fake")
    sha = "c" * 64
    idx = ContentIndex(
        sha256=sha,
        asset_id="walk_raw",
        asset_path=str(vid),
        filename="IMG_9999.MP4",
        duration_sec=50.0,
        sources={"project_id": "proj_eval"},
        shots=[
            # s0：仅嘴上提到“关闭防抖”，画面没有出现开关或路标
            ShotRecord(index=0, t0=0.0, t1=6.0, speech=ShotSpeech(text="接下来我们测试关闭防抖经过路标")),
            # s1：画面是相反状态“开启防抖”
            ShotRecord(index=1, t0=10.0, t1=16.0, visual=ShotVisual(description="开启防抖 经过路标", tags=["开启", "路标"])),
            # s2：片尾真实画面“关闭防抖 经过路标”
            ShotRecord(index=2, t0=42.0, t1=46.0, visual=ShotVisual(description="关闭防抖 经过路标 晃动对比", tags=["关闭", "路标"])),
        ],
    )
    need = MaterialNeed(
        need_id="need_stab_off",
        scene_ids=["s_compare"],
        role="proof",
        must_show=["关闭", "路标"],
        exclusions=["开启"],
        min_duration_ticks=2 * TICKS_PER_SECOND,
        scope=MaterialScopePolicy(project_id="proj_eval", project_only=True),
    )
    hits, _ = recall_from_project_indexes(need, {"title": "关闭防抖经过路标"}, [idx])
    ranked, excluded = verify_and_rank_candidates(hits, need)

    # 反义状态 s1 必须被排除
    assert any(e["shot_ref"].endswith("#s1") and e["excluded_reason"] == "opposite_content" for e in excluded)
    # 片尾真实画面 s2 排第一且 verified；仅口播 s0 不得标为 verified
    assert ranked[0]["shot_ref"].endswith("#s2")
    assert ranked[0]["verification"] == "verified"
    speech_only = [c for c in ranked if c["shot_ref"].endswith("#s0")]
    assert speech_only and speech_only[0]["verification"] == "unverified"


# ── MAT-04: 交换来源返回顺序结果稳定，同文件不同动作保留 ──


def test_mat04_permuted_sources_rrf_and_same_file_distinct_windows() -> None:
    win_head = {
        "asset_id": "raw1",
        "content_digest": "d" * 64,
        "window_id": "win_head",
        "source_in_ticks": 0,
        "source_out_ticks": 3 * TICKS_PER_SECOND,
        "score": 0.8,
    }
    win_head_dup = {**win_head, "source": "mirror"}
    win_tail = {
        "asset_id": "raw1",
        "content_digest": "d" * 64,
        "window_id": "win_tail",
        "source_in_ticks": 42 * TICKS_PER_SECOND,
        "source_out_ticks": 46 * TICKS_PER_SECOND,
        "score": 0.8,
    }

    fused_1 = fuse_and_deduplicate_candidates({
        "local_sources": [win_head, win_tail],
        "external_sources": [win_head_dup],
    })
    fused_2 = fuse_and_deduplicate_candidates({
        "external_sources": [win_head_dup],
        "local_sources": [win_head, win_tail],
    })
    assert [c["window_id"] for c in fused_1] == [c["window_id"] for c in fused_2]
    # 重叠副本已折叠，但同文件不同时间窗（head 与 tail）都保留
    assert {c["window_id"] for c in fused_1} == {"win_head", "win_tail"}


# ── MAT-05 + Coding Plan 首条端到端：指定片尾子窗直读/预裁/回退均逐帧命中 ──


@pytest.mark.asyncio
async def test_mat05_same_window_all_paths_real_ffmpeg_decode(tmp_path: Path) -> None:
    import subprocess

    # 真实 FFmpeg 视频：0..4s 蓝屏，4..6s 红屏（模拟片尾动作）
    raw_vid = generate_color_segment_video(
        tmp_path / "camera_raw.mp4",
        segments=[("blue", 4.0), ("red", 2.0)],
        fps=30,
    )
    sha = ci.sha256_of(raw_vid)
    idx = ContentIndex(
        sha256=sha,
        asset_id="cam_raw",
        asset_path=str(raw_vid),
        filename="camera_raw.mp4",
        duration_sec=6.0,
        fps=30.0,
        sources={"project_id": "proj_tail"},
        shots=[
            ShotRecord(index=0, t0=0.0, t1=4.0, visual=ShotVisual(description="blue intro")),
            ShotRecord(index=1, t0=4.0, t1=6.0, visual=ShotVisual(description="red tail action")),
        ],
    )
    # 解析精确子窗口 [4.2, 5.8)
    ref = f"{format_shot_ref(sha, 1)}@4.2-5.8"
    res = resolve_shot_window(
        ref,
        [idx],
        policy=MaterialScopePolicy(project_id="proj_tail", project_only=True),
        file_path_resolver=lambda x: x.asset_path if Path(x.asset_path).is_file() else "",
    )
    assert res.ok and res.window is not None
    win = res.window
    assert win.in_sec == pytest.approx(4.2, abs=1e-4)
    assert win.out_sec == pytest.approx(5.8, abs=1e-4)
    # 直读原片偏移 = 4.2；精确预裁后播放偏移 = 0.0（禁止重复叠加 4.2）
    assert win.playback_offset_sec("direct_source") == pytest.approx(4.2, abs=1e-4)
    assert win.playback_offset_sec("pretrimmed", pretrim_origin_ticks=win.in_ticks) == 0.0

    # 真实执行 EditAgent：模拟批量预裁失败 → 回退单条真实 FFmpeg video_trim，验证产出片段逐帧为红屏！
    trimmed_out = tmp_path / "trimmed_tail.mp4"

    async def _real_trim_call(capability: str, **kwargs):
        if capability == "video_trim_batch":
            return SimpleNamespace(status="error", output=None, error="batch failed")
        if capability == "video_trim":
            start_s = float(kwargs["start_sec"])
            dur_s = float(kwargs["duration_sec"])
            subprocess.run(
                [
                    "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
                    "-ss", f"{start_s:.4f}", "-i", str(kwargs["input_path"]),
                    "-t", f"{dur_s:.4f}",
                    "-c:v", "libx264", "-pix_fmt", "yuv420p", "-an",
                    str(trimmed_out),
                ],
                check=True,
                timeout=30,
            )
            return SimpleNamespace(status="success", output_path=str(trimmed_out), output={"output_path": str(trimmed_out)})
        return SimpleNamespace(status="not_found", output_path="", output=None)

    scene = {
        "scene_id": "s_tail",
        "title": "片尾红色动作",
        "description": "展示片尾红屏动作",
        "duration_sec": 1.6,
        "material_refs": [win.window_id],
    }
    candidate_clips = [
        {
            "scene_index": 0,
            "suggested_assets": [
                {
                    "asset_id": "cam_raw",
                    "window_id": "win_wrong_head",
                    "shot_ref": format_shot_ref(sha, 0),
                    "local_path": str(raw_vid),
                    "source_in_sec": 0.0,
                    "source_out_sec": 4.0,
                    "source_in_ticks": 0,
                    "source_out_ticks": seconds_to_ticks(4.0),
                    "duration_sec": 4.0,
                    "score": 0.99,  # 原始分故意更高，验证不能推翻锁定窗口与统一 rank
                    "final_score": 0.4,
                    "rank": 2,
                },
                {
                    "asset_id": "cam_raw",
                    "window_id": win.window_id,
                    "shot_ref": win.shot_ref,
                    "local_path": str(raw_vid),
                    "source_in_sec": win.in_sec,
                    "source_out_sec": win.out_sec,
                    "source_in_ticks": win.in_ticks,
                    "source_out_ticks": win.out_ticks,
                    "duration_sec": 1.6,
                    "score": 0.5,
                    "final_score": 0.95,
                    "rank": 1,
                },
            ],
        }
    ]
    ctx = AgentContext(
        pipeline_id="e2e_tail",
        persona_id="default",
        category_plugin_id="knowledge_longform",
        topic="片尾精准裁剪",
        extra_params={"shot_floor_policy": "off", "shot_cap_policy": "off"},
    )
    agent = EditAgent()
    with patch.object(agent, "call_tool", side_effect=_real_trim_call):
        out = await agent.execute(
            EditInput(context=ctx, script_skeleton={"scenes": [scene]}, candidate_clips=candidate_clips),
            ctx,
        )

    assert out.decision == AgentDecision.PASS
    assert out.timeline is not None
    v_track = next(t for t in out.timeline.tracks if t.kind == "video")
    clip = v_track.clips[0]
    assert clip.asset_id == str(trimmed_out)
    assert clip.source_offset_sec == 0.0  # 预裁产物不得重复加 4.2s 偏移
    assert clip.source_start_sec == pytest.approx(4.2, abs=1e-3)
    assert clip.source_end_sec == pytest.approx(5.8, abs=1e-3)
    assert clip.metadata["actual_window_id"] == win.window_id
    assert clip.metadata["media_mode"] == "pretrimmed"

    # 真实解码预裁出的视频中点：必须是红屏而非开头蓝屏！
    r, g, b = measure_frame_rgb(trimmed_out, 0.8)
    assert r > 180 and b < 60

    # 按句落位显式持久化到 candidate_clips（无需共享可变 scenes 对象）
    scenes_copy = [{"title": "片尾红色动作", "description": "城市 夜景", "start_sec": 0.0, "duration_sec": 2.0}]
    cands_copy = [{"scene_index": 0, "suggested_assets": [{"asset_id": "a_mv", "description": "城市 夜景", "tags": ["城市"], "duration_sec": 4.0}]}]
    annotate_mv_placement(scenes_copy, cands_copy)
    assert cands_copy[0].get("placement") is not None
    assert cands_copy[0]["suggested_assets"][0].get("placement_matched") is True


# ── MAT-06: 缺口指纹与补料自动重开 ──


def test_mat06_gap_budget_and_manifest_reopen() -> None:
    need = MaterialNeed(need_id="need_ctrl", scene_ids=["s2"], role="proof", must_show=["关闭防抖"])
    fp1 = gap_fingerprint(need, manifest_version="v1")
    tracker = GapBudgetTracker(max_reselect=1, max_redispatch=1)
    assert tracker.can_reselect(fp1) is True
    tracker.record_reselect(fp1)
    assert tracker.can_reselect(fp1) is False

    # 新上传素材使 manifest_version 变化 → 缺口指纹改变 → 允许重新评估
    fp2 = gap_fingerprint(need, manifest_version="v2")
    assert fp2 != fp1
    assert tracker.can_reselect(fp2) is True


# ── EDT-01: 开头放弃局部最高分，把唯一实证留给结论；硬锁冲突显式回报 ──


def test_edt01_reserve_only_proof_and_lock_conflict() -> None:
    scenes = [
        {"scene_id": "s_intro", "title": "开头预告", "material_role": "ambient"},
        {"scene_id": "s_conclusion", "title": "结论实证", "material_role": "proof", "requires_unique_proof": True},
    ]
    win_a = {"window_id": "win_A", "asset_id": "a", "final_score": 0.95, "rank": 1, "verification": "verified"}
    win_b = {"window_id": "win_B", "asset_id": "b", "final_score": 0.80, "rank": 2, "verification": "verified"}

    alloc, gaps = allocate_film_candidates(scenes, {0: [win_a, win_b], 1: [win_a]})
    assert not gaps
    assert alloc[0]["asset"]["window_id"] == "win_B"
    assert "reserved_for_later_proof" in alloc[0]["override_reason"]
    assert alloc[1]["asset"]["window_id"] == "win_A"

    # 若开头也硬锁必须用 win_A → 显式报 lock_conflict，不偷换也不冒充
    scenes_locked = [{**scenes[0], "hard_locked": True, "material_refs": ["win_A"]}, scenes[1]]
    _, conflict_gaps = allocate_film_candidates(scenes_locked, {0: [win_a, win_b], 1: [win_a]})
    assert any(g.reason == "lock_conflict" for g in conflict_gaps)


# ── EDT-02 / EDT-05: 合并后再拆分保留全部原 ID/语句 + 后配音局部重排 ──


def test_edt05_merge_split_lineage_and_local_dub_retime() -> None:
    orig_scenes = [
        {"scene_id": "s0", "title": "句0", "voiceover_script": "不要删限制", "phrase_ids": ["p0"], "material_refs": ["w0"], "captions": [{"text": "不要删限制"}], "duration_sec": 1.0},
        {"scene_id": "s1", "title": "句1", "voiceover_script": "保持两步对比", "phrase_ids": ["p1"], "material_refs": ["w1"], "captions": [{"text": "保持两步对比"}], "duration_sec": 1.0},
        {"scene_id": "s2", "title": "句2", "voiceover_script": "长镜头说明", "phrase_ids": ["p2"], "material_refs": ["w2"], "captions": [{"text": "长镜头说明"}], "duration_sec": 6.0},
    ]
    merged = merge_scenes_preserving_lineage(orig_scenes, [[0, 1], [2]], [2.0, 6.0])
    assert merged[0]["origin_scene_ids"] == ["s0", "s1"]
    assert merged[0]["origin_scene_indices"] == [0, 1]
    assert merged[0]["phrase_ids"] == ["p0", "p1"]
    assert "不要删限制" in merged[0]["voiceover_script"] and "保持两步对比" in merged[0]["voiceover_script"]

    # 合并后再把第一段拆成 2 份：仍保留父级 origin_scene_ids，不会用新下标覆写原下标
    splitted = split_scenes_preserving_lineage(merged, [2, 2], [1.0, 1.0, 3.0, 3.0])
    assert splitted[0]["origin_scene_ids"] == ["s0", "s1"]
    assert splitted[1]["origin_scene_ids"] == ["s0", "s1"]
    assert splitted[0]["phrase_ids"] + splitted[1]["phrase_ids"] == ["p0", "p1"]
    assert splitted[1].get("suppress_duplicate_audio") is True
    assert splitted[2]["origin_scene_indices"] == [2]

    # 后补配音局部重排：只动最近锁定边界之间的可伸缩片段
    segs = [
        {"id": "lock_left", "duration_ticks": 2 * TICKS_PER_SECOND, "min_ticks": TICKS_PER_SECOND, "max_ticks": 4 * TICKS_PER_SECOND, "locked": True},
        {"id": "dub_target", "duration_ticks": 3 * TICKS_PER_SECOND, "min_ticks": 2 * TICKS_PER_SECOND, "max_ticks": 6 * TICKS_PER_SECOND, "locked": False},
        {"id": "flex_neighbor", "duration_ticks": 4 * TICKS_PER_SECOND, "min_ticks": 2 * TICKS_PER_SECOND, "max_ticks": 6 * TICKS_PER_SECOND, "locked": False},
        {"id": "lock_right", "duration_ticks": 2 * TICKS_PER_SECOND, "min_ticks": TICKS_PER_SECOND, "max_ticks": 4 * TICKS_PER_SECOND, "locked": True},
    ]
    res = retime_local_for_dub(segs, target_segment_id="dub_target", actual_dub_ticks=4 * TICKS_PER_SECOND)
    assert res["ok"] is True
    by_id = {s["id"]: s["duration_ticks"] for s in res["segments"]}
    assert by_id["lock_left"] == 2 * TICKS_PER_SECOND
    assert by_id["lock_right"] == 2 * TICKS_PER_SECOND
    assert by_id["dub_target"] == 4 * TICKS_PER_SECOND
    assert by_id["flex_neighbor"] == 3 * TICKS_PER_SECOND

    # 超出局部余量时报错并保留原稿
    fail = retime_local_for_dub(segs, target_segment_id="dub_target", actual_dub_ticks=8 * TICKS_PER_SECOND)
    assert fail["ok"] is False and fail["shortfall_ticks"] == 3 * TICKS_PER_SECOND


# ── EDT-03 / EDT-04 / EDT-06 / EDT-07: J/L-cut 余量、非零首拍与 P2 回退 ──


def test_edt03_04_06_07_sound_intents_offset_beat_and_p2_gates() -> None:
    dec1 = CutDecision(
        decision_id="d1",
        source_in_ticks=seconds_to_ticks(5.0),
        source_out_ticks=seconds_to_ticks(10.0),
        timeline_in_ticks=seconds_to_ticks(5.0),
        timeline_out_ticks=seconds_to_ticks(10.0),
    )
    dec2 = CutDecision(
        decision_id="d2",
        source_in_ticks=seconds_to_ticks(0.0),
        source_out_ticks=seconds_to_ticks(5.0),
        timeline_in_ticks=seconds_to_ticks(10.0),
        timeline_out_ticks=seconds_to_ticks(15.0),
        is_pip=True,
    )
    intents = build_sound_intents(
        [dec1, dec2],
        audio_strategy="use_original_speech",
        requested_offsets_sec={"d1": ("out", 0.4), "d2": ("in", -0.3)},
        handles_by_decision={
            "d1": (seconds_to_ticks(5.0), seconds_to_ticks(2.0)),  # 足够做 +0.4s L-cut
            "d2": (seconds_to_ticks(0.05), seconds_to_ticks(2.0)),  # 前余量不足 0.3s → 回退硬切
        },
    )
    assert intents[0].offset_ticks == seconds_to_ticks(0.4)
    assert intents[0].transition == "l_cut"
    assert intents[1].offset_ticks == 0
    assert intents[1].fallback_reason == "insufficient_head_handle_fallback_hard_cut"
    assert intents[1].mute_embedded is True

    # 非零首拍 120 BPM / beat_zero=0.23 → 0.70 吸附到 0.73；但对白保护区间拒绝截断
    t_snapped, reason = snap_cut_time_preserving_speech(0.70, bpm=120.0, beat_zero_sec=0.23)
    assert t_snapped == pytest.approx(0.73, abs=1e-4) and reason == "snapped_to_offset_beat"

    t_prot, reason_p = snap_cut_time_preserving_speech(
        0.70, bpm=120.0, beat_zero_sec=0.23, protected_speech_ranges=[(0.50, 0.95)],
    )
    assert t_prot == pytest.approx(0.70, abs=1e-4) and reason_p == "speech_protected_no_snap"

    # P2 多机位与音乐乐句门控
    assert evaluate_multicam_sync(correlation_score=0.85, measured_drift_ms=12.0, fps=30.0)["use_multicam"] is True
    assert evaluate_multicam_sync(correlation_score=0.40, measured_drift_ms=5.0, fps=30.0)["use_multicam"] is False
    assert evaluate_multicam_sync(correlation_score=0.90, measured_drift_ms=60.0, fps=30.0)["use_multicam"] is False
    assert evaluate_music_phrase_gate(beat_confidence=0.4, phrase_confidence=0.3, has_authorized_music=True)["use_music_phrases"] is False


# ── M1-05: 黑板整批原子预校验 + 旧 run 迟到写入拦截 ──


def test_m1_05_blackboard_atomic_cas_and_stale_run_rejected() -> None:
    tid = "task_atomic_m1"
    bb.reset(tid)
    try:
        # 最后一个键非法（非时间线生产者写 timeline）→ 前面的合法键也不得写入
        with pytest.raises(bb.BlackboardError):
            bb.commit(tid, {"candidate_clips": [{"scene_index": 0}], "timeline": {"tracks": []}}, by="material")
        assert bb.get(tid) == {}
        assert bb.revision(tid) == 0

        # 登记最新 run_id 后，旧 run 迟到提交必须被拒
        bb.register_active_run(tid, "material", "run_new")
        ok_old, _, written_old = bb.commit(tid, {"candidate_clips": [{"scene_index": 0}]}, by="material", run_id="run_old")
        assert ok_old is False and written_old == []
        ok_new, _, written_new = bb.commit(tid, {"candidate_clips": [{"scene_index": 0}]}, by="material", run_id="run_new")
        assert ok_new is True and written_new == ["candidate_clips"]
    finally:
        bb.reset(tid)

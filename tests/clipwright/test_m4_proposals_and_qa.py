"""M4 后端验收测试：并发修订保护、局部提案/幂等应用/稳定撤销、剪辑证据与真实成片解码质检（REV-01..05）。"""

from __future__ import annotations

from pathlib import Path

import pytest

from clipwright.services import edit_proposals as ep
from clipwright.services.edit_material_eval import generate_color_segment_video
from clipwright.services.project_manager import ProjectManager, ProjectRevisionConflict
from clipwright.services.render_qa import verify_exported_timeline
from clipwright.services.versioning import VersionManager


def _sample_timeline(asset_path: str = "raw_a.mp4", *, locked_track: bool = False, clip_locks: dict | None = None) -> dict:
    return {
        "id": "tl_1",
        "width": 1920,
        "height": 1080,
        "fps": 30.0,
        "duration_sec": 6.0,
        "tracks": [
            {
                "id": "t_vid",
                "name": "视频轨",
                "kind": "video",
                "locked": locked_track,
                "clips": [
                    {
                        "id": "c_vid_1",
                        "kind": "video",
                        "asset_id": asset_path,
                        "source_asset_id": "asset_old",
                        "source_start_sec": 0.0,
                        "source_end_sec": 3.0,
                        "source_offset_sec": 0.0,
                        "start_sec": 0.0,
                        "duration_sec": 3.0,
                        "speed": 1.0,
                        "metadata": {
                            "actual_window_id": "win_old",
                            "locks": dict(clip_locks or {}),
                        },
                    },
                    {
                        "id": "c_vid_2",
                        "kind": "video",
                        "asset_id": "raw_keep.mp4",
                        "start_sec": 3.0,
                        "duration_sec": 3.0,
                        "speed": 1.0,
                        "transition_in": "fade",
                        "metadata": {},
                    },
                ],
            },
            {
                "id": "t_aud",
                "name": "音频轨",
                "kind": "audio",
                "locked": False,
                "clips": [
                    {"id": "c_aud_1", "kind": "audio", "asset_id": "voice.wav", "start_sec": 0.0, "duration_sec": 6.0}
                ],
            },
            {
                "id": "t_cap",
                "name": "字幕轨",
                "kind": "caption",
                "locked": False,
                "clips": [
                    {"id": "c_cap_1", "kind": "caption", "text": "不要删限制", "start_sec": 0.0, "duration_sec": 6.0}
                ],
            },
        ],
        "metadata": {},
    }


def test_rev02_replace_picture_only_diff_cancel_apply_and_stable_undo(tmp_path: Path, monkeypatch) -> None:
    from clipwright.services import versioning as ver_mod

    monkeypatch.setattr(ver_mod, "VERSIONS_DIR", tmp_path / "versions")
    mgr = ProjectManager(projects_dir=tmp_path / "projects")
    proj = mgr.create(name="防抖评测", timeline=_sample_timeline())
    pid = proj["id"]
    assert proj["revision"] == 1

    # 1) 创建提案只看差异，绝不改动原项目
    prop_cancel = ep.create_proposal(
        mgr,
        pid,
        base_revision=1,
        target_clip_ids=["c_vid_1"],
        replacement={"asset_id": "asset_new", "window_id": "win_new", "source_in_sec": 42.5, "source_out_sec": 45.5},
    )
    assert prop_cancel["conflicts"] == []
    assert prop_cancel["diff"]["audio_affected"] is False
    assert prop_cancel["diff"]["captions_affected"] is False
    assert prop_cancel["diff"]["duration_delta_sec"] == 0.0
    assert len(prop_cancel["diff"]["adjacent_transitions"]) == 1
    assert mgr.revision_of(pid) == 1

    # 2) 取消幂等且不写时间线
    c1 = ep.cancel_proposal(mgr, pid, prop_cancel["proposal_id"])
    c2 = ep.cancel_proposal(mgr, pid, prop_cancel["proposal_id"])
    assert c1["status"] == "cancelled" and c2["status"] == "cancelled"
    assert mgr.revision_of(pid) == 1

    # 3) 创建并应用正式替换提案
    prop = ep.create_proposal(
        mgr,
        pid,
        base_revision=1,
        target_clip_ids=["c_vid_1"],
        replacement={"asset_id": "asset_new", "window_id": "win_new", "source_in_sec": 42.5, "source_out_sec": 45.5},
    )
    receipt = ep.apply_proposal(mgr, pid, prop["proposal_id"], base_revision=1, idempotency_key="idem_apply_1")
    assert receipt["status"] == "applied"
    assert receipt["applied_revision"] == 2
    assert receipt["pre_apply_version_id"].startswith("v_")

    after = mgr.load(pid)
    assert after is not None and after["revision"] == 2
    v_clip = after["timeline"]["tracks"][0]["clips"][0]
    assert v_clip["source_asset_id"] == "asset_new"
    assert v_clip["source_start_sec"] == 42.5
    assert v_clip["source_offset_sec"] == 42.5
    assert v_clip["metadata"]["actual_window_id"] == "win_new"
    # 音轨、字幕与未选片段毫发无损
    assert after["timeline"]["tracks"][1]["clips"][0]["asset_id"] == "voice.wav"
    assert after["timeline"]["tracks"][2]["clips"][0]["text"] == "不要删限制"
    assert after["timeline"]["tracks"][0]["clips"][1]["asset_id"] == "raw_keep.mp4"

    # 4) 即使版本列表之后插入额外快照改变位置索引，按稳定 version_id 仍能精确撤销
    vm = VersionManager(pid)
    vm.snapshot({"tracks": []}, label="extra_shift")
    undo_rcpt = ep.undo_proposal(
        mgr, pid, prop["proposal_id"], current_revision=2, idempotency_key="idem_undo_1", version_manager=vm,
    )
    assert undo_rcpt["status"] == "undone"
    assert undo_rcpt["restored_version_id"] == receipt["pre_apply_version_id"]
    restored = mgr.load(pid)
    assert restored is not None and restored["revision"] == 3
    assert restored["timeline"]["tracks"][0]["clips"][0]["source_asset_id"] == "asset_old"


def test_rev02_locks_and_too_short_conflicts_block_apply(tmp_path: Path, monkeypatch) -> None:
    from clipwright.services import versioning as ver_mod

    monkeypatch.setattr(ver_mod, "VERSIONS_DIR", tmp_path / "versions")
    mgr = ProjectManager(projects_dir=tmp_path / "projects")

    # 轨道锁
    p_track = mgr.create(name="track_lock", timeline=_sample_timeline(locked_track=True))
    pr1 = ep.create_proposal(mgr, p_track["id"], base_revision=1, target_clip_ids=["c_vid_1"], replacement={"asset_id": "x"})
    assert any(c["code"] == "track_locked" for c in pr1["conflicts"])
    with pytest.raises(ep.ProposalConflictError) as exc1:
        ep.apply_proposal(mgr, p_track["id"], pr1["proposal_id"], base_revision=1, idempotency_key="k1")
    assert exc1.value.code == "unresolved_conflicts"

    # 片段素材锁 + 备选过短
    p_clip = mgr.create(name="clip_lock", timeline=_sample_timeline(clip_locks={"lock_asset": True}))
    pr2 = ep.create_proposal(mgr, p_clip["id"], base_revision=1, target_clip_ids=["c_vid_1"], replacement={"asset_id": "y"})
    assert any(c["code"] == "lock_asset" for c in pr2["conflicts"])

    p_short = mgr.create(name="short", timeline=_sample_timeline())
    pr3 = ep.create_proposal(
        mgr, p_short["id"], base_revision=1, target_clip_ids=["c_vid_1"],
        replacement={"asset_id": "z", "source_in_sec": 1.0, "source_out_sec": 2.0},  # 仅 1s < 3s
    )
    assert any(c["code"] == "too_short" for c in pr3["conflicts"])


def test_rev03_stale_apply_idempotency_and_subsequent_edit_undo_guard(tmp_path: Path, monkeypatch) -> None:
    from clipwright.services import versioning as ver_mod

    monkeypatch.setattr(ver_mod, "VERSIONS_DIR", tmp_path / "versions")
    mgr = ProjectManager(projects_dir=tmp_path / "projects")
    rep_file = tmp_path / "rep.mp4"
    rep_file.write_bytes(b"video")

    proj = mgr.create(name="concurrency", timeline=_sample_timeline())
    pid = proj["id"]

    # A) 预览期间发生手改（revision 1 -> 2）→ 旧提案应用返回 409 revision_mismatch
    prop_stale = ep.create_proposal(
        mgr, pid, base_revision=1, target_clip_ids=["c_vid_1"],
        replacement={"asset_id": "rep1", "local_path": str(rep_file)},
    )
    mgr.save(pid, {"name": "用户刚改名"}, expect_revision=1)
    assert mgr.revision_of(pid) == 2

    with pytest.raises(ProjectRevisionConflict):
        mgr.save(pid, {"name": "过期写"}, expect_revision=1)

    with pytest.raises(ep.ProposalConflictError) as exc_stale:
        ep.apply_proposal(mgr, pid, prop_stale["proposal_id"], base_revision=1, idempotency_key="k_stale")
    assert exc_stale.value.code == "revision_mismatch"

    # B) 预览期间替换素材文件被删 → 依赖摘要失效，拒绝应用
    prop_dep = ep.create_proposal(
        mgr, pid, base_revision=2, target_clip_ids=["c_vid_1"],
        replacement={"asset_id": "rep2", "local_path": str(rep_file)},
    )
    rep_file.unlink()
    with pytest.raises(ep.ProposalConflictError) as exc_dep:
        ep.apply_proposal(mgr, pid, prop_dep["proposal_id"], base_revision=2, idempotency_key="k_dep")
    assert exc_dep.value.code == "dependency_changed"

    # C) 幂等重放与异参冲突 + 后续手改阻止撤销覆盖新稿
    prop_ok = ep.create_proposal(
        mgr, pid, base_revision=2, target_clip_ids=["c_vid_1"],
        replacement={"asset_id": "rep3"},
    )
    r1 = ep.apply_proposal(mgr, pid, prop_ok["proposal_id"], base_revision=2, idempotency_key="k_idem")
    r2 = ep.apply_proposal(mgr, pid, prop_ok["proposal_id"], base_revision=2, idempotency_key="k_idem")
    assert r1 == r2 and mgr.revision_of(pid) == 3

    with pytest.raises(ep.ProposalConflictError) as exc_param:
        ep.apply_proposal(mgr, pid, prop_ok["proposal_id"], base_revision=99, idempotency_key="k_idem")
    assert exc_param.value.code == "idempotency_param_mismatch"

    # 应用后用户再次手改（r3 -> r4）→ undo 必须拒绝，保留用户新稿
    mgr.save(pid, {"name": "应用后用户又手改"}, expect_revision=3)
    with pytest.raises(ep.ProposalConflictError) as exc_undo:
        ep.undo_proposal(mgr, pid, prop_ok["proposal_id"], current_revision=4, idempotency_key="k_undo_fail")
    assert exc_undo.value.code == "subsequent_edits_exist"
    assert mgr.load(pid)["name"] == "应用后用户又手改"


def test_rev04_real_ffmpeg_exported_qa_distinguishes_faults_and_intent(tmp_path: Path) -> None:
    # 0..2s 全黑，2..4s 蓝色（带音频脉冲）
    vid = generate_color_segment_video(
        tmp_path / "export_check.mp4",
        segments=[("black", 2.0), ("blue", 2.0)],
        fps=24,
        audio_pulse_at_sec=2.5,
    )

    # 1) 未声明 intentional_black → 检出 unexpected_black_frame，交付状态 failed
    tl_fault = {
        "tracks": [
            {
                "kind": "video",
                "clips": [
                    {"id": "c_black", "kind": "video", "start_sec": 0.0, "duration_sec": 1.0, "metadata": {}},
                ],
            }
        ]
    }
    res_fault = verify_exported_timeline(str(vid), tl_fault)
    assert res_fault["delivery_status"] == "failed"
    assert any(i["kind"] == "unexpected_black_frame" for i in res_fault["issues"])

    # 2) 显式标记 intentional_black + allow_static_clip → 交付状态 verified
    tl_intent = {
        "tracks": [
            {
                "kind": "video",
                "clips": [
                    {
                        "id": "c_black_ok",
                        "kind": "video",
                        "start_sec": 0.0,
                        "duration_sec": 1.0,
                        "metadata": {"intentional_black": True, "allow_static_clip": True},
                    },
                    {
                        "id": "c_blue_ok",
                        "kind": "video",
                        "start_sec": 2.0,
                        "duration_sec": 1.6,
                        "metadata": {"allow_static_clip": True, "expect_audio": True},
                    },
                ],
            }
        ]
    }
    res_ok = verify_exported_timeline(str(vid), tl_intent)
    assert res_ok["delivery_status"] == "verified"
    assert res_ok["checked_clips"] == 2

    # 3) 存在未解缺口时标为 needs_material（独立于任务终态）
    res_gap = verify_exported_timeline(str(vid), tl_intent, unresolved_gaps=[{"need_id": "n_ctrl"}])
    assert res_gap["delivery_status"] == "needs_material"

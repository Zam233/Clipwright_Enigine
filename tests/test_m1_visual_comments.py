"""M1-BE-1 / M1-BE-2 / M1-BE-3 单元测试：幕归属、预览框选批注与上下文多模态注入。"""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from clipwright.api import requirements as req_api
from clipwright.api import workspace as ws_api
from clipwright.schema.timeline import Clip, Timeline, TimelineSceneSpan, Track
from clipwright.schema.visual_comment import NormalizedBBox, VisualComment
from clipwright.services import context_loader
from clipwright.services import visual_comment_service as vc_svc
from clipwright.services.timeline_finalize import assign_scene_spans
from clipwright.services.workspace import ensure_workspace


def test_timeline_scene_id_and_backward_compat():
    # 老时间线不含 scene_id / scenes 时零破坏反序列化
    legacy = {
        "id": "tl_old",
        "tracks": [
            {
                "id": "t1",
                "kind": "video",
                "index": 0,
                "clips": [
                    {"id": "c1", "kind": "video", "asset_id": "a1", "track_id": "t1", "start_sec": 0.0, "duration_sec": 4.0},
                    {"id": "c2", "kind": "video", "asset_id": "a2", "track_id": "t1", "start_sec": 5.0, "duration_sec": 4.0},
                ],
            }
        ],
    }
    tl = Timeline.model_validate(legacy)
    assert tl.scenes == []
    assert tl.tracks[0].clips[0].scene_id is None

    # assign_scene_spans 按时间中点回填 clip.scene_id 并构建 scenes[]
    plan = {
        "scenes": [
            {"scene_id": "A01", "title": "开场", "start_sec": 0.0, "end_sec": 4.5, "shot_count": 3},
            {"scene_id": "A02", "title": "主体", "start_sec": 4.5, "end_sec": 10.0, "shot_count": 5},
        ]
    }
    enriched = assign_scene_spans(legacy, plan)
    tl2 = Timeline.model_validate(enriched)
    assert [s.scene_id for s in tl2.scenes] == ["A01", "A02"]
    assert tl2.tracks[0].clips[0].scene_id == "A01"
    assert tl2.tracks[0].clips[1].scene_id == "A02"


def test_normalized_bbox_validation():
    ok = NormalizedBBox(x=0.1, y=0.2, w=0.5, h=0.3)
    assert ok.w == 0.5
    with pytest.raises(ValueError):
        NormalizedBBox(x=0.8, y=0.1, w=0.3, h=0.2)
    with pytest.raises(ValueError):
        NormalizedBBox(x=0.1, y=0.9, w=0.2, h=0.2)


def test_visual_comment_path_traversal_rejected(tmp_path, monkeypatch):
    monkeypatch.setattr("clipwright.config.settings.workspace_dir", str(tmp_path))
    ensure_workspace("proj_vc_sec", name="proj_vc_sec")

    bad = VisualComment(
        project_id="proj_vc_sec",
        session_id="sess_sec",
        time_sec=12.0,
        bbox=NormalizedBBox(x=0.1, y=0.1, w=0.2, h=0.2),
        comment="越权路径测试",
        annotated_frame_path="../../etc/passwd",
    )
    with pytest.raises(ValueError):
        vc_svc.upsert_batch("sess_sec", [bad], project_id="proj_vc_sec")

    bad_abs = bad.model_copy(update={"annotated_frame_path": "/tmp/evil.png"})
    with pytest.raises(ValueError):
        vc_svc.upsert_batch("sess_sec", [bad_abs], project_id="proj_vc_sec")


def test_workspace_annotation_frame_upload_and_batch_materials(tmp_path, monkeypatch):
    monkeypatch.setattr("clipwright.config.settings.workspace_dir", str(tmp_path))
    ws, _ = ensure_workspace("proj_ws1", name="proj_ws1")

    app = FastAPI()
    app.include_router(ws_api.router)
    client = TestClient(app)

    fake_jpg = b"\xff\xd8\xff\xe0" + b"0" * 64
    resp = client.post(
        "/api/workspace/proj_ws1/annotations/frame",
        data={"comment_id": "vc_demo_01"},
        files={
            "annotated_frame": ("full.jpg", fake_jpg, "image/jpeg"),
            "crop_frame": ("crop.png", b"\x89PNG\r\n\x1a\n" + b"1" * 32, "image/png"),
        },
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["annotated_frame_path"] == "materials/annotations/vc_demo_01_full.jpg"
    assert body["crop_frame_path"] == "materials/annotations/vc_demo_01_crop.png"
    assert (ws.dirs().root / body["annotated_frame_path"]).is_file()
    assert (ws.dirs().root / body["crop_frame_path"]).is_file()

    # 批量上传素材接口持久化不删盘
    resp2 = client.post(
        "/api/workspace/proj_ws1/materials/batch",
        data={"subdir": "user_uploads"},
        files=[
            ("files", ("meme1.jpg", fake_jpg, "image/jpeg")),
            ("files", ("meme2.png", b"\x89PNG\r\n\x1a\n" + b"2" * 32, "image/png")),
        ],
    )
    assert resp2.status_code == 200, resp2.text
    b2 = resp2.json()
    assert b2["count"] == 2
    for rel in b2["paths"]:
        assert rel.startswith("materials/user_uploads/")
        assert (ws.dirs().root / rel).is_file()


def test_requirements_comments_crud_and_context_loader(tmp_path, monkeypatch):
    monkeypatch.setattr("clipwright.config.settings.workspace_dir", str(tmp_path))
    ws, _ = ensure_workspace("proj_ctx1", name="proj_ctx1")
    ann_dir = ws.dirs().materials / "annotations"
    ann_dir.mkdir(parents=True, exist_ok=True)
    (ann_dir / "vc_01_full.jpg").write_bytes(b"\xff\xd8\xff\xe0data")
    (ann_dir / "vc_01_crop.jpg").write_bytes(b"\xff\xd8\xff\xe0crop")

    app = FastAPI()
    app.include_router(req_api.router)
    client = TestClient(app)

    payload = {
        "project_id": "proj_ctx1",
        "trigger_agent": False,
        "comments": [
            {
                "comment_id": "vc_01",
                "time_sec": 531.2,
                "timecode": "08:51.20",
                "scene_id": "A08",
                "target_clip_ids": ["clip_quote_08"],
                "bbox": {"x": 0.14, "y": 0.28, "w": 0.62, "h": 0.34},
                "comment": "引文卡多了 \\n，拆成正常两行",
                "annotated_frame_path": "materials/annotations/vc_01_full.jpg",
                "crop_frame_path": "materials/annotations/vc_01_crop.jpg",
            }
        ],
    }
    r_post = client.post("/api/requirements/sess_ctx1/comments", json=payload)
    assert r_post.status_code == 200, r_post.text
    assert r_post.json()["count"] == 1

    r_get = client.get("/api/requirements/sess_ctx1/comments", params={"project_id": "proj_ctx1"})
    assert r_get.status_code == 200
    assert r_get.json()["comments"][0]["status"] == "submitted"

    r_patch = client.patch(
        "/api/requirements/sess_ctx1/comments/vc_01",
        json={"project_id": "proj_ctx1", "status": "resolved", "resolution_note": "已去除 \\n"},
    )
    assert r_patch.status_code == 200
    assert r_patch.json()["comment"]["status"] == "resolved"

    # 验证 context_loader 以最高优先级注入批注与多模态帧图附件
    tl = Timeline(
        id="tl_1",
        scenes=[TimelineSceneSpan(scene_id="A08", act_index=7, title="巴赫金引文", start_sec=520.0, end_sec=560.0)],
        tracks=[
            Track(
                id="t_text",
                name="文字",
                kind="text",
                index=0,
                clips=[
                    Clip(
                        id="clip_quote_08",
                        kind="text",
                        asset_id="",
                        track_id="t_text",
                        scene_id="A08",
                        start_sec=528.0,
                        duration_sec=8.0,
                        text="降格\\n：把一切高尚的",
                    )
                ],
            )
        ],
    ).model_dump(mode="json")

    fake_task = SimpleNamespace(
        id="task_vc_test",
        request=SimpleNamespace(
            topic="测试视频",
            extra={
                "workspace_root": str(ws.dirs().root),
                "user_instruction": "按批注修一下第8幕",
                "visual_comments": r_get.json()["comments"],
                "timeline": tl,
            },
        ),
    )
    loaded = context_loader.load(fake_task)
    assert "预览框选批注" in loaded["text"]
    assert "clip_quote_08" in loaded["text"]
    assert "巴赫金引文" in loaded["text"]
    assert len(loaded["attachments"]) == 2
    assert all(a["exists"] for a in loaded["attachments"])

    r_del = client.delete("/api/requirements/sess_ctx1/comments/vc_01", params={"project_id": "proj_ctx1"})
    assert r_del.status_code == 200
    assert r_del.json()["deleted"] is True

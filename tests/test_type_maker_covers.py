"""视频类型展示元数据（tags / cover_url / sort_order）与封面分发 API 单测。"""

from __future__ import annotations

from pathlib import Path

from fastapi import FastAPI
from fastapi.testclient import TestClient

from clipwright.api import type_maker as tm_api
from clipwright.category import (
    CategoryRegistry,
    CinematicStoryPlugin,
    DigitalReviewPlugin,
    ExplainerAnimationPlugin,
    KichikuFastcutPlugin,
    KnowledgeLongformPlugin,
    LyricMvPlugin,
    TalkingHeadPlugin,
    VlogDailyPlugin,
)
from plugins.gaming_category.main import GamingCategoryPlugin
from plugins.news_category.main import NewsCategoryPlugin
from plugins.shortform_category.main import ShortformCategoryPlugin
from plugins.tutorial_category.main import TutorialCategoryPlugin


def _build_client(monkeypatch, tmp_path: Path) -> TestClient:
    CategoryRegistry.clear()
    for plugin in (
        KnowledgeLongformPlugin(),
        TalkingHeadPlugin(),
        CinematicStoryPlugin(),
        ExplainerAnimationPlugin(),
        DigitalReviewPlugin(),
        LyricMvPlugin(),
        VlogDailyPlugin(),
        KichikuFastcutPlugin(),
    ):
        CategoryRegistry.register(plugin, builtin=True)

    for plugin in (
        GamingCategoryPlugin(),
        TutorialCategoryPlugin(),
        NewsCategoryPlugin(),
        ShortformCategoryPlugin(),
    ):
        CategoryRegistry.register(plugin)

    monkeypatch.setattr(tm_api, "_USER_TYPES_DIR", tmp_path / "user_types")
    monkeypatch.setattr(tm_api, "_USER_COVERS_DIR", tmp_path / "user_types" / "covers")

    app = FastAPI()
    app.include_router(tm_api.router)
    return TestClient(app)


def test_list_types_returns_all_12_types_with_tags_and_covers(monkeypatch, tmp_path: Path) -> None:
    client = _build_client(monkeypatch, tmp_path)
    resp = client.get("/api/type-maker/list")
    assert resp.status_code == 200
    items = resp.json()

    expected_order = [
        "knowledge_longform",
        "talking_head",
        "cinematic_story",
        "explainer_animation",
        "digital_review",
        "lyric_mv",
        "vlog_daily",
        "kichiku_fastcut",
        "gaming_category",
        "tutorial_category",
        "news_category",
        "shortform_category",
    ]
    assert [it["id"] for it in items] == expected_order

    for it in items:
        assert it["name"], f"{it['id']} missing display name"
        assert it["description"], f"{it['id']} missing description"
        assert len(it["tags"]) >= 2, f"{it['id']} missing tags"
        assert it["cover_url"] == f"/api/type-maker/covers/{it['id']}"

        cover_resp = client.get(it["cover_url"])
        assert cover_resp.status_code == 200, f"cover fetch failed for {it['id']}"
        assert cover_resp.headers["content-type"].startswith("image/")
        assert len(cover_resp.content) > 1000


def test_builtin_flag_accurate_for_lyric_mv_and_new_types(
    monkeypatch, tmp_path: Path,
) -> None:
    client = _build_client(monkeypatch, tmp_path)
    items = {it["id"]: it for it in client.get("/api/type-maker/list").json()}
    assert items["lyric_mv"]["builtin"] is True
    assert items["talking_head"]["builtin"] is True
    assert items["cinematic_story"]["builtin"] is True
    assert items["explainer_animation"]["builtin"] is True
    assert items["gaming_category"]["builtin"] is False


def test_upload_custom_cover_overrides_and_serves(monkeypatch, tmp_path: Path) -> None:
    client = _build_client(monkeypatch, tmp_path)
    fake_png = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64
    up = client.post(
        "/api/type-maker/talking_head/cover",
        files={"file": ("custom.png", fake_png, "image/png")},
    )
    assert up.status_code == 200
    assert up.json()["cover_url"].startswith("/api/type-maker/covers/talking_head")

    got = client.get("/api/type-maker/covers/talking_head")
    assert got.status_code == 200
    assert got.content == fake_png


def test_cover_endpoint_rejects_traversal_and_missing(monkeypatch, tmp_path: Path) -> None:
    client = _build_client(monkeypatch, tmp_path)
    assert client.get("/api/type-maker/covers/not_exists_type").status_code == 404
    assert client.get("/api/type-maker/covers/..%2Fsecret").status_code in (400, 404)

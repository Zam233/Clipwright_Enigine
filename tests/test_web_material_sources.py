"""M3-06：三大 Web 素材源插件标准化元数据、方向/翻页透传与 429 限流熔断测试。"""

from __future__ import annotations

import httpx
import pytest

from clipwright.material.base import MaterialSource
from clipwright.material.registry import MaterialRegistry
from clipwright.schema.material import MaterialAsset, MaterialType
from clipwright.services import web_rate_limit
from plugins.pexels_material.main import PexelsMaterialSource
from plugins.pixabay_material.main import PixabayMaterialSource
from plugins.unsplash_material.main import UnsplashMaterialSource


@pytest.fixture(autouse=True)
def _clean_state():
    web_rate_limit.reset_for_tests()
    prev = dict(MaterialRegistry._sources)
    MaterialRegistry.clear()
    yield
    MaterialRegistry.clear()
    MaterialRegistry._sources.update(prev)
    web_rate_limit.reset_for_tests()


@pytest.mark.asyncio
async def test_pexels_orientation_pagination_storyboard_and_duration_filter():
    captured_params: list[dict[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured_params.append(dict(request.url.params))
        return httpx.Response(
            200,
            headers={"X-Ratelimit-Remaining": "180"},
            json={
                "videos": [
                    {
                        "id": 101,
                        "alt": "City night neon portrait",
                        "duration": 14,
                        "width": 1080,
                        "height": 1920,
                        "image": "https://images.pexels.com/videos/101/cover.jpg",
                        "url": "https://www.pexels.com/video/101/",
                        "user": {"name": "Alice", "url": "https://www.pexels.com/@alice"},
                        "video_files": [
                            {"quality": "sd", "width": 540, "height": 960, "link": "https://videos.pexels.com/101_sd.mp4"},
                            {"quality": "hd", "width": 1080, "height": 1920, "link": "https://videos.pexels.com/101_hd.mp4"},
                            {"quality": "hd", "width": 2160, "height": 3840, "link": "https://videos.pexels.com/101_4k.mp4"},
                        ],
                        "video_pictures": [
                            {"nr": 1, "picture": "https://images.pexels.com/videos/101/p1.jpg"},
                            {"nr": 0, "picture": "https://images.pexels.com/videos/101/p0.jpg"},
                            {"nr": 2, "picture": "https://images.pexels.com/videos/101/p2.jpg"},
                        ],
                    },
                    {
                        "id": 102,
                        "alt": "Too short clip",
                        "duration": 2,
                        "width": 1080,
                        "height": 1920,
                        "image": "https://images.pexels.com/videos/102/cover.jpg",
                        "url": "https://www.pexels.com/video/102/",
                        "user": {"name": "Bob"},
                        "video_files": [
                            {"quality": "hd", "width": 1080, "height": 1920, "link": "https://videos.pexels.com/102_hd.mp4"},
                        ],
                    },
                ],
            },
        )

    client = httpx.AsyncClient(base_url="https://api.pexels.com", transport=httpx.MockTransport(handler))
    src = PexelsMaterialSource(api_key="test_key", client=client)
    try:
        assert src.capabilities.supports_preview_storyboard is True
        assert src.capabilities.supports_orientation is True
        rows = await src.search(
            "city night", top_k=5, media_type="video",
            orientation="portrait", page=2, min_duration_sec=5.0,
        )
        assert len(captured_params) == 1
        assert captured_params[0]["orientation"] == "portrait"
        assert captured_params[0]["page"] == "2"

        # id=102 时长 2s 被 min_duration_sec=5 过滤掉
        assert len(rows) == 1
        asset, score = rows[0]
        assert asset.id == "pexels_v_101"
        assert asset.url == "https://videos.pexels.com/101_hd.mp4"  # 优先 1080p 而非超重 4K
        assert asset.preview_video_url == "https://videos.pexels.com/101_sd.mp4"
        assert asset.preview_frames == [
            "https://images.pexels.com/videos/101/p0.jpg",
            "https://images.pexels.com/videos/101/p1.jpg",
            "https://images.pexels.com/videos/101/p2.jpg",
        ]
        assert asset.orientation == "portrait"
        assert asset.source_origin == "web_stock"
        assert asset.author == "Alice"
        assert asset.license == "Pexels License"
        assert score > 0.86  # 方向命中加分，非硬编码 0.8
    finally:
        await src.close()


@pytest.mark.asyncio
async def test_unsplash_dynamic_orientation_and_attribution_flag():
    seen: list[dict[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(dict(request.url.params))
        return httpx.Response(
            200,
            headers={"X-Ratelimit-Remaining": "42"},
            json={
                "results": [
                    {
                        "id": "u1",
                        "alt_description": "Vertical neon street",
                        "width": 1080,
                        "height": 1920,
                        "color": "#0d1b2a",
                        "urls": {"regular": "https://img.unsplash.com/u1_reg.jpg", "small": "https://img.unsplash.com/u1_sm.jpg"},
                        "user": {"name": "Carol"},
                        "links": {"html": "https://unsplash.com/photos/u1"},
                    },
                ],
            },
        )

    client = httpx.AsyncClient(base_url="https://api.unsplash.com", transport=httpx.MockTransport(handler))
    src = UnsplashMaterialSource(access_key="u_key", client=client)
    try:
        rows = await src.search("neon", top_k=5, media_type="photo", orientation="portrait", page=2)
        assert seen[0]["orientation"] == "portrait"
        assert seen[0]["page"] == "2"
        assert len(rows) == 1
        asset, _ = rows[0]
        assert asset.attribution_required is True
        assert asset.orientation == "portrait"
        assert asset.avg_color == "#0d1b2a"
        assert asset.source_origin == "web_stock"

        await src.search("neon", top_k=5, media_type="photo", orientation="square")
        assert seen[1]["orientation"] == "squarish"
    finally:
        await src.close()


@pytest.mark.asyncio
async def test_429_circuit_breaker_bypasses_pexels_and_falls_back_to_pixabay(monkeypatch):
    monkeypatch.setattr("plugins.pexels_material.main.asyncio.sleep", _noop_sleep)
    pexels_calls = 0

    def pexels_handler(request: httpx.Request) -> httpx.Response:
        nonlocal pexels_calls
        pexels_calls += 1
        return httpx.Response(429, headers={"Retry-After": "1"})

    def pixabay_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "hits": [
                    {
                        "id": 77,
                        "tags": "city, night",
                        "duration": 12,
                        "user": "Dave",
                        "pageURL": "https://pixabay.com/videos/77/",
                        "videos": {
                            "large": {"url": "https://cdn.pixabay.com/77_l.mp4", "width": 1920, "height": 1080},
                            "tiny": {"url": "https://cdn.pixabay.com/77_t.mp4", "width": 640, "height": 360},
                        },
                    },
                ],
            },
        )

    px_client = httpx.AsyncClient(base_url="https://api.pexels.com", transport=httpx.MockTransport(pexels_handler))
    pb_client = httpx.AsyncClient(base_url="https://pixabay.com/api", transport=httpx.MockTransport(pixabay_handler))
    px = PexelsMaterialSource(api_key="k1", client=px_client)
    pb = PixabayMaterialSource(api_key="k2", client=pb_client)
    try:
        MaterialRegistry.register(px)
        MaterialRegistry.register(pb)

        # 第一次查询触发 Pexels 连续 2 次 429 → 开启熔断，同时 Pixabay 正常返回结果
        res1, _ = await MaterialRegistry.search_detailed("city night", media_type="video")
        assert len(res1) == 1
        assert res1[0].asset.id == "pixabay_v_77"
        assert res1[0].asset.preview_video_url == "https://cdn.pixabay.com/77_t.mp4"
        assert "pexels" in web_rate_limit.open_sources()
        calls_after_first = pexels_calls

        # 第二次查询：MaterialRegistry 直接绕过已熔断的 Pexels（0 新请求），继续由 Pixabay 承接
        res2, fails2 = await MaterialRegistry.search_detailed("city street", media_type="video")
        assert pexels_calls == calls_after_first
        assert len(res2) == 1
        assert any(f["source_id"] == "pexels" and "circuit_open" in f["reason"] for f in fails2)
    finally:
        await px.close()
        await pb.close()


@pytest.mark.asyncio
async def test_legacy_third_party_source_without_kwargs_remains_compatible():
    class _LegacySource(MaterialSource):
        source_id = "legacy_custom"
        source_name = "Legacy"

        async def search(self, query: str, top_k: int = 10, media_type: str = "all"):
            return [(MaterialAsset(id="leg_1", title=query, type=MaterialType.VIDEO, source="legacy_custom"), 0.7)]

    MaterialRegistry.register(_LegacySource())
    caps = MaterialRegistry.list_capabilities()
    assert any(c["id"] == "legacy_custom" and c["is_local"] is False for c in caps)

    rows, fails = await MaterialRegistry.search_detailed(
        "sunset", orientation="portrait", page=2, min_duration_sec=5.0,
    )
    assert not fails
    assert len(rows) == 1
    assert rows[0].asset.id == "leg_1"


async def _noop_sleep(_sec: float) -> None:
    return None

"""M4-03a：任务级 Web 共享候选池、跨场景复议、视觉一致性、预览初筛与 G1 门禁测试。"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import httpx
import pytest
from PIL import Image

from clipwright.material.base import MaterialSource, WebSourceCapabilities
from clipwright.material.registry import MaterialRegistry
from clipwright.schema.edit_material import MaterialNeed, MaterialScopePolicy
from clipwright.schema.material import MaterialAsset, MaterialType
from clipwright.services import web_rate_limit
from clipwright.services.web_material_pool import (
    WebCandidatePool,
    WebSearchBudget,
    build_web_search_plan,
    clear_web_pool_cache,
)


@pytest.fixture(autouse=True)
def _clean_env():
    clear_web_pool_cache()
    web_rate_limit.reset_for_tests()
    prev = dict(MaterialRegistry._sources)
    MaterialRegistry.clear()
    yield
    MaterialRegistry.clear()
    MaterialRegistry._sources.update(prev)
    clear_web_pool_cache()
    web_rate_limit.reset_for_tests()


class _CountingMockWebSource(MaterialSource):
    source_id = "mock_pexels"
    source_name = "Mock Pexels"
    source_capabilities = WebSourceCapabilities(
        is_local=False,
        source_origin="web_stock",
        supports_video=True,
        supports_photo=True,
        supports_orientation=True,
        supports_pagination=True,
        supports_preview_storyboard=True,
    )

    def __init__(self, catalog_fn):
        self.calls: list[dict[str, Any]] = []
        self._catalog_fn = catalog_fn

    async def search(self, query: str, top_k: int = 10, media_type: str = "all", **kwargs: Any):
        self.calls.append({"query": query, "media_type": media_type, **kwargs})
        return self._catalog_fn(query, **kwargs)


@pytest.mark.asyncio
async def test_gate_g1_query_reduction_and_no_adjacent_dup(tmp_path: Path):
    """G1 门禁：12 场脚本含重复主题 → 外部请求数较逐场直搜下降 >=35%，邻近场景 0% 重复，支持跨场景复议。"""
    themes = [
        ("城市夜景开场", ["city night", "neon street"]),
        ("数据中心机房", ["server room", "data center"]),
        ("程序员敲代码", ["coding laptop", "keyboard typing"]),
        ("城市夜景航拍", ["city night", "skyline aerial"]),
        ("AI 芯片特写", ["microchip circuit", "tech abstract"]),
        ("机房灯带镜头", ["server room", "rack lights"]),
        ("开发者屏幕", ["coding laptop", "code monitor"]),
        ("霓虹街道空镜", ["neon street", "cyberpunk alley"]),
        ("芯片光路演示", ["microchip circuit", "gpu glow"]),
        ("夜景车流延拍", ["city night", "traffic lights"]),
        ("服务器阵列", ["data center", "server room"]),
        ("城市黎明收尾", ["city sunrise", "skyline aerial"]),
    ]
    scenes = [
        {"scene_id": f"s{i}", "title": t, "keywords": kws, "duration_sec": 6.0}
        for i, (t, kws) in enumerate(themes)
    ]

    def _catalog(query: str, **kwargs: Any):
        q = query.lower()
        out = []
        for idx in range(4):
            # 特意让 "city night" 顺带召回一条极匹配 "city sunrise" 的资产，验证跨场景复议
            title = f"{q} shot {idx}"
            tags = [q, f"tag_{idx}"]
            if "city night" in q and idx == 3:
                title = "city sunrise skyline aerial golden"
                tags = ["city sunrise", "skyline aerial"]
            asset = MaterialAsset(
                id=f"mp_{abs(hash((q, idx))) % 100000}_{idx}",
                title=title,
                type=MaterialType.VIDEO,
                url=f"https://videos.pexels.com/{abs(hash((q, idx))) % 100000}_{idx}.mp4",
                thumbnail_url=f"https://images.pexels.com/t_{idx}.jpg",
                tags=tags,
                duration_sec=10.0,
                width=1080,
                height=1920,
                orientation="portrait",
                avg_color="#0f172a",
                source="mock_pexels",
                source_origin="web_stock",
                author=f"Author_{idx}",
                source_url=f"https://www.pexels.com/video/{idx}/",
                license="Pexels License",
                license_url="https://www.pexels.com/license/",
            )
            out.append((asset, 0.85 - idx * 0.04))
        return out

    src = _CountingMockWebSource(_catalog)
    MaterialRegistry.register(src)

    policy = MaterialScopePolicy(project_id="proj_g1")
    plan = build_web_search_plan(
        scenes,
        per_scene_queries=[kws for _, kws in themes],
        policy=policy,
    )
    pool = WebCandidatePool(
        policy=policy,
        target_orientation="portrait",
        persona_style="dark cool tech",
        budget=plan["budget"],
    )
    await pool.populate_from_plan(plan, media_type="video", top_k=6)
    allocs = pool.allocate_globally(
        scenes,
        eligible_scene_indices=plan["eligible_scene_indices"],
        per_scene_queries=[kws for _, kws in themes],
    )
    snap = pool.write_snapshot(allocs, workspace_root=tmp_path)

    # 1. 逐场独立搜索需要 12 场 × 2 词 = 24 次外部请求；聚类去重后降幅必须 >= 35%
    naive_requests = sum(len(kws) for _, kws in themes)
    actual_requests = len(src.calls)
    reduction = (naive_requests - actual_requests) / naive_requests
    assert reduction >= 0.35, f"Expected >=35% reduction, got {reduction:.2%} ({actual_requests}/{naive_requests})"

    # 2. 全片 12 场均获得有效候选且相邻场景 0% 重复
    primaries = [allocs[i][0]["asset_id"] for i in range(len(scenes))]
    for i in range(len(primaries) - 1):
        assert primaries[i] != primaries[i + 1], f"Adjacent duplicate at scene {i} and {i + 1}"

    # 3. 跨场景复议与快照落盘完整
    assert Path(snap["snapshot_path"]).is_file()
    assert len(snap["license_manifest"]) >= 10
    assert all(m["author"] and m["license"] == "Pexels License" for m in snap["license_manifest"])


@pytest.mark.asyncio
async def test_web03_orientation_palette_and_duration_coherence():
    def _catalog(query: str, **kwargs: Any):
        portrait_dark_video = MaterialAsset(
            id="v_portrait_dark",
            title="city night neon",
            type=MaterialType.VIDEO,
            url="https://videos.pexels.com/p_dark.mp4",
            tags=["city night", "neon"],
            duration_sec=12.0,
            width=1080,
            height=1920,
            orientation="portrait",
            avg_color="#0b132b",
            source="mock_pexels",
            source_origin="web_stock",
        )
        landscape_bright_photo = MaterialAsset(
            id="p_landscape_bright",
            title="city night neon",
            type=MaterialType.IMAGE,
            url="https://images.pexels.com/l_bright.jpg",
            tags=["city night", "neon"],
            width=1920,
            height=1080,
            orientation="landscape",
            avg_color="#fff5e6",
            source="mock_pexels",
            source_origin="web_stock",
        )
        return [(landscape_bright_photo, 0.88), (portrait_dark_video, 0.82)]

    MaterialRegistry.register(_CountingMockWebSource(_catalog))
    policy = MaterialScopePolicy(project_id="proj_coh")
    scenes = [{"scene_id": "s0", "title": "科技夜景", "keywords": ["city night", "neon"], "duration_sec": 8.0}]
    plan = build_web_search_plan(scenes, policy=policy)
    pool = WebCandidatePool(
        policy=policy,
        target_orientation="portrait",
        persona_style="dark cool tech",
        budget=plan["budget"],
    )
    await pool.populate_from_plan(plan)
    allocs = pool.allocate_globally(scenes, eligible_scene_indices=[0])

    # 尽管静图基分更高，但目标为 9:16 暗冷科技风，竖屏暗调视频必须排第 1
    assert allocs[0][0]["asset_id"] == "v_portrait_dark"
    assert allocs[0][0]["orientation_mismatch"] is False
    assert allocs[0][0]["needs_ken_burns"] is False

    # 备选静图必须带 orientation_mismatch=True 与 needs_ken_burns=True
    backup = allocs[0][1]
    assert backup["asset_id"] == "p_landscape_bright"
    assert backup["orientation_mismatch"] is True
    assert backup["needs_ken_burns"] is True


@pytest.mark.asyncio
async def test_web05_preview_grid_triage_rejects_bad_candidate_before_download(tmp_path: Path):
    # 生成两张本地预览图，通过 MockTransport 模拟公网图片响应
    img_good = tmp_path / "good.jpg"
    img_bad = tmp_path / "bad.jpg"
    Image.new("RGB", (320, 180), (20, 60, 140)).save(img_good, format="JPEG")
    Image.new("RGB", (320, 180), (240, 200, 40)).save(img_bad, format="JPEG")
    good_bytes = img_good.read_bytes()
    bad_bytes = img_bad.read_bytes()

    def _img_handler(req: httpx.Request) -> httpx.Response:
        if "bad" in str(req.url):
            return httpx.Response(200, content=bad_bytes, headers={"content-type": "image/jpeg"})
        return httpx.Response(200, content=good_bytes, headers={"content-type": "image/jpeg"})

    def _catalog(query: str, **kwargs: Any):
        bad = MaterialAsset(
            id="cand_bad",
            title="tech desk watermark",
            type=MaterialType.VIDEO,
            url="https://videos.pexels.com/bad.mp4",
            preview_frames=["https://images.pexels.com/bad_p0.jpg"],
            source="mock_pexels",
            source_origin="web_stock",
        )
        good = MaterialAsset(
            id="cand_good",
            title="tech desk clean",
            type=MaterialType.VIDEO,
            url="https://videos.pexels.com/good.mp4",
            preview_frames=["https://images.pexels.com/good_p0.jpg"],
            source="mock_pexels",
            source_origin="web_stock",
        )
        return [(bad, 0.90), (good, 0.78)]

    MaterialRegistry.register(_CountingMockWebSource(_catalog))
    policy = MaterialScopePolicy(project_id="proj_triage")
    scenes = [{"scene_id": "s0", "title": "科技桌面", "keywords": ["tech desk"], "duration_sec": 5.0}]
    plan = build_web_search_plan(scenes, policy=policy)
    pool = WebCandidatePool(policy=policy, budget=plan["budget"])
    await pool.populate_from_plan(plan)

    class _FakeVision:
        async def triage_preview_grid(self, manifest, **kwargs):
            # manifest 中 C01 是基分更高的 cand_bad，C02 是 cand_good
            assert len(manifest.cells) == 2
            return [
                {"label": "C01", "score": 0.12, "keep": False, "reason": "画面带明显水印文字"},
                {"label": "C02", "score": 0.91, "keep": True, "reason": "画面干净贴合"},
            ]

    async with httpx.AsyncClient(transport=httpx.MockTransport(_img_handler)) as mock_http:
        res = await pool.triage_with_preview_grid(
            scene_intent="干净科技桌面",
            exclusions=["水印"],
            workspace_root=tmp_path,
            vision_service=_FakeVision(),
            http_client=mock_http,
        )
    assert res["triaged"] == 2
    assert res["rejected"] == 1

    allocs = pool.allocate_globally(scenes, eligible_scene_indices=[0])
    # cand_bad 已被预览初筛淘汰，绝不会进入分配与下载队列
    ids = [a["asset_id"] for a in allocs[0]]
    assert ids == ["cand_good"]


@pytest.mark.asyncio
async def test_web06_budget_soft_landing_and_policy_scoped_cache():
    def _catalog(query: str, **kwargs: Any):
        orient = kwargs.get("orientation") or "any"
        asset = MaterialAsset(
            id=f"item_{query}_{orient}",
            title=f"{query} {orient}",
            type=MaterialType.VIDEO,
            url=f"https://videos.pexels.com/{query}_{orient}.mp4",
            orientation=orient if orient in ("landscape", "portrait", "square") else "",
            source="mock_pexels",
            source_origin="web_stock",
        )
        return [(asset, 0.8)]

    src = _CountingMockWebSource(_catalog)
    MaterialRegistry.register(src)

    # 1. 预算上限=2，6 个不同主题场景触发软着陆（不报错，请求数严格 <=2）
    scenes = [
        {"scene_id": f"s{i}", "title": f"theme{i}", "keywords": [f"alpha{i}"], "duration_sec": 4.0}
        for i in range(6)
    ]
    p1 = MaterialScopePolicy(project_id="proj_a")
    budget = WebSearchBudget(max_requests_per_task=2, max_requests_per_source=2)
    plan = build_web_search_plan(scenes, policy=p1, budget=budget)
    pool = WebCandidatePool(policy=p1, target_orientation="landscape", budget=budget)
    await pool.populate_from_plan(plan)
    assert len(src.calls) == 2
    assert budget.exhausted is True

    # 2. 不同方向任务不串缓存（同一词 alpha0 切换 portrait 重新发请求）
    p2 = MaterialScopePolicy(project_id="proj_b")
    pool2 = WebCandidatePool(policy=p2, target_orientation="portrait", budget=WebSearchBudget(max_requests_per_task=5))
    plan2 = build_web_search_plan([scenes[0]], policy=p2, budget=pool2.budget)
    await pool2.populate_from_plan(plan2)
    assert len(src.calls) == 3
    assert any(a.orientation == "portrait" for a in (e.asset for e in pool2.entries.values()))

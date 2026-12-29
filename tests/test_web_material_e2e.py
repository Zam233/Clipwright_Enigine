"""M4-03b：MaterialAgent 端到端测试 —— G2 隐私/实证边界零违约、版权链与损坏 MP4 自动回退。"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

import pytest

from clipwright.agents.material_agent import MaterialAgent
from clipwright.material.base import MaterialSource, WebSourceCapabilities
from clipwright.material.registry import MaterialRegistry
from clipwright.schema.agent import AgentContext, MaterialInput
from clipwright.schema.edit_material import MaterialScopePolicy
from clipwright.schema.material import MaterialAsset, MaterialType
from clipwright.services import web_assets, web_rate_limit
from clipwright.services.web_material_pool import clear_web_pool_cache
from clipwright.tool.video import resolve_ffmpeg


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


class _FakeExternalStock(MaterialSource):
    source_id = "pexels"
    source_name = "Pexels 图库"
    source_capabilities = WebSourceCapabilities(
        is_local=False,
        source_origin="web_stock",
        supports_video=True,
        supports_photo=True,
        supports_orientation=True,
        supports_pagination=True,
        supports_preview_storyboard=True,
    )

    def __init__(self) -> None:
        self.calls: list[str] = []

    async def search(self, query: str, top_k: int = 10, media_type: str = "all", **kwargs: Any):
        self.calls.append(query)
        q_slug = query.replace(" ", "_").lower()[:24]
        return [
            (
                MaterialAsset(
                    id=f"px_{q_slug}_{idx}",
                    title=f"{query} clip {idx}",
                    type=MaterialType.VIDEO,
                    url=f"https://videos.pexels.com/{q_slug}_{idx}.mp4",
                    thumbnail_url=f"https://images.pexels.com/{q_slug}_{idx}.jpg",
                    tags=[query],
                    duration_sec=10.0,
                    width=1920,
                    height=1080,
                    orientation="landscape",
                    source="pexels",
                    source_origin="web_stock",
                    author=f"Photographer_{idx}",
                    source_url=f"https://www.pexels.com/video/{q_slug}_{idx}/",
                    license="Pexels License",
                    license_url="https://www.pexels.com/license/",
                ),
                0.92 - idx * 0.05,
            )
            for idx in range(3)
        ]


def _make_valid_mp4(path: Path) -> Path:
    ffmpeg = resolve_ffmpeg()
    res = subprocess.run([
        ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
        "-f", "lavfi", "-i", "color=c=teal:s=320x180:d=3:r=24",
        "-c:v", "libx264", "-pix_fmt", "yuv420p", "-preset", "ultrafast",
        str(path),
    ], capture_output=True, text=True, check=False)
    assert res.returncode == 0, res.stderr
    return path


@pytest.mark.asyncio
async def test_gate_g2_privacy_proof_and_license(tmp_path: Path, monkeypatch):
    """G2 门禁：proof 场景 0% 接受 web_stock；local_only/project_only 0 次外发；版权链 100% 完整。"""
    monkeypatch.setattr("clipwright.agents.material_agent._llm_configured", lambda: False)
    async def _no_batch_llm(*args, **kwargs):
        return []
    monkeypatch.setattr("clipwright.agents.material_agent._llm_search_queries_batch", _no_batch_llm)
    # 避免真实下载外网视频
    async def _no_dl(self, clips, ctx):
        return {"attempted": 0, "ok": 0, "reason": "skipped_in_test"}
    monkeypatch.setattr(MaterialAgent, "_download_candidates", _no_dl)

    stock = _FakeExternalStock()
    MaterialRegistry.register(stock)

    scenes = [
        {
            "scene_id": "s0",
            "title": "城市夜景氛围开场",
            "description": "俯拍城市夜景车流空镜",
            "keywords": ["city night", "skyline"],
            "duration_sec": 5.0,
        },
        {
            "scene_id": "s1",
            "title": "真机实测对比跑分",
            "description": "必须展示实测关闭功能后的真实对比结果",
            "keywords": ["benchmark", "test proof"],
            "duration_sec": 6.0,
            "material_role": "proof",
        },
        {
            "scene_id": "s2",
            "title": "机房灯带氛围空镜",
            "description": "蓝色灯光服务器机架空镜示意画面",
            "keywords": ["server room", "blue lights"],
            "duration_sec": 5.0,
        },
    ]

    agent = MaterialAgent()
    ws_dir = tmp_path / "ws_normal"
    ws_dir.mkdir()
    ctx = AgentContext(
        pipeline_id="pipe_g2",
        persona_id="default",
        category_plugin_id="knowledge",
        extra_params={"workspace_root": str(ws_dir)},
    )
    out = await agent.execute(
        MaterialInput(
            context=ctx,
            script_skeleton={"scenes": scenes},
            creative_brief={"asset_ratio": "16:9"},
            scope_policy=MaterialScopePolicy(project_id="proj_g2").model_dump(mode="json"),
        ),
        ctx,
    )

    by_idx = {c["scene_index"]: c for c in out.candidate_clips}
    # 1. 非 proof 场景获得去重 Web 候选且版权链 100% 完整
    assert by_idx[0]["suggested_assets"]
    assert by_idx[2]["suggested_assets"]
    a0 = by_idx[0]["suggested_assets"][0]
    a2 = by_idx[2]["suggested_assets"][0]
    assert a0["asset_id"] != a2["asset_id"]
    for a in (a0, a2):
        assert a["source_origin"] == "web_stock"
        assert a["author"]
        assert a["license"] == "Pexels License"
        assert a["source_url"].startswith("https://")

    # 2. proof 场景绝不用 web_stock 充数，并诚实记录 gap
    assert by_idx[1]["suggested_assets"] == []
    proof_gaps = [g for g in (out.material_gaps or []) if "s1" in (g.get("scene_ids") or [])]
    assert proof_gaps
    assert "proof" in str(proof_gaps[0].get("detail") or "") or proof_gaps[0].get("reason") == "no_match"

    # 3. 共享池快照落盘且包含版权清单
    snap_path = ws_dir / "artifacts" / "web_candidate_pool.json"
    assert snap_path.is_file()
    snap = json.loads(snap_path.read_text(encoding="utf-8"))
    assert 1 in snap["excluded_proof_scenes"]
    assert len(snap["license_manifest"]) == 2

    # 4. local_only=True 与 project_only=True 均实现零外部请求
    for mode_name, policy_kw in (
        ("local_only", {"local_only": True}),
        ("project_only", {"project_only": True}),
    ):
        before = len(stock.calls)
        ws_iso = tmp_path / f"ws_{mode_name}"
        ws_iso.mkdir()
        iso_ctx = AgentContext(
            pipeline_id=f"pipe_{mode_name}",
            persona_id="default",
            category_plugin_id="knowledge",
            extra_params={"workspace_root": str(ws_iso)},
        )
        await agent.execute(
            MaterialInput(
                context=iso_ctx,
                script_skeleton={"scenes": scenes},
                scope_policy=MaterialScopePolicy(project_id="proj_iso", **policy_kw).model_dump(mode="json"),
            ),
            iso_ctx,
        )
        assert len(stock.calls) == before, f"{mode_name} leaked external requests!"


@pytest.mark.asyncio
async def test_web05_corrupt_mp4_download_auto_falls_back_to_backup(tmp_path: Path, monkeypatch):
    """WEB-05：首选下载为损坏 MP4 时，实文件 ffprobe 核验拦截并自动回退到共享池次优备选。"""
    ws = tmp_path / "ws_dl"
    ws.mkdir()
    corrupt_path = ws / "corrupt.mp4"
    corrupt_path.write_bytes(b"not a valid mp4 stream")
    valid_path = _make_valid_mp4(ws / "valid_backup.mp4")

    async def _fake_fetch(url: str, *, root: str, title: str = "", **kwargs: Any):
        if "bad_primary" in url:
            return web_assets.IngestResult(
                ok=True, kind="videos", local_path=str(corrupt_path),
                url=url, bytes=corrupt_path.stat().st_size, sha256="deadbeef",
            )
        return web_assets.IngestResult(
            ok=True, kind="videos", local_path=str(valid_path),
            url=url, bytes=valid_path.stat().st_size, sha256="cafebabe",
        )

    monkeypatch.setattr(web_assets, "fetch_and_store", _fake_fetch)

    clips = [
        {
            "scene_index": 0,
            "scene_title": "城市夜景",
            "suggested_assets": [
                {
                    "asset_id": "px_bad",
                    "title": "Bad Primary",
                    "type": "video",
                    "url": "https://videos.pexels.com/bad_primary.mp4",
                    "score": 0.92,
                },
                {
                    "asset_id": "px_good",
                    "title": "Good Backup",
                    "type": "video",
                    "url": "https://videos.pexels.com/good_backup.mp4",
                    "score": 0.85,
                },
            ],
        },
    ]

    agent = MaterialAgent()
    stats = await agent._download_candidates(
        clips,
        AgentContext(
            pipeline_id="pipe_dl",
            persona_id="default",
            category_plugin_id="knowledge",
            extra_params={"workspace_root": str(ws)},
        ),
    )
    assert stats["ok"] == 1
    assert stats["fallback_used"] == 1
    # 有效备选自动提升至 suggested_assets[0] 且附带真实 ffprobe 核验元数据
    top = clips[0]["suggested_assets"][0]
    assert top["asset_id"] == "px_good"
    assert top["local_path"] == str(valid_path)
    assert top["verified_probe"]["duration_sec"] >= 2.5
    assert "实文件核验失败" in clips[0]["suggested_assets"][1].get("download_error", "")

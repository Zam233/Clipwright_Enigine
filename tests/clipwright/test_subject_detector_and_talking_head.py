"""M4 第一阶段测试：主体检测协议 + 核心插件 + CV/VLM 双 Provider（B4.1–B4.5/B4.8）。

覆盖：
- ``clipwright.providers.subject_base`` 数据模型校验、注册表优先级/首选/不可用跳过/线程安全/热插拔；
- ``ContributionKind.SUBJECT_DETECTOR_PROVIDER``、声明即授权拒绝、``ContributionRegistry`` 接线与按 owner 注销；
- ``/api/providers/available`` 与 ``/api/providers/schemas`` 零硬编码厂商分支下发；
- ``subject_detector`` 核心插件零本地视觉依赖、自适应抽帧/平滑切镜/安全区反算/缓存/回落/无 Provider 诊断；
- ``subject_provider_cv`` 懒加载依赖降级、真实合成口播视频人脸/人物检测与纯背景不误报；
- ``subject_provider_vlm`` Contact Sheet 单次调用、结构化与扁平响应解析、凭据可用性与回落。
"""
from __future__ import annotations

import importlib
import copy
import json
import os
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

_TESTS_CLIPWRIGHT_DIR = Path(__file__).resolve().parent
if str(_TESTS_CLIPWRIGHT_DIR) not in sys.path:
    sys.path.insert(0, str(_TESTS_CLIPWRIGHT_DIR))

from e2e_animation_harness import (  # noqa: E402
    PLUGINS_ROOT,
    REPO_ROOT,
    StubLLMRouter,
    SyntheticMediaFactory,
    assert_av_sync,
    boxes_intersection_area,
    make_talking_head_timeline,
    make_valid_mg_v1,
    probe_mp4,
)


@pytest.fixture(autouse=True)
def _isolate_m4_registries():
    """隔离各全局注册表与 provider 声明表，避免用例互相污染。"""
    from clipwright.plugins import provider_decl
    from clipwright.plugins.contribution import ContributionRegistry
    from clipwright.providers.subject_base import SubjectDetectorRegistry
    from clipwright.tool.registry import ToolRegistry

    subj_snap = SubjectDetectorRegistry.snapshot()
    contrib_items = dict(ContributionRegistry._items)
    contrib_owners = dict(ContributionRegistry._owners)
    contrib_declared = {k: set(v) for k, v in ContributionRegistry._declared.items()}
    declarations = dict(provider_decl._DECLARATIONS)
    tools = dict(ToolRegistry._tools)
    tool_shadowed = dict(ToolRegistry._shadowed)
    try:
        yield
    finally:
        SubjectDetectorRegistry.restore(subj_snap)
        ContributionRegistry._items.clear()
        ContributionRegistry._items.update(contrib_items)
        ContributionRegistry._owners.clear()
        ContributionRegistry._owners.update(contrib_owners)
        ContributionRegistry._declared.clear()
        ContributionRegistry._declared.update(contrib_declared)
        provider_decl._DECLARATIONS.clear()
        provider_decl._DECLARATIONS.update(declarations)
        ToolRegistry._tools.clear()
        ToolRegistry._tools.update(tools)
        ToolRegistry._shadowed.clear()
        ToolRegistry._shadowed.update(tool_shadowed)


@pytest.fixture
def synthetic_media(tmp_path: Path) -> SyntheticMediaFactory:
    return SyntheticMediaFactory(tmp_path / "media")


@pytest.fixture
def render_tmp_isolation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """让 RenderService 的素材/输出路径落在本用例 tmp_path 白名单内。"""
    from clipwright import config
    from clipwright.services import render as render_mod

    trim_dir = tmp_path / "trim_cache"
    video_dir = tmp_path / "video_cache"
    trim_dir.mkdir(exist_ok=True)
    video_dir.mkdir(exist_ok=True)
    monkeypatch.setattr(config.settings, "workspace_roots", [tmp_path])
    monkeypatch.setattr(render_mod, "_TRIM_CACHE_DIR", trim_dir)
    monkeypatch.setattr(render_mod, "_VIDEO_CACHE_DIR", video_dir)
    yield


@pytest.fixture
def stub_llm(monkeypatch: pytest.MonkeyPatch) -> StubLLMRouter:
    return StubLLMRouter().install(monkeypatch)


@pytest.fixture
def builtin_subject_providers(tmp_path: Path):
    """经真实 PluginLoader 生命周期装载 cv/vlm Provider，用例结束按 owner 卸载。"""
    from clipwright.plugins.loader import PluginLoader

    loader = PluginLoader(
        plugin_dir=PLUGINS_ROOT,
        data_dir=tmp_path / "PluginData_builtin_providers",
    )
    loaded: list[str] = []
    for pid in ("subject_provider_cv", "subject_provider_vlm"):
        if loader.load(pid) is not None:
            loaded.append(pid)
    try:
        yield loader
    finally:
        for pid in reversed(loaded):
            try:
                loader.unload(pid)
            except Exception:  # noqa: BLE001
                pass


def _force_vlm_credentials(monkeypatch: pytest.MonkeyPatch) -> None:
    """显式提供与外部 .env / provider_sources.json 无关的 VLM 可用凭据。"""
    from clipwright.config import settings
    from clipwright.services import provider_sources

    monkeypatch.setattr(provider_sources, "resolve", lambda role: None)
    monkeypatch.setattr(settings, "llm_api_key", "test-vlm-key")
    monkeypatch.setattr(settings, "llm_base_url", "http://127.0.0.1:9/v1")
    monkeypatch.setattr(settings, "vision_llm_api_key", None)
    monkeypatch.setattr(settings, "vision_llm_base_url", None)
    monkeypatch.setattr(settings, "vision_llm_model", "vision-test")
    monkeypatch.setattr(settings, "llm_model", "vision-test")


def _clear_subject_provider_state() -> None:
    """清空主体检测 Provider 门面与注册表状态（供生命周期回归测试构造干净起点）。"""
    from clipwright.plugins import provider_decl
    from clipwright.plugins.contribution import ContributionRegistry
    from clipwright.providers.subject_base import SubjectDetectorRegistry

    for pid in ("subject_provider_cv", "subject_provider_vlm"):
        ContributionRegistry.unregister_plugin(pid)
        ContributionRegistry.clear_declared(pid)
        provider_decl.forget_plugin(pid)
        SubjectDetectorRegistry.unregister_owner(pid)
    SubjectDetectorRegistry.clear()


def _make_mock_provider(
    provider_id: str,
    priority: int,
    *,
    available: bool = True,
    is_local: bool = True,
    error: str = "",
    faces: list[dict[str, Any]] | None = None,
) -> Any:
    from clipwright.providers.subject_base import (
        FrameSubjectObservation,
        NormalizedBox,
        SubjectDetectorProvider,
    )

    class _MockProvider(SubjectDetectorProvider):
        def __init__(self) -> None:
            self.provider_id = provider_id
            self.display_name = provider_id
            self.priority = priority
            self.is_local = is_local
            self.config_schema = {"mode": {"type": "string", "default": "mock"}}
            self.calls = 0

        def is_available(self) -> bool:
            return available

        async def detect_frames(self, frames: Any, hints: Any = None) -> list[Any]:
            self.calls += 1
            if error:
                raise RuntimeError(error)
            obs: list[FrameSubjectObservation] = []
            boxes = [NormalizedBox.model_validate(b) for b in (faces or [])]
            for frame in frames or []:
                obs.append(
                    FrameSubjectObservation(
                        time_sec=float(getattr(frame, "time_sec", 0.0)),
                        faces=[b.model_copy(deep=True) for b in boxes],
                        persons=[],
                        salient_regions=[],
                    )
                )
            return obs

    return _MockProvider()


# ── B4.1 中立协议与注册表 ─────────────────────────────────────────────────


def test_normalized_box_validation_and_bounds() -> None:
    from pydantic import ValidationError

    from clipwright.providers.subject_base import NormalizedBox

    with pytest.raises((ValidationError, ValueError)):
        NormalizedBox(x=1.2, y=0.0, w=0.1, h=0.2)
    with pytest.raises((ValidationError, ValueError)):
        NormalizedBox(x=0.0, y=-0.1, w=0.1, h=0.2)

    box = NormalizedBox(x=0.1, y=0.2, w=0.2, h=0.2, confidence=0.8, label="face")
    assert box.x2 == pytest.approx(0.3)
    assert box.center_x == pytest.approx(0.2)
    expanded = box.expanded(0.06, 0.08)
    assert expanded.x == pytest.approx(0.04)
    assert expanded.y == pytest.approx(0.12)
    assert expanded.x2 == pytest.approx(0.36)
    avoid = expanded.to_avoid_dict(label="face")
    assert set(avoid.keys()) == {"x", "y", "w", "h", "label"}
    assert avoid["x"] + avoid["w"] <= 1.0 + 1e-6
    assert avoid["y"] + avoid["h"] <= 1.0 + 1e-6


def test_subject_base_source_has_zero_visual_engine_imports() -> None:
    source = (REPO_ROOT / "clipwright" / "providers" / "subject_base.py").read_text(
        encoding="utf-8"
    )
    assert "import cv2" not in source
    assert "import mediapipe" not in source


def test_registry_resolves_priority_preferred_and_thread_safe() -> None:
    from clipwright.providers.subject_base import SubjectDetectorRegistry

    saved = SubjectDetectorRegistry.snapshot()
    try:
        SubjectDetectorRegistry.clear()
        assert SubjectDetectorRegistry.resolve() is None

        p_low = _make_mock_provider("mock_low", 60)
        p_high = _make_mock_provider("mock_high", 100)
        p_unavail = _make_mock_provider("mock_unavail", 200, available=False)
        SubjectDetectorRegistry.register(p_low, owner="owner_a")
        SubjectDetectorRegistry.register(p_high, owner="owner_b")
        SubjectDetectorRegistry.register(p_unavail, owner="owner_b")

        assert SubjectDetectorRegistry.resolve().provider_id == "mock_high"
        assert (
            SubjectDetectorRegistry.resolve(preferred_id="mock_low").provider_id
            == "mock_low"
        )
        # 首选不可用时跳过并回落最高可用
        assert (
            SubjectDetectorRegistry.resolve(preferred_id="mock_unavail").provider_id
            == "mock_high"
        )
        # 按 owner 热注销
        removed = SubjectDetectorRegistry.unregister_owner("owner_b")
        assert "mock_high" in removed and "mock_unavail" in removed
        assert SubjectDetectorRegistry.resolve().provider_id == "mock_low"

        meta = SubjectDetectorRegistry.list_providers()
        assert any(m["provider_id"] == "mock_low" and m["available"] for m in meta)

        # 线程安全并发注册/解析
        SubjectDetectorRegistry.clear()
        workers = [_make_mock_provider(f"worker_{i}", i) for i in range(24)]

        def _job(i: int) -> Any:
            SubjectDetectorRegistry.register(workers[i], owner=f"t_{i}")
            return SubjectDetectorRegistry.resolve()

        with ThreadPoolExecutor(max_workers=8) as ex:
            results = list(ex.map(_job, range(24)))
        assert all(r is not None for r in results)
        assert SubjectDetectorRegistry.resolve().provider_id == "worker_23"
    finally:
        SubjectDetectorRegistry.restore(saved)


def test_contribution_subject_detector_kind_and_hot_plug() -> None:
    from clipwright.plugins.contribution import (
        Contribution,
        ContributionKind,
        ContributionRegistry,
    )
    from clipwright.providers.subject_base import SubjectDetectorRegistry

    assert ContributionKind.SUBJECT_DETECTOR_PROVIDER.value == "subject_detector_provider"
    item = Contribution(
        kind=ContributionKind.SUBJECT_DETECTOR_PROVIDER,
        id="undeclared_subj",
        object=object(),
    )
    assert item.key == "subject_detector_provider:undeclared_subj"

    owner = "_test_subj_undeclared"
    ContributionRegistry.declared_scope(owner, set())
    try:
        report = ContributionRegistry.register_many(owner, [item], dispatch=False)
        assert not report.accepted and len(report.rejected) == 1
        assert "undeclared_subj" in report.rejected[0][1]
    finally:
        ContributionRegistry.unregister_plugin(owner)

    # 已声明但协议不符 → dispatch 拒绝
    owner_bad = "_test_subj_bad_proto"
    ContributionRegistry.declared_scope(
        owner_bad, ["subject_detector_provider:bad_proto"]
    )
    bad_item = Contribution(
        ContributionKind.SUBJECT_DETECTOR_PROVIDER, "bad_proto", object()
    )
    try:
        report_bad = ContributionRegistry.register(owner_bad, [bad_item])
        assert not report_bad.ok
        assert "不符合协议" in report_bad.rejected[0][1]
    finally:
        ContributionRegistry.unregister_plugin(owner_bad)

    # 合法贡献 → 注册进 SubjectDetectorRegistry，按 owner 卸载热拔出
    owner_ok = "_test_subj_plugin"
    prov = _make_mock_provider("hot_plug", 88)
    ContributionRegistry.declared_scope(
        owner_ok, ["subject_detector_provider:hot_plug"]
    )
    report_ok = ContributionRegistry.register(
        owner_ok,
        [Contribution(ContributionKind.SUBJECT_DETECTOR_PROVIDER, "hot_plug", prov)],
    )
    assert report_ok.ok, report_ok.rejected
    assert SubjectDetectorRegistry.get("hot_plug") is prov
    recycled = ContributionRegistry.unregister_plugin(owner_ok)
    assert "subject_detector_provider:hot_plug" in recycled
    assert SubjectDetectorRegistry.get("hot_plug") is None


# ── B4.2 Provider 声明、PluginLoader 与 Providers API ───────────────────────


def test_plugin_loader_loads_provider_plugins_and_api_schema(tmp_path: Path) -> None:
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from clipwright.api.providers import router as providers_router
    from clipwright.plugins.loader import PluginLoader
    from clipwright.providers.subject_base import SubjectDetectorRegistry

    loader = PluginLoader(plugin_dir=PLUGINS_ROOT, data_dir=tmp_path / "PluginData")
    assert loader.load("subject_provider_cv") is not None
    assert loader.load("subject_provider_vlm") is not None
    assert SubjectDetectorRegistry.get("cv_local") is not None
    assert SubjectDetectorRegistry.get("vlm_vision") is not None

    app = FastAPI()
    app.include_router(providers_router)
    client = TestClient(app)

    avail_resp = client.get("/api/providers/available")
    assert avail_resp.status_code == 200
    avail = avail_resp.json()
    assert "subject_detector_provider" in avail
    assert {"cv_local", "vlm_vision"} <= set(avail["subject_detector_provider"])
    meta = avail.get("provider_meta", {}).get("subject_detector_provider", {})
    assert meta["cv_local"]["local"] is True
    assert meta["vlm_vision"]["local"] is False
    assert meta["cv_local"]["priority"] == 100
    assert meta["vlm_vision"]["priority"] == 60

    schema_resp = client.get("/api/providers/schemas?kind=subject_detector_provider")
    assert schema_resp.status_code == 200
    entries = schema_resp.json()["schemas"]["subject_detector_provider"]
    by_id = {e["id"]: e for e in entries}
    assert "cv_local" in by_id and "vlm_vision" in by_id
    cv_schema = by_id["cv_local"]["config_schema"]
    vlm_schema = by_id["vlm_vision"]["config_schema"]
    assert {"backend", "min_confidence", "enable_pose"} <= set(cv_schema)
    assert cv_schema["backend"]["options"] == ["auto", "mediapipe", "opencv"]
    assert {"max_grid_frames", "model_role", "detect_gestures_and_props"} <= set(vlm_schema)

    # 卸载插件 → Provider 与 schema 同时回收
    loader.unload("subject_provider_vlm")
    assert SubjectDetectorRegistry.get("vlm_vision") is None
    after_unload = client.get(
        "/api/providers/schemas?kind=subject_detector_provider"
    ).json()["schemas"]["subject_detector_provider"]
    assert "vlm_vision" not in {e["id"] for e in after_unload}


def test_plugin_loader_loads_subject_detector_core_tool(tmp_path: Path) -> None:
    from clipwright.plugins.loader import PluginLoader
    from clipwright.tool.registry import ToolRegistry

    loader = PluginLoader(plugin_dir=PLUGINS_ROOT, data_dir=tmp_path / "PluginData")
    plugin = loader.load("subject_detector")
    assert plugin is not None
    tool = ToolRegistry.get("frame_subject_detect")
    assert tool is not None
    assert tool.capability == "frame_subject_detect"
    assert tool.permission_tier == "read"
    assert tool.dry_run_capable is True
    assert set(tool.supported_agents) >= {"master", "animation", "edit", "quality"}
    assert ToolRegistry.resolve_capability("frame_subject_detect") is tool

    loader.unload("subject_detector")
    assert ToolRegistry.get("frame_subject_detect") is None


# ── B4.3 核心插件：平滑、抽帧、安全区、缓存、dry_run ──────────────────────


def test_subject_detector_core_plugin_has_zero_visual_engine_imports() -> None:
    sd_dir = PLUGINS_ROOT / "subject_detector"
    py_files = list(sd_dir.rglob("*.py"))
    assert py_files, "subject_detector 插件目录缺少 Python 源码"
    for py_file in py_files:
        source = py_file.read_text(encoding="utf-8")
        assert "import cv2" not in source
        assert "import mediapipe" not in source


def test_smooth_observations_damps_jitter_and_preserves_cut() -> None:
    from clipwright.providers.subject_base import FrameSubjectObservation, NormalizedBox
    from plugins.subject_detector.smoothing import (
        detect_shot_cuts,
        smooth_observations,
    )

    raw = [
        FrameSubjectObservation(
            time_sec=0.0, persons=[],
            faces=[NormalizedBox(x=0.40, y=0.2, w=0.2, h=0.2)], salient_regions=[],
        ),
        FrameSubjectObservation(
            time_sec=0.5, persons=[],
            faces=[NormalizedBox(x=0.65, y=0.2, w=0.2, h=0.2)], salient_regions=[],
        ),
        FrameSubjectObservation(
            time_sec=1.0, persons=[],
            faces=[NormalizedBox(x=0.41, y=0.2, w=0.2, h=0.2)], salient_regions=[],
        ),
        FrameSubjectObservation(
            time_sec=2.0, persons=[],
            faces=[NormalizedBox(x=0.10, y=0.2, w=0.2, h=0.2)], salient_regions=[],
        ),
        FrameSubjectObservation(
            time_sec=2.5, persons=[],
            faces=[NormalizedBox(x=0.11, y=0.2, w=0.2, h=0.2)], salient_regions=[],
        ),
    ]
    smoothed = smooth_observations(raw)
    assert len(smoothed) == len(raw)
    assert smoothed[1].faces[0].x < 0.55
    assert abs(smoothed[0].faces[0].x - smoothed[-1].faces[0].x) > 0.20
    assert detect_shot_cuts(raw) == [3]
    # 空输入安全
    assert smooth_observations([]) == []


async def test_frame_subject_detect_no_provider_returns_diagnostics() -> None:
    from clipwright.providers.subject_base import SubjectDetectorRegistry
    from plugins.subject_detector.main import FrameSubjectDetectTool

    saved = SubjectDetectorRegistry.snapshot()
    try:
        SubjectDetectorRegistry.clear()
        tool = FrameSubjectDetectTool()
        res = await tool.execute(video_path="missing_file.mp4", start_sec=0.0, end_sec=1.0)
        assert res.status == "success"
        assert res.output["available"] is False
        assert res.output["reason"] == "no_subject_provider"
        assert res.output["subject_anchor"] == "none"
        assert res.output["recommended_avoid_boxes"] == []
    finally:
        SubjectDetectorRegistry.restore(saved)


async def test_frame_subject_detect_cv_anchors_safe_zones_and_avoid_boxes(
    tmp_path: Path,
    synthetic_media: SyntheticMediaFactory,
    builtin_subject_providers: Any,
) -> None:
    from clipwright.schema.scene_graph import AnimationSceneGraph
    from plugins.subject_detector.main import FrameSubjectDetectTool

    tool = FrameSubjectDetectTool()

    center_vid = synthetic_media.make_talking_head_video(
        "th_center.mp4", duration=2.0, anchor="center"
    )
    res_center = await tool.execute(
        video_path=str(center_vid), start_sec=0.0, end_sec=2.0,
        workspace_root=str(tmp_path / "ws_center"),
    )
    assert res_center.status == "success"
    assert res_center.output["available"] is True
    assert res_center.output["provider"] == "cv_local"
    assert res_center.output["subject_anchor"] == "center"
    assert res_center.output["recommended_avoid_boxes"]
    assert res_center.output["safe_zones"]

    left_vid = synthetic_media.make_talking_head_video(
        "th_left.mp4", duration=2.0, anchor="left"
    )
    res_left = await tool.execute(
        video_path=str(left_vid), start_sec=0.0, end_sec=2.0,
        workspace_root=str(tmp_path / "ws_left"),
    )
    assert res_left.status == "success"
    assert res_left.output["subject_anchor"] == "left"
    avoid = res_left.output["recommended_avoid_boxes"]
    assert avoid
    assert res_left.output["safe_zones"]["right"]["w"] > 0.25

    # avoid_boxes 可直接进入 SceneGraph 严格校验（仅 x/y/w/h/label，无多余键）
    graph = AnimationSceneGraph.model_validate(
        {
            "mode": "talking_head",
            "duration_sec": 2.0,
            "layer": "main_anim",
            "avoid_boxes": avoid,
            "nodes": [{"kind": "bullet_list", "items": ["要点一", "要点二"]}],
        }
    )
    assert len(graph.avoid_boxes) == len(avoid)


async def test_frame_subject_detect_empty_landscape_returns_none_full_safe_zones(
    tmp_path: Path,
    synthetic_media: SyntheticMediaFactory,
    builtin_subject_providers: Any,
) -> None:
    from plugins.subject_detector.main import FrameSubjectDetectTool

    vid = synthetic_media.make_bg_video("landscape.mp4", duration=2.0)
    tool = FrameSubjectDetectTool()
    res = await tool.execute(
        video_path=str(vid), start_sec=0.0, end_sec=2.0,
        workspace_root=str(tmp_path / "ws_empty"),
    )
    assert res.status == "success"
    assert res.output["available"] is True
    assert res.output["subject_anchor"] == "none"
    assert res.output["recommended_avoid_boxes"] == []
    zones = res.output["safe_zones"]
    assert zones["full_safe"] is True
    assert zones["all"] == {"x": 0.0, "y": 0.0, "w": 1.0, "h": 1.0}
    assert zones["left"]["w"] == 1.0 and zones["right"]["w"] == 1.0


async def test_frame_subject_detect_caches_by_video_mtime_and_window(
    tmp_path: Path,
    synthetic_media: SyntheticMediaFactory,
    builtin_subject_providers: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from clipwright.providers.subject_base import SubjectDetectorRegistry
    from plugins.subject_detector.main import FrameSubjectDetectTool

    vid = synthetic_media.make_talking_head_video("th_cache.mp4", duration=2.0)
    prov = SubjectDetectorRegistry.resolve()
    assert prov is not None and prov.provider_id == "cv_local"

    calls = {"n": 0}
    orig_detect = prov.detect_frames

    async def _counted(frames: Any, hints: Any = None) -> Any:
        calls["n"] += 1
        return await orig_detect(frames, hints)

    monkeypatch.setattr(prov, "detect_frames", _counted)
    tool = FrameSubjectDetectTool()
    ws = str(tmp_path / "cache_ws")
    r1 = await tool.execute(video_path=str(vid), start_sec=0.0, end_sec=2.0, workspace_root=ws)
    r2 = await tool.execute(video_path=str(vid), start_sec=0.0, end_sec=2.0, workspace_root=ws)
    assert r1.output == r2.output
    assert calls["n"] == 1

    # 不同时间窗 → 缓存失效重算
    r3 = await tool.execute(video_path=str(vid), start_sec=0.0, end_sec=1.0, workspace_root=ws)
    assert calls["n"] == 2
    assert r3.output["end_sec"] == pytest.approx(1.0)

    # 修改视频 mtime → 缓存失效重算
    st = vid.stat()
    os.utime(vid, (st.st_atime + 5, st.st_mtime + 5))
    r4 = await tool.execute(video_path=str(vid), start_sec=0.0, end_sec=2.0, workspace_root=ws)
    assert r4.status == "success"
    assert calls["n"] == 3


async def test_frame_subject_detect_dry_run_skips_provider_execution(
    tmp_path: Path,
    synthetic_media: SyntheticMediaFactory,
    builtin_subject_providers: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from clipwright.providers.subject_base import SubjectDetectorRegistry
    from plugins.subject_detector.main import FrameSubjectDetectTool

    prov = SubjectDetectorRegistry.resolve()
    assert prov is not None

    async def _must_not_call(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("dry_run 不应调用 Provider.detect_frames")

    monkeypatch.setattr(prov, "detect_frames", _must_not_call)
    tool = FrameSubjectDetectTool()
    res = await tool.execute(
        video_path=str(tmp_path / "not-created.mp4"),
        start_sec=0.0,
        end_sec=2.0,
        dry_run=True,
    )
    assert res.status == "success"
    assert res.output["dry_run"] is True
    assert res.output["available"] is True
    assert res.output["provider"] == "cv_local"
    assert res.output["subject_anchor"] == "none"


async def test_frame_subject_detect_prefers_and_falls_back_across_providers(
    tmp_path: Path,
    synthetic_media: SyntheticMediaFactory,
    stub_llm: StubLLMRouter,
    builtin_subject_providers: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from clipwright.providers.subject_base import SubjectDetectorRegistry
    from plugins.subject_detector.main import FrameSubjectDetectTool

    _force_vlm_credentials(monkeypatch)
    vid = synthetic_media.make_talking_head_video("th_fb.mp4", duration=2.0, anchor="left")

    # 1) 首选可用 Provider 优先于更高优先级 Provider
    saved = SubjectDetectorRegistry.snapshot()
    try:
        SubjectDetectorRegistry.clear()
        high = _make_mock_provider(
            "mock_high", 100,
            faces=[{"x": 0.42, "y": 0.2, "w": 0.16, "h": 0.2, "confidence": 0.9}],
        )
        low = _make_mock_provider(
            "mock_low", 60,
            faces=[{"x": 0.08, "y": 0.2, "w": 0.16, "h": 0.2, "confidence": 0.9}],
        )
        SubjectDetectorRegistry.register(high, owner="t_pref_high")
        SubjectDetectorRegistry.register(low, owner="t_pref_low")
        tool = FrameSubjectDetectTool()
        r_auto = await tool.execute(
            video_path=str(vid), start_sec=0.0, end_sec=2.0,
            workspace_root=str(tmp_path / "ws_auto"),
        )
        assert r_auto.output["provider"] == "mock_high"
        assert r_auto.output["subject_anchor"] == "center"
        r_pref = await tool.execute(
            video_path=str(vid), start_sec=0.0, end_sec=2.0,
            provider="mock_low",
            workspace_root=str(tmp_path / "ws_pref"),
        )
        assert r_pref.output["provider"] == "mock_low"
        assert r_pref.output["subject_anchor"] == "left"
    finally:
        SubjectDetectorRegistry.restore(saved)

    # 2) 高优先级 Provider 抛错 → 自动回落 VLM，且只做一次 Contact Sheet 调用
    crasher = _make_mock_provider("cv_local", 300, error="simulated crash")
    saved2 = SubjectDetectorRegistry.snapshot()
    try:
        SubjectDetectorRegistry.register(crasher, owner="t_crash")
        stub_llm.add_route(
            lambda ctx: True,
            lambda ctx: {
                "subject_anchor": "left",
                "boxes": [{"x": 0.08, "y": 0.15, "w": 0.28, "h": 0.55}],
            },
        )
        tool = FrameSubjectDetectTool()
        res = await tool.execute(
            video_path=str(vid), start_sec=0.0, end_sec=2.0,
            workspace_root=str(tmp_path / "ws_fb"),
        )
        assert res.status == "success"
        assert res.output["available"] is True
        assert res.output["provider"] == "vlm_vision"
        assert len(stub_llm.calls) >= 1
        assert any("simulated crash" in d for d in res.output["diagnostics"])
        assert res.output["subject_anchor"] == "left"
    finally:
        SubjectDetectorRegistry.restore(saved2)


# ── B4.4 CV Provider ───────────────────────────────────────────────────────


def test_cv_provider_lazy_availability_and_degradation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from plugins.subject_provider_cv.main import CvSubjectDetectorProvider

    cv2_mod = None
    try:
        cv2_mod = importlib.import_module("cv2")
    except Exception:  # noqa: BLE001 — 环境未装 OpenCV 时仅验证降级分支
        cv2_mod = None
    prov = CvSubjectDetectorProvider()
    if importlib.util.find_spec("mediapipe") is None and cv2_mod is not None:
        assert prov.is_available() is True  # cv2 fallback active

    monkeypatch.setitem(sys.modules, "cv2", None)
    monkeypatch.setitem(sys.modules, "mediapipe", None)
    assert prov.is_available() is False

    if cv2_mod is not None:
        monkeypatch.setitem(sys.modules, "cv2", cv2_mod)
        monkeypatch.setitem(sys.modules, "mediapipe", None)
        assert CvSubjectDetectorProvider(backend="auto").is_available() is True
        assert CvSubjectDetectorProvider(backend="opencv").is_available() is True
        assert CvSubjectDetectorProvider(backend="mediapipe").is_available() is False


async def test_cv_provider_detects_talking_head_and_ignores_landscape(
    tmp_path: Path, synthetic_media: SyntheticMediaFactory
) -> None:
    from plugins.subject_detector.detector import _extract_frames, _probe_video
    from plugins.subject_provider_cv.main import CvSubjectDetectorProvider

    prov = CvSubjectDetectorProvider()
    assert prov.is_available() is True

    async def _detect_video(video_path: Path, sub: str) -> list[Any]:
        frame_dir = tmp_path / sub
        probe = _probe_video(video_path)
        frames = _extract_frames(
            video_path, 0.0, float(probe["duration_sec"] or 1.0), frame_dir, max_frames=3
        )
        return await prov.detect_frames(frames)

    left_vid = synthetic_media.make_talking_head_video(
        "cv_left.mp4", duration=1.0, anchor="left"
    )
    obs_left = await _detect_video(left_vid, "fr_left")
    assert obs_left and obs_left[0].faces and obs_left[0].persons
    assert obs_left[0].faces[0].center_x < 0.4

    center_vid = synthetic_media.make_talking_head_video(
        "cv_center.mp4", duration=1.0, anchor="center"
    )
    obs_center = await _detect_video(center_vid, "fr_center")
    assert obs_center and obs_center[0].faces and obs_center[0].persons
    assert 0.4 <= obs_center[0].faces[0].center_x <= 0.6

    bg_vid = synthetic_media.make_bg_video("cv_bg.mp4", duration=1.0)
    obs_bg = await _detect_video(bg_vid, "fr_bg")
    assert obs_bg
    assert all(not o.faces and not o.persons and not o.salient_regions for o in obs_bg)


# ── B4.5 VLM Provider ──────────────────────────────────────────────────────


async def test_vlm_provider_single_contact_sheet_structured_response(
    synthetic_media: SyntheticMediaFactory,
    stub_llm: StubLLMRouter,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from plugins.subject_provider_vlm.main import VlmSubjectDetectorProvider

    _force_vlm_credentials(monkeypatch)
    prov = VlmSubjectDetectorProvider()
    vid = synthetic_media.make_talking_head_video("th_vlm.mp4", duration=2.0, anchor="left")
    res = await prov.detect(video_path=str(vid), start_sec=0.0, end_sec=2.0)
    assert res.available is True
    assert res.provider == "vlm_vision"
    assert res.observations and res.observations[0].salient_regions
    assert len(stub_llm.calls) == 1
    joined = json.dumps(stub_llm.calls[0]["messages"], ensure_ascii=False)
    assert "data:image/png;base64," in joined
    assert "salient_regions" in joined and "contact sheet" in joined.lower()


async def test_vlm_provider_parses_flat_boxes_and_hint_anchor(
    synthetic_media: SyntheticMediaFactory,
    stub_llm: StubLLMRouter,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from plugins.subject_provider_vlm.main import VlmSubjectDetectorProvider

    _force_vlm_credentials(monkeypatch)
    stub_llm.add_route(
        lambda ctx: True,
        lambda ctx: {
            "subject_anchor": "right",
            "boxes": [{"x": 0.62, "y": 0.2, "w": 0.25, "h": 0.5}],
            "faces": [{"x": 0.7, "y": 0.18, "w": 0.12, "h": 0.16}],
            "notes": "speaker on right",
        },
    )
    prov = VlmSubjectDetectorProvider(
        {"max_grid_frames": 4, "model_role": "vision", "detect_gestures_and_props": False}
    )
    assert prov.max_grid_frames == 4
    assert prov.detect_gestures_and_props is False
    vid = synthetic_media.make_talking_head_video("th_vlm_flat.mp4", duration=2.0, anchor="right")
    res = await prov.detect(video_path=str(vid), start_sec=0.0, end_sec=2.0)
    assert res.hint_anchor == "right"
    assert res.observations and res.observations[0].persons
    assert res.observations[0].persons[0].x == pytest.approx(0.62)
    assert res.observations[0].faces[0].label == "face"
    assert res.observations[0].notes == "speaker on right"
    assert len(stub_llm.calls) == 1


def test_vlm_provider_unavailability_without_credentials(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from clipwright.config import settings
    from clipwright.services import provider_sources
    from plugins.subject_provider_vlm.main import VlmSubjectDetectorProvider

    monkeypatch.setattr(provider_sources, "resolve", lambda role: None)
    monkeypatch.setattr(settings, "llm_api_key", "")
    monkeypatch.setattr(settings, "llm_base_url", "")
    monkeypatch.setattr(settings, "vision_llm_api_key", None)
    monkeypatch.setattr(settings, "vision_llm_base_url", None)
    assert VlmSubjectDetectorProvider().is_available() is False

    # 角色绑定提供凭据 → 可用
    monkeypatch.setattr(
        provider_sources,
        "resolve",
        lambda role: {"provider": "openai", "api_key": "bound-key"},
    )
    assert VlmSubjectDetectorProvider().is_available() is True

    # 设置中显式提供凭据 → 可用
    monkeypatch.setattr(provider_sources, "resolve", lambda role: None)
    monkeypatch.setattr(settings, "llm_api_key", "test-key")
    assert VlmSubjectDetectorProvider().is_available() is True


async def test_core_tool_falls_back_to_vlm_when_cv_unavailable(
    tmp_path: Path,
    synthetic_media: SyntheticMediaFactory,
    stub_llm: StubLLMRouter,
    builtin_subject_providers: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from plugins.subject_detector.main import FrameSubjectDetectTool

    _force_vlm_credentials(monkeypatch)
    monkeypatch.setitem(sys.modules, "cv2", None)
    monkeypatch.setitem(sys.modules, "mediapipe", None)
    stub_llm.add_route(
        lambda ctx: True,
        lambda ctx: {
            "subject_anchor": "center",
            "boxes": [{"x": 0.35, "y": 0.15, "w": 0.30, "h": 0.60}],
        },
    )
    vid = synthetic_media.make_talking_head_video("th_vlm_fb.mp4", duration=2.0)
    res = await FrameSubjectDetectTool().execute(
        video_path=str(vid), start_sec=0.0, end_sec=2.0,
        workspace_root=str(tmp_path / "ws_vlm_fb"),
    )
    assert res.status == "success"
    assert res.output["available"] is True
    assert res.output["provider"] == "vlm_vision"
    assert res.output["subject_anchor"] == "center"
    assert res.output["recommended_avoid_boxes"]
    assert len(stub_llm.calls) >= 1


def test_all_m4_plugin_manifests_parse_and_declare_contributions() -> None:
    from clipwright.plugins.manifest_yaml import load_manifest_dict

    expected = {
        "subject_detector": ("tool", "frame_subject_detect"),
        "subject_provider_cv": ("subject_detector_provider", "cv_local"),
        "subject_provider_vlm": ("subject_detector_provider", "vlm_vision"),
    }
    for pid, (kind, cid) in expected.items():
        manifest_path = PLUGINS_ROOT / pid / "plugin.yaml"
        data = load_manifest_dict(
            manifest_path.read_text(encoding="utf-8"), source=str(manifest_path)
        )
        assert data["api_version"] == "2"
        assert data["entry_point"] == f"{pid}.main"
        decls = data.get("contributions") or []
        assert any(d.get("kind") == kind and d.get("id") == cid for d in decls), (
            pid,
            decls,
        )


def _purge_subject_plugin_modules() -> None:
    prefixes = (
        "plugins.subject_detector",
        "subject_detector",
        "plugins.subject_provider_cv",
        "subject_provider_cv",
        "plugins.subject_provider_vlm",
        "subject_provider_vlm",
    )
    for name in list(sys.modules):
        if any(name == prefix or name.startswith(prefix + ".") for prefix in prefixes):
            sys.modules.pop(name, None)


def test_plugin_imports_have_no_registration_side_effects() -> None:
    """导入核心插件或 Provider 插件模块不得自动注册 Provider 或贡献声明。"""
    from clipwright.plugins import provider_decl
    from clipwright.plugins.contribution import ContributionKind, ContributionRegistry
    from clipwright.providers.subject_base import SubjectDetectorRegistry

    _clear_subject_provider_state()
    _purge_subject_plugin_modules()
    try:
        # 1) 仓库根 import 路径（plugins.*）
        importlib.import_module("plugins.subject_detector.main")
        importlib.import_module("plugins.subject_provider_cv.main")
        importlib.import_module("plugins.subject_provider_vlm.main")
        assert SubjectDetectorRegistry.resolve() is None
        assert SubjectDetectorRegistry.list_providers() == []
        assert ContributionRegistry.list(ContributionKind.SUBJECT_DETECTOR_PROVIDER) == []
        assert provider_decl.schemas_for_kind("subject_detector_provider") == []

        # 2) PluginLoader 入口模块路径（plugins/ 加入 sys.path 后的裸包名）
        _clear_subject_provider_state()
        _purge_subject_plugin_modules()
        plugins_dir = str(PLUGINS_ROOT)
        added = plugins_dir not in sys.path
        if added:
            sys.path.append(plugins_dir)
        try:
            importlib.import_module("subject_detector.main")
            importlib.import_module("subject_provider_cv.main")
            importlib.import_module("subject_provider_vlm.main")
        finally:
            if added:
                try:
                    sys.path.remove(plugins_dir)
                except ValueError:
                    pass
        assert SubjectDetectorRegistry.resolve() is None
        assert SubjectDetectorRegistry.list_providers() == []
        assert ContributionRegistry.list(ContributionKind.SUBJECT_DETECTOR_PROVIDER) == []
        assert provider_decl.schemas_for_kind("subject_detector_provider") == []
    finally:
        _clear_subject_provider_state()


def test_core_plugin_load_does_not_activate_providers_and_disable_unload_removes(
    tmp_path: Path,
) -> None:
    """加载核心插件不激活 Provider；Provider 禁用/卸载后必须从注册表消失。"""
    from clipwright.plugins.loader import PluginLoader
    from clipwright.providers.subject_base import SubjectDetectorRegistry

    _clear_subject_provider_state()
    loader = PluginLoader(
        plugin_dir=PLUGINS_ROOT,
        data_dir=tmp_path / "PluginData_lifecycle",
    )
    try:
        assert loader.load("subject_detector") is not None
        assert SubjectDetectorRegistry.resolve() is None
        assert SubjectDetectorRegistry.list_providers() == []

        assert loader.load("subject_provider_cv") is not None
        assert SubjectDetectorRegistry.get("cv_local") is not None
        assert SubjectDetectorRegistry.resolve().provider_id == "cv_local"

        loader.set_enabled("subject_provider_cv", False)
        assert SubjectDetectorRegistry.get("cv_local") is None
        assert SubjectDetectorRegistry.resolve() is None

        loader.set_enabled("subject_provider_cv", True)
        assert SubjectDetectorRegistry.get("cv_local") is not None
        loader.unload("subject_provider_cv")
        assert SubjectDetectorRegistry.get("cv_local") is None

        assert loader.load("subject_provider_vlm") is not None
        assert SubjectDetectorRegistry.get("vlm_vision") is not None
        loader.unload("subject_provider_vlm")
        assert SubjectDetectorRegistry.get("vlm_vision") is None
    finally:
        for pid in ("subject_provider_cv", "subject_provider_vlm", "subject_detector"):
            try:
                loader.unload(pid)
            except Exception:  # noqa: BLE001
                pass
        _clear_subject_provider_state()


# ── B4.6/B4.7 口播自主构图、渲染运镜、词级节拍与字幕带 ──────────────────


def _caption_clip(tl: Any) -> Any:
    for tr in getattr(tl, "tracks", None) or []:
        raw_kind = getattr(tr, "kind", "")
        kind = str(getattr(raw_kind, "value", raw_kind)).lower()
        if kind == "caption":
            clips = list(getattr(tr, "clips", None) or [])
            if clips:
                return clips[0]
    raise AssertionError("timeline missing caption clip")


def _extract_frame_rgb(video_path: Path, time_sec: float, out_png: Path) -> Any:
    from PIL import Image

    out_png.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        [
            "ffmpeg",
            "-y",
            "-ss",
            f"{max(0.0, float(time_sec)):.3f}",
            "-i",
            str(video_path),
            "-frames:v",
            "1",
            str(out_png),
        ],
        capture_output=True,
        check=True,
    )
    return Image.open(out_png).convert("RGB")


def _encode_raw_frames_video(
    out_path: Path,
    frames: list[bytes],
    *,
    size: tuple[int, int] = (640, 360),
    fps: float = 25.0,
) -> Path:
    w, h = size
    out_path.parent.mkdir(parents=True, exist_ok=True)
    cmd = [
        "ffmpeg", "-y", "-loglevel", "error",
        "-f", "rawvideo", "-pix_fmt", "rgb24", "-s", f"{w}x{h}",
        "-r", f"{float(fps):g}", "-i", "-",
        "-c:v", "libx264", "-preset", "veryfast", "-crf", "18",
        "-pix_fmt", "yuv420p", "-colorspace", "bt709",
        "-color_primaries", "bt709", "-color_trc", "bt709",
        str(out_path),
    ]
    proc = subprocess.Popen(
        cmd, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE
    )
    assert proc.stdin is not None
    try:
        for raw in frames:
            proc.stdin.write(raw)
        proc.stdin.close()
        stderr = proc.stderr.read() if proc.stderr else b""
        code = proc.wait()
        assert code == 0, stderr.decode("utf-8", errors="replace")[:500]
    except Exception:
        proc.kill()
        raise
    return out_path


def _write_moving_marker_video(
    out_path: Path,
    *,
    duration: float = 2.0,
    fps: float = 25.0,
    size: tuple[int, int] = (640, 360),
    start_x: float = 40.0,
    speed_px_per_sec: float = 240.0,
    marker_size: int = 44,
) -> Path:
    from PIL import Image, ImageDraw

    w, h = size
    total = max(1, int(round(duration * fps)))
    frames: list[bytes] = []
    for i in range(total):
        t = i / float(fps)
        img = Image.new("RGB", (w, h), (10, 12, 18))
        draw = ImageDraw.Draw(img)
        x = int(round(start_x + speed_px_per_sec * t))
        y = (h - marker_size) // 2
        draw.rectangle([x, y, x + marker_size, y + marker_size], fill=(255, 230, 40))
        frames.append(img.tobytes())
    return _encode_raw_frames_video(out_path, frames, size=size, fps=fps)


def _write_color_blocks_video(
    out_path: Path,
    *,
    duration: float = 0.5,
    fps: float = 8.0,
    size: tuple[int, int] = (640, 360),
) -> Path:
    from PIL import Image, ImageDraw

    w, h = size
    img = Image.new("RGB", (w, h), (220, 40, 40))
    draw = ImageDraw.Draw(img)
    draw.rectangle([w // 2, 0, w, h // 2], fill=(40, 200, 60))
    draw.rectangle([0, h // 2, w // 2, h], fill=(40, 60, 220))
    draw.rectangle([w // 2, h // 2, w, h], fill=(230, 210, 40))
    raw = img.tobytes()
    total = max(1, int(round(duration * fps)))
    return _encode_raw_frames_video(out_path, [raw] * total, size=size, fps=fps)


def _single_video_timeline(
    src: Path,
    *,
    duration_sec: float,
    width: int = 640,
    height: int = 360,
    fps: float = 10.0,
    framing_keyframes: list[dict[str, Any]] | None = None,
) -> Any:
    from clipwright.schema.timeline import Clip, Timeline, Track

    return Timeline(
        id=f"tl_{src.stem}", width=width, height=height, fps=fps, duration_sec=duration_sec,
        tracks=[
            Track(
                id="t_v", name="video", kind="video", index=0,
                clips=[
                    Clip(
                        id="clip_v", kind="video", asset_id=str(src), track_id="t_v",
                        start_sec=0.0, duration_sec=duration_sec,
                        framing_keyframes=list(framing_keyframes or []),
                        metadata={"local_path": str(src)},
                    )
                ],
            )
        ],
    )


def _centroid_xy(
    img: Any, pred: Any, *, step: int = 2
) -> tuple[float, float] | None:
    w, h = img.size
    sx = sy = 0.0
    n = 0
    for y in range(0, h, step):
        for x in range(0, w, step):
            r, g, b = img.getpixel((x, y))[:3]
            if pred(r, g, b):
                sx += x
                sy += y
                n += 1
    if n == 0:
        return None
    return sx / n, sy / n


def _warm_pred(r: int, g: int, b: int) -> bool:
    return r > 180 and r - b > 35


def _yellow_pred(r: int, g: int, b: int) -> bool:
    return r > 190 and g > 170 and b < 120


def _assert_block_color(pixel: tuple[int, ...], kind: str) -> None:
    r, g, b = pixel[:3]
    if kind == "red":
        assert r > 140 and g < 115 and b < 115, (kind, pixel)
    elif kind == "green":
        assert g > 130 and r < 125 and b < 130, (kind, pixel)
    elif kind == "blue":
        assert b > 140 and r < 125 and g < 135, (kind, pixel)
    elif kind == "yellow":
        assert r > 140 and g > 130 and b < 125, (kind, pixel)
    else:
        raise AssertionError(f"unknown block kind: {kind}")



def test_set_clip_framing_registered_and_closeout_filtered() -> None:
    from clipwright.services.agent_loop import build_tools
    from clipwright.services.capability_matrix import TIER_MAP
    from clipwright.tool import register_builtin_tools
    from clipwright.tool.clip_framing_tool import SetClipFramingTool
    from clipwright.tool.registry import ToolRegistry

    assert TIER_MAP == {}
    register_builtin_tools()
    tool = ToolRegistry.get("set_clip_framing")
    assert isinstance(tool, SetClipFramingTool)
    assert tool.capability == "set_clip_framing"
    assert tool.permission_tier == "write_local"
    assert tool.dry_run_capable is True
    assert {"master", "edit", "animation"} <= set(tool.supported_agents)
    assert ToolRegistry.resolve_capability("set_clip_framing") is tool

    normal_names = {t["function"]["name"] for t in build_tools(closeout=False)}
    closeout_names = {t["function"]["name"] for t in build_tools(closeout=True)}
    assert "set_clip_framing" in normal_names
    assert "set_clip_framing" not in closeout_names


async def test_set_clip_framing_validates_normalizes_sorts_and_attaches() -> None:
    from clipwright.schema.tool import ToolStatus
    from clipwright.tool.clip_framing_tool import SetClipFramingTool

    tl = make_talking_head_timeline(video_path="speaker.mp4", duration_sec=3.0, framing_keyframes=[])
    clip_id = tl.tracks[0].clips[0].id
    tool = SetClipFramingTool()
    raw = [
        {
            "time_sec": 2.0,
            "scale": 0.65,
            "translate_x": -0.25,
            "translate_y": 0.05,
            "border_radius": 18,
            "easing": "ease_in_out",
            "crop_rect": {"x": 0.1, "y": 0.05, "w": 0.8, "h": 0.9},
        },
        {"time_sec": 0.0, "easing": "ease-out"},
    ]

    dry = await tool.execute(clip_id=clip_id, framing_keyframes=raw, timeline=tl, dry_run=True)
    assert dry.status == ToolStatus.SUCCESS
    assert dry.output["dry_run"] is True and dry.output["count"] == 2
    assert tl.tracks[0].clips[0].framing_keyframes == []
    normalized = dry.output["framing_keyframes"]
    assert [kf["time_sec"] for kf in normalized] == [0.0, 2.0]
    assert normalized[0]["scale"] == pytest.approx(1.0)
    assert normalized[0]["translate_x"] == pytest.approx(0.0)
    assert normalized[0]["translate_y"] == pytest.approx(0.0)
    assert normalized[0]["border_radius"] == pytest.approx(0.0)
    assert normalized[0]["easing"] == "ease-out"
    assert normalized[1]["scale"] == pytest.approx(0.65)
    assert normalized[1]["translate_x"] == pytest.approx(-0.25)
    assert normalized[1]["border_radius"] == pytest.approx(18.0)
    assert normalized[1]["easing"] == "ease-in-out"
    assert normalized[1]["crop_rect"] == {"x": 0.1, "y": 0.05, "w": 0.8, "h": 0.9}

    attached_res = await tool.execute(clip_id=clip_id, framing_keyframes=raw, timeline=tl)
    assert attached_res.status == ToolStatus.SUCCESS
    attached = tl.tracks[0].clips[0].framing_keyframes
    assert attached == attached_res.output["framing_keyframes"]
    assert all(isinstance(kf, dict) for kf in attached)

    tl_dict = tl.model_dump()
    tl_dict["tracks"][0]["clips"][0]["framing_keyframes"] = []
    dict_res = await tool.execute(clip_id=clip_id, framing_keyframes=raw, timeline=tl_dict)
    assert dict_res.status == ToolStatus.SUCCESS
    assert len(tl_dict["tracks"][0]["clips"][0]["framing_keyframes"]) == 2


async def test_set_clip_framing_rejects_invalid_inputs_without_raising() -> None:
    from clipwright.schema.tool import ToolStatus
    from clipwright.tool.clip_framing_tool import SetClipFramingTool

    tl = make_talking_head_timeline(video_path="speaker.mp4", duration_sec=3.0, framing_keyframes=[])
    clip_id = tl.tracks[0].clips[0].id
    tool = SetClipFramingTool()
    invalid_cases: list[tuple[str, Any, Any]] = [
        ("missing_clip", [{"time_sec": 0.0}], None),
        ("", [{"time_sec": 0.0}], None),
        (clip_id, [{"time_sec": 0.0}], None),
        (clip_id, {"time_sec": 0.0}, tl),
        (clip_id, [{"scale": 1.0}], tl),
        (clip_id, [{"time_sec": -0.1}], tl),
        (clip_id, [{"time_sec": 3.5}], tl),
        (clip_id, [{"time_sec": 0.0, "scale": 0}], tl),
        (clip_id, [{"time_sec": 0.0, "scale": -1.0}], tl),
        (clip_id, [{"time_sec": 0.0, "scale": float("nan")}], tl),
        (clip_id, [{"time_sec": 0.0, "scale": float("inf")}], tl),
        (clip_id, [{"time_sec": 0.0, "translate_x": float("nan")}], tl),
        (clip_id, [{"time_sec": 0.0, "border_radius": -2}], tl),
        (clip_id, [{"time_sec": 0.0, "easing": "wobble"}], tl),
        (clip_id, [{"time_sec": 0.0, "easing": "cubic-bezier(1.5, 0, 0.5, 1)"}], tl),
        (clip_id, [{"time_sec": 0.0, "x_offset": 0.1}], tl),
        (clip_id, [{"time_sec": 0.0, "crop_rect": {"x": 0.6, "y": 0.0, "w": 0.5, "h": 1.0}}], tl),
        (clip_id, [{"time_sec": 0.0, "crop_rect": {"x": 0.1, "y": 0.1, "w": 0.2}}], tl),
        (clip_id, [{"time_sec": 0.0, "crop_zoom": 0.0}], tl),
        (clip_id, ["not-a-dict"], tl),
        (clip_id, [], "not-a-timeline-object"),
    ]
    for cid, kfs, timeline_arg in invalid_cases:
        res = await tool.execute(clip_id=cid, framing_keyframes=kfs, timeline=timeline_arg)
        assert res.status == ToolStatus.ERROR, (cid, kfs)
        assert res.error and (res.output or {}).get("success") is False


async def test_set_clip_framing_task_blackboard_persist_cas_and_surface_injection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from clipwright.services import task_blackboard as bb
    from clipwright.tool import register_builtin_tools
    from clipwright.tool import surface as sf
    from clipwright.schema.tool import ToolStatus
    from clipwright.tool.clip_framing_tool import SetClipFramingTool

    tid = "task_m4_framing_bb"
    bb.reset(tid)
    try:
        tl = make_talking_head_timeline(
            video_path="speaker.mp4", duration_sec=3.0, framing_keyframes=[]
        )
        clip_id = tl.tracks[0].clips[0].id
        base = tl.model_dump(mode="json")
        base["tracks"][0]["name"] = "口播主轨-保真"
        base["tracks"][0]["clips"][0]["metadata"]["custom_sentinel"] = "keep-me"
        bb.put(tid, "final_timeline", copy.deepcopy(base), by="animation")
        bb.put(tid, "timeline", copy.deepcopy(base), by="edit")
        rev_before = bb.revision(tid)

        kfs = [
            {
                "time_sec": 0.0, "scale": 1.0, "translate_x": 0.0,
                "translate_y": 0.0, "border_radius": 0.0, "easing": "ease_in_out",
            },
            {
                "time_sec": 1.2, "scale": 0.62, "translate_x": -0.24,
                "translate_y": 0.0, "border_radius": 20.0, "easing": "ease_in_out",
            },
        ]
        tool = SetClipFramingTool()
        res = await tool.execute(task_id=tid, clip_id=clip_id, framing_keyframes=kfs)
        assert res.status == ToolStatus.SUCCESS, res.error
        assert res.output["timeline_source"] == "task_blackboard"
        assert res.output["written"] is True
        assert res.output["revision"] == bb.revision(tid) > rev_before
        assert set(res.output["timeline_keys"]) == {"final_timeline", "timeline"}

        board = bb.get(tid)
        for key in ("final_timeline", "timeline"):
            saved = board[key]
            assert saved["tracks"][0]["name"] == "口播主轨-保真"
            clip = saved["tracks"][0]["clips"][0]
            assert clip["metadata"]["custom_sentinel"] == "keep-me"
            assert len(clip["framing_keyframes"]) == 2
            assert clip["framing_keyframes"][1]["translate_x"] == pytest.approx(-0.24)
            assert len(saved["tracks"]) == len(base["tracks"])
            assert saved["tracks"][1]["clips"][0]["metadata"]["layer"] == "main_anim"

        from clipwright.animation.layout_solver import LayoutSolver
        from clipwright.schema.timeline import Timeline

        saved_timeline = Timeline(**board["final_timeline"])
        layout = LayoutSolver().solve_tracks(saved_timeline)
        assert len(layout["framing_boxes"]) == 2

        # surface.execute 按 tool schema 的 task_id 属性自动注入任务 ID
        register_builtin_tools()
        task = SimpleNamespace(id=tid, request=SimpleNamespace(topic="", extra={}))
        kfs2 = [
            {
                "time_sec": 0.0, "scale": 1.0, "translate_x": 0.0,
                "translate_y": 0.0, "border_radius": 0.0, "easing": "linear",
            },
            {
                "time_sec": 2.0, "scale": 0.7, "translate_x": -0.2,
                "translate_y": 0.0, "border_radius": 14.0, "easing": "linear",
            },
        ]
        payload = await sf.execute(
            "set_clip_framing",
            {"clip_id": clip_id, "framing_keyframes": kfs2},
            task=task,
        )
        assert payload["status"] == "ok", payload.get("error")
        assert payload["output"]["timeline_source"] == "task_blackboard"
        assert payload["output"]["written"] is True
        refreshed = bb.get(tid)["final_timeline"]["tracks"][0]["clips"][0]
        assert len(refreshed["framing_keyframes"]) == 2
        assert refreshed["framing_keyframes"][1]["scale"] == pytest.approx(0.7)

        # CAS 冲突：读取后黑板被另一写者推进版本 → 工具返回 ERROR 且不改时间线
        orig_commit = bb.commit

        def _racing_commit(task_id, data, *, by="", expect_revision=None):
            bb.put(task_id, "unrelated_key", 1, by="test")
            return orig_commit(task_id, data, by=by, expect_revision=expect_revision)

        monkeypatch.setattr(bb, "commit", _racing_commit)
        conflict = await tool.execute(
            task_id=tid, clip_id=clip_id, framing_keyframes=kfs
        )
        assert conflict.status == ToolStatus.ERROR
        assert "CAS" in (conflict.error or "") or "冲突" in (conflict.error or "")
        after_conflict = bb.get(tid)["final_timeline"]["tracks"][0]["clips"][0]
        assert after_conflict["framing_keyframes"][1]["scale"] == pytest.approx(0.7)
    finally:
        bb.reset(tid)


async def test_set_clip_framing_none_missing_and_no_path_reads(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from clipwright.schema.tool import ToolStatus
    from clipwright.tool.clip_framing_tool import SetClipFramingTool

    tl = make_talking_head_timeline(video_path="speaker.mp4", duration_sec=3.0, framing_keyframes=[])
    clip_id = tl.tracks[0].clips[0].id
    tool = SetClipFramingTool()
    kfs = [{"time_sec": 0.0, "scale": 0.8, "translate_x": -0.1, "easing": "linear"}]

    # 缺失/None 必须 ERROR；显式 [] 才是清空
    res_none = await tool.execute(clip_id=clip_id, framing_keyframes=None, timeline=tl)
    assert res_none.status == ToolStatus.ERROR and "framing_keyframes" in (res_none.error or "")
    res_missing = await tool.execute(clip_id=clip_id, timeline=tl)
    assert res_missing.status == ToolStatus.ERROR
    seeded = await tool.execute(clip_id=clip_id, framing_keyframes=kfs, timeline=tl)
    assert seeded.status == ToolStatus.SUCCESS
    assert len(tl.tracks[0].clips[0].framing_keyframes) == 1
    res_clear = await tool.execute(clip_id=clip_id, framing_keyframes=[], timeline=tl)
    assert res_clear.status == ToolStatus.SUCCESS
    assert tl.tracks[0].clips[0].framing_keyframes == []

    # 内联 JSON 对象可用；本地文件路径字符串绝不被读取
    inline = await tool.execute(
        clip_id=clip_id,
        framing_keyframes=kfs,
        timeline=json.dumps(tl.model_dump(mode="json")),
    )
    assert inline.status == ToolStatus.SUCCESS

    path_file = tmp_path / "secret_timeline.json"
    path_file.write_text(json.dumps(tl.model_dump(mode="json")), encoding="utf-8")
    reads = {"n": 0}

    def _boom(self: Path, *args: Any, **kwargs: Any) -> str:
        reads["n"] += 1
        raise AssertionError("SetClipFramingTool 不得读取本地文件路径")

    monkeypatch.setattr(Path, "read_text", _boom)
    path_res = await tool.execute(
        clip_id=clip_id, framing_keyframes=kfs, timeline=str(path_file)
    )
    assert path_res.status == ToolStatus.ERROR
    assert reads["n"] == 0


def test_layout_solver_solve_tracks_and_avoid_boxes_zero_overlap() -> None:
    from clipwright.animation.layout_solver import LayoutSolver
    from clipwright.schema.scene_graph import AnimationSceneGraph
    from clipwright.schema.timeline import Clip, Timeline, Track

    solver = LayoutSolver()
    tl_static = make_talking_head_timeline(
        video_path="speaker.mp4", duration_sec=3.0, framing_keyframes=[]
    )
    static_layout = solver.solve_tracks(tl_static)
    assert static_layout["clip_count"] >= 2
    static_box = static_layout["boxes"][0]
    assert static_box["identity"] is True
    assert (static_box["x"], static_box["y"], static_box["w"], static_box["h"]) == (0.0, 0.0, 1.0, 1.0)

    kfs = [
        {
            "time_sec": 0.0, "scale": 1.0, "translate_x": 0.0,
            "translate_y": 0.0, "border_radius": 0.0, "easing": "ease-in-out",
        },
        {
            "time_sec": 1.5, "scale": 0.55, "translate_x": -0.25,
            "translate_y": 0.0, "border_radius": 18.0, "easing": "ease-in-out",
        },
    ]
    tl_framed = Timeline(
        id="tl_framed_layout", width=1920, height=1080, fps=30, duration_sec=2.0,
        tracks=[
            Track(
                id="t_v", name="video", kind="video", index=0,
                clips=[
                    Clip(
                        id="clip_v", kind="video", asset_id="speaker.mp4", track_id="t_v",
                        start_sec=0.0, duration_sec=2.0, framing_keyframes=kfs,
                    )
                ],
            )
        ],
    )
    framed_layout = solver.solve_tracks(tl_framed)
    assert len(framed_layout["framing_boxes"]) == 2
    last_box = framed_layout["boxes"][-1]
    assert last_box["time_sec"] == pytest.approx(1.5)
    assert last_box["w"] == pytest.approx(0.55)
    assert last_box["h"] == pytest.approx(0.55)
    assert last_box["x"] == pytest.approx(0.5 - 0.25 - 0.55 / 2.0)
    assert last_box["y"] == pytest.approx(0.5 - 0.55 / 2.0)

    avoid = [{"x": 0.04, "y": 0.12, "w": 0.36, "h": 0.62, "label": "face"}]
    graph = AnimationSceneGraph.model_validate(
        {
            "mode": "talking_head",
            "duration_sec": 2.0,
            "layer": "main_anim",
            "avoid_boxes": avoid,
            "nodes": [{"kind": "bullet_list", "items": ["侧边论点1", "侧边论点2"]}],
        }
    )
    mg_def = solver.solve(graph, width=1280, height=720)

    def _iter_boxes(node: Any, ox: float = 0.0, oy: float = 0.0) -> list[tuple[float, float, float, float]]:
        x = ox + float(node.get("x", 0) or 0)
        y = oy + float(node.get("y", 0) or 0)
        w = float(node.get("width", 0) or 0)
        h = float(node.get("height", 0) or 0)
        out = [(x, y, x + w, y + h)] if w > 0 and h > 0 else []
        for child in node.get("children") or []:
            out.extend(_iter_boxes(child, x, y))
        return out

    av = avoid[0]
    avoid_px = (
        float(av["x"]) * 1280.0,
        float(av["y"]) * 720.0,
        (float(av["x"]) + float(av["w"])) * 1280.0,
        (float(av["y"]) + float(av["h"])) * 720.0,
    )
    boxes = []
    for element in mg_def.get("elements") or []:
        boxes.extend(_iter_boxes(element))
    assert boxes, "solver 应产出至少一个带坐标的 MG 元素"
    for box in boxes:
        assert boxes_intersection_area(box, avoid_px) == 0.0


async def test_render_framing_pixel_shift_audio_sync_and_color(
    tmp_path: Path,
    synthetic_media: SyntheticMediaFactory,
    render_tmp_isolation: Any,
) -> None:
    from clipwright.schema.timeline import Clip, Timeline, Track
    from clipwright.services.render import RenderService

    vid = synthetic_media.make_talking_head_video("m4_framing_shift.mp4", duration=1.6)
    wav = synthetic_media.make_audio_wav("m4_framing_shift.wav", duration=1.6)
    kfs = [
        {
            "time_sec": 0.0, "scale": 1.0, "translate_x": 0.0,
            "translate_y": 0.0, "border_radius": 0.0, "easing": "ease-out",
        },
        {
            "time_sec": 0.4, "scale": 0.72, "translate_x": -0.22,
            "translate_y": 0.0, "border_radius": 24.0, "easing": "ease-out",
        },
        {
            "time_sec": 1.6, "scale": 0.72, "translate_x": -0.22,
            "translate_y": 0.0, "border_radius": 24.0, "easing": "ease-out",
        },
    ]
    tl = Timeline(
        id="tl_m4_framing_render", width=640, height=360, fps=12, duration_sec=1.6,
        tracks=[
            Track(
                id="t_video", name="video", kind="video", index=0,
                clips=[
                    Clip(
                        id="clip_video_0", kind="video", asset_id=str(vid), track_id="t_video",
                        start_sec=0.0, duration_sec=1.6, framing_keyframes=kfs,
                        metadata={"local_path": str(vid)},
                    )
                ],
            )
        ],
    )
    svc = RenderService(work_dir=str(tmp_path / "wd_m4_framing"))
    out_mp4 = tmp_path / "m4_framed.mp4"
    res = await svc.render(
        tl, str(out_mp4), width=640, height=360, fps=12,
        audio_file_path=str(wav), force_render=True,
    )
    assert res.success is True, res.error
    target = Path(res.output_path or out_mp4)
    info = probe_mp4(target)
    assert info["video"] is not None
    assert info.get("has_audio") is True
    assert info.get("color_space") == "bt709"
    assert_av_sync(info, max_drift_sec=0.15, expected_duration=1.6)

    f0 = _extract_frame_rgb(target, 0.05, tmp_path / "m4_f0.png")
    f1 = _extract_frame_rgb(target, 1.3, tmp_path / "m4_f1.png")

    def _warm_centroid_x(img: Any) -> float:
        w, h = img.size
        xs: list[int] = []
        for y in range(0, h, 8):
            for x in range(0, w, 8):
                r, g, b = img.getpixel((x, y))[:3]
                if r > 180 and r - b > 35:
                    xs.append(x)
        return sum(xs) / len(xs) if xs else w / 2.0

    assert _warm_centroid_x(f1) < _warm_centroid_x(f0) - 40.0


async def test_render_framing_rounded_corners_and_legacy_empty_compat(
    tmp_path: Path,
    synthetic_media: SyntheticMediaFactory,
    render_tmp_isolation: Any,
) -> None:
    from clipwright.schema.timeline import Clip, Timeline, Track
    from clipwright.services.render import RenderService

    bright_vid = synthetic_media.make_bg_video(
        "m4_bright.mp4", duration=0.8, size=(320, 180), fps=8,
        color="#e8e8e8", with_audio=False,
    )
    kfs = [
        {
            "time_sec": 0.0, "scale": 0.9, "translate_x": 0.0,
            "translate_y": 0.0, "border_radius": 60.0, "easing": "linear",
        },
        {
            "time_sec": 0.8, "scale": 0.9, "translate_x": 0.0,
            "translate_y": 0.0, "border_radius": 60.0, "easing": "linear",
        },
    ]
    tl = Timeline(
        id="tl_m4_round", width=320, height=180, fps=8, duration_sec=0.8,
        tracks=[
            Track(
                id="t_v", name="video", kind="video", index=0,
                clips=[
                    Clip(
                        id="clip_round", kind="video", asset_id=str(bright_vid), track_id="t_v",
                        start_sec=0.0, duration_sec=0.8, framing_keyframes=kfs,
                        metadata={"local_path": str(bright_vid)},
                    )
                ],
            )
        ],
    )
    svc = RenderService(work_dir=str(tmp_path / "wd_m4_round"))
    out_round = tmp_path / "m4_round.mp4"
    res = await svc.render(tl, str(out_round), width=320, height=180, fps=8, force_render=True)
    assert res.success is True, res.error
    img = _extract_frame_rgb(Path(res.output_path or out_round), 0.4, tmp_path / "m4_round.png")
    center = img.getpixel((160, 90))[:3]
    corner = img.getpixel((24, 16))[:3]
    assert min(center) >= 150
    assert max(corner) <= 48

    legacy_vid = synthetic_media.make_bg_video(
        "m4_legacy_bg.mp4", duration=0.6, size=(320, 180), fps=8, with_audio=False
    )
    legacy_tl = Timeline(
        id="tl_m4_legacy", width=320, height=180, fps=8, duration_sec=0.6,
        tracks=[
            Track(
                id="t_v", name="video", kind="video", index=0,
                clips=[
                    Clip(
                        id="clip_legacy", kind="video", asset_id=str(legacy_vid), track_id="t_v",
                        start_sec=0.0, duration_sec=0.6,
                        metadata={"local_path": str(legacy_vid)},
                    )
                ],
            )
        ],
    )
    assert legacy_tl.tracks[0].clips[0].framing_keyframes == []
    out_legacy = tmp_path / "m4_legacy.mp4"
    res_legacy = await svc.render(
        legacy_tl, str(out_legacy), width=320, height=180, fps=8, force_render=True
    )
    assert res_legacy.success is True, res_legacy.error
    assert probe_mp4(res_legacy.output_path or out_legacy)["video"] is not None


async def test_render_framing_normalizes_source_fps_time_mapping(
    tmp_path: Path,
    synthetic_media: SyntheticMediaFactory,
    render_tmp_isolation: Any,
) -> None:
    from clipwright.services.render import RenderService

    src = _write_moving_marker_video(
        tmp_path / "m4_moving_25fps.mp4",
        duration=2.0, fps=25.0, start_x=40.0, speed_px_per_sec=240.0, marker_size=44,
    )
    wav = synthetic_media.make_audio_wav("m4_fps_map.wav", duration=2.0)
    kfs = [
        {
            "time_sec": 0.0, "scale": 1.0, "translate_x": 0.0,
            "translate_y": 0.0, "border_radius": 0.0, "easing": "linear",
        },
        {
            "time_sec": 2.0, "scale": 1.0, "translate_x": 0.0,
            "translate_y": 0.0, "border_radius": 0.0, "easing": "linear",
        },
    ]
    # 源 25fps → 时间线 12fps：若 zoompan 前不重采样，内容会 0.48x 慢放
    tl = _single_video_timeline(
        src, duration_sec=2.0, width=640, height=360, fps=12, framing_keyframes=kfs
    )
    svc = RenderService(work_dir=str(tmp_path / "wd_m4_fps_map"))
    out_mp4 = tmp_path / "m4_fps_map.mp4"
    res = await svc.render(
        tl, str(out_mp4), width=640, height=360, fps=12,
        audio_file_path=str(wav), force_render=True,
    )
    assert res.success is True, res.error
    target = Path(res.output_path or out_mp4)
    info = probe_mp4(target)
    assert info["video"] is not None and info.get("has_audio") is True
    assert_av_sync(info, max_drift_sec=0.15, expected_duration=2.0)

    f10 = _extract_frame_rgb(target, 1.0, tmp_path / "m4_fps_t10.png")
    f15 = _extract_frame_rgb(target, 1.5, tmp_path / "m4_fps_t15.png")
    c10 = _centroid_xy(f10, _yellow_pred, step=1)
    c15 = _centroid_xy(f15, _yellow_pred, step=1)
    assert c10 is not None and c15 is not None
    # 标记中心 = start_x + speed * t + marker_size/2；慢放 0.48x 会偏 100px 以上
    assert abs(c10[0] - (40.0 + 240.0 * 1.0 + 22.0)) <= 28.0, c10
    assert abs(c15[0] - (40.0 + 240.0 * 1.5 + 22.0)) <= 28.0, c15


async def test_render_framing_arbitrary_scale_and_translate_not_truncated(
    tmp_path: Path,
    synthetic_media: SyntheticMediaFactory,
    render_tmp_isolation: Any,
) -> None:
    from clipwright.services.render import RenderService

    src = synthetic_media.make_talking_head_video(
        "m4_scale_tx_src.mp4", duration=0.8, size=(640, 360), fps=25, anchor="center"
    )

    async def _render_case(tag: str, kfs: list[dict[str, Any]]) -> Any:
        tl = _single_video_timeline(
            src, duration_sec=0.8, width=640, height=360, fps=10, framing_keyframes=kfs
        )
        svc = RenderService(work_dir=str(tmp_path / f"wd_{tag}"))
        out = tmp_path / f"{tag}.mp4"
        res = await svc.render(tl, str(out), width=640, height=360, fps=10, force_render=True)
        assert res.success is True, res.error
        return _extract_frame_rgb(Path(res.output_path or out), 0.4, tmp_path / f"{tag}.png")

    # scale=0.5, tx=-0.25：内容占左半（源中心 320 → 输出 160），右半黑底
    kfs_half = [
        {
            "time_sec": 0.0, "scale": 0.5, "translate_x": -0.25,
            "translate_y": 0.0, "border_radius": 0.0, "easing": "linear",
        },
        {
            "time_sec": 0.8, "scale": 0.5, "translate_x": -0.25,
            "translate_y": 0.0, "border_radius": 0.0, "easing": "linear",
        },
    ]
    img_half = await _render_case("m4_half_left", kfs_half)
    center_half = _centroid_xy(img_half, _warm_pred, step=2)
    assert center_half is not None
    assert abs(center_half[0] - 160.0) <= 18.0, center_half
    assert abs(center_half[1] - 151.0) <= 16.0, center_half
    assert max(img_half.getpixel((560, 90))[:3]) <= 14
    assert max(img_half.getpixel((80, 90))[:3]) > 20

    # scale=1.0, tx=-0.3：整幅左移 192px（源中心 320 → 128），右侧 30% 为黑底
    kfs_shift = [
        {
            "time_sec": 0.0, "scale": 1.0, "translate_x": -0.3,
            "translate_y": 0.0, "border_radius": 0.0, "easing": "linear",
        },
        {
            "time_sec": 0.8, "scale": 1.0, "translate_x": -0.3,
            "translate_y": 0.0, "border_radius": 0.0, "easing": "linear",
        },
    ]
    img_shift = await _render_case("m4_pure_tx_left", kfs_shift)
    center_shift = _centroid_xy(img_shift, _warm_pred, step=2)
    assert center_shift is not None
    assert abs(center_shift[0] - 128.0) <= 18.0, center_shift
    assert abs(center_shift[1] - 122.0) <= 16.0, center_shift
    assert max(img_shift.getpixel((560, 100))[:3]) <= 14
    assert max(img_shift.getpixel((100, 250))[:3]) > 80


async def test_render_framing_crop_rect_matches_frontend_cover_fit(
    tmp_path: Path,
    render_tmp_isolation: Any,
) -> None:
    from clipwright.services.render import RenderService

    src = _write_color_blocks_video(tmp_path / "m4_blocks.mp4", duration=0.5, fps=8, size=(640, 360))

    async def _render_crop(tag: str, crop_rect: dict[str, float]) -> Any:
        kfs = [
            {
                "time_sec": 0.0, "scale": 1.0, "translate_x": 0.0,
                "translate_y": 0.0, "border_radius": 0.0, "easing": "linear",
                "crop_rect": crop_rect,
            },
            {
                "time_sec": 0.5, "scale": 1.0, "translate_x": 0.0,
                "translate_y": 0.0, "border_radius": 0.0, "easing": "linear",
                "crop_rect": crop_rect,
            },
        ]
        tl = _single_video_timeline(
            src, duration_sec=0.5, width=640, height=360, fps=8, framing_keyframes=kfs
        )
        svc = RenderService(work_dir=str(tmp_path / f"wd_{tag}"))
        out = tmp_path / f"{tag}.mp4"
        res = await svc.render(tl, str(out), width=640, height=360, fps=8, force_render=True)
        assert res.success is True, res.error
        return _extract_frame_rgb(Path(res.output_path or out), 0.25, tmp_path / f"{tag}.png")

    # 高窄裁切 x=.05,y=.1,w=.5,h=.7：cover 取 crop 内 16:9 有效框 (32,72,320,180)
    # → 输出红绿分界 x=576、蓝黄分界 y=216（非单轴 min 均匀缩放）
    img_tall = await _render_crop("m4_crop_tall", {"x": 0.05, "y": 0.1, "w": 0.5, "h": 0.7})
    _assert_block_color(img_tall.getpixel((400, 100)), "red")
    _assert_block_color(img_tall.getpixel((540, 100)), "red")
    _assert_block_color(img_tall.getpixel((600, 100)), "green")
    _assert_block_color(img_tall.getpixel((400, 300)), "blue")
    _assert_block_color(img_tall.getpixel((600, 300)), "yellow")

    # 宽扁裁切 x=.05,y=.05,w=.9,h=.35：cover 按高度取满 → 有效框 (208,18,224,126)
    # → 输出全高仅映射源上半，左半红 / 右半绿
    img_wide = await _render_crop("m4_crop_wide", {"x": 0.05, "y": 0.05, "w": 0.9, "h": 0.35})
    _assert_block_color(img_wide.getpixel((100, 90)), "red")
    _assert_block_color(img_wide.getpixel((100, 270)), "red")
    _assert_block_color(img_wide.getpixel((500, 90)), "green")
    _assert_block_color(img_wide.getpixel((500, 270)), "green")



def test_extract_segments_framing_fallback_and_trim_cache_key(
    tmp_path: Path, render_tmp_isolation: Any
) -> None:
    from clipwright.schema.timeline import Clip, Timeline, Track
    from clipwright.services.render import (
        RenderService,
        _normalize_framing_keyframes,
        _trim_cache_key,
    )

    dummy = tmp_path / "a.mp4"
    dummy.write_bytes(b"dummy-media")
    kfs = [
        {
            "time_sec": 0.0, "scale": 0.8, "translate_x": -0.1,
            "translate_y": 0.0, "border_radius": 12.0, "easing": "ease_in_out",
        },
        {
            "time_sec": 1.0, "scale": 0.8, "translate_x": -0.1,
            "translate_y": 0.0, "border_radius": 12.0, "easing": "ease_in_out",
        },
    ]
    tl_top = Timeline(
        id="tl_top_kf", width=640, height=360, fps=25, duration_sec=1.0,
        tracks=[
            Track(
                id="t_v", name="v", kind="video", index=0,
                clips=[
                    Clip(
                        id="clip_top", kind="video", asset_id=str(dummy), track_id="t_v",
                        start_sec=0.0, duration_sec=1.0, framing_keyframes=kfs,
                        metadata={"local_path": str(dummy)},
                    )
                ],
            )
        ],
    )
    tl_meta = Timeline(
        id="tl_meta_kf", width=640, height=360, fps=25, duration_sec=1.0,
        tracks=[
            Track(
                id="t_v", name="v", kind="video", index=0,
                clips=[
                    Clip(
                        id="clip_meta", kind="video", asset_id=str(dummy), track_id="t_v",
                        start_sec=0.0, duration_sec=1.0,
                        metadata={"local_path": str(dummy), "framing_keyframes": kfs},
                    )
                ],
            )
        ],
    )
    svc = RenderService(work_dir=str(tmp_path / "wd_m4_extract"))
    top_video = svc._extract_segments(tl_top)[0]
    meta_video = svc._extract_segments(tl_meta)[0]
    assert len(top_video[0]["framing_keyframes"]) == 2
    assert len(meta_video[0]["framing_keyframes"]) == 2
    assert meta_video[0]["framing_keyframes"][0]["time_sec"] == pytest.approx(0.0)

    base = _trim_cache_key("a.mp4", 0.0, 1.0, 640, 360, framing="")
    framed = _trim_cache_key("a.mp4", 0.0, 1.0, 640, 360, framing="digest_a")
    framed_other = _trim_cache_key("a.mp4", 0.0, 1.0, 640, 360, framing="digest_b")
    assert base != framed and framed != framed_other
    assert framed == _trim_cache_key("a.mp4", 0.0, 1.0, 640, 360, framing="digest_a")

    assert _normalize_framing_keyframes(None) == []
    norm = _normalize_framing_keyframes(
        [
            None,
            {"time_sec": -1.0},
            {"time_sec": 0.25, "scale": 0, "easing": "ease_in_out"},
            {
                "time_sec": 0.1, "scale": 0.8, "translate_x": -0.2,
                "border_radius": 10.0, "easing": "ease-out",
            },
        ]
    )
    assert len(norm) == 2
    assert norm[0]["time_sec"] == pytest.approx(0.1)
    assert norm[1]["scale"] == pytest.approx(1.0)
    assert norm[1]["easing"] == "ease-in-out"


def test_speech_beats_word_triggers_caption_band_and_empty_tracks() -> None:
    from clipwright.animation.speech_beats import (
        caption_band_from_timeline,
        extract_speech_beats,
        extract_speech_context,
    )
    from clipwright.schema.scene_graph import AnimationSceneGraph
    from clipwright.schema.timeline import Timeline

    empty = Timeline(id="empty_speech", width=640, height=360, fps=25, duration_sec=2.0, tracks=[])
    assert extract_speech_beats(empty) == []
    assert caption_band_from_timeline(empty)["present"] is False
    empty_ctx = extract_speech_context(empty)
    assert empty_ctx["speech_beat_count"] == 0
    assert empty_ctx["caption_band"]["present"] is False

    tl_empty_words = make_talking_head_timeline(video_path="speaker.mp4", duration_sec=2.0)
    cap_empty = _caption_clip(tl_empty_words)
    cap_empty.metadata = {**(cap_empty.metadata or {}), "words": []}
    assert extract_speech_beats(tl_empty_words) == []

    tl = make_talking_head_timeline(video_path="speaker.mp4", duration_sec=4.0)
    cap = _caption_clip(tl)
    cap.metadata = {
        **(cap.metadata or {}),
        "font_size": 44,
        "position": "bottom",
        "words": [
            {"text": "第一点", "start": 0.2, "end": 0.6, "is_emphasis": False},
            {"text": "核心重点", "start": 0.2, "end": 0.9, "is_emphasis": True},
            {"text": "收束", "start": 1.8, "end": 2.2, "is_emphasis": False},
        ],
    }
    beats = extract_speech_beats(tl)
    assert len(beats) >= 3
    times = [float(b["time_sec"]) for b in beats]
    assert all(nxt > prev + 1e-9 for prev, nxt in zip(times, times[1:]))
    for beat in beats:
        assert {"time_sec", "trigger_sec", "text", "emphasis", "role", "action"} <= set(beat)
        assert beat["time_sec"] == beat["trigger_sec"]
    assert any(b["emphasis"] for b in beats)

    graph = AnimationSceneGraph.model_validate(
        {
            "mode": "talking_head",
            "duration_sec": 4.0,
            "layer": "main_anim",
            "beats": beats,
            "nodes": [{"kind": "bullet_list", "items": ["要点一", "要点二"]}],
        }
    )
    assert len(graph.beats) == len(beats)

    band = caption_band_from_timeline(tl)
    assert band["present"] is True
    assert band["position"] == "bottom"
    assert band["y"] > 0.5 and band["height"] > 0.0
    assert band["y"] + band["height"] <= 1.0 + 1e-6
    assert band["font_size"] == pytest.approx(44.0)
    expected_scaled_font_px = 44.0 * min(640, 360) / 1080.0
    assert band["height_px"] > expected_scaled_font_px

    speech_ctx = extract_speech_context(tl)
    assert speech_ctx["speech_beat_count"] == len(beats)
    assert speech_ctx["emphasis_beat_count"] >= 1
    assert speech_ctx["caption_band"]["present"] is True
    assert speech_ctx["caption_height_px"] > expected_scaled_font_px

    tl_anim_words = make_talking_head_timeline(video_path="speaker.mp4", duration_sec=4.0)
    anim_clip = tl_anim_words.tracks[1].clips[0]
    anim_clip.metadata = {
        **(anim_clip.metadata or {}),
        "words": [
            {"text": "要点一", "start": 0.2, "end": 0.8, "is_emphasis": True},
            {"text": "要点二", "start": 1.8, "end": 2.6},
        ],
    }
    anim_beats = extract_speech_beats(tl_anim_words)
    assert len(anim_beats) >= 2 and any(b["emphasis"] for b in anim_beats)

    tl_text = make_talking_head_timeline(
        video_path="speaker.mp4", duration_sec=2.0, caption_text="这是字幕文本回退"
    )
    text_beats = extract_speech_beats(tl_text)
    assert len(text_beats) >= 1 and "字幕文本回退" in text_beats[0]["text"]

    tl_top = make_talking_head_timeline(
        video_path="speaker.mp4", duration_sec=2.0, caption_text="顶部字幕"
    )
    cap_top = _caption_clip(tl_top)
    cap_top.metadata = {**(cap_top.metadata or {}), "position": "top", "font_size": 36}
    tl_top.subtitle_config = tl_top.subtitle_config.model_copy(update={"position": "top"})
    top_band = caption_band_from_timeline(tl_top)
    assert top_band["position"] == "top" and top_band["y"] < 0.5


def test_autonomous_composition_prompts_guide_without_fixed_split_thresholds() -> None:
    from clipwright.animation.prompting import build_animation_plan, compose_mg_system_prompt
    from clipwright.prompts import (
        ANIMATION_AUTONOMOUS_COMPOSITION_GUIDE,
        COMPOSITION_AUTONOMY_HARNESS_GUIDE,
        LOOP_NORMAL_SYSTEM,
        LOOP_PLAN_ONLY_SYSTEM,
    )
    from clipwright.prompts.engine.animation_prompt import ANIMATION_PROMPT_BASE

    guide = ANIMATION_AUTONOMOUS_COMPOSITION_GUIDE
    assert "不写死分屏条件" in guide
    assert "自主决定" in guide and "set_clip_framing" in guide
    for token in ("侧栏伴随", "平滑侧移分屏", "肩部", "短时全屏"):
        assert token in guide, token
    assert "禁止写死" in guide and "50%" not in guide
    assert guide in ANIMATION_PROMPT_BASE
    assert "frame_subject_detect" in COMPOSITION_AUTONOMY_HARNESS_GUIDE
    assert "set_clip_framing" in COMPOSITION_AUTONOMY_HARNESS_GUIDE
    assert COMPOSITION_AUTONOMY_HARNESS_GUIDE in LOOP_NORMAL_SYSTEM
    assert COMPOSITION_AUTONOMY_HARNESS_GUIDE in LOOP_PLAN_ONLY_SYSTEM

    plan = build_animation_plan("口播要点讲解", duration_sec=3.0)
    prompt = compose_mg_system_prompt(plan)
    assert guide in prompt and "set_clip_framing" in prompt
    assert "generate_mg_batch" not in prompt


async def test_animation_agent_composition_context_injection_and_autonomous_prompt(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from clipwright.agents.animation_agent import AnimationAgent
    from clipwright.schema.tool import ToolExecResult, ToolStatus
    from clipwright.tool.base import BaseTool
    from clipwright.tool.registry import ToolRegistry

    agent_src = (REPO_ROOT / "clipwright" / "agents" / "animation_agent.py").read_text(
        encoding="utf-8"
    )
    assert "import cv2" not in agent_src
    assert "import mediapipe" not in agent_src
    assert "frame_subject_detect" in agent_src
    # 生产路径不得有任何针对测试 monkeypatch/__dict__ 的调用检测分支
    assert '"call_tool" in getattr(self, "__dict__"' not in agent_src
    assert "type(self).call_tool is not BaseAgent.call_tool" not in agent_src

    tl = make_talking_head_timeline(video_path="speaker.mp4", duration_sec=3.0)
    cap = _caption_clip(tl)
    cap.metadata = {
        **(cap.metadata or {}),
        "position": "bottom",
        "font_size": 40,
        "words": [
            {"text": "要点一", "start": 0.2, "end": 0.8, "is_emphasis": True},
            {"text": "要点二", "start": 1.6, "end": 2.3},
        ],
    }
    agent = AnimationAgent()
    calls: dict[str, Any] = {}

    class _FakeSubjectTool(BaseTool):
        name = "_fake_frame_subject_detect"
        capability = "frame_subject_detect"
        capability_priority = 9999
        permission_tier = "read"
        dry_run_capable = True

        async def execute(
            self,
            video_path: str = "",
            start_sec: float = 0.0,
            end_sec: float = 0.0,
            workspace_root: str = "",
            **kwargs: Any,
        ) -> ToolExecResult:
            calls["capability"] = self.capability
            calls["kwargs"] = {
                "video_path": video_path,
                "start_sec": start_sec,
                "end_sec": end_sec,
                "workspace_root": workspace_root,
            }
            return ToolExecResult(
                status=ToolStatus.SUCCESS,
                tool_name=self.name,
                output={
                    "available": True,
                    "provider": "cv_local",
                    "subject_anchor": "left",
                    "safe_zones": {
                        "right": {"x": 0.48, "y": 0.1, "w": 0.48, "h": 0.55},
                        "left": {"x": 0.0, "y": 0.1, "w": 0.36, "h": 0.55},
                    },
                    "recommended_avoid_boxes": [
                        {"x": 0.04, "y": 0.12, "w": 0.36, "h": 0.62, "label": "face"}
                    ],
                    "segments": [{"subject_anchor": "left"}],
                },
            )

    fake_tool = _FakeSubjectTool()
    ToolRegistry.register(fake_tool)
    monkeypatch.setattr(
        "clipwright.tool.capabilities.resolve",
        lambda capability, prefer=None: (
            fake_tool if capability == "frame_subject_detect" else None
        ),
    )
    # 不覆写实例 call_tool、不做任何测试检测：走 BaseAgent 语义能力调用路径
    comp = await agent._assemble_composition_context(tl, None, None)
    assert calls["capability"] == "frame_subject_detect"
    assert str(calls["kwargs"]["video_path"]).endswith("speaker.mp4")
    assert comp["autonomous"] is True
    assert {
        "sidebar_companion",
        "smooth_pan_split_screen",
        "shoulder_floating_card",
        "brief_fullscreen_cutout",
    } <= set(comp["available_composition_modes"])
    assert len(comp["beats"]) >= 2
    assert comp["caption_band"]["y"] > 0.5 and comp["caption_band"]["height"] > 0.0
    assert comp["subject_anchor"] == "left"
    assert comp["safe_zones"]["right"]["w"] > 0.4
    assert comp["recommended_avoid_boxes"]
    assert AnimationAgent._has_meaningful_composition_context(comp) is True

    agent._composition_context = comp
    fields = agent._composition_scene_context_fields()
    for key in (
        "speech_beats",
        "caption_band",
        "subject_anchor",
        "safe_zones",
        "recommended_avoid_boxes",
        "composition_context",
    ):
        assert key in fields
    prompt = agent._format_composition_context_prompt(comp)
    for token in (
        "自主构图与口播节拍上下文",
        "subject_anchor=left",
        "caption_band",
        "speech_beats",
        "recommended_avoid_boxes",
        "set_clip_framing",
        "禁止写死分屏条件",
    ):
        assert token in prompt, token

    agent_unavailable = AnimationAgent()
    monkeypatch.setattr(
        "clipwright.tool.capabilities.resolve", lambda capability, prefer=None: None
    )
    comp_unavailable = await agent_unavailable._assemble_composition_context(tl, None, None)
    assert comp_unavailable["subject_detection"]["reason"] == "capability_unavailable"
    assert comp_unavailable["recommended_avoid_boxes"] == []
    assert comp_unavailable["speech_beat_count"] >= 2
    assert AnimationAgent._format_composition_context_prompt({}) == ""


async def test_animation_agent_execute_injects_composition_context_into_generation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from unittest.mock import AsyncMock

    from clipwright.agents.animation_agent import AnimationAgent
    from clipwright.schema.agent import AgentContext, AgentDecision, AnimationInput
    from clipwright.schema.timeline import Clip, Timeline, Track

    marker = (
        '【逻辑动画】mg_dynamic:{"description":"口播要点展示",'
        '"text":"要点一|要点二","style":"tech_dark"}'
    )
    video_path = str(tmp_path / "speaker_exec.mp4")
    tl = Timeline(
        id="tl_m4_agent_exec", width=640, height=360, fps=25, duration_sec=3.0,
        tracks=[
            Track(
                id="t_v", name="video", kind="video", index=0,
                clips=[
                    Clip(
                        id="clip_v", kind="video", asset_id=video_path, track_id="t_v",
                        start_sec=0.0, duration_sec=3.0,
                        metadata={"local_path": video_path, "description": marker},
                    )
                ],
            ),
            Track(
                id="t_cap", name="caption", kind="caption", index=1,
                clips=[
                    Clip(
                        id="clip_cap", kind="caption", asset_id="", track_id="t_cap",
                        start_sec=0.0, duration_sec=3.0, text="要点一和要点二",
                        metadata={
                            "category": "caption",
                            "position": "bottom",
                            "font_size": 36,
                            "words": [
                                {"text": "要点一", "start": 0.2, "end": 0.8, "is_emphasis": True},
                                {"text": "要点二", "start": 1.4, "end": 2.1},
                            ],
                        },
                    )
                ],
            ),
        ],
    )
    captured: dict[str, Any] = {}

    class _FakeMG:
        def __init__(self) -> None:
            self.generate_count = 0

        async def generate(self, **kwargs: Any) -> dict[str, Any]:
            self.generate_count += 1
            captured.update(kwargs)
            return {
                "success": True,
                "html": "<div class='mg-anim'></div>",
                "mg_def": make_valid_mg_v1(
                    animation_id="m4_comp", duration_sec=3.0, width=640, height=360
                ),
                "method": "llm",
                "fallback_template": None,
                "generation_id": "gen_m4_comp",
            }

        async def generate_best(self, **kwargs: Any) -> dict[str, Any]:
            return await self.generate(**kwargs)

        def _ensure_no_background(self, mg_def: dict[str, Any], *_args: Any, **_kwargs: Any) -> dict[str, Any]:
            return mg_def

    fake_mg = _FakeMG()
    calls = {"subject": 0}

    async def fake_call_tool(capability: str, **kwargs: Any) -> Any:
        assert capability == "frame_subject_detect"
        calls["subject"] += 1
        return SimpleNamespace(
            status="success",
            output={
                "available": True,
                "provider": "cv_local",
                "subject_anchor": "left",
                "safe_zones": {"right": {"x": 0.5, "y": 0.1, "w": 0.45, "h": 0.6}},
                "recommended_avoid_boxes": [
                    {"x": 0.04, "y": 0.12, "w": 0.36, "h": 0.62, "label": "face"}
                ],
                "segments": [],
            },
        )

    class _BoomVision:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            raise AssertionError("无 image_assets 时不应实例化 VisionService")

    agent = AnimationAgent()
    agent.call_tool = fake_call_tool

    async def _noop(*_args: Any, **_kwargs: Any) -> None:
        return None

    monkeypatch.setattr(AnimationAgent, "_resolve_style", AsyncMock(return_value={}))
    monkeypatch.setattr(AnimationAgent, "_search_library_images", AsyncMock(return_value=[]))
    monkeypatch.setattr(AnimationAgent, "_prefetch_mg_dynamic", _noop)
    monkeypatch.setattr(AnimationAgent, "_prefetch_typed_mg", _noop)
    monkeypatch.delenv("CLIPWRIGHT_ANIMATION_AGENTIC_LOOP", raising=False)
    # This case asserts context injection; visual review has a dedicated regression test.
    monkeypatch.setenv("CLIPWRIGHT_ANIMATION_VISUAL_GATE", "0")
    monkeypatch.setattr("clipwright.services.vision.VisionService", _BoomVision)
    monkeypatch.setattr("clipwright.animation.mg.MGGenerator", lambda *a, **k: fake_mg)

    ctx = AgentContext(
        pipeline_id="p_m4_comp",
        persona_id="",
        category_plugin_id="",
        topic="口播构图测试",
        extra_params={},
    )
    inp = AnimationInput(context=ctx, timeline=tl)
    out = await agent.execute(inp, ctx)
    assert out.decision == AgentDecision.PASS
    assert out.generated_mg_count >= 1
    assert calls["subject"] >= 1

    description = str(captured.get("description") or "")
    assert "自主构图与口播节拍上下文（M4）" in description
    assert "set_clip_framing" in description and "禁止写死分屏条件" in description
    assert "要点一" in description and "要点二" in description
    scene_ctx = captured.get("scene_context") or {}
    assert scene_ctx.get("speech_beats")
    assert scene_ctx.get("caption_band", {}).get("y", 0.0) > 0.5
    assert scene_ctx.get("subject_anchor") == "left"
    assert scene_ctx.get("recommended_avoid_boxes")
    assert scene_ctx.get("safe_zones")


def test_context_loader_injects_composition_context_for_harness(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from clipwright.services import context_loader, task_blackboard

    monkeypatch.setattr(task_blackboard, "get", lambda _task_id: None)
    empty_task = SimpleNamespace(id="task_m4_empty", request=SimpleNamespace(topic="", extra={}))
    assert context_loader._composition_context_digest(empty_task, None) == ("", None)

    tl = make_talking_head_timeline(video_path="speaker.mp4", duration_sec=3.0)
    cap = _caption_clip(tl)
    cap.metadata = {
        **(cap.metadata or {}),
        "font_size": 42,
        "position": "bottom",
        "words": [
            {"text": "第一要点", "start": 0.2, "end": 0.8, "is_emphasis": True},
            {"text": "第二要点", "start": 1.5, "end": 2.2},
        ],
    }
    task = SimpleNamespace(
        id="task_m4_composition",
        request=SimpleNamespace(
            topic="口播自主构图",
            extra={
                "workspace_root": str(tmp_path),
                "timeline": tl.model_dump(mode="json"),
                "subject_detection": {
                    "available": True,
                    "provider": "cv_local",
                    "subject_anchor": "left",
                    "safe_zones": {"right": {"x": 0.48, "y": 0.1, "w": 0.48, "h": 0.55}},
                    "recommended_avoid_boxes": [
                        {"x": 0.04, "y": 0.12, "w": 0.36, "h": 0.62, "label": "face"}
                    ],
                },
            },
        ),
        plan=None,
    )
    loaded = context_loader.load(task)
    text = loaded["text"]
    assert "## 口播节拍与自主构图上下文（M4）" in text
    assert "caption_band" in text and "speech_beats" in text
    assert "subject_anchor=left" in text
    assert "recommended_avoid_boxes" in text
    assert "set_clip_framing" in text and "禁止写死分屏条件" in text
    src = next(s for s in loaded["sources"] if s["name"] == "composition_context")
    assert src["speech_beats"] >= 2
    assert src["caption_band"] is True
    assert src["subject_available"] is True

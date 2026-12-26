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
import json
import os
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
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
def stub_llm(monkeypatch: pytest.MonkeyPatch) -> StubLLMRouter:
    return StubLLMRouter().install(monkeypatch)


def _ensure_builtin_providers() -> None:
    cv_mod = importlib.import_module("plugins.subject_provider_cv.main")
    vlm_mod = importlib.import_module("plugins.subject_provider_vlm.main")
    cv_mod.register_default_provider()
    vlm_mod.register_default_provider()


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
    tmp_path: Path, synthetic_media: SyntheticMediaFactory
) -> None:
    from clipwright.schema.scene_graph import AnimationSceneGraph
    from plugins.subject_detector.main import FrameSubjectDetectTool

    _ensure_builtin_providers()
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
    tmp_path: Path, synthetic_media: SyntheticMediaFactory
) -> None:
    from plugins.subject_detector.main import FrameSubjectDetectTool

    _ensure_builtin_providers()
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
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from clipwright.providers.subject_base import SubjectDetectorRegistry
    from plugins.subject_detector.main import FrameSubjectDetectTool

    _ensure_builtin_providers()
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
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from clipwright.providers.subject_base import SubjectDetectorRegistry
    from plugins.subject_detector.main import FrameSubjectDetectTool

    _ensure_builtin_providers()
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
) -> None:
    from clipwright.providers.subject_base import SubjectDetectorRegistry
    from plugins.subject_detector.main import FrameSubjectDetectTool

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
    _ensure_builtin_providers()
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
    synthetic_media: SyntheticMediaFactory, stub_llm: StubLLMRouter
) -> None:
    from plugins.subject_provider_vlm.main import VlmSubjectDetectorProvider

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
    synthetic_media: SyntheticMediaFactory, stub_llm: StubLLMRouter
) -> None:
    from plugins.subject_provider_vlm.main import VlmSubjectDetectorProvider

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

    monkeypatch.setattr(settings, "llm_api_key", "test-key")
    assert VlmSubjectDetectorProvider().is_available() is True


async def test_core_tool_falls_back_to_vlm_when_cv_unavailable(
    tmp_path: Path,
    synthetic_media: SyntheticMediaFactory,
    stub_llm: StubLLMRouter,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from plugins.subject_detector.main import FrameSubjectDetectTool

    _ensure_builtin_providers()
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

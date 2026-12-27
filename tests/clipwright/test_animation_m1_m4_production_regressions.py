"""Production regressions for M1–M4 wiring that milestone fixtures bypassed."""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
from PIL import Image

_TESTS_DIR = Path(__file__).resolve().parent
if str(_TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(_TESTS_DIR))

from e2e_animation_harness import (  # noqa: E402
    apply_e2e_isolation,
    count_lossy_reencodes,
    probe_mp4,
)


@pytest.fixture(autouse=True)
def _isolate_full_animation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    teardown = apply_e2e_isolation(tmp_path, monkeypatch)
    try:
        yield
    finally:
        teardown()


def _write_video(path: Path, images: list[Image.Image], *, fps: float) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    w, h = images[0].size
    cmd = [
        "ffmpeg", "-y", "-loglevel", "error",
        "-f", "rawvideo", "-pix_fmt", "rgb24", "-s", f"{w}x{h}",
        "-r", f"{fps:g}", "-i", "-",
        "-c:v", "libx264", "-preset", "veryfast", "-crf", "16",
        "-pix_fmt", "yuv420p", "-colorspace", "bt709",
        "-color_primaries", "bt709", "-color_trc", "bt709", str(path),
    ]
    proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    assert proc.stdin is not None
    try:
        for img in images:
            proc.stdin.write(img.convert("RGB").tobytes())
        proc.stdin.close()
        stderr = proc.stderr.read() if proc.stderr else b""
        code = proc.wait()
        assert code == 0, stderr.decode("utf-8", errors="replace")[:400]
    except Exception:
        proc.kill()
        raise
    return path


def _solid_video(path: Path, color: tuple[int, int, int], *, size=(640, 360), fps=10, seconds=0.8) -> Path:
    image = Image.new("RGB", size, color)
    return _write_video(path, [image] * max(1, round(fps * seconds)), fps=fps)


def _color_blocks_video(path: Path, *, size=(640, 360), fps=10, seconds=0.8) -> Path:
    w, h = size
    img = Image.new("RGB", size, (220, 40, 40))
    pixels = img.load()
    for y in range(h):
        for x in range(w):
            if x >= w // 2 and y < h // 2:
                pixels[x, y] = (40, 200, 60)
            elif x < w // 2 and y >= h // 2:
                pixels[x, y] = (40, 60, 220)
            elif x >= w // 2 and y >= h // 2:
                pixels[x, y] = (230, 210, 40)
    return _write_video(path, [img] * max(1, round(fps * seconds)), fps=fps)


def _extract_rgb(video: Path, t: float, out: Path) -> Image.Image:
    subprocess.run(
        ["ffmpeg", "-y", "-loglevel", "error", "-ss", f"{t:.3f}", "-i", str(video),
         "-frames:v", "1", str(out)],
        capture_output=True, check=True,
    )
    return Image.open(out).convert("RGB")


def _assert_color(pixel: tuple[int, int, int], expected: str, tol: int = 70) -> None:
    r, g, b = pixel
    if expected == "black":
        assert max(r, g, b) < 48, pixel
        return
    targets = {
        "red": (220, 40, 40),
        "green": (40, 200, 60),
        "blue": (40, 60, 220),
        "yellow": (230, 210, 40),
        "pip_red": (220, 40, 40),
    }
    tr, tg, tb = targets[expected]
    assert abs(r - tr) + abs(g - tg) + abs(b - tb) <= tol * 2, (expected, pixel)


@pytest.mark.asyncio
async def test_mixed_render_keeps_lossy_passes_within_two_and_renders_all_layers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from clipwright.schema.subtitle import SubtitleProductionConfig
    from clipwright.schema.timeline import Clip, ClipKind, Timeline, Track
    from clipwright.services import render as render_mod
    from clipwright.services.render import RenderService
    from clipwright.tool.registry import ToolRegistry
    from plugins.subtitle_builtin.main import SubtitleBuiltinPlugin

    base = tmp_path / "base.mp4"
    subprocess.run([
        "ffmpeg", "-y", "-loglevel", "error",
        "-f", "lavfi", "-i", "color=c=0x1e3a8a:s=320x180:r=10:d=2",
        "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=44100:duration=2",
        "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", "-shortest", str(base),
    ], capture_output=True, check=True)
    pip = tmp_path / "pip.png"
    Image.new("RGB", (80, 80), (220, 40, 40)).save(pip)

    def box_mg(anim_id: str, color: str, x: int, y: int) -> dict[str, Any]:
        return {
            "animation_id": anim_id, "width": 320, "height": 180, "duration_sec": 2.0,
            "style": {"background": "transparent"},
            "elements": [{
                "type": "shape", "shape": "rect", "x": x, "y": y, "width": 100, "height": 30,
                "background": color,
                "keyframes": [{"time": 0.0, "opacity": 1.0}, {"time": 2.0, "opacity": 1.0}],
            }],
        }

    tracks = [
        Track(id="v", kind=ClipKind.VIDEO, index=0, clips=[Clip(
            id="v1", kind=ClipKind.VIDEO, asset_id=str(base), track_id="v",
            start_sec=0, duration_sec=2, metadata={"local_path": str(base)},
        )]),
        Track(id="pip", kind=ClipKind.IMAGE, index=1, clips=[Clip(
            id="p1", kind=ClipKind.IMAGE, asset_id=str(pip), track_id="pip",
            start_sec=0.2, duration_sec=1.4,
            image_rect={"x": 0.68, "y": 0.06, "w": 0.24, "h": 0.28},
            metadata={"local_path": str(pip)},
        )]),
        Track(id="anim", kind=ClipKind.ANIMATION, index=2, metadata={"layer": "main_anim"}, clips=[Clip(
            id="a1", kind=ClipKind.ANIMATION, asset_id="", track_id="anim",
            start_sec=0.0, duration_sec=2.0, text="主标题",
            metadata={"renderer": "mg_hyperframes", "mg_html": "",
                      "mg_def": box_mg("mixed_main", "#22c55e", 20, 20), "mg_params": {}},
        )]),
        Track(id="anim2", kind=ClipKind.ANIMATION, index=3, metadata={"layer": "accent_anim"}, clips=[Clip(
            id="a2", kind=ClipKind.ANIMATION, asset_id="", track_id="anim2",
            start_sec=0.0, duration_sec=2.0, text="强调",
            metadata={"renderer": "mg_hyperframes", "mg_html": "",
                      "mg_def": box_mg("mixed_accent", "#facc15", 20, 140), "mg_params": {}},
        )]),
        Track(id="txt", kind=ClipKind.TEXT, index=4, clips=[Clip(
            id="t1", kind=ClipKind.TEXT, asset_id="", track_id="txt",
            start_sec=0.0, duration_sec=2.0, text="顶部文字",
            metadata={"position": "top"},
        )]),
        Track(id="cap", kind=ClipKind.CAPTION, index=5, clips=[Clip(
            id="c1", kind=ClipKind.CAPTION, asset_id="", track_id="cap",
            start_sec=0.0, duration_sec=2.0, text="底部生产字幕",
            metadata={"category": "caption"},
        )]),
    ]
    timeline = Timeline(
        id="mixed_layers", width=320, height=180, fps=10.0, duration_sec=2.0,
        subtitle_config=SubtitleProductionConfig(
            enabled=True, font_size=28, max_chars_per_line=12, position="bottom", stroke_width=1.0,
        ),
        tracks=tracks,
    )

    cmds: list[list[str]] = []
    orig = render_mod.run_tracked_ff

    def spy(cmd, **kw):
        cmds.append(list(cmd))
        return orig(cmd, **kw)

    monkeypatch.setattr(render_mod, "run_tracked_ff", spy)
    plugin = SubtitleBuiltinPlugin()
    for contrib in plugin.contributions():
        ToolRegistry.register(contrib.object, plugin_id="_test_prod_subtitle")
    try:
        svc = RenderService(work_dir=str(tmp_path / "wd_mixed"))
        out = tmp_path / "mixed.mp4"
        res = await svc.render(timeline, out, width=320, height=180, fps=10.0, force_render=True)
    finally:
        ToolRegistry.unregister_by_plugin("_test_prod_subtitle")
    assert res.success is True, res.error
    target = Path(res.output_path or out)
    info = probe_mp4(target)
    assert info["video"] is not None and info["has_audio"] is True
    assert count_lossy_reencodes(cmds) <= 2
    assert count_lossy_reencodes(cmds, include_trims=True) <= 2

    named = [str(c[-1]).replace("\\", "/").lower() for c in cmds]
    for expected_stage in ("mg_chain_", "ov_", "txt_", "prod_sub."):
        assert any(expected_stage in p and p.endswith(".nut") for p in named), named
    lossless_cmds = [c for c in cmds if any("ffv1" == str(tok) for tok in c)]
    assert len(lossless_cmds) >= 4
    composed_cmds = [c for c in cmds if Path(str(c[-1])).name == "composed.mp4"]
    assert len(composed_cmds) == 1, named
    final_cmd = composed_cmds[0]
    assert any(str(tok).lower() in ("libx264", "h264_nvenc") for tok in final_cmd)
    # The audio mux copies the already encoded video stream, adding no new lossy pass.
    assert Path(str(cmds[-1][-1])).name == "aud.mp4"
    assert "-c:v" in cmds[-1] and cmds[-1][cmds[-1].index("-c:v") + 1] == "copy"

    frame = _extract_rgb(target, 0.8, tmp_path / "mixed_frame.png")
    assert frame.size == (320, 180)
    # PiP (top-right) and both MG layers are visible on top of base video.
    pip_px = frame.getpixel((240, 40))
    assert pip_px[0] > pip_px[1] + 50 and pip_px[0] > pip_px[2] + 50, pip_px
    green_px = frame.getpixel((60, 30))
    assert green_px[1] > green_px[0] + 60 and green_px[1] > green_px[2] + 50, green_px
    yellow_px = frame.getpixel((100, 150))
    assert yellow_px[0] > 150 and yellow_px[1] > 150 and yellow_px[2] < 110, yellow_px
    base_px = frame.getpixel((170, 90))
    assert base_px[2] > base_px[0], base_px
    # Both the top text overlay and the burned production subtitle are visible.
    top_white = sum(
        1 for y in range(0, 62) for x in range(frame.width)
        if min(frame.getpixel((x, y))) > 170
    )
    low_white = sum(
        1 for y in range(85, 150) for x in range(0, 205)
        if min(frame.getpixel((x, y))) > 170
    )
    assert top_white > 60, top_white
    assert low_white > 20, low_white


@pytest.mark.asyncio
async def test_long_filter_graphs_use_script_files_and_stay_lossless(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from clipwright.services import render as render_mod
    from clipwright.services.render import RenderService

    base = _solid_video(tmp_path / "base_long.mp4", (20, 40, 80), size=(160, 90), fps=5, seconds=0.4)
    pip = tmp_path / "long_pip.png"
    Image.new("RGB", (16, 16), (230, 30, 30)).save(pip)
    work_dir = tmp_path / "wd_long"
    work_dir.mkdir(parents=True, exist_ok=True)
    svc = RenderService(work_dir=str(work_dir))

    cmds: list[list[str]] = []
    orig = render_mod.run_tracked_ff

    def spy(cmd, **kw):
        cmds.append(list(cmd))
        return orig(cmd, **kw)

    monkeypatch.setattr(render_mod, "run_tracked_ff", spy)

    overlays = [
        {
            "source_path": str(pip), "start_sec": 0.0, "duration_sec": 0.4,
            "opacity": 1.0,
            "image_rect": {"x": 0.08 + (i % 5) * 0.16, "y": 0.08 + (i % 3) * 0.26, "w": 0.10, "h": 0.10},
        }
        for i in range(80)
    ]
    token = render_mod._LOSSLESS_COMPOSITION.set(True)
    try:
        await svc._apply_overlays(str(base), overlays, str(tmp_path / "long_ov.nut"), 160, 90)
    finally:
        render_mod._LOSSLESS_COMPOSITION.reset(token)
    assert len(overlays) == 80
    assert cmds and "-/filter_complex" in cmds[-1] and "-filter_complex" not in cmds[-1]
    assert "ffv1" in cmds[-1]
    frame = _extract_rgb(tmp_path / "long_ov.nut", 0.1, tmp_path / "long_ov_frame.png")
    red_pixels = sum(1 for r, g, b in frame.getdata() if r > 170 and g < 90 and b < 90)
    assert red_pixels > 80, red_pixels

    # Long MG overlay chains must switch the graph to disk too, while staying lossless.
    mov = tmp_path / "tiny_mg.mov"
    subprocess.run([
        "ffmpeg", "-y", "-loglevel", "error", "-f", "lavfi",
        "-i", "color=c=red:s=32x32:r=5:d=1.2",
        "-vf", "format=argb,colorchannelmixer=aa=0.65",
        "-c:v", "qtrle", str(mov),
    ], capture_output=True, check=True)
    cvar_base = _solid_video(tmp_path / "base_mgchain.mp4", (0, 0, 0), size=(160, 90), fps=5, seconds=1.2)
    mg_movs = [(str(mov), 0.0, 1.2) for _ in range(36)]
    built = svc._build_mg_chained_cmd(str(cvar_base), mg_movs, 160, 90, str(tmp_path / "mg_chain.nut"))
    assert len(built[built.index("-filter_complex") + 1]) > 8000
    cmds.clear()
    token = render_mod._LOSSLESS_COMPOSITION.set(True)
    try:
        chained = await svc._apply_mg_overlay_chained(str(cvar_base), mg_movs, 160, 90, 5.0)
    finally:
        render_mod._LOSSLESS_COMPOSITION.reset(token)
    assert Path(chained).suffix == ".nut" and Path(chained).is_file()
    assert cmds and "-/filter_complex" in cmds[-1]
    assert "ffv1" in cmds[-1]
    chain_frame = _extract_rgb(Path(chained), 0.1, tmp_path / "mg_chain_frame.png")
    assert any(r > 120 for r, _g, _b in chain_frame.getdata())


@pytest.mark.asyncio
async def test_arbitrary_bezier_and_dynamic_contain_crop_match_frontend_geometry(
    tmp_path: Path,
) -> None:
    from clipwright.schema.timeline import Clip, ImageFit, Timeline, Track
    from clipwright.services.render import (
        RenderService,
        _framing_ease_py,
        _framing_easing_expr,
        _framing_sample_at,
        _normalize_framing_keyframes,
    )

    easing = "cubic-bezier(0.2, 0.8, 0.4, 0.95)"
    eased_mid = _framing_ease_py(easing, 0.5)
    assert 0.85 < eased_mid < 0.92, eased_mid
    assert abs(eased_mid - 0.5) > 0.3
    norm = _normalize_framing_keyframes([
        {"time_sec": 0.0, "scale": 0.5, "translate_x": 0.0, "translate_y": 0.0,
         "border_radius": 0.0, "easing": easing},
        {"time_sec": 0.8, "scale": 1.0, "translate_x": 0.0, "translate_y": 0.0,
         "border_radius": 0.0, "easing": "linear"},
    ])
    assert norm[0]["easing"] == "cubic-bezier(0.2,0.8,0.4,0.95)"
    expr = _framing_easing_expr(norm[0]["easing"], "u")
    assert expr.count("if(lt(") >= 20
    assert abs(_framing_sample_at(norm, 0.4)["scale"] - (0.5 + 0.5 * eased_mid)) < 1e-6

    src_red = _solid_video(tmp_path / "red.mp4", (220, 30, 30), size=(640, 360), fps=10, seconds=0.8)
    tl_curve = Timeline(
        id="tl_curve", width=640, height=360, fps=10.0, duration_sec=0.8,
        tracks=[Track(id="v", kind="video", index=0, clips=[Clip(
            id="v1", kind="video", asset_id=str(src_red), track_id="v",
            start_sec=0.0, duration_sec=0.8,
            framing_keyframes=[
                {"time_sec": 0.0, "scale": 0.5, "translate_x": 0.0, "translate_y": 0.0,
                 "border_radius": 0.0, "easing": easing},
                {"time_sec": 0.8, "scale": 1.0, "translate_x": 0.0, "translate_y": 0.0,
                 "border_radius": 0.0, "easing": "linear"},
            ],
            metadata={"local_path": str(src_red)},
        )])],
    )
    svc = RenderService(work_dir=str(tmp_path / "wd_curve"))
    out_curve = tmp_path / "curve.mp4"
    res = await svc.render(tl_curve, out_curve, width=640, height=360, fps=10.0, force_render=True)
    assert res.success is True, res.error
    img = _extract_rgb(Path(res.output_path or out_curve), 0.4, tmp_path / "curve_mid.png")
    row = [img.getpixel((x, 180)) for x in range(img.width)]
    red_xs = [x for x, (r, g, b) in enumerate(row) if r > 150 and g < 85 and b < 85]
    assert red_xs, row[:20]
    expected_scale = 0.5 + 0.5 * eased_mid
    left_expected = 320.0 * (1.0 - expected_scale)
    right_expected = 640.0 - left_expected
    assert abs(min(red_xs) - left_expected) <= 12.0, (min(red_xs), left_expected)
    assert abs(max(red_xs) - right_expected) <= 12.0, (max(red_xs), right_expected)
    # Linear interpolation would land near 80 / 560 instead of the eased bounds.
    assert min(red_xs) < 55, min(red_xs)

    blocks = _color_blocks_video(tmp_path / "blocks.mp4", size=(640, 360), fps=10, seconds=0.8)
    crop_a = {"x": 0.05, "y": 0.1, "w": 0.5, "h": 0.7}
    crop_b = {"x": 0.05, "y": 0.05, "w": 0.9, "h": 0.35}
    tl_contain = Timeline(
        id="tl_contain", width=640, height=360, fps=10.0, duration_sec=0.8,
        tracks=[Track(id="v", kind="video", index=0, clips=[Clip(
            id="v1", kind="video", asset_id=str(blocks), track_id="v",
            start_sec=0.0, duration_sec=0.8, image_fit=ImageFit.CONTAIN,
            framing_keyframes=[
                {"time_sec": 0.0, "scale": 1.0, "translate_x": 0.0, "translate_y": 0.0,
                 "border_radius": 0.0, "easing": "linear", "crop_rect": crop_a},
                {"time_sec": 0.2, "scale": 1.0, "translate_x": 0.0, "translate_y": 0.0,
                 "border_radius": 0.0, "easing": "linear", "crop_rect": crop_a},
                {"time_sec": 0.4, "scale": 1.0, "translate_x": 0.0, "translate_y": 0.0,
                 "border_radius": 0.0, "easing": "linear", "crop_rect": crop_b},
                {"time_sec": 0.8, "scale": 1.0, "translate_x": 0.0, "translate_y": 0.0,
                 "border_radius": 0.0, "easing": "linear", "crop_rect": crop_b},
            ],
            metadata={"local_path": str(blocks)},
        )])],
    )
    svc2 = RenderService(work_dir=str(tmp_path / "wd_contain"))
    out_contain = tmp_path / "contain.mp4"
    res2 = await svc2.render(tl_contain, out_contain, width=640, height=360, fps=10.0, force_render=True)
    assert res2.success is True, res2.error
    target2 = Path(res2.output_path or out_contain)
    early = _extract_rgb(target2, 0.05, tmp_path / "contain_early.png")
    _assert_color(early.getpixel((20, 90)), "black")
    _assert_color(early.getpixel((150, 90)), "red")
    _assert_color(early.getpixel((150, 270)), "blue")
    _assert_color(early.getpixel((540, 90)), "green")
    _assert_color(early.getpixel((540, 270)), "yellow")
    _assert_color(early.getpixel((620, 90)), "black")

    late = _extract_rgb(target2, 0.65, tmp_path / "contain_late.png")
    _assert_color(late.getpixel((150, 40)), "black")
    _assert_color(late.getpixel((150, 310)), "black")
    _assert_color(late.getpixel((150, 180)), "red")
    _assert_color(late.getpixel((500, 180)), "green")


@pytest.mark.asyncio
async def test_mg_generator_compiles_authored_scene_graph_with_host_geometry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from clipwright.animation.hyperframes_renderer import HyperframesRenderer
    from clipwright.animation.mg.generator import MGGenerator
    from clipwright.prompts.engine.mg import MG_SCENE_GRAPH_OUTPUT

    assert "scene_graph" in MG_SCENE_GRAPH_OUTPUT and "beat_id" in MG_SCENE_GRAPH_OUTPUT
    monkeypatch.delenv("CLIPWRIGHT_HF_LINT_GATE", raising=False)
    monkeypatch.setattr(HyperframesRenderer, "is_available", staticmethod(lambda: True))
    gen = MGGenerator()

    async def fake_call_llm(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
        return {
            "scene_graph": {
                "region": "center_hero",
                "nodes": [{
                    "kind": "kinetic_headline", "title": "核心标题",
                    "beat_id": "beat_intro",
                }],
            }
        }

    monkeypatch.setattr(gen, "_call_llm", fake_call_llm)
    res = await gen.generate(
        description="口播要点标题",
        text_content="核心标题",
        scene_context={
            "animation_mode": "talking_head",
            "animation_layer": "main_anim",
            "layout_avoid_boxes": [
                {"x": 0.02, "y": 0.12, "w": 0.32, "h": 0.72, "label": "face"},
                {"x": 0.0, "y": 0.82, "w": 1.0, "h": 0.16, "label": "caption_band"},
            ],
            "speech_beats": [
                {"id": "beat_intro", "text": "核心", "trigger_sec": 0.8, "emphasis": True},
            ],
        },
        width=1280,
        height=720,
        fps=30.0,
        duration_s=3.0,
        persist=False,
        persona_style={"font": "AuditFont", "font_color": "#112233", "accent_color": "#445566"},
    )
    assert res["success"] is True, res.get("error")
    assert res["method"] == "llm_scene_graph"
    assert res["html"] and "<html" in res["html"].lower()
    assert "AuditFont" in res["html"]
    lint_ok, lint_findings = await HyperframesRenderer.lint_html(res["html"])
    assert lint_ok, lint_findings
    mg = res["mg_def"]
    assert mg["version"] == 2
    assert mg["mode"] == "talking_head"
    assert mg["layer"] == "main_anim"
    assert mg["style"]["background"] == "transparent"
    assert mg["style"]["font_family"] == "AuditFont"
    assert mg["elements"]

    def iter_boxes(node: dict[str, Any], ox: float = 0.0, oy: float = 0.0):
        x = ox + float(node.get("x", 0) or 0)
        y = oy + float(node.get("y", 0) or 0)
        w = float(node.get("width", 0) or 0)
        h = float(node.get("height", 0) or 0)
        if w > 0 and h > 0:
            yield (x, y, x + w, y + h)
        for child in node.get("children") or []:
            yield from iter_boxes(child, x, y)

    avoid = [
        (0.02 * 1280, 0.12 * 720, (0.02 + 0.32) * 1280, (0.12 + 0.72) * 720),
        (0.0, 0.82 * 720, 1280.0, 720.0),
    ]
    boxes = [box for el in mg["elements"] for box in iter_boxes(el)]
    assert boxes
    for box in boxes:
        for obstacle in avoid:
            ix = min(box[2], obstacle[2]) - max(box[0], obstacle[0])
            iy = min(box[3], obstacle[3]) - max(box[1], obstacle[1])
            assert not (ix > 0.5 and iy > 0.5), (box, obstacle)

    group_keyframe_times = [
        float(kf.get("time", 0.0))
        for el in mg["elements"] for kf in (el.get("keyframes") or [])
    ]
    assert any(abs(t - 0.8) <= 0.06 for t in group_keyframe_times), group_keyframe_times[:12]


def test_layout_solver_preserves_persona_style_and_nested_parent_motion() -> None:
    from clipwright.animation.layout_solver import LayoutSolver
    from clipwright.schema.scene_graph import AnimationSceneGraph

    graph = AnimationSceneGraph.model_validate({
        "mode": "overlay", "duration_sec": 2.0, "layer": "main_anim",
        "nodes": [{
            "kind": "group", "id": "outer",
            "enter": {"preset": "overshoot", "duration_sec": 0.3},
            "emphasis": {"preset": "overshoot", "duration_sec": 0.25},
            "exit": {"preset": "ease_out_expo", "duration_sec": 0.2},
            "children": [{
                "kind": "group", "id": "inner",
                "children": [{
                    "kind": "kpi_counter", "id": "metric",
                    "from_val": 0.0, "to_val": 12.0, "decimals": 0,
                    "prefix": "", "suffix": "%", "label": "指标",
                }, {
                    "kind": "quote_callout", "id": "caption",
                    "quote": "核心结论", "author": "",
                }],
            }],
        }],
    })
    mg = LayoutSolver().solve(
        graph, width=640, height=360,
        style={"accent_color": "#abcdef", "font_color": "#123456", "font_family": "AuditFont"},
    )

    def walk(nodes):
        for node in nodes:
            yield node
            yield from walk(node.get("children") or [])

    elements = list(walk(mg["elements"]))
    counter = next(el for el in elements if el.get("type") == "counter")
    assert counter["font_color"] == "#abcdef"
    text = next(el for el in elements if el.get("type") == "text")
    assert text["font_color"] == "#123456"
    assert text.get("font_family") == "AuditFont"
    assert mg["style"]["font_family"] == "AuditFont"
    groups = [el for el in elements if el.get("type") == "group"]
    assert groups and groups[0].get("keyframes")
    # Outer exit motion must reach the leaf frame group (opacity returns to 0 at end).
    assert any(float(kf.get("opacity", 1.0)) <= 0.05 for kf in groups[0]["keyframes"])


@pytest.mark.asyncio
async def test_subject_detector_relative_path_confined_to_workspace(tmp_path: Path) -> None:
    from clipwright.providers.subject_base import (
        FrameSubjectObservation,
        SubjectDetectorProvider,
        SubjectDetectorRegistry,
    )
    from clipwright.schema.tool import ToolStatus
    from plugins.subject_detector.main import FrameSubjectDetectTool

    ws = tmp_path / "bound_ws"
    ws.mkdir()
    outside = tmp_path / "secret.png"
    Image.new("RGB", (32, 32), (20, 30, 40)).save(outside)
    calls: list[str] = []

    class _Prov(SubjectDetectorProvider):
        provider_id = "bound_cv"
        display_name = "Bound CV"
        priority = 10
        is_local = True

        def is_available(self) -> bool:
            return True

        async def detect_frames(self, frames, hints):
            calls.append("called")
            return [FrameSubjectObservation() for _ in frames]

    SubjectDetectorRegistry.register(_Prov(), owner="boundary_test")
    try:
        res = await FrameSubjectDetectTool().execute(
            video_path="../secret.png", workspace_root=str(ws),
        )
    finally:
        SubjectDetectorRegistry.unregister_owner("boundary_test")
    assert res.status == ToolStatus.ERROR
    assert calls == []
    assert res.output.get("available") is False


@pytest.mark.asyncio
async def test_subject_provider_cv_mediapipe_pose_and_enable_pose_toggle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import types
    import numpy as np
    from clipwright.providers.subject_base import SampledFrame
    from plugins.subject_provider_cv import provider as cv_mod

    img_path = tmp_path / "flat.png"
    Image.new("RGB", (320, 180), (24, 30, 42)).save(img_path)
    frame = SampledFrame(time_sec=0.5, image_path=str(img_path), width=320, height=180)

    pose_calls: list[int] = []
    face_calls: list[int] = []

    class _FakeFaceDet:
        def __init__(self, **_kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            return False

        def process(self, _rgb):
            face_calls.append(1)
            rel = types.SimpleNamespace(xmin=0.42, ymin=0.12, width=0.16, height=0.22)
            det = types.SimpleNamespace(
                location_data=types.SimpleNamespace(relative_bounding_box=rel),
                score=[0.94],
            )
            return types.SimpleNamespace(detections=[det])

    class _FakePose:
        def __init__(self, **_kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            return False

        def process(self, _rgb):
            pose_calls.append(1)
            lms = [
                types.SimpleNamespace(x=0.45, y=0.15, visibility=0.95),
                types.SimpleNamespace(x=0.35, y=0.45, visibility=0.92),
                types.SimpleNamespace(x=0.65, y=0.45, visibility=0.91),
                types.SimpleNamespace(x=0.38, y=0.88, visibility=0.88),
                types.SimpleNamespace(x=0.62, y=0.88, visibility=0.87),
            ]
            return types.SimpleNamespace(pose_landmarks=types.SimpleNamespace(landmark=lms))

    fake_mp = types.SimpleNamespace(
        solutions=types.SimpleNamespace(
            face_detection=types.SimpleNamespace(FaceDetection=_FakeFaceDet),
            pose=types.SimpleNamespace(Pose=_FakePose),
        )
    )

    def _fake_lazy(name: str):
        if name == "mediapipe":
            return fake_mp
        if name == "numpy":
            return np
        if name == "cv2":
            return None
        return None

    monkeypatch.setattr(cv_mod, "_lazy_module", _fake_lazy)

    prov_pose = cv_mod.CvSubjectDetectorProvider(backend="mediapipe", enable_pose=True)
    obs_on = await prov_pose.detect_frames([frame], {})
    assert len(face_calls) == 1
    assert len(pose_calls) == 1
    assert len(obs_on) == 1 and obs_on[0].faces and obs_on[0].persons
    pbox = obs_on[0].persons[0]
    assert pbox.x <= 0.36 and pbox.x + pbox.w >= 0.64
    assert pbox.y <= 0.14 and pbox.y + pbox.h >= 0.86

    prov_no_pose = cv_mod.CvSubjectDetectorProvider(backend="mediapipe", enable_pose=False)
    obs_off = await prov_no_pose.detect_frames([frame], {})
    assert len(face_calls) == 2
    assert len(pose_calls) == 1  # Pose must NOT run when enable_pose=False
    assert len(obs_off) == 1 and obs_off[0].faces and obs_off[0].persons


@pytest.mark.asyncio
async def test_subject_provider_cv_opencv_yunet_face_detection_and_haar_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import types
    import numpy as np
    from clipwright.providers.subject_base import SampledFrame
    from plugins.subject_provider_cv import provider as cv_mod

    img_path = tmp_path / "flat_cv.png"
    Image.new("RGB", (320, 180), (20, 26, 36)).save(img_path)
    model_file = tmp_path / "face_detection_yunet_2023mar.onnx"
    model_file.write_bytes(b"fake-onnx")
    frame = SampledFrame(time_sec=0.0, image_path=str(img_path), width=320, height=180)

    yunet_calls: list[str] = []
    haar_calls: list[str] = []

    class _FakeYuNet:
        def setInputSize(self, _size):
            return None

        def detect(self, _bgr):
            yunet_calls.append("detect")
            row = [96.0, 24.0, 64.0, 72.0] + [0.0] * 10 + [0.96]
            return 1, np.asarray([row], dtype=np.float32)

    class _FakeCascade:
        def __init__(self, path: str):
            self._path = path

        def detectMultiScale(self, *_args, **_kwargs):
            haar_calls.append(self._path)
            return [(100, 28, 56, 64)]

    fake_cv2 = types.SimpleNamespace(
        FaceDetectorYN=types.SimpleNamespace(
            create=lambda model, *_a, **_kw: (yunet_calls.append(model), _FakeYuNet())[1]
        ),
        CascadeClassifier=_FakeCascade,
        COLOR_BGR2GRAY=6,
        cvtColor=lambda bgr, _code: bgr[:, :, 0],
        equalizeHist=lambda gray: gray,
        data=types.SimpleNamespace(haarcascades=str(tmp_path) + "/"),
    )

    def _fake_lazy(name: str):
        if name == "cv2":
            return fake_cv2
        if name == "numpy":
            return np
        if name == "mediapipe":
            return None
        return None

    monkeypatch.setattr(cv_mod, "_lazy_module", _fake_lazy)

    # 1) With local YuNet ONNX model present -> YuNet runs and supplies high-confidence face box
    prov = cv_mod.CvSubjectDetectorProvider(
        backend="opencv", yunet_model_path=str(model_file)
    )
    obs = await prov.detect_frames([frame], {})
    assert any(str(model_file) in c for c in yunet_calls)
    assert "detect" in yunet_calls
    assert obs and obs[0].faces
    assert obs[0].faces[0].confidence == pytest.approx(0.96, abs=0.01)

    # 2) Without local YuNet model -> gracefully skips YuNet and falls back to Haar
    yunet_calls.clear()
    haar_calls.clear()
    monkeypatch.delenv("CLIPWRIGHT_YUNET_MODEL_PATH", raising=False)
    prov_haar = cv_mod.CvSubjectDetectorProvider(backend="opencv", yunet_model_path="")
    obs_haar = await prov_haar.detect_frames([frame], {})
    assert yunet_calls == []
    assert haar_calls
    assert obs_haar and obs_haar[0].faces


@pytest.mark.asyncio
async def test_mg_generator_includes_scene_graph_prompt_without_animation_mode() -> None:
    from clipwright.animation.mg.generator import MGGenerator
    from clipwright.prompts.engine.mg import MG_SCENE_GRAPH_OUTPUT
    from clipwright.prompts.mg import MG_STRICT_JSON_OUTPUT

    captured: list[str] = []

    class _FakeLLM:
        async def generate(self, messages, **_kwargs):
            captured.append(messages[0]["content"])
            return SimpleNamespace(
                success=True,
                content=json.dumps({
                    "scene_graph": {
                        "mode": "overlay",
                        "duration_sec": 3.0,
                        "region": "center_hero",
                        "nodes": [{"kind": "kinetic_headline", "title": "默认场景图"}],
                    }
                }),
            )

    gen = MGGenerator()
    gen._llm = _FakeLLM()
    await gen._call_llm(
        description="标题展示",
        text_content="默认场景图",
        persona_style={},
        scene_context={},
        category_context={},
        width=1280,
        height=720,
        duration_s=3.0,
    )
    assert len(captured) == 1
    assert MG_SCENE_GRAPH_OUTPUT.strip() in captured[0]
    assert captured[0].count(MG_STRICT_JSON_OUTPUT.strip()) == 1

    await gen._call_llm(
        description="标题展示",
        text_content="禁用场景图",
        persona_style={},
        scene_context={"disable_scene_graph": True},
        category_context={},
        width=1280,
        height=720,
        duration_s=3.0,
    )
    assert len(captured) == 2
    assert MG_SCENE_GRAPH_OUTPUT.strip() not in captured[1]


def test_sync_text_animation_keeps_long_duration_and_digital_review_matches_prd() -> None:
    from clipwright.agents.animation_agent import AnimationAgent
    from clipwright.category.builtin_bundles import BUILTIN_TYPE_BUNDLES
    from clipwright.schema.timeline import Clip, ClipKind, Track

    agent = AnimationAgent()
    track = Track(id="tt", name="文字", kind=ClipKind.TEXT, index=1)
    host = Clip(
        id="host_long",
        kind=ClipKind.VIDEO,
        asset_id="x",
        track_id="v",
        start_sec=1.0,
        duration_sec=12.5,
    )
    agent._handle_text_animation(
        track,
        host,
        "fade_in",
        "淡入",
        {"type": "text", "anim_id": "fade_in", "name": "淡入", "text": "长镜头标题"},
        {},
    )
    assert len(track.clips) == 1
    assert track.clips[0].duration_sec == pytest.approx(12.5)

    order = BUILTIN_TYPE_BUNDLES["digital_review"].stage_orchestration.recommended_order
    assert order == ["structure", "audio", "material", "edit", "animation", "quality"]


@pytest.mark.asyncio
async def test_scrim_skips_pure_animation_and_dark_foreground_overlays(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from clipwright.services import anim_scrim
    from clipwright.services.render import RenderService

    assert RenderService._overlay_skips_scrim({"pure_animation": True, "layer": "main_anim"}) is True
    assert RenderService._overlay_skips_scrim({"style_bible_locked": True}) is True
    assert RenderService._overlay_skips_scrim({"allow_opaque_background": True}) is True
    assert RenderService._overlay_skips_scrim({"layer": "bg_anim"}) is True
    assert RenderService._overlay_skips_scrim({"layer": "accent_anim"}) is True
    assert RenderService._overlay_skips_scrim({"mg_def": {"elements": [{"type": "bg"}]}}) is True
    assert RenderService._overlay_skips_scrim({"layer": "main_anim", "mg_def": {"elements": [{"type": "text"}]}}) is False

    # Dark foreground on bright background must NOT get a dark scrim
    monkeypatch.setattr(anim_scrim, "should_scrim", lambda *_a, **_kw: True)
    monkeypatch.setattr(anim_scrim, "sample_overlay_luma", lambda _m: 42.0)
    assert anim_scrim.needs_dark_scrim("light.mp4", "dark_text.mov", 1.0, 140.0) is False
    monkeypatch.setattr(anim_scrim, "sample_overlay_luma", lambda _m: 235.0)
    assert anim_scrim.needs_dark_scrim("light.mp4", "white_text.mov", 1.0, 140.0) is True

    baked_calls: list[str] = []
    monkeypatch.setattr(
        anim_scrim,
        "bake_scrim_into_mov",
        lambda src, out, **_kw: (baked_calls.append(src), out)[1],
    )
    svc = RenderService()
    pairs = [("bg.mov", 0.0, 4.0), ("pure_main.mov", 0.0, 4.0), ("overlay_white.mov", 0.0, 4.0)]
    metas = [
        {"layer": "bg_anim", "pure_animation": True},
        {"layer": "main_anim", "pure_animation": True, "style_bible_locked": True},
        {"layer": "main_anim"},
    ]
    out = await svc._bake_scrims("light.mp4", pairs, overlays_meta=metas)
    assert out[0][0] == "bg.mov"
    assert out[1][0] == "pure_main.mov"
    assert baked_calls == ["overlay_white.mov"]


def test_counter_repair_synthesizes_early_settle_progress_without_breaking_explicit() -> None:
    from clipwright.animation.mg.validator import repair_mg_json, validate_mg_json

    mg_implicit = {
        "duration_sec": 4.5,
        "elements": [{
            "type": "counter",
            "x": 96,
            "y": 240,
            "from_val": 0,
            "to_val": 3.8,
            "decimals": 1,
            "suffix": "×",
            "keyframes": [
                {"time": 0.0, "opacity": 0},
                {"time": 0.4, "opacity": 1},
                {"time": 4.5, "opacity": 1},
            ],
        }],
    }
    repaired, _fixes = repair_mg_json(mg_implicit)
    ok, errs = validate_mg_json(repaired, strict_endpoints=True)
    assert ok, errs
    kfs = repaired["elements"][0]["keyframes"]
    assert all("progress" in kf for kf in kfs)
    assert kfs[0]["progress"] == 0.0
    settle_kfs = [kf for kf in kfs if float(kf["progress"]) >= 0.999 and float(kf["time"]) < 4.4]
    assert settle_kfs, kfs
    assert float(settle_kfs[0]["time"]) <= 4.5 * 0.68 + 1e-6
    assert kfs[-1]["progress"] == 1.0

    # Explicit progress keyframes must stay intact
    mg_explicit = {
        "duration_sec": 4.0,
        "elements": [{
            "type": "counter",
            "from_val": 0,
            "to_val": 100,
            "keyframes": [
                {"time": 0.0, "progress": 0.0},
                {"time": 2.0, "progress": 0.25},
                {"time": 4.0, "progress": 1.0},
            ],
        }],
    }
    rep_exp, _ = repair_mg_json(mg_explicit)
    assert [kf["progress"] for kf in rep_exp["elements"][0]["keyframes"]] == [0.0, 0.25, 1.0]


def test_layout_solver_flow_steps_cards_and_widow_free_wrap() -> None:
    from clipwright.animation.layout_solver import LayoutSolver
    from clipwright.animation.mg.validator import validate_mg_json
    from clipwright.schema.scene_graph import AnimationSceneGraph

    graph = AnimationSceneGraph.model_validate({
        "mode": "overlay",
        "duration_sec": 4.5,
        "layer": "main_anim",
        "nodes": [
            {"kind": "kinetic_headline", "title": "Transformer 推理全链路"},
            {
                "kind": "flow_steps",
                "steps": ["输入提示词", "分词嵌入", "多头注意力", "KV Cache", "流式输出"],
            },
        ],
    })
    mg = LayoutSolver().solve(graph, width=1280, height=720)
    ok, errs = validate_mg_json(mg, strict_endpoints=True)
    assert ok, errs

    headline_group = mg["elements"][0]
    headline_text = headline_group["children"][0]["content"]
    assert not headline_text.endswith("\n路"), repr(headline_text)

    flow_group = mg["elements"][1]
    cards = [c for c in flow_group["children"] if c.get("type") == "backdrop_card"]
    arrows = [c for c in flow_group["children"] if c.get("type") == "text" and c.get("content") in ("→", "↓")]
    assert len(cards) == 5
    assert len(arrows) == 4
    # Cards should reveal sequentially (staggered)
    reveal_times = [
        next(float(kf["time"]) for kf in c["keyframes"] if float(kf.get("opacity", 0)) >= 0.99)
        for c in cards
    ]
    assert reveal_times == sorted(reveal_times) and reveal_times[-1] > reveal_times[0]


def test_pure_animation_layers_valid_without_repair_large_image_and_hidden_wipe() -> None:
    from clipwright.agents.animation_agent import (
        _pure_build_accent_mg,
        _pure_build_bg_mg,
        _pure_build_main_mg,
    )
    from clipwright.animation.mg.validator import validate_mg_json
    from clipwright.animation.style_bible import StyleBible
    from clipwright.services.blueprint_resolver import BlueprintResolver

    bible = StyleBible.from_blueprint(BlueprintResolver().resolve("explainer_animation"))
    scene = {
        "scene_id": "s1",
        "title": "为什么天空是蓝色的？瑞利散射原理科普",
        "narration": "太阳白光穿过大气层时，短波蓝光被空气分子强烈散射，因此我们抬头看到蔚蓝天空",
        "background_intent": {"pattern": "paper_grain"},
        "transition_intent": {"type": "wipe"},
    }

    bg_mg = _pure_build_bg_mg(bible, scene, 0, 1280, 720, 4.5)
    ok_bg, errs_bg = validate_mg_json(bg_mg, strict_endpoints=True)
    assert ok_bg, errs_bg

    main_mg = _pure_build_main_mg(bible, scene, 0, 1280, 720, 4.5, image_src="data:image/png;base64,AA==")
    ok_main, errs_main = validate_mg_json(main_mg, strict_endpoints=True)
    assert ok_main, errs_main
    img_el = next(el for el in main_mg["elements"] if el.get("type") == "image")
    assert float(img_el["height"]) >= 720 * 0.35
    assert float(img_el["keyframes"][-1]["scale"]) > 1.0
    ctx_el = next(el for el in main_mg["elements"] if el.get("id") == "scene_context")
    assert "蔚蓝天空" in str(ctx_el["content"])

    accent_mg = _pure_build_accent_mg(bible, scene, 0, 1280, 720, 4.5)
    ok_acc, errs_acc = validate_mg_json(accent_mg, strict_endpoints=True)
    assert ok_acc, errs_acc
    wipe_el = next(el for el in accent_mg["elements"] if el.get("id") == "wipe_mask")
    # Immediately after transition finishes, wipe_mask must be hidden (opacity == 0.0)
    after_enter = [kf for kf in wipe_el["keyframes"] if float(kf["time"]) > 0.0]
    assert after_enter and all(float(kf.get("opacity", 1.0)) == 0.0 for kf in after_enter)


def test_layout_solver_ignores_premature_llm_beat_exit_sec() -> None:
    from clipwright.animation.layout_solver import LayoutSolver
    from clipwright.schema.scene_graph import AnimationSceneGraph

    # LLM mistakes exit_sec=0.45 for enter-end duration on a 4.5s clip.
    graph = AnimationSceneGraph.model_validate({
        "mode": "overlay",
        "duration_sec": 4.5,
        "layer": "main_anim",
        "beats": [
            {"id": "b1", "trigger_sec": 0.0, "exit_sec": 0.45},
            {"id": "b2", "trigger_sec": 0.5, "hold_sec": 0.2},
        ],
        "nodes": [
            {"kind": "kinetic_headline", "title": "RAG 核心链路", "beat_id": "b1"},
            {"kind": "flow_steps", "steps": ["提问", "检索", "重排", "注入", "回答"], "beat_id": "b2"},
        ],
    })
    mg = LayoutSolver().solve(graph, width=1280, height=720)
    # Neither component may vanish prematurely at t=2.2s (50% of clip).
    for el in mg["elements"]:
        kfs = el["keyframes"]
        mid_kfs = [kf for kf in kfs if float(kf["time"]) <= 2.2]
        assert mid_kfs and float(mid_kfs[-1].get("opacity", 0)) >= 0.9, (el["id"], kfs[-3:])
        assert float(kfs[-1].get("opacity", 0)) >= 0.9, (el["id"], kfs[-1])


def test_build_llm_params_preserves_tailored_headline_default_and_visual_judge_expands() -> None:
    from clipwright.animation.agent_tool_impl import _expand_mg_def_for_visual_judge
    from clipwright.animation.mg.generator import MGGenerator

    mg_def = {
        "duration_sec": 4.5,
        "params": {
            "headline": {"type": "string", "default": "固态电池实测突破"},
            "stat1": {"type": "string", "default": "480 Wh/kg 能量密度"},
            "stat2": {"type": "string", "default": "10分钟快充80% · 3000次循环"},
        },
        "elements": [
            {"type": "text", "content": "{headline}", "x": 140, "y": 150, "font_size": 68, "keyframes": [{"time": 0, "opacity": 1}, {"time": 4.5, "opacity": 1}]},
            {"type": "text", "content": "{stat1}", "x": 140, "y": 288, "font_size": 32, "keyframes": [{"time": 0, "opacity": 1}, {"time": 4.5, "opacity": 1}]},
            {"type": "text", "content": "{stat2}", "x": 140, "y": 340, "font_size": 28, "keyframes": [{"time": 0, "opacity": 1}, {"time": 4.5, "opacity": 1}]},
        ],
    }
    long_desc = "固态电池实测核心突破——能量密度 480 Wh/kg，10分钟快充 80%，循环寿命 3000 次"
    params = MGGenerator._build_llm_params(mg_def, long_desc)
    assert params["headline"] == "固态电池实测突破"
    assert params["stat1"] == "480 Wh/kg 能量密度"
    assert params["stat2"] == "10分钟快充80% · 3000次循环"

    expanded = _expand_mg_def_for_visual_judge(mg_def, params)
    assert expanded is not None
    assert expanded["elements"][0]["content"] == "固态电池实测突破"
    assert expanded["elements"][1]["content"] == "480 Wh/kg 能量密度"


def test_scene_graph_sanitizer_and_content_coverage_ignore_extra_fields_and_m4_header() -> None:
    from clipwright.animation.mg.generator import MGGenerator
    from clipwright.animation.prompting import validate_content_coverage

    noisy_sg = {
        "scene_graph": {
            "mode": "overlay",
            "duration_sec": 4.5,
            "region": "unknown_region_name",
            "theme_note": "extra field from LLM",
            "nodes": [
                {
                    "kind": "kinetic_headline",
                    "text": "中国新能源车年销量",
                    "subtitle": "extra node field",
                    "color": "#fbbf24",
                    "enter": "spring",
                    "beat_id": "nonexistent_beat",
                },
                {
                    "kind": "bar_chart",
                    "unit": "万辆",
                    "data": [
                        {"year": "2021年", "count": "352", "color": "#4f8cff"},
                        {"year": "2022年", "count": 688},
                        {"year": "2023年", "count": 949},
                        {"year": "2024年", "count": 1286},
                    ],
                },
            ],
        }
    }
    mg = MGGenerator._compile_scene_graph(
        noisy_sg,
        {"animation_mode": "overlay", "animation_layer": "main_anim"},
        persona_style={},
        width=1280,
        height=720,
        duration_s=4.5,
        allow_opaque_background=False,
    )
    assert mg["version"] == 2
    assert len(mg["elements"]) == 2
    # validate_content_coverage must recurse v2 children and ignore appended ## M4 headers
    gaps = validate_content_coverage(
        mg,
        "中国新能源车年销量\n\n## 自主构图与口播节拍上下文（M4）\n- 人物位置/锚点 subject_anchor=none",
    )
    assert gaps == []


def test_layout_and_repair_extend_nested_group_children_keyframes_when_duration_grows() -> None:
    from clipwright.animation.mg.layout import normalize_mg_layout
    from clipwright.animation.mg.validator import repair_mg_json, validate_mg_json

    mg = {
        "animation_id": "test_nested_dur",
        "duration_sec": 2.0,
        "width": 1280,
        "height": 720,
        "elements": [
            {
                "type": "text",
                "content": "中国新能源汽车年销量四年翻三倍",
                "x": 120,
                "y": 60,
                "font_size": 36,
                "keyframes": [{"time": 0.0, "opacity": 0}, {"time": 0.4, "opacity": 1}, {"time": 2.0, "opacity": 1}],
            },
            {
                "type": "group",
                "x": 0,
                "y": 0,
                "keyframes": [{"time": 0.0, "opacity": 0}, {"time": 2.0, "opacity": 1}],
                "children": [
                    {
                        "type": "shape",
                        "shape": "rect",
                        "x": 200,
                        "y": 300,
                        "width": 120,
                        "height": 200,
                        "background": "#4f8cff",
                        "keyframes": [{"time": 0.0, "opacity": 0}, {"time": 2.0, "opacity": 1}],
                    }
                ],
            },
        ],
    }
    norm, _warns = normalize_mg_layout(mg)
    assert float(norm["duration_sec"]) > 2.0
    ok, errs = validate_mg_json(norm, strict_endpoints=True)
    assert ok, errs
    assert float(norm["elements"][1]["children"][0]["keyframes"][-1]["time"]) == pytest.approx(
        float(norm["duration_sec"])
    )

    # repair_mg_json must also fix stale child keyframe end times directly
    stale = {
        "animation_id": "test_stale_child",
        "duration_sec": 6.0,
        "width": 1280,
        "height": 720,
        "elements": [{
            "type": "group",
            "x": 0,
            "y": 0,
            "keyframes": [{"time": 0.0, "opacity": 1}, {"time": 6.0, "opacity": 1}],
            "children": [{
                "type": "shape",
                "shape": "rect",
                "x": 100,
                "y": 100,
                "width": 80,
                "height": 80,
                "keyframes": [{"time": 0.0, "opacity": 1}, {"time": 4.5, "opacity": 1}],
            }],
        }],
    }
    repaired, _ = repair_mg_json(stale)
    ok2, errs2 = validate_mg_json(repaired, strict_endpoints=True)
    assert ok2, errs2
    assert float(repaired["elements"][0]["children"][0]["keyframes"][-1]["time"]) == pytest.approx(6.0)


@pytest.mark.asyncio
async def test_render_service_defaults_dimensions_and_fps_to_timeline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from clipwright.schema.timeline import Timeline
    from clipwright.services import render as render_mod

    captured: list[tuple[int, int, float]] = []

    async def fake_render_inner(self, timeline, output, width, height, fps, *args, **kwargs):
        captured.append((int(width), int(height), float(fps)))
        return render_mod.RenderResult(True, output_path=str(output), duration_sec=4.5)

    monkeypatch.setattr(render_mod, "ffmpeg_available", lambda: (True, "ok"))
    monkeypatch.setattr(render_mod.RenderService, "_render_inner", fake_render_inner)

    tl = Timeline(id="tl_vert", width=1080, height=1920, fps=24, tracks=[])
    svc = render_mod.RenderService()
    res1 = await svc.render(tl, str(tmp_path / "vert.mp4"), force_render=True)
    assert res1.success is True
    assert captured[-1] == (1080, 1920, 24.0)

    # Explicit overrides still take precedence over timeline defaults.
    res2 = await svc.render(
        tl, str(tmp_path / "override.mp4"), width=720, height=1280, fps=30.0, force_render=True
    )
    assert res2.success is True
    assert captured[-1] == (720, 1280, 30.0)


def test_mg_fastpath_scales_from_authored_mg_def_canvas_to_target_frame_size(
    tmp_path: Path,
) -> None:
    from clipwright.animation.mg_fastpath import render_frames

    # Full-width centered bar authored for 1280x720, rendered at 1920x1080 target.
    mg_def = {
        "animation_id": "scale_parity_test",
        "width": 1280,
        "height": 720,
        "duration_sec": 0.2,
        "elements": [
            {
                "type": "shape",
                "shape": "rect",
                "x": 128,
                "y": 180,
                "width": 1024,
                "height": 360,
                "background": "#22d3ee",
                "keyframes": [
                    {"time": 0.0, "opacity": 1.0},
                    {"time": 0.2, "opacity": 1.0},
                ],
            }
        ],
    }
    paths, _ = render_frames(mg_def, tmp_path / "frames", (1920, 1080), fps=5.0)
    assert paths and paths[0].is_file()
    with Image.open(paths[0]) as im:
        assert im.size == (1920, 1080)
        # Center of 1920x1080 is (960, 540); if shrunk to top-left 1280x720, (1440, 680) would be empty!
        px_right_lower = im.getpixel((1440, 680))
        assert px_right_lower[3] > 200, f"expected scaled cyan pixel at (1440, 680), got {px_right_lower}"
        px_margin = im.getpixel((40, 40))
        assert px_margin[3] == 0


def test_style_bible_explicit_visual_theme_id_overrides_stale_visual_theme_tokens() -> None:
    from clipwright.animation.style_bible import StyleBible
    from clipwright.services.blueprint_resolver import BlueprintResolver

    bp = BlueprintResolver().resolve("explainer_animation").model_dump(mode="json")
    # Blueprint carries warm_paper_handdrawn in visual_theme, but caller overrides visual_theme_id.
    bp["visual_theme_id"] = "tech_slate_cyan"
    bible = StyleBible.from_blueprint(bp)
    assert bible.visual_theme_id == "tech_slate_cyan"
    assert bible.background_color == "#0b1120"
    assert bible.accent_color == "#22d3ee"
    assert bible.text_color == "#f1f5f9"


def test_visual_judge_evaluates_contrast_on_visible_frames_and_estimated_text_bbox(
    tmp_path: Path,
) -> None:
    from plugins.visual_judge.judge import evaluate_visual_rules

    # Bright studio frame at t=0.0s (card & text faded out -> pure bright studio)
    f0 = tmp_path / "frame_00_000000ms.png"
    Image.new("RGB", (1280, 720), (226, 230, 236)).save(f0)

    # Frame at t=1.5s: bright studio surround, dark scrim card at x=120..560, y=180..420
    f1 = tmp_path / "frame_01_001500ms.png"
    im1 = Image.new("RGB", (1280, 720), (226, 230, 236))
    for y in range(180, 420):
        for x in range(120, 560):
            im1.putpixel((x, y), (18, 26, 44))
    im1.save(f1)

    mg_with_card = {
        "animation_id": "bright_with_card",
        "width": 1280,
        "height": 720,
        "duration_sec": 3.0,
        "elements": [
            {
                "type": "text",
                "content": "OLED 纯黑高对比",
                "x": 150,
                "y": 230,
                "width": 360,
                # Intentionally omit explicit height (common in LLM MG defs)
                "font_size": 42,
                "font_color": "#ffffff",
                "keyframes": [
                    {"time": 0.0, "opacity": 0.0},
                    {"time": 0.4, "opacity": 1.0},
                    {"time": 3.0, "opacity": 1.0},
                ],
            }
        ],
    }
    verdict_ok = evaluate_visual_rules(
        mg_def=mg_with_card,
        frame_paths=[str(f0), str(f1)],
        frame_times=[0.0, 1.5],
        mode="fast_deterministic",
    )
    low_c_ok = [i for i in verdict_ok["issues"] if i.get("code") == "low_contrast"]
    assert low_c_ok == [], verdict_ok["issues"]

    # Without dark card (all frames bright), white text when visible MUST still fail low_contrast.
    f1_no_card = tmp_path / "frame_01_nocard_001500ms.png"
    Image.new("RGB", (1280, 720), (226, 230, 236)).save(f1_no_card)
    verdict_fail = evaluate_visual_rules(
        mg_def=mg_with_card,
        frame_paths=[str(f0), str(f1_no_card)],
        frame_times=[0.0, 1.5],
        mode="fast_deterministic",
    )
    assert any(i.get("code") == "low_contrast" for i in verdict_fail["issues"]), verdict_fail


@pytest.mark.asyncio
async def test_mg_generator_bright_bg_prompt_and_valid_first_pass_counter_settle(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import json
    from types import SimpleNamespace
    from clipwright.animation.mg.generator import MGGenerator, _mg_cache_clear

    _mg_cache_clear()
    gen = MGGenerator()
    captured_prompts: list[str] = []

    async def fake_llm_generate(messages, **_kwargs):
        captured_prompts.append("\n".join(str(m.get("content") or "") for m in messages))
        return SimpleNamespace(
            success=True,
            content=json.dumps({
                "animation_id": "mg_first_pass_counter",
                "duration_sec": 4.5,
                "width": 1280,
                "height": 720,
                "params": {},
                "style": {"background": "transparent", "font_family": "sans-serif"},
                "elements": [
                    {
                        "type": "counter",
                        "from_val": 20,
                        "to_val": 0.8,
                        "decimals": 1,
                        "prefix": "$",
                        "x": 400,
                        "y": 300,
                        "width": 260,
                        "font_size": 52,
                        "font_color": "#0f172a",
                        "keyframes": [
                            {"time": 0.0, "opacity": 0},
                            {"time": 0.4, "opacity": 1},
                            {"time": 4.5, "opacity": 1},
                        ],
                    }
                ],
            }),
        )

    monkeypatch.setattr(gen._llm, "generate", fake_llm_generate)
    res = await gen.generate(
        description="成本下降数字",
        text_content="$0.8",
        duration_s=4.5,
        width=1280,
        height=720,
        scene_context={"luminance": 215.0, "dominant_colors": ["#e4e7ee"], "disable_scene_graph": True},
        persist=False,
    )
    assert res["success"] is True, res.get("error")
    assert captured_prompts and "实拍底片明暗与对比度约束" in captured_prompts[0]
    counter_kfs = res["mg_def"]["elements"][0]["keyframes"]
    assert any("progress" in kf for kf in counter_kfs), counter_kfs
    # Must settle at progress=1.0 well before 4.5s and hold through the end.
    assert any(float(kf["time"]) <= 3.2 and float(kf.get("progress", 0)) >= 0.99 for kf in counter_kfs)


def test_qa_text_uses_short_canvas_edge_for_vertical_portrait() -> None:
    from clipwright.animation.qa import qa_text

    mg_ok = {
        "width": 1080,
        "height": 1920,
        "duration_sec": 4.5,
        "elements": [{"type": "text", "content": "华为 100W", "font_size": 48}],
    }
    assert qa_text(mg_ok) == []

    mg_tiny = {
        "width": 1080,
        "height": 1920,
        "duration_sec": 4.5,
        "elements": [{"type": "text", "content": "华为 100W", "font_size": 30}],
    }
    assert any("4%" in msg for msg in qa_text(mg_tiny))

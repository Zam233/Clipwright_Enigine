"""Offline scene compilation, preview and random-access frame regression tests."""
import itertools
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import ValidationError

from clipwright.animation.layout_solver import LayoutSolver
from clipwright.animation.mg.validator import validate_mg_json
from clipwright.animation.mg_renderer import MGRenderer
from clipwright.api.animation import router
from clipwright.schema.scene_graph import AnimationSceneGraph


def scene(**changes):
    payload = dict(mode='talking_head', duration_sec=12, camera=dict(zoom_to=1.07, pan_x=8),
                   nodes=[dict(kind='grid', columns=2, stagger_ms=170, enter=dict(preset='spring'), children=[
                       dict(kind='kinetic_headline', title='帧艺 Clipwright 混合排版测试 ' * 3),
                       dict(kind='kpi_counter', to_val=42.5, suffix='万'),
                       dict(kind='bullet_list', items=['第一项', '第二项']),
                       dict(kind='bar_chart', bars=[dict(label='R&D', value=50)])])],
                   avoid_boxes=[dict(x=.42, y=.05, w=.20, h=.7), dict(x=0, y=.79, w=1, h=.21)])
    return AnimationSceneGraph.model_validate({**payload, **changes})


@pytest.mark.parametrize('width,height', [(1920, 1080), (1080, 1920)])
def test_projection_stagger_and_wrap(width, height):
    graph = scene()
    mg = LayoutSolver().solve(graph, width=width, height=height)
    assert mg == LayoutSolver().solve(graph, width=width, height=height)
    assert validate_mg_json(mg)[0]
    groups = mg['elements']
    assert len(groups) == 4
    assert '\n' in groups[0]['children'][0]['content']
    assert groups[1]['keyframes'][1]['time'] == pytest.approx(.17)
    assert max(f['scale'] for f in groups[0]['keyframes']) > groups[0]['keyframes'][-1]['scale']
    for p in (0, .5, 1):
        boxes = []
        zoom = 1 + .07*p
        for g in groups:
            x = (g['x']-width/2)*zoom+width/2+8*p
            y = (g['y']-height/2)*zoom+height/2
            box = x, y, x+g['width']*zoom, y+g['height']*zoom
            assert 0 <= x < box[2] <= width and 0 <= y < box[3] <= height
            boxes.append(box)
        forbidden = [(a.x*width, a.y*height, (a.x+a.w)*width, (a.y+a.h)*height) for a in graph.avoid_boxes]
        for a, b in itertools.chain(itertools.combinations(boxes, 2), itertools.product(boxes, forbidden)):
            assert a[2] <= b[0] or b[2] <= a[0] or a[3] <= b[1] or b[3] <= a[1]


def test_impossible_layout_and_invalid_contract_fail_closed():
    with pytest.raises(ValueError, match='avoid_boxes'):
        LayoutSolver().solve(scene(avoid_boxes=[dict(x=0, y=0, w=1, h=1)]))
    for invalid in [dict(nodes=[dict(kind='group')]), dict(duration_sec=float('inf')),
                    dict(region=dict(x=.7, y=0, w=.4, h=.2))]:
        with pytest.raises(ValidationError):
            scene(**invalid)


def primitive(kind, **props):
    return dict(type=kind, x=0, y=0, width=240, height=100,
                keyframes=[dict(time=0, opacity=1), dict(time=4, opacity=1)], **props)


def composition(child):
    return dict(animation_id='offline', width=640, height=360, duration_sec=4,
                camera=dict(zoom_to=1.2, pan_x=20), elements=[primitive('group', children=[child])])


@pytest.mark.parametrize('bad', [
    primitive('svg_path', d='M0 0 L20 20" onload="x'),
    primitive('svg_path', d='M0 0 L20 20', stroke_color='url(https://invalid.invalid)'),
    primitive('backdrop_card', background='red;position:fixed'),
    primitive('counter', from_val=0, to_val=float('nan')),
    primitive('counter', from_val=0, to_val=1, decimals=999),
    primitive('clip_wipe', direction='diagonal'),
    primitive('svg_path', d='M0 0 C100 200'),
    primitive('svg_path', d='M0 0 L1e999 20'),
    primitive('image', src='%2e%2e%2fsecret.png'),
    primitive('image', src='https://invalid.invalid/example.png'),
    primitive('group', children=[primitive('mesh')]),
    {**primitive('group', children=[]), 'keyframes': [dict(time=0, opacity=1)]},
    {**primitive('counter', from_val=1, to_val=2), 'keyframes': [dict(time=0, progress=0), dict(time=3, progress=1)]},
])
def test_invalid_nested_input_rejected_by_both_boundaries(bad):
    mg = composition(bad)
    assert not validate_mg_json(mg)[0]
    with pytest.raises(ValueError):
        MGRenderer.render(mg)


def test_api_compiles_scene_and_keeps_duration():
    app = FastAPI()
    app.include_router(router)
    client = TestClient(app)
    url = '/api/animation/mg/html'
    response = client.post(url, json={'scene_graph': scene().model_dump(mode='json'), 'width': 1080, 'height': 1920})
    assert response.status_code == 200, response.text
    data = response.json()
    assert data['duration_sec'] == 12 and data['mg_def']['height'] == 1920
    assert 'data-counter=' in data['html']
    assert client.post(url, json={'mg_json': composition(primitive('svg_path', d=''))}).status_code == 400


def test_paused_timeline_random_access_in_chromium():
    from playwright.sync_api import sync_playwright

    counter = primitive('counter', from_val=100, to_val=-20, prefix='≈', suffix='万', decimals=1)
    counter['keyframes'] = [dict(time=0, progress=0), dict(time=2, progress=.25), dict(time=4, progress=1)]
    wipe = primitive('clip_wipe', direction='bottom_to_top', background='#abcdef')
    path = primitive('svg_path', d='M0 20 L200 20')
    path['keyframes'] = [dict(time=0, stroke_dashoffset=200), dict(time=4, stroke_dashoffset=0)]
    card = primitive('backdrop_card', border_radius=14)
    mg = composition(primitive('group', children=[primitive('group', children=[counter, wipe, path, card])]))
    parent = mg['elements'][0]
    for _ in range(3):
        parent['keyframes'] = [dict(time=t, opacity=.5, translate_x=t*5) for t in (0, 4)]
        parent = parent['children'][0]
    with sync_playwright() as runtime:
        browser = runtime.chromium.launch(headless=True)
        page = browser.new_page(offline=True)
        failures = []
        page.on('pageerror', lambda exc: failures.append(str(exc)))
        page.set_content(MGRenderer.render(mg))
        def sample(t):
            return page.evaluate('''t => {
              window.__timelines.main.seek(t);
              const style = s => getComputedStyle(document.querySelector(s));
              return [document.querySelector('[data-counter]').textContent,
                      parseFloat(style('path').strokeDashoffset), style('.mg-clip_wipe').clipPath,
                      style('.mg-backdrop_card').backdropFilter,
                      [...document.querySelectorAll('.mg-group')].reduce((p,g)=>p*getComputedStyle(g).opacity,1),
                      new DOMMatrix(style('.mg-group').transform).a];
            }''', t)
        mid = sample(2)
        assert sample(4)[:2] == ['≈-20.0万', 0]
        assert sample(0)[:2] == ['≈100.0万', 200]
        assert sample(2) == mid
        assert mid[:2] == ['≈70.0万', 100]
        assert mid[2].startswith('inset(50%') and 'blur(' in mid[3]
        assert mid[4:] == pytest.approx([.125, 1.1])
        assert not failures
        browser.close()


def test_named_beat_is_reserved_and_late_trigger_is_precise():
    graph = scene(beats=[dict(id='late', trigger_sec=11.8), dict(trigger_sec=2)], nodes=[
        dict(kind='kinetic_headline', title='first'),
        dict(kind='kinetic_headline', title='second', beat_id='late')])
    groups = LayoutSolver().solve(graph)['elements']
    assert [g['keyframes'][1]['time'] for g in groups] == [2, 11.8]


def test_scene_video_preview_waits_for_cold_probe(monkeypatch, tmp_path):
    from unittest.mock import AsyncMock
    from clipwright.animation.hyperframes_renderer import HyperframesRenderer

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(HyperframesRenderer, 'ais_available', AsyncMock(return_value=False))
    probe = AsyncMock(return_value=True)
    render = AsyncMock(return_value=None)
    monkeypatch.setattr(HyperframesRenderer, 'await_available', probe)
    monkeypatch.setattr(HyperframesRenderer, 'render_mg_html_to_mov', render)
    app = FastAPI()
    app.include_router(router)
    client = TestClient(app)
    response = client.post('/api/animation/preview', json={'scene_graph': scene().model_dump(mode='json')})
    probe.assert_awaited_once()
    render.assert_awaited_once()
    assert 'data-counter=' in render.await_args.args[0]
    assert response.status_code == 500  # Mock renderer deliberately returns no file.


# ── B1.4 BrowserRenderPool + HyperframesRenderer 集成 ────────────────────────


def _pool_page_html(width: int, height: int, *, color: str = "#22c55e",
                    square: tuple[int, int, int, int] = (10, 10, 60, 60),
                    extra: str = "") -> str:
    sx, sy, sw, sh = square
    return (
        f'<html data-width="{width}" data-height="{height}" data-fps="5">'
        '<body style="margin:0;background:transparent;overflow:hidden">'
        f'<div style="position:absolute;left:{sx}px;top:{sy}px;width:{sw}px;'
        f'height:{sh}px;background:{color}"></div>{extra}'
        '<script>window.__timelines={main:{seek:function(){}}};</script>'
        '</body></html>'
    )


async def test_browser_pool_reuses_resident_chromium_and_adjusts_viewports(tmp_path) -> None:
    from PIL import Image

    from clipwright.animation.browser_pool import BrowserRenderPool

    assert BrowserRenderPool.is_available() is True
    pool = BrowserRenderPool()
    try:
        pids = []
        for w, h in ((1920, 1080), (1080, 1920), (640, 360), (320, 180)):
            html_file = tmp_path / f"vp_{w}x{h}.html"
            html_file.write_text(_pool_page_html(w, h), encoding="utf-8")
            frames = await pool.capture_frames(
                html_file, [0.0], width=w, height=h,
                out_dir=tmp_path / f"vp_out_{w}x{h}", transparent=True,
            )
            assert len(frames) == 1
            im = Image.open(frames[0]).convert("RGBA")
            assert im.size == (w, h)
            assert im.getpixel((w - 5, h - 5))[3] == 0
            r, g, b, a = im.getpixel((20, 20))
            assert a > 200 and g > r and g > b
            pids.append(pool.browser_pid)
        assert all(isinstance(pid, int) and pid > 0 for pid in pids)
        assert len(set(pids)) == 1, f"视口切换不应重启 Chromium: {pids}"
        assert pool.active_slots() == 0
    finally:
        await pool.close()


async def test_browser_pool_concurrent_captures_isolated_by_context(tmp_path) -> None:
    import asyncio

    from PIL import Image

    from clipwright.animation.browser_pool import BrowserRenderPool

    pool = BrowserRenderPool(max_pages=4)
    colors = ["#ff0000", "#00ff00", "#0000ff", "#ffff00"]
    try:
        tasks = []
        for i, color in enumerate(colors):
            html_file = tmp_path / f"conc_{i}.html"
            html_file.write_text(
                _pool_page_html(320, 180, color=color, square=(0, 0, 320, 180)),
                encoding="utf-8",
            )
            tasks.append(pool.capture_frames(
                html_file, [0.0], width=320, height=180,
                out_dir=tmp_path / f"conc_out_{i}", transparent=True,
            ))
        results = await asyncio.gather(*tasks)
        for frames, expected in zip(results, ((255, 0, 0), (0, 255, 0), (0, 0, 255), (255, 255, 0))):
            assert len(frames) == 1 and Path(frames[0]).is_file()
            im = Image.open(frames[0]).convert("RGBA")
            r, g, b, a = im.getpixel((40, 40))
            assert a == 255
            assert r >= expected[0] - 5 and g >= expected[1] - 5 and b >= expected[2] - 5
        assert pool.active_slots() == 0
    finally:
        await pool.close()


async def test_browser_pool_recovers_after_page_and_browser_crash(tmp_path) -> None:
    from PIL import Image

    from clipwright.animation.browser_pool import BrowserRenderPool

    pool = BrowserRenderPool()
    html_file = tmp_path / "recover.html"
    html_file.write_text(_pool_page_html(320, 180), encoding="utf-8")
    try:
        first = await pool.capture_frames(
            html_file, [0.0], width=320, height=180, out_dir=tmp_path / "r1", transparent=True
        )
        assert len(first) == 1
        old_pid = pool.browser_pid
        assert old_pid
        # 直接模拟页面被外部关闭（F17_T2_01 同类路径）。
        await pool._page.close()
        second = await pool.capture_frames(
            html_file, [0.0], width=320, height=180, out_dir=tmp_path / "r2", transparent=True
        )
        assert len(second) == 1 and Path(second[0]).is_file()
        assert Image.open(second[0]).convert("RGBA").getpixel((20, 20))[1] > 150

        # 直接关闭底层浏览器进程，验证下次抓帧自动拉起新实例。
        await pool._browser.close()
        third = await pool.capture_frames(
            html_file, [0.0], width=320, height=180, out_dir=tmp_path / "r3", transparent=True
        )
        assert len(third) == 1 and Path(third[0]).is_file()
        assert Image.open(third[0]).convert("RGBA").getpixel((20, 20))[1] > 150
        assert pool.browser_pid is not None
    finally:
        await pool.close()


async def test_browser_pool_timeout_cancellation_releases_slot(tmp_path) -> None:
    import asyncio

    from PIL import Image

    from clipwright.animation.browser_pool import BrowserRenderPool

    slow = tmp_path / "slow.html"
    slow.write_text(
        '<html data-width="320" data-height="180"><body>'
        '<script>window.__timelines={main:{seek:function(){'
        'var t=Date.now();while(Date.now()-t<1200){}}}};</script>'
        '</body></html>',
        encoding="utf-8",
    )
    fast = tmp_path / "fast.html"
    fast.write_text(_pool_page_html(320, 180, color="#ef4444", square=(0, 0, 320, 180)), encoding="utf-8")
    pool = BrowserRenderPool(max_pages=1)
    try:
        with pytest.raises(asyncio.TimeoutError):
            await asyncio.wait_for(
                pool.capture_frames(slow, [0.0], width=320, height=180, out_dir=tmp_path / "slow_out"),
                timeout=0.15,
            )
        assert pool.active_slots() == 0
        recovered = await asyncio.wait_for(
            pool.capture_frames(fast, [0.0], width=320, height=180, out_dir=tmp_path / "fast_out"),
            timeout=15.0,
        )
        assert len(recovered) == 1 and Path(recovered[0]).is_file()
        r, g, b, a = Image.open(recovered[0]).convert("RGBA").getpixel((20, 20))
        assert a > 200 and r > 180 and g < 100
    finally:
        await pool.close()


async def test_browser_pool_blocks_external_http_requests(tmp_path) -> None:
    from PIL import Image

    from clipwright.animation.browser_pool import BrowserRenderPool

    html_file = tmp_path / "ext.html"
    html_file.write_text(
        _pool_page_html(
            320, 180,
            extra='<img src="https://evil.example/a.png"><img src="http://evil.example/b.png">',
        ),
        encoding="utf-8",
    )
    pool = BrowserRenderPool()
    try:
        frames = await pool.capture_frames(
            html_file, [0.0], width=320, height=180, out_dir=tmp_path / "ext_out", transparent=True
        )
        assert len(frames) == 1 and Path(frames[0]).is_file()
        im = Image.open(frames[0]).convert("RGBA")
        assert im.size == (320, 180)
        assert im.getpixel((300, 160))[3] == 0
        assert pool.blocked_external_requests >= 2
    finally:
        await pool.close()


async def test_browser_pool_rejects_non_positive_viewports(tmp_path) -> None:
    from clipwright.animation.browser_pool import BrowserRenderPool

    pool = BrowserRenderPool()
    try:
        for w, h in ((0, 180), (320, -1), (-10, -20), (10.5, 20)):
            with pytest.raises(ValueError):
                await pool.capture_frames(tmp_path / "missing.html", [0.0], width=w, height=h)
    finally:
        await pool.close()


def test_browser_pool_degrades_when_playwright_or_chromium_missing(monkeypatch) -> None:
    import sys

    from clipwright.animation.browser_pool import BrowserRenderPool

    monkeypatch.setenv("PLAYWRIGHT_BROWSERS_PATH", "/nonexistent/browsers")
    assert BrowserRenderPool.is_available() is False
    monkeypatch.setitem(sys.modules, "playwright", None)
    monkeypatch.setitem(sys.modules, "playwright.async_api", None)
    assert BrowserRenderPool.is_available() is False


async def test_browser_pool_idle_reclaim_and_idempotent_close(tmp_path) -> None:
    import asyncio

    from clipwright.animation.browser_pool import BrowserRenderPool

    pool = BrowserRenderPool(idle_timeout=0.2)
    html_file = tmp_path / "idle.html"
    html_file.write_text(_pool_page_html(160, 90), encoding="utf-8")
    try:
        frames = await pool.capture_frames(
            html_file, [0.0], width=160, height=90, out_dir=tmp_path / "idle1"
        )
        assert len(frames) == 1 and pool._browser is not None
        for _ in range(40):
            if pool._browser is None:
                break
            await asyncio.sleep(0.1)
        assert pool._browser is None, "空闲超时后应自动回收 Chromium 进程"
        frames2 = await pool.capture_frames(
            html_file, [0.0], width=160, height=90, out_dir=tmp_path / "idle2"
        )
        assert len(frames2) == 1 and pool._browser is not None
    finally:
        await pool.close()
    assert getattr(pool, "_browser", None) is None
    await pool.close()  # 幂等


async def test_hyperframes_renderer_uses_resident_browser_pool(tmp_path) -> None:
    import io
    import json
    import shutil
    import subprocess

    from PIL import Image

    from clipwright.animation.browser_pool import BrowserRenderPool
    from clipwright.animation.hyperframes_renderer import HyperframesRenderer
    from clipwright.animation.mg_renderer import MGRenderer

    pool = HyperframesRenderer.get_browser_pool()
    assert isinstance(pool, BrowserRenderPool)
    assert HyperframesRenderer._get_browser_pool() is pool

    html = _pool_page_html(160, 90, color="#ffffff", square=(20, 20, 60, 40))
    out_dir = tmp_path / "hf_pool_out"
    mov = tmp_path / "pool_out.mov"
    try:
        pooled = await HyperframesRenderer.render_with_pool(
            html, out_dir, mov, width=160, height=90, fps=5.0, duration_sec=0.2
        )
        assert pooled and Path(pooled).is_file() and Path(pooled).stat().st_size > 0
        if shutil.which("ffprobe"):
            probe = subprocess.run(
                ["ffprobe", "-v", "error", "-select_streams", "v:0",
                 "-show_entries", "stream=codec_name,pix_fmt,width,height",
                 "-of", "json", str(mov)],
                capture_output=True, text=True, encoding="utf-8", errors="replace",
            )
            info = json.loads(probe.stdout)["streams"][0]
            assert info["pix_fmt"] == "argb"
            assert (int(info["width"]), int(info["height"])) == (160, 90)

        # render_mg_html_to_mov(use_pool=True) 优先走常驻池，绝不调用外部 CLI run_cmd。
        called = {"n": 0}

        async def _forbidden_cmd(_cmd):
            called["n"] += 1
            raise AssertionError("常驻池可用时不应回退 CLI")

        small_mg = {
            "animation_id": "pool_small", "width": 160, "height": 90, "duration_sec": 0.2,
            "elements": [{
                "type": "shape", "shape": "rect", "x": 20, "y": 20, "width": 60, "height": 40,
                "background": "#22c55e", "border_radius": 0,
                "keyframes": [{"time": 0.0, "opacity": 1.0}, {"time": 0.2, "opacity": 1.0}],
            }],
        }
        mg_html = MGRenderer.render(small_mg, width=160, height=90, fps=5)
        mov2 = tmp_path / "pool_mg.mov"
        out = await HyperframesRenderer.render_mg_html_to_mov(
            mg_html, str(tmp_path / "mg_out"), str(mov2), fps=5.0,
            timeout=30.0, run_cmd=_forbidden_cmd, use_pool=True,
            validate=lambda p: Path(p).is_file(),
        )
        assert out == str(mov2) and mov2.is_file() and called["n"] == 0

        # 单帧 PNG 同样可复用常驻池（透明背景 RGBA）。
        png = await HyperframesRenderer.render_mg_html_to_png(
            mg_html, str(tmp_path / "png_out"), time_sec=0.1, timeout=20.0,
        )
        assert png and png[:8] == b"\x89PNG\r\n\x1a\n"
        im = Image.open(io.BytesIO(png)).convert("RGBA")
        assert im.size == (160, 90)
        assert im.getpixel((150, 80))[3] == 0
    finally:
        await pool.close()


# ── B1.5 PIL mg_fastpath 扩容与几何/Alpha 一致性 ────────────────────────────


def _fastpath_static_frame(mg_def: dict, tmp_path, name: str, size=(640, 360)):
    from PIL import Image

    from clipwright.animation import mg_fastpath

    frames, _dur = mg_fastpath.render_frames(mg_def, tmp_path / name, size, 1.0)
    assert frames and Path(frames[-1]).is_file()
    return Image.open(frames[-1]).convert("RGBA")


def test_fastpath_whitelist_expansion_and_chrome_fallback(tmp_path) -> None:
    import json

    from clipwright.animation import mg_fastpath

    good = {
        "animation_id": "fp_whitelist",
        "width": 640, "height": 360, "duration_sec": 1.0,
        "style": {
            "background": "#102030",
            "font_family": '"Microsoft YaHei", "PingFang SC", "Noto Sans SC", sans-serif',
        },
        "elements": [{
            "type": "text", "id": "t0", "name": "标题", "content": "中文快路径",
            "x": "center", "y": "center", "width": 500, "text_align": "center",
            "text_stroke": "2px rgba(0, 0, 0, 0.8)", "font_size": 48, "font_color": "#ffffff",
            "keyframes": [
                {"time": 0.0, "opacity": 0.0, "scale_x": 0.8, "scale_y": 0.8},
                {"time": 1.0, "opacity": 1.0, "scale_x": 1.0, "scale_y": 1.0},
            ],
        }],
    }
    ok, reason = mg_fastpath.fastpath_eligible(good)
    assert ok is True, reason
    im = _fastpath_static_frame(good, tmp_path, "fp_good")
    assert im.getpixel((5, 5)) == (0x10, 0x20, 0x30, 255)
    assert im.getextrema()[3][1] > 0

    bad_font = json.loads(json.dumps(good))
    bad_font["style"]["font_family"] = "Microsoft YaHei, JetBrains Mono"
    ok_b, why_b = mg_fastpath.fastpath_eligible(bad_font)
    assert ok_b is False and "字族" in why_b

    # 不支持元素与滤镜必须拒绝并回退 Chrome
    bad_svg = {
        "duration_sec": 1.0,
        "elements": [{
            "type": "svg_path", "d": "M0 0 L20 20", "stroke_color": "#fff",
            "keyframes": [{"time": 0.0, "opacity": 1.0}],
        }],
    }
    assert mg_fastpath.fastpath_eligible(bad_svg)[0] is False
    bad_blur = json.loads(json.dumps(good))
    bad_blur["elements"][0]["filter"] = "blur(8px)"
    assert mg_fastpath.fastpath_eligible(bad_blur)[0] is False

    # layout_solver 12s kinetic_headline 编译结果（含 group 包装与 CJK 排版）必须可走快路径
    graph = AnimationSceneGraph.model_validate({
        "mode": "overlay", "duration_sec": 12.0, "layer": "main_anim",
        "nodes": [{"kind": "kinetic_headline", "title": "十二秒无截断"}],
    })
    mg_def = LayoutSolver().solve(graph, width=1920, height=1080)
    ok_layout, why_layout = mg_fastpath.fastpath_eligible(mg_def)
    assert ok_layout is True, why_layout

    # group 内含 clip_inset 等未支持属性时仍应拒绝
    bad_group = {
        "duration_sec": 1.0,
        "elements": [{
            "type": "group", "x": 0, "y": 0, "width": 100, "height": 100,
            "keyframes": [{"time": 0.0, "opacity": 1.0, "clip_inset": [0, 50, 0, 0]}],
            "children": [{
                "type": "text", "content": "x", "x": 0, "y": 0,
                "keyframes": [{"time": 0.0, "opacity": 1.0}],
            }],
        }],
    }
    assert mg_fastpath.fastpath_eligible(bad_group)[0] is False


def test_fastpath_text_align_stroke_and_no_clipping(tmp_path) -> None:
    from clipwright.animation import mg_fastpath

    def _align_mg(align: str) -> dict:
        return {
            "animation_id": f"fp_align_{align}", "width": 500, "height": 150, "duration_sec": 1.0,
            "elements": [{
                "type": "text", "content": "AB", "x": 50, "y": 40, "width": 400,
                "text_align": align, "font_size": 48, "font_color": "#ffffff",
                "keyframes": [{"time": 0.0, "opacity": 1.0}, {"time": 1.0, "opacity": 1.0}],
            }],
        }

    centers = {}
    for align in ("left", "center", "right"):
        img = _fastpath_static_frame(_align_mg(align), tmp_path, f"fp_align_{align}", (500, 150))
        bbox = img.getbbox()
        assert bbox is not None
        centers[align] = (bbox[0] + bbox[2]) / 2.0
    assert centers["left"] + 60 < centers["center"] < centers["right"] - 60

    # 描边确实绘制出黑色描边像素，且 180px 大字号描边不被图层边界裁切。
    def _big_mg(stroke: str | None) -> dict:
        el = {
            "type": "text", "content": "大字", "x": "center", "y": "center",
            "font_size": 180, "font_color": "#ffffff",
            "keyframes": [{"time": 0.0, "opacity": 1.0}, {"time": 1.0, "opacity": 1.0}],
        }
        if stroke is not None:
            el["text_stroke"] = stroke
        return {
            "animation_id": "fp_big", "width": 640, "height": 360, "duration_sec": 1.0,
            "elements": [el],
        }

    plain = _fastpath_static_frame(_big_mg(None), tmp_path, "fp_big_plain", (640, 360))
    stroked = _fastpath_static_frame(_big_mg("8px #000000"), tmp_path, "fp_big_stroke", (640, 360))
    pb, sb = plain.getbbox(), stroked.getbbox()
    assert pb is not None and sb is not None
    assert sb[0] <= pb[0] - 1 and sb[1] <= pb[1] - 1
    assert sb[2] >= pb[2] + 1 and sb[3] >= pb[3] + 1
    assert 0 < sb[0] and 0 < sb[1] and sb[2] < 640 and sb[3] < 360
    dark = sum(1 for r, g, b, a in stroked.getdata() if a > 128 and max(r, g, b) < 40)
    bright = sum(1 for r, g, b, a in stroked.getdata() if a > 128 and min(r, g, b) > 200)
    assert dark > 0 and bright > 0


def test_fastpath_centered_line_scale_x_keeps_center(tmp_path) -> None:
    from PIL import Image

    from clipwright.animation import mg_fastpath

    mg = {
        "animation_id": "fp_line_scale_x", "width": 640, "height": 360, "duration_sec": 1.0,
        "elements": [{
            "type": "line", "id": "bar", "x": "center", "y": "center",
            "width": 200, "height": 6, "color": "#38bdf8",
            "keyframes": [
                {"time": 0.0, "opacity": 1.0, "scale_x": 0.2},
                {"time": 0.5, "opacity": 1.0, "scale_x": 1.0},
                {"time": 1.0, "opacity": 1.0, "scale_x": 1.0},
            ],
        }],
    }
    ok, reason = mg_fastpath.fastpath_eligible(mg)
    assert ok is True, reason
    frames, _ = mg_fastpath.render_frames(mg, tmp_path / "fp_line_sx", (640, 360), 2.0)
    assert len(frames) == 2
    b0 = Image.open(frames[0]).convert("RGBA").getbbox()
    b1 = Image.open(frames[-1]).convert("RGBA").getbbox()
    assert b0 is not None and b1 is not None
    assert abs((b0[0] + b0[2]) / 2.0 - 320.0) <= 2.0
    assert abs((b1[0] + b1[2]) / 2.0 - 320.0) <= 2.0
    assert 38 <= (b0[2] - b0[0]) <= 42
    assert 198 <= (b1[2] - b1[0]) <= 202


def test_fastpath_rotate_translate_and_nonuniform_scale_inverse_geometry(tmp_path) -> None:
    import math

    from clipwright.animation import mg_fastpath

    w, h = 120, 80
    L, T = 200, 100
    angle_deg = -25.0
    tx, ty = 35.0, -20.0
    scale, scale_x, scale_y = 0.9, 1.5, 0.6
    sx, sy = scale * scale_x, scale * scale_y
    kf = {
        "opacity": 1.0, "rotate": angle_deg, "translate_x": tx, "translate_y": ty,
        "scale": scale, "scale_x": scale_x, "scale_y": scale_y,
    }
    mg = {
        "animation_id": "fp_affine_matrix", "width": 640, "height": 360, "duration_sec": 1.0,
        "elements": [{
            "type": "shape", "shape": "rect", "x": L, "y": T, "width": w, "height": h,
            "background": "#ffffff", "border_radius": 0,
            "keyframes": [{"time": 0.0, **kf}, {"time": 1.0, **kf}],
        }],
    }
    ok, reason = mg_fastpath.fastpath_eligible(mg)
    assert ok is True, reason
    img = _fastpath_static_frame(mg, tmp_path, "fp_affine_matrix")
    bbox = img.getbbox()
    assert bbox is not None

    theta = math.radians(angle_deg)
    c, s = math.cos(theta), math.sin(theta)
    ox, oy = w / 2.0, h / 2.0
    pts = []
    for px, py in ((0.0, 0.0), (w, 0.0), (w, h), (0.0, h)):
        dx, dy = px - ox, py - oy
        rx, ry = dx * c - dy * s, dx * s + dy * c
        pts.append((L + ox + tx + sx * rx, T + oy + ty + sy * ry))
    expected = (
        math.floor(min(x for x, _ in pts)),
        math.floor(min(y for _, y in pts)),
        math.ceil(max(x for x, _ in pts)),
        math.ceil(max(y for _, y in pts)),
    )
    for got, exp in zip(bbox, expected):
        assert abs(got - exp) <= 2, f"bbox {bbox} 与矩阵解析结果 {expected} 偏差过大"


def test_fastpath_negative_and_offscreen_compositing(tmp_path) -> None:
    def _mg(x, y, w=140, h=100):
        return {
            "animation_id": "fp_neg", "width": 320, "height": 180, "duration_sec": 1.0,
            "elements": [{
                "type": "shape", "shape": "rect", "x": x, "y": y, "width": w, "height": h,
                "background": "#38bdf8", "border_radius": 0,
                "keyframes": [{"time": 0.0, "opacity": 1.0}, {"time": 1.0, "opacity": 1.0}],
            }],
        }

    partial = _fastpath_static_frame(_mg(-60, -30), tmp_path, "fp_neg_partial", (320, 180))
    r, g, b, a = partial.getpixel((10, 10))
    assert a > 200 and b > r
    assert partial.getpixel((250, 150))[3] == 0

    outside = _fastpath_static_frame(_mg(-400, -400), tmp_path, "fp_neg_out", (320, 180))
    assert outside.getchannel("A").getextrema() == (0, 0)


def test_fastpath_straight_alpha_no_dark_halo(tmp_path) -> None:
    from clipwright.animation import mg_fastpath

    circle_mg = {
        "animation_id": "fp_alpha_circle", "width": 320, "height": 180, "duration_sec": 1.0,
        "elements": [{
            "type": "circle", "x": 100, "y": 30, "width": 120, "height": 120,
            "background": "#ffffff",
            "keyframes": [{"time": 0.0, "opacity": 1.0}, {"time": 1.0, "opacity": 1.0}],
        }],
    }
    im = _fastpath_static_frame(circle_mg, tmp_path, "fp_alpha_circle", (320, 180))
    assert im.getpixel((5, 5))[3] == 0
    edge = [px for px in im.getdata() if 20 < px[3] < 235]
    assert edge, "抗锯齿圆边缘应存在半透明像素"
    assert all(min(px[:3]) >= 200 for px in edge), f"半透明边缘出现暗边: {min(edge, key=lambda p: min(p[:3]))}"

    # 高斯模糊阴影也必须按直通 Alpha 反预乘，半透明红晕的 RGB 不得被黑色稀释。
    shadow_mg = {
        "animation_id": "fp_alpha_shadow", "width": 240, "height": 160, "duration_sec": 1.0,
        "elements": [{
            "type": "shape", "shape": "rect", "x": 80, "y": 50, "width": 60, "height": 60,
            "background": "#ffffff", "border_radius": 0,
            "box_shadow": "0 0 14px rgba(255, 0, 0, 1)",
            "keyframes": [{"time": 0.0, "opacity": 1.0}, {"time": 1.0, "opacity": 1.0}],
        }],
    }
    sm = _fastpath_static_frame(shadow_mg, tmp_path, "fp_alpha_shadow", (240, 160))
    halo = [
        px for px in sm.getdata()
        if 10 < px[3] < 180 and px[0] > 200 and px[1] < 40 and px[2] < 40
    ]
    assert halo, "半透明红光阴影应保持纯红 RGB（无预乘黑边）"


def test_fastpath_group_rendering_and_style_background(tmp_path) -> None:
    from clipwright.animation import mg_fastpath

    bg_mg = {
        "animation_id": "fp_style_bg", "width": 120, "height": 80, "duration_sec": 1.0,
        "style": {"background": "#102030"},
        "elements": [{
            "type": "shape", "x": 10, "y": 10, "width": 20, "height": 20,
            "background": "#ffffff", "border_radius": 0,
            "keyframes": [{"time": 0.0, "opacity": 1.0}, {"time": 1.0, "opacity": 1.0}],
        }],
    }
    bg_im = _fastpath_static_frame(bg_mg, tmp_path, "fp_style_bg", (120, 80))
    assert bg_im.getpixel((100, 60)) == (0x10, 0x20, 0x30, 255)

    group_mg = {
        "animation_id": "fp_group", "width": 400, "height": 200, "duration_sec": 1.0,
        "elements": [{
            "type": "group", "id": "g0", "x": 100, "y": 50, "width": 200, "height": 100,
            "keyframes": [
                {"time": 0.0, "opacity": 1.0, "scale": 1.0},
                {"time": 1.0, "opacity": 1.0, "scale": 1.0},
            ],
            "children": [{
                "type": "text", "content": "组", "x": 0, "y": 0, "width": 200, "height": 100,
                "text_align": "center", "font_size": 40, "font_color": "#ffffff",
                "keyframes": [{"time": 0.0, "opacity": 1.0}, {"time": 1.0, "opacity": 1.0}],
            }],
        }],
    }
    ok, reason = mg_fastpath.fastpath_eligible(group_mg)
    assert ok is True, reason
    g_im = _fastpath_static_frame(group_mg, tmp_path, "fp_group", (400, 200))
    bbox = g_im.getbbox()
    assert bbox is not None
    assert abs((bbox[0] + bbox[2]) / 2.0 - 200.0) <= 4.0

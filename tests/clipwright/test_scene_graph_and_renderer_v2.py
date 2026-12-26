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


def test_browser_pool_is_available_honors_executable_path(monkeypatch, tmp_path) -> None:
    from clipwright.animation.browser_pool import BrowserRenderPool, _find_chromium_executable

    real_exe = _find_chromium_executable()
    assert real_exe is not None
    monkeypatch.setenv("PLAYWRIGHT_BROWSERS_PATH", "/nonexistent/browsers")
    assert BrowserRenderPool.is_available() is False
    pool = BrowserRenderPool(executable_path=real_exe)
    assert pool.is_available() is True
    assert BrowserRenderPool.is_available(executable_path=real_exe) is True
    missing = BrowserRenderPool(executable_path=str(tmp_path / "missing-chrome.exe"))
    assert missing.is_available() is False


@pytest.mark.parametrize("action", ["close", "restart"])
async def test_browser_pool_late_launch_after_shutdown_is_reaped(
    tmp_path, monkeypatch, action
) -> None:
    import asyncio

    import playwright.async_api as pa

    from clipwright.animation.browser_pool import BrowserRenderPool

    started = asyncio.Event()
    release = asyncio.Event()

    class _FakeBrowser:
        def __init__(self) -> None:
            self.closed = False
            self.connected = False

        def is_connected(self) -> bool:
            return self.connected

        async def close(self) -> None:
            self.closed = True
            self.connected = False

    class _FakeChromium:
        def __init__(self, browser: _FakeBrowser) -> None:
            self._browser = browser

        async def launch(self, **_kwargs):
            started.set()
            await release.wait()
            self._browser.connected = True
            return self._browser

    class _FakePlaywright:
        def __init__(self, browser: _FakeBrowser) -> None:
            self.chromium = _FakeChromium(browser)
            self.stopped = False

        async def stop(self) -> None:
            self.stopped = True

    class _FakeStarter:
        def __init__(self, pw: _FakePlaywright) -> None:
            self._pw = pw

        async def start(self) -> _FakePlaywright:
            return self._pw

    fake_browser = _FakeBrowser()
    fake_pw = _FakePlaywright(fake_browser)
    monkeypatch.setattr(pa, "async_playwright", lambda: _FakeStarter(fake_pw))

    pool = BrowserRenderPool(launch_timeout=0.05)
    launch_task = asyncio.create_task(pool._ensure_browser())
    await asyncio.wait_for(started.wait(), timeout=2.0)
    shutdown_task = asyncio.create_task(getattr(pool, action)())
    await asyncio.wait_for(shutdown_task, timeout=5.0)
    assert pool._browser is None

    # 关闭/重启先返回后，晚完成的 Chromium 启动必须被回收而非泄漏到池里。
    release.set()
    try:
        await asyncio.wait_for(launch_task, timeout=2.0)
    except BaseException:
        pass
    await asyncio.sleep(0)
    assert fake_browser.closed is True, "关闭后晚完成的浏览器实例必须被回收"
    assert fake_pw.stopped is True
    assert pool._browser is None
    await pool.close()


async def test_browser_pool_close_during_cold_launch_completes_cleanly(
    tmp_path, monkeypatch
) -> None:
    import asyncio

    import playwright.async_api as pa

    from clipwright.animation.browser_pool import BrowserRenderPool

    started = asyncio.Event()
    release = asyncio.Event()

    class _Browser:
        def __init__(self) -> None:
            self.closed = False
            self.connected = False

        def is_connected(self) -> bool:
            return self.connected

        async def close(self) -> None:
            self.closed = True
            self.connected = False

    class _Chromium:
        def __init__(self, browser: _Browser) -> None:
            self._browser = browser

        async def launch(self, **_kwargs):
            started.set()
            await release.wait()
            self._browser.connected = True
            return self._browser

    class _PW:
        def __init__(self, browser: _Browser) -> None:
            self.chromium = _Chromium(browser)
            self.stopped = False

        async def stop(self) -> None:
            self.stopped = True

    class _Starter:
        def __init__(self, pw: _PW) -> None:
            self._pw = pw

        async def start(self) -> _PW:
            return self._pw

    fake_browser = _Browser()
    fake_pw = _PW(fake_browser)
    monkeypatch.setattr(pa, "async_playwright", lambda: _Starter(fake_pw))

    pool = BrowserRenderPool(launch_timeout=5.0)
    launch_task = asyncio.create_task(pool._ensure_browser())
    await asyncio.wait_for(started.wait(), timeout=2.0)
    close_task = asyncio.create_task(pool.close())
    await asyncio.sleep(0.05)
    release.set()
    # 冷启动在 close 的 drain 窗口内完成：close 必须正常返回，不得把旧启动
    # 任务因代际失效抛出的 CancelledError 透传给调用方。
    await asyncio.wait_for(close_task, timeout=3.0)
    try:
        await asyncio.wait_for(launch_task, timeout=2.0)
    except BaseException:
        pass
    assert fake_browser.closed is True
    assert fake_pw.stopped is True
    assert pool._browser is None
    await pool.close()


async def test_browser_pool_blocks_ws_wss_and_ftp_requests(tmp_path) -> None:
    from PIL import Image

    from clipwright.animation.browser_pool import BrowserRenderPool

    html_file = tmp_path / "ext_ws_ftp.html"
    html_file.write_text(
        _pool_page_html(
            320, 180,
            extra=(
                '<img src="ftp://evil.example/a.png">'
                '<script>try{new WebSocket("ws://evil.example/ws");'
                'new WebSocket("wss://evil.example/wss");}catch(e){}</script>'
            ),
        ),
        encoding="utf-8",
    )
    pool = BrowserRenderPool()
    try:
        frames = await pool.capture_frames(
            html_file, [0.0], width=320, height=180,
            out_dir=tmp_path / "ext_ws_out", transparent=True,
        )
        assert len(frames) == 1 and Path(frames[0]).is_file()
        assert Image.open(frames[0]).convert("RGBA").getpixel((300, 160))[3] == 0
        assert pool.blocked_external_requests >= 3
    finally:
        await pool.close()


async def test_hyperframes_pool_kill_switch_and_png_cleanup(tmp_path, monkeypatch) -> None:
    import types

    from clipwright.animation.hyperframes_renderer import HyperframesRenderer
    from clipwright.animation.mg_renderer import MGRenderer

    small_mg = {
        "animation_id": "pool_kill", "width": 160, "height": 90, "duration_sec": 0.2,
        "elements": [{
            "type": "shape", "shape": "rect", "x": 20, "y": 20, "width": 60, "height": 40,
            "background": "#22c55e", "border_radius": 0,
            "keyframes": [{"time": 0.0, "opacity": 1.0}, {"time": 0.2, "opacity": 1.0}],
        }],
    }
    mg_html = MGRenderer.render(small_mg, width=160, height=90, fps=5)
    monkeypatch.setenv("CLIPWRIGHT_HF_DISABLE_POOL", "1")

    # 直接调用 render_with_pool 也必须遵守 kill-switch。
    mov = tmp_path / "disabled.mov"
    assert await HyperframesRenderer.render_with_pool(
        mg_html, tmp_path / "pool_dir", mov, width=160, height=90, fps=5.0, duration_sec=0.2
    ) is None
    assert not mov.exists()

    # use_pool=True 也不能绕过 kill-switch，应回退 CLI run_cmd。
    called = {"n": 0}

    async def _fake_render_cmd(cmd):
        called["n"] += 1
        Path(cmd[cmd.index("-o") + 1]).write_bytes(b"\x00" * 4096)
        return types.SimpleNamespace(returncode=0, stdout=b"", stderr=b"")

    mov2 = tmp_path / "cli_fallback.mov"
    out = await HyperframesRenderer.render_mg_html_to_mov(
        mg_html, str(tmp_path / "mov_out"), str(mov2), fps=5.0,
        timeout=30.0, run_cmd=_fake_render_cmd, use_pool=True,
        validate=lambda p: Path(p).is_file(),
    )
    assert out == str(mov2) and mov2.is_file() and called["n"] == 1

    # PNG 的 CLI 回退路径遵守 kill-switch 且清理 mg_png_* 临时目录。
    png_out_dir = tmp_path / "png_cleanup_cli"
    png_out_dir.mkdir(parents=True, exist_ok=True)

    async def _fake_png_cmd(cmd):
        out_idx = cmd.index("--output")
        d = Path(cmd[out_idx + 1])
        d.mkdir(parents=True, exist_ok=True)
        (d / "snap.png").write_bytes(b"\x89PNG\r\n\x1a\nfake")
        return types.SimpleNamespace(returncode=0, stdout=b"", stderr=b"")

    png = await HyperframesRenderer.render_mg_html_to_png(
        mg_html, str(png_out_dir), time_sec=0.1, timeout=20.0, run_cmd=_fake_png_cmd,
    )
    assert png and png.startswith(b"\x89PNG")
    assert list(png_out_dir.glob("mg_png_*")) == []

    # 池路径 early return 后也必须清理 mg_png_* 临时目录。
    monkeypatch.delenv("CLIPWRIGHT_HF_DISABLE_POOL", raising=False)
    png_out_pool = tmp_path / "png_cleanup_pool"
    png_out_pool.mkdir(parents=True, exist_ok=True)
    pool = HyperframesRenderer.get_browser_pool()
    try:
        png2 = await HyperframesRenderer.render_mg_html_to_png(
            mg_html, str(png_out_pool), time_sec=0.1, timeout=20.0,
        )
        assert png2 and png2[:8] == b"\x89PNG\r\n\x1a\n"
        assert list(png_out_pool.glob("mg_png_*")) == []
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


# ── B1.6 多图层叠加 / 长时长 / 纯动画直出回归 ────────────────────────────────


def test_b16_beats_long_short_and_scene_graph_contract() -> None:
    from clipwright.animation.beats import beats_for_duration
    from clipwright.schema.scene_graph import BeatTrigger

    beats = beats_for_duration(30.0)
    assert len(beats) >= 6
    times = [float(b["time_sec"]) for b in beats]
    assert times == [0.0, 6.0, 12.0, 18.0, 24.0, 30.0]
    assert all(times[i] < times[i + 1] for i in range(len(times) - 1))
    assert times[-1] <= 30.0
    for beat in beats:
        assert {"at_sec", "time_sec", "trigger_sec", "event"} <= set(beat)
        assert float(beat["at_sec"]) == float(beat["time_sec"]) == float(beat["trigger_sec"])
        BeatTrigger.model_validate(beat)

    graph = AnimationSceneGraph.model_validate({
        "mode": "overlay", "duration_sec": 30.0, "layer": "main_anim",
        "beats": beats[:6],
        "nodes": [{"kind": "kinetic_headline", "title": "三十秒六拍动画"}],
    })
    mg = LayoutSolver().solve(graph, width=1920, height=1080)
    assert mg["duration_sec"] == pytest.approx(30.0)
    assert validate_mg_json(mg, strict_endpoints=True)[0]

    beats18 = beats_for_duration(18.0)
    t18 = [float(b["time_sec"]) for b in beats18]
    assert len(t18) >= 6
    assert all(t18[i] < t18[i + 1] for i in range(len(t18) - 1))
    assert t18[-1] <= 18.0

    short = beats_for_duration(4.0)
    assert 2 <= len(short) <= 4
    assert [float(b["at_sec"]) for b in short] == [0.0, 1.5, 3.0, 4.0]
    assert all(b.get("event") for b in short)
    tiny = beats_for_duration(0.5)
    assert 2 <= len(tiny) <= 4
    assert len({float(b["time_sec"]) for b in tiny}) == len(tiny)
    assert all(float(b["time_sec"]) <= 0.5 for b in tiny)


def _b16_box_mg(aid: str, color: str, x: int, y: int = 40, w: int = 100,
                h: int = 100, dur: float = 1.5) -> dict:
    return {
        "animation_id": aid, "width": 320, "height": 180, "duration_sec": dur,
        "elements": [{
            "type": "shape", "shape": "rect", "x": x, "y": y, "width": w, "height": h,
            "background": color,
            "keyframes": [{"time": 0.0, "opacity": 1.0}, {"time": dur, "opacity": 1.0}],
        }],
    }


def _b16_pure_timeline(*, muted_upper: bool = False, sequential: bool = False):
    from clipwright.schema.timeline import Clip, Timeline, Track

    bg_mg = {
        "animation_id": "b16_bg", "width": 320, "height": 180, "duration_sec": 1.5,
        "elements": [{
            "type": "bg", "background": "#102030",
            "keyframes": [{"time": 0.0, "opacity": 1.0}, {"time": 1.5, "opacity": 1.0}],
        }],
    }
    if sequential:
        main_clips = [
            Clip(id="b16_red", kind="animation", asset_id="", track_id="tb16_m",
                 start_sec=0.0, duration_sec=0.75,
                 metadata={"layer": "main_anim",
                           "mg_def": _b16_box_mg("b16_red", "#ff0000", 40, 30, 240, 120, 0.75)}),
            Clip(id="b16_blue", kind="animation", asset_id="", track_id="tb16_m",
                 start_sec=0.75, duration_sec=0.75,
                 metadata={"layer": "main_anim",
                           "mg_def": _b16_box_mg("b16_blue", "#0000ff", 40, 30, 240, 120, 0.75)}),
        ]
        accent_clips = []
    else:
        main_clips = [
            Clip(id="b16_main", kind="animation", asset_id="", track_id="tb16_m",
                 start_sec=0.0, duration_sec=1.5,
                 metadata={"layer": "main_anim",
                           "mg_def": _b16_box_mg("b16_main_red", "#ef4444", 60, 20, 200, 140)}),
        ]
        accent_clips = [
            Clip(id="b16_acc", kind="animation", asset_id="", track_id="tb16_a",
                 start_sec=0.0, duration_sec=1.5,
                 metadata={"layer": "accent_anim",
                           "mg_def": _b16_box_mg("b16_acc_green", "#22c55e", 110, 40, 100, 100)}),
        ]
    # Intentionally unsorted track list; z-order must come from layer metadata.
    tracks = [
        Track(id="tb16_a", name="accent_anim", kind="animation", index=2,
              muted=muted_upper, metadata={"layer": "accent_anim"}, clips=accent_clips),
        Track(id="tb16_bg", name="bg_anim", kind="animation", index=0,
              metadata={"layer": "bg_anim"},
              clips=[Clip(id="b16_bg_clip", kind="animation", asset_id="", track_id="tb16_bg",
                          start_sec=0.0, duration_sec=1.5,
                          metadata={"layer": "bg_anim", "mg_def": bg_mg})]),
        Track(id="tb16_m", name="main_anim", kind="animation", index=1,
              muted=muted_upper, metadata={"layer": "main_anim"}, clips=main_clips),
        Track(id="tb16_c", name="字幕轨", kind="caption", index=3,
              clips=[Clip(id="b16_cap", kind="caption", asset_id="", track_id="tb16_c",
                          start_sec=0.0, duration_sec=1.5, text="测试字幕")]),
    ]
    return Timeline(
        id="b16_pure", width=320, height=180, fps=10.0, duration_sec=1.5, tracks=tracks,
        metadata={"mode": "full_animation",
                  "style_bible": {"palette": {"background": "#102030"}}},
    )


def _b16_lossy_reencode_count(cmds: list[list[str]]) -> int:
    from pathlib import Path

    lossless = {"copy", "qtrle", "prores", "prores_ks", "ffv1", "png", "rawvideo"}
    exts = {".mp4", ".mkv", ".mov", ".webm", ".ts"}
    count = 0
    for cmd in cmds:
        if not cmd or "ffmpeg" not in Path(str(cmd[0])).stem.lower():
            continue
        out = str(cmd[-1])
        if Path(out).suffix.lower() not in exts:
            continue
        name = Path(out).name.lower()
        if "trim_cache" in out.lower() or name.startswith(("trim_", "fallback_", "gap")):
            continue
        vcodec = ""
        for i, tok in enumerate(cmd[:-1]):
            if tok in ("-c:v", "-vcodec", "-codec:v", "-c:v:0"):
                vcodec = str(cmd[i + 1]).strip().lower()
            elif tok == "-c" and i + 1 < len(cmd):
                vcodec = str(cmd[i + 1]).strip().lower()
        if vcodec in lossless or "-vn" in cmd:
            continue
        count += 1
    return count


def _b16_extract_pixel(video: Path, t_sec: float, png: Path) -> tuple[int, int, int]:
    import subprocess

    from PIL import Image

    subprocess.run(
        ["ffmpeg", "-y", "-loglevel", "error", "-ss", f"{t_sec:.3f}",
         "-i", str(video), "-frames:v", "1", str(png)],
        capture_output=True, check=True,
    )
    return Image.open(png).convert("RGB").getpixel((160, 90))


def test_b16_extract_segments_z_order_muted_and_mg_def_only() -> None:
    from clipwright.schema.timeline import Clip, Timeline, Track
    from clipwright.services.render import RenderService

    mg_a = _b16_box_mg("za", "#22c55e", 110)
    mg_b = _b16_box_mg("zb", "#1d4ed8", 0, 0, 320, 180)
    mg_m = _b16_box_mg("zm", "#ef4444", 60, 20, 200, 140)
    t_acc = Track(id="ta", name="accent_anim", kind="animation", index=2,
                  metadata={"layer": "accent_anim"},
                  clips=[Clip(id="ca", kind="animation", asset_id="", track_id="ta",
                              start_sec=0.0, duration_sec=1.0, metadata={"mg_def": mg_a})])
    t_bg = Track(id="tb", name="bg_anim", kind="animation", index=0,
                 metadata={"layer": "bg_anim"},
                 clips=[Clip(id="cb", kind="animation", asset_id="", track_id="tb",
                             start_sec=0.0, duration_sec=1.0, metadata={"mg_def": mg_b})])
    t_main = Track(id="tm", name="main_anim", kind="animation", index=1,
                   metadata={"layer": "main_anim"},
                   clips=[
                       Clip(id="cm", kind="animation", asset_id="", track_id="tm",
                            start_sec=0.0, duration_sec=1.0, metadata={"mg_def": mg_m}),
                       Clip(id="cm_off", kind="animation", asset_id="", track_id="tm",
                            start_sec=0.0, duration_sec=1.0, enabled=False,
                            metadata={"mg_def": mg_m}),
                   ])
    t_muted = Track(id="tmute", name="main_anim", kind="animation", index=4, muted=True,
                    metadata={"layer": "main_anim"},
                    clips=[Clip(id="cmute", kind="animation", asset_id="", track_id="tmute",
                                start_sec=0.0, duration_sec=1.0, metadata={"mg_def": mg_m})])
    t_cap = Track(id="tc", name="字幕轨", kind="caption", index=3,
                  clips=[Clip(id="cc", kind="caption", asset_id="", track_id="tc",
                              start_sec=0.0, duration_sec=1.0, text="字幕")])
    tl = Timeline(id="b16_ord", width=320, height=180, fps=10.0, duration_sec=1.0,
                  tracks=[t_acc, t_muted, t_main, t_cap, t_bg])
    _v, _ov, text_ovs, _au, hf = RenderService()._extract_segments(tl)
    assert [h["layer"] for h in hf] == ["bg_anim", "main_anim", "accent_anim"]
    assert [h["_track_idx"] for h in hf] == [0, 1, 2]
    assert all(h["mg_html"] == "" for h in hf)
    assert all(h.get("mg_def") and h.get("mg_params") == {} for h in hf)
    assert all("start_sec" in h and "duration_sec" in h for h in hf)
    assert len(hf) == 3  # muted track + disabled clip excluded
    assert any(o.get("text") == "字幕" for o in text_ovs)


async def test_b16_pure_animation_render_z_order_and_reencode_budget(
    tmp_path, monkeypatch,
) -> None:
    import subprocess

    from clipwright.services import render as render_mod
    from clipwright.services.render import RenderService

    cmds: list[list[str]] = []
    orig = render_mod.run_tracked_ff

    def spying(cmd, **kw):
        cmds.append(list(cmd))
        return orig(cmd, **kw)

    monkeypatch.setattr(render_mod, "run_tracked_ff", spying)
    tl = _b16_pure_timeline()
    svc = RenderService(work_dir=tmp_path / "wd_b16_pure")
    out = tmp_path / "b16_pure.mp4"
    res = await svc.render(tl, out, width=320, height=180, fps=10.0, force_render=True)
    assert res.success is True, res.error
    target = Path(res.output_path or out)

    probe = subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", "v:0",
         "-show_entries", "stream=codec_type:format=duration", "-of", "json", str(target)],
        capture_output=True, text=True, check=True,
    )
    import json
    info = json.loads(probe.stdout)
    assert info["streams"] and info["streams"][0]["codec_type"] == "video"
    assert float(info["format"]["duration"]) >= 1.0

    r, g, b = _b16_extract_pixel(target, 0.75, tmp_path / "b16_center.png")
    assert g > r and g > b, f"accent_anim 应在最上层显示绿色，实际={(r, g, b)}"
    assert 1 <= _b16_lossy_reencode_count(cmds) <= 2


async def test_b16_pure_animation_muted_tracks_show_background(tmp_path) -> None:
    from clipwright.services.render import RenderService

    tl = _b16_pure_timeline(muted_upper=True)
    svc = RenderService(work_dir=tmp_path / "wd_b16_muted")
    out = tmp_path / "b16_muted.mp4"
    res = await svc.render(tl, out, width=320, height=180, fps=10.0, force_render=True)
    assert res.success is True, res.error
    r, g, b = _b16_extract_pixel(Path(res.output_path or out), 0.75, tmp_path / "b16_muted.png")
    assert r < 60 and b > r, f"仅 bg_anim (#102030) 应可见，实际={(r, g, b)}"


async def test_b16_same_layer_sequential_clips_zero_bleed(tmp_path) -> None:
    from clipwright.services.render import RenderService

    tl = _b16_pure_timeline(sequential=True)
    svc = RenderService(work_dir=tmp_path / "wd_b16_seq")
    out = tmp_path / "b16_seq.mp4"
    res = await svc.render(tl, out, width=320, height=180, fps=10.0, force_render=True)
    assert res.success is True, res.error
    target = Path(res.output_path or out)
    r1, _g1, b1 = _b16_extract_pixel(target, 0.375, tmp_path / "b16_seq_r.png")
    r2, _g2, b2 = _b16_extract_pixel(target, 1.125, tmp_path / "b16_seq_b.png")
    assert r1 > 180 and b1 < 60, f"首段应为红色，实际={(r1, _g1, b1)}"
    assert b2 > 180 and r2 < 60, f"第二段应为蓝色，实际={(r2, _g2, b2)}"


async def test_b16_animation_agent_keeps_long_window_duration(
    monkeypatch,
) -> None:
    from types import SimpleNamespace

    from clipwright.agents.animation_agent import AnimationAgent
    from clipwright.schema.timeline import Clip, Track

    track = Track(id="anim_b16", name="主动画轨", kind="animation", index=1)
    vid = Clip(id="vc_long", kind="video", asset_id="a.mp4", track_id="v0",
               start_sec=0.0, duration_sec=18.0,
               metadata={"description": "【逻辑动画】mg_dynamic：长片段动画"})

    # 1) 直跑路径（_handle_logic_animation）
    agent1 = AnimationAgent()
    agent1._retry_clip_ids = set()
    agent1._tl_width, agent1._tl_height, agent1._tl_fps = 1920, 1080, 30.0
    seen: dict[str, float] = {}

    async def fake_llm_mg(_track, _clip, _aid, _name, _text, duration, _marker, _style=None):
        seen["duration"] = float(duration)

    agent1._handle_llm_mg = fake_llm_mg
    await agent1._handle_logic_animation(track, vid, "mg_dynamic", "动态动画", {}, {})
    assert seen["duration"] == pytest.approx(18.0)

    # 2) typed 批量预生成路径（_prefetch_typed_mg）
    agent2 = AnimationAgent()
    agent2._mg_typed_cache = {}
    agent2._fact_clip_ids = set()
    agent2._anim_fingerprints = {}
    agent2._tl_width, agent2._tl_height, agent2._tl_fps = 1920, 1080, 30.0
    agent2._vision_prompt = ""
    agent2._mg_category_context = {}
    typed_items: list[dict] = []

    async def fake_chunks(items, _clip_ids):
        typed_items.extend(items)
        return {}

    agent2._run_mg_batch_chunks = fake_chunks
    vid2 = Clip(id="vc_t", kind="video", asset_id="a.mp4", track_id="v0",
                start_sec=0.0, duration_sec=18.0, metadata={"description": "长片柱状图"})
    await agent2._prefetch_typed_mg(
        [(track, vid2, "bar_chart", "柱状图", {}, {})],
        SimpleNamespace(pipeline_id="b16_p"),
    )
    assert typed_items and typed_items[0]["duration_s"] == pytest.approx(18.0)

    # 3) mg_dynamic 批量预生成路径（_prefetch_mg_dynamic）
    monkeypatch.delenv("CLIPWRIGHT_ANIMATION_AGENTIC_LOOP", raising=False)
    agent3 = AnimationAgent()
    agent3._mg_batch_cache = {}
    agent3._image_index = None
    agent3._persona_prompt = ""
    agent3._tl_width, agent3._tl_height, agent3._tl_fps = 1920, 1080, 30.0
    agent3._mg_category_context = {}
    dyn_items: list[dict] = []

    async def fake_dyn_chunks(items, _clip_ids):
        dyn_items.extend(items)
        return {}

    agent3._run_mg_batch_chunks = fake_dyn_chunks
    vid3 = Clip(id="vc_d", kind="video", asset_id="a.mp4", track_id="v0",
                start_sec=0.0, duration_sec=18.0, metadata={"description": "长片动态指标"})
    await agent3._prefetch_mg_dynamic(
        [(track, vid3, "mg_dynamic", "动态动画", {}, {})],
        SimpleNamespace(pipeline_id="b16_p2"),
    )
    assert dyn_items and dyn_items[0]["duration_s"] == pytest.approx(18.0)

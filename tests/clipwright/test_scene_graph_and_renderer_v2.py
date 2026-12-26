"""Offline scene compilation, preview and random-access frame regression tests."""
import itertools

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

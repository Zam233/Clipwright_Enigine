"""Compile semantic scenes into pixel MG, without a model or browser."""
from __future__ import annotations

import hashlib
import math
from functools import lru_cache
from typing import Any

from PIL import ImageFont

from clipwright.animation.mg.validator import validate_mg_json
from clipwright.schema.scene_graph import AnimationSceneGraph, Box, MotionPreset, SceneNode

_REGIONS = {
    'top_banner': (0, 0, 1, .28), 'lower_third': (0, .65, 1, .35),
    'left_panel': (0, 0, .45, 1), 'right_panel': (.55, 0, .45, 1),
    'split_left': (0, 0, .5, 1), 'split_right': (.5, 0, .5, 1),
    'upper_left': (0, 0, .5, .5), 'upper_right': (.5, 0, .5, .5),
    'center_hero': (.1, .12, .8, .76), 'full_bleed': (0, 0, 1, 1),
}


def _safe_area(graph, width, height):
    # For affine camera motion, extrema of the inverse projection are at endpoints.
    camera = graph.camera
    poses = [(1, 0, 0)]
    if camera:
        poses += [(camera.zoom_from, 0, 0), (camera.zoom_to, camera.pan_x, camera.pan_y)]

    def project(rect, obstacle=False):
        x, y, w, h = rect
        bounds = []
        for zoom, dx, dy in poses:
            left = width / 2 + ((x - .5) * width - dx) / zoom
            top = height / 2 + ((y - .5) * height - dy) / zoom
            bounds.append((left, top, left + w * width / zoom, top + h * height / zoom))
        low, high = (math.floor, math.ceil) if obstacle else (math.ceil, math.floor)
        a, b = (min, max) if obstacle else (max, min)
        l, t, r, bot = zip(*bounds)
        return low(a(l)), low(a(t)), high(b(r)), high(b(bot))

    region = graph.region
    preferred = (region.x, region.y, region.w, region.h) if isinstance(region, Box) else _REGIONS[region]
    safe = project((.04, .04, .92, .92))
    obstacles = [project((b.x, b.y, b.w, b.h), True) for b in graph.avoid_boxes]
    # Sweep all candidate horizontal intervals and merge blocked vertical spans.
    def largest(rect):
        l, t, r, b = rect
        xs = sorted({l, r} | {x for box in obstacles for x in box[::2] if l < x < r})
        best = None
        area = 0
        for i, x in enumerate(xs):
            for end in xs[i+1:]:
                spans = sorted((y, bottom) for left, y, right, bottom in obstacles
                               if left < end and right > x and bottom > t and y < b)
                top = t
                for y, bottom in spans + [(b, b)]:
                    if y > top and (end-x)*(y-top) > area:
                        area = (end-x)*(y-top)
                        best = (x, top, end-x, y-top)
                    top = max(top, bottom)
        return best

    l, t, r, b = safe
    if l >= r or t >= b:
        raise ValueError('camera leaves no safe area')
    x, y, w, h = preferred
    target = (max(l, math.ceil(x*width)), max(t, math.ceil(y*height)),
              min(r, math.floor((x+w)*width)), min(b, math.floor((y+h)*height)))
    pocket = largest(target) if target[0] < target[2] and target[1] < target[3] else None
    if not pocket or min(pocket[2:]) < 48:
        pocket = largest(safe)
    if not pocket:
        raise ValueError('no space outside avoid_boxes')
    return pocket


@lru_cache(maxsize=96)
def _font(size):
    for path in ('msyh.ttc', '/System/Library/Fonts/PingFang.ttc',
                 '/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc', 'DejaVuSans.ttf'):
        try:
            return ImageFont.truetype(path, size)
        except OSError:
            continue
    return ImageFont.load_default(size=size)


@lru_cache(maxsize=16384)
def _advance(ch, size):
    return max(_font(size).getlength(ch), size if ord(ch) > 255 else 0)


def _fit(text, width, height, maximum, wrap=True):
    # Leave room for browser shaping/kerning differences. Never discard overflow text.
    widow_fallback = None
    explicit_newline = '\n' in text
    for size in range(min(maximum, int(height / 1.3)), 5, -2):
        lines = ['']
        used = 0
        for ch in text:
            advance = _advance(ch, size)
            if advance > width * .95:
                break
            if ch == '\n' or used + advance > width * .95:
                if not wrap or (len(lines)+1)*size*1.3 > height:
                    break
                lines.append('')
                used = 0
            if ch != '\n':
                lines[-1] += ch
                used += advance
        else:
            candidate = ('\n'.join(lines), size, math.ceil(len(lines)*size*1.3))
            if (
                wrap
                and not explicit_newline
                and len(lines) >= 2
                and len(lines[-1].strip()) == 1
                and size >= 24
            ):
                if widow_fallback is None:
                    widow_fallback = candidate
                # Stop shrinking if we already dropped >28% from the first fitting size.
                if size <= max(16, int(widow_fallback[1] * 0.72)):
                    return widow_fallback
                continue
            return candidate
    if widow_fallback is not None:
        return widow_fallback
    raise ValueError('text cannot fit safe area at readable size')


def _curve(recipe, p):
    if p == 1:
        return 1.0
    if recipe.preset == 'spring':
        # Closed form unit step, initially at rest, including critical/overdamping.
        t = p * recipe.duration_sec
        a = recipe.damping / (2 * recipe.mass)
        delta = recipe.stiffness / recipe.mass - a*a
        w = math.sqrt(abs(delta))
        if w < 1e-6:
            return 1 - math.exp(-a*t)*(1+a*t)
        if delta > 0:
            return 1 - math.exp(-a*t)*(math.cos(w*t) + a/w*math.sin(w*t))
        return 1 - ((a+w)*math.exp((w-a)*t) - (a-w)*math.exp((-w-a)*t))/(2*w)
    if recipe.preset == 'overshoot':
        return 1 + 2.7*(p-1)**3 + 1.7*(p-1)**2
    return 1-2**(-10*p) if recipe.preset == 'ease_out_expo' else p


def _motion(node, duration, beat, delay, inherited):
    enter = node.enter or inherited or MotionPreset(preset='ease_out_expo')
    # Respect late in-range cues; reserve only a final frame for out-of-range triggers.
    start = min(duration - min(duration*.1, 1/30), delay + (beat.trigger_sec if beat else 0))
    end = duration
    # Guard against LLM beats mistaking exit_sec/hold_sec for enter-end duration (e.g. 0.45s on a 4.5s clip),
    # which would fade the whole component to opacity:0 after 10% and leave the rest of the clip blank.
    min_visible = min(max(0.0, duration - start), max(0.4, duration * 0.55))
    if beat and beat.exit_sec is not None:
        if beat.exit_sec >= start + min_visible:
            end = min(end, beat.exit_sec)
    elif beat and beat.hold_sec is not None:
        hold_end = start + enter.duration_sec + beat.hold_sec
        if hold_end >= start + min_visible:
            end = min(end, hold_end)
    leave = node.exit or (MotionPreset(preset='ease_out_expo') if end < duration else None)
    span = min((end-start)*.48, enter.duration_sec)
    frames = {}

    def phase(recipe, begin, length, reverse=False, pulse=False):
        samples = min(240, max(24, math.ceil(length*60)))
        for i in range(samples+1):
            p = i/samples
            v = _curve(recipe, 1-p if reverse else p)
            # Reserve headroom for overshoot within the assigned cell.
            f = {'opacity': min(1, max(0, v)), 'scale': .86 + .10*min(1.4, v)}
            if recipe.preset in ('clip_wipe', 'type_reveal', 'path_draw'):
                f['clip_inset'] = [0, f'{100*(1-v):.5f}%', 0, 0]
            if pulse:
                f = {'opacity': 1, 'scale': .96 + .04*math.sin(math.pi*p)*min(1, abs(v))}
            frames[begin + length*p] = f

    phase(enter, start, span)
    frames[0.] = frames[start]
    leave_at = end - min(leave.duration_sec, (end-start)*.35) if leave else end
    if node.emphasis:
        phase(node.emphasis, start+span, min(node.emphasis.duration_sec, leave_at-start-span), pulse=True)
    if leave:
        phase(leave, leave_at, end-leave_at, reverse=True)
    frames[duration] = frames[max(frames)]
    return [dict(time=t, **f) for t, f in sorted(frames.items()) if t <= duration], start, span


def _component(node, rect, duration, start, span, align, canvas_width, canvas_height, style):
    x, y, w, h = rect
    output = []
    accent = style.get('accent_color') or style.get('primary_color') or '#52d9ff'
    text_color = style.get('font_color') or style.get('text_color') or '#ffffff'
    font = style.get('font_family') or style.get('font_stack') or style.get('font')

    def add(kind, box, tween=None, **attrs):
        left, top, width, height = box
        if min(width, height) <= 0:
            raise ValueError('component too small')
        stops = {0.: 0, start: 0, start+span: 1, duration: 1}
        kfs = [dict(time=t, **(tween(p) if tween else {'opacity': 1}))
               for t, p in stops.items() if tween or t in (0, duration)]
        output.append(dict(type=kind, x=left, y=top, width=width, height=height, keyframes=kfs, **attrs))

    def text(value, box, maximum=64):
        l, t, width, height = box
        content, size, block = _fit(value, width, height, maximum)
        add('text', (l, t+(height-block)//2, width, block), content=content, font_size=size,
            font_color=text_color, line_height=1.3, text_align=align, text_shadow='0 2px 5px #101828',
            **({'font_family': font} if isinstance(font, str) else {}))

    def path(d, length, box):
        add('svg_path', box, lambda p: {'stroke_dashoffset': length*(1-p)}, d=d,
            stroke_color=accent, stroke_width=max(2, min(box[2:])*.04))

    whole = (0, 0, w, h)
    kind = node.kind
    if kind == 'kinetic_headline':
        text(node.title, whole, 96)
    elif kind == 'kpi_counter':
        digits = node.decimals
        if digits is None:
            digits = min(10, max(len(f'{v:.10f}'.partition('.')[2].rstrip('0')) for v in (node.from_val, node.to_val)))
        sample = max((f'{v:.{digits}f}' for v in (node.from_val, node.to_val)), key=len)
        _, size, block = _fit(node.prefix+sample+node.suffix, w, h, 112, False)
        add('counter', (0, (h-block)//2, w, block), lambda p: {'progress': p},
            from_val=node.from_val, to_val=node.to_val, decimals=digits, prefix=node.prefix,
            suffix=node.suffix, font_color=accent, font_size=size, text_align=align)
    elif kind == 'bar_chart':
        peak = max(abs(b.value) for b in node.bars) or 1
        row = h//len(node.bars)
        for i, bar in enumerate(node.bars):
            text(f'{bar.label}  {bar.value:g}', (0, row*i, w//3, row), 44)
            if bar.value:
                add('clip_wipe', (w//3, row*i+row//4, 2*w//3*abs(bar.value)/peak, row//2),
                    lambda p: {'progress': p}, background=accent)
    elif kind == 'progress_ring':
        r = min(w, h)*.43
        fraction = min(1, max(0, node.value))
        angle = math.tau * min(fraction, .999999)
        if angle:
            path(f'M {w/2} {h/2-r} A {r} {r} 0 {int(angle>math.pi)} 1 '
                 f'{w/2+r*math.sin(angle)} {h/2-r*math.cos(angle)}', r*angle, whole)
        text(f'{node.label}\n{fraction:.0%}', (w//2-r*.65, h//2-r*.5, r*1.3, r))
    elif kind == 'comparison_cards':
        for i, label in enumerate((node.left, node.right)):
            box = (i*w//2, 0, w//2-8, h) if w >= h else (0, i*h//2, w, h//2-8)
            add('backdrop_card', box, background=('rgba(19,32,55,.8)', 'rgba(0,75,94,.8)')[i], border_radius=18)
            l, t, cw, ch = box
            text(label, (l+8, t+8, cw-16, ch-16))
    elif kind == 'flow_steps':
        steps = [str(s).strip() for s in node.steps if str(s).strip()]
        n_steps = len(steps)
        if n_steps <= 1:
            text(steps[0] if steps else '', whole)
        else:
            horizontal = w >= h and w >= n_steps * 120
            avail_dur = max(0.25, duration - start)
            reveal_window = min(avail_dur * 0.65, max(span * 1.4, 0.35 * n_steps))
            step_interval = reveal_window / max(1, n_steps)
            step_enter = max(0.16, min(0.42, step_interval * 0.85))

            def _stagger_kfs(t_begin: float, *, with_scale: bool = True) -> list[dict[str, Any]]:
                t0 = round(max(0.0, min(duration - 0.08, t_begin)), 3)
                t1 = round(min(duration, t0 + step_enter), 3)
                kfs_map: dict[float, dict[str, Any]] = {
                    0.0: {'opacity': 0, **({'scale': 0.9} if with_scale else {})},
                    t0: {'opacity': 0, **({'scale': 0.9} if with_scale else {}), 'easing': 'ease-out'},
                    t1: {'opacity': 1, **({'scale': 1.0} if with_scale else {})},
                    duration: {'opacity': 1, **({'scale': 1.0} if with_scale else {})},
                }
                return [dict(time=t, **props) for t, props in sorted(kfs_map.items())]

            if horizontal:
                arrow_w = max(22, min(42, w // (n_steps * 5)))
                card_w = max(40, (w - arrow_w * (n_steps - 1)) // n_steps)
                card_h = max(48, min(h, int(card_w * 0.72), 180))
                card_y = (h - card_h) // 2
                for i, step_label in enumerate(steps):
                    cx0 = i * (card_w + arrow_w)
                    t_step = start + i * step_interval
                    is_last = (i == n_steps - 1)
                    card_bg = 'rgba(0,75,94,.86)' if is_last else 'rgba(19,32,55,.84)'
                    kfs_card = _stagger_kfs(t_step, with_scale=True)
                    output.append(dict(
                        type='backdrop_card', x=cx0, y=card_y, width=card_w, height=card_h,
                        background=card_bg, border_radius=14,
                        border_color=accent if is_last else 'rgba(255,255,255,0.18)',
                        border_width=2 if is_last else 1,
                        keyframes=kfs_card,
                    ))
                    pad_x, pad_y = max(6, card_w // 14), max(6, card_h // 10)
                    content, size, block = _fit(
                        step_label, max(16, card_w - 2 * pad_x), max(16, card_h - 2 * pad_y), 36
                    )
                    output.append(dict(
                        type='text', x=cx0 + pad_x, y=card_y + (card_h - block) // 2,
                        width=max(16, card_w - 2 * pad_x), height=block,
                        content=content, font_size=size, font_color=text_color,
                        line_height=1.25, text_align='center',
                        text_shadow='0 2px 5px #101828',
                        **({'font_family': font} if isinstance(font, str) else {}),
                        keyframes=kfs_card,
                    ))
                    if not is_last:
                        ax0 = cx0 + card_w
                        arrow_size = max(20, min(34, arrow_w - 4))
                        arrow_h = math.ceil(arrow_size * 1.2)
                        output.append(dict(
                            type='text', x=ax0, y=card_y + (card_h - arrow_h) // 2,
                            width=arrow_w, height=arrow_h,
                            content='→', font_size=arrow_size, font_color=accent,
                            line_height=1.2, text_align='center', font_weight='bold',
                            **({'font_family': font} if isinstance(font, str) else {}),
                            keyframes=_stagger_kfs(t_step + step_enter * 0.5, with_scale=False),
                        ))
            else:
                arrow_h = max(20, min(36, h // (n_steps * 4)))
                card_h = max(36, (h - arrow_h * (n_steps - 1)) // n_steps)
                card_w = w
                for i, step_label in enumerate(steps):
                    cy0 = i * (card_h + arrow_h)
                    t_step = start + i * step_interval
                    is_last = (i == n_steps - 1)
                    card_bg = 'rgba(0,75,94,.86)' if is_last else 'rgba(19,32,55,.84)'
                    kfs_card = _stagger_kfs(t_step, with_scale=True)
                    output.append(dict(
                        type='backdrop_card', x=0, y=cy0, width=card_w, height=card_h,
                        background=card_bg, border_radius=14,
                        border_color=accent if is_last else 'rgba(255,255,255,0.18)',
                        border_width=2 if is_last else 1,
                        keyframes=kfs_card,
                    ))
                    pad_x, pad_y = max(10, card_w // 20), max(4, card_h // 10)
                    content, size, block = _fit(
                        step_label, max(16, card_w - 2 * pad_x), max(16, card_h - 2 * pad_y), 36
                    )
                    output.append(dict(
                        type='text', x=pad_x, y=cy0 + (card_h - block) // 2,
                        width=max(16, card_w - 2 * pad_x), height=block,
                        content=content, font_size=size, font_color=text_color,
                        line_height=1.25, text_align='center',
                        text_shadow='0 2px 5px #101828',
                        **({'font_family': font} if isinstance(font, str) else {}),
                        keyframes=kfs_card,
                    ))
                    if not is_last:
                        ay0 = cy0 + card_h
                        arrow_size = max(16, min(28, arrow_h - 2))
                        output.append(dict(
                            type='text', x=0, y=ay0, width=card_w, height=arrow_h,
                            content='↓', font_size=arrow_size, font_color=accent,
                            line_height=1.1, text_align='center', font_weight='bold',
                            **({'font_family': font} if isinstance(font, str) else {}),
                            keyframes=_stagger_kfs(t_step + step_enter * 0.5, with_scale=False),
                        ))
    elif kind == 'bullet_list':
        text('\n'.join('• '+item for item in node.items), whole, 48)
    elif kind == 'quote_callout':
        text(f'“{node.quote}”' + ('\n— '+node.author if node.author else ''), whole)
    elif kind == 'annotation_pointer':
        tx, ty = node.target
        a, b = max(.05*w, min(.95*w, tx*canvas_width-x)), max(.05*h, min(.95*h, ty*canvas_height-y))
        top = 0 if b >= h/2 else h*.65
        text(node.label, (0, top, w, h*.35))
        origin = h*.35 if top == 0 else h*.65
        path(f'M {w/2} {origin} L {a} {b}', math.hypot(a-w/2, b-origin), whole)
    elif kind == 'media_frame':
        add('image', whole, src=node.src, border_radius=16)
    return output


class LayoutSolver:
    def solve(self, graph: AnimationSceneGraph, *, width=1920, height=1080, style=None):
        if min(width, height) <= 0:
            raise ValueError('canvas must be positive')
        duration = graph.duration_sec
        style = style or {}
        elements = []
        beats = {b.id: b for b in graph.beats if b.id}
        def references(nodes):
            for node in nodes:
                if node.beat_id:
                    yield node.beat_id
                yield from references(node.children)

        reserved = set(references(graph.nodes))
        sequential = iter(b for b in graph.beats if b.id not in reserved)

        def layout(parent, area, delay=0, recipe=None, beat=None, emphasis=None, exit_=None):
            emphasis = parent.emphasis or emphasis
            exit_ = parent.exit or exit_
            x, y, w, h = area
            n = len(parent.children)
            cols = {'grid': min(parent.columns, n), 'hstack': n}.get(parent.kind, 1)
            if h > w and w/cols < 600:
                cols = 1
            rows = math.ceil(n/cols)
            pad, gap = parent.padding, parent.gap
            cw = (w-2*pad-gap*(cols-1))//cols
            ch = (h-2*pad-gap*(rows-1))//rows
            if min(cw, ch) < 8:
                raise ValueError('insufficient safe space for layout')
            for i, node in enumerate(parent.children):
                box = (x+pad+i%cols*(cw+gap), y+pad+i//cols*(ch+gap), cw, ch)
                offset = delay + i*parent.stagger_ms/1000
                trigger = beats.get(node.beat_id, beat)
                if node.children:
                    layout(node, box, offset, node.enter or recipe, trigger, emphasis, exit_)
                    continue
                cue = trigger or next(sequential, None)
                motion_node = node.model_copy(update={
                    'exit': node.exit or exit_,
                    'emphasis': node.emphasis or emphasis,
                })
                frames, start, span = _motion(motion_node, duration, cue, offset, recipe)
                align = parent.align if parent.align != 'stretch' else 'center'
                children = _component(node, box, duration, start, span, align, width, height, style)
                elements.append(dict(type='group', id=node.id or f'component_{len(elements)}',
                                     x=box[0], y=box[1], width=cw, height=ch, children=children, keyframes=frames))

        layout(SceneNode(kind='vstack', children=graph.nodes), _safe_area(graph, width, height))
        identity = f'{width}x{height}:{graph.model_dump_json()}'
        digest = hashlib.sha256(identity.encode()).hexdigest()[:16]
        bg = graph.background
        background = {'transparent': 'transparent', 'procedural_grid': 'repeating-linear-gradient(90deg,#18243a 0 1px,transparent 1px 40px),repeating-linear-gradient(#18243a 0 1px,#101828 1px 40px)',
                      'paper_grain': 'radial-gradient(#d9d2c8 1px,transparent 1px) 0 0/5px 5px #faf5eb'}.get(bg.mode, bg.value)
        mg = dict(animation_id=f'scene_{digest}', version=2, width=width, height=height,
                  duration_sec=duration, layer=graph.layer, mode=graph.mode, elements=elements)
        mg_style = {'background': background}
        _font = style.get('font_family') or style.get('font_stack') or style.get('font')
        if isinstance(_font, str) and _font.strip():
            mg_style['font_family'] = _font.strip()
        mg['style'] = mg_style
        if graph.camera:
            c = graph.camera
            mg['camera'] = {'keyframes': [dict(time=0., zoom=c.zoom_from, pan_x=0, pan_y=0, easing=c.easing),
                                         dict(time=duration, zoom=c.zoom_to, pan_x=c.pan_x, pan_y=c.pan_y)]}
        valid, errors = validate_mg_json(mg, strict_endpoints=True)
        if not valid:
            raise ValueError('; '.join(errors[:4]))
        return mg

    @staticmethod
    def _timeline_field(obj: Any, key: str, default: Any = None) -> Any:
        if isinstance(obj, dict):
            return obj.get(key, default)
        return getattr(obj, key, default)

    @staticmethod
    def _normalized_framing(raw: Any) -> list[dict[str, Any]]:
        """容错归一 framing_keyframes（纯 dict；与 render/set_clip_framing 契约一致）。"""
        if isinstance(raw, tuple):
            raw = list(raw)
        if not isinstance(raw, list):
            return []
        out: list[dict[str, Any]] = []
        for item in raw:
            if not isinstance(item, dict):
                continue
            try:
                t = float(item.get("time_sec"))
            except (TypeError, ValueError):
                continue
            if not math.isfinite(t) or t < 0:
                continue

            def _num(key: str, default: float) -> float:
                try:
                    val = float(item.get(key, default))
                except (TypeError, ValueError):
                    return default
                return val if math.isfinite(val) else default

            scale = _num("scale", 1.0)
            if scale <= 0:
                scale = 1.0
            out.append({
                "time_sec": round(t, 6),
                "scale": scale,
                "translate_x": _num("translate_x", 0.0),
                "translate_y": _num("translate_y", 0.0),
                "border_radius": max(0.0, _num("border_radius", 0.0)),
                "easing": str(item.get("easing") or "linear"),
            })
        out.sort(key=lambda kf: float(kf["time_sec"]))
        return out

    def solve_tracks(
        self,
        timeline: Any,
        *,
        width: int | None = None,
        height: int | None = None,
    ) -> dict[str, Any]:
        """时间线级构图/运镜布局（M4 B4.6 公共接口，不改变 ``solve(graph)`` 行为）。

        输出每个 clip 的 framing 关键帧归一化显示框（中心 = 0.5+translate，
        宽高 = scale；无 framing 时为 identity 全幅框 0/0/1/1），以及可选
        ``recommended_avoid_boxes``/``safe_zones``，供口播自主构图、Harness
        上下文注入与回归断言复用。
        """
        tl_w = int(width or self._timeline_field(timeline, "width", 1920) or 1920)
        tl_h = int(height or self._timeline_field(timeline, "height", 1080) or 1080)
        if tl_w <= 0 or tl_h <= 0:
            raise ValueError('canvas must be positive')
        tracks_raw = self._timeline_field(timeline, "tracks", None)
        if not isinstance(tracks_raw, list):
            tracks_raw = []
        track_rows: list[dict[str, Any]] = []
        all_boxes: list[dict[str, Any]] = []
        max_end = 0.0
        clip_count = 0
        for track in tracks_raw:
            track_id = str(self._timeline_field(track, "id", "") or "")
            track_kind = str(self._timeline_field(track, "kind", "") or "")
            try:
                track_index = int(self._timeline_field(track, "index", 0) or 0)
            except (TypeError, ValueError):
                track_index = 0
            clips_raw = self._timeline_field(track, "clips", None)
            if not isinstance(clips_raw, list):
                clips_raw = []
            clip_rows: list[dict[str, Any]] = []
            for clip in clips_raw:
                clip_id = str(self._timeline_field(clip, "id", "") or "")
                asset_id = str(self._timeline_field(clip, "asset_id", "") or "")
                try:
                    start = float(self._timeline_field(clip, "start_sec", 0.0) or 0.0)
                except (TypeError, ValueError):
                    start = 0.0
                try:
                    dur = float(self._timeline_field(clip, "duration_sec", 0.0) or 0.0)
                except (TypeError, ValueError):
                    dur = 0.0
                if not math.isfinite(start) or start < 0:
                    start = 0.0
                if not math.isfinite(dur) or dur < 0:
                    dur = 0.0
                max_end = max(max_end, start + dur)
                meta = self._timeline_field(clip, "metadata", None)
                meta = dict(meta) if isinstance(meta, dict) else {}
                framing_raw = self._timeline_field(clip, "framing_keyframes", None)
                if not framing_raw:
                    framing_raw = meta.get("framing_keyframes")
                kfs = self._normalized_framing(framing_raw)
                if kfs:
                    boxes: list[dict[str, Any]] = []
                    for kf in kfs:
                        scale = float(kf["scale"])
                        tx = float(kf["translate_x"])
                        ty = float(kf["translate_y"])
                        boxes.append({
                            "clip_id": clip_id,
                            "track_id": track_id,
                            "time_sec": kf["time_sec"],
                            "scale": scale,
                            "translate_x": tx,
                            "translate_y": ty,
                            "border_radius": kf["border_radius"],
                            "easing": kf["easing"],
                            "x": round(0.5 + tx - scale / 2.0, 6),
                            "y": round(0.5 + ty - scale / 2.0, 6),
                            "w": round(scale, 6),
                            "h": round(scale, 6),
                            "identity": False,
                        })
                else:
                    boxes = [{
                        "clip_id": clip_id,
                        "track_id": track_id,
                        "time_sec": 0.0,
                        "scale": 1.0,
                        "translate_x": 0.0,
                        "translate_y": 0.0,
                        "border_radius": 0.0,
                        "easing": "linear",
                        "x": 0.0,
                        "y": 0.0,
                        "w": 1.0,
                        "h": 1.0,
                        "identity": True,
                    }]
                all_boxes.extend(boxes)
                comp = meta.get("composition_context") if isinstance(meta.get("composition_context"), dict) else {}
                avoid = (
                    meta.get("recommended_avoid_boxes")
                    or comp.get("recommended_avoid_boxes")
                    or []
                )
                safe_zones = (
                    meta.get("safe_zones")
                    or comp.get("safe_zones")
                    or {}
                )
                clip_rows.append({
                    "clip_id": clip_id,
                    "asset_id": asset_id,
                    "start_sec": round(start, 6),
                    "duration_sec": round(dur, 6),
                    "framing_keyframes": kfs,
                    "boxes": boxes,
                    "recommended_avoid_boxes": list(avoid) if isinstance(avoid, list) else [],
                    "safe_zones": dict(safe_zones) if isinstance(safe_zones, dict) else {},
                })
                clip_count += 1
            track_rows.append({
                "track_id": track_id,
                "kind": track_kind,
                "index": track_index,
                "clips": clip_rows,
            })
        try:
            duration = float(self._timeline_field(timeline, "duration_sec", 0.0) or 0.0)
        except (TypeError, ValueError):
            duration = 0.0
        if not math.isfinite(duration) or duration <= 0:
            duration = max_end
        return {
            "width": tl_w,
            "height": tl_h,
            "duration_sec": round(duration, 6),
            "track_count": len(track_rows),
            "clip_count": clip_count,
            "tracks": track_rows,
            "boxes": all_boxes,
            "framing_boxes": [b for b in all_boxes if not b.get("identity")],
        }

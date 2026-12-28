"""MG JSON Schema 验证器 — 校验和修复 LLM 生成的 MG JSON。"""

from __future__ import annotations

import copy
import math
import re
from urllib.parse import unquote
from typing import Any

REQUIRED_TOP_KEYS = {"animation_id", "elements"}
VALID_ELEMENT_TYPES = {"text", "shape", "line", "circle", "ring", "arc", "bg", "image"}
VALID_SHAPES = {"rect", "ellipse"}
VALID_POSITIONS = {"center", "left", "right", "top", "bottom"}

_COMMON_ELEMENT_FIELDS = {
    "type", "keyframes", "id", "name",
    "x", "y", "x_offset", "y_offset", "width", "height",
    "opacity", "border_radius", "border_width", "border_color",
    "box_shadow", "filter", "blur", "clip_path", "clip_inset", "mask",
    "transform_origin", "mix_blend_mode",
    "rotate", "scale", "scale_x", "scale_y", "translate_x", "translate_y",
    "background", "perspective",
}

ELEMENT_ALLOWED_FIELDS: dict[str, set[str]] = {
    "text": _COMMON_ELEMENT_FIELDS | {
        "content", "font_size", "font_color", "font_weight", "font_family",
        "font_italic", "text_align", "line_height", "letter_spacing",
        "text_shadow", "text_stroke", "text_gradient", "font_stretch",
        "stroke_width", "stroke_color",
    },
    "shape": _COMMON_ELEMENT_FIELDS | {
        "shape", "color", "background_image", "background_size",
        "background_position", "fill_opacity", "stroke_width", "stroke_color",
    },
    "line": _COMMON_ELEMENT_FIELDS | {
        "color", "stroke_width", "stroke_color", "shape",
        "background_image", "background_size", "background_position",
    },
    "circle": _COMMON_ELEMENT_FIELDS | {
        "color", "stroke_width", "stroke_color",
        "background_image", "background_size", "background_position",
    },
    "ring": _COMMON_ELEMENT_FIELDS | {
        "color", "stroke_width", "stroke_color",
        "background_image", "background_size", "background_position",
    },
    "arc": _COMMON_ELEMENT_FIELDS | {
        "color", "stroke_width", "stroke_color",
        "background_image", "background_size", "background_position",
    },
    "image": _COMMON_ELEMENT_FIELDS | {"src", "object_position"},
    "bg": {
        "type", "keyframes", "id", "name",
        "background", "color", "opacity",
        "background_image", "background_size", "background_position",
        "filter", "mix_blend_mode", "background_reason",
        "x", "y", "width", "height",
    },
}

V2_TYPES = {"group", "counter", "svg_path", "clip_wipe", "backdrop_card"}
VALID_ELEMENT_TYPES.update(V2_TYPES)
ELEMENT_ALLOWED_FIELDS.update({
    "group": _COMMON_ELEMENT_FIELDS | {"children"},
    "counter": ELEMENT_ALLOWED_FIELDS["text"] | {"from_val", "to_val", "prefix", "suffix", "decimals"},
    "svg_path": _COMMON_ELEMENT_FIELDS | {"d", "stroke_color", "stroke_width", "stroke_dasharray", "fill_color"},
    "clip_wipe": _COMMON_ELEMENT_FIELDS | {"direction", "children"},
    "backdrop_card": _COMMON_ELEMENT_FIELDS | {"backdrop_blur"},
})

ELEMENT_ALIASES: dict[str, str] = {
    "fill": "background",
    "radius": "border_radius",
    "text_color": "font_color",
    "fontSize": "font_size",
    "fontColor": "font_color",
    "fontWeight": "font_weight",
    "fontFamily": "font_family",
    "fontItalic": "font_italic",
    "textAlign": "text_align",
    "lineHeight": "line_height",
    "letterSpacing": "letter_spacing",
    "textShadow": "text_shadow",
    "textStroke": "text_stroke",
    "textGradient": "text_gradient",
    "borderRadius": "border_radius",
    "borderWidth": "border_width",
    "borderColor": "border_color",
    "boxShadow": "box_shadow",
    "transformOrigin": "transform_origin",
    "mixBlendMode": "mix_blend_mode",
    "xOffset": "x_offset",
    "yOffset": "y_offset",
}

_KEYFRAME_CAMEL_ALIASES: dict[str, str] = {
    "translateX": "translate_x",
    "translateY": "translate_y",
    "translateZ": "translate_z",
    "scaleX": "scale_x",
    "scaleY": "scale_y",
    "rotateX": "rotate_x",
    "rotateY": "rotate_y",
    "rotateZ": "rotate_z",
    "fontSize": "font_size",
    "fontWeight": "font_weight",
    "fontFamily": "font_family",
    "borderRadius": "border_radius",
    "borderWidth": "border_width",
    "borderColor": "border_color",
    "boxShadow": "box_shadow",
    "textShadow": "text_shadow",
    "letterSpacing": "letter_spacing",
    "lineHeight": "line_height",
    "transformOrigin": "transform_origin",
    "clipPath": "clip_path",
    "clipInset": "clip_inset",
    "fill": "background",
    "radius": "border_radius",
}
ANIMATABLE_PROPS = {
    "progress", "stroke_dashoffset",
    "opacity", "scale", "translate_x", "translate_y", "rotate",
    "width", "height", "font_size", "color", "background",
    "border_radius", "border_width", "border_color",
    "box_shadow", "text_shadow", "filter", "letter_spacing",
    "font_weight", "font_family", "line_height", "transform_origin",
    "easing", "translate_z", "scale_x", "scale_y", "rotate_x", "rotate_y", "rotate_z",
    "perspective", "blur", "clip_inset", "mask", "clip_path",
}
# easing 取值：命名曲线 + 可选 cubic-bezier 数组 [x1,y1,x2,y2]
VALID_EASINGS = {
    "linear", "ease", "ease-in", "ease-out", "ease-in-out",
    "back-out", "elastic-out", "bounce",
}

#: 常见"近义词"→ 规范名（**不是**放宽校验，而是把模型常用的 CSS/GSAP 写法归一化）。
#: 现场（用户 2026-11-01 实机）：模型写了 `ease-out-back`，validator 直接判非法 →
#: 整批文字动画校验失败 → 回退 `text_llm_fallback_template` → 成片里全是
#: "深色底板 + 原文引述文字"的模板卡，场景里的图形动画一个都没做出来。
EASING_ALIASES: dict[str, str] = {
    # back / overshoot
    "back": "back-out", "backout": "back-out", "easeoutback": "back-out",
    "ease-in-back": "back-out", "easeinback": "back-out",
    "ease-in-out-back": "back-out", "easeinoutback": "back-out",
    "overshoot": "back-out",
    # elastic / spring
    "elastic": "elastic-out", "elasticout": "elastic-out", "spring": "elastic-out",
    "spring-out": "elastic-out", "spring-in": "elastic-out",
    "spring-in-out": "elastic-out", "springy": "elastic-out",
    "elastic-in": "elastic-out", "elastic-in-out": "elastic-out",
    "easeoutelastic": "elastic-out",
    # bounce
    "bounceout": "bounce", "bounce-out": "bounce", "bouncein": "bounce",
    "bounce-in-out": "bounce", "bouncy": "bounce", "easeoutbounce": "bounce",
    # 语义运动曲线别名（B0.2 / B0.4）
    "snap": "ease-out", "snappy": "ease-out",
    "glide": "ease-in-out", "slow-glide": "ease-in-out", "smooth-glide": "ease-in-out",
    "gentle": "ease-in-out", "fast-out-slow-in": "ease-in-out",
    "fast-out": "ease-out", "decelerate": "ease-out", "accelerate": "ease-in",
    "hold": "linear", "constant": "linear",
    # 基础缓动的 camelCase / 下划线写法
    "easein": "ease-in", "easeout": "ease-out", "easeinout": "ease-in-out",
    "smooth": "ease-in-out", "smoothstep": "ease-in-out", "sine": "ease-in-out",
    "cubic": "ease", "quad": "ease", "default": "ease", "none": "linear",
    "normal": "ease", "auto": "ease",
}
for _fam in ("cubic", "quart", "quint", "quad", "sine", "expo", "circ"):
    EASING_ALIASES.setdefault(f"{_fam}-in", "ease-in")
    EASING_ALIASES.setdefault(f"{_fam}in", "ease-in")
    EASING_ALIASES.setdefault(f"{_fam}-out", "ease-out")
    EASING_ALIASES.setdefault(f"{_fam}out", "ease-out")
    EASING_ALIASES.setdefault(f"{_fam}-in-out", "ease-in-out")
    EASING_ALIASES.setdefault(f"{_fam}inout", "ease-in-out")


def normalize_easing(value: Any) -> Any:
    """把常见的非法写法归一到 `VALID_EASINGS`（其它原样返回）。"""
    if not isinstance(value, str):
        return value
    raw = value.strip()
    if not raw:
        return raw
    low = raw.lower().replace(" ", "").replace("_", "-")
    if low in VALID_EASINGS:
        return low
    if low.startswith("cubic-bezier("):
        return low
    # 常见「基础缓动 + 曲线族」写法：ease-out-cubic / cubic-out / easeInOutQuad / ease-in-sine。
    families = ("cubic", "quart", "quint", "quad", "sine", "expo", "circ",
                "back", "elastic", "bounce")
    stripped = low
    for fam in families:
        if stripped.endswith(fam):
            stripped = stripped[: -len(fam)].rstrip("-")
            break
        if stripped.startswith(fam + "-"):
            stripped = "ease-" + stripped[len(fam) + 1:]
            break
    for cand in (low, low.replace("-", ""), stripped, stripped.replace("-", "")):
        if cand in VALID_EASINGS:
            return cand
        mapped = EASING_ALIASES.get(cand)
        if mapped:
            return mapped
    return raw


def _is_num(val: Any) -> bool:
    return isinstance(val, (int, float)) and not isinstance(val, bool) and abs(val) <= 1e100 and math.isfinite(val)


def is_v2(mg):
    elements = mg.get('elements')
    return mg.get('version') == 2 or 'camera' in mg or (
        isinstance(elements, list) and any(isinstance(e, dict) and e.get('type') in tuple(V2_TYPES) for e in elements)
    )


_UNSAFE = re.compile(r'[<>";{}\\@&\x00-\x1f]|/\*|(?:url|image-set|image|expression)\s*\(', re.I)


def _safe_style(v):
    return _is_num(v) or isinstance(v, bool) or (isinstance(v, str) and not _UNSAFE.search(v))


def _validate_camera(camera, dur):
    if not isinstance(camera, dict) or not camera or set(camera) - {'zoom_from', 'zoom_to', 'pan_x', 'pan_y', 'easing', 'keyframes'}:
        return ['invalid camera']
    frames = camera.get('keyframes')
    if 'keyframes' in camera:
        if not isinstance(frames, list) or not 2 <= len(frames) <= 4096 or not all(isinstance(k, dict) for k in frames):
            return ['invalid camera.keyframes']
        times = [f.get('time') for f in frames]
        if (not all(map(_is_num, times)) or times[0] != 0 or times[-1] != dur
                or any(a >= b for a, b in zip(times, times[1:]))):
            return ['invalid camera endpoints or order']
        if any(set(f) - {'time', 'zoom', 'pan_x', 'pan_y', 'easing'} for f in frames):
            return ['unknown camera property']
    for frame in [camera, *(frames or [])]:
        for key, value in frame.items():
            if key == 'easing':
                if _validate_easing(value, 'camera'):
                    return ['invalid camera easing']
            elif key != 'keyframes' and (not _is_num(value) or (key.startswith('zoom') and not 0 < value <= 16)):
                return ['invalid camera transform']
    return []


_PATH_TOKEN = re.compile(r'[a-zA-Z]|[-+]?(?:\d+\.?\d*|\.\d+)(?:[eE][+-]?\d+)?')
_ARITY = {'M': 2, 'L': 2, 'T': 2, 'H': 1, 'V': 1, 'C': 6, 'S': 4, 'Q': 4, 'A': 7, 'Z': 0}


def _valid_path(data):
    """Consume the entire path, including implicit repeats and arc flags."""
    if not isinstance(data, str) or len(data) > 65536 or not data.lstrip().startswith(('M', 'm')):
        return False
    command = None
    count = end = 0
    for match in _PATH_TOKEN.finditer(data):
        gap = data[end:match.start()].strip()
        token = match.group()
        if gap and (gap != ',' or not count or token.isalpha()):
            return False
        end = match.end()
        if token.isalpha():
            if command and command != 'Z' and (not count or count % _ARITY[command]):
                return False
            command = token.upper()
            if command not in _ARITY:
                return False
            count = 0
        else:
            if command in (None, 'Z') or not _is_num(float(token)):
                return False
            if command == 'A' and count % 7 in (3, 4) and token not in ('0', '1'):
                return False
            count += 1
    return not data[end:].strip() and (command == 'Z' or bool(count and not count % _ARITY[command]))


def _valid_image(src):
    if src.startswith('data:'):
        return bool(re.fullmatch(r'data:image/(png|jpeg|webp|gif);base64,[a-zA-Z0-9+/=]+', src))
    path = unquote(src).replace('\\', '/').strip()
    return (bool(path) and ':' not in path and not path.startswith('/') and '..' not in path.split('/')
            and not re.search(r'[\x00-\x1f{}]', path))


def _v2_errors(elem, prefix):
    kind = elem['type']
    for k, v in elem.items():
        if k in ('children', 'keyframes', 'type', 'id', 'name'):
            continue
        if k in ('prefix', 'suffix', 'content', 'src'):
            if not isinstance(v, str):
                yield f'{prefix}: invalid {k}'
            elif k == 'src' and not _valid_image(v):
                yield f'{prefix}: unsafe image source'
        elif k in ('x', 'y') and isinstance(v, str) and v in VALID_POSITIONS:
            continue
        elif k in ('x', 'y', 'x_offset', 'y_offset', 'width', 'height', 'stroke_width', 'backdrop_blur', 'stroke_dasharray'):
            if not _is_num(v) or (k in ('width', 'height', 'stroke_dasharray') and v <= 0):
                yield f'{prefix}: invalid {k}'
        elif not _safe_style(v):
            yield f'{prefix}: unsafe {k}'
    if kind == 'svg_path':
        if not _valid_path(elem.get('d')):
            yield f'{prefix}: invalid SVG path data'
    if kind == 'counter':
        digits = elem.get('decimals', 0)
        if type(digits) is not int or not 0 <= digits <= 10 or not all(_is_num(elem.get(k)) for k in ('from_val', 'to_val')):
            yield f'{prefix}: invalid counter range or decimals'
    if kind == 'clip_wipe' and elem.get('direction', 'left_to_right') not in ('left_to_right', 'right_to_left', 'top_to_bottom', 'bottom_to_top'):
        yield f'{prefix}: invalid wipe direction'
    for frame in elem.get('keyframes', []):
        if not isinstance(frame, dict):
            continue
        if 'easing' in frame and _validate_easing(frame['easing'], prefix):
            yield f'{prefix}: invalid easing'
        if 'properties' in frame and set(frame) - {'properties', 'time', 'easing'}:
            yield f'{prefix}: mixed keyframe properties'
        props = frame.get('properties', frame)
        if not isinstance(props, dict):
            continue
        for k, v in props.items():
            if k == 'easing':
                continue
            if k == 'clip_inset':
                if not isinstance(v, list) or len(v) != 4 or not all(_is_num(x) or isinstance(x, str) and re.fullmatch(r'\d+(?:\.\d+)?%', x) for x in v):
                    yield f'{prefix}: invalid clip_inset'
            elif k in ('opacity', 'scale', 'scale_x', 'scale_y', 'rotate', 'translate_x', 'translate_y'):
                if not _is_num(v):
                    yield f'{prefix}: non-numeric {k}'
            elif k == 'progress':
                if kind not in ('clip_wipe', 'counter', 'svg_path') or not _is_num(v) or not 0 <= v <= 1:
                    yield f'{prefix}: invalid progress'
            elif k == 'stroke_dashoffset':
                if kind != 'svg_path' or not _is_num(v):
                    yield f'{prefix}: invalid stroke_dashoffset'
            elif not _safe_style(v):
                yield f'{prefix}: unsafe keyframe {k}'


def validate_mg_json(
    mg_def: dict[str, Any], *, strict_endpoints: bool = True,
) -> tuple[bool, list[str]]:
    """验证 MG JSON 定义是否符合规范。"""
    errors: list[str] = []

    if not isinstance(mg_def, dict):
        return False, ["mg_def is not a dict"]

    for key in REQUIRED_TOP_KEYS:
        if key not in mg_def:
            errors.append(f"Missing required top-level key: {key}")

    anim_id = mg_def.get("animation_id", "")
    if not anim_id or not isinstance(anim_id, str):
        errors.append("animation_id must be a non-empty string")

    dur = mg_def.get("duration_sec", 0)
    if not _is_num(dur) or dur <= 0:
        errors.append("duration_sec must be a positive number")

    for dim in ("width", "height"):
        v = mg_def.get(dim, 0)
        if not _is_num(v) or v <= 0:
            errors.append(f"{dim} must be a positive number")

    v2 = is_v2(mg_def)
    if 'camera' in mg_def:
        errors.extend(_validate_camera(mg_def['camera'], dur))
    if v2:
        style = mg_def.get('style', {})
        if not isinstance(style, dict) or not all(map(_safe_style, style.values())):
            errors.append('invalid v2 style')
    elements = mg_def.get("elements", [])
    if not isinstance(elements, list) or len(elements) == 0:
        errors.append("elements must be a non-empty list")
    else:
        for i, elem in enumerate(elements):
            elem_errors = _validate_element(
                elem, i, mg_def.get("duration_sec", 3.0),
                strict_endpoints=strict_endpoints, v2=v2,
            )
            errors.extend(elem_errors)

    return len(errors) == 0, errors


def _validate_element(
    elem: dict, index: int, total_dur: float, *, strict_endpoints: bool = True,
    v2: bool = False, depth: int = 0,
) -> list[str]:
    errors: list[str] = []
    prefix = f"elements[{index}]"
    if not isinstance(elem, dict):
        return [f"{prefix}: element must be a dict"]

    elem_type = elem.get("type", "")
    if depth > 12:
        return [f'{prefix}: nesting exceeds limit']
    if not isinstance(elem_type, str) or elem_type not in VALID_ELEMENT_TYPES:
        errors.append(f"{prefix}: type must be one of {VALID_ELEMENT_TYPES}, got '{elem_type}'")
    else:
        if not v2 and isinstance(elem.get('keyframes'), list):
            for frame in elem['keyframes']:
                if isinstance(frame, dict):
                    props = frame.get('properties', frame)
                    if isinstance(props, dict) and {'progress', 'stroke_dashoffset'} & props.keys():
                        errors.append(f'{prefix}: progress and stroke_dashoffset require a v2 primitive')
        if v2:
            if not isinstance(elem.get('keyframes'), list) or len(elem['keyframes']) > 4096:
                return [f'{prefix}: invalid keyframes']
            errors.extend(_v2_errors(elem, prefix))
        if elem_type == 'group' or (elem_type == 'clip_wipe' and 'children' in elem):
            children = elem.get('children')
            if not isinstance(children, list) or not 1 <= len(children) <= 512:
                errors.append(f'{prefix}: invalid children')
            else:
                for i, child in enumerate(children):
                    nested = _validate_element(child, i, total_dur, strict_endpoints=strict_endpoints, v2=True, depth=depth+1)
                    errors.extend(f'{prefix}.children.{message}' for message in nested)
        allowed_fields = ELEMENT_ALLOWED_FIELDS.get(elem_type)
        if allowed_fields is not None:
            for field_name in elem:
                if field_name not in allowed_fields:
                    if elem_type == "text" and field_name == "color":
                        errors.append(
                            f"{prefix}: text element uses 'color', must use 'font_color'"
                        )
                    elif field_name in ELEMENT_ALIASES:
                        errors.append(
                            f"{prefix}: alias property '{field_name}' should be '{ELEMENT_ALIASES[field_name]}'"
                        )
                    else:
                        errors.append(f"{prefix}: unknown element property '{field_name}'")

    if elem_type == "text" and "content" not in elem:
        errors.append(f"{prefix}: text element missing 'content'")

    if elem_type == "shape":
        if "shape" not in elem:
            errors.append(f"{prefix}: shape element missing 'shape' field")
        elif elem.get("shape") not in tuple(VALID_SHAPES):
            errors.append(f"{prefix}: shape must be one of {VALID_SHAPES}")

    if elem_type == "image":
        # image 元素必须提供非空 src；x/y/width/height 必须为数值
        src = elem.get("src")
        if not isinstance(src, str) or not src.strip():
            errors.append(f"{prefix}: image element missing non-empty 'src'")
        for field in ("x", "y"):
            v = elem.get(field)
            if not _is_num(v):
                errors.append(f"{prefix}: image element '{field}' must be a number, got {v!r}")
        for field in ("width", "height"):
            v = elem.get(field)
            if not _is_num(v) or v <= 0:
                errors.append(f"{prefix}: image element '{field}' must be a positive number, got {v!r}")

    kfs = elem.get("keyframes", [])
    if not isinstance(kfs, list) or len(kfs) < 2:
        errors.append(f"{prefix}: must have at least 2 keyframes")
    else:
        for j, kf in enumerate(kfs):
            errors.extend(_validate_keyframe(kf, j, total_dur, prefix))
        if _is_num(total_dur) and total_dur > 0:
            times = [
                float(kf["time"])
                for kf in kfs
                if isinstance(kf, dict) and _is_num(kf.get("time"))
            ]
            if len(times) == len(kfs) and len(times) >= 2:
                if abs(times[0]) > 1e-6:
                    errors.append(f"{prefix}: first keyframe time must be 0, got {times[0]}")
                if strict_endpoints and abs(times[-1] - float(total_dur)) > 1e-6:
                    errors.append(
                        f"{prefix}: last keyframe time must equal duration_sec ({total_dur}), got {times[-1]}"
                    )
                for j in range(len(times) - 1):
                    if times[j] >= times[j + 1]:
                        errors.append(
                            f"{prefix}: keyframe times must be strictly increasing ({times[j]} >= {times[j + 1]})"
                        )
                        break

    for pos in ("x", "y"):
        val = elem.get(pos)
        if val is None:
            continue
        if isinstance(val, str) and val not in VALID_POSITIONS:
            try:
                float(val)
            except (ValueError, TypeError):
                errors.append(f"{prefix}: {pos} must be center/left/right/top/bottom or a number")

    return errors


def _validate_keyframe(kf: dict, index: int, total_dur: float, parent_prefix: str) -> list[str]:
    errors: list[str] = []
    pfx = f"{parent_prefix}.keyframes[{index}]"
    if not isinstance(kf, dict):
        return [f"{pfx}: keyframe must be a dict"]

    t = kf.get("time", -1)
    dur_ok = _is_num(total_dur) and total_dur > 0
    if not _is_num(t) or t < 0 or (dur_ok and t > total_dur):
        errors.append(f"{pfx}: time must be between 0 and {total_dur}")

    props = kf.get("properties", kf)
    if not isinstance(props, dict):
        errors.append(f"{pfx}: must have properties dict")
        return errors

    anim_props = {k: v for k, v in props.items() if k != "time"}
    if not anim_props:
        errors.append(f"{pfx}: no animatable properties found")
    else:
        for prop_name, prop_val in anim_props.items():
            if prop_name not in ANIMATABLE_PROPS:
                errors.append(f"{pfx}: unknown property '{prop_name}'")
            elif prop_name == "easing":
                errors.extend(_validate_easing(prop_val, pfx))

    return errors


def _validate_easing(value: Any, pfx: str) -> list[str]:
    """校验 easing 取值：命名曲线、已知别名或 cubic-bezier 数组。

    别名（`ease-out-back` / `spring` / `easeOut` …）**不算错**：`repair_mg_json`
    会把它们归一成规范名。旧实现把别名当非法 → 一次命名不合规就让整批动画
    回退成文字模板（用户 2026-11-01 看到的"深色底板 + 原文引述"就是这个）。
    """
    if isinstance(value, str):
        stripped = value.strip()
        if normalize_easing(stripped) in VALID_EASINGS:
            return []
        # 允许带 cubic-bezier(...) 包装的数值曲线透传
        if stripped.lower().startswith("cubic-bezier(") and stripped.endswith(")"):
            inner = stripped[len("cubic-bezier("):-1]
            parts = [p.strip() for p in inner.split(",")]
            if len(parts) == 4:
                try:
                    if all(_is_num(float(p)) for p in parts):
                        return []
                except ValueError:
                    pass
        return [f"{pfx}: invalid easing '{value}', must be one of "
                f"{sorted(VALID_EASINGS)} or a cubic-bezier(x1,y1,x2,y2) array"]
    if (
        isinstance(value, (list, tuple))
        and len(value) == 4
        and all(_is_num(n) for n in value)
    ):
        return []
    return [f"{pfx}: invalid easing {value!r}, must be a named curve or "
            "[x1, y1, x2, y2] array"]


def repair_mg_json(mg_def: dict[str, Any]) -> tuple[dict[str, Any], list[str]]:
    """尝试修复常见的 MG JSON 错误。"""
    fixes: list[str] = []
    repaired = copy.deepcopy(mg_def) if isinstance(mg_def, dict) else {}

    if "animation_id" not in repaired or not repaired["animation_id"]:
        import uuid
        repaired["animation_id"] = f"mg_generated_{uuid.uuid4().hex[:8]}"
        fixes.append("Added missing animation_id")

    raw_elements = repaired.get("elements")
    if isinstance(raw_elements, list):
        dict_elements = [e for e in raw_elements if isinstance(e, dict)]
        if len(dict_elements) != len(raw_elements):
            fixes.append(f"Removed {len(raw_elements) - len(dict_elements)} non-dict element(s)")
            repaired["elements"] = dict_elements

    # duration_sec 与关键帧时间必须对齐（E2E 2026-10-29 实测真现场）：
    # 模型按 5–6 秒设计关键帧却漏写 duration_sec → 缺失时按关键帧最大时间推断（>=1.0s）；
    # 已给 duration 但关键帧越界时夹进 [0, _dur]。
    _kf_times = [
        float(kf.get("time"))
        for elem in (repaired.get("elements") or [])
        for kf in (elem.get("keyframes") or [])
        if isinstance(kf, dict) and _is_num(kf.get("time")) and kf.get("time") >= 0
    ]
    _dur_raw = repaired.get("duration_sec")
    if not _is_num(_dur_raw) or _dur_raw <= 0:
        inferred = round(max(_kf_times), 2) if _kf_times else 3.0
        _dur = max(1.0, inferred)
        repaired["duration_sec"] = _dur
        fixes.append(f"Inferred duration_sec={_dur} from keyframes")
    else:
        _dur = float(_dur_raw)

    for dim, default in (("width", 1920), ("height", 1080)):
        if dim not in repaired or not _is_num(repaired.get(dim)) or repaired.get(dim, 0) <= 0:
            repaired[dim] = default
            fixes.append(f"Set default {dim}={default}")

    if "elements" not in repaired or not isinstance(repaired["elements"], list) or not repaired["elements"]:
        fixes.append("No elements - cannot repair")
        return repaired, fixes

    # Phase A: 元素级规范化（先于 params 扫描和 keyframe 修复）
    for i, elem in enumerate(repaired["elements"]):
        if isinstance(elem.get("props"), dict):
            raw_el_props = elem.pop("props")
            for pk, pv in raw_el_props.items():
                elem.setdefault(pk, pv)
            fixes.append(f"elements[{i}]: flattened element props")

        raw_type = elem.get("type")
        if isinstance(raw_type, str):
            norm_type = raw_type.strip().lower()
            if norm_type in VALID_ELEMENT_TYPES and norm_type != raw_type:
                elem["type"] = norm_type
                fixes.append(f"elements[{i}]: normalized type {raw_type!r} -> {norm_type!r}")
        elem_type = str(elem.get("type") or "")

        if elem_type == "shape":
            if not str(elem.get("shape") or "").strip():
                elem["shape"] = "rect"
                fixes.append(f"elements[{i}]: missing shape -> rect")
            elif elem.get("shape") not in tuple(VALID_SHAPES):
                elem["shape"] = "rect"
                fixes.append(f"elements[{i}]: invalid shape -> rect")

        # CamelCase / 常见别名归一
        for alias_k, canon_k in ELEMENT_ALIASES.items():
            if alias_k not in elem:
                continue
            target_k = canon_k
            if elem_type == "text" and alias_k == "fill":
                target_k = "font_color" if "font_color" not in elem else "background"
            if elem_type == "bg" and alias_k == "fill":
                target_k = "background"
            val = elem.pop(alias_k)
            if target_k not in elem:
                elem[target_k] = val
            fixes.append(f"elements[{i}]: normalized {alias_k} -> {target_k}")

        if elem_type == "text":
            if "color" in elem:
                cval = elem.pop("color")
                if "font_color" not in elem:
                    elem["font_color"] = cval
                fixes.append(f"elements[{i}]: normalized text.color -> font_color")
            if "text" in elem and "content" not in elem:
                elem["content"] = elem.pop("text")
                fixes.append(f"elements[{i}]: normalized text.text -> content")

        allowed_fields = ELEMENT_ALLOWED_FIELDS.get(elem_type)
        if allowed_fields is not None:
            unknown_el = [k for k in list(elem.keys()) if k not in allowed_fields]
            if unknown_el:
                for k in unknown_el:
                    elem.pop(k, None)
                fixes.append(f"elements[{i}]: removed unknown element props {unknown_el}")

    # Phase B: 顶层 style & params 兜底（不计入 fixes）
    if "style" not in repaired:
        repaired["style"] = {"background": "transparent", "font_family": "sans-serif"}

    if "params" not in repaired:
        params = {}
        for elem in repaired.get("elements", []):
            for field in ("content", "font_color", "color"):
                val = elem.get(field, "")
                if not isinstance(val, str):
                    continue
                if "{text}" in val:
                    params.setdefault("text", {"type": "string", "default": ""})
                if "{value}" in val:
                    params.setdefault("value", {"type": "string", "default": ""})
                if "{accent}" in val:
                    params.setdefault("accent", {"type": "string", "default": "#4f8cff"})
        if params:
            repaired["params"] = params

    # Phase C: 逐元素关键帧修复（含 group/clip_wipe 嵌套 children；严格先展平 properties / 属性归一，再修时间序列与首尾端点）
    def _collect_repair_targets(nodes: Any, prefix: str = "") -> list[tuple[str, dict[str, Any]]]:
        items: list[tuple[str, dict[str, Any]]] = []
        if not isinstance(nodes, list):
            return items
        for idx_n, node in enumerate(nodes):
            if not isinstance(node, dict):
                continue
            label = f"{prefix}elements[{idx_n}]" if not prefix else f"{prefix}.children[{idx_n}]"
            items.append((label, node))
            if isinstance(node.get("children"), list):
                items.extend(_collect_repair_targets(node["children"], label))
        return items

    for elem_label, elem in _collect_repair_targets(repaired.get("elements", [])):
        raw_kfs = elem.get("keyframes")
        kfs = [kf for kf in raw_kfs if isinstance(kf, dict)] if isinstance(raw_kfs, list) else []
        if not kfs:
            elem["keyframes"] = [
                {"time": 0, "opacity": 0},
                {"time": _dur, "opacity": 1},
            ]
            fixes.append(f"{elem_label}: added default keyframes")
            continue

        # C1: 逐帧属性展平与归一
        for kf in kfs:
            # 1. 先展平嵌套 properties 并删除 "properties" 键
            raw_kf_props = kf.pop("properties", None)
            if isinstance(raw_kf_props, dict):
                for pk, pv in raw_kf_props.items():
                    if pk not in kf:
                        kf[pk] = pv
                fixes.append(f"{elem_label}: flattened keyframe properties")

            # 2. 数值 x/y -> translate_x/translate_y
            for _old, _new in (("x", "translate_x"), ("y", "translate_y")):
                _v = kf.get(_old)
                if _is_num(_v) and _new not in kf:
                    kf[_new] = _v
                    kf.pop(_old, None)
                    fixes.append(f"{elem_label}: converted keyframe {_old}->{_new}")

            # 3. x_offset/y_offset -> translate_x/translate_y
            converted_offsets: list[str] = []
            for _off in ("x_offset", "y_offset"):
                if _off in kf:
                    target = "translate_x" if _off == "x_offset" else "translate_y"
                    try:
                        base = float(kf.get(target, 0) or 0)
                        delta = float(kf.get(_off) or 0)
                        kf[target] = base + delta
                        converted_offsets.append(f"{_off}->{target}")
                    except (TypeError, ValueError):
                        pass
                    kf.pop(_off, None)
            if converted_offsets:
                fixes.append(f"{elem_label}: converted keyframe offsets {converted_offsets}")

            # 4. camelCase / 常见别名归一
            for alias_k, canon_k in _KEYFRAME_CAMEL_ALIASES.items():
                if alias_k in kf:
                    val = kf.pop(alias_k)
                    if canon_k not in kf:
                        kf[canon_k] = val
                    fixes.append(f"{elem_label}: normalized keyframe {alias_k} -> {canon_k}")

            # 5. easing 归一化
            if "easing" in kf:
                fixed_easing = normalize_easing(kf.get("easing"))
                if fixed_easing != kf.get("easing"):
                    fixes.append(
                        f"{elem_label}: easing {kf.get('easing')!r} -> {fixed_easing!r}"
                    )
                    kf["easing"] = fixed_easing

            # 6. 清理未知动画属性（保留非数值 x/y/content 以便 validator 报错）
            unknown = [k for k in list(kf.keys()) if k != "time" and k not in ANIMATABLE_PROPS]
            if unknown:
                removed: list[str] = []
                for k in unknown:
                    if k in ("x", "y", "content"):
                        continue
                    kf.pop(k, None)
                    removed.append(k)
                if removed:
                    fixes.append(f"{elem_label}: removed unknown keyframe props {removed}")

            # 7. 若关键帧无任何动画属性，补默认 opacity: 1
            if not any(k != "time" for k in kf):
                kf["opacity"] = 1
                fixes.append(f"{elem_label}: added fallback opacity=1 to empty keyframe")

        # C2: 时间戳夹取、排序、去重与 [0, _dur] 端点补齐
        _clamped_pos = 0
        _clamped_neg = 0
        _fixed_missing_time = 0
        for idx, kf in enumerate(kfs):
            t = kf.get("time")
            if not _is_num(t):
                kf["time"] = round(_dur * idx / max(1, len(kfs) - 1), 3)
                _fixed_missing_time += 1
            elif t < 0:
                kf["time"] = 0.0
                _clamped_neg += 1
            elif t > _dur:
                kf["time"] = _dur
                _clamped_pos += 1
        if _fixed_missing_time:
            fixes.append(f"{elem_label}: synthesized {_fixed_missing_time} missing keyframe time(s)")
        if _clamped_neg:
            fixes.append(f"{elem_label}: clamped {_clamped_neg} negative keyframe time(s) to 0")
        if _clamped_pos:
            fixes.append(f"{elem_label}: clamped {_clamped_pos} keyframe time(s) to duration_sec={_dur}")

        times = [float(kf["time"]) for kf in kfs]
        if times != sorted(times):
            kfs.sort(key=lambda item: float(item["time"]))
            fixes.append(f"{elem_label}: sorted out-of-order keyframes")

        deduped: list[dict[str, Any]] = []
        collapsed = 0
        for kf in kfs:
            if deduped and float(kf["time"]) <= float(deduped[-1]["time"]) + 1e-9:
                for pk, pv in kf.items():
                    if pk != "time":
                        deduped[-1][pk] = pv
                collapsed += 1
            else:
                deduped.append(kf)
        if collapsed:
            kfs = deduped
            fixes.append(f"{elem_label}: merged {collapsed} duplicate-timestamp keyframe(s)")

        if float(kfs[0]["time"]) > 1e-6:
            kfs.insert(0, {"time": 0, "opacity": 0})
            fixes.append(f"{elem_label}: added time=0 keyframe")

        if float(kfs[-1]["time"]) < _dur - 1e-6:
            end_props = {k: v for k, v in kfs[-1].items() if k not in ("time", "easing")}
            if not end_props:
                end_props = {"opacity": 1}
            kfs.append({"time": _dur, **end_props})
            fixes.append(f"{elem_label}: added time={_dur} end keyframe")

        # C3: counter 未声明显式 progress 时，自动补齐「前半段 ease-out 滚到位 + 后半段稳态停留」关键帧，
        # 避免数字一直线性滚到 96% 还没显示目标值（同时保证前后端渲染器 1:1 一致）。
        if elem.get("type") == "counter" and _dur > 0.2 and not any("progress" in kf for kf in kfs):
            start_t = 0.0
            for idx_kf, kf in enumerate(kfs[:-1]):
                op = kf.get("opacity")
                if _is_num(op) and float(op) <= 0.01:
                    next_op = kfs[idx_kf + 1].get("opacity")
                    if not _is_num(next_op) or float(next_op) > 0.01:
                        start_t = float(kf["time"])
                        break
            active_span = max(0.2, _dur - start_t)
            settle_t = round(min(_dur * 0.68, start_t + min(2.2, max(0.45, active_span * 0.5))), 3)
            if settle_t > start_t + 0.05 and settle_t < _dur - 0.05:
                def _ease_prog(t_val: float) -> float:
                    if t_val <= start_t + 1e-6:
                        return 0.0
                    if t_val >= settle_t - 1e-6:
                        return 1.0
                    u = (t_val - start_t) / max(1e-6, settle_t - start_t)
                    return round(1.0 - (1.0 - u) ** 3, 4)

                has_settle = any(abs(float(kf["time"]) - settle_t) <= 0.12 for kf in kfs)
                for kf in kfs:
                    kf["progress"] = _ease_prog(float(kf["time"]))
                if not has_settle:
                    prev_kf = max(
                        (kf for kf in kfs if float(kf["time"]) < settle_t),
                        key=lambda item: float(item["time"]),
                        default=kfs[0],
                    )
                    hold_props = {
                        k: v for k, v in prev_kf.items()
                        if k not in ("time", "easing", "progress")
                    }
                    if not hold_props:
                        hold_props = {"opacity": 1}
                    if _is_num(hold_props.get("opacity")) and float(hold_props["opacity"]) <= 0.01:
                        hold_props["opacity"] = 1
                    kfs.append({"time": settle_t, **hold_props, "progress": 1.0, "easing": "ease-out"})
                    kfs.sort(key=lambda item: float(item["time"]))
                fixes.append(f"{elem_label}: added counter settle progress keyframes (settle={settle_t}s)")

        elem["keyframes"] = kfs

    return repaired, fixes

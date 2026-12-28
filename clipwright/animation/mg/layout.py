"""Deterministic MG layout normalization.

The model is good at intent, but bad at absolute coordinates.  This module
does not invent a new animation: it only clamps text boxes into a safe area,
unifies text groups and lays out simple horizontal flows (nodes + arrows).
"""
from __future__ import annotations

import copy
import re
from typing import Any

_SAFE_RATIO = 0.025
_ARROW_CHARS = set("→←↑↓➜➝➞")
_PARAM_RE = re.compile(r"\{([a-zA-Z_][a-zA-Z0-9_]*)\}")


def _num(value: Any, default: float = 0.0) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _resolved_text(elem: dict[str, Any], params: dict[str, Any]) -> str:
    text = str(elem.get("content") or elem.get("text") or "")
    def repl(match: re.Match[str]) -> str:
        spec = params.get(match.group(1))
        return str(spec.get("default", "")) if isinstance(spec, dict) else ""
    return _PARAM_RE.sub(repl, text) or text


def estimate_text_width(text: str, font_size: float, letter_spacing: float = 0.0) -> float:
    """Conservative text width estimate for CJK + latin + emoji."""
    size = max(1.0, float(font_size))
    width = 0.0
    for ch in str(text):
        code = ord(ch)
        if code > 0x2E80:  # CJK / emoji / symbol
            width += size
        elif ch == " ":
            width += size * 0.30
        else:
            width += size * 0.60
    return width + max(0.0, float(letter_spacing)) * max(0, len(text) - 1)


def _text_box(elem: dict[str, Any], params: dict[str, Any], width: float, height: float) -> dict[str, float]:
    fs = _num(elem.get("font_size"), 48.0)
    spacing = _num(elem.get("letter_spacing"), 0.0)
    text = _resolved_text(elem, params)
    w = _num(elem.get("width"), 0.0) or estimate_text_width(text, fs, spacing)
    h = _num(elem.get("height"), 0.0) or fs * 1.2
    x = elem.get("x", "center")
    y = elem.get("y", "center")
    if isinstance(x, (int, float)):
        left = _num(x)
    elif x == "left":
        left = width * _SAFE_RATIO
    elif x == "right":
        left = width - width * _SAFE_RATIO - w
    else:
        left = (width - w) / 2
    if isinstance(y, (int, float)):
        top = _num(y)
    elif y == "top":
        top = height * _SAFE_RATIO
    elif y == "bottom":
        top = height - height * _SAFE_RATIO - h
    else:
        top = (height - h) / 2
    return {"left": left, "top": top, "w": w, "h": h}


def _set_xy(elem: dict[str, Any], left: float, top: float, width: float, height: float, box_w: float) -> None:
    # Keep center/edge anchors untouched; numeric boxes are top-left.
    if isinstance(elem.get("x"), (int, float)):
        elem["x"] = round(max(width * _SAFE_RATIO, min(left, width - width * _SAFE_RATIO - box_w)), 2)
    if isinstance(elem.get("y"), (int, float)):
        elem["y"] = round(max(height * _SAFE_RATIO, min(top, height - height * _SAFE_RATIO - _num(elem.get("font_size"), 48) * 1.2)), 2)


def _clamp_text(elem: dict[str, Any], params: dict[str, Any], width: float, height: float) -> None:
    fs = _num(elem.get("font_size"), 48.0)
    box = _text_box(elem, params, width, height)
    margin_x, margin_y = width * _SAFE_RATIO, height * _SAFE_RATIO
    max_w = width - 2 * margin_x
    if box["w"] > max_w:
        elem["font_size"] = round(max(12.0, fs * max_w / box["w"]), 2)
        box = _text_box(elem, params, width, height)
    if isinstance(elem.get("x"), (int, float)):
        elem["x"] = round(max(margin_x, min(_num(elem.get("x")), width - margin_x - box["w"])), 2)
    if isinstance(elem.get("y"), (int, float)):
        elem["y"] = round(max(margin_y, min(_num(elem.get("y")), height - margin_y - box["h"])), 2)


def _is_arrow(elem: dict[str, Any], params: dict[str, Any]) -> bool:
    text = _resolved_text(elem, params).strip()
    return bool(text) and all(ch in _ARROW_CHARS for ch in text)


def _shape_top_left(shape: dict[str, Any], width: float, height: float) -> tuple[float, float, float, float]:
    cw = _num(shape.get("width"), 0.0)
    ch = _num(shape.get("height"), 0.0)
    x = shape.get("x", 0.0)
    y = shape.get("y", 0.0)
    if isinstance(x, (int, float)) and not isinstance(x, bool):
        left = float(x)
    elif x == "left":
        left = width * _SAFE_RATIO
    elif x == "right":
        left = width - width * _SAFE_RATIO - cw
    elif x == "center":
        left = (width - cw) / 2
    else:
        left = _num(x, 0.0)
    if isinstance(y, (int, float)) and not isinstance(y, bool):
        top = float(y)
    elif y == "top":
        top = height * _SAFE_RATIO
    elif y == "bottom":
        top = height - height * _SAFE_RATIO - ch
    elif y == "center":
        top = (height - ch) / 2
    else:
        top = _num(y, 0.0)
    return left, top, cw, ch


def _center_text_in_cards(elements: list[dict[str, Any]], params: dict[str, Any], width: float, height: float) -> None:
    cards: list[tuple[int, float, float, float, float]] = []
    for idx, e in enumerate(elements):
        if e.get("type") != "shape":
            continue
        left, top, cw, ch = _shape_top_left(e, width, height)
        if cw < 120 or ch < 80:
            continue
        # Skip full-canvas/background-sized shapes so backdrop layers never hijack foreground text.
        if cw >= width * 0.85 and ch >= height * 0.85:
            continue
        cards.append((idx, left, top, cw, ch))

    if not cards:
        return

    card_matches: dict[int, list[tuple[dict[str, Any], dict[str, float]]]] = {c[0]: [] for c in cards}
    card_bounds: dict[int, tuple[float, float, float, float]] = {
        c[0]: (c[1], c[2], c[3], c[4]) for c in cards
    }
    for e in elements:
        if e.get("type") != "text" or not isinstance(e.get("x"), (int, float)) or not isinstance(e.get("y"), (int, float)):
            continue
        box = _text_box(e, params, width, height)
        cx, cy = box["left"] + box["w"] / 2, box["top"] + box["h"] / 2
        candidates = []
        for card_idx, left, top, cw, ch in cards:
            if top <= cy <= top + ch and left - 120 <= cx <= left + cw + 120:
                candidates.append((abs(cx - (left + cw / 2)), card_idx))
        if candidates:
            _, best_card = min(candidates)
            card_matches[best_card].append((e, box))

    for card_idx, matched in card_matches.items():
        if not matched:
            continue
        left, top, cw, ch = card_bounds[card_idx]
        if len(matched) == 1:
            e, box = matched[0]
            e["x"] = round(left + (cw - box["w"]) / 2, 2)
            e["y"] = round(top + (ch - box["h"]) / 2, 2)
            continue

        # Multi-text card/backdrop: NEVER collapse all texts onto one center point.
        pad_x = min(24.0, cw * 0.05)
        pad_y = min(16.0, ch * 0.05)
        for e, box in matched:
            max_x = max(left + pad_x, left + cw - pad_x - box["w"])
            max_y = max(top + pad_y, top + ch - pad_y - box["h"])
            e["x"] = round(max(left + pad_x, min(box["left"], max_x)), 2)
            e["y"] = round(max(top + pad_y, min(box["top"], max_y)), 2)
            box["left"] = float(e["x"])
            box["top"] = float(e["y"])

        # Only re-stack vertically if any pair inside the same card actually collides.
        collides = False
        for i in range(len(matched)):
            _, bi = matched[i]
            for j in range(i + 1, len(matched)):
                _, bj = matched[j]
                if (
                    bi["left"] < bj["left"] + bj["w"]
                    and bi["left"] + bi["w"] > bj["left"]
                    and bi["top"] < bj["top"] + bj["h"]
                    and bi["top"] + bi["h"] > bj["top"]
                ):
                    collides = True
                    break
            if collides:
                break

        if collides:
            ordered = sorted(matched, key=lambda pair: (pair[1]["top"], pair[1]["left"]))
            gap = max(10.0, min(b["h"] for _, b in ordered) * 0.25)
            total_h = sum(b["h"] for _, b in ordered) + gap * (len(ordered) - 1)
            cursor_y = max(top + pad_y, top + (ch - total_h) / 2)
            for e, box in ordered:
                e["y"] = round(min(max(top + pad_y, cursor_y), max(top + pad_y, top + ch - pad_y - box["h"])), 2)
                cursor_y = float(e["y"]) + box["h"] + gap


def _dedupe_quote_text(elements: list[dict[str, Any]], params: dict[str, Any]) -> None:
    texts = [e for e in elements if e.get("type") == "text"]
    drop: set[int] = set()
    for i, a in enumerate(texts):
        at = _resolved_text(a, params).strip()
        if not at:
            continue
        for j, b in enumerate(texts):
            bt = _resolved_text(b, params).strip()
            if i != j and len(at) < len(bt) and at in bt and len(at) <= len(bt) * 0.7:
                drop.add(i)
                break
    if drop:
        for idx in sorted(drop, reverse=True):
            elements.remove(texts[idx])


def _kf_opacity(kf: Any, default: float = 1.0) -> float:
    if not isinstance(kf, dict):
        return default
    raw = kf.get("opacity")
    if raw is None:
        props = kf.get("properties")
        if isinstance(props, dict):
            raw = props.get("opacity")
    if raw is None:
        return default
    try:
        return float(raw)
    except (TypeError, ValueError):
        return default


def _extend_element_keyframes(elem: dict[str, Any], old_dur: float, new_dur: float) -> None:
    kfs = elem.get("keyframes")
    if not isinstance(kfs, list) or not kfs or new_dur <= old_dur + 1e-6:
        return
    delta = round(new_dur - old_dur, 4)
    last_op = _kf_opacity(kfs[-1], 1.0)
    has_earlier_visible = any(_kf_opacity(k, 1.0) > 0.0 for k in kfs[:-1])

    new_dur_r = round(new_dur, 4)
    if len(kfs) >= 2 and last_op <= 0.0 and has_earlier_visible:
        prev = kfs[-2]
        try:
            prev_t = float(prev.get("time", 0.0))
        except (TypeError, ValueError):
            prev_t = 0.0
        # Shift exit segment; if prev was already a dedicated hold-end, move it, else clone a hold frame.
        is_dedicated_hold = False
        if len(kfs) >= 3:
            p2 = {k: v for k, v in prev.items() if k not in ("time", "easing")}
            p3 = {k: v for k, v in kfs[-3].items() if k not in ("time", "easing")}
            is_dedicated_hold = p2 == p3
        if is_dedicated_hold:
            min_t = prev_t
            try:
                t3 = float(kfs[-3].get("time", 0.0))
            except (TypeError, ValueError):
                t3 = 0.0
            min_t = max(min_t, t3 + 1e-4)
            target_t = min(new_dur - 0.05, prev_t + delta)
            if target_t < min_t:
                if min_t <= prev_t + delta < new_dur_r - 1e-4:
                    target_t = prev_t + delta
                elif min_t < new_dur_r:
                    target_t = min(prev_t + delta, (min_t + new_dur_r) / 2.0)
                else:
                    target_t = prev_t
            prev["time"] = round(target_t, 4)
        else:
            target_t = round(min(new_dur - 0.05, prev_t + delta), 4)
            if target_t <= prev_t + 1e-4 and prev_t + 1e-4 < prev_t + delta < new_dur_r - 1e-4:
                target_t = round(prev_t + delta, 4)
            hold_kf = copy.deepcopy({k: v for k, v in prev.items() if k != "easing"})
            hold_kf["time"] = target_t
            if float(hold_kf["time"]) > prev_t + 1e-4 and float(hold_kf["time"]) < new_dur_r - 1e-4:
                kfs.insert(-1, hold_kf)
        kfs[-1]["time"] = new_dur_r
    else:
        last_kf = kfs[-1]
        is_hold_end = False
        if len(kfs) >= 2:
            p_last = {k: v for k, v in last_kf.items() if k not in ("time", "easing")}
            p_prev = {k: v for k, v in kfs[-2].items() if k not in ("time", "easing")}
            is_hold_end = p_last == p_prev
        if is_hold_end:
            last_kf["time"] = new_dur_r
        else:
            hold_end = copy.deepcopy({k: v for k, v in last_kf.items() if k != "easing"})
            hold_end["time"] = new_dur_r
            kfs.append(hold_end)


def normalize_mg_layout(mg_def: dict[str, Any]) -> tuple[dict[str, Any], list[str]]:
    """Return a normalized copy + human-readable adjustments."""
    out = copy.deepcopy(mg_def)
    width = _num(out.get("width"), 1920) or 1920
    height = _num(out.get("height"), 1080) or 1080
    params = out.get("params") if isinstance(out.get("params"), dict) else {}
    elements = [e for e in (out.get("elements") or []) if isinstance(e, dict)]
    warnings: list[str] = []

    for e in elements:
        if e.get("type") == "text":
            _clamp_text(e, params, width, height)

    texts = [e for e in elements if e.get("type") == "text"]
    shot = str(out.get("shot_type") or "").lower()
    # 只有明确的流程镜头才做节点重排；comparison 等镜头有独立卡片，
    # 不能被“3 个文本”误判成 flow（03 的标签被推到卡片外就是这个原因）。
    flow = shot in ("flow", "process")
    _center_text_in_cards(elements, params, width, height)
    if flow:
        nodes = [e for e in texts if not _is_arrow(e, params)]
        arrows = [e for e in texts if _is_arrow(e, params)]
        nodes.sort(key=lambda e: _num(e.get("x"), 0))
        if len(nodes) >= 2:
            boxes = [_text_box(e, params, width, height) for e in nodes]
            safe_l, safe_r = width * _SAFE_RATIO, width - width * _SAFE_RATIO
            # 用 left 坐标分布：首节点贴安全左线，尾节点贴安全右线，
            # 中间节点按可用宽度等距；节点的 x 是左上角，不是中心。
            usable_left = safe_l
            usable_right = safe_r - boxes[-1]["w"]
            gap = (usable_right - usable_left) / max(1, len(nodes) - 1)
            lefts = [usable_left + i * gap for i in range(len(nodes))]
            center_y = sum(b["top"] + b["h"] / 2 for b in boxes) / len(boxes)
            for e, box, left in zip(nodes, boxes, lefts):
                e["x"] = round(left, 2)
                e["y"] = round(center_y - box["h"] / 2, 2)
                warnings.append(f"flow 节点 {str(e.get('content'))[:12]} 自动等距")
            centers = [left + box["w"] / 2 for left, box in zip(lefts, boxes)]
            for i, arrow in enumerate(arrows[:len(nodes) - 1]):
                left = centers[i] + boxes[i]["w"] / 2
                right = centers[i + 1] - boxes[i + 1]["w"] / 2
                arrow["x"] = round((left + right) / 2 - _num(arrow.get("font_size"), 48) / 2, 2)
                arrow["y"] = round(center_y - _num(arrow.get("font_size"), 48) / 2, 2)
                warnings.append(f"flow 箭头 #{i + 1} 自动居中")
    elif len(texts) >= 2 and all(str(e.get("x", "")) == "center" for e in texts):
        # Quote / multi-line title: remove repeated sublines, then stack using each element's own height.
        _dedupe_quote_text(elements, params)
        texts = [e for e in elements if e.get("type") == "text"]
        if texts:
            boxes = [_text_box(e, params, width, height) for e in texts]
            order = sorted(range(len(texts)), key=lambda i: boxes[i]["top"])
            gap = max(12.0, min(b["h"] for b in boxes) * 0.28)
            total = sum(boxes[i]["h"] for i in order) + gap * max(0, len(order) - 1)
            center_y = sum(b["top"] + b["h"] / 2 for b in boxes) / len(boxes)
            cursor_y = max(height * _SAFE_RATIO, center_y - total / 2)
            for idx in order:
                texts[idx]["y"] = round(cursor_y, 2)
                cursor_y += boxes[idx]["h"] + gap
                warnings.append("多行文字居中/非重叠排布")

    # Reading time: extend the shot if text needs longer than current duration,
    # capped at 8s so a long paragraph does not become a static slide.
    try:
        from clipwright.animation.qa import read_seconds
        need = max(
            (read_seconds(_resolved_text(e, params)) for e in out.get("elements", []) if e.get("type") == "text"),
            default=0.0,
        )
        old_dur = float(out.get("duration_sec") or 0)
        if need > old_dur and need <= 8.0:
            new_dur = round(need, 2)
            out["duration_sec"] = new_dur
            if old_dur > 0:
                def _extend_tree(nodes: list[Any]) -> None:
                    for e in nodes or []:
                        if not isinstance(e, dict):
                            continue
                        _extend_element_keyframes(e, old_dur, new_dur)
                        if isinstance(e.get("children"), list):
                            _extend_tree(e["children"])

                _extend_tree(out.get("elements") or [])
            warnings.append(f"镜头延长到 {new_dur}s 以满足阅读时间")
    except Exception:
        pass

    return out, warnings

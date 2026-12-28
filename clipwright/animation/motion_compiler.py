"""MotionSpec → MGDef 编译器（render 与 preview 共用）。"""

from __future__ import annotations

from typing import Any

from clipwright.animation.motion_interpolation import easing_progress, sample_path, sample_spring
from clipwright.animation.motion_spec import Easing, Keyframe, Layer, MotionSpec
from clipwright.animation.text_engine import MotionPlan


def _ease_string(easing: Any) -> str | None:
    if easing is None:
        return None
    if isinstance(easing, str):
        return easing
    if isinstance(easing, Easing):
        if easing.type == "named":
            return easing.name or "linear"
        if easing.type == "cubic-bezier":
            return f"cubic-bezier({easing.x1:g},{easing.y1:g},{easing.x2:g},{easing.y2:g})"
        if easing.type == "steps":
            return f"steps({easing.count},{easing.position})"
        return easing.type
    return None


def _resolve_coord(val: Any, axis_len: int) -> Any:
    """将 0..1 归一化坐标转换为画布像素坐标，保留语义锚点与 >1 像素坐标。"""
    if val is None:
        return "center"
    if isinstance(val, str) and val in ("center", "left", "right", "top", "bottom"):
        return val
    if isinstance(val, bool):
        return val
    try:
        num = float(val)
    except (TypeError, ValueError):
        return val
    if 0.0 <= num <= 1.0:
        return round(num * axis_len, 2)
    return round(num, 2)


def _merge_keyframes(kfs: list[dict[str, Any]], duration: float) -> list[dict[str, Any]]:
    """按时间夹取、排序并合并重叠时间戳，保证严格单调。"""
    if not kfs:
        return []
    dur = max(0.01, float(duration))
    clamped: list[dict[str, Any]] = []
    for raw in kfs:
        if not isinstance(raw, dict):
            continue
        item = dict(raw)
        try:
            t = float(item.get("time", 0.0))
        except (TypeError, ValueError):
            t = 0.0
        item["time"] = round(max(0.0, min(dur, t)), 4)
        clamped.append(item)
    clamped.sort(key=lambda k: float(k["time"]))
    deduped: list[dict[str, Any]] = []
    for item in clamped:
        if deduped and float(item["time"]) <= float(deduped[-1]["time"]) + 1e-6:
            for pk, pv in item.items():
                if pk != "time":
                    deduped[-1][pk] = pv
        else:
            deduped.append(item)
    return deduped


def _finalize_keyframes(kfs: list[dict[str, Any]], duration: float) -> list[dict[str, Any]]:
    """补齐 [0.0, duration_sec] 首尾端点并确保严格递增与非空属性。"""
    dur = max(0.01, float(duration))
    out = _merge_keyframes(kfs, dur)
    if not out:
        return [{"time": 0.0, "opacity": 0}, {"time": round(dur, 4), "opacity": 1}]
    if float(out[0]["time"]) > 1e-6:
        out.insert(0, {"time": 0.0, "opacity": 0})
    else:
        out[0]["time"] = 0.0
    if len(out) == 1 or float(out[-1]["time"]) < dur - 1e-6:
        end_props = {k: v for k, v in out[-1].items() if k not in ("time", "easing")}
        if not end_props:
            end_props = {"opacity": 1}
        out.append({"time": round(dur, 4), **end_props})
    else:
        out[-1]["time"] = round(dur, 4)
        out[-1].pop("easing", None)
    for frame in out:
        if not any(k != "time" for k in frame):
            frame["opacity"] = 1
    return out


def _keyframes(layer: Layer) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for kf in layer.keyframes:
        d = kf.model_dump(exclude={"easing"}, exclude_none=True)
        es = _ease_string(kf.easing)
        if es:
            d["easing"] = es
        out.append(d)
    # tracks → 属性端点关键帧；后续统一交给 keyframes/采样
    track_frames: list[dict[str, Any]] = []
    for track in layer.tracks or []:
        prop = str(track.get("property") or "")
        if not prop:
            continue
        for seg in track.get("segments") or []:
            try:
                start = float(seg.get("start", 0)); end = float(seg.get("end", start))
                track_frames.append({"time": start, prop: seg.get("from"),
                                     "easing": _ease_string(seg.get("easing"))})
                track_frames.append({"time": end, prop: seg.get("to")})
            except (TypeError, ValueError):
                continue
    out.extend(track_frames)
    out.sort(key=lambda x: float(x.get("time", 0)))

    # spring 采样：Easing 为 spring 的区间在 compiler 中展开为离散帧
    def _is_spring(e: Any) -> bool:
        return (isinstance(e, Easing) and e.type == "spring") or (isinstance(e, dict) and e.get("type") == "spring")

    if len(layer.keyframes) >= 2 and any(_is_spring(k.easing) for k in layer.keyframes):
        base_seq = sorted(layer.keyframes, key=lambda k: float(k.time))
        t0 = float(base_seq[0].time)
        t1 = float(base_seq[-1].time)
        n = 60
        sampled: list[dict[str, Any]] = []
        for i in range(n + 1):
            t = t0 + (t1 - t0) * i / n
            sampled.append({"time": round(t, 4)})
        # 收集所有在 keyframes 中出现过的数值属性（不仅限于 9 个硬编码字段）
        all_props: list[str] = []
        for k in base_seq:
            kd = k.model_dump(exclude={"time", "easing"}, exclude_none=True)
            for pname, pval in kd.items():
                if isinstance(pval, (int, float)) and not isinstance(pval, bool) and pname not in all_props:
                    all_props.append(pname)
        for prop in all_props:
            seq = []
            for k in base_seq:
                kd = k.model_dump(exclude={"time", "easing"}, exclude_none=True)
                if prop in kd and isinstance(kd[prop], (int, float)) and not isinstance(kd[prop], bool):
                    seq.append((float(k.time), float(kd[prop]), k.easing))
            if len(seq) < 2:
                continue
            for f in sampled:
                t = f["time"]
                a = seq[0]
                b = seq[-1]
                for j in range(len(seq) - 1):
                    if seq[j][0] <= t <= seq[j + 1][0]:
                        a, b = seq[j], seq[j + 1]
                        break
                span = max(1e-6, b[0] - a[0])
                local = max(0.0, min(1.0, (t - a[0]) / span))
                eased = easing_progress(a[2], local) if a[2] else local
                val = a[1] + (b[1] - a[1]) * eased
                if prop == "opacity":
                    val = max(0.0, min(1.0, val))
                f[prop] = round(val, 4)
        if track_frames:
            sampled.extend(track_frames)
        out = sampled
    return out


def compile_motion_spec(spec: MotionSpec, *, width: int | None = None, height: int | None = None,
                         fps: float | None = None) -> MotionPlan:
    w = int(width or spec.canvas.get("width") or 1920)
    h = int(height or spec.canvas.get("height") or 1080)
    duration = float(spec.duration_sec)
    elements: list[dict[str, Any]] = []
    groups = {l.id: l for l in spec.layers if l.type == "group"}

    for layer in sorted(spec.layers, key=lambda x: (x.z_index, x.id)):
        if layer.type == "group":
            continue
        style = dict(layer.style or {})
        base: dict[str, Any] = {"type": layer.type, "id": layer.id}
        layout = layer.layout or {}
        base["x"] = _resolve_coord(layout.get("x", "center"), w)
        base["y"] = _resolve_coord(layout.get("y", "center"), h)
        if "x_offset" in layout:
            base["x_offset"] = layout["x_offset"]
        if "y_offset" in layout:
            base["y_offset"] = layout["y_offset"]
        if layer.type == "text":
            base["content"] = layer.content
            for src, dst in (
                ("font_size", "font_size"), ("font", "font_family"), ("font_weight", "font_weight"),
                ("font_italic", "font_italic"), ("letter_spacing", "letter_spacing"),
                ("line_height", "line_height"), ("fill", "font_color"), ("stroke_width", "stroke_width"),
                ("stroke_color", "stroke_color"), ("text_align", "text_align"),
            ):
                if src in style:
                    base[dst] = style[src]
            try:
                if float(base.get("stroke_width") or 0) > 0 and not base.get("text_stroke"):
                    base["text_stroke"] = f"{float(base['stroke_width']):g}px {base.get('stroke_color', '#000000')}"
            except (TypeError, ValueError):
                pass
            shadows = style.get("shadow")
            if isinstance(shadows, list) and shadows:
                s0 = shadows[0] if isinstance(shadows[0], dict) else {}
                base["text_shadow"] = (f"{s0.get('x', 0):g}px {s0.get('y', 0):g}px "
                                       f"{s0.get('blur', 0):g}px {s0.get('color', '#000000b3')}")
            if isinstance(style.get("gradient_stops"), list):
                stops = style["gradient_stops"]
                if len(stops) >= 2:
                    base["text_gradient"] = True
                    base["background"] = "linear-gradient(90deg," + ",".join(
                        f"{s.get('color', '#fff')} {float(s.get('offset', 0)) * 100:g}%" for s in stops
                    ) + ")"
            if isinstance(style.get("box"), dict):
                b = style["box"]
                base["background"] = b.get("color", "#12121a99")
                base["border_radius"] = b.get("radius", 8)
        elif layer.type in ("shape", "line"):
            base["shape"] = "rect" if layer.type == "shape" else "line"
            if "width" in style:
                base["width"] = style["width"]
            if "height" in style:
                base["height"] = style["height"]
            if "fill" in style:
                base["background"] = style["fill"]
                base["color"] = style["fill"]
            if "radius" in style:
                base["border_radius"] = style["radius"]
        elif layer.type == "image":
            base["src"] = style.get("src", "")
        else:
            continue
        kfs = _keyframes(layer)
        if layer.motion_path:
            # 路径采样为 translate_x/y（相对画布像素），按时间戳合并而非裸 append 防重复时间
            n = max(8, int(duration * 30))
            prog = layer.motion_path.progress or [{"time": 0, "value": 0}, {"time": duration, "value": 1}]
            path_samples: list[dict[str, Any]] = []
            for i in range(n + 1):
                t = duration * i / n
                a = prog[0]
                b = prog[-1]
                for j in range(len(prog) - 1):
                    if float(prog[j].get("time", 0)) <= t <= float(prog[j + 1].get("time", 0)):
                        a, b = prog[j], prog[j + 1]
                        break
                span = max(1e-6, float(b.get("time", 0)) - float(a.get("time", 0)))
                local = (t - float(a.get("time", 0))) / span
                val = float(a.get("value", 0)) + (float(b.get("value", 1)) - float(a.get("value", 0))) * local
                px, py = sample_path(layer.motion_path.type, layer.motion_path.points, val)
                path_samples.append({
                    "time": round(t, 4),
                    "translate_x": round((px - 0.5) * w, 2),
                    "translate_y": round((py - 0.5) * h, 2),
                })
            kfs = _merge_keyframes(kfs + path_samples, duration)
        else:
            kfs = _merge_keyframes(kfs, duration)
        # camera：把全局相机线性插值烘焙进每个层的 keyframes
        cam = spec.camera or {}
        cam_kfs = [dict(k) for k in (cam.get("keyframes") or []) if isinstance(k, dict)]
        if cam_kfs and kfs:
            cam_kfs.sort(key=lambda k: float(k.get("time", 0)))
            for kf in kfs:
                ct = float(kf.get("time", 0))
                a, b = cam_kfs[0], cam_kfs[-1]
                for j in range(len(cam_kfs) - 1):
                    if float(cam_kfs[j].get("time", 0)) <= ct <= float(cam_kfs[j + 1].get("time", 0)):
                        a, b = cam_kfs[j], cam_kfs[j + 1]
                        break
                span = max(1e-6, float(b.get("time", 0)) - float(a.get("time", 0)))
                raw = max(0.0, min(1.0, (ct - float(a.get("time", 0))) / span))
                from clipwright.animation.motion_interpolation import easing_progress as _ep
                local = _ep(a.get("easing"), raw)
                cs = float(a.get("scale", 1)) + (float(b.get("scale", 1)) - float(a.get("scale", 1))) * local
                cx = float(a.get("x", 0)) + (float(b.get("x", 0)) - float(a.get("x", 0))) * local
                cy = float(a.get("y", 0)) + (float(b.get("y", 0)) - float(a.get("y", 0))) * local
                cr = float(a.get("rotate", 0)) + (float(b.get("rotate", 0)) - float(a.get("rotate", 0))) * local
                if cs != 1:
                    kf["scale"] = float(kf.get("scale", 1)) * cs
                if cx or cy:
                    kf["translate_x"] = float(kf.get("translate_x", 0)) + cx
                    kf["translate_y"] = float(kf.get("translate_y", 0)) + cy
                if cr:
                    kf["rotate"] = float(kf.get("rotate", 0)) + cr

        # group/parent：把父组关键帧的 transform 叠加到子层
        if layer.parent and layer.parent in groups and kfs:
            parent = groups[layer.parent]
            pk = parent.keyframes or []
            for kf in kfs:
                t = float(kf.get("time", 0))
                if not pk:
                    break
                a = pk[0]; b = pk[-1]
                for j in range(len(pk) - 1):
                    if pk[j].time <= t <= pk[j + 1].time:
                        a, b = pk[j], pk[j + 1]
                        break
                span = max(1e-6, b.time - a.time)
                local = max(0.0, min(1.0, (t - a.time) / span))
                pa = a.model_extra or {}; pb = b.model_extra or {}
                for key in ("translate_x", "translate_y", "scale", "rotate"):
                    av = pa.get(key); bv = pb.get(key)
                    if isinstance(av, (int, float)) and isinstance(bv, (int, float)):
                        val = float(av) + (float(bv) - float(av)) * local
                        if key == "scale":
                            kf["scale"] = float(kf.get("scale", 1)) * val
                        else:
                            kf[key] = float(kf.get(key, 0)) + val

        # effects → 先挂载到 base（保证 char/word 拆分与单元素均能继承）
        for effect in layer.effects or []:
            if effect.get("type") == "blur" and isinstance(effect.get("radius"), (int, float)):
                base["filter"] = f"blur({effect['radius']:g}px)"
            if effect.get("type") == "glow" and effect.get("color"):
                glow_css = f"0 0 {float(effect.get('blur', 14)):g}px {effect['color']}"
                if base.get("text_shadow"):
                    base["text_shadow"] = f"{base['text_shadow']}, {glow_css}"
                else:
                    base["text_shadow"] = glow_css

        # 逐字/逐词 stagger：按单元拆成多个 text 元素，并整体平移时间
        if layer.type == "text" and layer.text_motion and layer.text_motion.unit in ("char", "word"):
            from clipwright.animation.text_primitives import char_width
            unit = layer.text_motion.unit
            pieces = list(layer.content) if unit == "char" else layer.content.split()
            fs = float(style.get("font_size", 72))
            if unit == "char":
                piece_widths = [char_width(c, fs) for c in pieces]
                space_w = 0.0
                total_w = sum(piece_widths)
            else:
                piece_widths = [sum(char_width(c, fs) for c in p) for p in pieces]
                space_w = char_width(" ", fs)
                total_w = sum(piece_widths) + space_w * max(0, len(pieces) - 1)
            bx = base["x"]
            if bx == "center":
                start_x = (w - total_w) / 2 + float(base.get("x_offset", 0) or 0)
            elif bx == "left":
                start_x = 20.0 + float(base.get("x_offset", 0) or 0)
            elif bx == "right":
                start_x = w - 20.0 - float(base.get("x_offset", 0) or 0) - total_w
            else:
                try:
                    start_x = float(bx) - total_w / 2
                except (TypeError, ValueError):
                    start_x = (w - total_w) / 2
            xpos = start_x
            for i, part in enumerate(pieces):
                pw = piece_widths[i]
                if not part.strip():
                    xpos += pw + space_w
                    continue
                unit_base = dict(base)
                unit_base["content"] = part
                unit_base["x"] = round(xpos, 2)
                xpos += pw + space_w
                delay = i * float(layer.text_motion.stagger or 0)
                unit_kfs = []
                for kf in kfs:
                    k = dict(kf)
                    k["time"] = round(max(0.0, min(duration, float(k.get("time", 0)) + delay)), 4)
                    unit_kfs.append(k)
                unit_base["keyframes"] = _finalize_keyframes(unit_kfs, duration)
                elements.append(unit_base)
        else:
            base["keyframes"] = _finalize_keyframes(kfs, duration)
            elements.append(base)

    mg = {
        "animation_id": spec.spec_id or "motion_spec",
        "duration_sec": duration, "width": w, "height": h,
        "elements": elements,
    }
    return MotionPlan(mg_def=mg, provider_id="motion_spec", provider_version="1.0",
                      fidelity="exact", preview_ops=[{"kind": "mg_def", "fidelity": "exact"}])

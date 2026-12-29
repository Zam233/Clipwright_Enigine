"""动画 Agent（AnimationAgent）— 将动画标记转为时间线修改。

两种动画类型：
1. 文字动画 【文字动画】xxx — 作用于文字轨 clip 的入场 keyframes + 出场淡出
2. 逻辑动画 【逻辑动画】xxx — 独立动画轨，展示逻辑关系（箭头/对比/流程/因果）

动画类型从 AnimationCatalog 动态读取，支持插件扩展。
"""

from __future__ import annotations

import asyncio
import copy
import dataclasses
import hashlib
import httpx
import inspect
import json
import os
import re
from pathlib import Path
from typing import Any

from clipwright.agents.base import BaseAgent
from clipwright.agents.base import uid as _uid
from clipwright.animation.catalog import AnimationCatalog
from clipwright.animation.registry import AnimationRegistry
from clipwright.config import logger, settings
from clipwright.schema.agent import (
    AgentContext,
    AgentDecision,
    AnimationInput,
    AnimationOutput,
)
from clipwright.schema.timeline import Clip, ClipKind, Track
from clipwright.services.subtitle import DEFAULT_CAPTION_STYLE, DEFAULT_TEXT_STYLE
from clipwright.services.degradation import note_degradation as _note
from clipwright.services.agent_context import emit_progress as _emit_progress
from clipwright.services.trace import add_event



_INTERNAL_CLIP_LABEL_RE = re.compile(r"^v_\d+_\d+$")


def _merge_payload_style(
    persona_style: dict[str, Any] | None,
    payload_style: Any,
) -> dict[str, Any]:
    """合并 marker payload.style 到 persona_style 副本（不修改调用方字典）。"""
    effective = copy.deepcopy(persona_style) if isinstance(persona_style, dict) else {}
    if isinstance(payload_style, str) and payload_style.strip():
        effective.setdefault("style_preset", payload_style.strip())
    elif isinstance(payload_style, dict):
        for k, v in payload_style.items():
            if v is not None and v != "":
                effective.setdefault(k, copy.deepcopy(v))
    return effective


def _merge_style_defaults(
    base: dict[str, Any], persona_style: dict[str, Any] | None,
) -> dict[str, Any]:
    """将 persona_style 提供的样式覆盖到统一默认样式上（仅覆盖已定义样式字段）。

    任务 32：生成 clip 必须携带完整样式字段；persona_style 未提供时使用统一默认值。
    """
    style = dict(base)
    for k in style:
        v = (persona_style or {}).get(k)
        if v is not None:
            style[k] = v
    return style


_PURE_ANIM_LAYER_SPECS: tuple[tuple[str, str], ...] = (
    ("bg_anim", "背景动画轨"),
    ("main_anim", "主体动画轨"),
    ("accent_anim", "强调动画轨"),
)


def _pure_clean_text(value: Any, max_len: int = 24) -> str:
    """清洗纯动画文本：去动画标记、换行、大括号占位符并限长（供快路径安全渲染）。"""
    s = str(value or "")
    s = re.sub(r"【[^】]{1,24}】[^\s：:]*[：:]?", " ", s)
    s = s.replace("\\n", " ").replace("\n", " ").replace("\r", " ").replace("\t", " ")
    s = s.replace("{", " ").replace("}", " ")
    s = re.sub(r"\s+", " ", s).strip(" ：:，,。.;；")
    if len(s) > max_len:
        s = s[: max(1, max_len - 1)].rstrip() + "…"
    return s


def _pure_easing(value: Any, default: str = "ease-out") -> str:
    s = str(value or "").strip()
    if not s:
        return default
    try:
        from clipwright.animation.mg.validator import VALID_EASINGS, normalize_easing

        norm = normalize_easing(s)
        if isinstance(norm, str):
            if norm in VALID_EASINGS:
                return norm
            if norm.startswith("cubic-bezier(") and norm.endswith(")"):
                return norm
    except Exception:  # noqa: BLE001 — 校验器异常回退安全曲线
        pass
    return default


def _pure_mid_time(dur: float, ratio: float = 0.34) -> float:
    return max(0.001, min(round(dur - 0.001, 3), round(dur * ratio, 3)))


def _pure_safe_font(bible: Any, fallback: str = "sans-serif", *, role: str = "body") -> str:
    fam = fallback
    try:
        typo = getattr(bible, "typography", None)
        fam = str(
            getattr(typo, f"{role}_family", "")
            or getattr(typo, "font_family", "")
            or fallback
        ).strip() or fallback
    except Exception:  # noqa: BLE001
        fam = fallback
    try:
        from clipwright.animation.mg_fastpath import _font_family_supported

        if _font_family_supported(fam):
            return fam
    except Exception:  # noqa: BLE001
        pass
    return fallback


def _pure_rect(
    element_id: str, color: str, box: tuple[int, int, int, int],
    *, radius: int = 0, keyframes: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    x, y, w, h = box
    return {
        "type": "shape", "shape": "rect", "id": element_id,
        "x": x, "y": y, "width": w, "height": h,
        "background": color, "border_radius": radius,
        **({"keyframes": keyframes} if keyframes else {}),
    }


def _pure_mg(layer: str, idx: int, width: int, height: int, dur: float,
             elements: list[dict[str, Any]]) -> dict[str, Any]:
    return {
        "animation_id": f"sb_{layer}_{idx}", "width": width, "height": height,
        "duration_sec": dur, "style": {"background": "transparent"}, "elements": elements,
    }


def _pure_intent(scene: dict[str, Any], key: str) -> dict[str, Any]:
    value = scene.get(key)
    return value if isinstance(value, dict) else {}


def _pure_build_bg_mg(
    bible: Any, scene: dict[str, Any], idx: int, width: int, height: int, dur: float
) -> dict[str, Any]:
    from random import Random

    bg = bible.background
    intent = _pure_intent(scene, "background_intent")
    # The storyboard directs density and motion, while the Bible owns the available inks.
    aliases = {"paper": "paper_grain", "grain": "paper_grain", "flat": "solid"}
    pattern = str(intent.get("pattern") or intent.get("mode") or "").lower().replace("-", "_")
    pattern = aliases.get(pattern, pattern)
    if intent.get("locked_by_style_bible") or pattern not in {"solid", "gradient", "grid", "paper_grain"}:
        pattern = bg.pattern
    density = {"sparse": 0.65, "dense": 1.35}.get(str(intent.get("density")), 1.0)
    animated = intent.get("motion") not in (False, "still", "static")
    alpha = max(0.0, min(0.28, bg.texture_opacity * density))
    mid = _pure_mid_time(dur, 0.5)
    elements: list[dict[str, Any]] = [{
        "type": "bg",
        "id": f"sb_bg_{idx}",
        "background": bg.color,
        "keyframes": [
            {"time": 0.0, "opacity": 1.0},
            {"time": dur, "opacity": 1.0},
        ],
    }]

    def pulse(opacity: float, dx: int = 0, dy: int = 0) -> list[dict[str, Any]]:
        if not animated:
            return [{"time": 0.0, "opacity": opacity}, {"time": dur, "opacity": opacity}]
        return [
            {"time": 0.0, "opacity": opacity * 0.45, "translate_x": 0, "translate_y": 0},
            {"time": mid, "opacity": opacity, "translate_x": dx, "translate_y": dy, "easing": "ease-in-out"},
            {"time": dur, "opacity": opacity * 0.45, "translate_x": 0, "translate_y": 0},
        ]

    if pattern == "gradient":
        stops = bg.gradient if len(bg.gradient) > 1 else [bg.color, bible.palette["surface"]]
        gradient = f"linear-gradient({bg.gradient_angle}deg, {', '.join(stops)})"
        elements.append(_pure_rect("gradient_field", gradient, (0, 0, width, height),
                                   keyframes=pulse(0.95)))
    elif pattern == "grid":
        count = round(8 * density)
        ink = bible.palette["text"]
        for i in range(1, count):
            x, y = width * i // count, height * i // count
            elements.extend([
                _pure_rect(f"grid_col_{i}", ink, (x, 0, max(1, width // 480), height),
                           keyframes=pulse(alpha, dx=max(2, width // 180))),
                _pure_rect(f"grid_row_{i}", ink, (0, y, width, max(1, height // 300)),
                           keyframes=pulse(alpha, dy=max(2, height // 180))),
            ])
    elif pattern == "paper_grain":
        # Stable stratified placement avoids visible clusters and temporal noise.
        random = Random(811)
        columns, rows = round(7 * density), 5
        short_edge = min(width, height)
        for i in range(columns * rows):
            x = round(width * (i % columns + random.uniform(0.14, 0.78)) / columns)
            y = round(height * (i // columns + random.uniform(0.14, 0.78)) / rows)
            w = min(width - x, max(2, round(short_edge * random.uniform(0.008, 0.024))))
            h = min(height - y, max(1, round(short_edge * random.uniform(0.003, 0.008))))
            elements.append(_pure_rect(
                f"paper_fiber_{i}", bible.palette["text"], (x, y, w, h), radius=h,
                keyframes=pulse(alpha * random.uniform(0.55, 1.0), dx=max(1, width // 250)),
            ))
    return _pure_mg("bg", idx, width, height, dur, elements)


def _pure_transition(scene: dict[str, Any], motion: Any, idx: int, dur: float) -> tuple[str, float, str]:
    intent = _pure_intent(scene, "transition_intent")
    style_default = "fade_in" if idx == 0 else motion.transition
    transition = style_default if intent.get("locked_by_style_bible") else intent.get("type") or style_default
    value = str(transition).strip().lower().replace("-", "_")
    kind, _, suffix = value.partition("_")
    kind = {"slide": "push", "dissolve": "fade", "crossfade": "fade", "none": "cut",
            "hard": "cut", "mask": "wipe", "pull": "push"}.get(kind, kind)
    if kind not in {"cut", "fade", "push", "wipe"}:
        kind = "fade"
    direction = str(intent.get("direction") or suffix or ("left" if idx % 2 else "right"))
    if direction not in {"left", "right", "up", "down"}:
        direction = "left"
    try:
        seconds = float(intent.get("duration_sec", motion.transition_duration_sec))
    except (TypeError, ValueError):
        seconds = motion.transition_duration_sec
    if intent.get("locked_by_style_bible"):
        seconds = motion.transition_duration_sec
    return kind, round(min(max(0.04, seconds), dur * 0.40), 3), direction


def _pure_build_main_mg(
    bible: Any, scene: dict[str, Any], idx: int, width: int, height: int, dur: float,
    *, image_src: str = "",
) -> dict[str, Any]:
    palette, typography = bible.palette, bible.typography
    body = _pure_safe_font(bible)
    heading = _pure_safe_font(bible, role="heading")
    ease = _pure_easing(bible.motion.easing)
    kind, seconds, direction = _pure_transition(scene, bible.motion, idx, dur)
    settle = seconds if kind != "cut" else _pure_mid_time(dur, 0.24)
    camera = str(scene.get("camera_type") or scene.get("camera") or "").lower().replace("-", "_")
    composition = str(scene.get("composition") or "").lower().replace("-", "_")
    focus = {"left": 0.42, "right": 0.58, "left_focus": 0.42, "right_focus": 0.58}.get(composition, 0.50)
    cx = round(width * focus)
    zone = round(width * (0.70 if focus != 0.50 else 0.80))
    edge = cx - zone // 2
    scene_title = _pure_clean_text(scene.get("title"), 40) or f"第{idx + 1}幕"
    metaphor = str(scene.get("visual_metaphor") or scene.get("metaphor") or "")
    diagram = _pure_intent(scene, "diagram")
    description = str(scene.get("description") or "")
    # A written metaphor can override an older automatic marker in the description.
    subject = f"{diagram.get('type', '')} {metaphor}".lower()
    formats = (
        ("compare", ("compare", "comparison", "对照", "对比", "左右")),
        ("process", ("process", "flow", "流程", "步骤", "因果", "链")),
        ("data", ("bar_chart", "trend", "柱状", "趋势", "数据")),
        ("orbit", ("orbit", "cycle", "循环", "轨道", "环绕")),
    )
    layout = next((name for name, terms in formats if any(term in subject for term in terms)), "")
    if not layout:
        layout = next((name for name, terms in formats if any(term in description.lower() for term in terms)), "concept")
    if composition == "split_compare" and layout == "concept":
        layout = "compare"
    scale_basis = min(height, round(width * 0.8))
    title_size = max(18, round(scale_basis * (0.083 if composition == "headline_hero" else 0.066)))
    small = max(18, round(scale_basis * 0.042))
    top = round(height * (0.09 if image_src or composition == "diagram_focus" else 0.16))
    diagram_top = round(height * (0.25 if image_src else 0.34))
    diagram_h = round(height * (0.42 if image_src else 0.22))
    mid_y = diagram_top + diagram_h // 2
    elements: list[dict[str, Any]] = []

    def shape(name: str, color: str, x: int, y: int, w: int, h: int, radius: int = 0) -> None:
        elements.append(_pure_rect(name, color, (x, y, max(1, w), max(1, h)), radius=radius))

    def text(
        name: str,
        content: str,
        x: int,
        y: int,
        w: int,
        size: int,
        *,
        title: bool = False,
        max_chars: int | None = None,
    ) -> str:
        limit = max_chars if max_chars is not None else max(2, w // size)
        value = _pure_clean_text(content, limit)
        if value and all(e.get("content") != value for e in elements):
            elements.append({
                "type": "text", "id": name, "content": value, "font_color": palette["text"],
                "x": x, "y": y, "width": w, "text_align": "center", "font_size": size,
                "font_family": heading if title else body,
                "font_weight": str(typography.weight if title else typography.body_weight),
            })
        return value

    surface, accent, secondary = (palette[k] for k in ("surface", "accent", "secondary"))
    text("scene_title", scene_title, edge, top, zone, title_size, title=True, max_chars=40)
    items = diagram.get("items") if isinstance(diagram.get("items"), list) else []
    labels = [str(item.get("label") or "") if isinstance(item, dict) else str(item) for item in items[:5]]
    step = max(3, round(scale_basis * 0.013))
    ornament = min(zone // 7, diagram_h // 2)
    if image_src:
        img_w = min(round(zone * 0.64), round(diagram_h * 1.65))
        elements.append({
            "type": "image",
            "id": f"sb_image_{idx}",
            "src": image_src,
            "x": cx - img_w // 2,
            "y": diagram_top,
            "width": img_w,
            "height": diagram_h,
            "border_radius": 14,
            "box_shadow": "0 12px 32px rgba(15,23,42,0.16)",
        })
    elif layout == "compare":
        gap = max(8, zone // 18)
        card = (zone - gap) // 2
        for i, color in enumerate((secondary, accent)):
            x = edge + i * (card + gap)
            shape(f"compare_panel_{i}", surface, x, diagram_top, card, diagram_h, step * 2)
            shape(f"compare_ink_{i}", color, x + card // 4, mid_y - step // 2, card // 2, step, step)
            if i < len(labels):
                text(f"compare_label_{i}", labels[i], x, mid_y + 2 * step, card, small)
    elif layout == "process":
        nodes = max(3, len(labels))
        col = zone // nodes
        shape("process_path", secondary, edge + col // 2, mid_y, col * (nodes - 1), step // 2, step)
        for i in range(nodes):
            x = edge + i * col
            shape(f"process_node_{i}", accent if i == nodes - 1 else surface,
                  x + (col - ornament) // 2, mid_y - ornament // 2, ornament, ornament, ornament // 2)
            if i < len(labels):
                text(f"process_label_{i}", labels[i], x, mid_y + ornament // 2 + step, col, small)
    elif layout == "data" and items and all(
        isinstance(item, dict) and isinstance(item.get("value"), (int, float))
        and 0 <= item["value"] < float("inf") for item in items[:5]
    ):
        bars = items[:5]
        peak = max((item["value"] for item in bars), default=1) or 1
        col = zone // len(bars)
        shape("chart_axis", secondary, edge, diagram_top + diagram_h, zone, step // 2)
        for i, item in enumerate(bars):
            x = edge + i * col
            bar = max(1, round(diagram_h * item["value"] / peak))
            shape(f"chart_bar_{i}", accent, x + col // 4, diagram_top + diagram_h - bar, col // 2, bar, step)
            text(f"chart_label_{i}", labels[i], x, diagram_top + diagram_h + step, col, small)
    elif layout == "data":
        # Without numbers from the storyboard, visualize the idea of a metric without inventing values.
        shape("metric_axis_x", secondary, cx - 2 * ornament, diagram_top + diagram_h, 4 * ornament, step)
        shape("metric_axis_y", secondary, cx - 2 * ornament, diagram_top, step, diagram_h)
        shape("metric_focus", accent, cx - ornament // 2, mid_y - ornament // 2,
              ornament, ornament, ornament // 2)
    else:
        shape("concept_field", surface, cx - diagram_h, diagram_top, 2 * diagram_h, diagram_h, diagram_h // 2)
        shape("concept_core", accent, cx - ornament // 2, mid_y - ornament // 2,
              ornament, ornament, ornament // 2)
        if layout == "orbit":
            for i, x in enumerate((cx - ornament, cx + ornament)):
                shape(f"orbit_satellite_{i}", secondary, x - step, mid_y - step,
                      step * 2, step * 2, step)

    caption = str(scene.get("narration") or scene.get("voiceover_script") or metaphor or "")
    if caption:
        caption_y = round(height * (0.73 if image_src else 0.68))
        caption_limit = 96 if image_src else max(2, zone // small)
        text("scene_context", caption, edge, caption_y, zone, small, max_chars=caption_limit)

    distance = round(width * 0.045)
    pan = {
        "pan_left": -distance, "pan_right": distance, "pan_follow": distance,
        "pan": distance, "parallax_pan": distance,
    }.get(camera, 0)
    zoom = {"push_in": 1.10, "zoom_focus": 1.12, "zoom_in": 1.12,
            "pull_out": 0.92, "zoom_out": 0.92}.get(camera, 1.0)
    shifts = {"left": (width, 0), "right": (-width, 0), "up": (0, height), "down": (0, -height)}
    dx, dy = shifts[direction] if kind == "push" else (0, 0)
    for element in elements:
        x, y = element["x"], element["y"]
        mx = x + element.get("width", 0) / 2
        my = y + element.get("height", element.get("font_size", 0)) / 2
        drift = pan if element["type"] != "text" or camera != "parallax_pan" else pan // 3
        el_zoom = zoom if zoom != 1.0 else (1.04 if element.get("type") == "image" else 1.0)
        el_start_scale = 0.96 if element.get("type") == "image" else 1.0
        el_settle = settle
        if element.get("id") == "scene_context" and image_src:
            el_settle = round(min(dur * 0.55, settle + 0.35), 3)
        element["keyframes"] = [
            {"time": 0.0, "translate_x": dx, "translate_y": dy + (14 if element.get("id") == "scene_context" and image_src else 0),
             "opacity": 1.0 if kind in {"cut", "wipe", "push"} and element.get("id") != "scene_context" else 0.0,
             "scale": el_start_scale, "easing": ease},
            {"time": el_settle, "translate_x": 0, "translate_y": 0, "opacity": 1.0, "scale": 1.0, "easing": ease},
            {"time": dur, "translate_x": round(drift + (mx - cx) * (el_zoom - 1)),
             "translate_y": round((my - height * 0.42) * (el_zoom - 1)), "opacity": 1.0, "scale": el_zoom},
        ]
    return _pure_mg("main", idx, width, height, dur, elements)


def _pure_build_accent_mg(
    bible: Any, scene: dict[str, Any], idx: int, width: int, height: int, dur: float
) -> dict[str, Any]:
    kind, seconds, direction = _pure_transition(scene, bible.motion, idx, dur)
    color = bible.palette["accent"]
    ease = _pure_easing(bible.motion.easing)
    # The rule also marks the scene entrance on hard cuts and stays above the story diagram.
    rule = _pure_rect("scene_rule", color, (width // 12, height // 18, width // 8, max(2, height // 110)),
                      keyframes=[{"time": 0.0, "scale_x": 0.2, "easing": ease},
                                 {"time": seconds, "scale_x": 1.0}, {"time": dur, "scale_x": 1.0}])
    elements = [rule]
    if kind == "wipe":
        axis = "translate_y" if direction in {"up", "down"} else "translate_x"
        distance = height if axis == "translate_y" else width
        offset = -distance if direction in {"left", "up"} else distance
        hide_t = round(min(dur, seconds + 0.05), 3)
        kfs_wipe = [
            {"time": 0.0, axis: 0, "opacity": 1.0, "easing": ease},
            {"time": seconds, axis: offset, "opacity": 0.0},
        ]
        if hide_t > seconds + 1e-4 and hide_t < dur - 1e-4:
            kfs_wipe.append({"time": hide_t, axis: offset, "opacity": 0.0})
        kfs_wipe.append({"time": dur, axis: offset, "opacity": 0.0})
        elements.append(_pure_rect("wipe_mask", bible.background_color, (0, 0, width, height), keyframes=kfs_wipe))
    elif kind == "fade":
        elements.append(_pure_rect("fade_mask", bible.background_color, (0, 0, width, height), keyframes=[
            {"time": 0.0, "opacity": 0.82, "easing": ease},
            {"time": seconds, "opacity": 0.0}, {"time": dur, "opacity": 0.0},
        ]))
    elif kind == "push":
        axis = "translate_y" if direction in {"up", "down"} else "translate_x"
        offset = height if axis == "translate_y" else width
        if direction in {"left", "up"}:
            offset = -offset
        box = (0, 0, width, max(2, height // 24)) if axis == "translate_y" else (0, 0, max(2, width // 24), height)
        elements.append(_pure_rect("push_edge", color, box, keyframes=[
            {"time": 0.0, axis: 0, "opacity": 0.9, "easing": ease},
            {"time": seconds, axis: offset, "opacity": 0.0},
            {"time": dur, axis: offset, "opacity": 0.0},
        ]))
    return _pure_mg("accent", idx, width, height, dur, elements)


class AnimationAgent(BaseAgent[AnimationInput, AnimationOutput]):
    """动画 Agent：解析 【文字动画】 / 【逻辑动画】 / 【过渡动画】 标记 → 修改时间线。

    文字动画：在文字轨创建/更新 text clip，添加完整 keyframes（入场+保持+出场）。
    逻辑动画：在动画轨创建独立 clip，将 diagram 参数存入 metadata 供 Render 使用。
    过渡动画：设置 clip 的 transition_in 字段，供 RenderService 使用 xfade filter。
    """

    agent_name = "animation_agent"

    #: 能力 → 优先工具（插件可用 capability 声明接管；插件工具通过 `BaseTool.supported_agents` 反向注入）
    capability_prefer: dict[str, tuple[str, ...]] = {}
    #: 仅列引擎层内置工具；插件工具（如 image_generate / pv_engine / text_*）由插件侧声明 `supported_agents` 动态并入。
    tool_whitelist: tuple[str, ...] = (
        "list_animations", "describe_llm_mg",
        "preview_animation_clip",
    )

    def _text_anim_defs(self) -> list[Any]:
        """当前已注册的文字动画（实时；插件增删立即生效）。"""
        try:
            from clipwright.animation.registry import AnimationRegistry, AnimationType

            return list(AnimationRegistry.list(AnimationType.TEXT))
        except Exception:  # noqa: BLE001 — 注册表不可用时退回 catalog
            return []

    def _anim_properties(self, anim_id: str) -> set[str]:
        """该动画全部关键帧里出现过的属性名（判断"是不是逐字/淡入"的语义依据）。"""
        for anim in self._text_anim_defs():
            if str(getattr(anim, "animation_id", "")) != anim_id:
                continue
            props: set[str] = set()
            for kf in getattr(anim, "keyframes", []) or []:
                props |= set(getattr(kf, "properties", {}) or {})
            return props
        return set()

    def _default_text_anim_id(self) -> str:
        """默认文字动画：取"有 opacity 曲线"的第一个，再退第一个，最后才用历史默认值。"""
        defs = self._text_anim_defs()
        for anim in defs:
            if "opacity" in self._anim_properties(str(getattr(anim, "animation_id", ""))):
                return str(anim.animation_id)
        if defs:
            return str(getattr(defs[0], "animation_id", "text_fade_in"))
        return "text_fade_in"

    async def _fetch_url(self, url: str, *, title: str = "",
                         max_chars: int = 1500) -> dict[str, Any] | None:
        """用 `web_fetch` 抓一个 URL（统一入口）：网页出正文、图片/视频落盘给 local_path。

        为什么动画阶段需要它（2026-10-31 用户问"动画能不能联网拿实时信息/图片"）：
        旧实现只 `WebSearchService.search()` 取 3 条摘要——**不抓正文、不落素材**，
        而且 `_ingest_web_media` 还是靠"搜索结果的 URL 以 .jpg/.mp4 结尾"来筛图；
        DeepSeek/bocha 返回的都是网页链接，这个后缀过滤恒为空 → 动画阶段永远拿不到图。

        返回 `web_fetch` 的 output dict（`kind`/`content`/`local_path`/`license`…），
        任何失败返回 None（不阻断动画生成）。
        """
        # 只走能力面：`web_fetch` 由工具/插件提供；缺能力时如实返回 None 并留日志。
        # 旧实现在异常时直接调 `WebFetchService().probe()` —— 那等于绕开插件层把服务
        # 当后门用，插件被卸载/替换时行为不一致（用户 2026-11-02 指出）。
        try:
            res = await self.call_tool(
                "web_fetch",
                url=url,
                max_chars=max_chars,
                workspace_root=str(getattr(self, "_ws_root", "") or ""),
                title=title,
            )
        except Exception as exc:  # noqa: BLE001 — 能力缺失/工具面不可用
            logger.info("AnimationAgent: web_fetch 能力不可用（%s），跳过该 URL", exc)
            return None
        status = str(getattr(res, "status", "") or "")
        payload = getattr(res, "output", None) or {}
        if status not in ("success", "ok") or not isinstance(payload, dict):
            return None
        return payload

    async def _ingest_web_media(self, context: Any, *, topic: str) -> int:
        """把**真实图片/视频**落进 `materials/web/` 并进图片语义索引。

        2026-11-02 架构收口（用户指出）：这里只做**编排与记账**，
        具体能力全部来自工具/插件层——
        - 抓页面抽图（HTML 解析 / 懒加载 / og:image / 落盘）→ 能力 `web_images`；
        - 单条 URL 抓取与落盘（robots/SSRF/大小限制）→ 能力 `web_fetch`；
        - 检索 → 能力 `web_search`。
        旧实现在 agent 里自带 `_raw_html` / `_extract_image_urls` / `_take` 三件套，
        并在工具缺失时直接调 `WebFetchService` / `WebSearchService` 当后门——
        等于把能力钉死在 agent 里，插件装卸都不生效。

        两条来源按顺序试，先便宜后昂贵：素材源直链 → 联网（搜索→`web_images` 落盘）。
        预算 3 项；任何一步失败都不阻断动画生成。
        """
        try:
            from clipwright.config import settings
            if not bool(getattr(settings, "web_assets_ingest", True)):
                return 0
        except Exception:  # noqa: BLE001
            pass
        extra = dict(getattr(context, "extra_params", None) or {})
        root = str(extra.get("workspace_root") or "")
        if not root or not topic.strip():
            return 0
        self._ws_root = root
        added = 0
        budget = 3

        def _record(path: str, asset_url: str, title: str, license_hint: str = "") -> None:
            """只记账（素材已经由能力层落盘）。"""
            self._image_index.append({
                "path": path,
                "tags": [topic[:60]],
                "description": title or "联网素材",
                "source": asset_url,
                "license": license_hint or "",
            })

        async def _take(asset_url: str, title: str) -> bool:
            """单个媒体 URL → 让 `web_fetch` 负责抓取与落盘，这里只记索引。"""
            payload = await self._fetch_url(asset_url, title=title, max_chars=2000)
            if not payload:
                return False
            local = str(payload.get("local_path") or "")
            kind = str(payload.get("kind") or "")
            if not local or kind not in ("image", "video"):
                return False
            # 太小的图是 logo/图标/1x1 占位，进动画只会糊成一块（实测 2.9KB 就是站标）
            if kind == "image" and int(payload.get("bytes") or 0) < 8000:
                logger.info("AnimationAgent: 跳过过小的联网图片 %s（%sB）",
                            os.path.basename(local), payload.get("bytes"))
                return False
            _record(local, asset_url, title, str(payload.get("license") or ""))
            return True

        try:
            # ① 素材源优先：直链媒体，省掉"抓网页再抽图"
            try:
                from clipwright.material import MaterialRegistry

                hits = await MaterialRegistry.search(
                    topic[:80], top_k_per_source=6, media_type="image")
                for hit in (hits or [])[:8]:
                    if added >= budget:
                        break
                    asset = getattr(hit, "asset", None)
                    if asset is None:
                        continue
                    url = str(getattr(asset, "url", "") or getattr(asset, "local_path", ""))
                    if url.startswith("http") and await _take(url, str(getattr(asset, "title", ""))):
                        added += 1
            except Exception as exc:  # noqa: BLE001 — 素材源不可用就走联网
                logger.info("AnimationAgent: 素材源检索不可用（%s），改走联网", exc)

            if added >= budget:
                logger.info("AnimationAgent: 联网素材入库 %d 项（素材源直链）", added)
                return added

            # ② 联网兜底：搜索 → 网页 → 交给 `web_images`（抽图 + 落盘）
            results: list[dict[str, Any]] = []
            try:
                found = await self.call_tool("web_search", query=topic[:120], max_results=6)
                payload = getattr(found, "output", None) or {}
                if isinstance(payload, dict):
                    results = list(payload.get("results") or [])
            except Exception as exc:  # noqa: BLE001 — 能力缺失就是没有素材源
                logger.info("AnimationAgent: web_search 能力不可用（%s）", exc)
            if not results:
                logger.info("AnimationAgent: 联网素材化跳过（搜索无结果/能力不可用）")
                return added

            media_urls: list[tuple[str, str]] = []
            page_urls: list[tuple[str, str]] = []
            for item in results[:6]:
                url = str(item.get("url") or "")
                title = str(item.get("title") or "")
                if not url.startswith(("http://", "https://")):
                    continue
                if url.lower().split("?")[0].endswith(
                        (".jpg", ".jpeg", ".png", ".webp", ".mp4", ".webm")):
                    media_urls.append((url, title))
                else:
                    page_urls.append((url, title))

            for url, title in media_urls:
                if added >= budget:
                    break
                if await _take(url, title):
                    added += 1

            pages = page_urls[:2]
            for url, title in pages:
                if added >= budget:
                    break
                try:
                    res = await self.call_tool(
                        "web_images",
                        url=url,
                        max_images=max(1, budget - added),
                        download=True,
                        title=f"{title}-图" if title else "联网图片",
                        workspace_root=root,
                    )
                except Exception as exc:  # noqa: BLE001 — 能力缺失/单页失败跳过
                    logger.info("AnimationAgent: web_images 能力不可用（%s），跳过 %s", exc, url)
                    continue
                out = getattr(res, "output", None) or {}
                if str(getattr(res, "status", "") or "") not in ("success", "ok") \
                        or not isinstance(out, dict):
                    continue
                for item in (out.get("saved") or []):
                    if added >= budget:
                        break
                    local = str(item.get("path") or "")
                    if not local:
                        continue
                    _record(local, str(item.get("url") or ""),
                            f"{title}-图", str(item.get("license") or ""))
                    added += 1

            logger.info("AnimationAgent: 联网素材入库 %d 项（候选媒体 %d / 网页 %d）",
                        added, len(media_urls), len(pages))
            return added
        except Exception as exc:  # noqa: BLE001 — 联网素材化失败不影响动画
            logger.warning("AnimationAgent: _ingest_web_media 失败: %s", exc)
            return added

    @staticmethod
    def _ai_image_forbidden(input_data: Any, context: Any) -> bool:
        """检查用户/简报/配置是否明确禁止 AI 生图。"""
        extra = dict(getattr(context, "extra_params", None) or {})
        if extra.get("allow_ai_image") is False or extra.get("forbid_ai_image") is True:
            return True
        brief = getattr(input_data, "creative_brief", None) or {}
        if isinstance(brief, dict):
            mat_req = brief.get("material_requirements") or {}
            text_blob = " ".join(
                str(v or "")
                for v in (
                    mat_req.get("preference") if isinstance(mat_req, dict) else "",
                    mat_req.get("source") if isinstance(mat_req, dict) else "",
                    brief.get("notes") or "",
                    brief.get("constraints") or "",
                )
            ).lower()
            for marker in ("禁止生图", "禁止ai生图", "不生图", "不用ai生图", "不做ai生图", "no ai image"):
                if marker in text_blob:
                    return True
        return False

    def _resolve_image_gen_kwargs(self, context: Any = None) -> dict[str, str]:
        extra = dict(getattr(context, "extra_params", None) or {}) if context is not None else {}
        ws_root = str(extra.get("workspace_root") or getattr(self, "_ws_root", "") or "").strip()
        project_id = str(
            (getattr(context, "project_id", "") if context is not None else "")
            or extra.get("project_id")
            or ""
        ).strip()
        task_id = str(
            extra.get("task_id")
            or (getattr(context, "pipeline_id", "") if context is not None else "")
            or ""
        ).strip()
        out: dict[str, str] = {}
        if ws_root:
            out["workspace_root"] = ws_root
        if project_id:
            out["project_id"] = project_id
        if task_id:
            out["task_id"] = task_id
        return out

    def _record_generated_image_entry(
        self,
        item: dict[str, Any],
        *,
        prompt: str,
        workspace_root: str = "",
        tags: list[str] | None = None,
    ) -> dict[str, Any] | None:
        from pathlib import Path

        if not isinstance(item, dict) or not item.get("ok"):
            return None
        rel_path = str(item.get("rel_path") or "").strip()
        abs_path = str(item.get("abs_path") or "").strip()
        ws = str(item.get("workspace") or workspace_root or "").strip()
        if not abs_path and rel_path and ws:
            abs_path = str((Path(ws) / rel_path).resolve())
        local_path = abs_path or rel_path
        if not local_path:
            return None

        entry = {
            "path": local_path,
            "rel_path": rel_path,
            "tags": list(tags or [prompt[:60], "ai_generated"]),
            "description": (prompt or "AI 生成配图")[:120],
            "source": "image_generate",
            "provider": str(item.get("provider") or ""),
            "model": str(item.get("model") or ""),
            "license": "generated",
        }
        if not hasattr(self, "_image_index") or self._image_index is None:
            self._image_index = []
        if not any(str(x.get("path") or "") == local_path for x in self._image_index):
            self._image_index.append(entry)
        return entry

    async def generate_image_asset(
        self,
        prompt: str,
        *,
        context: Any = None,
        size: str = "",
        model: str = "",
        source_id: str = "",
        seed: int | None = None,
        tags: list[str] | None = None,
    ) -> dict[str, Any] | None:
        """通过语义能力 `image_generate` 为动画生成单张插画/背景图并并入 `_image_index`。"""
        clean_prompt = str(prompt or "").strip()
        if not clean_prompt:
            return None
        kwargs: dict[str, Any] = {"prompt": clean_prompt}
        if size:
            kwargs["size"] = size
        if model:
            kwargs["model"] = model
        if source_id:
            kwargs["source_id"] = source_id
        if seed is not None:
            kwargs["seed"] = seed
        ws_kwargs = self._resolve_image_gen_kwargs(context)
        kwargs.update(ws_kwargs)

        res = await self.call_tool("image_generate", **kwargs)
        status = str(getattr(res, "status", "")).lower()
        if status.endswith("not_found"):
            logger.debug("AnimationAgent: image_generate 能力不可用，跳过 AI 生图")
            return None
        if not status.endswith("success") or not isinstance(getattr(res, "output", None), dict):
            logger.warning("AnimationAgent: image_generate 调用失败: %s", getattr(res, "error", ""))
            return None
        return self._record_generated_image_entry(
            res.output,
            prompt=clean_prompt,
            workspace_root=ws_kwargs.get("workspace_root", ""),
            tags=tags,
        )

    async def generate_image_assets_batch(
        self,
        prompts: list[str],
        *,
        context: Any = None,
        size: str = "",
        model: str = "",
        source_id: str = "",
        concurrency: int = 2,
    ) -> list[dict[str, Any]]:
        """通过语义能力 `image_generate_batch` 批量为动画生成插画并并入 `_image_index`。"""
        clean_prompts = [str(p or "").strip() for p in (prompts or []) if str(p or "").strip()]
        if not clean_prompts:
            return []
        kwargs: dict[str, Any] = {"prompts": clean_prompts[:20], "concurrency": max(1, min(int(concurrency), 4))}
        if size:
            kwargs["size"] = size
        if model:
            kwargs["model"] = model
        if source_id:
            kwargs["source_id"] = source_id
        ws_kwargs = self._resolve_image_gen_kwargs(context)
        kwargs.update(ws_kwargs)

        res = await self.call_tool("image_generate_batch", **kwargs)
        status = str(getattr(res, "status", "")).lower()
        if status.endswith("not_found"):
            logger.debug("AnimationAgent: image_generate_batch 能力不可用，跳过批量 AI 生图")
            return []
        out = getattr(res, "output", None)
        if not status.endswith("success") or not isinstance(out, dict):
            logger.warning("AnimationAgent: image_generate_batch 调用失败: %s", getattr(res, "error", ""))
            return []
        ws_root = str(out.get("workspace") or ws_kwargs.get("workspace_root") or "")
        entries: list[dict[str, Any]] = []
        for idx, item in enumerate(out.get("items") or []):
            p_text = clean_prompts[idx] if idx < len(clean_prompts) else ""
            entry = self._record_generated_image_entry(item, prompt=p_text, workspace_root=ws_root)
            if entry is not None:
                entries.append(entry)
        return entries

    async def _ingest_ai_images(
        self,
        context: Any,
        input_data: Any,
        *,
        topic: str,
        budget: int = 2,
    ) -> int:
        """动画阶段 AI 生图补齐（仅走能力 `image_generate`，遵守不变量 #11/#19）。

        仅在满足以下条件之一时触发：
        1. 场景/骨架显式指定了 `ai_image_prompt` / `image_prompt`；或
        2. 素材库检索与联网素材入库后 `_image_index` 仍为空且存在有效主题。
        预算上限默认 2 张；缺插件/未配图像源/被用户禁止生图时优雅跳过。
        """
        if budget <= 0 or self._ai_image_forbidden(input_data, context):
            return 0
        ws_kwargs = self._resolve_image_gen_kwargs(context)
        if not ws_kwargs.get("workspace_root") and not ws_kwargs.get("project_id"):
            return 0
        if self.resolve_tool("image_generate") is None:
            return 0

        prompts: list[tuple[str, list[str]]] = []
        skeleton = getattr(input_data, "script_skeleton", None) or {}
        scenes = skeleton.get("scenes") if isinstance(skeleton, dict) else []
        for sc in (scenes or []):
            if not isinstance(sc, dict):
                continue
            explicit = str(sc.get("ai_image_prompt") or sc.get("image_prompt") or "").strip()
            if explicit:
                title = str(sc.get("title") or topic or "").strip()
                prompts.append((explicit, [title[:60], "ai_generated"] if title else ["ai_generated"]))
                if len(prompts) >= budget:
                    break

        if not prompts and not getattr(self, "_image_index", None) and topic.strip():
            style_hint = ""
            if getattr(self, "_visual_ctx", None) is not None:
                try:
                    style_hint = str(self._visual_ctx.animation_style_hint() or "").strip()
                except Exception:  # noqa: BLE001
                    style_hint = ""
            prompt = f"{topic.strip()[:120]}，适合动态信息图与视频动画背景的无文字高清视觉插图"
            if style_hint:
                prompt += f"，视觉风格：{style_hint[:100]}"
            prompts.append((prompt, [topic[:60], "ai_generated"]))

        added = 0
        for prompt_text, tags in prompts[:budget]:
            entry = await self.generate_image_asset(prompt_text, context=context, tags=tags)
            if entry is not None:
                added += 1
            elif self.resolve_tool("image_generate") is None:
                break
        return added

    def _is_typewriter_like(self, anim_id: str) -> bool:
        """是否逐字出现：按关键帧属性 ``char_progress`` 判定，不再写死 id 白名单。"""
        return "char_progress" in self._anim_properties(anim_id)

    def __init__(self) -> None:
        super().__init__()
        self._catalog = AnimationCatalog()
        self._mg_category_context: dict = {}  # 视频类型（category）特征数据
        # 时间线分辨率/帧率（execute() 中从 Timeline 读取，供 MG 渲染器动态解析）
        self._tl_width = 1920
        self._tl_height = 1080
        self._tl_fps = 30.0
        # 图片素材库语义索引 {path, tags, description} — execute() 中构建，
        # 供 mg_dynamic 生成 prompt 让 LLM 主动选择语义匹配图片（防 📡→石墨烯 类错配）
        self._image_index: list[dict[str, Any]] = []
        #: 当前项目 id（用于逐段落盘：每完成一个动画就写回项目时间线，
        #: 让编辑器动画轴增量出现，而不是等整个阶段结束）
        self._project_id: str = ""
        #: 生成失败、需要主 Agent 重新派发 animation 的片段
        self._failed_animations: list[dict[str, Any]] = []
        #: 主 Agent 按失败片段重派时只重跑这些 clip（其余沿用已有动画轨）
        self._retry_clip_ids: set[str] = set()
        #: M4/B4.7：口播节拍 + 字幕带 + 人物安全区上下文（每次 execute 重新装配）
        self._composition_context: dict[str, Any] = {}

    # ── M4/B4.7：口播节拍 / 字幕带 / 主体安全区上下文装配 ─────────────

    @staticmethod
    def _find_subject_detect_target(
        timeline: Any, workspace_root: str = ""
    ) -> dict[str, Any] | None:
        """从时间线找第一个可做主体检测的视频片段（不直接 import CV）。"""
        for track in (getattr(timeline, "tracks", None) or []):
            tkind = str(getattr(track, "kind", "") or "").strip().lower()
            if tkind not in ("video", "image"):
                continue
            for clip in (getattr(track, "clips", None) or []):
                if getattr(clip, "enabled", True) is False:
                    continue
                meta = getattr(clip, "metadata", None) or {}
                raw_src = (
                    getattr(clip, "source_path", None)
                    or meta.get("local_path")
                    or meta.get("source_path")
                    or getattr(clip, "asset_id", "")
                )
                src = str(raw_src or "").strip()
                if not src or src.startswith(("http://", "https://")):
                    continue
                try:
                    offset = float(getattr(clip, "source_offset_sec", 0.0) or 0.0)
                    dur = float(getattr(clip, "duration_sec", 0.0) or 0.0)
                except (TypeError, ValueError):
                    offset, dur = 0.0, 0.0
                return {
                    "clip_id": str(getattr(clip, "id", "") or ""),
                    "video_path": src,
                    "workspace_root": str(workspace_root or ""),
                    "start_sec": round(max(0.0, offset), 3),
                    "end_sec": round(max(0.05, offset + max(0.1, dur)), 3),
                }
        return None

    @staticmethod
    def _find_subject_detect_targets(
        timeline: Any, workspace_root: str = ""
    ) -> list[dict[str, Any]]:
        """Collect enabled media clips that need independent subject windows."""
        targets: list[dict[str, Any]] = []
        for track in (getattr(timeline, "tracks", None) or []):
            tkind = str(getattr(track, "kind", "") or "").strip().lower()
            if tkind not in ("video", "image"):
                continue
            for clip in (getattr(track, "clips", None) or []):
                if getattr(clip, "enabled", True) is False:
                    continue
                meta = getattr(clip, "metadata", None) or {}
                if meta.get("storyboard_anchor"):
                    continue
                raw_src = (
                    getattr(clip, "source_path", None)
                    or meta.get("local_path")
                    or meta.get("source_path")
                    or getattr(clip, "asset_id", "")
                )
                src = str(raw_src or "").strip()
                if not src or src.startswith(("http://", "https://", "data:")):
                    continue
                try:
                    offset = float(getattr(clip, "source_offset_sec", 0.0) or 0.0)
                    dur = float(getattr(clip, "duration_sec", 0.0) or 0.0)
                    timeline_start = float(getattr(clip, "start_sec", 0.0) or 0.0)
                except (TypeError, ValueError):
                    offset, dur, timeline_start = 0.0, 0.0, 0.0
                targets.append({
                    "clip_id": str(getattr(clip, "id", "") or ""),
                    "video_path": src,
                    "workspace_root": str(workspace_root or ""),
                    "start_sec": round(max(0.0, offset), 3),
                    "end_sec": round(max(0.05, offset + max(0.1, dur)), 3),
                    "source_offset_sec": offset,
                    "duration_sec": dur,
                    "timeline_start_sec": timeline_start,
                    "timeline_end_sec": timeline_start + max(0.1, dur),
                })
        return targets

    async def _assemble_composition_context(
        self, timeline: Any, context: Any = None, input_data: Any = None
    ) -> dict[str, Any]:
        """Assemble speech timing, dynamic caption band and one subject window per clip."""
        from clipwright.animation.speech_beats import (
            caption_band_from_timeline,
            extract_speech_context,
        )

        try:
            speech = extract_speech_context(timeline)
        except Exception as exc:  # noqa: BLE001 — speech extraction is auxiliary
            logger.info("AnimationAgent: speech context 提取失败（跳过）: %s", exc)
            speech = {
                "beats": [], "triggers": [],
                "caption_band": caption_band_from_timeline(None),
                "caption_height_px": 0.0, "caption_y": 0.0,
                "speech_beat_count": 0, "emphasis_beat_count": 0,
                "beats_per_sec": 0.0, "duration_sec": 0.0,
                "caption_track_kind": "",
            }
        empty_subject: dict[str, Any] = {
            "available": False,
            "reason": "no_video_source",
            "provider": "",
            "subject_anchor": "none",
            "safe_zones": {},
            "recommended_avoid_boxes": [],
            "segments": [],
        }
        ws_root = str(
            getattr(self, "_workspace_root", "")
            or ((getattr(context, "extra_params", None) or {}).get("workspace_root") if context is not None else "")
            or ""
        )
        clip_contexts: dict[str, dict[str, Any]] = {}
        top_subject = dict(empty_subject)
        for target in self._find_subject_detect_targets(timeline, ws_root):
            entry: dict[str, Any] = {
                **empty_subject,
                "reason": "capability_unavailable",
                "clip_id": target["clip_id"],
                "video_path": target["video_path"],
                "start_sec": target["start_sec"],
                "end_sec": target["end_sec"],
                "timeline_start_sec": target["timeline_start_sec"],
                "timeline_end_sec": target["timeline_end_sec"],
            }
            try:
                kwargs: dict[str, Any] = {
                    "video_path": target["video_path"],
                    "start_sec": target["start_sec"],
                    "end_sec": target["end_sec"],
                    "hints": {"clip_id": target["clip_id"]},
                }
                if ws_root:
                    kwargs["workspace_root"] = ws_root
                res = await self.call_tool("frame_subject_detect", **kwargs)
                status = str(getattr(res, "status", "") or "").rsplit(".", 1)[-1].lower()
                out = getattr(res, "output", None) or {}
                if status in ("success", "ok") and isinstance(out, dict):
                    entry.update({
                        "available": bool(out.get("available", True)),
                        "reason": str(out.get("reason") or ""),
                        "provider": str(out.get("provider") or ""),
                        "subject_anchor": str(out.get("subject_anchor") or "none"),
                        "safe_zones": dict(out.get("safe_zones") or {}) if isinstance(out.get("safe_zones"), dict) else {},
                        "recommended_avoid_boxes": list(out.get("recommended_avoid_boxes") or []) if isinstance(out.get("recommended_avoid_boxes"), list) else [],
                        "segments": list(out.get("segments") or []) if isinstance(out.get("segments"), list) else [],
                    })
                    for _key in ("provider_id", "model", "detector_signature", "clips"):
                        if _key in out:
                            entry[_key] = out[_key]
                elif status == "not_found":
                    entry["reason"] = "capability_unavailable"
                else:
                    entry["reason"] = str(getattr(res, "error", "") or status or "subject_detect_failed")[:200]
            except Exception as exc:  # noqa: BLE001 — detector errors are first-class degraded state
                entry["reason"] = f"error: {exc}"[:200]
            clip_contexts[target["clip_id"]] = entry
            if top_subject.get("reason") == "no_video_source":
                top_subject = entry
        return {
            **speech,
            "subject_detection": top_subject,
            "clips": clip_contexts,
            "subject_anchor": str(top_subject.get("subject_anchor") or "none"),
            "safe_zones": top_subject.get("safe_zones") or {},
            "recommended_avoid_boxes": top_subject.get("recommended_avoid_boxes") or [],
            "available_composition_modes": [
                "sidebar_companion",
                "smooth_pan_split_screen",
                "shoulder_floating_card",
                "brief_fullscreen_cutout",
            ],
            "autonomous": True,
        }

    @staticmethod
    def _has_meaningful_composition_context(comp: Any) -> bool:
        if not isinstance(comp, dict) or not comp:
            return False
        band = comp.get("caption_band") if isinstance(comp.get("caption_band"), dict) else {}
        subj = (
            comp.get("subject_detection")
            if isinstance(comp.get("subject_detection"), dict) else {}
        )
        return bool(
            comp.get("speech_beat_count")
            or comp.get("beats")
            or band.get("present")
            or subj.get("available")
            or comp.get("recommended_avoid_boxes")
        )

    @staticmethod
    def _visual_gate_enabled() -> bool:
        return os.environ.get("CLIPWRIGHT_ANIMATION_VISUAL_GATE", "1").strip().lower() not in (
            "0", "false", "no", "off",
        )

    @staticmethod
    def _visual_judge_mode() -> str:
        raw = os.environ.get("CLIPWRIGHT_VISUAL_JUDGE_MODE", "").strip().lower()
        if not raw:
            try:
                import yaml
                cfg_path = Path(__file__).resolve().parents[1] / "animation" / "mg" / "config.yaml"
                loaded = yaml.safe_load(cfg_path.read_text(encoding="utf-8")) or {}
                raw = str((loaded.get("visual_judge") or {}).get("mode") or "fast_deterministic").strip().lower()
            except Exception:
                raw = "fast_deterministic"
        return "full_vlm" if raw in ("full_vlm", "full", "vlm", "vision") else "fast_deterministic"

    def _resolve_clip_source_path(self, clip: Any) -> str:
        meta = getattr(clip, "metadata", None) or {}
        if meta.get("storyboard_anchor"):
            return ""
        raw = (
            getattr(clip, "source_path", None)
            or meta.get("local_path")
            or meta.get("source_path")
            or getattr(clip, "asset_id", "")
        )
        source = str(raw or "").strip()
        if not source or source.startswith(("http://", "https://", "data:")):
            return ""
        path = Path(source)
        if not path.is_absolute():
            root = str(getattr(self, "_ws_root", "") or getattr(self, "_workspace_root", "") or "")
            if root:
                try:
                    from clipwright.security import safe_join
                    path = safe_join(Path(root), source)
                except Exception:
                    return ""
        try:
            return str(path.resolve()) if path.is_file() else ""
        except OSError:
            return ""

    async def _clip_background_context(self, clip: Any, duration: float) -> dict[str, Any]:
        """Sample the source window for this animation clip and align times to local zero."""
        source = self._resolve_clip_source_path(clip)
        existing = getattr(self, "_background_context", {}) or {}
        if not source:
            frames = [
                dict(item) for item in (existing.get("frames") or [])
                if isinstance(item, dict) and item.get("path")
                and isinstance(item.get("time_sec", item.get("time")), (int, float))
            ]
            if frames:
                return {
                    "background_frames": frames,
                    "background_required": False,
                    "dominant_colors": existing.get("dominant_colors") or [],
                    "luminance": existing.get("luminance"),
                }
            return {}
        offset = float(getattr(clip, "source_offset_sec", 0.0) or 0.0)
        win_dur = max(0.1, float(duration or 0.0))
        out: dict[str, Any] = {
            "background_video": source,
            "background_start_sec": offset,
            "background_end_sec": offset + win_dur,
            "background_required": True,
        }
        try:
            res = await self.call_tool(
                "frame_context_sample", video_path=source, start_sec=offset,
                end_sec=offset + win_dur, workspace_root=str(getattr(self, "_ws_root", "") or ""),
            )
            payload = getattr(res, "output", None) or {}
            status = str(getattr(res, "status", "") or "").rsplit(".", 1)[-1].lower()
            if status in ("success", "ok") and isinstance(payload, dict):
                details = [item for item in (payload.get("frames_detail") or []) if isinstance(item, dict)]
                local_frames = []
                for item in details:
                    path_value = str(item.get("path") or "").strip()
                    t = item.get("time_sec", item.get("time"))
                    if path_value and isinstance(t, (int, float)):
                        local_frames.append({
                            "path": path_value,
                            "time_sec": round(max(0.0, min(win_dur, float(t) - offset)), 4),
                        })
                if local_frames:
                    out["background_frames"] = local_frames
                if payload.get("dominant_colors"):
                    out["dominant_colors"] = payload["dominant_colors"]
                if payload.get("luminance") is not None:
                    out["luminance"] = payload["luminance"]
        except Exception as exc:  # noqa: BLE001 — capture can still sample the video directly
            logger.debug("AnimationAgent: clip background sampling skipped: %s", exc)
        return out

    def _composition_scene_context_fields(
        self, clip: Any = None, duration_s: float | None = None,
    ) -> dict[str, Any]:
        comp = getattr(self, "_composition_context", None)
        if not self._has_meaningful_composition_context(comp):
            return {}
        clips = comp.get("clips") if isinstance(comp.get("clips"), dict) else {}
        clip_id = str(getattr(clip, "id", "") or "")
        entry = clips.get(clip_id) if clip_id else None
        subject = entry if isinstance(entry, dict) else (comp.get("subject_detection") or {})
        clip_start = start = None
        clip_end = None
        if clip is not None:
            try:
                start = float(getattr(clip, "start_sec", 0.0) or 0.0)
                dur = duration_s if duration_s is not None else getattr(clip, "duration_sec", 0.0)
                clip_start = start
                clip_end = start + float(dur or 0.0)
            except (TypeError, ValueError):
                start = clip_start = clip_end = None

        beats = list(comp.get("beats") or [])
        if clip is not None and start is not None and clip_end is not None:
            local_beats: list[dict[str, Any]] = []
            for beat in beats:
                if not isinstance(beat, dict):
                    continue
                try:
                    trig = float(beat.get("trigger_sec", beat.get("time_sec", beat.get("at_sec", 0.0))))
                except (TypeError, ValueError):
                    continue
                if trig < start - 1e-6 or trig > clip_end + 1e-6:
                    continue
                local = trig - start
                item = dict(beat)
                item["trigger_sec"] = round(max(0.0, local), 6)
                item["time_sec"] = item["trigger_sec"]
                item["at_sec"] = item["trigger_sec"]
                if item.get("exit_sec") is not None:
                    try:
                        item["exit_sec"] = round(
                            min(float(dur or 0.0), max(0.05, float(item["exit_sec"]) - start)), 6
                        )
                    except (TypeError, ValueError):
                        pass
                local_beats.append(item)
            beats = local_beats

        raw_band = dict(comp.get("caption_band") or {})
        band = raw_band
        if clip is not None and start is not None and clip_end is not None and raw_band.get("present"):
            clip_bands = [
                b for b in (raw_band.get("clips") or [])
                if isinstance(b, dict)
                and float(b.get("start_sec", 0.0) or 0.0) < clip_end - 1e-6
                and float(b.get("end_sec", 0.0) or 0.0) > start + 1e-6
            ]
            if clip_bands:
                dominant = max(clip_bands, key=lambda b: (float(b.get("height_px", 0.0)), -float(b.get("y", 0.0))))
                top = min(float(b.get("y", 0.0)) for b in clip_bands)
                bottom = max(float(b.get("bottom", 0.0)) for b in clip_bands)
                band = {
                    **raw_band,
                    "present": True,
                    "position": dominant.get("position", "bottom"),
                    "y": dominant.get("y", 0.0),
                    "height": dominant.get("height", 0.0),
                    "height_px": dominant.get("height_px", 0.0),
                    "top": top,
                    "bottom": bottom,
                    "windows": [
                        {
                            **w,
                            "start_sec": round(max(0.0, float(w.get("start_sec", 0.0)) - start), 6),
                            "end_sec": round(max(0.0, float(w.get("end_sec", 0.0)) - start), 6),
                        }
                        for w in (raw_band.get("windows") or [])
                        if isinstance(w, dict)
                        and float(w.get("end_sec", 0.0) or 0.0) > start + 1e-6
                        and float(w.get("start_sec", 0.0) or 0.0) < clip_end - 1e-6
                    ],
                }
            else:
                band = {**raw_band, "present": False, "height": 0.0, "height_px": 0.0, "windows": []}

        avoid = list(subject.get("recommended_avoid_boxes") or [])
        if band.get("present") and band.get("bottom", 0.0) > band.get("top", 0.0):
            cap_box = {
                "x": 0.0, "y": round(float(band.get("top", 0.0)), 4), "w": 1.0,
                "h": round(float(band["bottom"]) - float(band.get("top", 0.0)), 4),
                "label": "caption_band",
            }
            if all(item.get("label") != "caption_band" for item in avoid if isinstance(item, dict)):
                avoid.append(cap_box)
        out = {
            "speech_beats": list(beats),
            "caption_band": band,
            "subject_anchor": str(subject.get("subject_anchor") or "none"),
            "safe_zones": dict(subject.get("safe_zones") or {}),
            "recommended_avoid_boxes": avoid,
            "layout_avoid_boxes": avoid,
            "subject_detection": subject,
            "composition_context": comp,
        }
        if clip_id:
            out["clip_id"] = clip_id
        return out

    @staticmethod
    def _format_composition_context_prompt(comp: Any, clip_id: str = "") -> str:
        """压缩为可注入 LLM prompt 的自主构图上下文（无有效数据返回空串）。"""
        if not isinstance(comp, dict) or not AnimationAgent._has_meaningful_composition_context(comp):
            return ""
        lines: list[str] = ["## 自主构图与口播节拍上下文（M4）"]
        clips = comp.get("clips") if isinstance(comp.get("clips"), dict) else {}
        active = clips.get(str(clip_id or ""))
        if isinstance(active, dict) and active:
            subj = active
            avoid = active.get("recommended_avoid_boxes") or []
            zones = active.get("safe_zones") or {}
            anchor = active.get("subject_anchor", "none")
        else:
            subj = comp.get("subject_detection") if isinstance(comp.get("subject_detection"), dict) else {}
            avoid = comp.get("recommended_avoid_boxes") or []
            zones = comp.get("safe_zones") or {}
            anchor = comp.get("subject_anchor", "none")
        if subj.get("available") or avoid:
            lines.append(
                f"- 人物位置/锚点 subject_anchor={anchor}"
                + (f"；provider={subj.get('provider')}" if subj.get("provider") else "")
            )
            if avoid:
                lines.append(
                    "- 推荐避让框 recommended_avoid_boxes: "
                    + json.dumps(avoid[:8], ensure_ascii=False)[:600]
                )
            if zones:
                lines.append(
                    "- 安全区 safe_zones: " + json.dumps(zones, ensure_ascii=False)[:400]
                )
        band = comp.get("caption_band") if isinstance(comp.get("caption_band"), dict) else {}
        if band.get("present") or band.get("height_px"):
            lines.append(
                "- 动态字幕带 caption_band: "
                f"y={band.get('y')}, height={band.get('height')}, "
                f"height_px={band.get('height_px')}（动效与人物构图不得遮挡）"
            )
        beats = comp.get("beats") or []
        beats_per_sec = comp.get("beats_per_sec", 0.0)
        if isinstance(active, dict) and active:
            try:
                clip_start = float(active.get("timeline_start_sec"))
                clip_end = float(active.get("timeline_end_sec"))
            except (TypeError, ValueError):
                clip_start = clip_end = None
            if clip_start is not None and clip_end is not None and clip_end > clip_start:
                local_beats: list[dict[str, Any]] = []
                for beat in beats:
                    if not isinstance(beat, dict):
                        continue
                    try:
                        trig = float(beat.get("trigger_sec", beat.get("time_sec", 0.0)))
                    except (TypeError, ValueError):
                        continue
                    if trig < clip_start - 1e-6 or trig > clip_end + 1e-6:
                        continue
                    item = dict(beat)
                    local_trig = round(max(0.0, trig - clip_start), 6)
                    item["trigger_sec"] = local_trig
                    item["time_sec"] = local_trig
                    item["at_sec"] = local_trig
                    local_beats.append(item)
                beats = local_beats
                beats_per_sec = round(len(beats) / max(clip_end - clip_start, 1e-6), 3)
        if beats:
            emphasis_n = sum(1 for b in beats if isinstance(b, dict) and b.get("emphasis"))
            lines.append(
                f"- 口播词级节拍 speech_beats: 共 {len(beats)} 个，强调 {emphasis_n} 个，"
                f"密度 {beats_per_sec}/s"
            )
            for beat in beats[:12]:
                if not isinstance(beat, dict):
                    continue
                mark = "强调" if beat.get("emphasis") else "常规"
                beat_id = str(beat.get("id") or "").strip()
                id_note = f" id={beat_id}" if beat_id else ""
                lines.append(
                    f"  - [{beat.get('trigger_sec', beat.get('time_sec', 0.0))}s]{id_note} "
                    f"({mark}) {str(beat.get('text') or '')[:40]}"
                )
        lines.append(
            "- 自主构图决策（禁止写死分屏条件）：综合人物位置 + 口播要点密度 + 视觉风格，"
            "自主决定侧栏伴随、人物平滑侧移分屏、肩部轻量浮窗或短时全屏动画切出；"
            "需要侧移时用 set_clip_framing 设置 framing_keyframes（平滑缓动），"
            "必须避开人物安全区与底部字幕带。"
        )
        return "\n".join(lines)[:2400]

    # ── 纯动画全片模式（M3 B3.2）───────────────────────────────

    @staticmethod
    def _is_pure_animation_timeline(
        timeline: Any, context: Any = None, input_data: Any = None
    ) -> bool:
        """识别纯动画/无底视频时间线（full_animation / 无实拍轨但含动画层）。"""
        meta = dict(getattr(timeline, "metadata", None) or {})
        extra = dict(getattr(context, "extra_params", None) or {}) if context is not None else {}
        mode_vals = (
            meta.get("mode"),
            meta.get("animation_mode"),
            extra.get("mode"),
            extra.get("animation_mode"),
            extra.get("video_mode"),
        )
        if any(
            str(v or "").strip().lower() in ("full_animation", "pure_animation", "animation_only")
            for v in mode_vals
        ):
            return True
        if (
            meta.get("pure_animation") is True
            or extra.get("full_animation") is True
            or extra.get("pure_animation") is True
        ):
            return True
        video_clips = 0
        valid_anim_layers = 0
        for tr in getattr(timeline, "tracks", None) or []:
            kind = str(getattr(tr, "kind", "") or "")
            clips = [
                c for c in (getattr(tr, "clips", None) or [])
                if getattr(c, "enabled", True) is not False
            ]
            if kind in ("video", "image") and clips:
                video_clips += len(clips)
            if kind == "animation":
                layer = str((getattr(tr, "metadata", None) or {}).get("layer") or "").strip()
                if layer in ("bg_anim", "main_anim", "accent_anim") and any(
                    isinstance((getattr(c, "metadata", None) or {}).get("mg_def"), dict)
                    and bool((((getattr(c, "metadata", None) or {}).get("mg_def") or {}).get("elements")))
                    for c in clips
                ):
                    valid_anim_layers += 1
        if video_clips:
            return False
        cat = (
            str(getattr(context, "category_plugin_id", "") or "").strip().lower()
            if context is not None
            else ""
        )
        bp_sources = []
        if isinstance(meta.get("creative_blueprint"), dict):
            bp_sources.append(meta["creative_blueprint"])
        if isinstance(extra.get("creative_blueprint"), dict):
            bp_sources.append(extra["creative_blueprint"])
        if isinstance(getattr(input_data, "creative_blueprint", None), dict):
            bp_sources.append(input_data.creative_blueprint)
        bp_pure = any(
            str(src.get("mode") or "").strip().lower()
            in ("full_animation", "pure_animation", "animation_only")
            or str(src.get("type_id") or "").strip().lower() == "explainer_animation"
            for src in bp_sources
        )
        if cat == "explainer_animation" or bp_pure or valid_anim_layers:
            return True
        if meta.get("pure_animation_scenes") or meta.get("storyboard"):
            return True
        return False

    @staticmethod
    def _find_existing_pure_layers(timeline: Any) -> dict[str, Track]:
        layers: dict[str, Track] = {}
        try:
            from clipwright.animation.mg.validator import validate_mg_json
        except Exception:  # noqa: BLE001
            validate_mg_json = None  # type: ignore[assignment]
        for tr in getattr(timeline, "tracks", None) or []:
            if str(getattr(tr, "kind", "") or "") != "animation":
                continue
            layer = str((getattr(tr, "metadata", None) or {}).get("layer") or "").strip()
            if layer not in ("bg_anim", "main_anim", "accent_anim") or layer in layers:
                continue
            clips = list(getattr(tr, "clips", None) or [])
            valid = []
            for cl in clips:
                if getattr(cl, "enabled", True) is False:
                    continue
                mg = (getattr(cl, "metadata", None) or {}).get("mg_def")
                if not isinstance(mg, dict) or not mg.get("elements"):
                    continue
                if validate_mg_json is not None:
                    ok, _errs = validate_mg_json(mg, strict_endpoints=True)
                    if not ok:
                        continue
                valid.append(cl)
            if valid and len(valid) == len(clips):
                layers[layer] = tr
        return layers

    def _collect_pure_animation_scenes(
        self, timeline: Any, context: Any = None
    ) -> list[dict[str, Any]]:
        meta = dict(getattr(timeline, "metadata", None) or {})
        raw_scenes = (
            meta.get("pure_animation_scenes")
            or meta.get("animation_scenes")
            or meta.get("storyboard")
        )
        scenes: list[dict[str, Any]] = []
        if isinstance(raw_scenes, list):
            for i, item in enumerate(raw_scenes):
                if not isinstance(item, dict):
                    continue
                sc = dict(item)
                sc.setdefault("scene_index", i)
                sc.setdefault("scene_id", str(sc.get("scene_id") or f"s{i + 1}"))
                scenes.append(sc)

        if not scenes:
            marker_clips: list[tuple[Any, dict[str, Any]]] = []
            for tr in getattr(timeline, "tracks", None) or []:
                if str(getattr(tr, "kind", "") or "") != "animation":
                    continue
                is_marker_track = bool(
                    (getattr(tr, "metadata", None) or {}).get("storyboard_markers")
                )
                for cl in getattr(tr, "clips", None) or []:
                    cm = dict(getattr(cl, "metadata", None) or {})
                    if cm.get("scene_marker") or is_marker_track:
                        marker_clips.append((cl, cm))
            marker_clips.sort(key=lambda pair: float(getattr(pair[0], "start_sec", 0) or 0))
            for i, (cl, cm) in enumerate(marker_clips):
                scenes.append({
                    "scene_index": i,
                    "scene_id": str(
                        cm.get("scene_id") or getattr(cl, "scene_id", None) or f"s{i + 1}"
                    ),
                    "title": str(cm.get("title") or getattr(cl, "text", None) or f"场景{i + 1}"),
                    "description": str(cm.get("description") or ""),
                    "narration": str(cm.get("narration") or cm.get("voiceover_script") or ""),
                    "voiceover_script": str(cm.get("voiceover_script") or cm.get("narration") or ""),
                    "keywords": list(cm.get("keywords") or []),
                    "diagram": dict(cm["diagram"]) if isinstance(cm.get("diagram"), dict) else {},
                    "visual_metaphor": str(cm.get("visual_metaphor") or ""),
                    "camera_type": str(cm.get("camera_type") or ""),
                    "composition": str(cm.get("composition") or ""),
                    "background_intent": (
                        dict(cm.get("background_intent"))
                        if isinstance(cm.get("background_intent"), dict)
                        else {}
                    ),
                    "transition_intent": (
                        dict(cm.get("transition_intent"))
                        if isinstance(cm.get("transition_intent"), dict)
                        else {}
                    ),
                    "start_sec": round(float(getattr(cl, "start_sec", 0) or 0), 3),
                    "duration_sec": round(float(getattr(cl, "duration_sec", 0) or 0), 3),
                })

        if not scenes:
            caps: list[Any] = []
            for tr in getattr(timeline, "tracks", None) or []:
                for cl in getattr(tr, "clips", None) or []:
                    if getattr(cl, "enabled", True) is False:
                        continue
                    ckind = str(getattr(cl, "kind", "") or "")
                    tkind = str(getattr(tr, "kind", "") or "")
                    cm = dict(getattr(cl, "metadata", None) or {})
                    if (
                        ckind == "caption"
                        or tkind == "caption"
                        or cm.get("category") == "caption"
                    ) and str(getattr(cl, "text", "") or "").strip():
                        caps.append(cl)
            caps.sort(key=lambda c: float(getattr(c, "start_sec", 0) or 0))
            for i, cl in enumerate(caps):
                txt = str(getattr(cl, "text", "") or "").strip()
                scenes.append({
                    "scene_index": i,
                    "scene_id": f"s{i + 1}",
                    "title": txt[:24],
                    "description": txt,
                    "narration": txt,
                    "start_sec": round(float(getattr(cl, "start_sec", 0) or 0), 3),
                    "duration_sec": round(float(getattr(cl, "duration_sec", 0) or 1.0), 3),
                })

        if not scenes:
            audio_clips: list[Any] = []
            for tr in getattr(timeline, "tracks", None) or []:
                if str(getattr(tr, "kind", "") or "") != "audio":
                    continue
                for cl in getattr(tr, "clips", None) or []:
                    if getattr(cl, "enabled", True) is False:
                        continue
                    cm = dict(getattr(cl, "metadata", None) or {})
                    if cm.get("bgm"):
                        continue
                    audio_clips.append(cl)
            audio_clips.sort(key=lambda c: float(getattr(c, "start_sec", 0) or 0))
            for i, cl in enumerate(audio_clips):
                cm = dict(getattr(cl, "metadata", None) or {})
                txt = str(cm.get("narration") or cm.get("text") or "").strip() or f"口播 {i + 1}"
                scenes.append({
                    "scene_index": i,
                    "scene_id": f"s{i + 1}",
                    "title": txt[:24],
                    "description": txt,
                    "narration": txt,
                    "start_sec": round(float(getattr(cl, "start_sec", 0) or 0), 3),
                    "duration_sec": round(
                        max(0.2, float(getattr(cl, "duration_sec", 0) or 1.0)), 3
                    ),
                })

        if not scenes:
            try:
                dur_hint = max(
                    float(getattr(timeline, "duration_sec", 0) or 0),
                    float(getattr(timeline, "total_duration_sec", 0) or 0),
                )
            except Exception:  # noqa: BLE001
                dur_hint = 0.0
            topic = str(getattr(context, "topic", "") or "").strip() or "纯动画场景"
            scenes = [{
                "scene_index": 0,
                "scene_id": "s1",
                "title": topic[:24],
                "description": topic,
                "narration": "",
                "start_sec": 0.0,
                "duration_sec": round(max(0.2, dur_hint or 3.0), 3),
            }]

        try:
            total_hint = max(
                float(getattr(timeline, "duration_sec", 0) or 0),
                float(getattr(timeline, "total_duration_sec", 0) or 0),
            )
        except Exception:  # noqa: BLE001
            total_hint = 0.0
        norm: list[dict[str, Any]] = []
        cursor = 0.0
        for i, sc in enumerate(scenes):
            try:
                st = (
                    float(sc.get("start_sec"))
                    if sc.get("start_sec") is not None
                    else cursor
                )
            except (TypeError, ValueError):
                st = cursor
            try:
                du = float(sc.get("duration_sec") or sc.get("scene_duration_sec") or 1.0)
            except (TypeError, ValueError):
                du = 1.0
            st = round(max(0.0, st), 3)
            du = round(max(0.01, du), 3)
            out = dict(sc)
            out["scene_index"] = i
            out["scene_id"] = str(out.get("scene_id") or f"s{i + 1}")
            out["title"] = str(out.get("title") or f"场景{i + 1}").strip() or f"场景{i + 1}"
            out["description"] = str(out.get("description") or "")
            out["narration"] = str(
                out.get("narration") or out.get("voiceover_script") or out.get("text") or ""
            )
            out["start_sec"] = st
            out["duration_sec"] = du
            norm.append(out)
            cursor = max(cursor, st + du)
        last = norm[-1]
        last_end = last["start_sec"] + last["duration_sec"]
        if total_hint > last_end + 0.05:
            last["duration_sec"] = round(last["duration_sec"] + (total_hint - last_end), 3)
        return norm

    @staticmethod
    def _image_file_to_data_uri(path: Path) -> str:
        try:
            raw = Path(path).read_bytes()
        except OSError:
            return ""
        if not raw:
            return ""
        ext = Path(path).suffix.lower().lstrip(".")
        mime = {
            "jpg": "jpeg",
            "jpeg": "jpeg",
            "png": "png",
            "webp": "webp",
            "gif": "gif",
        }.get(ext)
        if not mime:
            return ""
        import base64

        return f"data:image/{mime};base64,{base64.b64encode(raw).decode('ascii')}"

    @staticmethod
    def _record_pure_image_info(timeline: Any, info: dict[str, Any]) -> None:
        try:
            meta = getattr(timeline, "metadata", None)
            if not isinstance(meta, dict):
                return
            meta["pure_animation_image_generate"] = dict(info)
            url = str(info.get("url") or "").strip()
            if url:
                meta["generated_image_url"] = url
            local = str(info.get("local_path") or "").strip()
            if local:
                meta["generated_image_path"] = local
            if info.get("used"):
                meta["generated_image_consumed"] = True
        except Exception:  # noqa: BLE001
            pass

    async def _attempt_pure_image_generate(
        self,
        timeline: Any,
        scenes: list[dict[str, Any]],
        bible: Any,
        context: Any,
        input_data: Any,
    ) -> tuple[dict[str, Any], str]:
        """可选 `image_generate` 能力：可用时尝试调用并消费 URL；失败/空回落矢量/MG。"""
        info: dict[str, Any] = {
            "attempted": False,
            "status": "skipped",
            "url": "",
            "fallback": "vector_mg",
            "used": False,
        }
        try:
            existing_entries = [
                e for e in (getattr(self, "_image_index", None) or [])
                if isinstance(e, dict)
                and str(e.get("source") or "") == "image_generate"
                and str(e.get("path") or "").strip()
            ]
        except Exception:  # noqa: BLE001
            existing_entries = []
        if existing_entries:
            path = Path(str(existing_entries[0]["path"]))
            data_uri = self._image_file_to_data_uri(path)
            if data_uri:
                info.update({
                    "attempted": True,
                    "status": "consumed_existing",
                    "used": True,
                    "local_path": str(path),
                })
                self._record_pure_image_info(timeline, info)
                return info, data_uri
        try:
            if self._ai_image_forbidden(input_data, context):
                info["status"] = "forbidden"
                self._record_pure_image_info(timeline, info)
                return info, ""
            if self.resolve_tool("image_generate") is None:
                info["status"] = "unavailable"
                self._record_pure_image_info(timeline, info)
                return info, ""
            topic = str(getattr(context, "topic", "") or "").strip()
            first_title = str((scenes[0].get("title") if scenes else "") or "").strip()
            prompt_topic = (topic or first_title or "纯动画图解")[:120]
            theme = str(getattr(bible, "visual_theme_id", "") or "editorial_dark_gold")
            prompt = f"{prompt_topic}，{theme} 视觉风格，无文字高清概念插画，简洁纯色背景"
            kwargs = {"prompt": prompt, **self._resolve_image_gen_kwargs(context)}
            info["attempted"] = True
            info["prompt"] = prompt[:200]
            res = await self.call_tool("image_generate", **kwargs)
            status = str(getattr(res, "status", "") or "").lower()
            if status.endswith("not_found"):
                info["status"] = "unavailable"
                self._record_pure_image_info(timeline, info)
                return info, ""
            if not status.endswith("success"):
                info["status"] = "error"
                info["error"] = str(getattr(res, "error", "") or "")[:200]
                self._record_pure_image_info(timeline, info)
                return info, ""
            out = getattr(res, "output", None)
            if not isinstance(out, dict):
                info["status"] = "empty_result"
                self._record_pure_image_info(timeline, info)
                return info, ""
            item = out
            items = out.get("items")
            if isinstance(items, list) and items and isinstance(items[0], dict):
                item = items[0]
            url = str(
                item.get("url")
                or item.get("image_url")
                or out.get("url")
                or out.get("image_url")
                or ""
            ).strip()
            local_path = str(
                item.get("abs_path")
                or item.get("path")
                or item.get("local_path")
                or item.get("rel_path")
                or out.get("abs_path")
                or out.get("path")
                or out.get("local_path")
                or ""
            ).strip()
            if local_path and not Path(local_path).is_file():
                ws = str(kwargs.get("workspace_root") or "").strip()
                if ws:
                    cand = Path(ws) / local_path
                    if cand.is_file():
                        local_path = str(cand)
            info["url"] = url
            if local_path:
                info["local_path"] = local_path
            if url.startswith("data:image/") and re.fullmatch(
                r"data:image/(png|jpeg|webp|gif);base64,[a-zA-Z0-9+/=]+", url
            ):
                info.update({"status": "consumed", "used": True})
                self._record_pure_image_info(timeline, info)
                return info, url
            if local_path and Path(local_path).is_file():
                data_uri = self._image_file_to_data_uri(Path(local_path))
                if data_uri:
                    info.update({"status": "consumed", "used": True})
                    self._record_pure_image_info(timeline, info)
                    return info, data_uri
            if url.startswith(("http://", "https://")):
                # 不主动外网抓取；记录可用 URL，像素层保持矢量/MG 离线可成片
                info["status"] = "remote_url_recorded"
                self._record_pure_image_info(timeline, info)
                return info, ""
            info["status"] = "empty_url" if not url else "unusable_url"
            self._record_pure_image_info(timeline, info)
            return info, ""
        except Exception as exc:  # noqa: BLE001 — 可选生图失败绝不阻断主流程
            info["status"] = "error"
            info["error"] = str(exc)[:200]
            self._record_pure_image_info(timeline, info)
            return info, ""

    async def _ensure_pure_animation_layers(
        self,
        timeline: Any,
        context: Any,
        input_data: Any,
        persona_style: dict[str, Any] | None,
    ) -> dict[str, Any]:
        meta = getattr(timeline, "metadata", None)
        if not isinstance(meta, dict):
            meta = {}
            try:
                timeline.metadata = meta
            except Exception:  # noqa: BLE001
                pass
        width = int(
            getattr(self, "_tl_width", 0) or getattr(timeline, "width", 0) or 1920
        )
        height = int(
            getattr(self, "_tl_height", 0) or getattr(timeline, "height", 0) or 1080
        )
        fps = float(
            getattr(self, "_tl_fps", 0) or getattr(timeline, "fps", 0) or 30.0
        )
        scenes = self._collect_pure_animation_scenes(timeline, context)

        visual_config: dict[str, Any] = {}
        raw_vc = getattr(input_data, "visual_config", None)
        if isinstance(raw_vc, dict):
            visual_config.update(raw_vc)
        if isinstance(persona_style, dict):
            explicit_persona = (
                persona_style.get("palette_source") == "persona"
                or isinstance(raw_vc, dict) and bool(raw_vc.get("palette"))
            )
            if explicit_persona:
                for key in (
                    "primary_color",
                    "secondary_color",
                    "accent_color",
                    "text_color",
                    "background_color",
                    "font_color",
                    "palette",
                ):
                    if persona_style.get(key) not in (None, "", {}):
                        visual_config.setdefault(key, persona_style[key])
            if persona_style.get("font") and not visual_config.get("font"):
                visual_config["font"] = persona_style["font"]

        try:
            from clipwright.animation.style_bible import attach_style_bible

            bible = attach_style_bible(
                timeline,
                context=context,
                creative_blueprint=getattr(input_data, "creative_blueprint", None),
                visual_config=visual_config or None,
                category_plugin_id=str(getattr(context, "category_plugin_id", "") or ""),
                persona_id=str(getattr(context, "persona_id", "") or ""),
                scene_count=len(scenes),
            )
        except Exception:  # noqa: BLE001 — 兜底合成最小 StyleBible
            from clipwright.animation.style_bible import resolve_style_bible

            bible = resolve_style_bible(
                context=context,
                creative_blueprint=getattr(input_data, "creative_blueprint", None),
                category_plugin_id=str(getattr(context, "category_plugin_id", "") or ""),
                scene_count=len(scenes),
            )
            meta["style_bible"] = bible.to_dict()
        meta["mode"] = "full_animation"
        meta["pure_animation"] = True

        build_inputs = {
            "version": 2,
            "scene_style": bible.scene_style(0),
            "scenes": scenes,
            "canvas": [width, height, fps],
            "image_forbidden": self._ai_image_forbidden(input_data, context),
        }
        build_key = hashlib.sha256(json.dumps(
            build_inputs, sort_keys=True, ensure_ascii=False, default=str,
        ).encode("utf-8")).hexdigest()
        existing_layers = self._find_existing_pure_layers(timeline)
        expected_anchors = sorted((sc["scene_id"], sc["start_sec"], sc["duration_sec"]) for sc in scenes)
        if len(existing_layers) == 3 and all(
            track.metadata.get("pure_build_key") == build_key
            and sorted((clip.scene_id or "", clip.start_sec, clip.duration_sec) for clip in track.clips)
            == expected_anchors
            for track in existing_layers.values()
        ):
            info = {
                "scene_count": len(scenes),
                "layers": ["bg_anim", "main_anim", "accent_anim"],
                "reused_layers": True,
                "style_bible_theme": bible.visual_theme_id,
                "background_color": bible.background_color,
                "image_generate": (meta.get("pure_animation_image_generate") or {}).get("status", ""),
                "clip_count": sum(len(tr.clips) for tr in existing_layers.values()),
            }
            meta["pure_animation_build"] = info
            return info

        for key in ("generated_image_url", "generated_image_path", "generated_image_consumed"):
            meta.pop(key, None)
        img_info, image_src = await self._attempt_pure_image_generate(
            timeline, scenes, bible, context, input_data
        )

        # Rebuild the managed canvas layers and keep independent timeline tracks.
        timeline.tracks = [
            t for t in timeline.tracks
            if str(t.kind) != "animation" or not (
                t.metadata.get("storyboard_markers") or t.metadata.get("pure_animation")
                or t.metadata.get("layer") in {layer for layer, _ in _PURE_ANIM_LAYER_SPECS}
            )
        ]
        max_idx = max(
            (int(getattr(t, "index", 0) or 0) for t in timeline.tracks), default=-1
        )
        layer_tracks: dict[str, Track] = {}
        for offset, (layer, name) in enumerate(_PURE_ANIM_LAYER_SPECS):
            tr = Track(
                id=_uid("t"),
                name=name,
                kind=ClipKind.ANIMATION,
                index=max_idx + 1 + offset,
                metadata={
                    "layer": layer,
                    "pure_animation": True,
                    "style_bible_theme": bible.visual_theme_id,
                    "pure_build_key": build_key,
                },
            )
            timeline.tracks.append(tr)
            layer_tracks[layer] = tr

        try:
            from clipwright.animation.mg.validator import repair_mg_json, validate_mg_json
            from clipwright.animation.mg_renderer import MGRenderer
        except Exception:  # noqa: BLE001
            repair_mg_json = None  # type: ignore[assignment]
            validate_mg_json = None  # type: ignore[assignment]
            MGRenderer = None  # type: ignore[assignment]

        for idx, sc in enumerate(scenes):
            st = round(float(sc.get("start_sec", 0) or 0), 3)
            dur = sc["duration_sec"]
            img_for_scene = image_src if idx == 0 else ""
            defs = {
                "bg_anim": _pure_build_bg_mg(bible, sc, idx, width, height, dur),
                "main_anim": _pure_build_main_mg(
                    bible, sc, idx, width, height, dur, image_src=img_for_scene
                ),
                "accent_anim": _pure_build_accent_mg(bible, sc, idx, width, height, dur),
            }
            for layer, _name in _PURE_ANIM_LAYER_SPECS:
                mg_def = defs[layer]
                if validate_mg_json is not None:
                    ok, errs = validate_mg_json(mg_def, strict_endpoints=True)
                    if not ok:
                        logger.warning(
                            "AnimationAgent: 纯动画 %s 场景%d MGDef 校验失败(%s)，尝试修复",
                            layer, idx, errs[:2],
                        )
                        if repair_mg_json is not None:
                            mg_def, _fixes = repair_mg_json(mg_def)
                            ok2, errs2 = validate_mg_json(mg_def, strict_endpoints=True)
                            if not ok2:
                                logger.warning(
                                    "AnimationAgent: 纯动画 %s 场景%d 修复后仍失败: %s",
                                    layer, idx, errs2[:2],
                                )
                mg_html = ""
                if MGRenderer is not None:
                    try:
                        mg_html = MGRenderer.render(
                            mg_def, {}, width=width, height=height, fps=fps
                        )
                    except Exception:  # noqa: BLE001 — HTML 可延迟生成
                        mg_html = ""
                title_for_clip = (
                    _pure_clean_text(sc.get("title"), 24) if layer == "main_anim" else ""
                )
                clip = Clip(
                    id=_uid("c"),
                    kind=ClipKind.ANIMATION,
                    asset_id="",
                    track_id=layer_tracks[layer].id,
                    start_sec=st,
                    duration_sec=dur,
                    text=title_for_clip,
                    scene_id=str(sc.get("scene_id") or f"s{idx + 1}"),
                    metadata={
                        "renderer": "mg_hyperframes",
                        "mg_def": mg_def,
                        "mg_html": mg_html,
                        "mg_params": {},
                        "anim_type": str(mg_def.get("animation_id") or f"sb_{layer}_{idx}"),
                        "layer": layer,
                        "scene_id": str(sc.get("scene_id") or f"s{idx + 1}"),
                        "scene_index": idx,
                        "allow_opaque_background": layer == "bg_anim",
                        "style_bible_locked": True,
                        "style_bible_theme": bible.visual_theme_id,
                        "pure_animation": True,
                        "node_type": "style_bible_layer",
                        "palette": dict(bible.palette),
                        "typography_font": _pure_safe_font(bible),
                    },
                )
                layer_tracks[layer].clips.append(clip)

        for tr in layer_tracks.values():
            tr.clips.sort(key=lambda c: float(c.start_sec or 0))
        end_max = max(
            (
                float(c.start_sec or 0) + float(c.duration_sec or 0)
                for tr in layer_tracks.values()
                for c in tr.clips
            ),
            default=0.0,
        )
        try:
            if float(getattr(timeline, "duration_sec", 0) or 0) <= 0:
                timeline.duration_sec = round(end_max, 3)
        except Exception:  # noqa: BLE001
            pass
        info = {
            "scene_count": len(scenes),
            "layers": ["bg_anim", "main_anim", "accent_anim"],
            "reused_layers": False,
            "style_bible_theme": bible.visual_theme_id,
            "background_color": bible.background_color,
            "image_generate": img_info.get("status", ""),
            "clip_count": sum(len(tr.clips) for tr in layer_tracks.values()),
        }
        meta["pure_animation_build"] = info
        return info

    async def execute(
        self, input_data: AnimationInput, context: AgentContext
    ) -> AnimationOutput:
        logger.info("AnimationAgent 开始 pipeline=%s", context.pipeline_id[:12])
        self._pid = context.pipeline_id
        self._composition_context = {}
        self._active_timeline = None
        self._background_context = dict(getattr(input_data, "background_context", {}) or {})
        self._retry_clip_ids = {str(x) for x in (getattr(input_data, "retry_clip_ids", None) or [])}
        _extra_ctx = dict(getattr(context, "extra_params", None) or {})
        self._project_id = str(
            _extra_ctx.get("workspace_project_id") or _extra_ctx.get("project_id") or ""
        )
        self._ctx_store = None
        self._ctx_session_id = str(_extra_ctx.get("session_id") or "")
        self._ctx_task_id = str(_extra_ctx.get("task_id") or context.pipeline_id or "")
        try:
            if self._ctx_session_id and self._ctx_task_id:
                from clipwright.animation.context_store import get_context_store
                self._ctx_store = get_context_store()
                self._ctx_store.append_history(
                    self._ctx_session_id, self._ctx_task_id, "agent",
                    "AnimationAgent 开始", pipeline_id=context.pipeline_id,
                )
        except Exception:  # noqa: BLE001 — 上下文失败不阻断动画
            self._ctx_store = None
        add_event(context.pipeline_id, "animation", "agent_start",
                  "AnimationAgent 开始（文字动画/逻辑动画分流）")
        # 工具/技能列表实时可见（插件增删立即生效）——写进 trace 便于排障
        _live_tools = [s["function"]["name"] for s in self.tool_schemas()]
        _live_skills = [s.name for s in self.list_skills()]
        add_event(context.pipeline_id, "animation", "capabilities",
                  f"实时工具: {', '.join(_live_tools) or '无'}｜实时技能: {', '.join(_live_skills) or '无'}")

        # 捕获 Persona 的 prompt / 视觉需求 prompt，供 MG 处理器与风格解析使用
        self._persona_prompt = getattr(input_data, "persona_prompt", None) or ""
        self._vision_prompt = getattr(input_data, "vision_prompt", None) or ""

        # PRD §16 R1/R3 双保险：即使 stage_inputs 没装配（老路径 / 直接调用 execute），
        # Agent 自己也按 persona_id 走一遍 board→extra→persona_store 兜底，
        # 并把 style_hint / fingerprint 带进 persona_style（R6 供模板与插件路径使用）。
        try:
            from clipwright.services.visual_context import load as _load_visual_context

            self._visual_ctx = _load_visual_context(
                str(getattr(context, "persona_id", "") or ""),
                board={
                    "persona_prompt": getattr(input_data, "persona_prompt", None),
                    "visual_config": getattr(input_data, "visual_config", None),
                    "vision_prompt": getattr(input_data, "vision_prompt", None),
                },
                extra=getattr(context, "extra_params", {}) or {},
            )
            if not self._persona_prompt:
                self._persona_prompt = self._visual_ctx.persona_prompt
            if not self._vision_prompt:
                self._vision_prompt = self._visual_ctx.vision_prompt
            add_event(
                context.pipeline_id, "animation", "visual_context",
                f"视觉上下文 source={self._visual_ctx.source} "
                f"prompt={len(self._visual_ctx.persona_prompt)}字 "
                f"palette={bool(self._visual_ctx.visual_config.get('palette'))}",
                self._visual_ctx.to_trace(),
            )
        except Exception:  # noqa: BLE001 — 装配失败不阻断动画阶段
            logger.warning("AnimationAgent: 视觉上下文装配失败", exc_info=True)
            self._visual_ctx = None

        try:
            timeline = input_data.timeline
            if timeline is None or not timeline.tracks:
                logger.info("AnimationAgent: 时间线为空，跳过")
                return AnimationOutput(decision=AgentDecision.PASS, timeline=timeline)

            # 读取时间线拟定分辨率/帧率（0/None 回退 1920x1080/30），
            # 供 MG 渲染器动态解析 — 不再让 Hyperframes 默认 1080x1920 竖屏
            self._tl_width = getattr(timeline, "width", 0) or 1920
            self._tl_height = getattr(timeline, "height", 0) or 1080
            self._tl_fps = getattr(timeline, "fps", 0) or 30.0
            self._active_timeline = timeline
            self._timeline_meta = dict(getattr(timeline, "metadata", None) or {})
            self._no_xfade = self._compute_no_xfade(timeline, context)
            # M4/B4.7：口播节拍 + 字幕带 + 人物安全区上下文（纯动画/口播共用）
            self._workspace_root = str(
                _extra_ctx.get("workspace_root") or _extra_ctx.get("workspace_project_root") or ""
            )
            try:
                _comp = await self._assemble_composition_context(timeline, context, input_data)
                if self._has_meaningful_composition_context(_comp):
                    self._composition_context = _comp
                    _subj = _comp.get("subject_detection") or {}
                    add_event(
                        context.pipeline_id, "animation", "composition_context",
                        f"自主构图上下文：锚点={_comp.get('subject_anchor', 'none')} "
                        f"节拍={_comp.get('speech_beat_count', 0)} "
                        f"字幕带={_comp.get('caption_band', {}).get('height_px', 0)}px "
                        f"避让框={len(_comp.get('recommended_avoid_boxes') or [])}",
                        {
                            "subject_anchor": _comp.get("subject_anchor", "none"),
                            "subject_available": bool(_subj.get("available")),
                            "speech_beat_count": _comp.get("speech_beat_count", 0),
                            "caption_band": {
                                "present": (_comp.get("caption_band") or {}).get("present", False),
                                "y": (_comp.get("caption_band") or {}).get("y"),
                                "height": (_comp.get("caption_band") or {}).get("height"),
                                "height_px": (_comp.get("caption_band") or {}).get("height_px"),
                            },
                        },
                    )
            except Exception as exc:  # noqa: BLE001 — 构图上下文失败不阻断动画
                logger.info("AnimationAgent: 构图上下文装配失败（跳过）: %s", exc)
                self._composition_context = {}

            # 解析视觉风格（LLM 驱动，支持插件覆盖）
            persona_style = await self._resolve_style(
                input_data.visual_config, context.extra_params,
            )
            # R6：把 persona 摘要/指纹/来源挂到样式上——模板与插件路径靠它拿到风格，
            # 生成缓存也用它区分不同 persona（避免跨人格复用动画）。
            if isinstance(self._visual_ctx, object) and self._visual_ctx is not None:
                persona_style = dict(persona_style or {})
                persona_style.setdefault("style_hint", self._visual_ctx.animation_style_hint())
                persona_style.setdefault("persona_fingerprint", self._visual_ctx.fingerprint)
                persona_style.setdefault("persona_source", self._visual_ctx.source)
                if self._visual_ctx.visual_config.get("palette"):
                    persona_style.setdefault("palette", self._visual_ctx.visual_config["palette"])

            # /D5: 图片语义索引 — 显式 image_assets（AI 生成图）∪ 素材库主动检索图片。
            # 对合并结果逐个调用视觉分析器（VisionService.analyze_image）构建
            # {path, tags, description}；分析失败回退文件名标签；两者皆空时保持
            # 原有行为（不调用分析器）。
            self._image_index = []
            try:
                provided = list(getattr(input_data, "image_assets", None) or [])
                found = await self._search_library_images(
                    topic=str(context.topic or ""),
                    creative_brief=getattr(input_data, "creative_brief", None),
                )
                merged: dict[str, dict[str, Any]] = {}
                for entry in [*provided, *found]:
                    path = str(entry.get("path") or entry.get("src") or "")
                    if path and path not in merged:
                        merged[path] = entry
                if merged:
                    self._image_index = await self._build_image_semantic_index(list(merged.values()))
                    if self._image_index:
                        logger.info(
                            "AnimationAgent: 图片语义索引 %d 项（显式 %d + 素材库检索 %d）",
                            len(self._image_index), len(provided), len(found),
                        )
                        add_event(context.pipeline_id, "animation", "image_index",
                                  f"图片语义索引 {len(self._image_index)} 项（LLM 选图入动画）")

                # 联网素材化（PRD web-search-fetch M2）：素材库没有可用图时，
                # 用 web 搜索找到**真实**图片/视频落进 materials/web/ 并并入语义索引，
                # 让 MG 生成可以引用它们（旧行为：搜索结果只当文字事实参考）。
                try:
                    added = await self._ingest_web_media(
                        context, topic=str(context.topic or ""),
                    )
                    if added:
                        add_event(context.pipeline_id, "animation", "web_assets",
                                  f"联网素材入库 {added} 项（已并入图片语义索引）")
                except Exception as exc:  # noqa: BLE001 — 联网素材化失败不影响动画
                    logger.warning("AnimationAgent: 联网素材入库失败（跳过）: %s", exc)

                # AI 生图补齐（仅经语义能力 `image_generate`，缺插件/禁生图静默跳过）
                try:
                    ai_added = await self._ingest_ai_images(
                        context, input_data, topic=str(context.topic or ""),
                    )
                    if ai_added:
                        add_event(context.pipeline_id, "animation", "ai_images",
                                  f"AI 生图入库 {ai_added} 项（已并入图片语义索引）")
                except Exception as exc:  # noqa: BLE001 — AI 生图失败不影响动画
                    logger.warning("AnimationAgent: AI 生图补齐失败（跳过）: %s", exc)
            except Exception:
                logger.exception("AnimationAgent: 图片语义索引构建失败，忽略图片素材库")
                self._image_index = []

            # 哪些场景需要外部事实数据 —— **走能力 `fact_need`**（插件 `web_media` 提供）：
            # 模型判断、一次批量调用。agent 不再持有任何事实判定正则，也不直接 import
            # 某个服务实现——插件换实现（模型/规则/内部核查服务）时这里一个字都不用改。
            self._fact_clip_ids = set()
            try:
                _scenes: list[dict[str, Any]] = []
                for _track in (timeline.tracks or []):
                    for _clip in (_track.clips or []):
                        _meta = dict(getattr(_clip, "metadata", None) or {})
                        _text = str(
                            _meta.get("text") or _meta.get("narration")
                            or _meta.get("content") or "").strip()
                        _scenes.append({
                            "id": str(getattr(_clip, "id", "") or ""),
                            "title": str(_meta.get("title") or getattr(_clip, "name", "") or ""),
                            "description": str(_meta.get("description") or ""),
                            "text": _text,
                            "keywords": _meta.get("keywords") or [],
                        })
                if _scenes:
                    _res = await self.call_tool("fact_need", scenes=_scenes)
                    _out = getattr(_res, "output", None) or {}
                    if str(getattr(_res, "status", "") or "") in ("success", "ok") \
                            and isinstance(_out, dict):
                        self._fact_clip_ids = {
                            str(x) for x in (_out.get("needed_ids") or []) if str(x)
                        }
                        logger.info("AnimationAgent: 事实型场景 %d/%d（fact_need 能力，模式=%s）",
                                    len(self._fact_clip_ids), len(_scenes),
                                    _out.get("mode") or "?")
                        add_event(context.pipeline_id, "animation", "fact_judge",
                                  f"{len(self._fact_clip_ids)} 个场景需要外部事实"
                                  f"（fact_need 能力 / {_out.get('mode') or '?'}）")
            except Exception:  # noqa: BLE001 — 判断失败不影响动画产出
                logger.warning("AnimationAgent: fact_need 能力调用失败（按“不需要”处理）",
                               exc_info=True)
                self._fact_clip_ids = set()

            # 解析视频类型（category）特征，注入 LLM MG 生成器
            # （由引擎结合 Persona + 类型数据自行决定动画设计）
            self._mg_category_context = {}
            try:
                if context.category_plugin_id:
                    from clipwright.category.registry import CategoryRegistry
                    cat = CategoryRegistry.get(context.category_plugin_id)
                    if cat is not None:
                        self._mg_category_context = {
                            "plugin_id": getattr(cat, "plugin_id", ""),
                            "display_name": getattr(cat, "display_name", ""),
                            "description": getattr(cat, "description", ""),
                        }
                        if hasattr(cat, "get_shot_params"):
                            try:
                                self._mg_category_context["shot_params"] = cat.get_shot_params({})
                            except Exception:
                                pass
                        if hasattr(cat, "get_pacing"):
                            try:
                                self._mg_category_context["pacing"] = cat.get_pacing()
                            except Exception:
                                pass
                        if hasattr(cat, "get_mg_style_guidance"):
                            try:
                                guidance = cat.get_mg_style_guidance()
                                self._mg_category_context["mg_style_guidance"] = guidance
                            except Exception:
                                pass
                        # V1：动画阶段的类型规范（10 槽位里的 animation）进 MG 提示词
                        try:
                            from clipwright.services.type_spec_runtime import stage_text

                            anim_stage = stage_text(
                                getattr(context, "category_plugin_id", "") or "", "animation"
                            )
                            if anim_stage:
                                self._mg_category_context["stage_prompt"] = anim_stage
                        except Exception:
                            pass
            except Exception:
                self._mg_category_context = {}

            # 简报动画风格（style/tone/fonts/icons）并入 MG 生成上下文
            try:
                brief = input_data.creative_brief or {}
                brief_anim_style = brief.get("animation_style") or {}
                if isinstance(brief_anim_style, dict) and brief_anim_style:
                    self._mg_category_context["brief_animation_style"] = brief_anim_style
                if brief.get("asset_ratio"):
                    self._mg_category_context["brief_asset_ratio"] = brief.get("asset_ratio")
            except Exception:
                pass

            # 纯动画全片模式（M3 B3.2）：无底视频 / full_animation / explainer_animation
            # → 先锁定 StyleBible，再保证 bg_anim / main_anim / accent_anim 三层真实动画轨。
            _pure_animation_info: dict[str, Any] = {}
            if self._is_pure_animation_timeline(timeline, context, input_data):
                add_event(
                    context.pipeline_id, "animation", "pure_animation",
                    "识别纯动画全片模式：锁定 StyleBible 并生成三层动画画布",
                )
                try:
                    _pure_animation_info = await self._ensure_pure_animation_layers(
                        timeline, context, input_data, persona_style,
                    )
                    self._timeline_meta = dict(getattr(timeline, "metadata", None) or {})
                    if _pure_animation_info and getattr(self, "_composition_context", None):
                        _pure_animation_info["composition_context"] = self._composition_context
                    add_event(
                        context.pipeline_id, "animation", "pure_layers",
                        f"纯动画三层就绪：{_pure_animation_info.get('scene_count', 0)} 幕 · "
                        f"theme={_pure_animation_info.get('style_bible_theme', '')} · "
                        f"image={_pure_animation_info.get('image_generate', '')}",
                        _pure_animation_info,
                    )
                except Exception as exc:  # noqa: BLE001 — 纯动画异常不阻断主时间线返回
                    logger.warning("AnimationAgent: 纯动画三层生成失败（回退现有时间线）: %s", exc)
                    _pure_animation_info = {"error": str(exc)[:200]}

            text_track = self._find_or_create_track(timeline, ClipKind.TEXT, "文字轨", 1)
            anim_track = None  # 延迟创建

            text_anim_count = 0
            logic_anim_count = 0
            transition_anim_count = 0
            self._llm_mg_generated = 0
            prev_clip = None
            # 开场不生成动画标记由 StructureAgent 源头保证（_strip_opening_animation_markers），
            # AnimationAgent 不做位置判断跳过——此处只按 description 标记忠实执行。
            # 收集逻辑动画（含 LLM MG）作业，主循环扫描后再并发执行——
            # 每个 LLM MG 生成 2-4 分钟，串行是动画阶段的最大瓶颈
            logic_job_t = tuple[Track, Clip, str, str, dict[str, Any], dict[str, Any] | None]
            logic_jobs: list[logic_job_t] = []

            # 遍历所有 video/image 轨 clip，检测标记
            for vid_track in timeline.tracks:
                if str(vid_track.kind) not in ("video", "image"):
                    continue
                prev_clip = None  # 每轨道重置，防止跨轨道转场

                for clip in list(vid_track.clips or []):
                    meta = clip.metadata or {}
                    desc = meta.get("description", "") or ""

                    markers = AnimationCatalog.parse_marker_from_description(desc)
                    if not markers:
                        prev_clip = clip
                        continue

                    # 遍历全部标记（原实现只取 markers[0]，多标记场景
                    # 其余动画意图静默丢失）
                    for marker in markers:
                        marker_type = marker.get("type", "text")
                        anim_id = marker.get("anim_id") or self._default_text_anim_id()
                        anim_name = marker.get("name", "淡入")

                        if marker_type == "text":
                            if self._retry_clip_ids and str(clip.id) not in self._retry_clip_ids:
                                continue
                            # 文字动画是逐 clip 顺序 await 的长循环；必须把开始/结束
                            # 写进任务事件流，否则前端只能停在 fact_need，看起来像卡死。
                            _emit_progress(
                                f"文字动画 {text_anim_count + 1} 开始：{anim_name}",
                                {"anim_id": anim_id, "clip_id": str(clip.id),
                                 "kind": "text_animation", "done": text_anim_count},
                            )
                            try:
                                await self._handle_text_animation_async(
                                    text_track, clip, anim_id, anim_name,
                                    marker, persona_style,
                                )
                            except Exception as exc:
                                _emit_progress(
                                    f"文字动画失败：{anim_name}（{type(exc).__name__}）",
                                    {"anim_id": anim_id, "clip_id": str(clip.id),
                                     "kind": "text_animation", "error": str(exc)[:200]},
                                )
                                raise
                            text_anim_count += 1
                            self._persist_timeline_tick(timeline)
                            logger.info("AnimationAgent: 【文字动画】%s → %s (id=%s)",
                                        anim_name, clip.id[:8], anim_id)
                            _emit_progress(
                                f"文字动画 {text_anim_count} 完成：{anim_name}",
                                {"anim_id": anim_id, "clip_id": str(clip.id),
                                 "kind": "text_animation", "done": text_anim_count},
                            )
                            add_event(context.pipeline_id, "animation", "text_anim",
                                      f"【文字动画】{anim_name}({anim_id}) → clip={clip.id[:8]}")

                        elif marker_type == "logic":
                            if self._retry_clip_ids and str(clip.id) not in self._retry_clip_ids:
                                continue
                            _layer = self._marker_animation_layer(marker, str(anim_id))
                            job_track = self._ensure_anim_track(timeline, layer=_layer)
                            anim_track = anim_track or job_track
                            logic_jobs.append(
                                (job_track, clip, anim_id, anim_name, marker, persona_style)
                            )
                            # §7.3-3：入队≠完成——计数移到 gather 之后按真实新增 clip 统计，
                            # 否则「窗口不足跳过 / 生成失败 / Hyperframes 不可用」都会被算作已完成。
                            logger.info("AnimationAgent: 【逻辑动画】%s → %s (id=%s)",
                                        anim_name, clip.id[:8], anim_id)
                            add_event(context.pipeline_id, "animation", "logic_anim",
                                      f"【逻辑动画】{anim_name}({anim_id}) → clip={clip.id[:8]}")

                        elif marker_type == "transition":
                            _emit_progress(
                                f"过渡动画 {transition_anim_count + 1} 开始：{anim_name}",
                                {"anim_id": anim_id, "clip_id": str(clip.id),
                                 "kind": "transition", "done": transition_anim_count},
                            )
                            try:
                                applied = self._handle_transition_animation(
                                    clip, prev_clip, anim_id, anim_name,
                                )
                            except Exception as exc:
                                _emit_progress(
                                    f"过渡动画失败：{anim_name}（{type(exc).__name__}）",
                                    {"anim_id": anim_id, "clip_id": str(clip.id),
                                     "kind": "transition", "error": str(exc)[:200]},
                                )
                                raise
                            if applied:
                                transition_anim_count += 1
                                logger.info("AnimationAgent: 【过渡动画】%s → %s (id=%s)",
                                            anim_name, clip.id[:8], anim_id)
                                _emit_progress(
                                    f"过渡动画 {transition_anim_count} 完成：{anim_name}",
                                    {"anim_id": anim_id, "clip_id": str(clip.id),
                                     "kind": "transition", "done": transition_anim_count},
                                )
                                add_event(context.pipeline_id, "animation", "transition_anim",
                                          f"【过渡动画】{anim_name}({anim_id}) → clip={clip.id[:8]}")

                    prev_clip = clip

            # PRD：先在 Agent 层为这次多镜头动画生成一份全局计划，逐镜头复用；
            # 单镜头任务也走同一路径（seams 为空），保证计划是源头而不是生成器
            # 的局部启发。
            self._animation_plans: dict[str, Any] = {}
            if logic_jobs:
                try:
                    from clipwright.animation.prompting import (
                        AnimationPlan,
                        build_animation_plan,
                        build_timeline_plan,
                    )
                    scenes = []
                    style_by_clip: dict[str, dict[str, Any]] = {}
                    for track, c, aid, aname, m, style in logic_jobs:
                        payload = m.get("payload") if isinstance(m, dict) else None
                        desc = ""
                        p_style = None
                        if isinstance(payload, dict):
                            desc = str(payload.get("description") or "")
                            p_style = payload.get("style")
                        desc = desc or str((c.metadata or {}).get("description") or "") or str(c.text or "")
                        cid = str(c.id)
                        style_by_clip[cid] = _merge_payload_style(style, p_style)
                        scenes.append({
                            "clip_id": cid, "description": desc,
                            "start_sec": float(c.start_sec or 0),
                            "duration_sec": float(
                                self._effective_anim_window(c) or c.duration_sec or 4.0
                            ),
                            "category_context": getattr(self, "_mg_category_context", {}) or {},
                        })
                    global_plan = build_timeline_plan(scenes)
                    for shot in global_plan.shots:
                        cid = str(shot.get("clip_id") or "")
                        shot_desc = str(shot.get("description") or global_plan.intent)
                        shot_dur = float(shot.get("duration_sec") or global_plan.duration_sec)
                        shot_style = style_by_clip.get(cid) or {}
                        try:
                            shot_plan = build_animation_plan(
                                shot_desc,
                                getattr(self, "_mg_category_context", {}) or {},
                                shot_dur,
                                persona_style=shot_style,
                            )
                        except Exception:
                            shot_plan = None
                        plan = AnimationPlan(
                            category=str(shot.get("category") or global_plan.category),
                            intent=shot_desc,
                            energy=global_plan.energy,
                            duration_sec=shot_dur,
                            global_current=global_plan.global_current,
                            transition_budget=global_plan.transition_budget,
                            rule_ids=list(shot.get("rule_ids") or global_plan.rule_ids),
                            carrier=str(shot.get("carrier") or global_plan.carrier),
                            shot_type=str(global_plan.shot_type),
                            seams=list(global_plan.seams), shots=list(global_plan.shots),
                            brief=dict(getattr(shot_plan, "brief", {}) or {}),
                            beats=list(getattr(shot_plan, "beats", []) or []),
                            continuity=dict(getattr(shot_plan, "continuity", {}) or {}),
                        )
                        self._animation_plans[cid] = plan
                except Exception:  # 计划失败不阻断动画
                    self._animation_plans = {}

            # 并发执行逻辑动画作业（有界并发；clips 写入后按 start_sec 排序保证 z-order）
            # 类型化 LLM 生成是等待型：优先用 animation_llm_concurrency，
            # 未配置则回落到 pipeline_concurrency（保持旧行为）。
            if logic_jobs:
                await self._prefetch_mg_dynamic(logic_jobs, context)
                await self._prefetch_typed_mg(logic_jobs, context)
                _conc = (getattr(settings, "animation_llm_concurrency", None)
                         or getattr(settings, "pipeline_concurrency", 3))
                sem = asyncio.Semaphore(max(1, int(_conc)))
                _total_jobs = len(logic_jobs)
                _done_jobs = {"n": 0}
                _logic_baseline = sum(
                    len(t.clips or []) for t in timeline.tracks
                    if str(getattr(t, "kind", "")) == ClipKind.ANIMATION.value
                )

                async def _run_logic(job):
                    async with sem:
                        track, c, aid, aname, m, style = job
                        # 段落进度进**任务事件流**（主 agent 能看见 29 段逐段推进；
                        # pipeline trace 是另一条通道，前端任务详情读的是 task events）
                        _emit_progress(
                            f"动画 {_done_jobs['n'] + 1}/{_total_jobs} 开始：{aname}",
                            {"anim_id": aid, "clip_id": c.id, "total": _total_jobs},
                        )
                        add_event(
                            context.pipeline_id, "animation", "mg_start",
                            f"动画生成开始: {aname} → {c.id[:8]}",
                            {"anim_id": aid, "clip_id": c.id},
                        )
                        try:
                            await self._handle_logic_animation(
                                track, c, aid, aname, m, style,
                            )
                            _done_jobs["n"] += 1
                            self._persist_timeline_tick(timeline)
                            _emit_progress(
                                f"动画 {_done_jobs['n']}/{_total_jobs} 完成：{aname}",
                                {"anim_id": aid, "clip_id": c.id, "total": _total_jobs,
                                 "done": _done_jobs["n"]},
                            )
                            add_event(
                                context.pipeline_id, "animation", "mg_end",
                                f"动画生成完成: {aname} → {c.id[:8]}",
                                {"anim_id": aid, "clip_id": c.id},
                            )
                        except Exception as e:
                            logger.exception("AnimationAgent: 逻辑动画 %s 异常: %s", aname, e)
                            _emit_progress(
                                f"动画失败：{aname}（{type(e).__name__}）",
                                {"anim_id": aid, "clip_id": c.id, "error": str(e)[:200]},
                            )
                            add_event(
                                context.pipeline_id, "animation", "mg_end",
                                f"动画生成失败: {aname} → {c.id[:8]}",
                                {"anim_id": aid, "clip_id": c.id, "error": str(e)[:200]},
                            )

                await asyncio.gather(*(_run_logic(j) for j in logic_jobs))
                # §7.3-3：只统计真正新增到动画轨的 clip（跳过/失败不计）
                _logic_total_after = sum(
                    len(t.clips or []) for t in timeline.tracks
                    if str(getattr(t, "kind", "")) == ClipKind.ANIMATION.value
                )
                logic_anim_count = max(0, _logic_total_after - _logic_baseline)

            summary = (
                f"AnimationAgent: 文字动画={text_anim_count}, 逻辑动画={logic_anim_count}, "
                f"过渡动画={transition_anim_count}"
            )
            if _pure_animation_info:
                summary += (
                    f", 纯动画三层={_pure_animation_info.get('scene_count', 0)}幕"
                    f"({_pure_animation_info.get('style_bible_theme', '')})"
                )
            logger.info(summary)
            add_event(context.pipeline_id, "animation", "agent_end", summary)
            if self._ctx_store is not None:
                try:
                    self._ctx_store.record_call(
                        self._ctx_session_id, self._ctx_task_id, "agent", "animation_agent",
                        "success", input_summary=summary[:300],
                        output_summary=summary[:300],
                    )
                except Exception:  # noqa: BLE001
                    pass

            # M3-05：记录当前局部重排锚点版本，供 timeline_finalize 复验跨轨一致性
            _anchor_ver = int((getattr(timeline, "metadata", None) or {}).get("local_retime_version") or 0)
            for _tr in (getattr(timeline, "tracks", None) or []):
                if str(getattr(_tr, "kind", "")) in ("animation", "text", "ClipKind.ANIMATION", "ClipKind.TEXT"):
                    for _cl in (getattr(_tr, "clips", None) or []):
                        _cm = dict(getattr(_cl, "metadata", None) or {})
                        _cm["anchor_version"] = _anchor_ver
                        _cm.pop("stale_anchor", None)
                        _cl.metadata = _cm

            return AnimationOutput(
                decision=AgentDecision.PASS,
                timeline=timeline,
                issues=list(self._failed_animations),
                redo_agent="animation" if self._failed_animations else "",
                redo_hint=(
                    "主 Agent：请用 delegate_agent(stage='animation', inputs={'retry_clip_ids': ["
                    + ", ".join(repr(x.get('clip_id')) for x in self._failed_animations)
                    + "]}, refresh=true) 只重跑失败片段。"
                    if self._failed_animations else ""
                ),

                animation_plan={
                    "text_animations": text_anim_count,
                    "logic_animations": logic_anim_count,
                    "persona_style": persona_style,
                    **({"pure_animation": _pure_animation_info} if _pure_animation_info else {}),
                    **(
                        {"composition_context": self._composition_context}
                        if getattr(self, "_composition_context", None) else {}
                    ),
                },
                generated_mg_count=self._llm_mg_generated,
            )

        except Exception as e:
            logger.exception("AnimationAgent 异常: %s", e)
            return self.build_error_output(str(e), AnimationOutput)

    # ── 文字动画处理 ──────────────────────────────────────

    async def _handle_text_animation_async(
        self,
        text_track: Track,
        vid_clip: Clip,
        anim_id: str,
        anim_name: str,
        marker: dict[str, Any],
        persona_style: dict[str, Any],
    ) -> None:
        """为文字轨创建 text clip。

        2026-10-30（PRD text-animation-llm）：**主路线改为 prompt + LLM 生成**
        （`animation/text_generation.py`：6 类文字动效 + 字幕带避让），
        `AnimationCatalog` 的固定关键帧表降级为 fallback（LLM 失败/开关关闭时），
        并如实登记 `text_llm_failed` / `text_llm_fallback_template` 降级。
        """
        # 时长钳制——原 max(dur, 1.0) 让 0.2s 片段挂 1s 文字覆盖侵入下一
        # 场景；改为不越出宿主片段，下限 0.2s
        clip_duration = max(0.2, float(vid_clip.duration_sec or 0.2))
        text_content, text_source = self._extract_text_with_source(vid_clip, marker)

        # 长文本 + typewriter → 路由到字幕轨（CAPTION）
        # 仅当文本来自真实旁白（marker/metadata）时才允许进入字幕轨；
        # description 正则兜底提取的是场景描述（「混剪」/「镜头」-style），
        # 禁止路由到字幕轨避免污染，降级为普通 TEXT clip（保留入场动画）。
        # 长真实旁白 → 字幕轨（文字动画只做短语）。
        # 2026-10-30：不再依赖 `_is_typewriter_like`（它按关键帧属性判定，对裸 id
        # "typewriter" 会返回 False，导致长旁白被做成文字动画压在字幕上）。
        is_typewriter = self._is_typewriter_like(anim_id)
        if len(text_content) > 50 and text_source in ("marker", "metadata"):
            self._handle_caption(
                text_track, vid_clip, text_content, persona_style,
            )
            return

        # 生成 FFmpeg keyframes 供 drawtext 渲染
        # ── LLM 文字动画（2026-10-30 主路线）────────────────────────────
        # 与 38 个类型化 MG 同构：prompt 定义类型语义 + LLM 产出 MGDef，
        # 这里把它转成 drawtext 可消费的 keyframes。失败才回退模板表。
        if self._text_llm_enabled():
            # LLM 首次失败先重跑一次（transient 空/坏 JSON），不要立刻放弃。
            llm_clip = None
            for _attempt in range(3):
                llm_clip = await self._build_text_clip_llm(
                    vid_clip, text_content, clip_duration, persona_style,
                    anim_id=anim_id, anim_name=anim_name,
                )
                if llm_clip is not None:
                    break
            if llm_clip is not None:
                overlap = self._find_overlapping_clip(text_track, llm_clip)
                if overlap is not None:
                    logger.info("AnimationAgent: 跳过重叠文字动画 %s（与 %s 时间重叠）",
                                llm_clip.id[:8], overlap.id[:8])
                    return
                llm_clip.track_id = text_track.id
                text_track.clips.append(llm_clip)
                text_track.clips.sort(key=lambda c: c.start_sec)
                return
            # 用户 2026-11-15 裁定：文字动画也只保留提示词，LLM 失败就跳过，
            # 不再用 AnimationCatalog 的 typewriter/highlight_flash 预设模板冒充。
            self._record_failed_animation(
                vid_clip, anim_id, anim_name,
                "文字动画连续 3 次 LLM 生成失败",
            )
            _note(
                "text_llm_failed_no_template",
                f"文字动画 LLM 生成失败，按“只保留提示词”策略跳过（anim_id={anim_id}）",
                scope=str((vid_clip.metadata or {}).get("scene_title") or ""),
                impact="该段没有文字动效（不会用固定模板关键帧冒充 LLM 产物）",
            )
            return

        # 用户裁定：不允许降级/模板。LLM 路径关闭或失败都没有文字动画，
        # 记录失败让主 Agent 重派，不再用 AnimationCatalog 预设模板。
        self._record_failed_animation(
            vid_clip, anim_id, anim_name,
            "文字动画 LLM 未启用/未产出；按无降级策略跳过该段",
        )
        _note(
            "text_llm_failed_no_template",
            f"文字动画 LLM 未产出（anim_id={anim_id}），不允许模板兜底",
            scope=str((vid_clip.metadata or {}).get("scene_title") or ""),
            impact="该段没有文字动效；主 Agent 必须重派，不接受模板",
        )
        return

    def _handle_text_animation(
        self,
        text_track: Track,
        vid_clip: Clip,
        anim_id: str,
        anim_name: str,
        marker: dict[str, Any],
        persona_style: dict[str, Any],
    ) -> None:
        """旧同步适配器：不再使用 AnimationCatalog 固定关键帧。

        新生产路径是 `_handle_text_animation_async`（LLM + text-motion-core）。
        这里仅为旧调用方/测试保留：按插件 provider 生成静态/MG 文字 clip，
        不生成任何模板 keyframes；motion 服务由 text-motion-core 决定。
        """
        clip_duration = max(0.2, float(vid_clip.duration_sec or 0.2))
        text_content, text_source = self._extract_text_with_source(vid_clip, marker)
        if len(text_content) > 50 and text_source in ("marker", "metadata"):
            self._handle_caption(text_track, vid_clip, text_content, persona_style)
            return
        style = _merge_style_defaults(DEFAULT_TEXT_STYLE, persona_style)
        style.pop("text", None)
        _motion_id = str(anim_id or "fade_in")
        if _motion_id.startswith("text_"):
            _motion_id = _motion_id[5:]
        motion = {"type": _motion_id or "fade_in", "reveal_sec": 0.4, "cursor": False}
        text_clip = Clip(
            id=_uid("tc"), kind=ClipKind.TEXT, asset_id="", track_id=text_track.id,
            start_sec=vid_clip.start_sec, duration_sec=clip_duration,
            text=text_content, font="sans-serif", **style,
            metadata={
                "anim_type": anim_id, "anim_name": anim_name,
                "renderer": "mg_hyperframes", "mg_html": "", "mg_def": {},
                "style": style, "motion": motion,
                "text_anim_type": anim_id, "apply_text_style": True,
            },
        )
        from clipwright.animation.text_mg import apply_text_style_to_clip
        try:
            text_clip = apply_text_style_to_clip(
                text_clip, style=style, motion=motion,
                width=int(self._tl_width or 1920), height=int(self._tl_height or 1080),
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("AnimationAgent: legacy sync text provider 失败: %s", exc)
            return
        overlap = self._find_overlapping_clip(text_track, text_clip)
        if overlap is not None:
            return
        text_track.clips.append(text_clip)
        text_track.clips.sort(key=lambda c: c.start_sec)

    @staticmethod
    def _motion_llm_enabled() -> bool:
        try:
            from clipwright.config import settings
            return bool(getattr(settings, "text_motion_llm_enabled", False))
        except Exception:
            return False

    @staticmethod
    def _text_llm_enabled() -> bool:
        """文字动画是否走 LLM（`settings.text_animation_llm`，默认开）。"""
        try:
            from clipwright.config import settings

            return bool(getattr(settings, "text_animation_llm", True))
        except Exception:  # noqa: BLE001
            return True

    @staticmethod
    def _pick_text_type(text: str) -> str:
        """按文本语义挑文字动效类型（6 类里最贴的一个）。

        规则简单可解释（不额外花一次 LLM 调用）：
        - 含引号/「引」→ quote_block
        - 含数字（含中文数字量词）→ number_punch
        - 很短（≤8 字）→ emphasis_keyword
        - 很长（>14 字）→ title_stack（主副标题拆分）
        - 其余 → reveal_line
        """
        raw = str(text or "").strip()
        if any(mark in raw for mark in ("「", "」", "“", "”", '"', "『", "』")):
            return "quote_block"
        # 阿拉伯数字只在短句里当"冲屏数字"（长句里的数字不是主角）
        if re.search(r"\d", raw) and len(raw) <= 12:
            return "number_punch"
        if re.search(r"[一二三四五六七八九十百千]+\s*(分钟|小时|天|年|个|次)", raw) and len(raw) <= 8:
            return "number_punch"
        if 0 < len(raw) <= 6:
            return "emphasis_keyword"
        if len(raw) > 14:
            return "title_stack"
        return "reveal_line"

    @staticmethod
    def _mgdef_to_drawtext_keyframes(
        mg_def: dict[str, Any], *, clip_start: float,
    ) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        """MGDef 元素 → drawtext keyframes（`{time, properties}`，绝对时间）+ 主元素样式。"""
        elements = [e for e in (mg_def.get("elements") or []) if isinstance(e, dict)]
        if not elements:
            return [], {}
        # 主元素：字号最大者（没有 font_size 时取第一个）
        def _size(elem: dict[str, Any]) -> float:
            try:
                return float(elem.get("font_size") or 0)
            except (TypeError, ValueError):
                return 0.0

        main = max(elements, key=_size)
        out: list[dict[str, Any]] = []
        for kf in (main.get("keyframes") or []):
            if not isinstance(kf, dict):
                continue
            try:
                t = float(kf.get("time") or 0)
            except (TypeError, ValueError):
                continue
            props: dict[str, Any] = {}
            for key in ("opacity", "scale", "translate_x", "translate_y",
                        "font_size", "color", "letter_spacing", "rotate", "easing"):
                if key in kf and kf[key] is not None:
                    props[key] = kf[key]
            if not props:
                continue
            out.append({"time": round(clip_start + t, 3), "properties": props})
        out.sort(key=lambda item: item["time"])
        style: dict[str, Any] = {}
        for key in ("font_size", "color", "letter_spacing", "text_shadow"):
            if main.get(key) is not None:
                style[key] = main[key]
        style["text"] = str(main.get("content") or main.get("text") or "")
        return out, style

    @staticmethod
    def _text_style_to_clip_fields(style: dict[str, Any]) -> dict[str, Any]:
        """TextAnimationStyle → Clip 可接受字段（颜色统一成 #rrggbb[aa]）。"""
        def _hex(value: Any, fallback: str = "#ffffff") -> str:
            s = str(value or "").strip()
            if s.startswith("#") and len(s) in (4, 7, 9):
                if len(s) == 4:
                    return "#" + "".join(ch * 2 for ch in s[1:]) + "ff"
                return s if len(s) == 9 else s + "ff"
            import re as _re
            m = _re.match(r"rgba?\(\s*(\d+)\s*,\s*(\d+)\s*,\s*(\d+)(?:\s*,\s*([0-9.]+))?\s*\)", s)
            if m:
                r, g, b = (int(m.group(i)) for i in (1, 2, 3))
                a = float(m.group(4)) if m.group(4) is not None else 1.0
                return f"#{r:02x}{g:02x}{b:02x}{int(max(0, min(1, a)) * 255):02x}"
            return fallback

        out: dict[str, Any] = {
            "font_size": float(style.get("font_size") or 56),
            "font_color": _hex(style.get("fill"), "#ffffff"),
            "font_weight": "bold" if str(style.get("font_weight") or "") == "bold" else "normal",
            "font_italic": bool(style.get("font_italic")),
            "letter_spacing": float(style.get("letter_spacing") or 0),
            "text_align": str(style.get("text_align") or "center"),
            "stroke_width": float(style.get("stroke_width") or 0),
            "stroke_color": _hex(style.get("stroke_color"), "#000000"),
            "shadow_x": float(style.get("shadow_x") or 0),
            "shadow_y": float(style.get("shadow_y") or 0),
            "shadow_blur": float(style.get("shadow_blur") or 0),
            "shadow_color": _hex(style.get("shadow_color"), "#000000b3"),
        }
        if style.get("glow_color"):
            out["glow_color"] = _hex(style.get("glow_color"), "")
            out["glow_width"] = float(style.get("glow_width") or 0)
        return out

    async def _build_text_clip_llm(
        self,
        vid_clip: Clip,
        text_content: str,
        clip_duration: float,
        persona_style: dict[str, Any],
        *,
        anim_id: str,
        anim_name: str,
    ) -> Clip | None:
        """LLM 生成文字动画 clip；失败返回 None（调用方回退模板并登记降级）。"""
        from clipwright.animation import text_generation as tg

        type_id = self._pick_text_type(text_content)
        try:
            result = await tg.generate_for_type(
                type_id,
                text=text_content or "",
                duration_s=clip_duration,
                persona=persona_style,
                caption_band=True,
            )
        except Exception as exc:  # noqa: BLE001 — 生成失败走模板
            _note("text_llm_failed", f"{type(exc).__name__}: {exc}",
                  scope=str((vid_clip.metadata or {}).get("scene_title") or ""),
                  impact="该段文字动效回退模板关键帧")
            return None
        if not result.ok:
            _note("text_llm_failed", result.error or "生成失败",
                  scope=str((vid_clip.metadata or {}).get("scene_title") or ""),
                  impact="该段文字动效回退模板关键帧")
            return None

        keyframes, main_style = self._mgdef_to_drawtext_keyframes(
            result.mg_def, clip_start=vid_clip.start_sec,
        )
        ta = dict(result.mg_def.get("text_animation") or {})
        display_sec = float(ta.get("display_sec") or clip_duration or 3.0)
        display_sec = max(0.5, min(display_sec, float(clip_duration or display_sec)))
        clip_end = vid_clip.start_sec + display_sec
        # 关键帧是绝对时间；按 display_sec 截断，并补 0.2s 淡出（不能硬切消失）
        keyframes = [kf for kf in keyframes if float(kf.get("time") or 0) <= clip_end + 0.001]
        _content_last = max((float(kf.get("time") or 0) for kf in keyframes), default=0.0)
        if keyframes:
            last = keyframes[-1]
            last_props = dict(last.get("properties") or {})
            if float(last_props.get("opacity", 1) or 0) > 0.01:
                keyframes.append({"time": round(max(0.0, clip_end - 0.2), 3),
                                  "properties": {**last_props, "opacity": 1}})
                keyframes.append({"time": round(clip_end, 3),
                                  "properties": {**last_props, "opacity": 0}})
        if not keyframes:
            _note("text_llm_failed", "LLM 产物没有可用关键帧",
                  impact="该段文字动效回退模板关键帧")
            return None

        # 动效判定：看“有没有真实入场/运动窗口”，不再按整段时长算覆盖率。
        # 内容驱动时长允许长 hold（法律条文/长句），把整段 18s 都要求动效
        # 会把合理 hold 误判成 text_motion_weak，导致任务永远无法 done。
        _first = min((float(kf.get("time") or 0) for kf in keyframes), default=0.0)
        motion_window = max(0.0, _content_last - max(_first, vid_clip.start_sec))
        if motion_window < 0.30:
            _note(
                "text_motion_weak",
                f"文字动效窗口仅 {motion_window:.2f}s（<0.30s），基本是静态出现",
                scope=str((vid_clip.metadata or {}).get("scene_title") or ""),
                impact="观众会觉得这行字只是静态贴图",
            )

        p_style = dict(persona_style or {})
        p_color = p_style.get("font_color") or p_style.get("text_color")
        style = _merge_style_defaults(DEFAULT_TEXT_STYLE, p_style)
        if p_color and not p_style.get("font_color"):
            style["font_color"] = p_color

        ta_style = dict(ta.get("style") or {})
        if ta_style:
            converted_ta = self._text_style_to_clip_fields(ta_style)
            _key_map = {
                "font_size": "font_size",
                "fill": "font_color",
                "font_weight": "font_weight",
                "font_italic": "font_italic",
                "letter_spacing": "letter_spacing",
                "text_align": "text_align",
                "stroke_width": "stroke_width",
                "stroke_color": "stroke_color",
                "shadow_x": "shadow_x",
                "shadow_y": "shadow_y",
                "shadow_blur": "shadow_blur",
                "shadow_color": "shadow_color",
                "glow_color": "glow_color",
                "glow_width": "glow_width",
            }
            for ta_k, clip_k in _key_map.items():
                if ta_k in ta_style and ta_style[ta_k] is not None and clip_k in converted_ta:
                    if ta_k == "fill" and not isinstance(ta_style[ta_k], str):
                        continue
                    style[clip_k] = converted_ta[clip_k]
        if main_style.get("font_size") is not None and ta_style.get("font_size") is None:
            style["font_size"] = main_style["font_size"]
        # 文字动画是"画面主体"，字号有下限：LLM 偶尔给 28 这种字幕级字号，
        # 1080p 成片里几乎看不见（E2E 2026-10-30 实测）。字幕有自己的一套样式，
        # 这里只保证文字层在 1080p 基准下可读（1440/720 按比例另有缩放）。
        try:
            _min_size = 56.0 * (float(getattr(self, "_tl_width", 1920) or 1920) / 1920.0)
        except (TypeError, ValueError):
            _min_size = 56.0
        try:
            style["font_size"] = max(float(style.get("font_size") or 0), _min_size)
        except (TypeError, ValueError):
            style["font_size"] = _min_size
        if main_style.get("color"):
            style["font_color"] = main_style["color"]
        if main_style.get("letter_spacing") is not None:
            style["letter_spacing"] = main_style["letter_spacing"]

        # 合并 Persona 样式 + LLM style + main_style + 56px 下限，传给 apply_text_style_to_clip
        merged_style = copy.deepcopy(ta_style)
        if not merged_style.get("fill"):
            fill_val = main_style.get("color") or p_color or style.get("font_color")
            if fill_val:
                merged_style["fill"] = fill_val
        if p_style.get("font") and not merged_style.get("font"):
            merged_style["font"] = p_style["font"]
        for k in (
            "font_weight", "font_italic", "letter_spacing", "text_align",
            "stroke_width", "stroke_color", "shadow_x", "shadow_y",
            "shadow_blur", "shadow_color", "glow_color", "glow_width",
        ):
            if k not in merged_style or merged_style[k] is None:
                if p_style.get(k) is not None:
                    merged_style[k] = p_style[k]
                elif style.get(k) is not None:
                    merged_style[k] = style[k]
        try:
            merged_style["font_size"] = max(
                float(merged_style.get("font_size") or style.get("font_size") or 0),
                _min_size,
            )
        except (TypeError, ValueError):
            merged_style["font_size"] = _min_size

        # 用户裁定：所有文字动画统一走 MG HTML；具体 motion 由
        # text-motion-core 插件 provider 生成，engine 不内置 motion 实现。
        text_style = merged_style
        text_motion = dict(ta.get("motion") or {})
        base_mg_def = result.mg_def

        motion_spec_data = None
        motion_author_meta = None
        if self._motion_llm_enabled():
            from clipwright.animation.motion_spec import MotionAuthorRequest
            from clipwright.animation.motion_spec_validator import validate_motion_spec
            from clipwright.animation.text_engine import TextMotionRegistry
            provider = TextMotionRegistry.get("llm_motion")
            if provider is None:
                raise RuntimeError("MOTION_SPEC_MISSING: text-motion-llm provider 未加载")
            req = MotionAuthorRequest(
                text=main_style.get("text") or text_content,
                style=text_style, intent=text_motion,
                width=int(getattr(self, "_tl_width", 1920) or 1920),
                height=int(getattr(self, "_tl_height", 1080) or 1080),
                duration_sec=float(display_sec), caption_band_px=int(tg.CAPTION_BAND_PX),
                scene_context={"scene": str((vid_clip.metadata or {}).get("scene_title") or "")},
            )
            spec = await provider.author(req)
            v = validate_motion_spec(spec)
            if not v.ok:
                raise ValueError("MOTION_SPEC_INVALID: " + "; ".join(v.errors[:5]))
            import hashlib
            import json as _json
            motion_spec_data = spec.model_dump(by_alias=True)
            motion_author_meta = {
                "provider": provider.id, "version": provider.version,
                "spec_hash": hashlib.sha256(
                    _json.dumps(motion_spec_data, sort_keys=True, ensure_ascii=False).encode()
                ).hexdigest(),
            }

        clip_font = str(merged_style.get("font") or p_style.get("font") or "sans-serif")
        clip = Clip(
            id=_uid("tc"),
            kind=ClipKind.TEXT,
            asset_id="",
            track_id="",  # 由调用方 append 到 text_track，track_id 在构造后补
            start_sec=vid_clip.start_sec,
            duration_sec=display_sec,
            text=main_style.get("text") or text_content,
            font=clip_font,
            **style,
            keyframes=keyframes,
            metadata={
                "anim_type": anim_id,
                "anim_name": anim_name,
                "renderer": "mg_hyperframes",
                "mg_html": "",
                "mg_def": base_mg_def,
                "mg_params": {},
                "position": "center",  # 字幕带避让（caption 固定 bottom）
                "text_anim_type": type_id,
                "text_llm_method": result.method,
                "text_prompt_version": result.prompt_version,
                "style": merged_style,
                "motion": text_motion,
                "text_animation": ta,
                "duration_reason": str(ta.get("duration_reason") or ""),
                "avoid_caption_band_px": tg.CAPTION_BAND_PX,
                "stroke_width": merged_style.get("stroke_width", p_style.get("stroke_width", 0)),
                "stroke_color": merged_style.get("stroke_color", p_style.get("stroke_color", "#000000")),
                "apply_text_style": True,
                **({"motion_spec": motion_spec_data,
                    "motion_spec_hash": motion_author_meta["spec_hash"],
                    "text_provider_id": "llm_motion",
                    "motion_author": motion_author_meta} if motion_spec_data else {}),
            },
        )
        from clipwright.animation.text_mg import apply_text_style_to_clip
        try:
            return apply_text_style_to_clip(
                clip, style=merged_style, motion=text_motion,
                width=int(getattr(self, "_tl_width", 1920) or 1920),
                height=int(getattr(self, "_tl_height", 1080) or 1080),
                fps=float(getattr(self, "_tl_fps", 30.0) or 30.0),
                params=(base_mg_def.get("params") or {}) if isinstance(base_mg_def, dict) else {},
            )
        except Exception as exc:  # noqa: BLE001 — provider 缺失/非法时明确失败
            _note(
                "text_motion_unavailable" if "UNAVAILABLE" in type(exc).__name__.upper()
                else "text_motion_plan_invalid",
                f"{type(exc).__name__}: {exc}",
                scope=str((vid_clip.metadata or {}).get("scene_title") or ""),
                impact="该段文字没有产物；不回退 ASS/白字/模板",
            )
            self._record_failed_animation(
                vid_clip, anim_id, anim_name,
                f"文字 motion provider 失败: {type(exc).__name__}: {exc}",
            )
            return None

    @staticmethod
    def _handle_caption(
        text_track: Track,
        vid_clip: Clip,
        text_content: str,
        persona_style: dict[str, Any],
    ) -> None:
        """长文本 → CAPTION clip，使用 FFmpeg drawtext 渲染。"""
        # 与文字动画同样钳制，不越出宿主片段
        clip_duration = max(0.2, float(vid_clip.duration_sec or 0.2))
        # 完整字幕样式字段（统一默认 + persona_style 覆盖，任务 32）
        style = _merge_style_defaults(DEFAULT_CAPTION_STYLE, persona_style)
        caption_clip = Clip(
            id=_uid("cc"),
            kind=ClipKind.CAPTION,
            asset_id="",
            track_id=text_track.id,
            start_sec=vid_clip.start_sec,
            duration_sec=clip_duration,
            text=text_content,
            font="sans-serif",
            **style,
            metadata={
                "category": "caption",
                "position": persona_style.get("position", "bottom"),
                "renderer": "drawtext",
            },
        )
        text_track.clips.append(caption_clip)
        text_track.clips.sort(key=lambda c: c.start_sec)

    # ── 逻辑动画处理 ──────────────────────────────────────

    async def _handle_logic_animation(
        self,
        anim_track: Track,
        vid_clip: Clip,
        anim_id: str,
        anim_name: str,
        marker: dict[str, Any],
        persona_style: dict[str, Any] | None = None,
    ) -> None:
        """在动画轨创建独立的逻辑动画 clip。优先 Hyperframes 渲染 SVG，不可用时降级到 drawtext。

        MG 动画（ID 以 mg_ 开头）使用 MGRenderer 渲染 HTML/CSS 动画。"""
        if self._retry_clip_ids and str(getattr(vid_clip, "id", "")) not in self._retry_clip_ids:
            return
        text_content = self._extract_text_content(vid_clip, marker)
        # 防御：旧 marker 的 text 可能是原始 JSON 串，先剥离
        text_content = self._strip_json_payload(text_content)
        if _INTERNAL_CLIP_LABEL_RE.match(str(text_content or "").strip()):
            text_content = self._extract_text_content(vid_clip, None)
        if not text_content:
            text_content = "逻辑关系"
        window_dur = self._effective_anim_window(vid_clip)
        duration = window_dur

        # ── mg_dynamic：自由形式 LLM MG（结构 Agent 直接给描述/文本），保持既有路径。
        # 它没有固定类型提示词，属于"按需描述生成"，与 38 个类型化路径并存。
        if anim_id == "mg_dynamic":
            await self._handle_llm_mg(
                anim_track, vid_clip, anim_id, anim_name,
                text_content, duration, marker, persona_style,
            )
            return

        # ── 主路径（用户 2026-10-29）：所有逻辑动画按「类型提示词 + 视频类型 + persona」
        # 由 LLM 生成 mg_def（不再是静态 SVG 贴图，也不是统一塞给 mg_dynamic）。
        if self._typed_generation_enabled():
            # 成功导向：同一段最多连跑 3 次（首次 + 2 次重跑）。LLM 偶发空/坏 JSON
            # 是 transient，重跑通常就正常；3 次仍失败才升级给主 Agent 重派。
            typed_ok = False
            last_issue = ""
            for attempt in range(3):
                typed_ok = await self._handle_typed_animation(
                    anim_track, vid_clip, anim_id, anim_name, text_content, duration,
                    marker, persona_style, retry=(attempt > 0),
                )
                if typed_ok:
                    return
                last_issue = f"第 {attempt + 1} 次生成失败：{getattr(self, '_last_typed_error', '')}"
                logger.warning(
                    "AnimationAgent: 类型化 %s %s，%s",
                    anim_name, last_issue, "重跑" if attempt < 2 else "升级给主 Agent",
                )
            _note(
                "animation_llm_failed",
                f"{anim_id} 连续 3 次 LLM 生成失败；不回退预设模板，提交主 Agent 重派该片段",
                scope=str(marker.get("scene_title") or anim_id),
                impact="暂时没有该段动画（主 Agent 必须按 clip_id 重派 animation）",
            )
            self._record_failed_animation(vid_clip, anim_id, anim_name, last_issue)
            self._add_trace_warning(
                f"【逻辑动画】{anim_name}({anim_id}) 连续 3 次失败，需主 Agent 重派该片段",
                {"clip_id": str(getattr(vid_clip, "id", "") or ""), "anim_id": anim_id},
            )
            return

        # LLM 动画生成被显式关闭（settings.animation_llm_generation=false）时，
        # 才允许走旧的模板/SVG 路径；这是运维开关，不是失败回退。
        if anim_id.startswith("mg_"):
            await self._handle_mg_animation(
                anim_track, vid_clip, anim_id, anim_name,
                text_content, duration, marker, persona_style,
            )
            return
        await self._handle_svg_fallback(
            anim_track, vid_clip, anim_id, anim_name, text_content, duration, persona_style,
        )

    # ── 类型化 LLM 生成（主路径） ─────────────────────────

    def _typed_generation_enabled(self) -> bool:
        """类型化生成开关（settings.animation_llm_generation，默认开）。"""
        try:
            from clipwright.config import settings

            enabled = bool(getattr(settings, "animation_llm_generation", True))
        except Exception:  # noqa: BLE001
            enabled = True
        if enabled and not getattr(self, "_type_registry_checked", False):
            # 首次启用时做一次注册表自检：缺提示词/fallback 不合法只告警不阻断，
            # 免得一个漏写的 md 让整部片子没有动画。
            self._type_registry_checked = True
            try:
                from clipwright.animation.type_specs import validate_registry

                problems = validate_registry()
                if problems:
                    logger.warning("AnimationAgent: 动画类型注册表自检: %s", "；".join(problems))
            except Exception:  # noqa: BLE001
                logger.warning("AnimationAgent: 动画类型注册表自检失败", exc_info=True)
        return enabled

    def _category_anim_context(self):
        """从 category 插件上下文提取动画白名单字段（不把整份配置塞进提示词）。"""
        from clipwright.animation.type_specs import CategoryAnimationContext

        ctx = getattr(self, "_mg_category_context", {}) or {}
        notes: list[str] = []
        for key in ("mg_style_guidance", "stage_prompt"):
            val = ctx.get(key)
            if isinstance(val, str) and val.strip():
                notes.append(val.strip()[:400])
        brief_style = ctx.get("brief_animation_style")
        if isinstance(brief_style, dict) and brief_style:
            notes.append("简报动画风格：" + json.dumps(brief_style, ensure_ascii=False)[:300])
        return CategoryAnimationContext(
            plugin_id=str(ctx.get("plugin_id") or ""),
            tone=str(ctx.get("tone") or ""),
            density=str(ctx.get("pacing") or ""),
            audience=str(ctx.get("display_name") or ""),
            notes=tuple(notes),
        )

    def _category_anim_context_dict(self) -> dict[str, Any]:
        """可 JSON 序列化的 category 上下文（供批量预生成透传）。"""
        d = dataclasses.asdict(self._category_anim_context())
        d["notes"] = list(d.get("notes") or ())
        return d

    def _persona_anim_context_dict(self, persona_style: dict[str, Any] | None) -> dict[str, Any]:
        """可 JSON 序列化的 persona 上下文（供批量预生成透传）。"""
        d = dataclasses.asdict(self._persona_anim_context(persona_style))
        d["palette"] = list(d.get("palette") or ())
        return d

    @staticmethod
    def _effective_anim_window(vid_clip: Any) -> float:
        """计算有效动画时间窗：若 B0.8 写入 scene_duration_sec（分片 B-roll），取整幕窗口。"""
        clip_dur = float(getattr(vid_clip, "duration_sec", 0.0) or 0.0)
        meta = getattr(vid_clip, "metadata", None) or {}
        try:
            scene_dur = float(meta.get("scene_duration_sec") or 0.0)
        except (TypeError, ValueError):
            scene_dur = 0.0
        return max(clip_dur, scene_dur) if scene_dur > 0 else clip_dur

    @staticmethod
    def _compute_no_xfade(timeline: Any, context: Any) -> bool:
        """检测时间线或上下文是否启用了禁止 xfade / 口播锚定锁定。"""
        tl_meta = dict(getattr(timeline, "metadata", None) or {})
        extra = dict(getattr(context, "extra_params", None) or {})
        for source in (tl_meta, extra):
            if (
                source.get("no_xfade")
                or source.get("disable_xfade")
                or source.get("narration_anchored")
                or source.get("allow_xfade") is False
            ):
                return True
        return bool(extra.get("audio_path")) or str(extra.get("video_mode") or "") == "voiceover"

    @staticmethod
    def _extract_payload_fields(
        marker: dict[str, Any] | None,
        text_content: str,
    ) -> tuple[str, str, Any, Any]:
        """从 marker['payload'] 或 JSON 串中提取 (description, text_parts, style, data)。"""
        payload = marker.get("payload") if isinstance(marker, dict) else None
        if not isinstance(payload, dict) and text_content and text_content.strip().startswith("{"):
            try:
                parsed, _ = json.JSONDecoder().raw_decode(text_content.strip())
                if isinstance(parsed, dict):
                    payload = parsed
            except Exception:
                payload = None
        if isinstance(payload, dict):
            desc = str(payload.get("description") or "") or text_content
            t_parts = str(payload.get("text") or "")
            p_style = payload.get("style")
            p_data = payload.get("data")
            return desc, t_parts, p_style, p_data
        return text_content, "", None, None

    def _persona_anim_context(self, persona_style: dict[str, Any] | None):
        """从 persona 风格 + persona prompt 提取动画白名单字段。"""
        from clipwright.animation.type_specs import PersonaAnimationContext

        style = persona_style or {}
        palette = tuple(
            str(style[k]) for k in ("primary_color", "secondary_color", "accent_color", "font_color")
            if style.get(k)
        )
        guide = str(getattr(self, "_persona_prompt", "") or "")
        # PRD §16 R5：统一上限（旧实现 400/600/1500/2000 四处不同截断）
        from clipwright.services.visual_context import DEFAULT_PERSONA_PROMPT_MAX
        try:
            from clipwright.config import settings as _settings
            _limit = int(getattr(_settings, "persona_prompt_max_chars", DEFAULT_PERSONA_PROMPT_MAX))
        except Exception:  # noqa: BLE001
            _limit = DEFAULT_PERSONA_PROMPT_MAX
        desc = " ".join(x for x in (str(style.get("style_description") or ""), guide[:_limit]) if x)
        return PersonaAnimationContext(
            persona_id=str(style.get("persona_id") or style.get("name") or ""),
            palette=palette,
            font=str(style.get("font") or ""),
            motion_speed=str(style.get("motion_speed") or ""),
            style_description=desc,
        )


    def _persist_timeline_tick(self, timeline: Any) -> None:
        """把一个已完成动画的时间线立刻写回项目（动画轴增量可见）。

        阶段级输出要等整个 animation 阶段结束才 merge 进黑板；用户看到
        「动画 N/48 完成」但动画轴仍是 0 条。这里每完成一段就 save 一次，
        前端轮询项目即可看到增量（见 EditorPage 的 pipeline 轮询）。
        """
        pid = str(getattr(self, "_project_id", "") or "").strip()
        if not pid:
            return
        try:
            from clipwright.services.project_manager import ProjectManager

            data = timeline.model_dump(mode="json") if hasattr(timeline, "model_dump") else timeline
            ProjectManager().save(pid, {"timeline": data})
        except Exception as exc:  # noqa: BLE001 — 增量落盘失败不阻断动画阶段
            logger.warning("AnimationAgent: 动画逐段写回项目失败 %s: %s", pid, exc)

    # ── 动画逐段落盘 / 复用（2026-11-15）──────────────────────────────
    # 背景：阶段级重派会让 46 段动画全部重新生成，即使只有 1 段失败。
    # 这里每生成成功一段就立刻落盘；重跑时按内容指纹复用成功产物，
    # 只重新生成失败的片段（弱动效/模板回退不缓存，下一次重跑会重试）。

    def _mg_cache_dir(self) -> Path | None:
        root = str(getattr(self, "_ws_root", "") or "").strip()
        if not root:
            return None
        try:
            d = Path(root) / "cache" / "mg" / "animations"
            d.mkdir(parents=True, exist_ok=True)
            return d
        except OSError:
            return None

    @staticmethod
    def _mg_cache_key(type_id: str, text: str, duration: float,
                      persona_style: dict[str, Any] | None,
                      width: int, height: int) -> str:
        import json as _json

        fp = str((persona_style or {}).get("persona_fingerprint") or "")
        raw = _json.dumps(
            # 时长按 0.5s 分桶：edit 重做后场景边界可能漂移几十毫秒，
            # 精确到 0.001s 会让所有动画缓存失效（等于没缓存）。
            [type_id, str(text or ""), round(float(duration or 0) * 2) / 2, fp, int(width), int(height)],
            ensure_ascii=False, sort_keys=True,
        )
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]

    def _mg_cache_lookup(self, type_id: str, text: str, duration: float,
                         persona_style: dict[str, Any] | None) -> dict[str, Any] | None:
        import json as _json

        d = self._mg_cache_dir()
        if d is None:
            return None
        key = self._mg_cache_key(type_id, text, duration, persona_style,
                                 self._tl_width, self._tl_height)
        path = d / f"{key}.json"
        if not path.is_file():
            return None
        try:
            data = _json.loads(path.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001 — 坏缓存当作未命中
            return None
        if not data.get("quality_ok") or not data.get("html") or not data.get("mg_def"):
            return None
        return data

    def _mg_cache_store(self, type_id: str, text: str, duration: float,
                        persona_style: dict[str, Any] | None, result: Any) -> None:
        import json as _json
        import time as _time

        d = self._mg_cache_dir()
        if d is None:
            return
        try:
            issues = list(getattr(result, "issues", []) or [])
            html = str(getattr(result, "html", "") or "")
            mg_def = getattr(result, "mg_def", None)
            method = str(getattr(result, "method", "") or "")
            if not html or not isinstance(mg_def, dict):
                return
            # 弱动效 / 模板回退不缓存：重跑时仍需重新生成这一段
            weak = any(("静止" in i) or ("动效" in i) or ("偏弱" in i) for i in issues)
            fallback = ("fallback" in method) or ("template" in method)
            quality_ok = bool(getattr(result, "ok", False)) and not weak and not fallback
            key = self._mg_cache_key(type_id, text, duration, persona_style,
                                     self._tl_width, self._tl_height)
            payload = {
                "key": key, "type_id": type_id, "text": str(text or ""),
                "duration_s": float(duration or 0),
                "persona_fingerprint": (persona_style or {}).get("persona_fingerprint"),
                "width": int(self._tl_width), "height": int(self._tl_height),
                "html": html, "mg_def": mg_def,
                "params": (getattr(result, "raw", {}) or {}).get("params") or {},
                "method": method,
                "motion": getattr(result, "motion", {}) or {},
                "issues": issues[:6],
                "quality_ok": quality_ok,
                "created_at": _time.time(),
            }
            path = d / f"{key}.json"
            tmp = path.with_suffix(path.suffix + ".part")
            tmp.write_text(_json.dumps(payload, ensure_ascii=False), encoding="utf-8")
            tmp.replace(path)
        except Exception as exc:  # noqa: BLE001 — 落盘失败不影响本段出片
            logger.warning("AnimationAgent: 动画逐段落盘失败: %s", exc)

    def _apply_cached_typed(self, anim_track: Track, vid_clip: Clip,
                            anim_name: str, spec: Any, text_content: str,
                            cached: dict[str, Any]) -> bool:
        mg_def = cached.get("mg_def") or {}
        mg_dur = float(mg_def.get("duration_sec") or cached.get("duration_s") or 0)
        window_dur = self._effective_anim_window(vid_clip)
        if mg_dur and window_dur < mg_dur - 0.05:
            return False
        clip_dur = min(float(cached.get("duration_s") or window_dur), window_dur)
        anim_clip = Clip(
            id=_uid("tmg"), kind=ClipKind.ANIMATION, asset_id="",
            track_id=anim_track.id, start_sec=vid_clip.start_sec,
            duration_sec=clip_dur or mg_dur or window_dur,
            text=text_content,
            metadata={
                "anim_type": spec.id, "anim_name": anim_name,
                "category": "mg_dynamic", "logic_category": "logic",
                "renderer": "mg_hyperframes",
                "mg_html": str(cached.get("html") or ""),
                "mg_def": mg_def,
                "mg_params": cached.get("params") or {},
                "motion": cached.get("motion") or {},
                "type_issues": list(cached.get("issues") or []),
                "reused_from_cache": True,
                "position": "center",
            },
        )
        if self._find_overlapping_clip(anim_track, anim_clip) is not None:
            return True
        anim_track.clips.append(anim_clip)
        anim_track.clips.sort(key=lambda c: c.start_sec)
        logger.info("AnimationAgent: 复用已落盘动画 %s（type=%s）", anim_name, spec.id)
        return True

    async def _handle_typed_animation(
        self,
        anim_track: Track,
        vid_clip: Clip,
        anim_id: str,
        anim_name: str,
        text_content: str,
        duration: float,
        marker: dict[str, Any],
        persona_style: dict[str, Any] | None = None,
        *,
        retry: bool = False,
    ) -> bool:
        """按类型生成动画；返回 True 表示已创建 clip。

        `retry=True` 是同一段的第二次生成（首次失败后由调用方触发）：跳过
        “同片内容去重”记录，否则会把自己当成重复片段直接返回 True。
        """
        from clipwright.animation.mg.type_generation import fingerprint_of

        if not await self._hyperframes_available():
            logger.warning("AnimationAgent: Hyperframes 不可用，类型化动画 [%s] 回退", anim_name)
            return False

        spec = self._resolve_type_spec(anim_id)
        if spec is None:
            logger.warning("AnimationAgent: 未注册的动画类型 %s，回退", anim_id)
            return False

        # B0.9: 先检查场景窗口时长，再写入 _anim_fingerprints（防止短片段毒害后续同内容片段去重表）
        window_dur = self._effective_anim_window(vid_clip)
        if window_dur < 0.45:
            self._add_trace_warning(
                f"MG 动画 {spec.id} 场景窗口过短 ({window_dur:.2f}s < 0.45s)，已跳过"
            )
            return True

        clip_id = str(getattr(vid_clip, "id", "") or "")
        # 同片去重：同类型同内容只播一次（用户要求「同片不重复播」）。
        # 逻辑动画是并发执行的：对同指纹的在途生成通过 Future 协调，避免先行者失败/超窗回滚时后继者误跳过。
        fp = fingerprint_of(spec.id, text_content)
        seen = getattr(self, "_anim_fingerprints", None)
        if seen is None:
            seen = {}
            self._anim_fingerprints = seen
        inflight = getattr(self, "_anim_fp_inflight", None)
        if inflight is None:
            inflight = {}
            self._anim_fp_inflight = inflight
        lock = getattr(self, "_anim_fp_lock", None)
        if lock is None:
            lock = asyncio.Lock()
            self._anim_fp_lock = lock

        loop = asyncio.get_running_loop()
        owner_fut: asyncio.Future[bool] | None = None
        while True:
            waiter: asyncio.Future[bool] | None = None
            async with lock:
                if retry:
                    # 重试同一段：清掉自身之前可能残留的去重记录。
                    cur_seen = seen.get(fp)
                    if isinstance(cur_seen, dict) and cur_seen.get("clip_id") == clip_id:
                        seen.pop(fp, None)
                if fp in seen:
                    prev = seen[fp]
                    logger.info(
                        "AnimationAgent: 同片重复动画跳过 %s（内容已出现过 @ %.1fs，本次 %.1fs）",
                        anim_name, prev.get("start", 0.0), vid_clip.start_sec,
                    )
                    self._add_trace_warning(
                        f"动画内容重复已跳过：{anim_name}（此前出现在 {prev.get('start', 0.0):.1f}s）"
                    )
                    return True  # 视为已处理（跳过重复也是有意的结果）
                if fp in inflight:
                    waiter = inflight[fp]
                else:
                    owner_fut = loop.create_future()
                    inflight[fp] = owner_fut
                    break
            if waiter is not None:
                await waiter

        claimed = False
        try:
            _, _, payload_style, payload_data = self._extract_payload_fields(marker, "")
            effective_persona_style = _merge_payload_style(persona_style, payload_style)

            prefetched_typed = getattr(self, "_mg_typed_cache", {}).pop(clip_id, None)
            if prefetched_typed and prefetched_typed.get("mg_def"):
                _before_n = len(anim_track.clips)
                if self._apply_cached_typed(
                    anim_track, vid_clip, anim_name, spec, text_content, prefetched_typed,
                ):
                    claimed = len(anim_track.clips) > _before_n
                    return True

            cached = self._mg_cache_lookup(
                spec.id, text_content, duration, effective_persona_style
            )
            if cached is not None:
                _before_n = len(anim_track.clips)
                if self._apply_cached_typed(
                    anim_track, vid_clip, anim_name, spec, text_content, cached
                ):
                    claimed = len(anim_track.clips) > _before_n
                    return True

            try:
                from clipwright.animation.mg.generator import MGGenerator

                mg_gen = MGGenerator()
            except Exception as e:  # noqa: BLE001
                logger.warning("AnimationAgent: 类型化生成器初始化失败: %s", e)
                return False

            web_context = ""
            if clip_id in getattr(self, "_fact_clip_ids", set()):
                # 只走能力面（web_search 由工具/插件提供）；缺能力就是"没有事实参考"，
                # 不再直连 WebSearchService —— 那等于绕开插件层（用户 2026-11-02 指出）。
                try:
                    found = await self.call_tool(
                        "web_search", query=str(text_content or "")[:120], max_results=3)
                    out = getattr(found, "output", None) or {}
                    rows = list(out.get("results") or []) if isinstance(out, dict) else []
                    web_context = "\n".join(
                        f"标题: {r.get('title', '')}\n摘要: {r.get('summary') or r.get('snippet', '')}"
                        for r in rows[:3]
                    )
                except Exception as exc:  # noqa: BLE001 — 能力不可用/搜索失败不影响生成
                    logger.info("AnimationAgent: web_search 能力不可用（%s），本轮无事实参考", exc)
                    web_context = ""

            scene_meta = vid_clip.metadata or {}
            scene_context: dict[str, Any] = {
                "clip_id": clip_id,
                "animation_mode": "overlay",
                "animation_layer": str((getattr(anim_track, "metadata", None) or {}).get("layer") or "main_anim"),
                "title": scene_meta.get("title", ""),
                "keywords": scene_meta.get("keywords", []),
                "description": scene_meta.get("description", ""),
            }
            gen_content = text_content
            has_payload_data = (
                bool(payload_data)
                if isinstance(payload_data, (dict, list))
                else bool(str(payload_data or "").strip())
            )
            if has_payload_data:
                scene_context["data"] = payload_data
                gen_content = (
                    f"{text_content}\n\n## 结构化数据（请准确呈现在图表/元素中）\n"
                    + json.dumps(payload_data, ensure_ascii=False)
                )
            if isinstance(payload_style, str) and payload_style.strip():
                scene_context["style_hint"] = payload_style.strip()

            # M4/B4.7：口播节拍 / 字幕带 / 人物安全区注入 scene_context 与生成描述
            _comp_fields = self._composition_scene_context_fields(vid_clip)
            if _comp_fields:
                scene_context.update(_comp_fields)
            _bg_ctx = await self._clip_background_context(vid_clip, duration)
            if _bg_ctx:
                scene_context.update(_bg_ctx)
            _comp_prompt = self._format_composition_context_prompt(
                getattr(self, "_composition_context", {}) or {}, clip_id=str(getattr(vid_clip, "id", "") or "")
            )
            if _comp_prompt:
                # 严禁拼入 gen_content（text_content），否则会污染内容覆盖率校验并被当成上屏文案；
                # 改经 scene_context['composition_prompt'] 注入 LLM 提示词。
                scene_context["composition_prompt"] = _comp_prompt

            async with lock:
                seen_snapshot = list(seen.values())
            prior = [
                f"{info.get('type')}@ {info.get('start', 0.0):.0f}s" for info in seen_snapshot
                if info.get("start") != vid_clip.start_sec
            ]
            try:
                result = await mg_gen.generate_for_type(
                    spec=spec,
                    content=gen_content,
                    duration_s=duration,
                    category=self._category_anim_context(),
                    persona=self._persona_anim_context(effective_persona_style),
                    persona_style=effective_persona_style,
                    scene_context=scene_context,
                    category_context=getattr(self, "_mg_category_context", {}) or {},
                    vision_prompt=getattr(self, "_vision_prompt", "") or "",
                    web_context=web_context,
                    prior_fingerprints=prior,
                    width=self._tl_width,
                    height=self._tl_height,
                    fps=self._tl_fps,
                    pipeline_id=getattr(self, "_pid", None),
                )
            except Exception as e:  # noqa: BLE001 — 任何异常都必须能回退
                logger.exception("AnimationAgent: 类型化生成异常 %s: %s", anim_name, e)
                return False

            if not result.ok or not result.html:
                logger.warning(
                    "AnimationAgent: 类型化生成未通过门禁 %s（type=%s）：%s",
                    anim_name, spec.id, "；".join(result.issues[:3]) or result.method,
                )
                self._last_typed_error = ("；".join(result.issues[:3]) or str(result.method or "unknown"))
                self._add_trace_warning(
                    f"类型化生成未通过，回退：{anim_name}（{spec.id}）" +
                    (f" — {result.issues[0]}" if result.issues else "")
                )
                return False

            # P1-03：场景窗口短于 MG 自身时长 → 跳过并告警，并回滚去重指纹防止毒害后续片段。
            mg_dur = float(result.mg_def.get("duration_sec") or duration)
            if window_dur < mg_dur - 0.05:
                self._add_trace_warning(
                    f"MG 动画 {spec.id} 时长 {mg_dur:.2f}s 超过场景窗口 "
                    f"{window_dur:.2f}s，已跳过（窗口不足）"
                )
                return True
            clip_dur = min(mg_dur, window_dur)
            _reviewed_visual: dict[str, Any] | None = None
            _reviewed_findings: list[dict[str, Any]] = []
            if self._visual_gate_enabled():
                reviewed = await self._generate_mg_via_agentic(
                    description=text_content, text_content=text_content,
                    persona_style=effective_persona_style, scene_context=scene_context,
                    category_context=getattr(self, "_mg_category_context", {}) or {},
                    vision_prompt=getattr(self, "_vision_prompt", "") or "",
                    web_context=web_context, duration_s=duration,
                    seed_mg={
                        "success": True, "mg_def": result.mg_def,
                        "html": result.html,
                        "params": (result.raw or {}).get("params") or {},
                    },
                )
                if reviewed.get("mg_def"):
                    result.mg_def = reviewed["mg_def"]
                    result.html = str(reviewed.get("html") or result.html or "")
                    if isinstance(reviewed.get("motion"), dict):
                        result.motion = reviewed["motion"]
                    _reviewed_visual = reviewed.get("visual_review")
                    _reviewed_findings = list(reviewed.get("visual_findings") or [])
                    if reviewed.get("success") is False:
                        self._last_typed_error = str(reviewed.get("error") or "visual_review_failed")
                        return False
            anim_clip = Clip(
                id=_uid("tmg"),
                kind=ClipKind.ANIMATION,
                asset_id="",
                track_id=anim_track.id,
                start_sec=vid_clip.start_sec,
                duration_sec=clip_dur,
                text=text_content,
                metadata={
                    "anim_type": spec.id,
                    "anim_name": spec.name or anim_name,
                    "category": "mg_dynamic",       # 渲染链路按 renderer 判断；此值保持兼容
                    "logic_category": "logic",       # 语义来源：逻辑动画
                    "renderer": "mg_hyperframes",
                    "mg_html": result.html,
                    "mg_def": result.mg_def,
                    "mg_params": (result.raw or {}).get("params") or {},
                    "type_prompt_version": result.prompt_version,
                    "motion": result.motion,
                    "type_issues": result.issues[:6],
                    # 可读性硬门禁的自动修复记录（补了哪些 text_shadow）
                    "readability_fix": getattr(result, "readability_fix", []) or [],
                    "visual_review": _reviewed_visual,
                    "visual_findings": _reviewed_findings,
                    "visual_status": (_reviewed_visual or {}).get("status"),
                    "persona_fingerprint": effective_persona_style.get("persona_fingerprint"),
                    "persona_source": effective_persona_style.get("persona_source"),
                    "position": "center",
                },
            )
            self._mg_cache_store(spec.id, text_content, duration, effective_persona_style, result)
            if self._find_overlapping_clip(anim_track, anim_clip) is not None:
                logger.info("AnimationAgent: 动画窗口冲突，跳过 %s（同窗口已有动画）", anim_name)
                return True
            anim_track.clips.append(anim_clip)
            anim_track.clips.sort(key=lambda c: c.start_sec)
            claimed = True
            logger.info(
                "AnimationAgent: [类型化LLM]%s → type=%s, method=%s, html=%d chars, moving=%s",
                anim_name, spec.id, result.method, len(result.html),
                result.motion.get("moving_count"),
            )
            return True
        finally:
            async with lock:
                if claimed:
                    seen[fp] = {
                        "start": float(vid_clip.start_sec),
                        "type": spec.id,
                        "clip_id": clip_id,
                    }
                if owner_fut is not None and inflight.get(fp) is owner_fut:
                    inflight.pop(fp, None)
                if owner_fut is not None and not owner_fut.done():
                    owner_fut.set_result(claimed)

    def _resolve_type_spec(self, anim_id: str):
        """解析动画类型规格；未知类型用通用 spec 兜底（不阻塞生成）。"""
        from clipwright.animation.type_specs import AnimationTypeSpec, get_spec

        spec = get_spec(anim_id)
        if spec is not None:
            return spec
        try:
            from clipwright.animation.catalog import AnimationCatalog

            for item in AnimationCatalog.get_logic_animations():
                if str(item.get("id")) == anim_id:
                    return AnimationTypeSpec(
                        id=anim_id,
                        name=str(item.get("name") or anim_id),
                        intent=str(item.get("desc") or anim_id),
                    )
        except Exception:  # noqa: BLE001
            pass
        return None

    async def _handle_svg_fallback(
        self,
        anim_track: Track,
        vid_clip: Clip,
        anim_id: str,
        anim_name: str,
        text_content: str,
        duration: float,
        persona_style: dict[str, Any] | None = None,
    ) -> None:
        """回退 2：图解 SVG（`diagram_svg.py`）。

        改造后 SVG 自带真实 CSS 关键帧（入场 + 持续动作 + 退场），不再是静态贴图。
        仅在类型化 LLM 生成失败 / 开关关闭 / Hyperframes 不可用时走到这里。
        """
        diagram_params = self._build_diagram_params(anim_id, text_content, duration)

        diagram_style = {}
        if persona_style:
            diagram_style = {
                "primary_color": persona_style.get("primary_color", "#4f8cff"),
                "secondary_color": persona_style.get("secondary_color", "#ff6b6b"),
                "accent_color": persona_style.get("accent_color", "#fbbf24"),
                "text_color": persona_style.get("font_color", "#ffffff"),
                "font_size": persona_style.get("font_size", 36),
            }

        # ── 创建逻辑动画 clip（非 MG） ──
        # 异步探测 Hyperframes 是否可用（含冷启动等待，最多 120s），
        # 避免首个 pipeline 因缓存探针冷启动返回 False 而误降级为静态 drawtext。
        # 只有真正等待超时（不可用）才走降级分支。
        hf_available = await self._hyperframes_available()
        renderer = "hyperframes" if hf_available else "drawtext"
        if not hf_available:
            # 降级：Hyperframes 不可用 → 跳过创建 clip，绝不把 LLM 生成的动画
            # 设计描述（text_content）打印成屏幕文字（修复前会产生
            # "因果: 镜像→他者→…" 的字幕污染）。仅记录 warning + trace 事件。
            logger.warning(
                "AnimationAgent: Hyperframes 不可用，逻辑动画 [%s] 已跳过"
                "（不再降级为文字显示）", anim_name,
            )
            try:
                from clipwright.services.trace import add_event as _evt
                _evt(getattr(self, '_pid', ''), "animation", "warning",
                     f"Hyperframes 不可用，【逻辑动画】{anim_name} 已跳过",
                     {"anim_id": anim_id, "degradation": "hyperframes_not_available",
                      "skipped": True})
            except Exception:
                pass
            return

        anim_clip = Clip(
            id=_uid("lc"),
            kind=ClipKind.ANIMATION,
            asset_id="",
            track_id=anim_track.id,
            start_sec=vid_clip.start_sec,
            duration_sec=duration,
            text=text_content,
            metadata={
                "anim_type": anim_id,
                "anim_name": anim_name,
                "category": "logic",
                "diagram_params": diagram_params,
                "diagram_style": diagram_style,
                "renderer": renderer,
                "font_size": 48,
                "font_color": diagram_style.get("text_color", "#ffffff"),
                "position": "center",
            },
        )
        # P2-35: 共享动画轨窗口冲突去重——同窗口已有动画时跳过新片段
        # （旧实现仅 text 轨做重叠检测，logic/MG/LLM-MG 三处直接 append
        #  造成同屏动画互相覆盖）
        if self._find_overlapping_clip(anim_track, anim_clip) is not None:
            logger.info("AnimationAgent: 动画窗口冲突，跳过 %s（同窗口已有动画）", anim_name)
        else:
            anim_track.clips.append(anim_clip)
            anim_track.clips.sort(key=lambda c: c.start_sec)

    # ── MG 动画处理 ──────────────────────────────────────

    async def _handle_mg_animation(
        self,
        anim_track: Track,
        vid_clip: Clip,
        anim_id: str,
        anim_name: str,
        text_content: str,
        duration: float,
        marker: dict[str, Any],
        persona_style: dict[str, Any] | None = None,
    ) -> None:
        """处理 MG 动画标记 — 通过 MGRenderer 生成 HTML 动画。"""
        from clipwright.animation.mg.fallback import FallbackEngine
        from clipwright.animation.mg_renderer import MGRenderer

        # 防御：旧时间线中 marker["text"] 可能是原始 JSON 串，
        # 解析出 text/description，避免 JSON 片段被渲染为屏上大字。
        text_content = self._strip_json_payload(text_content)

        # 加载 MG 动画定义
        mg_def = MGRenderer.load_animation(anim_id)
        if isinstance(mg_def, str):
            try:
                mg_def = json.loads(mg_def)
            except json.JSONDecodeError:
                mg_def = None
        if not isinstance(mg_def, dict):
            # 降级：MG 定义缺失 → 跳过创建 clip，不把设计描述打印成屏幕文字
            logger.warning("MG 动画未找到: %s，已跳过（不再降级为文字显示）", anim_id)
            self._add_trace_warning(f"MG 动画未找到: {anim_id}，动画已跳过")
            return

        # 背景守卫：模板 MG 与 LLM MG 一致——vision_prompt 为空时强制 bg 透明，
        # 动画叠加在实拍素材上，不允许不透明全幅背景（用户要求，T3 补充覆盖模板路径）
        from clipwright.animation.mg.generator import MGGenerator
        mg_def = MGGenerator()._ensure_no_background(
            mg_def, getattr(self, "_vision_prompt", "") or ""
        )

        # 解析输入参数: 格式 "文字|副标题|值"，按模板实际 params 定义按位置填充
        # （双保护(d): 不硬编码 text/value/unit/subtitle 4 键 — 固定模板各有不同
        # 参数键，如 mg_comparison_split 的 left/right/left_sub/right_sub/vs/accent）
        param_defs = mg_def.get("params", {})
        param_keys = list(param_defs.keys())
        if not param_keys:
            # 无 params 声明 → 从元素内容扫描占位符
            seen: list[str] = []
            for m in re.findall(
                r"\{([a-zA-Z_][a-zA-Z0-9_]*)\}", json.dumps(mg_def, ensure_ascii=False)
            ):
                if m not in seen:
                    seen.append(m)
            param_keys = seen

        mg_params: dict[str, str] = {}
        if text_content:
            parts = FallbackEngine.extract_keywords(text_content)
            for i, key in enumerate(param_keys):
                if i < len(parts):
                    mg_params[key] = parts[i]
                else:
                    default = param_defs.get(key)
                    mg_params[key] = default.get("default", "") if isinstance(default, dict) else ""
            if parts and "text" not in param_keys:
                mg_params["text"] = parts[0]

        style = persona_style or {}
        if "primary_color" in style and "accent" in mg_params:
            # Persona 主色覆盖默认 accent
            mg_params["accent"] = style["primary_color"]
        # PRD §16 R6：模板/插件路径也要能看到 persona（此前只拿到一个 accent 颜色）。
        # style_hint 是给人读的一行摘要：配色/palette/动画风格/节奏；模板若声明
        # {style_hint} 占位符即可直接渲染，未声明时仅进入 metadata 与 trace。
        style_hint = str(style.get("style_hint") or "").strip()
        if style_hint:
            mg_params.setdefault("style_hint", style_hint)

        mg_dur = mg_def.get("duration_sec", duration)
        window_dur = self._effective_anim_window(vid_clip)
        # P1-03: 场景窗口短于 MG 自身时长时跳过——旧行为把 clip 钳到窗口但 HTML
        # 仍按自身时长渲染，退场动画被硬切丢失且无重新配速。跳过是可预期行为。
        if window_dur < float(mg_dur) - 0.05:
            self._add_trace_warning(
                f"MG 动画 {anim_id} 时长 {mg_dur}s 超过场景窗口 "
                f"{window_dur:.2f}s，已跳过（窗口不足）"
            )
            return
        clip_dur = min(mg_dur, window_dur)

        # 渲染为 HTML（时间线尺寸优先，动态解析分辨率/帧率）
        try:
            html = MGRenderer.render(
                mg_def, mg_params,
                width=self._tl_width, height=self._tl_height, fps=self._tl_fps,
            )
        except Exception as e:
            # 降级：渲染失败 → 跳过创建 clip，不把设计描述打印成屏幕文字
            logger.warning("MG 动画渲染失败: %s，已跳过（不再降级为文字显示）", e)
            self._add_trace_warning(f"MG 动画渲染失败: {anim_id}，动画已跳过")
            return

        anim_clip = Clip(
            id=_uid("mg"),
            kind=ClipKind.ANIMATION,
            asset_id="",
            track_id=anim_track.id,
            start_sec=vid_clip.start_sec,
            duration_sec=clip_dur,
            text=text_content,
            metadata={
                "anim_type": anim_id,
                "anim_name": anim_name,
                "category": "mg",
                "renderer": "mg_hyperframes",
                "mg_html": html,
                "mg_def": mg_def,
                "mg_params": mg_params,
                "position": "center",
            },
        )
        # P2-35: 共享动画轨窗口冲突去重——同窗口已有动画时跳过新片段
        # （旧实现仅 text 轨做重叠检测，logic/MG/LLM-MG 三处直接 append
        #  造成同屏动画互相覆盖）
        if self._find_overlapping_clip(anim_track, anim_clip) is not None:
            logger.info("AnimationAgent: 动画窗口冲突，跳过 %s（同窗口已有动画）", anim_name)
        else:
            anim_track.clips.append(anim_clip)
            anim_track.clips.sort(key=lambda c: c.start_sec)
        logger.info("AnimationAgent: [MG动画]%s → HTML已生成 (%s)", anim_name, anim_id)

    # ── LLM 动态 MG 动画处理 ──────────────────────────────

    async def _generate_mg_via_agentic(
        self, *, description: str, text_content: str, persona_style: dict,
        scene_context: dict, category_context: dict, vision_prompt: str, web_context: str,
        duration_s: float | None = None, seed_mg: dict[str, Any] | None = None,
    ) -> dict:
        """Run the visual review loop, or full agentic generation when no MG is seeded."""
        logger.warning("AnimationAgent: agentic loop 启动 seed=%s", bool(seed_mg))
        try:
            import tempfile
            from clipwright.animation.agentic.contracts import Observation
            from clipwright.animation.agentic_loop import AgentAction
            from clipwright.animation.agentic_runtime import (
                AnimationAgentRuntime,
                _visual_verdict_passed,
                mg_fingerprint,
            )
            from clipwright.services.llm import LLMService
            default_args: dict[str, Any] = {
                "description": description, "text_content": text_content,
                "persona_style": persona_style or {}, "scene_context": scene_context or {},
                "category_context": category_context or {}, "vision_prompt": vision_prompt or "",
                "web_context": web_context or "", "fps": getattr(self, "_tl_fps", 30.0),
                "width": getattr(self, "_tl_width", 1920),
                "height": getattr(self, "_tl_height", 1080),
                "root": str(getattr(self, "_ws_root", "") or "."),
            }
            if duration_s is not None and duration_s > 0:
                default_args["duration_s"] = float(duration_s)
            _ctx = scene_context or {}
            _bg_frames_ctx = _ctx.get("background_frames") or (getattr(self, "_background_context", {}) or {}).get("frames") or []
            if _bg_frames_ctx:
                default_args["background_frames"] = list(_bg_frames_ctx)
            for _key in (
                "background_video", "background_start_sec", "background_end_sec", "background_required",
            ):
                if _key in _ctx and _ctx.get(_key) not in (None, ""):
                    default_args[_key] = _ctx[_key]
            default_args["background_required"] = bool(_ctx.get("background_required", False))
            default_args["visual_judge_mode"] = self._visual_judge_mode()
            default_args["review_only"] = bool(seed_mg is not None)
            if getattr(self, "_ctx_task_id", ""):
                default_args["task_id"] = str(self._ctx_task_id)
            if getattr(self, "_active_timeline", None) is not None:
                default_args["timeline"] = self._active_timeline
            _root_str = str(getattr(self, "_ws_root", "") or getattr(self, "_workspace_root", "") or "")
            _preview_base = (
                Path(_root_str) / ".clipwright_cache" / "animation_preview"
                if _root_str and _root_str != "."
                else Path(tempfile.gettempdir()) / "clipwright_animation_preview"
            )
            _job_key = mg_fingerprint({"desc": description[:400], "dur": duration_s, "b": _ctx.get("clip_id")})
            default_args["out_dir"] = str(_preview_base / _job_key)

            def _obs_tool_name(_obs: Any) -> str:
                if hasattr(_obs, "tool"):
                    return str(getattr(_obs, "tool", "") or "")
                return str(_obs.get("tool") or "") if isinstance(_obs, dict) else ""

            def _obs_payload(_obs: Any) -> dict[str, Any]:
                if hasattr(_obs, "data"):
                    _d = getattr(_obs, "data", {})
                elif isinstance(_obs, dict):
                    _d = _obs
                else:
                    _d = {}
                return _d if isinstance(_d, dict) else {}

            def _latest_mg_info(observations: list[Any]) -> tuple[int, str, Any]:
                latest_idx = -1
                latest_sha = ""
                latest_raw: Any = None
                for _idx, _obs in enumerate(observations):
                    _d = _obs_payload(_obs)
                    if _d.get("mg_def"):
                        latest_idx = _idx
                        latest_raw = _d
                        latest_sha = str(_d.get("evidence_sha") or "") or mg_fingerprint(
                            _d["mg_def"]
                        )
                return latest_idx, latest_sha, latest_raw

            def _visual_evidence_state(observations: list[Any]) -> tuple[bool, bool]:
                """返回 (是否存在绑定到最新 mg 版本的视觉证据, 是否存在已通过的对应证据)。"""
                idx, sha, _raw = _latest_mg_info(observations)
                if idx < 0:
                    return False, False
                has_evidence = False
                has_passed = False
                for _obs in observations[idx + 1 :]:
                    if _obs_tool_name(_obs) not in ("visual_judge", "inspect_frames"):
                        continue
                    _d = _obs_payload(_obs)
                    _ev = str(_d.get("evidence_sha") or "")
                    if sha and _ev and _ev != sha:
                        continue
                    has_evidence = True
                    if _visual_verdict_passed(_obs):
                        has_passed = True
                return has_evidence, has_passed

            # 预算按 MAX_REVISE_ROUNDS 动态计算：首轮生成/预览/抽帧/visual_judge(+inspect)
            # 约 5-6 call，每轮 revise 最坏约 5 call；保证首轮失败 + 2 轮完整修复不被预算截断。
            _max_revise_rounds = max(
                1, min(int(getattr(AnimationAgentRuntime, "MAX_REVISE_ROUNDS", 2) or 2), 2)
            )
            _agentic_max_calls = 16 + _max_revise_rounds * 6
            _agentic_max_rounds = 18 + _max_revise_rounds * 7
            rt = AnimationAgentRuntime(
                max_rounds=_agentic_max_rounds,
                max_calls=_agentic_max_calls,
                default_args=default_args,
            )
            llm = getattr(self, "_llm", None) or LLMService()
            bg_ctx = getattr(self, "_background_context", {}) or {}
            bg_note = ""
            if bg_ctx.get("frames"):
                frames = bg_ctx.get("frames") or []
                bg_note = ("\n\n## 真实背景上下文（配色前必须 read_file 查看）\n"
                           + "\n".join(f"- t={f.get('time')} path={f.get('path')}" for f in frames[:8])
                           + f"\ndominant_colors={bg_ctx.get('dominant_colors')} luminance={bg_ctx.get('luminance')}")
            agent_goal = description + bg_note
            async def decide(obs):
                return await rt.decide_with_llm(llm, agent_goal, obs)
            _review_result = None
            if seed_mg is not None:
                _seed_data = dict(seed_mg)
                _seed_data.pop("evidence_sha", None)
                _seed = Observation("generate_mg", "ok", data=_seed_data)

                async def decide_visual(_obs):
                    return AgentAction("final", "", {}, "完成视觉闭环复检")

                result = await rt.run(
                    decide_visual,
                    category=str((category_context or {}).get("category") or "kinetic-type"),
                    shot_type="title_reveal", needs={"agent"}, seed_observations=[_seed],
                )
                _review_result = result
            else:
                result = await rt.run(decide, category=str((category_context or {}).get("category") or "kinetic-type"),
                                      shot_type="title_reveal", needs={"agent"})
                _review_result = result
            logger.warning("AnimationAgent: agentic loop 结束 status=%s rounds=%s actions=%s",
                        result.status, result.rounds, [(a.kind, a.name) for a in result.actions])
            if getattr(self, "_ctx_store", None) is not None:
                try:
                    for action in result.actions:
                        if action.kind in ("tool", "skill"):
                            self._ctx_store.record_call(
                                self._ctx_session_id, self._ctx_task_id,
                                action.kind, action.name or "?",
                                "success" if result.status == "ok" else "failed",
                                input_summary=str(action.reason),
                                output_summary=f"loop={result.status} rounds={result.rounds}",
                            )
                            try:
                                from clipwright.services.task_events import emit as _emit
                                _emit(
                                    self._ctx_task_id,
                                    "tool_call" if action.kind == "tool" else "skill_call",
                                    f"AnimationAgent · {action.name}",
                                    {"agent": "animation", "kind": action.kind,
                                     "tool": action.name, "status": "success",
                                     "reason": str(action.reason)},
                                    span="subagent",
                                )
                            except Exception:
                                pass
                except Exception:
                    pass
            for obs in reversed(result.observations):
                raw = obs.data if hasattr(obs, "data") else (obs if isinstance(obs, dict) else {})
                if raw.get("mg_def"):
                    mg = raw
                    from clipwright.animation.qa import qa_report
                    # 审美判断交给 vision inspect；这里只保留 schema/工具返回的硬错误。
                    errors = [str(x) for x in (mg.get("qa_errors") or [])]
                    if errors:
                        try:
                            from clipwright.animation.agent_tools import call_animation_tool
                            for _ in range(2):
                                repaired = await call_animation_tool(
                                    "repair_mg", mg_def=mg["mg_def"], errors=errors,
                                    description=description, text_content=text_content,
                                )
                                if not repaired.get("ok"):
                                    break
                                mg["mg_def"] = repaired["mg_def"]
                                errors = []
                                if not errors:
                                    break
                        except Exception:
                            pass
                    if errors:
                        mg["success"] = False
                        mg["qa_errors"] = errors
                        mg["error"] = "; ".join(errors[:3])
                    mg.setdefault("qa", qa_report(mg["mg_def"]))
                    logger.warning("AnimationAgent: agentic result success=%s error=%s elements=%d",
                                   mg.get("success"), mg.get("error"), len(mg["mg_def"].get("elements") or []))
                    # 视觉证据复用：绑定到当前 mg 版本且已通过的 visual_judge/inspect_frames 直接复用；
                    # 若第一轮已因视觉/检查失败达修复上限，也不得重启新预算重复消耗；
                    # 仅当真正缺少可用视觉证据时才补跑第二轮。
                    _has_evidence, _has_passed_evidence = _visual_evidence_state(result.observations)
                    if seed_mg is not None:
                        # 预置 MG 的视觉复核只允许有界的确定性闭环，
                        # 证据不足/降级时不得再起一轮带 LLM 的生成循环。
                        vis_observations = list(result.observations)
                    elif _has_passed_evidence or (_has_evidence and result.status == "failed"):
                        vis_observations = list(result.observations)
                    else:
                        # 视觉循环回到 Agent：把 mg 作为观察交给同一个 Agent，由它决定
                        # preview/capture/inspect/revise/final，而不是 wrapper while。
                        from clipwright.animation.agentic.contracts import Observation
                        seed = Observation("generate_mg", "ok", data=dict(mg))
                        vis = await rt.run(
                            decide,
                            category=str((category_context or {}).get("category") or "kinetic-type"),
                            shot_type="title_reveal", needs={"agent"},
                            seed_observations=[seed])
                        logger.warning("AnimationAgent: visual loop status=%s actions=%s",
                                       vis.status, [(a.kind, a.name) for a in vis.actions])
                        vis_observations = list(vis.observations)
                        _review_result = vis
                    latest_mg = None
                    for _obs in reversed(vis_observations):
                        _d = _obs_payload(_obs)
                        if _d.get("mg_def"):
                            latest_mg = _obs
                            break
                    if latest_mg is not None:
                        mg = _obs_payload(latest_mg)
                    _vis_idx, _vis_sha, _vis_raw = _latest_mg_info(vis_observations)

                    def _bound_tool_obs(tool_name: str) -> Any:
                        for _obs in reversed(vis_observations):
                            if _obs_tool_name(_obs) != tool_name:
                                continue
                            _d = _obs_payload(_obs)
                            _ev = str(_d.get("evidence_sha") or "")
                            if _vis_sha and _ev and _ev != _vis_sha:
                                continue
                            return _obs
                        return None

                    inspect_obs = _bound_tool_obs("inspect_frames")
                    visual_obs = _bound_tool_obs("visual_judge")
                    findings: list[dict[str, Any]] = []
                    seen_findings: set[tuple[str, str]] = set()

                    def _append_finding(_item: Any, *, blocking_only: bool = False) -> None:
                        if not isinstance(_item, dict):
                            return
                        _sev_raw = str(_item.get("severity") or "error").strip().lower()
                        _is_blocking = _sev_raw in ("error", "blocking", "fatal", "critical", "high")
                        if blocking_only and not _is_blocking:
                            return
                        _obs_text = str(
                            _item.get("observation") or _item.get("message")
                            or _item.get("code") or "visual defect"
                        )
                        _key = (
                            str(_item.get("failure_id") or _item.get("code") or ""), _obs_text,
                        )
                        if _key in seen_findings:
                            return
                        seen_findings.add(_key)
                        findings.append({
                            "severity": "blocking" if _is_blocking else "warning",
                            "failure_id": str(_item.get("failure_id") or _item.get("code") or ""),
                            "code": str(_item.get("code") or ""),
                            "category": str(
                                _item.get("dimension") or _item.get("category") or "visual"
                            ),
                            "observation": _obs_text,
                            "suggested_fix": str(_item.get("suggested_fix") or ""),
                        })

                    _visual_data: dict[str, Any] = {}
                    if visual_obs is not None:
                        _visual_data = _obs_payload(visual_obs)
                        for _item in (_visual_data.get("issues") or []):
                            _append_finding(_item, blocking_only=True)
                        for _item in (_visual_data.get("findings") or []):
                            _append_finding(_item, blocking_only=True)
                    if inspect_obs is not None:
                        for _item in (_obs_payload(inspect_obs).get("findings") or []):
                            _append_finding(_item, blocking_only=True)
                    _runtime_status = str(getattr(_review_result, "status", "") or "")
                    _runtime_error = str(getattr(_review_result, "error", "") or "")
                    _degraded_visual = bool(
                        _visual_data.get("status") == "degraded"
                        or _visual_data.get("evidence_status") == "incomplete_background"
                    )
                    blocking = [f for f in findings if f.get("severity") == "blocking"]
                    _review_status = (
                        "failed" if _runtime_status == "failed" or blocking
                        else ("degraded" if _runtime_status == "degraded" or _degraded_visual else "ok")
                    )
                    mg["visual_findings"] = findings
                    mg["visual_review"] = {
                        "status": _review_status,
                        "mode": str(_visual_data.get("mode") or self._visual_judge_mode()),
                        "evidence_status": str(_visual_data.get("evidence_status") or "complete"),
                        "degraded_reasons": list(_visual_data.get("degraded_reasons") or []),
                        "checked_frames": int(_visual_data.get("checked_frames") or 0),
                        "mg_fingerprint": _vis_sha,
                    }
                    if _review_status == "failed":
                        mg["success"] = False
                        mg["error"] = str(mg.get("error") or _runtime_error or next(
                            (f.get("observation") for f in blocking), "视觉质检未通过",
                        ))
                        mg["qa_errors"] = list(mg.get("qa_errors") or []) + [
                            str(f.get("observation") or f) for f in blocking
                        ]
                    elif _review_status == "degraded":
                        mg["visual_status"] = "degraded"
                    else:
                        mg["visual_status"] = "ok"
                    bg = str(((mg.get("mg_def") or {}).get("style") or {}).get("background") or "transparent").lower()
                    decision = mg.get("background_decision") or {}
                    if bg not in ("transparent", "none", "") and not str(decision.get("reason") or "").strip():
                        mg["success"] = False
                        mg["qa_errors"] = list(mg.get("qa_errors") or []) + [
                            "使用了不透明背景但没有 background_reason"]
                    if isinstance(mg.get("mg_def"), dict):
                        mg["mg_def"]["agentic"] = True
                    return mg
        except Exception as exc:  # noqa: BLE001 — agentic loop 失败必须回退旧引擎
            logger.warning("AnimationAgent: agentic loop 失败，回退 MGGenerator: %s", exc)
        return {}

    async def _run_mg_batch_chunks(
        self, items: list[dict[str, Any]], clip_ids: list[str],
    ) -> dict[str, dict[str, Any]]:
        """按 generate_mg_batch 上限分块执行，返回 clip_id → row。"""
        rows: dict[str, dict[str, Any]] = {}
        pid = str(getattr(self, "_pid", "") or "")
        ws_root = str(getattr(self, "_ws_root", "") or "")
        proj_id = str(getattr(self, "_project_id", "") or "")
        task_id = str(getattr(self, "_ctx_task_id", "") or "")
        for offset in range(0, len(items), 12):
            chunk = items[offset:offset + 12]
            chunk_ids = clip_ids[offset:offset + 12]
            try:
                call_kw: dict[str, Any] = {"items": chunk, "concurrency": 2}
                if pid:
                    call_kw["pipeline_id"] = pid
                if ws_root:
                    call_kw["workspace_root"] = ws_root
                if proj_id:
                    call_kw["project_id"] = proj_id
                if task_id:
                    call_kw["task_id"] = task_id
                result = await self.call_tool("generate_mg_batch", **call_kw)
            except Exception as exc:  # noqa: BLE001
                logger.debug("AnimationAgent: generate_mg_batch 分块失败: %s", exc)
                continue
            if str(getattr(result, "status", "")) not in ("success", "ok"):
                continue
            out = getattr(result, "output", None) or {}
            for pos_i, row in enumerate(out.get("items") or []):
                if not isinstance(row, dict):
                    continue
                idx = row.get("index")
                cid = (
                    chunk_ids[idx]
                    if isinstance(idx, int) and 0 <= idx < len(chunk_ids)
                    else (chunk_ids[pos_i] if pos_i < len(chunk_ids) else "")
                )
                if cid and row.get("status") == "ok" and row.get("mg_def"):
                    rows[cid] = row
        return rows

    async def _prefetch_typed_mg(self, logic_jobs: list[Any], context: Any) -> None:
        """对类型化逻辑动画做一次批量预生成，结果按 clip_id 缓存。"""
        if not self._typed_generation_enabled():
            return
        cache = getattr(self, "_mg_typed_cache", None)
        if not isinstance(cache, dict):
            cache = {}
            self._mg_typed_cache = cache
        from clipwright.animation.mg.type_generation import fingerprint_of
        from clipwright.animation.type_specs import get_spec

        fact_ids = getattr(self, "_fact_clip_ids", set()) or set()
        seen_fps = set(getattr(self, "_anim_fingerprints", {}) or {})
        batch_fps: set[str] = set()
        tl_w = getattr(self, "_tl_width", 1920)
        tl_h = getattr(self, "_tl_height", 1080)
        tl_fps = float(getattr(self, "_tl_fps", 30.0) or 30.0)
        cat_ctx = getattr(self, "_mg_category_context", {}) or {}
        vis_prompt = getattr(self, "_vision_prompt", "") or ""
        try:
            cat_dict = self._category_anim_context_dict()
        except Exception:
            cat_dict = {}

        items: list[dict[str, Any]] = []
        clip_ids: list[str] = []
        for _track, c, aid, _aname, marker, style in logic_jobs:
            if str(aid) == "mg_dynamic":
                continue
            spec_id = str(aid)
            if get_spec(spec_id) is None:
                continue
            cid = str(getattr(c, "id", "") or "")
            if not cid or cid in fact_ids:
                continue
            raw_dur = getattr(c, "duration_sec", None)
            if raw_dur is not None:
                window_dur = self._effective_anim_window(c)
                if window_dur < 0.45:
                    continue
                dur_s = window_dur
            else:
                dur_s = 4.0
            text = self._strip_json_payload(
                self._extract_text_content(c, marker if isinstance(marker, dict) else None)
            )
            if _INTERNAL_CLIP_LABEL_RE.match(str(text or "").strip()):
                text = self._extract_text_content(c, None)
            if not text:
                text = "逻辑关系"
            fp = fingerprint_of(spec_id, text)
            if fp in seen_fps or fp in batch_fps:
                continue
            batch_fps.add(fp)

            _, _, payload_style, payload_data = self._extract_payload_fields(marker, "")
            effective_style = _merge_payload_style(style, payload_style)
            meta = getattr(c, "metadata", None) or {}
            scene_ctx: dict[str, Any] = {
                "clip_id": cid, "title": meta.get("title", ""),
                "keywords": meta.get("keywords", []),
                "description": meta.get("description", ""),
            }
            gen_content = text
            if (isinstance(payload_data, (dict, list)) and payload_data) or (
                isinstance(payload_data, str) and payload_data.strip()
            ):
                scene_ctx["data"] = payload_data
                gen_content = (
                    f"{text}\n\n## 结构化数据（请准确呈现在图表/元素中）\n"
                    + json.dumps(payload_data, ensure_ascii=False)
                )
            if isinstance(payload_style, str) and payload_style.strip():
                scene_ctx["style_hint"] = payload_style.strip()
            _comp_fields = self._composition_scene_context_fields(c)
            if _comp_fields:
                scene_ctx.update(_comp_fields)
            scene_ctx["animation_mode"] = "overlay"
            scene_ctx["animation_layer"] = str((getattr(_track, "metadata", None) or {}).get("layer") or "main_anim")
            _bg_ctx = await self._clip_background_context(c, dur_s)
            if _bg_ctx:
                scene_ctx.update(_bg_ctx)
            _comp_prompt = self._format_composition_context_prompt(
                getattr(self, "_composition_context", {}) or {}, clip_id=str(getattr(c, "id", "") or "")
            )
            if _comp_prompt:
                scene_ctx["composition_prompt"] = _comp_prompt
            try:
                persona_dict = self._persona_anim_context_dict(effective_style)
            except Exception:
                persona_dict = {}

            _item_desc = str(meta.get("description") or text)
            if _comp_prompt and _comp_prompt not in _item_desc:
                _item_desc = f"{_item_desc}\n\n{_comp_prompt}"

            items.append({
                "type_id": spec_id,
                "description": _item_desc,
                "text_content": gen_content,
                "duration_s": dur_s,
                "category": cat_dict,
                "persona": persona_dict,
                "persona_style": effective_style,
                "scene_context": scene_ctx,
                "category_context": cat_ctx,
                "vision_prompt": vis_prompt,
                "width": tl_w, "height": tl_h,
                "fps": tl_fps,
            })
            clip_ids.append(cid)
        if not items:
            return
        rows = await self._run_mg_batch_chunks(items, clip_ids)
        for cid, row in rows.items():
            cache[cid] = {
                "mg_def": row["mg_def"], "html": row.get("html", ""),
                "params": row.get("params") or {},
                "issues": row.get("issues") or [], "motion": row.get("motion") or {},
                "duration_s": row.get("duration_s"), "method": row.get("method") or "batch",
                "prompt_version": row.get("prompt_version") or "",
                "readability_fix": row.get("readability_fix") or [],
            }
        if cache:
            add_event(context.pipeline_id, "animation", "mg_batch_prefetch",
                      f"typed MG 批量预生成 {len(cache)} 段")

    async def _prefetch_mg_dynamic(self, logic_jobs: list[Any], context: Any) -> None:
        """对 mg_dynamic 作业做一次批量预生成，结果按 clip_id 缓存。

        只覆盖 mg_dynamic、非事实片段；批量失败/任务数超上限时原路径逐段生成。
        """
        if os.environ.get("CLIPWRIGHT_ANIMATION_AGENTIC_LOOP", "").strip() in ("1", "true", "yes"):
            return
        cache = getattr(self, "_mg_batch_cache", None)
        if not isinstance(cache, dict):
            cache = {}
            self._mg_batch_cache = cache
        tl_w = getattr(self, "_tl_width", 1920)
        tl_h = getattr(self, "_tl_height", 1080)
        tl_fps = float(getattr(self, "_tl_fps", 30.0) or 30.0)
        cat_ctx = getattr(self, "_mg_category_context", {}) or {}
        vis_prompt = getattr(self, "_vision_prompt", "") or ""
        img_index = getattr(self, "_image_index", None)
        persona_guide = str(getattr(self, "_persona_prompt", "") or "")

        items: list[dict[str, Any]] = []
        clip_ids: list[str] = []
        for _track, c, aid, _aname, marker, style in logic_jobs:
            if str(aid) != "mg_dynamic":
                continue
            cid = str(getattr(c, "id", "") or "")
            if not cid or cid in getattr(self, "_fact_clip_ids", set()):
                continue
            raw_dur = getattr(c, "duration_sec", None)
            if raw_dur is not None:
                window_dur = self._effective_anim_window(c)
                if window_dur < 0.45:
                    continue
                dur_s = window_dur
            else:
                dur_s = 4.0

            desc, text_parts, payload_style, payload_data = self._extract_payload_fields(marker, "")
            if not desc:
                desc = str((getattr(c, "metadata", None) or {}).get("description") or getattr(c, "text", "") or "")
            if not desc:
                continue
            effective_style = _merge_payload_style(style, payload_style)
            meta = getattr(c, "metadata", None) or {}
            scene_ctx: dict[str, Any] = {
                "clip_id": cid, "title": meta.get("title", ""),
                "keywords": meta.get("keywords", []),
                "description": meta.get("description", ""),
            }
            gen_desc = desc
            if (isinstance(payload_data, (dict, list)) and payload_data) or (
                isinstance(payload_data, str) and payload_data.strip()
            ):
                scene_ctx["data"] = payload_data
                gen_desc = (
                    f"{gen_desc}\n\n## 结构化数据（请准确呈现在图表/元素中）\n"
                    + json.dumps(payload_data, ensure_ascii=False)
                )
            if isinstance(payload_style, str) and payload_style.strip():
                scene_ctx["style_hint"] = payload_style.strip()
            _comp_fields = self._composition_scene_context_fields(c)
            if _comp_fields:
                scene_ctx.update(_comp_fields)
            scene_ctx["animation_mode"] = "overlay"
            scene_ctx["animation_layer"] = str((getattr(_track, "metadata", None) or {}).get("layer") or "main_anim")
            _bg_ctx = await self._clip_background_context(c, dur_s)
            if _bg_ctx:
                scene_ctx.update(_bg_ctx)
            _comp_prompt = self._format_composition_context_prompt(
                getattr(self, "_composition_context", {}) or {}, clip_id=str(getattr(c, "id", "") or "")
            )
            if _comp_prompt:
                gen_desc = f"{gen_desc}\n\n{_comp_prompt}"
            if img_index:
                gen_desc = gen_desc + self._format_image_index_prompt(img_index)
            if persona_guide:
                style_hint = effective_style.get("style_description", "")
                gen_desc = (
                    f"{gen_desc}\n\n## 创作者 Persona 动画风格指引（最高优先级）\n"
                    f"{persona_guide[:2000]}"
                    + (f"\n\n## 视觉风格摘要\n{style_hint}" if style_hint else "")
                )

            items.append({
                "description": gen_desc,
                "text_content": self._strip_json_payload(text_parts) or self._extract_text_content(c, marker),
                "duration_s": dur_s,
                "persona_style": effective_style,
                "scene_context": scene_ctx,
                "category_context": cat_ctx,
                "vision_prompt": vis_prompt,
                "width": tl_w, "height": tl_h,
                "fps": tl_fps,
            })
            clip_ids.append(cid)
        if not items:
            return
        rows = await self._run_mg_batch_chunks(items, clip_ids)
        for cid, row in rows.items():
            cache[cid] = {
                "success": True,
                "mg_def": row["mg_def"],
                "html": row.get("html", ""),
                "params": row.get("params") or {},
                "method": row.get("method") or "batch",
                "fallback_template": row.get("fallback_template"),
                "generation_id": row.get("generation_id", ""),
            }
        if cache:
            add_event(context.pipeline_id, "animation", "mg_batch_prefetch",
                      f"mg_dynamic 批量预生成 {len(cache)} 段")

    async def _handle_llm_mg(
        self,
        anim_track: Track,
        vid_clip: Clip,
        anim_id: str,
        anim_name: str,
        text_content: str,
        duration: float,
        marker: dict[str, Any],
        persona_style: dict[str, Any] | None = None,
    ) -> None:
        """处理 mg_dynamic 标记 — 通过内置 llm_mg 引擎动态生成 MG 动画。"""
        # LLM MG 产物依赖 Hyperframes 渲染，入口同样用异步探测（含冷启动等待）。
        # 只有真正等待超时（不可用）才走降级分支（跳过，不降级为文字显示）。
        if not await self._hyperframes_available():
            logger.warning("AnimationAgent: Hyperframes 不可用，mg_dynamic 跳过")
            self._create_fallback_text_clip(anim_track, vid_clip, anim_name, text_content, duration)
            return

        try:
            from clipwright.animation.mg import MGGenerator
            mg_gen = MGGenerator()
        except Exception as e:
            logger.warning("AnimationAgent: llm_mg 引擎初始化失败: %s", e)
            mg_gen = None

        if mg_gen is None:
            logger.warning("AnimationAgent: llm_mg 引擎不可用，mg_dynamic 跳过")
            self._create_fallback_text_clip(anim_track, vid_clip, anim_name, text_content, duration)
            return

        window_dur = self._effective_anim_window(vid_clip)
        if window_dur < 0.45:
            self._add_trace_warning(
                f"LLM MG 动画 {anim_name} 场景窗口过短 ({window_dur:.2f}s < 0.45s)，已跳过"
            )
            return

        cached_mg = getattr(self, "_mg_batch_cache", {}).pop(
            str(getattr(vid_clip, "id", "") or ""), None)
        if cached_mg:
            class _CachedMG:
                def __init__(self, result):
                    self._result = result

                async def generate(self, **_kwargs):
                    return self._result

                async def generate_best(self, **_kwargs):
                    return self._result

            mg_gen = _CachedMG(cached_mg)

        # 解析 JSON payload：优先 catalog 已解析的结构化字段（marker["payload"]），
        # 否则把 text_content 当 JSON 串解析（旧 marker 兼容），同时消费 data 与 style
        description, text_parts, payload_style, payload_data = self._extract_payload_fields(
            marker, text_content
        )
        effective_persona_style = _merge_payload_style(persona_style, payload_style)

        scene_meta = vid_clip.metadata or {}
        scene_context: dict[str, Any] = {
            "clip_id": str(getattr(vid_clip, "id", "") or ""),
            "title": scene_meta.get("title", ""),
            "keywords": scene_meta.get("keywords", []),
            "description": scene_meta.get("description", ""),
        }
        has_payload_data = (
            bool(payload_data)
            if isinstance(payload_data, (dict, list))
            else bool(str(payload_data or "").strip())
        )
        if has_payload_data:
            scene_context["data"] = payload_data
        if isinstance(payload_style, str) and payload_style.strip():
            scene_context["style_hint"] = payload_style.strip()

        # M4/B4.7：口播节拍 / 字幕带 / 人物安全区注入 scene_context 与生成描述
        _comp_fields = self._composition_scene_context_fields(vid_clip, duration)
        if _comp_fields:
            scene_context.update(_comp_fields)

        # SceneGraph authoring belongs to the normal generator, not only the preview API.
        scene_context["animation_mode"] = "talking_head" if _comp_fields.get("recommended_avoid_boxes") else "overlay"
        scene_context["animation_layer"] = str((getattr(anim_track, "metadata", None) or {}).get("layer") or "main_anim")
        _bg_ctx = await self._clip_background_context(vid_clip, duration)
        if _bg_ctx:
            scene_context.update(_bg_ctx)

        # 图片语义索引注入 mg_dynamic 生成 prompt — 让 LLM 理解图片内容后
        # 主动选择语义匹配的图片放入动画 image 元素（防图标语义错配）
        gen_description = description
        if has_payload_data:
            gen_description = (
                f"{gen_description}\n\n## 结构化数据（请准确呈现在图表/元素中）\n"
                + json.dumps(payload_data, ensure_ascii=False)
            )
        if getattr(self, "_image_index", None):
            gen_description = gen_description + self._format_image_index_prompt(self._image_index)

        _comp_prompt = self._format_composition_context_prompt(
            getattr(self, "_composition_context", {}) or {}, clip_id=str(getattr(vid_clip, "id", "") or "")
        )
        if _comp_prompt:
            gen_description = f"{gen_description}\n\n{_comp_prompt}"

        # 数据/事实型 mg_dynamic → 联网搜索 + **抓正文**，注入事实上下文
        # （门控：描述命中数据/事实关键词 AND 搜索可用才执行；任何异常回退空串）
        #
        # 2026-10-31 增强（用户问"动画能不能拿实时信息"）：旧实现只拼 3 条摘要，
        # 模型拿不到具体数字/日期就只能编。现在：搜索走工具面（进事件流），
        # 命中后对前 2 条结果用 web_fetch 抓正文摘录一起注入。
        web_context = ""
        if str(getattr(vid_clip, "id", "") or "") in getattr(self, "_fact_clip_ids", set()):
            try:
                results: list[dict[str, Any]] = []
                try:
                    found = await self.call_tool(
                        "web_search", query=gen_description[:120], max_results=5)
                    search_out = getattr(found, "output", None) or {}
                    if isinstance(search_out, dict):
                        results = list(search_out.get("results") or [])
                except Exception as exc:  # noqa: BLE001 — 能力不可用就没有事实参考
                    logger.info("AnimationAgent: web_search 能力不可用（%s）", exc)
                    results = []
                blocks: list[str] = []
                for r in results[:3]:
                    blocks.append(
                        f"标题: {r.get('title', '')}\n摘要: {r.get('summary') or r.get('snippet', '')}\n"
                        f"来源: {r.get('url', '')}"
                    )
                # 正文摘录：给模型可引用的具体事实（数字/日期/名词），最多 2 条
                for r in results[:2]:
                    url = str(r.get("url") or "")
                    if not url.startswith(("http://", "https://")):
                        continue
                    page = await self._fetch_url(url, title=str(r.get("title") or ""),
                                                 max_chars=1200)
                    if not page:
                        continue
                    text = str(page.get("content") or "").strip()
                    if len(text) < 80:
                        continue
                    blocks.append(f"正文摘录（{url}）:\n{text[:1200]}")
                web_context = "\n\n".join(blocks)
            except Exception:
                logger.warning("AnimationAgent: 联网搜索失败，跳过 web_context", exc_info=True)
                web_context = ""

        # 问题3修复：Persona prompt（prompt.md 风格指引）注入 MG 生成描述——
        # 此前 _persona_prompt 只捕获未使用，Zam 的动画风格（逐字出现/硬切闪现/
        # 冷色调+高对比/警示黄深红标注）完全没进动画生成。
        persona_guide = getattr(self, "_persona_prompt", "") or ""
        if persona_guide:
            style_hint = effective_persona_style.get("style_description", "")
            gen_description = (
                f"{gen_description}\n\n## 创作者 Persona 动画风格指引（最高优先级）\n"
                f"{persona_guide[:2000]}"
                + (f"\n\n## 视觉风格摘要\n{style_hint}" if style_hint else "")
            )

        try:
            # PRD：AnimationAgent 先产出计划，再把计划交给镜头生成器选 2–3 条规则。
            try:
                plan = getattr(self, "_animation_plans", {}).get(str(vid_clip.id))
                if plan is None:
                    from clipwright.animation.prompting import build_animation_plan
                    plan = build_animation_plan(
                        description,
                        self._mg_category_context,
                        duration,
                        persona_style=effective_persona_style,
                    )
                mg_gen._active_plan = plan
            except Exception:  # 计划失败不阻断生成
                pass
            # P2-B 多方案择优：新引擎提供 generate_best（variants=1 时等价旧行为）；
            # 旧版/插件提供的引擎可能只有 generate → 回退调用，保持兼容。
            _generate = getattr(mg_gen, "generate_best", None) or mg_gen.generate
            _agentic_flag = os.environ.get("CLIPWRIGHT_ANIMATION_AGENTIC_LOOP", "").strip()
            logger.warning("AnimationAgent: agentic flag=%r", _agentic_flag)
            result = {}
            _used_agentic = False
            if os.environ.get("CLIPWRIGHT_ANIMATION_AGENTIC_LOOP", "").strip() in ("1", "true", "yes"):
                result = await self._generate_mg_via_agentic(
                    description=gen_description, text_content=text_parts or text_content,
                    persona_style=effective_persona_style, scene_context=scene_context,
                    category_context=self._mg_category_context,
                    vision_prompt=getattr(self, "_vision_prompt", "") or "", web_context=web_context,
                    duration_s=duration,
                )
                _used_agentic = True
            if not result.get("mg_def"):
                gen_kwargs: dict[str, Any] = {
                    "description": gen_description,
                    "text_content": text_parts or text_content,
                    "persona_style": effective_persona_style,
                    "scene_context": scene_context,
                    "category_context": self._mg_category_context,
                    "vision_prompt": getattr(self, "_vision_prompt", "") or "",
                    "web_context": web_context,
                    "width": self._tl_width,
                    "height": self._tl_height,
                    "fps": self._tl_fps,
                    "duration_s": duration,
                }
                try:
                    sig = inspect.signature(_generate)
                    has_var_kw = any(
                        p.kind == inspect.Parameter.VAR_KEYWORD
                        for p in sig.parameters.values()
                    )
                    if not has_var_kw:
                        gen_kwargs = {k: v for k, v in gen_kwargs.items() if k in sig.parameters}
                except (TypeError, ValueError):
                    pass
                result = await _generate(**gen_kwargs)
            if (
                result.get("mg_def")
                and not _used_agentic
                and self._visual_gate_enabled()
            ):
                reviewed = await self._generate_mg_via_agentic(
                    description=gen_description, text_content=text_parts or text_content,
                    persona_style=effective_persona_style, scene_context=scene_context,
                    category_context=self._mg_category_context,
                    vision_prompt=getattr(self, "_vision_prompt", "") or "",
                    web_context=web_context, duration_s=duration, seed_mg=result,
                )
                if reviewed.get("mg_def"):
                    result = reviewed
        except Exception as e:
            logger.exception("AnimationAgent: llm_mg.generate() 异常: %s", e)
            self._create_fallback_text_clip(anim_track, vid_clip, anim_name, text_content, duration)
            return

        if getattr(self, "_ctx_store", None) is not None:
            try:
                _visual_review = (
                    dict(result.get("visual_review") or {})
                    if isinstance(result.get("visual_review"), dict) else {}
                )
                _visual_status = str(
                    result.get("visual_status") or _visual_review.get("status") or ""
                ).strip().lower()
                _degraded_reasons = [
                    str(item) for item in (_visual_review.get("degraded_reasons") or [])
                    if str(item).strip()
                ]
                _visual_findings = list(result.get("visual_findings") or [])
                _call_status = (
                    "failed" if not result.get("success")
                    else ("degraded" if _visual_status == "degraded" else "success")
                )
                _call_error = str(result.get("error") or "")
                if not _call_error and _visual_status == "degraded":
                    _call_error = "visual_review_degraded" + (
                        ": " + ", ".join(_degraded_reasons) if _degraded_reasons else ""
                    )
                self._ctx_store.record_call(
                    self._ctx_session_id, self._ctx_task_id, "tool", "generate_mg",
                    _call_status,
                    input_summary=str(anim_name)[:200],
                    output_summary=(
                        f"method={result.get('method')} success={bool(result.get('success'))}"
                        + (f" visual={_visual_status}" if _visual_status else "")
                    )[:300],
                    error=_call_error[:300],
                )
                self._ctx_store.record_qa(
                    self._ctx_session_id, self._ctx_task_id, 1,
                    {
                        "ok": bool(result.get("success")),
                        "errors": result.get("qa_errors") or [],
                        "visual_status": _visual_status,
                        "evidence_status": str(_visual_review.get("evidence_status") or ""),
                        "degraded_reasons": _degraded_reasons,
                        "findings": _visual_findings,
                        "checked_frames": int(_visual_review.get("checked_frames") or 0),
                    },
                )
                try:
                    from clipwright.services.task_events import emit as _emit
                    _emit(self._ctx_task_id, "tool_result", "AnimationAgent · generate_mg",
                          {"agent": "animation", "tool": "generate_mg",
                           "status": _call_status,
                           "method": result.get("method"),
                           "qa_errors": result.get("qa_errors") or [],
                           "visual_status": _visual_status,
                           "visual_review": _visual_review,
                           "visual_findings": _visual_findings,
                           "degraded_reasons": _degraded_reasons}, span="subagent")
                except Exception:  # noqa: BLE001
                    pass
            except Exception as exc:  # noqa: BLE001
                logger.debug("AnimationAgent: 黑板写入失败: %s", exc)
        method = str(result.get("method", "unknown") or "unknown")
        if (not result.get("success")
                or result.get("fallback_template")
                or "fallback" in method or "template" in method):
            logger.warning(
                "AnimationAgent: llm_mg 未产出 LLM 定制动画 (method=%s, fallback=%s)，跳过",
                method, result.get("fallback_template"),
            )
            err_detail = str(result.get("error") or result.get("failure") or "")
            self._record_failed_animation(
                vid_clip, anim_id, anim_name,
                f"LLM MG 未产出定制动画（method={method}）: {err_detail[:300]}",
            )
            _note(
                "llm_mg_failed_no_template",
                f"{anim_name} 未产出 LLM 定制动画（method={method}）: {err_detail[:400]}",
                scope=str((vid_clip.metadata or {}).get("scene_title") or anim_name),
                impact="该段没有动画（不会用内置模板冒充 LLM 产物）",
            )
            return

        html = result.get("html", "")
        mg_def = result.get("mg_def", {})

        if not html:
            _note(
                "llm_mg_failed_no_template",
                f"{anim_name} 的 LLM 产物没有 HTML，跳过（不回退模板）",
                scope=str((vid_clip.metadata or {}).get("scene_title") or anim_name),
                impact="该段没有动画（不会用内置模板冒充 LLM 产物）",
            )
            return

        # P1-03：窗口不足时跳过（同模板 MG 路径）——否则 clip 被钳到窗口、
        # HTML 仍按自身时长渲染，尾部/退场被硬切且无任何提示。
        mg_dur = float(mg_def.get("duration_sec") or duration)
        if window_dur < mg_dur - 0.05:
            self._add_trace_warning(
                f"LLM MG 动画 {anim_name} 时长 {mg_dur:.2f}s 超过场景窗口 "
                f"{window_dur:.2f}s，已跳过（窗口不足）"
            )
            return
        clip_dur = min(mg_dur, window_dur)

        anim_clip = Clip(
            id=_uid("mgd"),
            kind=ClipKind.ANIMATION,
            asset_id="",
            track_id=anim_track.id,
            start_sec=vid_clip.start_sec,
            duration_sec=clip_dur,
            # 存干净文本（text_parts 或 description），绝不存原始 JSON
            text=text_parts or description,
            metadata={
                "anim_type": anim_id,
                "anim_name": anim_name,
                "category": "mg_dynamic",
                "renderer": "mg_hyperframes",
                "mg_html": html,
                "mg_def": mg_def,
                # V3：LLM 路径此前不存参数 → PIL 快路径无法安全复现（占位符未解析），
                # 只能保守回退 Chrome。这里把生成期实际使用的参数存下来。
                "mg_params": result.get("params") or {},
                "mg_fallback_template": result.get("fallback_template"),
                "visual_review": result.get("visual_review"),
                "visual_findings": result.get("visual_findings") or [],
                "visual_status": result.get("visual_status") or ((result.get("visual_review") or {}).get("status")),
                "position": "center",
            },
        )
        # P2-35: 共享动画轨窗口冲突去重——同窗口已有动画时跳过新片段
        # （旧实现仅 text 轨做重叠检测，logic/MG/LLM-MG 三处直接 append
        #  造成同屏动画互相覆盖）
        if self._find_overlapping_clip(anim_track, anim_clip) is not None:
            logger.info("AnimationAgent: 动画窗口冲突，跳过 %s（同窗口已有动画）", anim_name)
        else:
            anim_track.clips.append(anim_clip)
            anim_track.clips.sort(key=lambda c: c.start_sec)
        logger.info("AnimationAgent: [LLM MG]%s → method=%s, html=%d chars",
                     anim_name, method, len(html))
        self._llm_mg_generated = getattr(self, "_llm_mg_generated", 0) + 1

    # ── A7: 图片素材库语义索引 ────────────────────────────────

    async def _search_library_images(
        self, topic: str, creative_brief: Any = None, top_k: int = 4,
    ) -> list[dict[str, Any]]:
        """D5: 主动从素材库检索图片（含 AI 生成图片源），供语义索引与 LLM 选图。

        查询词取 topic + 简报风格描述（最多 2 个查询）；local_path 直用，
        url-only 资产经 _cache_remote_image 落地后入索引（best-effort，失败跳过）。
        任何异常都不阻塞动画阶段（返回 []）。
        """
        try:
            from clipwright.material.registry import MaterialRegistry
            if not MaterialRegistry.list():
                return []
            queries = [q for q in (str(topic or "").strip(),) if q]
            if isinstance(creative_brief, dict):
                style = str(creative_brief.get("style_direction", "") or "").strip()
                if style:
                    queries.append(style[:60])
            results: list[Any] = []
            for q in queries[:2]:
                results.extend(await MaterialRegistry.search(q, top_k_per_source=top_k))
            entries: list[dict[str, Any]] = []
            for r in results:
                asset = getattr(r, "asset", None)
                if asset is None:
                    continue
                a_type = getattr(asset, "type", "")
                if str(getattr(a_type, "value", a_type)) != "image":
                    continue
                path = getattr(asset, "local_path", None) or ""
                if not path:
                    path = await self._cache_remote_image(getattr(asset, "url", "") or "")
                if not path:
                    continue
                entries.append({
                    "path": str(path),
                    "tags": [str(t) for t in (getattr(asset, "tags", None) or [])][:6],
                    "description": str(getattr(asset, "title", "") or ""),
                })
            return entries
        except Exception:
            logger.exception("AnimationAgent: 素材库图片检索失败（跳过）")
            return []

    @staticmethod
    async def _cache_remote_image(url: str) -> str:
        """下载远程图片到 _cache/ 供视觉分析（经 SSRF 校验，失败返回空串）。"""
        if not url:
            return ""
        try:
            from clipwright.security import assert_public_url
            assert_public_url(url)
            dest = Path("_cache") / ("anim_img_" + hashlib.sha256(url.encode()).hexdigest()[:16])
            if not dest.exists():
                dest.parent.mkdir(parents=True, exist_ok=True)
                async with httpx.AsyncClient(timeout=20) as client:
                    resp = await client.get(url)
                    resp.raise_for_status()
                    dest.write_bytes(resp.content)
            return str(dest)
        except Exception:
            return ""

    async def _build_image_semantic_index(
        self, image_assets: list[dict[str, Any]],
    ) -> list[dict[str, Any]]:
        """对图片资产逐个调用视觉分析器，构建语义索引 {path, tags, description}。

        优先级：分析器结果 > 资产自带 tags/description > 文件名标签（保底）。
        非 dict / 缺 path / 空 path 的资产直接跳过（malformed_input 对抗）。
        """
        from clipwright.services.vision import VisionService

        analyzer = VisionService()
        index: list[dict[str, Any]] = []
        for asset in image_assets or []:
            if not isinstance(asset, dict):
                continue
            path = asset.get("path") or asset.get("src") or ""
            if not isinstance(path, str) or not path.strip():
                continue
            entry: dict[str, Any] = {"path": path}
            tags: Any = None
            description: Any = None
            try:
                result = await analyzer.analyze_image(path)
                if isinstance(result, dict):
                    tags = result.get("tags")
                    description = result.get("description")
            except Exception:
                logger.debug("AnimationAgent: 图片分析失败，回退文件名标签: %s", path)
                tags, description = None, None
            if not tags:
                tags = asset.get("tags")
            if not description:
                description = asset.get("description")
            if not tags:
                tags = self._filename_tags(path)
            if not description:
                description = f"文件: {Path(path).name}"
            entry["tags"] = [str(t) for t in tags][:6] if isinstance(tags, list) else [str(tags)]
            entry["description"] = str(description)
            index.append(entry)
        return index

    @staticmethod
    def _filename_tags(path: str) -> list[str]:
        """从文件名提取标签（分析失败时的保底）。"""
        stem = Path(path).stem
        return [p for p in re.split(r"[\s_\-]+", stem) if len(p) > 2 and not p.isdigit()][:6]

    @staticmethod
    def _format_image_index_prompt(image_index: list[dict[str, Any]]) -> str:
        """把图片语义索引格式化为 mg_dynamic 生成 prompt 的选图段落。"""
        lines: list[str] = []
        for i, entry in enumerate(image_index or [], 1):
            tags = "、".join(str(t) for t in (entry.get("tags") or []))
            lines.append(
                f"{i}. 路径: {entry.get('path', '')}\n"
                f"   标签: {tags}\n"
                f"   语义描述: {entry.get('description', '')}"
            )
        return (
            "\n\n## 可用图片列表（含语义描述）\n"
            "选择语义匹配的图片放入动画 image 元素：\n"
            + "\n".join(lines)
        )

    def _create_fallback_text_clip(
        self,
        anim_track: Track,
        vid_clip: Clip,
        anim_name: str,
        text_content: str,
        duration: float,
    ) -> None:
        """降级占位：文本降级已禁用——不再把动画设计描述打印为屏幕文字，直接跳过。

        保留函数签名与全部调用点，但不再创建任何 TEXT/drawtext clip：
        仅记录 warning 日志 + trace 警告事件。
        """
        logger.warning(
            "AnimationAgent: LLM MG 降级文本已禁用，动画 [%s] 跳过（不显示描述文字）",
            anim_name,
        )
        self._add_trace_warning(
            f"LLM MG 动画 [{anim_name}] 无法生成，已跳过（不再降级为文字显示）"
        )

    def _record_failed_animation(self, vid_clip: Clip, anim_id: str,
                                 anim_name: str, reason: str) -> None:
        """登记失败片段：主 Agent 据此按 clip_id 重派 animation，而不是静默跳过。"""
        meta = vid_clip.metadata or {}
        self._failed_animations.append({
            "severity": "error",
            "category": "animation",
            "clip_id": str(getattr(vid_clip, "id", "") or ""),
            "anim_id": str(anim_id or ""),
            "anim_name": str(anim_name or ""),
            "scene_title": str(meta.get("title") or meta.get("scene_title") or ""),
            "start_sec": float(getattr(vid_clip, "start_sec", 0.0) or 0.0),
            "duration_sec": float(getattr(vid_clip, "duration_sec", 0.0) or 0.0),
            "reason": str(reason or "")[:500],
            "retry": {
                "stage": "animation",
                "clip_id": str(getattr(vid_clip, "id", "") or ""),
                "inputs": {"retry_clip_ids": [str(getattr(vid_clip, "id", "") or "")]},
            },
        })

    def _add_trace_warning(self, message: str, detail: dict[str, Any] | None = None) -> None:
        """添加 trace 警告事件（统一 5 参数，允许带结构化 detail）。"""
        try:
            from clipwright.services.trace import add_event as _evt
            _evt(getattr(self, '_pid', ''), "animation", "warning", message,
                 detail or {"degradation": "animation_warning"})
        except Exception:
            pass

    # ── 过渡动画处理 ──────────────────────────────────────

    # 当前 ffmpeg 支持的 xfade transition 值缓存（None = 探测失败，视为全支持）
    _xfade_supported: list[str] | None = None

    @classmethod
    def _probe_xfade_transitions(cls) -> list[str] | None:
        """B10: 探测 ffmpeg 支持的 xfade transition 值列表（进程内缓存）。

        morph/pixelize/zoomin 等值依赖 ffmpeg 版本（部分需 ≥5.1/6.0），
        原实现无能力探测，不支持的值直到渲染期才 EINVAL。失败返回 None。
        """
        if cls._xfade_supported is not None:
            return cls._xfade_supported
        try:
            import subprocess

            r = subprocess.run(
                ["ffmpeg", "-hide_banner", "-h", "filter=xfade"],
                capture_output=True, text=True, timeout=10,
            )
            out = (r.stdout or "") + (r.stderr or "")
            values: list[str] = []
            for line in out.splitlines():
                stripped = line.strip()
                # 形如 "fade           0            ..FV....... fade"
                parts = stripped.split()
                if len(parts) >= 2 and parts[1].isdigit() and parts[0].replace("_", "").isalpha():
                    values.append(parts[0])
            cls._xfade_supported = values if values else None
        except Exception:
            cls._xfade_supported = None
        return cls._xfade_supported

    def _handle_transition_animation(
        self,
        clip: Clip,
        prev_clip: Clip | None,
        anim_id: str,
        anim_name: str,
        *,
        no_xfade: bool | None = None,
    ) -> bool:
        """为 clip 设置过渡动画属性，供 RenderService 使用 xfade filter。

        AnimationRegistry 中的 transition 动画：
        - crossfade → xfade transition
        - fade_to_black → fade filter
        - push_left/push_right/wipe_left/zoom_in/glitch/pixel_dissolve/slide_up → xfade type
        """
        if prev_clip is None:
            return False

        meta = clip.metadata or {}
        tl_meta = getattr(self, "_timeline_meta", None) or {}
        if no_xfade is not None:
            locked = bool(no_xfade)
        else:
            locked = (
                bool(getattr(self, "_no_xfade", False))
                or bool(
                    meta.get("no_xfade")
                    or meta.get("disable_xfade")
                    or meta.get("narration_anchored")
                    or meta.get("allow_xfade") is False
                )
                or bool(
                    tl_meta.get("no_xfade")
                    or tl_meta.get("disable_xfade")
                    or tl_meta.get("narration_anchored")
                    or tl_meta.get("allow_xfade") is False
                )
            )
        if locked:
            logger.info(
                "AnimationAgent: 时间线禁 xfade / 口播锚定，跳过过渡 %s (%s)",
                anim_name, anim_id,
            )
            self._add_trace_warning(
                f"口播锚定 / no_xfade 锁定生效，已跳过转场 {anim_name}({anim_id})"
            )
            return False

        # 从 AnimationRegistry 查找转场持续时间
        anim_def = AnimationRegistry.get(anim_id)
        duration_sec = anim_def.duration_sec if anim_def else 0.4

        # 映射到 FFmpeg xfade transition 类型（C4: 复用公共映射表；
        # 修正 slide_up 方向错误）
        from clipwright.animation.xfade_map import XFADE_MAP
        xfade_map = XFADE_MAP

        mapped = xfade_map.get(anim_id, "fade")
        # 运行时能力探测——当前 ffmpeg 不支持的 transition 值在 Agent 阶段
        # 降级 fade 并发 trace warning（原实现在渲染期 EINVAL 且静默硬切）
        supported = self._probe_xfade_transitions()
        if supported is not None and mapped not in supported:
            self._add_trace_warning(
                f"转场 {anim_id}→{mapped} 当前 ffmpeg 不支持，降级为 fade"
            )
            logger.warning("AnimationAgent: xfade=%s 不支持（转场 %s），降级 fade", mapped, anim_id)
            mapped = "fade"

        clip.transition_in = mapped
        clip.transition_duration_sec = duration_sec
        clip.metadata = clip.metadata or {}
        clip.metadata["transition_id"] = anim_id
        clip.metadata["transition_name"] = anim_name

        logger.info("AnimationAgent: 过渡 %s → clip=%s (type=%s, dur=%.1fs)",
                    anim_name, clip.id[:8], clip.transition_in, duration_sec)
        return True

    # ── 轨道管理 ──────────────────────────────────────────

    @staticmethod
    def _find_or_create_track(
        timeline: object,
        kind: ClipKind,
        name: str,
        preferred_index: int,
    ) -> Track:
        for t in timeline.tracks:
            if str(t.kind) == kind.value:
                return t
        existing_indices = {t.index for t in timeline.tracks}
        idx = preferred_index
        while idx in existing_indices:
            idx += 1
        track = Track(id=_uid("t"), name=name, kind=kind, index=idx)
        timeline.tracks.append(track)
        return track

    @staticmethod
    def _marker_animation_layer(marker: dict[str, Any], anim_id: str = "") -> str:
        payload = marker.get("payload") if isinstance(marker, dict) else None
        if isinstance(payload, dict):
            explicit = payload.get("layer") or payload.get("animation_layer")
            if not explicit and isinstance(payload.get("style"), dict):
                explicit = payload["style"].get("layer")
            if str(explicit or "").strip().lower() in ("bg_anim", "main_anim", "accent_anim"):
                return str(explicit).strip().lower()
        ident = f"{anim_id or ''} {marker.get('anim_id') or ''}".lower()
        if any(term in ident for term in ("background", "bg_particles", "ambient", "底纹", "背景")):
            return "bg_anim"
        if any(term in ident for term in ("accent", "underline", "emphasize", "emphasis", "badge", "spotlight", "强调")):
            return "accent_anim"
        return "main_anim"

    @classmethod
    def _ensure_anim_track(cls, timeline: object, layer: str = "main_anim") -> Track:
        layer_name = str(layer or "main_anim").strip().lower()
        if layer_name not in ("bg_anim", "main_anim", "accent_anim"):
            layer_name = "main_anim"
        for t in timeline.tracks:
            if str(t.kind) != ClipKind.ANIMATION.value:
                continue
            meta = getattr(t, "metadata", None) or {}
            existing_layer = str(meta.get("layer") or "").strip().lower()
            if existing_layer == layer_name:
                return t
            if layer_name == "main_anim" and not existing_layer and not meta.get("pure_animation"):
                return t
        max_idx = max((t.index for t in timeline.tracks), default=0)
        names = {"bg_anim": "背景动画轨", "main_anim": "主体动画轨", "accent_anim": "强调动画轨"}
        track = Track(
            id=_uid("t"), name=names[layer_name],
            kind=ClipKind.ANIMATION, index=max_idx + 1,
            metadata={"layer": layer_name},
        )
        timeline.tracks.append(track)
        return track

    @staticmethod
    async def _hyperframes_available(timeout: float = 120.0) -> bool:
        """异步检测 Hyperframes CLI 是否可用（等待冷启动，最多 timeout 秒）。

        冷启动根因：``is_available()`` 底层 ``_CachedProbe.get_sync()`` 首次调用返回
        default=False（见 services/async_util.py），会让首个 pipeline 把逻辑动画误降级
        为静态 drawtext。这里改用 ``await_available`` 轮询等待真实可用性。
        """
        try:
            from clipwright.animation.hyperframes_renderer import HyperframesRenderer
            return await HyperframesRenderer.await_available(timeout)
        except Exception:
            return False

    # ── 工具方法 ──────────────────────────────────────────

    @staticmethod
    def _find_overlapping_clip(track: Track, clip: Clip) -> Clip | None:
        cs = clip.start_sec
        ce = cs + clip.duration_sec
        for tc in track.clips:
            ts = tc.start_sec
            te = ts + tc.duration_sec
            if ts < ce and te > cs:
                return tc
        return None

    @staticmethod
    def _strip_json_payload(text: str) -> str:
        """若 text 是 JSON payload 串（旧 marker 残留），提取其中 text/description。

        非 JSON 或解析失败时原样返回。"""
        if not text or not text.strip().startswith("{"):
            return text
        try:
            import json as _json
            payload = _json.loads(text.strip())
        except Exception:
            return text
        if not isinstance(payload, dict):
            return text
        clean = payload.get("text", "") or payload.get("description", "") or ""
        return clean if clean else text

    @staticmethod
    def _extract_text_content(clip: Clip, marker: dict[str, Any] | None = None) -> str:
        """从 clip 中提取文字内容。

        优先级：
        1. marker 中解析出的 text 字段（【文字动画】打字：xxx → "xxx"）
        2. clip.metadata.text
        3. clip.metadata.label
        4. clip.metadata.source_title
        5. description 中标记后的文字

        仅返回文本；如需区分提取来源（真实旁白 vs 场景描述兜底），
        使用 ``_extract_text_with_source``。
        """
        text, _ = AnimationAgent._extract_text_with_source(clip, marker)
        return text

    @staticmethod
    def _extract_text_with_source(
        clip: Clip, marker: dict[str, Any] | None = None
    ) -> tuple[str, str]:
        """从 clip 中提取文字内容并返回来源标记。

        Returns:
            (text, source)，其中 source ∈ {"marker", "metadata", "description", ""}
            - "marker"     ：marker.text —— 制作计划/用户真实旁白
            - "metadata"   ：metadata.text / label / title / source_title / narration —— 真实旁白（过滤 v_\\d+_\\d+ 内部代号）
            - "description"：description 正则兜底 —— 场景描述文本（不可作字幕）
            - ""           ：无内容
        """
        # 1. marker 中解析的文字（真实旁白）
        if marker and marker.get("text"):
            m_text = str(marker["text"]).strip()
            if m_text and not _INTERNAL_CLIP_LABEL_RE.match(m_text):
                return m_text, "marker"

        meta = clip.metadata or {}

        # 2. metadata 直接字段（真实旁白；过滤 v_\d+_\d+ 内部 clip 标签）
        for key in ("text", "label", "title", "scene_title", "source_title", "narration"):
            raw_val = meta.get(key, "")
            if not raw_val:
                continue
            val = str(raw_val).strip()
            if val and not _INTERNAL_CLIP_LABEL_RE.match(val):
                return val, "metadata"

        # 3. description 中标记后面的文字（场景描述兜底，非真实旁白）
        desc = meta.get("description", "") or ""
        if desc:
            import re
            # 尝试 【文字动画】xxx：text 格式（跳过原始 { JSON 片段）
            for m in re.finditer(
                r'【(?:文字动画|逻辑动画|动画)】\S+\s*[：:—\-]\s*(.+?)(?:$|[\n。！？])',
                desc,
            ):
                candidate = m.group(1).strip()
                if candidate and not candidate.startswith("{"):
                    return candidate, "description"

        return "", ""

    async def _resolve_style(
        self,
        visual_config: dict[str, Any] | None,
        extra_params: dict[str, Any] | None,
    ) -> dict[str, Any]:
        """从 Persona 配置中解析视觉风格（LLM 驱动 + 插件可覆盖）。"""
        from clipwright.services.style_interpreter import StyleInterpreter

        # 构建 Persona 上下文（含完整 identity/rhythm 等 + vision_prompt）
        ctx = dict(extra_params or {})
        persona_config = ctx.pop("_persona_config", {})
        identity = ctx.pop("_identity", {})
        persona_context = {
            "identity": identity,
            "extra_params": ctx,
            "vision_prompt": getattr(self, "_vision_prompt", "") or "",
            **persona_config,
        }

        config = dict(visual_config or {})
        # 问题3修复：兼容 animation_styles（dict，如 Zam: data_visualization/text_emphasis）
        # → 拼接为 style_description 字符串，注入 StyleInterpreter 与 LLM MG prompt。
        anim_styles = config.get("animation_styles")
        if isinstance(anim_styles, dict) and anim_styles:
            style_desc_parts = []
            for _k, _v in anim_styles.items():
                if isinstance(_v, str) and _v.strip():
                    style_desc_parts.append(_v.strip())
            if style_desc_parts and not config.get("style_description"):
                config["style_description"] = "；".join(style_desc_parts)
        # ── 结构化色板（PRD §16 R4）──
        # 旧实现无条件注入黑白红作为兜底，并把「以 Persona 注入值为最终准绳」写进
        # LLM 上下文 —— 结果任何 persona 的动画都被强制成 Zam 的配色。
        # 现在只做两件事：
        #   1) persona 真的提供了结构化色板才使用；
        #   2) 没提供时**不编造**，交给 palette 文字描述（`_build_context_section`
        #      的「配色描述」字段）+ DiagramStyle 默认值，并标注来源 fallback。
        has_structured_palette = any(
            config.get(k) for k in ("primary_color", "secondary_color", "accent_color")
        )
        config["palette_source"] = "persona" if has_structured_palette else "fallback"
        if not has_structured_palette and config.get("palette"):
            logger.info(
                "AnimationAgent: persona 无结构化色板，使用 palette 描述生成（source=fallback）"
            )
        # 成本优化（可选）：局部剥离 palette 传给 StyleInterpreter——剥离后 `not palette` 为真，
        # has_exact 快路径触发（有精确 primary_color 即跳过 LLM 调用）。仅影响传给 interpret 的
        # 副本，persona_config / yaml 原样保留（material_agent 的 palette 消费点不受影响）。
        fast_cfg = {k: v for k, v in config.items() if k != "palette"}
        from clipwright.plugins.prompt_registry import PluginPromptRegistry
        plugin_prompts = PluginPromptRegistry.get_for_agent("animation")
        if plugin_prompts:
            persona_context["_plugin_prompts"] = plugin_prompts
        result = await StyleInterpreter.interpret(fast_cfg, persona_context)
        # 问题3修复：保留 style_description（animation_styles 拼接的动画风格描述），
        # 供下游（LLM MG prompt / 文字动画消费点）使用——StyleInterpreter 只返回结构化字段。
        if config.get("style_description") and isinstance(result, dict):
            result.setdefault("style_description", config["style_description"])
        if isinstance(result, dict):
            # PRD §16 R4：把色板来源带出去（persona / fallback），供 prompt 与 trace 标注
            result.setdefault("palette_source", config.get("palette_source", "fallback"))
            if config.get("palette") and not result.get("palette"):
                result["palette"] = config["palette"]
        return result

    @staticmethod
    def _build_diagram_params(
        anim_id: str, text: str, duration_sec: float
    ) -> dict[str, Any]:
        """根据逻辑动画 ID 构建 text_diagram 参数（存储到 metadata，供 Render 使用）。"""
        base: dict[str, Any] = {
            "duration_sec": duration_sec,
            "title": text[:40],
            "preset": anim_id,
        }

        if anim_id in ("diagram", "causation"):
            items = [t.strip() for t in text.split("→")] if "→" in text else [text[:20]]
            base["items"] = items
            base["relations"] = [
                {"from": i, "to": i + 1, "label": "→"}
                for i in range(len(items) - 1)
            ]
        elif anim_id == "comparison":
            parts = (
                [t.strip() for t in text.replace("vs", " VS ").replace("V S", " VS ").split("VS")]
                if "VS" in text.upper()
                else [text[:15], ""]
            )
            base["items"] = [parts[0] if parts else text[:15], parts[1] if len(parts) > 1 else ""]
            base["relations"] = [
                {"from": 0, "to": 1, "label": "VS", "highlight": 0},
            ]
        elif anim_id == "sequence":
            steps = (
                [t.strip() for t in text.replace("→", "|").split("|")]
                if "→" in text or "|" in text
                else [text[:15], "步骤2", "步骤3"]
            )
            base["items"] = steps[:8]
            base["relations"] = [
                {"from": i, "to": i + 1, "label": "→"}
                for i in range(len(steps[:8]) - 1)
            ]
        elif anim_id in ("timeline", "tree", "venn"):
            # 时间线/层级/维恩：用 → 或 | 分隔项
            items = (
                [t.strip() for t in text.replace("→", "|").split("|")]
                if "→" in text or "|" in text
                else [text[:20]]
            )
            base["items"] = items[:8]
        elif anim_id == "hierarchy":
            # 层级图 = tree 的别名，用 → 或 | 分隔
            items = (
                [t.strip() for t in text.replace("→", "|").split("|")]
                if "→" in text or "|" in text
                else [text[:20]]
            )
            base["items"] = items[:9]
            base["preset"] = "hierarchy"
        elif anim_id in ("bar_chart", "pie_chart", "line_chart"):
            # 数据图表：每项格式 "标签:数值" 或纯标签（自动生成值）
            items = (
                [t.strip() for t in text.replace("|", ",").split(",")]
                if "|" in text or "," in text
                else [text[:20]]
            )
            base["items"] = items[:8]
        # 插件图解类型（由 logic_animations 插件提供）
        elif anim_id == "mindmap":
            # "中心词|子1|子2|子3"
            items = [t.strip() for t in text.split("|")] if "|" in text else [text[:20]]
            base["items"] = items[:13]
        elif anim_id == "radar":
            # "标签1:80,标签2:60,标签3:90"
            items = (
                [t.strip() for t in text.replace("|", ",").split(",")]
                if "," in text or "|" in text
                else [text[:20]]
            )
            base["items"] = items[:8]
        elif anim_id == "gantt":
            # "任务1:0:5,任务2:3:8,任务3:7:4"
            items = (
                [t.strip() for t in text.replace("|", ",").split(",")]
                if "," in text or "|" in text
                else [text[:20]]
            )
            base["items"] = items[:10]
        elif anim_id == "venn3":
            # "A|B|C|AB交|AC交|BC交|ABC交"
            items = [t.strip() for t in text.split("|")] if "|" in text else [text[:20]]
            base["items"] = items[:7]
        elif anim_id == "heatmap":
            # "列1,列2,列3|行1:1,2,3|行2:4,5,6"
            items = (
                [t.strip() for t in text.replace("→", "|").split("|")]
                if "|" in text or "→" in text
                else [text[:20]]
            )
            base["items"] = items[:8]
        elif anim_id == "sankey":
            # "源:目标:值|源2:目标2:值2"
            items = (
                [t.strip() for t in text.replace("→", "|").split("|")]
                if "|" in text or "→" in text
                else [text[:20]]
            )
            base["items"] = items[:10]
        elif anim_id == "concept":
            # "节点A:100:200:标签A|节点B:400:200:标签B|节点A->节点B:关系标签"
            items = (
                [t.strip() for t in text.replace("→", "|").split("|")]
                if "|" in text or "→" in text
                else [text[:20]]
            )
            base["items"] = items[:12]
        elif anim_id == "codeblock":
            # codeblock: 用 → 分隔代码行（每行为一行代码）
            items = (
                [t.strip() for t in text.replace("→", "\n").split("\n")]
                if "\n" in text or "→" in text
                else [text[:20]]
            )
            base["items"] = items[:20]
        elif anim_id == "datatable":
            # "表头1,表头2,表头3|行1A,行1B,行1C|行2A,行2B,行2C"
            items = (
                [t.strip() for t in text.replace("→", "|").split("|")]
                if "|" in text or "→" in text
                else [text[:20]]
            )
            base["items"] = items[:8]
        elif anim_id == "quote":
            # "引用内容|作者名"
            items = [t.strip() for t in text.split("|")] if "|" in text else [text[:20]]
            base["items"] = items[:2]
        elif anim_id == "compcard":
            # "特征,A值,B值,胜出方(1/2)|特征2,A2,B2,胜出方"
            items = (
                [t.strip() for t in text.replace("→", "|").split("|")]
                if "|" in text or "→" in text
                else [text[:20]]
            )
            base["items"] = items[:10]
        elif anim_id == "orgchart":
            # "CEO|  VP1|  VP2|   经理A|   经理B"（保留缩进以表示层级）
            items_raw = (
                text.replace("→", "\n").split("\n")
                if "\n" in text or "→" in text
                else [text[:20]]
            )
            base["items"] = items_raw[:15]
        elif anim_id == "flow_chart":
            # 流程图：用 ; 分隔节点，用 -> 分隔边。格式: id:x:y:label:shape;id2...|from->to:label
            parts = text.replace("→", "|").split("|") if "|" in text or "→" in text else [text[:40]]
            base["items"] = parts[:3]
            base["title"] = text[:40]
            base["preset"] = "flow_chart"
        elif anim_id == "sequence_diagram":
            # 序列图：参与者用 , 分隔，消息用 | 分隔。格式: A,B|A->B:消息1|B->A:消息2
            parts = text.replace("→", "|").split("|") if "|" in text or "→" in text else [text[:40]]
            base["items"] = parts[:8]
            base["title"] = text[:40]
            base["preset"] = "sequence_diagram"
        else:
            base["items"] = [text[:20]]

        return base

from __future__ import annotations

import base64
import io
import json
import math
import re
from pathlib import Path
from typing import Any

import pytest
from PIL import Image

# 16x16 纯色 PNG（真实合法 data URI，离线内联展示用；绝不外链 http(s)）
_TINY_PNG_DATA_URI = (
    "data:image/png;base64,"
    "iVBORw0KGgoAAAANSUhEUgAAABAAAAAQCAYAAAAf8/9hAAAAJUlEQVR4nGO02PvjPwMFgIkSzaMGQAATA4WAadQAhtEwYKA8DAAb7gMMTXFthAAAAABJRU5ErkJggg=="
)


def _fade_up(duration: float, *, opacity: float = 1.0, dy: float = 24.0) -> list[dict[str, Any]]:
    mid = round(min(max(duration * 0.25, 0.3), 0.8), 3)
    if mid >= duration:
        mid = round(duration / 2.0, 3)
    return [
        {"time": 0.0, "opacity": 0.0, "translate_y": dy, "easing": "ease-out"},
        {"time": mid, "opacity": opacity, "translate_y": 0.0, "easing": "ease-out"},
        {"time": duration, "opacity": opacity, "translate_y": 0.0},
    ]


def _fade_in(duration: float, *, opacity: float = 1.0) -> list[dict[str, Any]]:
    mid = round(min(max(duration * 0.22, 0.25), 0.7), 3)
    if mid >= duration:
        mid = round(duration / 2.0, 3)
    return [
        {"time": 0.0, "opacity": 0.0},
        {"time": mid, "opacity": opacity},
        {"time": duration, "opacity": opacity},
    ]


def _grow_x(duration: float, *, from_scale: float = 0.2) -> list[dict[str, Any]]:
    mid = round(min(max(duration * 0.25, 0.3), 0.8), 3)
    if mid >= duration:
        mid = round(duration / 2.0, 3)
    return [
        {"time": 0.0, "opacity": 0.0, "scale_x": from_scale},
        {"time": mid, "opacity": 1.0, "scale_x": 1.0},
        {"time": duration, "opacity": 1.0, "scale_x": 1.0},
    ]


def _grow_y(duration: float, *, from_scale: float = 0.2) -> list[dict[str, Any]]:
    mid = round(min(max(duration * 0.3, 0.4), 1.0), 3)
    if mid >= duration:
        mid = round(duration / 2.0, 3)
    return [
        {"time": 0.0, "opacity": 0.0, "scale_y": from_scale},
        {"time": mid, "opacity": 1.0, "scale_y": 1.0},
        {"time": duration, "opacity": 1.0, "scale_y": 1.0},
    ]


def _build_golden_cases() -> list[dict[str, Any]]:
    return [
        {
            "id": "golden_title_reveal",
            "mg_def": {
                "animation_id": "golden_title_reveal",
                "width": 1920,
                "height": 1080,
                "duration_sec": 3.0,
                "style": {"background": "#0f172a"},
                "elements": [
                    {
                        "type": "shape", "id": "title_plate", "shape": "rect",
                        "x": 360, "y": 360, "width": 1200, "height": 320,
                        "background": "#1e293b", "border_radius": 24,
                        "keyframes": _fade_up(3.0, dy=20.0),
                    },
                    {
                        "type": "text", "id": "title_text", "name": "主标题",
                        "content": "核心突破标题", "x": "center", "y": "center",
                        "width": 1160, "height": 140, "text_align": "center",
                        "font_size": 76, "font_color": "#f8fafc",
                        "text_stroke": "2px #0f172a",
                        "keyframes": _fade_up(3.0, dy=28.0),
                    },
                ],
            },
        },
        {
            "id": "golden_lower_third",
            "mg_def": {
                "animation_id": "golden_lower_third",
                "width": 1920,
                "height": 1080,
                "duration_sec": 3.0,
                "style": {"background": "#101828"},
                "elements": [
                    {
                        "type": "shape", "id": "lt_bg", "shape": "rect",
                        "x": 80, "y": 760, "width": 760, "height": 120,
                        "background": "#1e293b", "border_radius": 12,
                        "keyframes": [
                            {"time": 0.0, "opacity": 0.0, "translate_x": -40.0},
                            {"time": 0.5, "opacity": 1.0, "translate_x": 0.0},
                            {"time": 3.0, "opacity": 1.0, "translate_x": 0.0},
                        ],
                    },
                    {
                        "type": "text", "id": "lt_txt", "name": "主讲人条",
                        "content": "主讲人 · 架构师", "x": 120, "y": 790,
                        "width": 680, "height": 60, "font_size": 42,
                        "font_color": "#f8fafc",
                        "keyframes": _fade_in(3.0),
                    },
                ],
            },
        },
        {
            "id": "golden_data_bar_chart",
            "mg_def": {
                "animation_id": "golden_data_bar_chart",
                "width": 1920,
                "height": 1080,
                "duration_sec": 4.0,
                "style": {"background": "#0f172a"},
                "elements": [
                    {
                        "type": "shape", "id": "chart_card", "shape": "rect",
                        "x": 180, "y": 220, "width": 1560, "height": 620,
                        "background": "#1e293b", "border_radius": 20,
                        "keyframes": _fade_in(4.0),
                    },
                    {
                        "type": "text", "id": "chart_title", "content": "年度算力增长对比",
                        "x": 280, "y": 270, "width": 900, "height": 80,
                        "font_size": 56, "font_color": "#f8fafc",
                        "keyframes": _fade_in(4.0),
                    },
                    {
                        "type": "shape", "id": "bar_2023", "shape": "rect",
                        "x": 360, "y": 560, "width": 160, "height": 180,
                        "background": "#38bdf8", "border_radius": 8,
                        "transform_origin": "bottom center",
                        "keyframes": _grow_y(4.0),
                    },
                    {
                        "type": "shape", "id": "bar_2024", "shape": "rect",
                        "x": 720, "y": 480, "width": 160, "height": 260,
                        "background": "#22c55e", "border_radius": 8,
                        "transform_origin": "bottom center",
                        "keyframes": _grow_y(4.0),
                    },
                    {
                        "type": "shape", "id": "bar_2025", "shape": "rect",
                        "x": 1080, "y": 420, "width": 160, "height": 320,
                        "background": "#fbbf24", "border_radius": 8,
                        "transform_origin": "bottom center",
                        "keyframes": _grow_y(4.0),
                    },
                    {
                        "type": "text", "id": "label_2023", "content": "2023",
                        "x": 400, "y": 780, "width": 100, "height": 50,
                        "font_size": 32, "font_color": "#cbd5e1",
                        "keyframes": _fade_in(4.0),
                    },
                    {
                        "type": "text", "id": "label_2024", "content": "2024",
                        "x": 760, "y": 780, "width": 100, "height": 50,
                        "font_size": 32, "font_color": "#cbd5e1",
                        "keyframes": _fade_in(4.0),
                    },
                    {
                        "type": "text", "id": "label_2025", "content": "2025",
                        "x": 1120, "y": 780, "width": 100, "height": 50,
                        "font_size": 32, "font_color": "#cbd5e1",
                        "keyframes": _fade_in(4.0),
                    },
                ],
            },
        },
        {
            "id": "golden_kinetic_cjk_en",
            "mg_def": {
                "animation_id": "golden_kinetic_cjk_en",
                "width": 1920,
                "height": 1080,
                "duration_sec": 2.5,
                "style": {"background": "#0b132b"},
                "elements": [
                    {
                        "type": "text", "id": "kinetic_main", "content": "效率提升 300% Speed",
                        "x": "center", "y": "center", "width": 1400, "height": 160,
                        "font_size": 84, "font_weight": "bold", "font_color": "#fbbf24",
                        "keyframes": [
                            {"time": 0.0, "opacity": 0.0, "scale_x": 0.7, "scale_y": 0.7, "rotate": -6.0},
                            {"time": 0.5, "opacity": 1.0, "scale_x": 1.0, "scale_y": 1.0, "rotate": 0.0},
                            {"time": 2.5, "opacity": 1.0, "scale_x": 1.0, "scale_y": 1.0, "rotate": 0.0},
                        ],
                    },
                    {
                        "type": "text", "id": "kinetic_sub", "content": "更快 · 更稳",
                        "x": 600, "y": 680, "width": 720, "height": 90,
                        "font_size": 48, "font_color": "#f8fafc",
                        "keyframes": _fade_in(2.5),
                    },
                ],
            },
        },
        {
            "id": "golden_vertical_916_shortform",
            "mg_def": {
                "animation_id": "golden_vertical_916_shortform",
                "width": 1080,
                "height": 1920,
                "duration_sec": 2.5,
                "style": {"background": "#101828"},
                "elements": [
                    {
                        "type": "shape", "id": "vert_card", "shape": "rect",
                        "x": 140, "y": 360, "width": 800, "height": 420,
                        "background": "#1e293b", "border_radius": 28,
                        "keyframes": _fade_up(2.5, dy=32.0),
                    },
                    {
                        "type": "text", "id": "vert_title", "content": "竖屏钩子标题",
                        "x": 190, "y": 440, "width": 700, "height": 120,
                        "font_size": 84, "font_color": "#f8fafc", "text_align": "center",
                        "keyframes": _fade_up(2.5, dy=28.0),
                    },
                    {
                        "type": "text", "id": "vert_sub", "content": "3 秒抓住注意力",
                        "x": 240, "y": 620, "width": 600, "height": 80,
                        "font_size": 44, "font_color": "#fbbf24",
                        "keyframes": _fade_in(2.5),
                    },
                    {
                        "type": "line", "id": "vert_accent",
                        "x": 190, "y": 820, "width": 540, "height": 8,
                        "color": "#38bdf8",
                        "keyframes": _grow_x(2.5),
                    },
                ],
            },
        },
        {
            "id": "golden_persona_warm_palette",
            "persona": True,
            "mg_def": {
                "animation_id": "golden_persona_warm_palette",
                "width": 1920,
                "height": 1080,
                "duration_sec": 3.0,
                "style": {"background": "#f5efe6"},
                "elements": [
                    {
                        "type": "shape", "id": "warm_card", "shape": "rect",
                        "x": 260, "y": 340, "width": 1400, "height": 360,
                        "background": "#e7d8c3", "border_radius": 24,
                        "keyframes": _fade_up(3.0, dy=24.0),
                    },
                    {
                        "type": "text", "id": "warm_title", "content": "暖纸杂志主标题",
                        "x": 340, "y": 440, "width": 1240, "height": 130,
                        "font_size": 80, "font_weight": "bold", "font_color": "#1e293b",
                        "keyframes": _fade_up(3.0, dy=28.0),
                    },
                    {
                        "type": "line", "id": "warm_accent",
                        "x": 340, "y": 610, "width": 420, "height": 8,
                        "color": "#c2410c",
                        "keyframes": _grow_x(3.0),
                    },
                ],
            },
        },
        {
            "id": "golden_v2_counter_wipe",
            "mg_def": {
                "animation_id": "golden_v2_counter_wipe",
                "version": 2,
                "width": 1920,
                "height": 1080,
                "duration_sec": 4.0,
                "style": {"background": "#0b132b"},
                "elements": [
                    {
                        "type": "backdrop_card", "id": "card_bg",
                        "x": 120, "y": 140, "width": 760, "height": 420,
                        "background": "rgba(15, 23, 42, 0.78)", "border_radius": 24,
                        "keyframes": _fade_up(4.0, dy=20.0),
                    },
                    {
                        "type": "counter", "id": "kpi_num",
                        "x": 180, "y": 220, "width": 560, "height": 140,
                        "from_val": 0.0, "to_val": 128.5, "decimals": 1,
                        "prefix": "", "suffix": "万", "font_size": 64,
                        "font_color": "#fbbf24",
                        "keyframes": [
                            {"time": 0.0, "opacity": 0.0, "scale": 0.9},
                            {"time": 0.6, "opacity": 1.0, "scale": 1.0},
                            {"time": 4.0, "opacity": 1.0, "scale": 1.0},
                        ],
                    },
                    {
                        "type": "clip_wipe", "id": "wipe_banner",
                        "x": 980, "y": 260, "width": 720, "height": 140,
                        "background": "#0ea5e9",
                        "keyframes": [
                            {"time": 0.0, "opacity": 1.0, "clip_inset": [0, 100, 0, 0]},
                            {"time": 0.8, "opacity": 1.0, "clip_inset": [0, 0, 0, 0]},
                            {"time": 4.0, "opacity": 1.0, "clip_inset": [0, 0, 0, 0]},
                        ],
                    },
                    {
                        "type": "text", "id": "v2_note", "content": "实时数据看板",
                        "x": 180, "y": 620, "width": 560, "height": 80,
                        "font_size": 44, "font_color": "#f0f4f8",
                        "keyframes": _fade_in(4.0),
                    },
                ],
            },
        },
        {
            "id": "golden_v2_svg_group_camera",
            "mg_def": {
                "animation_id": "golden_v2_svg_group_camera",
                "version": 2,
                "width": 1920,
                "height": 1080,
                "duration_sec": 3.0,
                "style": {"background": "#102a43"},
                "camera": {
                    "zoom_from": 1.0,
                    "zoom_to": 1.04,
                    "pan_x": 0.0,
                    "pan_y": -10.0,
                    "easing": "ease-out",
                },
                "elements": [
                    {
                        "type": "backdrop_card", "id": "chart_card",
                        "x": 140, "y": 160, "width": 900, "height": 640,
                        "background": "rgba(15, 23, 42, 0.72)", "border_radius": 24,
                        "keyframes": _fade_in(3.0),
                    },
                    {
                        "type": "svg_path", "id": "trend_curve",
                        "x": 180, "y": 260, "width": 760, "height": 280,
                        "d": "M 0 220 Q 180 40 380 140 T 760 20",
                        "stroke_color": "#38bdf8", "stroke_width": 6,
                        "keyframes": [
                            {"time": 0.0, "opacity": 0.0, "stroke_dashoffset": 500.0},
                            {"time": 1.2, "opacity": 1.0, "stroke_dashoffset": 0.0},
                            {"time": 3.0, "opacity": 1.0, "stroke_dashoffset": 0.0},
                        ],
                    },
                    {
                        "type": "group", "id": "insight_grp",
                        "x": 1120, "y": 240, "width": 680, "height": 420,
                        "keyframes": [
                            {"time": 0.0, "opacity": 0.0, "translate_x": 40.0},
                            {"time": 0.7, "opacity": 1.0, "translate_x": 0.0},
                            {"time": 3.0, "opacity": 1.0, "translate_x": 0.0},
                        ],
                        "children": [
                            {
                                "type": "text", "id": "grp_title", "content": "增长曲线洞察",
                                "x": 20, "y": 40, "font_size": 52,
                                "font_color": "#f0f4f8",
                                "keyframes": [
                                    {"time": 0.0, "opacity": 1.0},
                                    {"time": 3.0, "opacity": 1.0},
                                ],
                            },
                        ],
                    },
                    {
                        "type": "text", "id": "svg_note", "content": "SVG 趋势与分组图层",
                        "x": 180, "y": 740, "width": 760, "height": 70,
                        "font_size": 40, "font_color": "#f0f4f8",
                        "keyframes": _fade_in(3.0),
                    },
                ],
            },
        },
        {
            "id": "golden_local_image_data_uri",
            "mg_def": {
                "animation_id": "golden_local_image_data_uri",
                "width": 1920,
                "height": 1080,
                "duration_sec": 3.0,
                "style": {"background": "#0f172a"},
                "elements": [
                    {
                        "type": "shape", "id": "info_card", "shape": "rect",
                        "x": 120, "y": 260, "width": 960, "height": 520,
                        "background": "#1e293b", "border_radius": 24,
                        "keyframes": _fade_up(3.0, dy=16.0),
                    },
                    {
                        "type": "text", "id": "img_title", "content": "本地图片内联展示",
                        "x": 180, "y": 340, "width": 840, "height": 100,
                        "font_size": 60, "font_color": "#f8fafc",
                        "keyframes": _fade_in(3.0),
                    },
                    {
                        "type": "text", "id": "img_desc", "content": "离线渲染零外链",
                        "x": 180, "y": 500, "width": 720, "height": 70,
                        "font_size": 42, "font_color": "#cbd5e1",
                        "keyframes": _fade_in(3.0),
                    },
                    {
                        "type": "image", "id": "local_chip", "src": _TINY_PNG_DATA_URI,
                        "x": 1180, "y": 320, "width": 420, "height": 420,
                        "keyframes": [
                            {"time": 0.0, "opacity": 0.0, "translate_x": 30.0},
                            {"time": 0.5, "opacity": 1.0, "translate_x": 0.0},
                            {"time": 3.0, "opacity": 1.0, "translate_x": 0.0},
                        ],
                    },
                ],
            },
        },
        {
            "id": "golden_chart_kpi_dark",
            "mg_def": {
                "animation_id": "golden_chart_kpi_dark",
                "width": 1920,
                "height": 1080,
                "duration_sec": 4.0,
                "style": {"background": "#0f172a"},
                "elements": [
                    {
                        "type": "text", "id": "kpi_title", "content": "季度营收趋势 2025",
                        "x": 220, "y": 180, "width": 900, "height": 90,
                        "font_size": 60, "font_color": "#f8fafc",
                        "keyframes": _fade_in(4.0),
                    },
                    {
                        "type": "line", "id": "chart_axis",
                        "x": 260, "y": 800, "width": 1400, "height": 6,
                        "color": "#64748b",
                        "keyframes": _fade_in(4.0),
                    },
                    {
                        "type": "shape", "id": "q1_bar", "shape": "rect",
                        "x": 360, "y": 630, "width": 160, "height": 160,
                        "background": "#38bdf8", "border_radius": 8,
                        "transform_origin": "bottom center",
                        "keyframes": _grow_y(4.0),
                    },
                    {
                        "type": "shape", "id": "q2_bar", "shape": "rect",
                        "x": 680, "y": 550, "width": 160, "height": 240,
                        "background": "#22c55e", "border_radius": 8,
                        "transform_origin": "bottom center",
                        "keyframes": _grow_y(4.0),
                    },
                    {
                        "type": "shape", "id": "q3_bar", "shape": "rect",
                        "x": 1000, "y": 490, "width": 160, "height": 300,
                        "background": "#fbbf24", "border_radius": 8,
                        "transform_origin": "bottom center",
                        "keyframes": _grow_y(4.0),
                    },
                    {
                        "type": "shape", "id": "q4_bar", "shape": "rect",
                        "x": 1320, "y": 410, "width": 160, "height": 380,
                        "background": "#fb7185", "border_radius": 8,
                        "transform_origin": "bottom center",
                        "keyframes": _grow_y(4.0),
                    },
                    {
                        "type": "text", "id": "q1_label", "content": "Q1",
                        "x": 420, "y": 820, "width": 80, "height": 52,
                        "font_size": 34, "font_color": "#cbd5e1",
                        "keyframes": _fade_in(4.0),
                    },
                    {
                        "type": "text", "id": "q2_label", "content": "Q2",
                        "x": 740, "y": 820, "width": 80, "height": 52,
                        "font_size": 34, "font_color": "#cbd5e1",
                        "keyframes": _fade_in(4.0),
                    },
                    {
                        "type": "text", "id": "q3_label", "content": "Q3",
                        "x": 1060, "y": 820, "width": 80, "height": 52,
                        "font_size": 34, "font_color": "#cbd5e1",
                        "keyframes": _fade_in(4.0),
                    },
                    {
                        "type": "text", "id": "q4_label", "content": "Q4",
                        "x": 1380, "y": 820, "width": 80, "height": 52,
                        "font_size": 34, "font_color": "#cbd5e1",
                        "keyframes": _fade_in(4.0),
                    },
                ],
            },
        },
        {
            "id": "golden_quote_card_light",
            "mg_def": {
                "animation_id": "golden_quote_card_light",
                "width": 1920,
                "height": 1080,
                "duration_sec": 3.0,
                "style": {"background": "#f8f9fa"},
                "elements": [
                    {
                        "type": "shape", "id": "quote_card", "shape": "rect",
                        "x": 260, "y": 260, "width": 1400, "height": 560,
                        "background": "#e2e8f0", "border_radius": 28,
                        "keyframes": _fade_up(3.0, dy=16.0),
                    },
                    {
                        "type": "text", "id": "quote_text",
                        "content": "真正的效率提升来自确定性反馈闭环。",
                        "x": 360, "y": 380, "width": 1200, "height": 160,
                        "font_size": 60, "font_color": "#0f172a",
                        "keyframes": _fade_up(3.0, dy=24.0),
                    },
                    {
                        "type": "line", "id": "quote_rule",
                        "x": 360, "y": 600, "width": 360, "height": 8,
                        "color": "#0ea5e9",
                        "keyframes": _grow_x(3.0),
                    },
                    {
                        "type": "text", "id": "quote_author", "content": "工程实践 · 2025",
                        "x": 360, "y": 660, "width": 600, "height": 64,
                        "font_size": 38, "font_color": "#1e293b",
                        "keyframes": _fade_in(3.0),
                    },
                ],
            },
        },
        {
            "id": "golden_vertical_916_kinetic_bilingual",
            "mg_def": {
                "animation_id": "golden_vertical_916_kinetic_bilingual",
                "width": 1080,
                "height": 1920,
                "duration_sec": 3.0,
                "style": {"background": "#0f172a"},
                "elements": [
                    {
                        "type": "shape", "id": "vert_panel", "shape": "rect",
                        "x": 120, "y": 520, "width": 840, "height": 720,
                        "background": "#1e293b", "border_radius": 32,
                        "keyframes": _fade_up(3.0, dy=30.0),
                    },
                    {
                        "type": "text", "id": "vert_bilingual",
                        "content": "竖屏副标题 Vertical Hook",
                        "x": 160, "y": 620, "width": 760, "height": 160,
                        "font_size": 64, "font_color": "#f8fafc", "text_align": "center",
                        "keyframes": _fade_up(3.0, dy=24.0),
                    },
                    {
                        "type": "text", "id": "vert_step", "content": "Step 01: 快速开场",
                        "x": 200, "y": 860, "width": 680, "height": 100,
                        "font_size": 48, "font_color": "#fbbf24",
                        "keyframes": _fade_up(3.0, dy=20.0),
                    },
                    {
                        "type": "line", "id": "vert_underline",
                        "x": 160, "y": 1040, "width": 520, "height": 10,
                        "color": "#38bdf8",
                        "keyframes": _grow_x(3.0),
                    },
                ],
            },
        },
    ]


GOLDEN_CASES: list[dict[str, Any]] = _build_golden_cases()


def _extract_boxes(mg_def: dict[str, Any]) -> list[tuple[float, float, float, float]]:
    boxes = []
    cw = float(mg_def.get("width") or 1920)
    ch = float(mg_def.get("height") or 1080)
    for el in mg_def.get("elements") or []:
        if not isinstance(el, dict) or el.get("type") == "bg":
            continue
        raw_x, raw_y = el.get("x"), el.get("y")
        if not isinstance(raw_x, (int, float)) or not isinstance(raw_y, (int, float)):
            continue
        ew = float(el.get("width") or min(cw * 0.25, 240))
        eh = float(el.get("height") or min(ch * 0.12, 72))
        boxes.append((float(raw_x), float(raw_y), float(raw_x) + ew, float(raw_y) + eh))
    return boxes


def test_golden_cases_offline_contract(tmp_path) -> None:
    from clipwright.animation import mg_fastpath
    from clipwright.animation.mg.type_generation import motion_report
    from clipwright.animation.mg.validator import validate_mg_json
    from clipwright.animation.mg_renderer import MGRenderer
    from clipwright.utils.color_contrast import wcag_contrast_ratio
    from plugins.visual_judge.judge import evaluate_visual_rules
    from PIL import ImageChops

    assert len(GOLDEN_CASES) >= 12
    dumped = json.dumps(GOLDEN_CASES, ensure_ascii=False)
    assert not re.search(r"\bv_\d+_\d+\b", dumped)
    fastpath_count = 0
    for case in GOLDEN_CASES:
        mg = case["mg_def"]
        ok, errs = validate_mg_json(mg, strict_endpoints=True)
        assert ok, f"{case['id']}: {errs}"
        verdict = evaluate_visual_rules(mg_def=mg)
        assert verdict.get("passed") is True, (case["id"], verdict)
        html = MGRenderer.render(mg, base_dir=case.get("base_dir"))
        assert "<html" in html.lower()
        assert "https://" not in html
        rep = motion_report(mg, float(mg["duration_sec"]))
        assert rep["moving_count"] >= 1, (case["id"], rep)
        bg = str((mg.get("style") or {}).get("background") or "#0f172a")
        w, h = float(mg["width"]), float(mg["height"])
        for el in mg.get("elements") or []:
            if el.get("type") != "text":
                continue
            if isinstance(el.get("x"), (int, float)) and isinstance(el.get("width"), (int, float)):
                assert 0 <= float(el["x"]) and float(el["x"]) + float(el["width"]) <= w
            if isinstance(el.get("y"), (int, float)) and isinstance(el.get("height"), (int, float)):
                assert 0 <= float(el["y"]) and float(el["y"]) + float(el["height"]) <= h
            fc = str(el.get("font_color") or "")
            if fc.startswith("#") and bg.startswith("#"):
                assert wcag_contrast_ratio(fc, bg) >= 4.5, (case["id"], fc, bg)
        if h > w:
            for _, y0, _, y1 in _extract_boxes(mg):
                assert y0 >= 0.08 * h and y1 <= 0.88 * h, (case["id"], y0, y1)
        eligible, reason = mg_fastpath.fastpath_eligible(mg)
        if eligible:
            fastpath_count += 1
            frames, _ = mg_fastpath.render_frames(
                mg, tmp_path / f"fp_{case['id']}", (int(w), int(h)), 2.0
            )
            assert frames, case["id"]
            with Image.open(frames[-1]) as im:
                rgba = im.convert("RGBA")
                assert rgba.size == (int(w), int(h))
                assert rgba.getextrema()[3][1] > 0
        if "persona" in str(case.get("id", "")).lower() or case.get("persona"):
            assert "#111111" not in html.lower()
            assert "#4f8cff" not in html.lower()
        if any(e.get("type") == "image" for e in mg.get("elements") or []):
            assert "data:image/" in html
    assert fastpath_count >= 4

    # Render every Golden spec in a real browser at three timestamps and compare pixels.
    from clipwright.animation.agentic.frames import write_preview_html

    sync = pytest.importorskip("playwright.sync_api")
    with sync.sync_playwright() as playwright:
        if not Path(playwright.chromium.executable_path).is_file():
            pytest.skip("Chromium unavailable for rendered Golden checks")
        browser = playwright.chromium.launch(headless=True)
        try:
            for case in GOLDEN_CASES:
                mg = case["mg_def"]
                w, h = int(mg["width"]), int(mg["height"])
                dur = float(mg["duration_sec"])
                html_path = write_preview_html(
                    mg, width=w, height=h, out_dir=tmp_path / "browser" / case["id"]
                )
                page = browser.new_page(viewport={"width": w, "height": h}, device_scale_factor=1)
                frames: list[Path] = []
                try:
                    page.goto(html_path.resolve().as_uri())
                    page.wait_for_function("window.__timelines && window.__timelines.main", timeout=30000)
                    for idx, progress in enumerate((0.0, 0.5, 1.0)):
                        t = min(dur, max(0.0, progress * dur))
                        page.evaluate("(t) => window.__timelines.main.seek(t)", t)
                        shot = tmp_path / f"golden_{case['id']}_{idx}.png"
                        page.screenshot(path=str(shot), omit_background=True)
                        frames.append(shot)
                finally:
                    page.close()
                with Image.open(frames[0]) as im:
                    first = im.convert("RGBA")
                    assert first.size == (w, h), case["id"]
                with Image.open(frames[-1]) as im:
                    last = im.convert("RGBA")
                assert first.getchannel("A").getextrema()[1] > 128, case["id"]
                diff = ImageChops.difference(first, last)
                changed = sum(1 for px in diff.getdata() if px != (0, 0, 0, 0))
                assert changed > 0, f"{case['id']} stayed visually static"
        finally:
            browser.close()
    assert fastpath_count >= max(4, math.ceil(len(GOLDEN_CASES) * 0.4))

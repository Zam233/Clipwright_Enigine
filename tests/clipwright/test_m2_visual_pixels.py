"""Regression coverage for the rendered animation visual gate."""
import asyncio
from pathlib import Path

import pytest
from PIL import Image

from clipwright.animation.agent_tool_impl import capture_preview_frames
from clipwright.animation.agentic.frames import write_preview_html


def test_browser_capture_keeps_alpha_and_aligns_background_clock(tmp_path: Path):
    sync = pytest.importorskip("playwright.sync_api")
    with sync.sync_playwright() as playwright:
        if not Path(playwright.chromium.executable_path).is_file():
            pytest.skip("Chromium is unavailable")
    mg = {
        "duration_sec": 2.0,
        "elements": [{
            "type": "shape", "x": 20, "y": 20, "width": 20, "height": 20,
            "background": "#ff000080",
            "keyframes": [{"time": 0, "translate_x": 0, "opacity": 1}, {"time": 2, "translate_x": 40, "opacity": 1}],
        }],
    }
    html = write_preview_html(mg, width=160, height=90, out_dir=tmp_path)
    colors = [(20, 70, 140), (30, 120, 60), (130, 50, 30), (180, 170, 10), (60, 10, 180)]
    backgrounds = []
    for idx, color in enumerate(colors):
        path = tmp_path / f"bg{idx}.png"
        Image.new("RGB", (160, 90), color).save(path)
        backgrounds.append({"path": str(path), "time_sec": 0.5 * idx})

    result = asyncio.run(capture_preview_frames(str(html), background_frames=backgrounds[::-1]))

    assert result["success"] and result["composited"]
    assert result["times"] == [0.0, 0.5, 1.0, 1.5, 2.0]
    for idx, (raw, composite) in enumerate(zip(result["raw_frames"], result["frames"], strict=True)):
        with Image.open(raw) as overlay, Image.open(composite) as merged:
            assert overlay.size == merged.size == (160, 90)
            assert overlay.convert("RGBA").getpixel((0, 0))[3] == 0
            assert merged.convert("RGB").getpixel((0, 0)) == colors[idx]
            x = 30 + idx * 10
            assert 120 <= overlay.convert("RGBA").getpixel((x, 30))[3] <= 136
            assert merged.convert("RGB").getpixel((x, 30))[0] > colors[idx][0]

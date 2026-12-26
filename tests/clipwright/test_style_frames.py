"""Style brief/palette regression (migrated from removed orphan `style_frames` island)."""
from __future__ import annotations

from clipwright.animation.brief import STYLE_LIBRARY, build_brief, style_prompt_block


def test_style_library_has_prompt_palette_and_motion_contract() -> None:
    brief = build_brief("数据增长", {"display_name": "知识区"}, 5)
    assert len(brief.palette) >= 2
    block = style_prompt_block(brief)
    assert brief.style_id in block
    assert "palette" in block.lower()
    assert any(
        style.style_id == "swiss-editorial" and style.palette and style.signals
        for style in STYLE_LIBRARY.values()
    )

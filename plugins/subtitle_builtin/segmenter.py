"""文稿标点断句与基础时间切分（plugins/subtitle_builtin）。"""

from __future__ import annotations

import re
from typing import Any

_SPLIT_SENTENCE_RE = re.compile(r"(?<=[。！？!?；;\n])")
_SPLIT_PUNCT_RE = re.compile(r"(?<=[。！？!?；;，,、\n])")


def segment_script_text(
    text: str,
    *,
    total_duration_sec: float = 0.0,
    max_chars_per_line: int = 20,
    start_offset_sec: float = 0.0,
    split_mode: str = "punctuation",
) -> list[dict[str, Any]]:
    """按中英文标点与行宽切分文稿并按字数比例分配基础时间戳。"""
    raw = str(text or "").strip()
    if not raw:
        return []
    limit = max(6, int(max_chars_per_line or 20))
    splitter = _SPLIT_SENTENCE_RE if str(split_mode or "").lower() == "sentence" else _SPLIT_PUNCT_RE
    chunks: list[str] = []
    for part in splitter.split(raw):
        cleaned = part.strip()
        if not cleaned:
            continue
        while len(cleaned) > limit:
            # 尽量在逗号/顿号/空格处折行
            cut = limit
            for sep in ("，", ",", "、", " "):
                pos = cleaned.rfind(sep, 4, limit + 1)
                if pos > 0:
                    cut = pos + 1
                    break
            chunks.append(cleaned[:cut].strip())
            cleaned = cleaned[cut:].strip()
        if cleaned:
            chunks.append(cleaned)

    if not chunks:
        return []

    total_chars = sum(max(1, len(c)) for c in chunks)
    dur = float(total_duration_sec or 0.0)
    if dur <= 0:
        dur = max(1.0, round(total_chars / 4.5, 2))

    cursor = max(0.0, float(start_offset_sec or 0.0))
    out: list[dict[str, Any]] = []
    for idx, chunk in enumerate(chunks, 1):
        span = max(0.4, round(dur * (max(1, len(chunk)) / total_chars), 3))
        end = round(cursor + span, 3)
        out.append({
            "index": idx,
            "start_sec": round(cursor, 3),
            "end_sec": end,
            "text": chunk,
        })
        cursor = end
    return out

"""文稿标点断句与基础时间切分（plugins/subtitle_builtin）。"""

from __future__ import annotations

import re
from typing import Any

_SPLIT_SENTENCE_RE = re.compile(r"(?<=[。！？!?；;\n])")
_SPLIT_PUNCT_RE = re.compile(r"(?<=[。！？!?；;，,、\n])")


def _norm_char_seq(text: str) -> str:
    return re.sub(r"\s+", "", str(text or ""))


def _remap_chunks_from_words(
    chunks: list[str],
    words: list[dict[str, Any]],
) -> list[dict[str, Any]] | None:
    """基于已有词级时间戳 words[] 为重切后的新分句映射精确起止时间与切片 words。"""
    clean_words: list[dict[str, Any]] = []
    for w in words:
        if not isinstance(w, dict):
            continue
        tok = str(w.get("word") or w.get("text") or "").strip()
        if not tok:
            continue
        s = float(w.get("start_sec", w.get("start", 0.0)) or 0.0)
        e = float(w.get("end_sec", w.get("end", s)) or s)
        if e < s:
            e = s
        clean_words.append({"word": tok, "start_sec": round(s, 3), "end_sec": round(e, 3)})
    if not clean_words:
        return None

    # 展开字符级时间锚点，使任意标点切分都能精确命中起止词
    char_spans: list[tuple[float, float, int]] = []
    for wi, w in enumerate(clean_words):
        norm_tok = _norm_char_seq(w["word"])
        if not norm_tok:
            continue
        dur = max(0.01, w["end_sec"] - w["start_sec"])
        step = dur / len(norm_tok)
        for ci in range(len(norm_tok)):
            cs = w["start_sec"] + ci * step
            ce = w["start_sec"] + (ci + 1) * step
            char_spans.append((cs, ce, wi))
    if not char_spans:
        return None

    total_anchors = len(char_spans)
    cursor = 0
    prev_end = clean_words[0]["start_sec"]
    out: list[dict[str, Any]] = []
    for idx, chunk in enumerate(chunks, 1):
        c_len = max(1, len(_norm_char_seq(chunk)))
        if cursor >= total_anchors:
            start = prev_end
            end = round(start + max(0.3, c_len * 0.18), 3)
            out.append({"index": idx, "start_sec": round(start, 3), "end_sec": end, "text": chunk, "words": []})
            prev_end = end
            continue
        end_cursor = min(total_anchors, cursor + c_len)
        # 末条兜底吃齐剩余尾字
        if idx == len(chunks):
            end_cursor = total_anchors
        seg_slice = char_spans[cursor:end_cursor]
        start = max(prev_end, seg_slice[0][0])
        end = max(start + 0.15, seg_slice[-1][1])
        word_indices = sorted({item[2] for item in seg_slice})
        sliced_words = [clean_words[wi] for wi in word_indices]
        out.append({
            "index": idx,
            "start_sec": round(start, 3),
            "end_sec": round(end, 3),
            "text": chunk,
            "words": sliced_words,
        })
        cursor = end_cursor
        prev_end = end
    return out


def segment_script_text(
    text: str,
    *,
    total_duration_sec: float = 0.0,
    max_chars_per_line: int = 20,
    start_offset_sec: float = 0.0,
    split_mode: str = "punctuation",
    words: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """按中英文标点与行宽切分文稿并分配时间戳（有 words[] 时优先精确映射）。"""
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

    if words:
        remapped = _remap_chunks_from_words(chunks, words)
        if remapped:
            return remapped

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

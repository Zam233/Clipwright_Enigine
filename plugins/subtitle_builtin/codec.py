"""SRT / VTT / ASS / JSON 字幕编解码纯函数（plugins/subtitle_builtin）。"""

from __future__ import annotations

import json
import re
from typing import Any


def _time_to_sec(h: str, m: str, s: str, frac: str) -> float:
    denom = 1000.0 if len(frac) == 3 else (100.0 if len(frac) == 2 else float(10 ** max(1, len(frac))))
    return int(h) * 3600.0 + int(m) * 60.0 + int(s) + int(frac) / denom


def _sec_to_srt_time(sec: float) -> str:
    sec = max(0.0, float(sec))
    h = int(sec // 3600)
    m = int((sec % 3600) // 60)
    s = int(sec % 60)
    ms = int(round((sec % 1.0) * 1000))
    if ms >= 1000:
        s += 1
        ms -= 1000
    return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"


def _sec_to_vtt_time(sec: float) -> str:
    return _sec_to_srt_time(sec).replace(",", ".")


def _sec_to_ass_time(sec: float) -> str:
    sec = max(0.0, float(sec))
    h = int(sec // 3600)
    m = int((sec % 3600) // 60)
    s = int(sec % 60)
    cs = int(round((sec % 1.0) * 100))
    if cs >= 100:
        s += 1
        cs -= 100
    return f"{h}:{m:02d}:{s:02d}.{cs:02d}"


def parse_subtitles(content: str, fmt: str = "auto") -> list[dict[str, Any]]:
    """解析 SRT / VTT / ASS / JSON 为标准片段字典列表。"""
    raw = str(content or "").strip()
    if not raw:
        return []

    detected = str(fmt or "auto").strip().lower()
    if detected == "auto":
        if raw.startswith("{") or raw.startswith("["):
            detected = "json"
        elif raw.upper().startswith("WEBVTT"):
            detected = "vtt"
        elif "[Events]" in raw or "Dialogue:" in raw:
            detected = "ass"
        else:
            detected = "srt"

    if detected == "json":
        data = json.loads(raw)
        items = data.get("segments", []) if isinstance(data, dict) else (data if isinstance(data, list) else [])
        out: list[dict[str, Any]] = []
        for idx, item in enumerate(items, 1):
            if not isinstance(item, dict):
                continue
            out.append({
                "index": int(item.get("index", idx)),
                "start_sec": float(item.get("start_sec", item.get("start", 0.0))),
                "end_sec": float(item.get("end_sec", item.get("end", 0.0))),
                "text": str(item.get("text") or "").strip(),
            })
        return [x for x in out if x["text"]]

    if detected == "ass":
        out = []
        idx = 1
        for line in raw.splitlines():
            if not line.startswith("Dialogue:"):
                continue
            parts = line[len("Dialogue:"):].split(",", 9)
            if len(parts) < 10:
                continue
            m_start = re.match(r"\s*(\d+):(\d+):(\d+)[.,](\d+)", parts[1])
            m_end = re.match(r"\s*(\d+):(\d+):(\d+)[.,](\d+)", parts[2])
            if not m_start or not m_end:
                continue
            text = re.sub(r"\{[^}]*\}", "", parts[9]).replace("\\N", "\n").strip()
            if not text:
                continue
            out.append({
                "index": idx,
                "start_sec": _time_to_sec(*m_start.group(1, 2, 3, 4)),
                "end_sec": _time_to_sec(*m_end.group(1, 2, 3, 4)),
                "text": text,
            })
            idx += 1
        return out

    # SRT / VTT 共用时间块解析
    body = re.sub(r"^WEBVTT[^\n]*\n+", "", raw, flags=re.IGNORECASE)
    segments: list[dict[str, Any]] = []
    blocks = re.split(r"\r?\n\s*\r?\n", body.strip())
    auto_idx = 1
    for block in blocks:
        lines = [ln.rstrip("\r") for ln in block.strip().splitlines()]
        if len(lines) < 2:
            continue
        time_line_idx = 0
        index = auto_idx
        if re.match(r"^\d+$", lines[0].strip()) and len(lines) >= 3:
            index = int(lines[0].strip())
            time_line_idx = 1
        time_match = re.match(
            r"(?:(\d+):)?(\d+):(\d+)[.,](\d+)\s*-->\s*(?:(\d+):)?(\d+):(\d+)[.,](\d+)",
            lines[time_line_idx].strip(),
        )
        if not time_match:
            continue
        h1, m1, s1, f1, h2, m2, s2, f2 = time_match.groups()
        start = _time_to_sec(h1 or "0", m1, s1, f1)
        end = _time_to_sec(h2 or "0", m2, s2, f2)
        text = "\n".join(lines[time_line_idx + 1:]).strip()
        if not text:
            continue
        segments.append({
            "index": index,
            "start_sec": round(start, 3),
            "end_sec": round(end, 3),
            "text": text,
        })
        auto_idx += 1
    return segments


def export_subtitles(segments: list[dict[str, Any]], fmt: str = "srt") -> str:
    """将标准片段列表导出为 SRT / VTT / ASS / JSON。"""
    target = str(fmt or "srt").strip().lower()
    if target == "json":
        return json.dumps({"segments": segments}, ensure_ascii=False, indent=2)

    if target == "vtt":
        lines = ["WEBVTT", ""]
        for seg in segments:
            s = _sec_to_vtt_time(float(seg.get("start_sec", 0.0)))
            e = _sec_to_vtt_time(float(seg.get("end_sec", 0.0)))
            lines.append(f"{s} --> {e}")
            lines.append(str(seg.get("text") or ""))
            lines.append("")
        return "\n".join(lines)

    if target == "ass":
        from .ass_style import build_ass_document

        return build_ass_document(segments)

    # 默认 SRT
    lines = []
    for i, seg in enumerate(segments, 1):
        s = _sec_to_srt_time(float(seg.get("start_sec", 0.0)))
        e = _sec_to_srt_time(float(seg.get("end_sec", 0.0)))
        lines.append(str(i))
        lines.append(f"{s} --> {e}")
        lines.append(str(seg.get("text") or ""))
        lines.append("")
    return "\n".join(lines)

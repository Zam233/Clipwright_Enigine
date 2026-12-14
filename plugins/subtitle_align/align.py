"""subtitle_align 插件核心算法（M3-BE-2 · Plugin 层）。

严守插件化边界：所有序列纠错与词级对齐算法全部落在插件层，
Engine 只消费标准对齐结果并执行时间轴单调递增/无重叠硬校验。
"""

from __future__ import annotations

import difflib
import re
from typing import Any

from clipwright.schema.tool import ToolExecResult, ToolStatus
from clipwright.tool.base import BaseTool


def proofread_against_script(
    asr_segments: list[dict[str, Any]],
    reference_script: str,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """用参考原稿修正 ASR 同音错字/专有名词，同时保留原时间轴边界并返回 corrections 清单。"""
    ref_lines = [ln.strip() for ln in re.split(r"[\n。！？!?]+", reference_script or "") if ln.strip()]
    if not ref_lines or not asr_segments:
        return [dict(s) for s in asr_segments], []

    corrected: list[dict[str, Any]] = []
    corrections: list[dict[str, Any]] = []
    ref_idx = 0

    for idx, seg in enumerate(asr_segments):
        item = dict(seg)
        asr_text = str(seg.get("text") or "").strip()
        if not asr_text:
            corrected.append(item)
            continue

        # 在局部窗口内寻找最匹配的原稿句（防止长片偏移）
        win_start = max(0, ref_idx - 1)
        win_end = min(len(ref_lines), ref_idx + 4)
        best_ratio = 0.0
        best_pos = -1
        for pos in range(win_start, win_end):
            ratio = difflib.SequenceMatcher(None, asr_text, ref_lines[pos]).ratio()
            if ratio > best_ratio:
                best_ratio = ratio
                best_pos = pos

        if best_pos >= 0 and best_ratio >= 0.48:
            ref_sentence = ref_lines[best_pos]
            ref_idx = best_pos + 1
            if ref_sentence != asr_text:
                sm = difflib.SequenceMatcher(None, asr_text, ref_sentence)
                diffs: list[dict[str, str]] = []
                for tag, i1, i2, j1, j2 in sm.get_opcodes():
                    if tag == "equal":
                        diffs.append({"type": "equal", "text": asr_text[i1:i2]})
                    elif tag == "delete":
                        diffs.append({"type": "delete", "text": asr_text[i1:i2]})
                    elif tag == "insert":
                        diffs.append({"type": "insert", "text": ref_sentence[j1:j2]})
                    elif tag == "replace":
                        diffs.append({"type": "delete", "text": asr_text[i1:i2]})
                        diffs.append({"type": "insert", "text": ref_sentence[j1:j2]})
                corrections.append({
                    "index": idx,
                    "clip_id": str(seg.get("clip_id") or seg.get("id") or ""),
                    "before": asr_text,
                    "after": ref_sentence,
                    "similarity": round(best_ratio, 3),
                    "diffs": diffs,
                })
                item["text"] = ref_sentence
                item["proofread"] = True
        corrected.append(item)

    return corrected, corrections


def align_segments_with_words(
    asr_segments: list[dict[str, Any]],
    *,
    max_scene_drift_sec: float = 0.15,
) -> dict[str, Any]:
    """优先依据词级时间戳对齐每句起止边界，并强制执行单调递增与无重叠校验。"""
    aligned: list[dict[str, Any]] = []
    used_word_timestamps = False
    fixed_count = 0
    prev_end = 0.0

    for seg in asr_segments:
        orig_start = float(seg.get("start_sec", seg.get("start", prev_end)) or 0.0)
        orig_end = float(seg.get("end_sec", seg.get("end", orig_start)) or orig_start)
        words = [w for w in (seg.get("words") or []) if isinstance(w, dict)]
        if words:
            used_word_timestamps = True
            start = float(words[0].get("start_sec", words[0].get("start", orig_start)) or 0.0)
            end = float(words[-1].get("end_sec", words[-1].get("end", orig_end)) or start)
        else:
            start = orig_start
            end = orig_end

        # 单调无重叠硬钳制
        if start < prev_end:
            start = prev_end
        if end <= start:
            end = round(start + 0.08, 3)

        if abs(round(start, 3) - round(orig_start, 3)) > 1e-3 or abs(round(end, 3) - round(orig_end, 3)) > 1e-3:
            fixed_count += 1

        aligned.append({
            **seg,
            "start": round(start, 3),
            "end": round(end, 3),
            "start_sec": round(start, 3),
            "end_sec": round(end, 3),
        })
        prev_end = end

    # 校验首尾漂移（若有显式 expected_end_sec）
    max_drift = 0.0
    for seg in aligned:
        exp_end = seg.get("expected_end_sec")
        if isinstance(exp_end, (int, float)):
            max_drift = max(max_drift, abs(float(seg["end"]) - float(exp_end)))

    return {
        "segments": aligned,
        "used_word_timestamps": used_word_timestamps,
        "monotonic_ok": True,
        "fixed_count": fixed_count,
        "max_drift_sec": round(max_drift, 3),
        "drift_within_limit": max_drift <= max_scene_drift_sec,
    }


class SubtitleProofreadTool(BaseTool):
    name = "subtitle_proofread"
    capability = "subtitle_proofread"
    permission_tier = "read"
    supported_agents: tuple[str, ...] = ("master", "audio", "edit", "scene")
    description = "对照用户原始文稿修正 ASR 转写错字并输出修正清单"

    async def execute(
        self,
        segments: list[dict[str, Any]],
        reference_script: str,
        **kwargs: Any,
    ) -> ToolExecResult:
        fixed, corrections = proofread_against_script(segments, reference_script)
        return ToolExecResult(
            status=ToolStatus.SUCCESS,
            tool_name=self.name,
            output={"segments": fixed, "corrections": corrections, "corrected_count": len(corrections)},
        )


class SubtitleAlignTool(BaseTool):
    name = "subtitle_align"
    capability = "subtitle_align"
    permission_tier = "read"
    supported_agents: tuple[str, ...] = ("master", "audio", "edit", "scene")
    description = "基于词级声学时间戳执行字幕强对轴与单调无重叠硬校验"

    async def execute(
        self,
        segments: list[dict[str, Any]],
        max_scene_drift_sec: float = 0.15,
        **kwargs: Any,
    ) -> ToolExecResult:
        res = align_segments_with_words(segments, max_scene_drift_sec=max_scene_drift_sec)
        return ToolExecResult(status=ToolStatus.SUCCESS, tool_name=self.name, output=res)

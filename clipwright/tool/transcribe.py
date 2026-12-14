"""语音转文字与文字转语音工具。"""

from __future__ import annotations

import subprocess
import uuid
import tempfile
from pathlib import Path
from typing import Any, Optional

from clipwright.config import logger
from clipwright.schema.tool import ToolExecResult, ToolStatus
from clipwright.tool.base import BaseTool


class WhisperTranscribeTool(BaseTool):
    """语音转文字 — 使用 Whisper 或 API 进行语音识别。"""
    name = "whisper_transcribe"
    capability = "transcribe"
    capability_priority = 10
    permission_tier = "costly"
    agent_callable = True
    supported_agents = ("master", "structure", "material", "edit", "animation", "audio", "quality", "scene", "research")
    description = "将音频文件转为文字字幕（SRT/JSON/VTT），支持多语种（含词级时间戳与静音段）"
    dependencies = []

    async def execute(
        self,
        audio_path: str,
        language: str = "zh",
        output_format: str = "json",
        **kwargs: Any,
    ) -> ToolExecResult:
        if not Path(audio_path).exists():
            return ToolExecResult(status=ToolStatus.ERROR, tool_name=self.name, error=f"音频文件不存在: {audio_path}")

        try:
            # 使用 stt service
            from clipwright.services.stt import STTService
            svc = STTService()
            result = await svc.transcribe(audio_path, language=language)
            if isinstance(result, dict):
                segments = result.get("segments", [])
                text = result.get("text", "")
            else:
                segments = list(getattr(result, "segments", None) or [])
                text = str(getattr(result, "text", "") or "")

            output = {
                "text": text,
                "segments": segments,
                "language": language,
                "duration_sec": round(segments[-1]["end"], 1) if segments else 0,
            }

            # V6 短语级打包：给需要把转写塞进 prompt 的调用方一个**紧凑视图**
            # （逐词 JSON 动辄几十 KB，短语视图的字符数可降 90%+），
            # 静音区间单独保留作为切点候选。
            try:
                from clipwright.services.transcript_pack import pack_segments

                pack = pack_segments(
                    segments,
                    total_duration=output["duration_sec"] or None,
                    raw_payload={"text": text, "segments": segments},
                )
                output["phrases"] = [p.to_dict() for p in pack.phrases]
                output["packed_text"] = pack.text
                output["silences"] = pack.silences
                output["compression"] = round(pack.compression, 4)
            except Exception as exc:  # 打包失败不影响转写结果
                logger.warning("转写短语打包失败（忽略）: %s", exc)

            if output_format == "srt":
                from clipwright.services.subtitle import _to_srt_time

                lines = []
                for i, seg in enumerate(segments, 1):
                    start = _to_srt_time(float(seg["start"]))
                    end = _to_srt_time(float(seg["end"]))
                    lines.append(f"{i}\n{start} --> {end}\n{seg['text']}\n")
                output["srt"] = "\n".join(lines)
            elif output_format == "vtt":
                # 描述里一直宣称支持 VTT，旧实现静默回落 JSON（审计 P2）。
                from clipwright.services.subtitle import _to_srt_time

                lines = ["WEBVTT", ""]
                for i, seg in enumerate(segments, 1):
                    start = _to_srt_time(float(seg["start"])).replace(",", ".")
                    end = _to_srt_time(float(seg["end"])).replace(",", ".")
                    lines.append(f"{i}\n{start} --> {end}\n{seg['text']}\n")
                output["vtt"] = "\n".join(lines)
            elif output_format not in ("json", ""):
                return ToolExecResult(
                    status=ToolStatus.ERROR, tool_name=self.name,
                    error=f"unsupported output_format: {output_format}（支持 srt / vtt / json）",
                )

            return ToolExecResult(status=ToolStatus.SUCCESS, tool_name=self.name, output=output)
        except Exception as e:
            logger.error("WhisperTranscribe 失败: %s", e)
            return ToolExecResult(status=ToolStatus.ERROR, tool_name=self.name, error=str(e))



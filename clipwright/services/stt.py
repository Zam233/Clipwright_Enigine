"""语音转文字服务 — Whisper 转录 + 文本对齐。

能力：
1. transcribe: 将音频/视频文件转为带时间戳的文字
2. align: 将已有转录文本与音频对齐（匹配文案到配音）

后端策略：
- 优先使用 whisper Python 包
- 其次 faster-whisper
- 最后使用 FFmpeg + 模拟对齐（保底）
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import subprocess
import tempfile
from pathlib import Path
from typing import Any, Optional

from clipwright.config import logger


class STTResult:
    """语音转文字的结果。"""
    def __init__(
        self,
        text: str,
        segments: list[dict[str, Any]],
        language: str = "",
        duration_sec: float = 0,
        model: str = "",
        success: bool = True,
        error: str = "",
    ):
        self.text = text
        self.segments = segments  # [{start, end, text, confidence}]
        self.language = language
        self.duration_sec = duration_sec
        self.model = model
        self.success = success
        self.error = error

    def to_dict(self) -> dict[str, Any]:
        return {
            "success": self.success,
            "text": self.text,
            "segments": self.segments,
            "language": self.language,
            "duration_sec": self.duration_sec,
            "model": self.model,
            "error": self.error,
        }


class STTService:
    """语音转文字服务。"""

    def __init__(self) -> None:
        """无状态：模型缓存归 `plugins/stt_providers/backends.py`（能力方）。"""

    # ── 转录 ──

    async def transcribe(
        self,
        audio_path: str,
        language: str = "",
        model_size: str = "base",
        word_timestamps: bool = True,
    ) -> STTResult:
        """将音频文件转为带时间戳的文字。

        Args:
            audio_path: 音频或视频文件路径
            language: 语言代码（如 zh, en），留空自动检测
            model_size: Whisper 模型大小（tiny/base/small/medium/large）
            word_timestamps: 是否返回字级别时间戳
        """
        path = Path(audio_path)
        if not path.exists():
            return STTResult(text="", segments=[], success=False, error=f"文件不存在: {audio_path}")

        # 如果是视频，先提取音频（同步 ffmpeg，offload 到线程避免冻住事件循环）
        audio_file = await asyncio.to_thread(self._ensure_audio, path)
        # 轮 81：临时 wav 用完即删（旧实现每次视频转写泄漏一个文件）
        tmp_audio = audio_file != str(path)

        try:
            return await self._transcribe_any(audio_file, language, model_size, word_timestamps)
        finally:
            if tmp_audio:
                try:
                    Path(audio_file).unlink(missing_ok=True)
                except OSError:
                    pass

    async def _transcribe_any(
        self, audio_file: str, language: str, model_size: str, word_timestamps: bool
    ) -> STTResult:
        """依次尝试已注册 STT 后端（whisper → faster-whisper → 插件后端）→ 保底占位。

        B-2：后端顺序由 `providers/stt` 注册表决定（门面即注册表，插件可贡献
        新 STT provider）；注册表不可用时回退旧硬编码顺序（行为兼容）。
        """
        from clipwright.providers.stt import resolve_stt_backends

        backends = resolve_stt_backends(self)
        for name, fn in backends:
            try:
                # CPU 推理可达数分钟，必须 offload
                result = await asyncio.to_thread(
                    fn, audio_file, language, model_size, word_timestamps
                )
                if result.success:
                    return result
            except Exception as e:
                logger.debug("%s 不可用 (%s)，尝试下一个后端...", name, e)

        # 保底：FFmpeg 提取音频信息 + 占位结果
        duration = await asyncio.to_thread(self._get_duration, audio_file)
        return STTResult(
            text="",
            segments=[],
            duration_sec=duration,
            model="none",
            success=False,
            error="Whisper 未安装。请安装: pip install whisper 或 pip install faster-whisper",
        )

    # ── 文本对齐 ──

    async def align(
        self,
        audio_path: str,
        transcript_text: str,
        language: str = "",
    ) -> STTResult:
        """将已有的转录文本与音频对齐，生成带时间戳的字幕分段。

        即使没有 Whisper 模型，也可以通过音频时长估算时间戳。
        """
        path = Path(audio_path)
        if not path.exists():
            return STTResult(text="", segments=[], success=False, error=f"文件不存在: {audio_path}")

        audio_file = await asyncio.to_thread(self._ensure_audio, path)
        duration = await asyncio.to_thread(self._get_duration, audio_file)

        # 按句子分段并估算时间
        sentences = self._split_sentences(transcript_text)
        if not sentences:
            return STTResult(text="", segments=[], success=False, error="文本为空")

        # 按字符比例分配时间
        total_chars = sum(len(s) for s in sentences)
        if total_chars == 0:
            return STTResult(text="", segments=[], success=False, error="文本为空")

        segments: list[dict[str, Any]] = []
        current_time = 0.0
        for sent in sentences:
            char_ratio = len(sent) / total_chars
            seg_duration = duration * char_ratio
            segments.append({
                "start": round(current_time, 2),
                "end": round(current_time + seg_duration, 2),
                "text": sent.strip(),
                "confidence": 0.5,
            })
            current_time += seg_duration

        return STTResult(
            text=transcript_text,
            segments=segments,
            duration_sec=duration,
            model="align",
            success=True,
        )

    # ── 内部 ──

    def _ensure_audio(self, path: Path) -> str:
        """如果是视频文件，提取音频为临时 wav。"""
        video_exts = {".mp4", ".mov", ".avi", ".mkv", ".webm", ".flv"}
        if path.suffix.lower() in video_exts:
            tmp = tempfile.NamedTemporaryFile(suffix=".wav", delete=False)
            tmp.close()
            try:
                result = subprocess.run(
                    ["ffmpeg", "-y", "-i", str(path), "-vn", "-acodec", "pcm_s16le",
                     "-ar", "16000", "-ac", "1", tmp.name],
                    capture_output=True, text=True, timeout=300,
                )
                if result.returncode != 0:
                    stderr = (result.stderr or "").strip()
                    logger.warning(
                        "FFmpeg 音频提取失败: %s",
                        stderr or f"exit code {result.returncode}",
                    )
                return tmp.name
            except Exception as e:
                logger.warning("FFmpeg 音频提取失败: %s", e)
                return str(path)
        return str(path)

    def _transcribe_whisper(
        self, audio_path: str, language: str, model_size: str, word_timestamps: bool
    ) -> STTResult:
        """转发到插件实现（B7-T7.4：实现与模型缓存在 `plugins/stt_providers/backends.py`）。"""
        from plugins.stt_providers.backends import transcribe_whisper

        return transcribe_whisper(audio_path, language, model_size, word_timestamps)

    def _transcribe_faster_whisper(
        self, audio_path: str, language: str, model_size: str, word_timestamps: bool
    ) -> STTResult:
        """转发到插件实现（同上）。"""
        from plugins.stt_providers.backends import transcribe_faster_whisper

        return transcribe_faster_whisper(audio_path, language, model_size, word_timestamps)

    @staticmethod
    def _get_duration(path: str) -> float:
        """用 FFmpeg 获取音频时长。"""
        try:
            result = subprocess.run(
                ["ffprobe", "-v", "error", "-show_entries", "format=duration",
                 "-of", "json", path],
                capture_output=True, text=True, timeout=30,
            )
            data = json.loads(result.stdout)
            return float(data.get("format", {}).get("duration", 0))
        except Exception as e:
            logger.debug("获取音频时长失败: %s", e)
            return 0

    @staticmethod
    def _split_sentences(text: str) -> list[str]:
        """按标点分句。"""
        sentences = re.split(r'[。！？.!?\n]', text)
        return [s.strip() for s in sentences if s.strip()]

    async def align_and_proofread_segments(
        self,
        segments: list[dict[str, Any]],
        *,
        reference_script: str = "",
        max_scene_drift_sec: float = 0.15,
        task_id: str = "",
    ) -> dict[str, Any]:
        """M3-BE-2 薄路由：经语义能力 `subtitle_proofread` / `subtitle_align` 调插件执行原稿纠错与声学强对轴。

        严守插件化边界：不在 Engine 写死算法；缺插件时返回 `capability_missing` 并记入 `degradation_ledger`。
        """
        from clipwright.tool import capabilities as _caps
        from clipwright.tool.registry import ToolRegistry

        current = [dict(s) for s in (segments or []) if isinstance(s, dict)]
        corrections: list[dict[str, Any]] = []
        degradations: list[str] = []

        if reference_script.strip():
            pr_tool = _caps.resolve("subtitle_proofread")
            if pr_tool is not None:
                pr_name = pr_tool if isinstance(pr_tool, str) else str(getattr(pr_tool, "name", "") or "subtitle_proofread")
                res = await ToolRegistry.execute(
                    pr_name, segments=current, reference_script=reference_script,
                )
                if str(getattr(res, "status", "")).lower().endswith("success") and isinstance(res.output, dict):
                    current = list(res.output.get("segments") or current)
                    corrections = list(res.output.get("corrections") or [])
            else:
                degradations.append("subtitle_proofread_missing")

        al_tool = _caps.resolve("subtitle_align")
        if al_tool is not None:
            al_name = al_tool if isinstance(al_tool, str) else str(getattr(al_tool, "name", "") or "subtitle_align")
            res_a = await ToolRegistry.execute(
                al_name, segments=current, max_scene_drift_sec=max_scene_drift_sec,
            )
            if str(getattr(res_a, "status", "")).lower().endswith("success") and isinstance(res_a.output, dict):
                out = dict(res_a.output)
                out["corrections"] = corrections
                out["degradations"] = degradations
                return out
        else:
            degradations.append("subtitle_align_missing")
            if task_id:
                try:
                    from clipwright.services import degradation_ledger

                    degradation_ledger.record(
                        task_id,
                        kind="subtitle_align_missing",
                        detail="未安装或未启用 subtitle_align 插件，保留原始 ASR 分段时间戳",
                        scope="subtitle",
                        impact="字幕声学强对轴已跳过",
                    )
                except Exception:
                    pass

        return {
            "segments": current,
            "corrections": corrections,
            "used_word_timestamps": False,
            "monotonic_ok": True,
            "drift_within_limit": True,
            "degradations": degradations,
            "capability_missing": True,
        }

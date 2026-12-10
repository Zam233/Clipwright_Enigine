"""Whisper STT 插件 — 将内置 STTService 包装为可发现的 Tool 和 Skill。

支持的引擎（按优先级）：
  1. faster-whisper（需 pip install faster-whisper）
  2. openai-whisper（需 pip install openai-whisper）

模型大小通过 config.yaml 的 model_size 字段配置（tiny/base/small/medium/large）。
"""

from __future__ import annotations

from typing import Any, Optional

from clipwright.plugins import CapabilityPlugin
from clipwright.plugins.contribution import Contribution, ContributionKind
from clipwright.tool.base import BaseTool
from clipwright.skill.base import BaseSkill
from clipwright.schema.skill import SkillExecResult
from clipwright.schema.plugin import PluginManifest, PluginKind
from clipwright.config import logger


class WhisperTranscribeTool(BaseTool):
    """语音转文字 Tool — 调用 STTService 完成转录。"""

    name = "whisper_transcribe_local"  # 批7：不再覆盖内置同名工具
    capability = "subtitle_transcribe"
    #: 权限档位自声明（本地推理，不联网但吃算力）——引擎 TIER_MAP 已清空
    permission_tier = "costly"
    supported_agents: tuple[str, ...] = ("master", "audio", "edit", "scene")

    def is_available(self) -> bool:
        """本地 whisper 引擎可用性（旧实现恒 True → 未装引擎时暴露必败工具）。"""
        try:
            import faster_whisper  # noqa: F401
            return True
        except Exception:
            pass
        import shutil
        return shutil.which("whisper") is not None
    agent_callable = True
    description = "将音频文件转录为文字，返回带时间戳的分段文本"
    parameters_schema = {
        "type": "object",
        "properties": {
            "audio_path": {"type": "string", "description": "音频文件路径"},
            "language": {"type": "string", "description": "语言代码（如 zh/en），留空自动检测"},
            "model_size": {"type": "string", "description": "模型大小 tiny/base/small/medium/large"},
        },
        "required": ["audio_path"],
    }

    def __init__(self, default_model: str = "base") -> None:
        self._default_model = default_model

    async def execute(self, **kwargs: Any) -> dict[str, Any]:
        from clipwright.services.stt import STTService
        audio_path = kwargs.get("audio_path", "")
        if not audio_path:
            return {"success": False, "error": "缺少 audio_path 参数"}
        language = kwargs.get("language", "")
        model_size = kwargs.get("model_size", self._default_model)
        try:
            svc = STTService()
            result = await svc.transcribe(audio_path, language=language, model_size=model_size)
            if result.success:
                return {
                    "success": True,
                    "text": result.text,
                    "segments": [
                        {"start": s.start, "end": s.end, "text": s.text}
                        for s in result.segments
                    ],
                    "language": result.language,
                }
            return {"success": False, "error": result.error or "转录失败"}
        except Exception as e:
            return {"success": False, "error": str(e)}


class TranscribeAndAlignSkill(BaseSkill):
    """转录并对齐到时间轴 Skill。"""

    name = "transcribe_and_align"
    description = "转录音频并生成可直接添加到时间轴的字幕 clip 列表"
    required_tools: list[str] = []

    async def execute(self, **kwargs) -> SkillExecResult:
        tool = WhisperTranscribeTool()
        result = await tool.execute(**kwargs)
        if not result.get("success"):
            return SkillExecResult(status="failed", skill_name=self.name, error=result.get("error"))
        clips = []
        for seg in result.get("segments", []):
            clips.append({
                "kind": "caption",
                "start_sec": seg["start"],
                "duration_sec": max(0.5, seg["end"] - seg["start"]),
                "text": seg["text"],
                "font_size": 28,
                "font_color": "#FFFFFF",
            })
        return SkillExecResult(status="success", skill_name=self.name, output={"clips": clips, "text": result.get("text", "")})


class WhisperSTTPlugin(CapabilityPlugin):
    manifest = PluginManifest(
        id="whisper_stt", name="Whisper STT", version="1.0.0",
        kind=PluginKind.CAPABILITY,
        description="Speech-to-text via Whisper, registered as Tool and Skill",
        author="Clipwright Team",
    )

    def contributions(self) -> list[Any]:
        """新契约（P1 迁移；B7-T7.4 收窄）：只保留「转录对齐」技能。

        `whisper_transcribe_local` 工具已按审计结论撤下：它的能力面与
        `plugins/stt_providers` 的后端贡献重复，同一个转录引擎开两个入口只会让
        "禁用谁"变得含糊。类保留在模块内供技能复用。
        """
        return [
            Contribution(ContributionKind.SKILL, "transcribe_and_align",
                         TranscribeAndAlignSkill()),
        ]

    def shutdown(self) -> None:
        pass


__all__ = ["WhisperSTTPlugin"]

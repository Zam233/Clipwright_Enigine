"""原子能力层（Atomic Capabilities）。

封装 FFmpeg、OpenCV、CLIP、Whisper 等底层工具的调用。
所有 API 入参为纯数值或纯路径，不接受风格描述字符串。

入口：register_builtin_tools() 注册所有内置工具到 ToolRegistry。
"""

from clipwright.tool.animation import TrackingTextTool, TypewriterAnimationTool
from clipwright.tool.animation_list import ListAnimationsTool
from clipwright.tool.animation_batch import GenerateMGBatchTool
from clipwright.tool.animation_validate import ValidateAnimationClipTool
from clipwright.tool.animation_preview import PreviewAnimationClipTool
from clipwright.tool.describe_llm_mg import DescribeLLMMGTool
from clipwright.tool.audio import (
    AudioExtractTool,
    AudioMixTool,
    AudioNormalizeTool,
    AudioReplaceTool,
    BPMDetectTool,
)
from clipwright.tool.base import BaseTool
from clipwright.tool.chroma_key import ChromaKeyTool
from clipwright.tool.clip_framing_tool import SetClipFramingTool
from clipwright.tool.color import ColorCorrectTool, ColorMatchTool, LutApplyTool
from clipwright.tool.content_query import ContentQueryTool
from clipwright.tool.event_spot import EventSpotTool
from clipwright.tool.effects import (
    BackgroundRemoveTool,
    EffectVignetteTool,
    FaceDetectTool,
    TextDiagramTool,
    TransitionApplyTool,
    VideoBlurTool,
    VideoSpeedTool,
    WatermarkTool,
)
# 合并说明：FrameValidatorTool 取远程 tool/frame_validator.py（真实黑/白/过曝
# 检测 + 专项测试）；质量类工具（静音/黑帧/字幕溢出）与 MaterialFilterTool 取
# 本地 tool/quality.py、tool/material.py 真实实现，替代远程 stubs 占位版。
from clipwright.tool.frame_context_tool import FrameContextSampleTool
from clipwright.tool.frame_validator import FrameValidatorTool
from clipwright.tool.timeline_grid import VideoTimelineGridTool
from clipwright.tool.material_query import (
    CandidateQueryTool, CandidateRerankTool, MaterialDedupeTool,
)
from clipwright.tool.material import MaterialFilterTool
from clipwright.tool.quality_report import QualityReportTool
from clipwright.tool.quality import (
    AudioSilenceDetectTool,
    BlackFrameDetectTool,
    SubtitleOverflowCheckTool,
)
from clipwright.tool.registry import ToolRegistry
from clipwright.tool.project_memory import ProjectMemoryTool
from clipwright.tool.speed import SpeedRampTool
from clipwright.tool.stabilize import VideoStabilizeTool
from clipwright.tool.stubs import ReadImageTool
from clipwright.tool.timeline_view import TimelineViewTool
from clipwright.tool.timeline_probe import TimelineProbeTool
from clipwright.tool.scene_analysis import SceneBudgetCheckTool, ScriptSceneDiffTool
from clipwright.tool.audio_inspect import AudioTimelineProbeTool, MixReportTool
from clipwright.tool.transcribe import WhisperTranscribeTool
from clipwright.tool.speech_activity import SpeechActivityTool
from clipwright.tool.voice import TextToSpeechTool, VoiceCloneTool
from clipwright.tool.web_search_tool import WebFetchTool, WebSearchTool
from clipwright.tool.fs_tools import ListDirTool, ReadFileTool, WriteFileTool
from clipwright.tool.artifacts import (
    ArtifactSearchTool,
    ArtifactSummaryTool,
    ListArtifactsTool,
    ReadArtifactTool,
)
from clipwright.tool.reports import EditFileTool, ListReportsTool, ReadReportTool
from clipwright.tool.type_spec_tool import GetTypeSpecTool
from clipwright.tool.creative_skill_tools import ListCreativeSkillsTool, ReadCreativeSkillTool
from clipwright.tool.subtitle import SubtitleBurnTool
from clipwright.tool.text_video import GenerateTextVideoTool
from clipwright.tool.text_style_apply import ApplyTextStyleTool
from clipwright.tool.video_batch import VideoTrimBatchTool
from clipwright.tool.edl_apply import ApplyEdlTool
from clipwright.tool.video import (
    MediaProbeTool,
    VideoConcatTool,
    VideoCropTool,
    VideoDownloadTool,
    VideoOverlayTool,
    VideoThumbnailTool,
    VideoTrimTool,
)
from clipwright.tool.subtitle_agent_tools import (
    ChapterManageTool,
    SubtitleBatchEditTool,
    SubtitleConfigUpdateTool,
    SubtitlePipelineActionTool,
)
from clipwright.tool.timeline_insert_image import (
    TimelineInsertImageTool,
    TimelineInsertImagesTool,
)
from clipwright.tool.workspace_search import (
    GlobWorkspaceTool,
    GrepWorkspaceTool,
    ReadFileRangeTool,
    WorkspaceTreeTool,
)
from clipwright.tool.image import ImageToClipTool
from clipwright.tool.vision import SceneDetectTool, SemanticMatchTool
from clipwright.tool.vision_batch import ReadImageBatchTool
from clipwright.tool.asset_recognition import (
    ReadAssetRecognitionTool,
    RecognizeAssetTool,
    SetAudioStrategyTool,
)


def register_builtin_tools() -> None:
    """注册所有内置工具到全局 ToolRegistry（幂等）。

    审计 P1：旧实现由调用方按「注册表为空」决定是否调用——插件工具先注册时，
    内置工具永远不会补注册，漏声明档位的插件工具被降级后整张工具面为空。
    现在以两个稳定内置工具名做哨兵，重复调用直接返回。
    """
    if ToolRegistry.get("read_file") is not None and ToolRegistry.get("video_trim") is not None:
        return
    tools: list[BaseTool] = [
        # ── 视频 ──
        VideoTrimTool(),
        VideoTrimBatchTool(),
        ApplyEdlTool(),
        ImageToClipTool(),
        TimelineInsertImageTool(),
        TimelineInsertImagesTool(),
        GlobWorkspaceTool(),
        WorkspaceTreeTool(),
        ReadFileRangeTool(),
        GrepWorkspaceTool(),
        VideoConcatTool(),
        VideoOverlayTool(),
        VideoDownloadTool(),
        VideoCropTool(),
        VideoThumbnailTool(),
        VideoSpeedTool(),
        VideoBlurTool(),
        MediaProbeTool(),
        # ── 音频 ──
        AudioExtractTool(),
        AudioNormalizeTool(),
        AudioMixTool(),
        AudioReplaceTool(),
        BPMDetectTool(),
        # ── 视觉 ──
        FrameContextSampleTool(),
        VideoTimelineGridTool(),
        SceneDetectTool(),
        SemanticMatchTool(),
        ReadImageTool(),
        ReadImageBatchTool(),
        FaceDetectTool(),
        BackgroundRemoveTool(),
        # ── 特效 ──
        EffectVignetteTool(),
        WatermarkTool(),
        ChromaKeyTool(),
        VideoStabilizeTool(),
        # ── 文字 ──
        GenerateTextVideoTool(),
        ApplyTextStyleTool(),
        SubtitleBurnTool(),
        TypewriterAnimationTool(),
        TrackingTextTool(),
        TextDiagramTool(),
        # ── 素材 ──
        MaterialFilterTool(),
        CandidateQueryTool(),
        CandidateRerankTool(),
        MaterialDedupeTool(),
        FrameValidatorTool(),
        # ── 质量 ──
        BlackFrameDetectTool(),
        AudioSilenceDetectTool(),
        SubtitleOverflowCheckTool(),
        QualityReportTool(),
        # ── 其他 ──
        SpeedRampTool(),
        ColorCorrectTool(),
        ColorMatchTool(),
        LutApplyTool(),
        TransitionApplyTool(),
        WhisperTranscribeTool(),
        SpeechActivityTool(),
        TimelineViewTool(),
        TimelineProbeTool(),
        SceneBudgetCheckTool(),
        ScriptSceneDiffTool(),
        AudioTimelineProbeTool(),
        MixReportTool(),
        ProjectMemoryTool(),
        EventSpotTool(),
        ContentQueryTool(),
        TextToSpeechTool(),
        VoiceCloneTool(),
        ListAnimationsTool(),
        GenerateMGBatchTool(),
        ValidateAnimationClipTool(),
        PreviewAnimationClipTool(),
        DescribeLLMMGTool(),
        WebSearchTool(),
        WebFetchTool(),
        # ── 文件读写（主 Agent / 子代理的基础能力）──
        ReadFileTool(),
        ListDirTool(),
        WriteFileTool(),
        # —— 工作区文档协议（PRD §17.5）：列报告 / 读报告 / 改文档 ——
        ListReportsTool(),
        ReadReportTool(),
        EditFileTool(),
        # —— 产物读取（PRD §17.5）：list_artifacts / read_artifact ——
        ListArtifactsTool(),
        ArtifactSearchTool(),
        ArtifactSummaryTool(),
        ReadArtifactTool(),
        # —— 类型规范查询（只读；主 agent 判断"能不能豁免"用）——
        GetTypeSpecTool(),
        # —— 声明式 CreativeSkill 只读渐进式披露工具（2026-12-21 六元重构）——
        ListCreativeSkillsTool(),
        ReadCreativeSkillTool(),
        # —— 字幕与章节全能编辑工具（主 Agent / 剪辑 / 音频）——
        SubtitleConfigUpdateTool(),
        SubtitleBatchEditTool(),
        SubtitlePipelineActionTool(),
        ChapterManageTool(),
        # —— 主 Agent 多模态识别与配音策略裁决工具（2026-12-16 真 Harness 重构）——
        RecognizeAssetTool(),
        ReadAssetRecognitionTool(),
        SetAudioStrategyTool(),
        # —— 口播自主构图运镜（M4 B4.6）——
        SetClipFramingTool(),
    ]
    for tool in tools:
        ToolRegistry.register(tool)


__all__ = [
    "BaseTool",
    "ToolRegistry",
    "register_builtin_tools",
    # Video
    "VideoTrimTool",
    "VideoConcatTool",
    "VideoOverlayTool",
    "VideoDownloadTool",
    "VideoCropTool",
    "VideoThumbnailTool",
    "VideoSpeedTool",
    "VideoBlurTool",
    "MediaProbeTool",
    # Audio
    "AudioExtractTool",
    "AudioNormalizeTool",
    "AudioMixTool",
    "AudioReplaceTool",
    "BPMDetectTool",
    # Vision
    "FrameContextSampleTool",
    "VideoTimelineGridTool",
    "SceneDetectTool",
    "SemanticMatchTool",
    "ReadImageTool",
    "ReadImageBatchTool",
    "FaceDetectTool",
    "BackgroundRemoveTool",
    # Effects
    "EffectVignetteTool",
    "WatermarkTool",
    "ChromaKeyTool",
    "VideoStabilizeTool",
    # Text
    "GenerateTextVideoTool",
    "SubtitleBurnTool",
    "TypewriterAnimationTool",
    "TrackingTextTool",
    "TextDiagramTool",
    # Material
    "MaterialFilterTool",
    "FrameValidatorTool",
    # Quality
    "BlackFrameDetectTool",
    "AudioSilenceDetectTool",
    "SubtitleOverflowCheckTool",
    # Misc
    "SpeedRampTool",
    "ColorCorrectTool",
    "LutApplyTool",
    "TransitionApplyTool",
    "WhisperTranscribeTool",
    "SpeechActivityTool",
    "TimelineViewTool",
    "SetClipFramingTool",
    "ProjectMemoryTool",
    "EventSpotTool",
    "ContentQueryTool",
    "TextToSpeechTool",
    "VoiceCloneTool",
    "ListAnimationsTool",
    "DescribeLLMMGTool",
    "WebSearchTool",
    "WebFetchTool",
    "ReadFileTool",
    "ListDirTool",
    "WriteFileTool",
    "ListReportsTool",
    "ReadReportTool",
    "EditFileTool",
    "ListArtifactsTool",
    "ReadArtifactTool",
]

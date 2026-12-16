"""Harness 化创作入口数据契约（#13）。

- 素材识别产物：``AssetRecognition``（probe/vision/audio/video/music + 来源）
- 口播剪辑决策：``SpeechEditPlan``（概念 EDL；与既有标准 EDL 文本格式 ``api/edl.py`` 区分）
- 纯校验/映射函数：``validate_speech_edit_plan`` / ``target_time_for_source_time`` /
  ``remap_words_to_target``（供引擎服务、插件能力与 API 共用；前后端同一契约）

本模块只包含 Pydantic 模型与纯函数，不做任何 I/O。
"""

from __future__ import annotations

import copy
import time
import uuid
from enum import Enum
from typing import Any, Optional

from pydantic import BaseModel, Field, field_validator

# 源时间比较容差（秒）：避免浮点累计误差导致合法相邻片段被判重叠
_EPS = 1e-6


class SpeechEditAction(str, Enum):
    KEEP = "keep"
    CUT = "cut"


class SpeechEditPlanStatus(str, Enum):
    DRAFT = "draft"
    CONFIRMED = "confirmed"
    APPLIED = "applied"
    SUPERSEDED = "superseded"


class SpeechEditSource(str, Enum):
    """剪辑决策来源：模型判断或插件内明确标注的启发式降级回退。"""
    MODEL = "model"
    HEURISTIC_FALLBACK = "heuristic_fallback"


class ReasonCode(str, Enum):
    KEEP = "keep"
    SILENCE = "silence"
    PAUSE = "pause"
    SLIP = "slip"
    RETAKE = "retake"
    FILLER = "filler"
    REPEAT = "repeat"
    OFF_TOPIC = "off_topic"
    OTHER = "other"


class RecognitionStatus(str, Enum):
    UNRECOGNIZED = "unrecognized"
    PENDING = "pending"
    RUNNING = "running"
    READY = "ready"
    FAILED = "failed"
    PARTIAL = "partial"


class TtsPreferenceMode(str, Enum):
    """创作台用户配音偏好：发送后交由主 Agent 结合识别结果自主裁决。"""
    AUTO = "auto"                  # 默认：主 Agent 识别含口播原声则免配音，否则用所选音色
    FORCE_TTS = "force_tts"        # 用户显式要求使用 AI 配音覆盖原声
    UPLOADED_DUB = "uploaded_dub"  # 用户上传了独立配音音频文件


class TtsPreference(BaseModel):
    mode: str = TtsPreferenceMode.AUTO.value
    voice_id: Optional[str] = None
    auto_dub: bool = True
    audio_path: str = ""


class AudioStrategyMode(str, Enum):
    """主 Agent 基于真实识别结果与用户偏好落账的最终配音策略。"""
    USE_ORIGINAL_SPEECH = "use_original_speech"
    GENERATE_TTS = "generate_tts"
    USE_UPLOADED_DUB = "use_uploaded_dub"
    BGM_OR_SILENT_ONLY = "bgm_or_silent_only"


class AudioStrategyDecision(BaseModel):
    mode: str = AudioStrategyMode.GENERATE_TTS.value
    skip_tts: bool = False
    voice_id: Optional[str] = None
    audio_path: str = ""
    speech_asset_ids: list[str] = Field(default_factory=list)
    reason: str = ""
    decided_by: str = "master_agent"
    updated_at: str = ""


# ── 识别产物 ────────────────────────────────────────────────────────────────


class WordTiming(BaseModel):
    word: str = ""
    start_sec: float = 0.0
    end_sec: float = 0.0


class TranscriptSegment(BaseModel):
    start_sec: float = 0.0
    end_sec: float = 0.0
    text: str = ""
    words: list[WordTiming] = Field(default_factory=list)


class SilenceSpan(BaseModel):
    start_sec: float = 0.0
    end_sec: float = 0.0
    where: str = ""


class MediaProbe(BaseModel):
    duration_sec: float = 0.0
    width: int = 0
    height: int = 0
    fps: float = 0.0
    has_video: bool = False
    has_audio: bool = False
    video_codec: str = ""
    audio_codec: str = ""
    sample_rate: int = 0
    channels: int = 0
    bit_rate: int = 0


class VisionSummary(BaseModel):
    status: str = "pending"
    summary: str = ""
    tags: list[str] = Field(default_factory=list)
    ocr_text: str = ""
    provider: str = ""


class AudioRecognition(BaseModel):
    has_speech: Optional[bool] = None
    language: str = ""
    transcript: str = ""
    segments: list[TranscriptSegment] = Field(default_factory=list)
    silences: list[SilenceSpan] = Field(default_factory=list)
    duration_sec: float = 0.0


class VideoRecognition(BaseModel):
    scene_cuts_sec: list[float] = Field(default_factory=list)
    keyframe_paths: list[str] = Field(default_factory=list)


class MusicRecognition(BaseModel):
    bpm: Optional[float] = None
    mood: str = ""
    climax_spans: list[dict[str, Any]] = Field(default_factory=list)


class AssetRecognition(BaseModel):
    asset_id: str = ""
    project_id: str = ""
    rel_path: str = ""
    media_kind: str = ""
    role: str = "unknown"
    status: str = RecognitionStatus.PENDING.value
    error: str = ""
    probe: Optional[MediaProbe] = None
    vision: Optional[VisionSummary] = None
    audio: Optional[AudioRecognition] = None
    video: Optional[VideoRecognition] = None
    music: Optional[MusicRecognition] = None
    sources: dict[str, str] = Field(default_factory=dict)
    recognition_version: int = 1
    created_at: str = ""
    updated_at: str = ""


# ── 口播剪辑决策（概念 EDL）──────────────────────────────────────────────────


class SpeechEditItem(BaseModel):
    id: str = ""
    action: str = SpeechEditAction.KEEP.value
    src_start_sec: float = 0.0
    src_end_sec: float = 0.0
    order: int = 0
    reason_code: str = ReasonCode.KEEP.value
    reason: str = ""
    text: str = ""
    source: str = SpeechEditSource.MODEL.value

    @field_validator("action", mode="before")
    @classmethod
    def _coerce_action(cls, value: Any) -> str:
        raw = str(value or "").strip().lower()
        return raw if raw in (SpeechEditAction.KEEP.value, SpeechEditAction.CUT.value) else raw


class SpeechEditOverlay(BaseModel):
    type: str = ""
    after_item_id: str = ""
    asset_id: str = ""
    duration_sec: float = 0.0
    metadata: dict[str, Any] = Field(default_factory=dict)


class SpeechEditPlan(BaseModel):
    plan_id: str = ""
    version: int = 1
    source_asset_id: str = ""
    source_path: str = ""
    source_duration_sec: float = 0.0
    fps: float = 30.0
    items: list[SpeechEditItem] = Field(default_factory=list)
    overlays: list[SpeechEditOverlay] = Field(default_factory=list)
    estimated_duration_sec: float = 0.0
    status: str = SpeechEditPlanStatus.DRAFT.value
    decided_by: dict[str, Any] = Field(default_factory=dict)
    provenance: dict[str, Any] = Field(default_factory=dict)
    created_at: str = ""
    updated_at: str = ""


def new_speech_edit_plan_id() -> str:
    return f"sep_{uuid.uuid4().hex[:12]}"


def now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S%z")


def _ordered_keeps(plan: SpeechEditPlan) -> list[SpeechEditItem]:
    keeps = [i for i in plan.items if i.action == SpeechEditAction.KEEP.value]
    keeps.sort(key=lambda i: (int(i.order), i.src_start_sec, i.src_end_sec))
    return keeps


def compute_estimated_duration(plan: SpeechEditPlan) -> float:
    """预计成片时长 = 所有保留片段时长（按 order 顺序）+ 叠加时长。"""
    total = 0.0
    for item in _ordered_keeps(plan):
        total += max(0.0, float(item.src_end_sec) - float(item.src_start_sec))
    for ov in plan.overlays:
        if ov.duration_sec > 0:
            total += float(ov.duration_sec)
    return round(total, 3)


def normalise_speech_edit_plan(plan: SpeechEditPlan) -> SpeechEditPlan:
    """补全缺省顺序/预计时长等可纠正字段（返回新对象，不修改入参）。"""
    out = copy.deepcopy(plan)
    if not out.plan_id:
        out.plan_id = new_speech_edit_plan_id()
    keeps = [i for i in out.items if i.action == SpeechEditAction.KEEP.value]
    keeps.sort(key=lambda i: i.src_start_sec)
    if all(int(i.order) == 0 for i in keeps) and len(keeps) > 1:
        for idx, item in enumerate(keeps):
            item.order = idx
    else:
        used: set[int] = set()
        nxt = 0
        for item in sorted(keeps, key=lambda i: (int(i.order), i.src_start_sec)):
            order = int(item.order)
            if order in used:
                while nxt in used:
                    nxt += 1
                order = nxt
            used.add(order)
            item.order = order
    out.estimated_duration_sec = compute_estimated_duration(out)
    if not out.created_at:
        out.created_at = now_iso()
    out.updated_at = now_iso()
    return out


def validate_speech_edit_plan(
    plan: SpeechEditPlan,
    *,
    source_duration_sec: Optional[float] = None,
) -> list[str]:
    """校验口播剪辑决策；返回错误列表（空列表 = 通过）。

    规则（见 PRD §5.2）：
    1. 源范围在 [0, source_duration_sec] 内且 start < end；
    2. keep 项按源时间单调不重叠（允许删除段造成空隙）；cut 不得与 keep 重叠；
    3. 至少一个有效 keep（或 overlay）；item id 唯一、action/reason_code 合法；
    4. source ∈ {model, heuristic_fallback}；reason_code 非空。
    """
    errors: list[str] = []
    src_dur = float(source_duration_sec if source_duration_sec is not None else plan.source_duration_sec or 0.0)
    if not (src_dur > 0):
        errors.append("source_duration_sec 必须为正数")

    seen_ids: set[str] = set()
    keeps: list[SpeechEditItem] = []
    cuts: list[SpeechEditItem] = []
    for item in plan.items:
        iid = str(item.id or "").strip()
        if not iid:
            errors.append("存在空的 item id")
        elif iid in seen_ids:
            errors.append(f"重复的 item id: {iid}")
        else:
            seen_ids.add(iid)
        action = str(item.action or "").strip().lower()
        if action not in (SpeechEditAction.KEEP.value, SpeechEditAction.CUT.value):
            errors.append(f"item {iid or '?'}: 非法 action={item.action!r}")
            continue
        try:
            start = float(item.src_start_sec)
            end = float(item.src_end_sec)
        except (TypeError, ValueError):
            errors.append(f"item {iid or '?'}: src_start_sec/src_end_sec 不是数字")
            continue
        if start < -_EPS:
            errors.append(f"item {iid or '?'}: src_start_sec 不能为负")
        if end <= start + _EPS:
            errors.append(f"item {iid or '?'}: src_end_sec 必须大于 src_start_sec")
        if src_dur > 0 and end > src_dur + 1e-3:
            errors.append(f"item {iid or '?'}: src_end_sec={end} 超出源时长 {src_dur}")
        if str(item.source or "").strip() not in (
            SpeechEditSource.MODEL.value, SpeechEditSource.HEURISTIC_FALLBACK.value
        ):
            errors.append(f"item {iid or '?'}: source 必须为 model 或 heuristic_fallback")
        if not str(item.reason_code or "").strip():
            errors.append(f"item {iid or '?'}: reason_code 不能为空")
        if action == SpeechEditAction.KEEP.value:
            keeps.append(item)
        else:
            cuts.append(item)

    keeps_sorted = sorted(keeps, key=lambda i: (i.src_start_sec, i.src_end_sec))
    for prev, cur in zip(keeps_sorted, keeps_sorted[1:]):
        if cur.src_start_sec < prev.src_end_sec - _EPS:
            errors.append(
                f"keep 片段重叠: {prev.id} [{prev.src_start_sec},{prev.src_end_sec}] 与 "
                f"{cur.id} [{cur.src_start_sec},{cur.src_end_sec}]"
            )
    for cut in cuts:
        for keep in keeps_sorted:
            overlap = min(cut.src_end_sec, keep.src_end_sec) - max(cut.src_start_sec, keep.src_start_sec)
            if overlap > _EPS:
                errors.append(
                    f"cut 片段 {cut.id} 与 keep 片段 {keep.id} 重叠（{overlap:.3f}s）"
                )
    if not keeps_sorted and not plan.overlays:
        errors.append("至少需要保留一个片段（或至少一个叠加）")

    keep_ids = {str(i.id) for i in keeps_sorted}
    for ov in plan.overlays:
        if not str(ov.type or "").strip():
            errors.append("overlay 缺少 type")
        if ov.duration_sec < 0:
            errors.append(f"overlay {ov.type}: duration_sec 不能为负")
        if ov.after_item_id and ov.after_item_id not in keep_ids:
            errors.append(f"overlay {ov.type}: after_item_id={ov.after_item_id} 不是已保留片段")
    return errors


def ordered_keep_items(plan: SpeechEditPlan) -> list[SpeechEditItem]:
    return _ordered_keeps(plan)


def _overlay_duration_after(plan: SpeechEditPlan, item_id: str) -> float:
    return sum(
        max(0.0, float(ov.duration_sec or 0.0))
        for ov in plan.overlays
        if str(ov.after_item_id or "") == str(item_id or "") and float(ov.duration_sec or 0.0) > 0
    )


def target_time_for_source_time(
    plan: SpeechEditPlan,
    source_time_sec: float,
) -> Optional[float]:
    """源内时间 → 目标时间线时间；落在删除段/范围外返回 None。

    目标顺序以 ``keep`` 项的 ``order`` 为准（缺省按源时间）；
    挂在某个 keep 之后的 overlays（after_item_id）会占用对应时长，后续保留段顺延。
    """
    t = float(source_time_sec)
    offset = 0.0
    for item in _ordered_keeps(plan):
        start = float(item.src_start_sec)
        end = float(item.src_end_sec)
        dur = max(0.0, end - start)
        if start - _EPS <= t <= end + _EPS:
            local = max(0.0, min(t, end) - start)
            return round(offset + local, 6)
        offset += dur + _overlay_duration_after(plan, str(item.id))
    return None


def remap_words_to_target(
    plan: SpeechEditPlan,
    words: list[Any],
) -> list[dict[str, Any]]:
    """把词级时间戳映射到目标时间线（只保留与保留片段重叠的词，并按片段切分）。"""
    out: list[dict[str, Any]] = []
    keep_items = _ordered_keeps(plan)
    for raw in words or []:
        if isinstance(raw, dict):
            word = str(raw.get("word") or raw.get("text") or "")
            try:
                ws = float(raw.get("start_sec", raw.get("start", 0)) or 0)
                we = float(raw.get("end_sec", raw.get("end", ws)) or ws)
            except (TypeError, ValueError):
                continue
        else:
            word = str(getattr(raw, "word", "") or getattr(raw, "text", ""))
            try:
                ws = float(getattr(raw, "start_sec", 0) or 0)
                we = float(getattr(raw, "end_sec", ws) or ws)
            except (TypeError, ValueError):
                continue
        if we < ws:
            ws, we = we, ws
        mid = (ws + we) / 2.0
        for item in keep_items:
            start = float(item.src_start_sec)
            end = float(item.src_end_sec)
            if mid < start - _EPS or mid >= end + _EPS:
                continue
            # 词落在保留段内：边界钳位后映射
            seg_ws = max(ws, start)
            seg_we = min(we, end)
            t_start = target_time_for_source_time(plan, seg_ws)
            t_end = target_time_for_source_time(plan, seg_we)
            if t_start is None or t_end is None:
                continue
            out.append({
                "word": word,
                "start_sec": round(t_start, 6),
                "end_sec": round(max(t_start, t_end), 6),
                "source_start_sec": round(seg_ws, 6),
                "source_end_sec": round(seg_we, 6),
                "speech_edit_item_id": str(item.id),
            })
            break
    out.sort(key=lambda w: (w["start_sec"], w["end_sec"]))
    return out

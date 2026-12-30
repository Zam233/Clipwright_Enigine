"""素材检索与全片剪辑共享数据契约与窗口解析器（M1-01）。

定义 Coding Plan §3.1 的核心结构，全部带 ``schema_version = 1`` 并与现有
``candidate_clips[].suggested_assets[]``、``Clip`` 及 ``ShotRecord`` 向后兼容：

- 内部时间采用整数 tick（120000 tick/s，左闭右开 ``[in_ticks, out_ticks)``）；
- ``window_id`` 由项目、资产、完整内容摘要、索引版本及起止点确定性生成；
- 权限策略 ``MaterialScopePolicy`` 严格区分「只用本项目」与「仅本地处理」，
  多处约束合并时一律取交集。
"""

from __future__ import annotations

import hashlib
import json
import re
from typing import Any, Iterable, Literal, Optional

from pydantic import BaseModel, Field, model_validator

from clipwright.schema.content import (
    INDEX_VERSION,
    ContentIndex,
    format_shot_ref,
    parse_shot_ref,
)
from clipwright.utils.timebase import (
    TICKS_PER_SECOND,
    seconds_to_ticks,
    ticks_to_seconds,
)

SCHEMA_VERSION = 1

NeedRole = Literal["proof", "demo", "reaction", "ambient", "illustration"]
EvidenceKind = Literal["visual", "transcript", "audio_event", "inferred", "filename"]
VerificationStatus = Literal["verified", "unverified", "unavailable", "rejected"]
AvailabilityStatus = Literal["pending", "analyzing", "partial", "ready", "failed", "removed"]
MediaMode = Literal["direct_source", "pretrimmed"]
GapReason = Literal[
    "analyzing",
    "no_match",
    "too_short",
    "opposite_content",
    "unverified",
    "source_unavailable",
    "rights_unconfirmed",
    "ambiguous_ref",
    "asset_changed",
    "asset_removed",
    "lock_conflict",
]
ProposalStatus = Literal["pending", "applied", "cancelled", "stale", "undone"]

# 支持 `asset:<sha>#s<idx>` 或带子区间 `asset:<sha>#s<idx>@<t0>-<t1>`
_WINDOW_REF_RE = re.compile(
    r"^asset:(?P<sha>[0-9a-fA-F]{8,64})#s(?P<idx>\d+)"
    r"(?:@(?P<t0>\d+(?:\.\d+)?)-(?P<t1>\d+(?:\.\d+)?))?$"
)


def make_window_id(
    *,
    project_id: str,
    asset_id: str,
    content_digest: str,
    index_version: int,
    in_ticks: int,
    out_ticks: int,
) -> str:
    """由完整身份与区间生成稳定的窗口 ID。"""
    raw = "|".join([
        str(project_id or "").strip(),
        str(asset_id or "").strip(),
        str(content_digest or "").strip().lower(),
        str(int(index_version)),
        str(int(in_ticks)),
        str(int(out_ticks)),
    ])
    digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]
    return f"win_{digest}"


def parse_window_ref(ref: str) -> tuple[str, int, float | None, float | None] | None:
    """解析镜头/子窗口引用 → ``(sha_prefix, shot_index, sub_t0, sub_t1)``。"""
    m = _WINDOW_REF_RE.match((ref or "").strip())
    if not m:
        return None
    t0 = float(m.group("t0")) if m.group("t0") is not None else None
    t1 = float(m.group("t1")) if m.group("t1") is not None else None
    return (m.group("sha").lower(), int(m.group("idx")), t0, t1)


class MaterialScopePolicy(BaseModel):
    """素材来源与处理边界策略（MAT-02）。

    - ``project_only=True`` 仅限当前项目素材（禁用公共库与外部图库）；
    - ``local_only=True`` 禁止任何外部搜索、云端识别、远端视觉或外发私有帧/转写；
    - ``allowed_source_ids=None`` 表示未显式收窄；``[]`` 表示空允许集（禁止所有源）。
    """

    schema_version: int = SCHEMA_VERSION
    project_id: str = ""
    project_only: bool = False
    local_only: bool = False
    allowed_project_ids: list[str] = Field(default_factory=list)
    allowed_source_ids: Optional[list[str]] = None

    @model_validator(mode="after")
    def _normalize(self) -> "MaterialScopePolicy":
        if self.project_id and self.project_only:
            if not self.allowed_project_ids:
                self.allowed_project_ids = [self.project_id]
            elif self.project_id not in self.allowed_project_ids:
                self.allowed_project_ids = [self.project_id]
        return self

    def effective_project_ids(self) -> list[str]:
        if self.allowed_project_ids:
            return list(dict.fromkeys(p for p in self.allowed_project_ids if p))
        return [self.project_id] if self.project_id else []

    @property
    def include_library(self) -> bool:
        return not self.project_only

    @property
    def allow_external_sources(self) -> bool:
        return (not self.project_only) and (not self.local_only)

    @property
    def allow_cloud_processing(self) -> bool:
        return not self.local_only

    def intersect(self, other: "MaterialScopePolicy") -> "MaterialScopePolicy":
        """两份策略取最严交集：任一方限制即生效。"""
        project_id = self.project_id or other.project_id
        project_only = self.project_only or other.project_only
        local_only = self.local_only or other.local_only

        a_pids = self.effective_project_ids()
        b_pids = other.effective_project_ids()
        if a_pids and b_pids:
            pids = [p for p in a_pids if p in set(b_pids)]
        else:
            pids = a_pids or b_pids

        if self.allowed_source_ids is None and other.allowed_source_ids is None:
            sources: list[str] | None = None
        elif self.allowed_source_ids is None:
            sources = list(other.allowed_source_ids or [])
        elif other.allowed_source_ids is None:
            sources = list(self.allowed_source_ids)
        else:
            other_set = set(other.allowed_source_ids)
            sources = [s for s in self.allowed_source_ids if s in other_set]

        return MaterialScopePolicy(
            project_id=project_id,
            project_only=project_only,
            local_only=local_only,
            allowed_project_ids=pids,
            allowed_source_ids=sources,
        )

    def digest(self) -> str:
        payload = {
            "project_id": self.project_id,
            "project_only": self.project_only,
            "local_only": self.local_only,
            "allowed_project_ids": sorted(self.effective_project_ids()),
            "allowed_source_ids": (
                sorted(self.allowed_source_ids)
                if self.allowed_source_ids is not None
                else None
            ),
        }
        raw = json.dumps(payload, ensure_ascii=False, sort_keys=True)
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


class MaterialNeed(BaseModel):
    """结构化素材需求（由 Structure / Material 共同消费）。"""

    schema_version: int = SCHEMA_VERSION
    need_id: str
    scene_ids: list[str] = Field(default_factory=list)
    scene_indices: list[int] = Field(default_factory=list)
    phrase_ids: list[str] = Field(default_factory=list)
    role: NeedRole = "demo"
    must_show: list[str] = Field(default_factory=list)
    exclusions: list[str] = Field(default_factory=list)
    min_duration_ticks: int = Field(default=TICKS_PER_SECOND, ge=0)
    required: bool = True
    hard_locked: bool = False
    explicit_refs: list[str] = Field(default_factory=list)
    scope: MaterialScopePolicy = Field(default_factory=MaterialScopePolicy)


class SourceWindow(BaseModel):
    """带完整身份校验的源素材时间窗口（左闭右开整数 tick）。"""

    schema_version: int = SCHEMA_VERSION
    window_id: str = ""
    project_id: str = ""
    asset_id: str = ""
    content_digest: str = ""
    index_version: int = INDEX_VERSION
    shot_ref: str = ""
    local_path: str = ""
    in_ticks: int = Field(default=0, ge=0)
    out_ticks: int = Field(default=0, ge=0)
    head_handle_ticks: int = Field(default=0, ge=0)
    tail_handle_ticks: int = Field(default=0, ge=0)
    source_duration_ticks: int = Field(default=0, ge=0)
    fps: float = Field(default=30.0, gt=0)
    is_vfr: bool = False

    @model_validator(mode="after")
    def _ensure_bounds_and_id(self) -> "SourceWindow":
        if self.out_ticks < self.in_ticks:
            raise ValueError(f"SourceWindow 越界: in_ticks={self.in_ticks} > out_ticks={self.out_ticks}")
        if self.source_duration_ticks > 0 and self.out_ticks > self.source_duration_ticks:
            raise ValueError(
                f"SourceWindow 超出源时长: out_ticks={self.out_ticks} > {self.source_duration_ticks}"
            )
        if not self.window_id:
            self.window_id = make_window_id(
                project_id=self.project_id,
                asset_id=self.asset_id,
                content_digest=self.content_digest,
                index_version=self.index_version,
                in_ticks=self.in_ticks,
                out_ticks=self.out_ticks,
            )
        return self

    @property
    def duration_ticks(self) -> int:
        return max(0, self.out_ticks - self.in_ticks)

    @property
    def in_sec(self) -> float:
        return ticks_to_seconds(self.in_ticks)

    @property
    def out_sec(self) -> float:
        return ticks_to_seconds(self.out_ticks)

    def required_source_ticks(self, timeline_duration_ticks: int, speed: float = 1.0) -> int:
        """变速下该成片时长实际消耗的源素材 tick 数。"""
        if speed <= 0:
            raise ValueError("speed 必须 > 0")
        return int(round(max(0, int(timeline_duration_ticks)) * float(speed)))

    def playback_offset_sec(
        self,
        media_mode: MediaMode,
        *,
        pretrim_origin_ticks: int = 0,
    ) -> float:
        """计算写入 ``Clip.source_offset_sec`` 的播放文件内偏移（禁止预裁重复偏移）。"""
        if media_mode == "direct_source":
            return round(ticks_to_seconds(self.in_ticks), 6)
        delta = max(0, self.in_ticks - max(0, int(pretrim_origin_ticks)))
        return round(ticks_to_seconds(delta), 6)


class CandidateEvidence(BaseModel):
    """单条可追溯证据（区分画面、语音、声音事件与模型推断）。"""

    kind: EvidenceKind
    t0_ticks: int = Field(default=0, ge=0)
    t1_ticks: int = Field(default=0, ge=0)
    confidence: Optional[float] = Field(default=None, ge=0.0, le=1.0)
    source: str = ""
    summary: str = ""


class CandidateWindow(BaseModel):
    """Material 产出的精确到窗口的候选记录。"""

    schema_version: int = SCHEMA_VERSION
    need_id: str = ""
    window_id: str = ""
    window: Optional[SourceWindow] = None
    asset_id: str = ""
    shot_ref: str = ""
    title: str = ""
    media_type: str = "video"
    local_path: str = ""
    url: str = ""
    placement: dict[str, Any] = Field(default_factory=dict)
    evidence: list[CandidateEvidence] = Field(default_factory=list)
    verification: VerificationStatus = "unverified"
    rights: dict[str, Any] = Field(default_factory=dict)
    availability: AvailabilityStatus = "ready"
    score_parts: dict[str, Optional[float]] = Field(default_factory=dict)
    final_score: float = 0.0
    rank: int = Field(default=1, ge=1)
    excluded_reason: str = ""


class MaterialGap(BaseModel):
    """结构化缺口记录（MAT-06）。"""

    schema_version: int = SCHEMA_VERSION
    need_id: str
    scene_ids: list[str] = Field(default_factory=list)
    target_range_ticks: tuple[int, int] = (0, 0)
    missing_action: str = ""
    min_duration_ticks: int = 0
    reason: GapReason = "no_match"
    tried_ids: list[str] = Field(default_factory=list)
    next_actions: list[str] = Field(default_factory=list)
    fingerprint: str = ""
    stage: Literal["material", "edit", "quality"] = "material"
    detail: str = ""


class ClipLocks(BaseModel):
    """片段级三类独立锁（REV-02）。"""

    lock_asset: bool = False
    lock_source_window: bool = False
    lock_timeline_slot: bool = False

    @property
    def any_locked(self) -> bool:
        return self.lock_asset or self.lock_source_window or self.lock_timeline_slot


class CutDecision(BaseModel):
    """Edit 产出的不可变单刀剪辑决定（预取、逐条裁剪与画中画共用）。"""

    schema_version: int = SCHEMA_VERSION
    decision_id: str
    predecessor_id: str = ""
    need_id: str = ""
    scene_ids: list[str] = Field(default_factory=list)
    origin_scene_indices: list[int] = Field(default_factory=list)
    phrase_ids: list[str] = Field(default_factory=list)
    planned_ref: str = ""
    actual_window_id: str = ""
    asset_id: str = ""
    source_path: str = ""
    source_in_ticks: int = Field(default=0, ge=0)
    source_out_ticks: int = Field(default=0, ge=0)
    timeline_in_ticks: int = Field(default=0, ge=0)
    timeline_out_ticks: int = Field(default=0, ge=0)
    speed: float = Field(default=1.0, gt=0)
    media_mode: MediaMode = "direct_source"
    pretrim_origin_ticks: int = Field(default=0, ge=0)
    trimmed_path: str = ""
    rank: int = Field(default=1, ge=1)
    override_reason: str = ""
    locks: ClipLocks = Field(default_factory=ClipLocks)
    hard_locked: bool = False
    is_pip: bool = False
    is_image: bool = False
    reason: str = ""
    alternatives: list[dict[str, Any]] = Field(default_factory=list)

    def playback_offset_sec(self) -> float:
        if self.media_mode == "direct_source":
            return round(ticks_to_seconds(self.source_in_ticks), 6)
        delta = max(0, self.source_in_ticks - max(0, int(self.pretrim_origin_ticks)))
        return round(ticks_to_seconds(delta), 6)


class SoundIntent(BaseModel):
    """Edit 向 Audio 提交的声画边界与原声意图（EDT-03 / EDT-04）。"""

    schema_version: int = SCHEMA_VERSION
    decision_id: str
    strategy: str = "use_original_speech"
    voice_source: str = ""
    source_in_ticks: int = Field(default=0, ge=0)
    source_out_ticks: int = Field(default=0, ge=0)
    timeline_in_ticks: int = Field(default=0, ge=0)
    timeline_out_ticks: int = Field(default=0, ge=0)
    anchor_edge: Literal["in", "out"] = "in"
    anchor_id: str = ""
    # 正值表示音频边界晚于画面边界（L-cut 延续），负值表示音频边界早于画面边界（J-cut 先入）
    offset_ticks: int = 0
    mute_embedded: bool = False
    transition: str = "cut"
    fallback_reason: str = ""


class EditProposal(BaseModel):
    """局部修改提案（REV-02 / REV-03）。"""

    schema_version: int = SCHEMA_VERSION
    proposal_id: str
    task_id: str = ""
    run_id: str = ""
    project_id: str
    base_revision: int = Field(ge=0)
    board_revision: int = Field(default=0, ge=0)
    policy_digest: str = ""
    dependency_digest: str = ""
    touched_ids: list[str] = Field(default_factory=list)
    diff: dict[str, Any] = Field(default_factory=dict)
    conflicts: list[dict[str, Any]] = Field(default_factory=list)
    status: ProposalStatus = "pending"
    applied_revision: Optional[int] = None
    pre_apply_version_id: str = ""


class WindowResolution(BaseModel):
    """镜头/子窗口引用解析结果。"""

    ok: bool
    window: Optional[SourceWindow] = None
    error_code: Optional[GapReason] = None
    detail: str = ""


def resolve_shot_window(
    ref: str,
    indexes: Iterable[ContentIndex],
    *,
    policy: MaterialScopePolicy | None = None,
    expected_digest: str = "",
    expected_index_version: int | None = None,
    sub_in_sec: float | None = None,
    sub_out_sec: float | None = None,
    file_path_resolver: Any = None,
) -> WindowResolution:
    """按权限边界与完整身份解析 ``asset:<sha>#s<n>``（可选子区间 ``@t0-t1``）。

    显式区分：
    - 非法格式 / 未找到 → ``no_match``
    - 短 sha 前缀命中多个不同资产 → ``ambiguous_ref``
    - 索引代际或内容摘要变化 → ``asset_changed``
    - 磁盘文件缺失 → ``asset_removed``
    - 越权（超出允许项目）→ ``rights_unconfirmed``
    """
    parsed = parse_window_ref(ref)
    if parsed is None:
        base = parse_shot_ref(ref)
        if base is None:
            return WindowResolution(ok=False, error_code="no_match", detail=f"非法镜头引用: {ref!r}")
        sha_prefix, shot_idx, ref_t0, ref_t1 = base[0], base[1], None, None
    else:
        sha_prefix, shot_idx, ref_t0, ref_t1 = parsed

    allowed_pids = set(policy.effective_project_ids()) if policy else set()
    project_only = bool(policy.project_only) if policy else False

    all_indexes = list(indexes or [])
    matched_indexes: list[ContentIndex] = []
    forbidden_hit = False
    for idx in all_indexes:
        sha = str(getattr(idx, "sha256", "") or "").lower()
        if not sha.startswith(sha_prefix):
            continue
        idx_pid = str(getattr(idx, "project_id", "") or (getattr(idx, "sources", {}) or {}).get("project_id", ""))
        if project_only and allowed_pids and idx_pid and idx_pid not in allowed_pids:
            forbidden_hit = True
            continue
        matched_indexes.append(idx)

    # 按完整 sha256 去重；若仍有多个不同 sha → 短前缀歧义
    by_sha: dict[str, ContentIndex] = {}
    for idx in matched_indexes:
        by_sha[str(idx.sha256).lower()] = idx

    if len(by_sha) > 1:
        return WindowResolution(
            ok=False,
            error_code="ambiguous_ref",
            detail=f"短引用 {sha_prefix} 命中 {len(by_sha)} 个不同资产，请使用完整摘要",
        )
    if not by_sha:
        if forbidden_hit:
            return WindowResolution(
                ok=False,
                error_code="rights_unconfirmed",
                detail=f"引用 {ref} 不在当前项目允许范围内",
            )
        return WindowResolution(ok=False, error_code="no_match", detail=f"未找到索引引用 {ref}")

    idx = next(iter(by_sha.values()))
    if expected_digest and str(idx.sha256).lower() != expected_digest.strip().lower():
        return WindowResolution(
            ok=False,
            error_code="asset_changed",
            detail=f"资产内容摘要已变化: expected={expected_digest[:12]} actual={idx.sha256[:12]}",
        )
    if expected_index_version is not None and int(idx.index_version) != int(expected_index_version):
        return WindowResolution(
            ok=False,
            error_code="asset_changed",
            detail=f"索引版本已变更: expected={expected_index_version} actual={idx.index_version}",
        )

    shots = list(getattr(idx, "shots", []) or [])
    shot = next((s for s in shots if int(getattr(s, "index", -1)) == shot_idx), None)
    if shot is None:
        return WindowResolution(
            ok=False,
            error_code="no_match",
            detail=f"资产 {idx.sha256[:12]} 不存在镜头 s{shot_idx}",
        )

    src_dur_sec = float(getattr(idx, "duration_sec", 0.0) or 0.0)
    src_dur_ticks = seconds_to_ticks(src_dur_sec) if src_dur_sec > 0 else 0
    shot_t0 = seconds_to_ticks(max(0.0, float(shot.t0)))
    shot_t1 = seconds_to_ticks(max(float(shot.t0), float(shot.t1)))

    eff_t0_sec = sub_in_sec if sub_in_sec is not None else ref_t0
    eff_t1_sec = sub_out_sec if sub_out_sec is not None else ref_t1
    in_ticks = seconds_to_ticks(eff_t0_sec) if eff_t0_sec is not None else shot_t0
    out_ticks = seconds_to_ticks(eff_t1_sec) if eff_t1_sec is not None else shot_t1

    if in_ticks < 0 or out_ticks <= in_ticks:
        return WindowResolution(
            ok=False,
            error_code="too_short",
            detail=f"窗口区间无效: [{in_ticks}, {out_ticks})",
        )
    if src_dur_ticks > 0 and out_ticks > src_dur_ticks:
        return WindowResolution(
            ok=False,
            error_code="asset_changed",
            detail=f"窗口终点 {out_ticks} 超出源时长 {src_dur_ticks}",
        )

    resolved_path = ""
    if callable(file_path_resolver):
        resolved_path = str(file_path_resolver(idx) or "")
        if not resolved_path:
            return WindowResolution(
                ok=False,
                error_code="asset_removed",
                detail=f"资产 {idx.sha256[:12]} 对应文件已不存在",
            )

    head_handle = max(0, in_ticks - 0)
    tail_handle = max(0, (src_dur_ticks - out_ticks) if src_dur_ticks > 0 else max(0, shot_t1 - out_ticks))
    fps = float(getattr(idx, "fps", 30.0) or 30.0)
    pid = str((policy.project_id if policy else "") or (getattr(idx, "sources", {}) or {}).get("project_id", ""))
    win = SourceWindow(
        project_id=pid,
        asset_id=str(getattr(idx, "asset_id", "") or idx.sha256[:12]),
        content_digest=str(idx.sha256).lower(),
        index_version=int(idx.index_version),
        shot_ref=format_shot_ref(idx.sha256, shot_idx),
        local_path=resolved_path,
        in_ticks=in_ticks,
        out_ticks=out_ticks,
        head_handle_ticks=head_handle,
        tail_handle_ticks=tail_handle,
        source_duration_ticks=src_dur_ticks,
        fps=fps if fps > 0 else 30.0,
    )
    return WindowResolution(ok=True, window=win)

"""主体检测中立协议（M4 B4.1）。

本模块是引擎侧与 ``subject_detector`` 核心插件 / 各 Provider 插件之间的唯一定义处：
- 只包含纯数据模型、抽象 Provider 协议与线程安全注册表；
- 不依赖任何本地视觉推理库或远端多模态调用（零重量级导入）；
- 具体检测算法归属独立 Provider 插件（如 ``subject_provider_cv`` / ``subject_provider_vlm``），
  核心插件仅经 ``SubjectDetectorRegistry`` 解析并按优先级调度。
"""
from __future__ import annotations

import hashlib
import json
import threading
from copy import copy
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any, Optional

from pydantic import BaseModel, ConfigDict, Field, field_validator

ANCHOR_LEFT = "left"
ANCHOR_CENTER = "center"
ANCHOR_RIGHT = "right"
ANCHOR_NONE = "none"
VALID_ANCHORS: tuple[str, ...] = (ANCHOR_LEFT, ANCHOR_CENTER, ANCHOR_RIGHT, ANCHOR_NONE)


def _clamp01(value: Any, default: float = 0.0) -> float:
    try:
        num = float(value)
    except (TypeError, ValueError):
        return float(default)
    if num != num or num in (float("inf"), float("-inf")):
        return float(default)
    return max(0.0, min(1.0, num))


class NormalizedBox(BaseModel):
    """归一化矩形框（左上角 x/y + 宽高 w/h，全部落在 [0, 1] 内）。"""

    model_config = ConfigDict(extra="ignore")

    x: float = Field(ge=0.0, le=1.0)
    y: float = Field(ge=0.0, le=1.0)
    w: float = Field(ge=0.0, le=1.0)
    h: float = Field(ge=0.0, le=1.0)
    confidence: float = Field(default=1.0, ge=0.0, le=1.0)
    label: str = ""

    @field_validator("x", "y", "w", "h")
    @classmethod
    def _must_be_finite(cls, value: float) -> float:
        if value != value or value in (float("inf"), float("-inf")):
            raise ValueError("框坐标必须是有限数值")
        return float(value)

    @property
    def x2(self) -> float:
        return min(1.0, self.x + self.w)

    @property
    def y2(self) -> float:
        return min(1.0, self.y + self.h)

    @property
    def center_x(self) -> float:
        return self.x + self.w * 0.5

    @property
    def center_y(self) -> float:
        return self.y + self.h * 0.5

    @property
    def area(self) -> float:
        return max(0.0, self.w * self.h)

    def expanded(self, dx: float, dy: float) -> "NormalizedBox":
        """向四周扩张安全边距（dx 为横向，dy 为纵向），结果钳制在 [0, 1]。"""
        x0 = max(0.0, self.x - max(0.0, float(dx)))
        y0 = max(0.0, self.y - max(0.0, float(dy)))
        x1 = min(1.0, self.x + self.w + max(0.0, float(dx)))
        y1 = min(1.0, self.y + self.h + max(0.0, float(dy)))
        return NormalizedBox(
            x=x0,
            y=y0,
            w=max(0.0, x1 - x0),
            h=max(0.0, y1 - y0),
            confidence=self.confidence,
            label=self.label,
        )

    def to_avoid_dict(self, label: Optional[str] = None) -> dict[str, Any]:
        """转为可喂给 ``AnimationSceneGraph.avoid_boxes`` 的严格字典（仅含 x/y/w/h/label）。"""
        x = round(_clamp01(self.x), 4)
        y = round(_clamp01(self.y), 4)
        x = min(x, 0.999)
        y = min(y, 0.999)
        w = round(max(0.001, min(1.0 - x, float(self.w))), 4)
        h = round(max(0.001, min(1.0 - y, float(self.h))), 4)
        if x + w > 1.0:
            w = round(max(0.001, 1.0 - x), 4)
        if y + h > 1.0:
            h = round(max(0.001, 1.0 - y), 4)
        return {
            "x": x,
            "y": y,
            "w": w,
            "h": h,
            "label": str(label if label is not None else (self.label or "subject")),
        }

    @classmethod
    def from_raw(cls, raw: Any, *, default_label: str = "", default_conf: float = 0.75) -> Optional["NormalizedBox"]:
        """从 dict / NormalizedBox 容错构造，自动钳制坐标到 [0, 1]。"""
        if isinstance(raw, cls):
            return raw
        if not isinstance(raw, dict):
            return None
        try:
            x = _clamp01(raw.get("x", raw.get("left", 0.0)))
            y = _clamp01(raw.get("y", raw.get("top", 0.0)))
            w_raw = raw.get("w", raw.get("width", raw.get("x2", 0.0) - x if "x2" in raw else 0.0))
            h_raw = raw.get("h", raw.get("height", raw.get("y2", 0.0) - y if "y2" in raw else 0.0))
            w = _clamp01(w_raw)
            h = _clamp01(h_raw)
        except Exception:
            return None
        if x + w > 1.0:
            w = max(0.0, 1.0 - x)
        if y + h > 1.0:
            h = max(0.0, 1.0 - y)
        try:
            conf = _clamp01(raw.get("confidence", raw.get("score", default_conf)), default_conf)
        except Exception:
            conf = default_conf
        label = str(raw.get("label") or raw.get("name") or default_label or "")
        return cls(x=x, y=y, w=w, h=h, confidence=conf, label=label)


@dataclass
class SampledFrame:
    """一枚已抽样的视频帧（供 Provider 分析）。"""

    time_sec: float = 0.0
    image_path: str = ""
    width: int = 0
    height: int = 0
    frame_index: int = -1
    shot_index: int = 0
    image_bytes: bytes | None = None
    rgb: Any = None
    metadata: dict[str, Any] = field(default_factory=dict)


class FrameSubjectObservation(BaseModel):
    """单帧主体观测：人物 / 人脸 / 显著区域（及手势/道具）归一化框。"""

    model_config = ConfigDict(extra="ignore")

    time_sec: float = 0.0
    persons: list[NormalizedBox] = Field(default_factory=list)
    faces: list[NormalizedBox] = Field(default_factory=list)
    salient_regions: list[NormalizedBox] = Field(default_factory=list)
    gestures: list[NormalizedBox] = Field(default_factory=list)
    props: list[NormalizedBox] = Field(default_factory=list)
    notes: str = ""
    frame_index: int = -1
    shot_index: int = 0
    confidence: float = 1.0

    @property
    def has_subject(self) -> bool:
        return bool(self.persons or self.faces or self.salient_regions)

    def primary_box(self) -> Optional[NormalizedBox]:
        for group in (self.faces, self.persons, self.salient_regions):
            if group:
                return max(group, key=lambda b: (b.area, b.confidence))
        return None


class SubjectShotSegment(BaseModel):
    """单个镜头分段的主体摘要（跨帧平滑后的代表框 + 安全区）。"""

    model_config = ConfigDict(extra="ignore")

    index: int = 0
    start_sec: float = 0.0
    end_sec: float = 0.0
    subject_anchor: str = ANCHOR_NONE
    stability_score: float = 0.0
    person_bbox: Optional[NormalizedBox] = None
    face_bbox: Optional[NormalizedBox] = None
    persons: list[NormalizedBox] = Field(default_factory=list)
    faces: list[NormalizedBox] = Field(default_factory=list)
    salient_regions: list[NormalizedBox] = Field(default_factory=list)
    recommended_avoid_boxes: list[dict[str, Any]] = Field(default_factory=list)
    safe_zones: dict[str, Any] = Field(default_factory=dict)
    notes: str = ""


class SubjectDetectionResult(BaseModel):
    """一次主体检测的完整结果（Provider ``detect`` 与核心工具的统一返回载体）。"""

    model_config = ConfigDict(extra="ignore")

    available: bool = True
    provider: str = ""
    provider_id: str = ""
    model: str = ""
    clip_id: str = ""
    reason: str = ""
    video_path: str = ""
    width: int = 0
    height: int = 0
    duration_sec: float = 0.0
    start_sec: float = 0.0
    end_sec: float = 0.0
    subject_anchor: str = ANCHOR_NONE
    observations: list[FrameSubjectObservation] = Field(default_factory=list)
    segments: list[SubjectShotSegment] = Field(default_factory=list)
    recommended_avoid_boxes: list[dict[str, Any]] = Field(default_factory=list)
    safe_zones: dict[str, Any] = Field(default_factory=dict)
    hint_anchor: str = ""
    diagnostics: list[str] = Field(default_factory=list)


class SubjectDetectorProvider(ABC):
    """主体检测 Provider 抽象基类。

    子类必须提供 ``is_available()`` 与 ``detect_frames()``；``detect()`` 为可选便捷入口。
    """

    provider_id: str = ""
    display_name: str = ""
    priority: int = 0
    is_local: bool = True
    config_schema: dict[str, Any] = {}
    capabilities: dict[str, Any] = {}

    def with_config(self, config: dict[str, Any]) -> SubjectDetectorProvider:
        """Apply source overrides on a per-call provider instance."""
        provider = copy(self)
        configure = getattr(provider, "configure", None)
        if callable(configure):
            configure(config)
        return provider

    def cache_config(self) -> dict[str, Any]:
        """Return the effective declared controls that can affect detection."""
        return {key: getattr(self, key, None) for key in self.config_schema}

    @abstractmethod
    def is_available(self) -> bool:
        """当前运行环境是否可用（依赖/凭据是否就绪）。"""

    @abstractmethod
    async def detect_frames(
        self,
        frames: list[SampledFrame],
        hints: dict[str, Any] | None = None,
    ) -> list[FrameSubjectObservation] | SubjectDetectionResult:
        """对给定采样帧执行主体观测；失败可抛异常由核心工具回落到下一 Provider。"""

    async def detect(
        self,
        video_path: str,
        start_sec: float | None = None,
        end_sec: float | None = None,
        hints: dict[str, Any] | None = None,
    ) -> SubjectDetectionResult:
        """可选入口：直接对视频窗口做检测（由具体 Provider 重写）。"""
        raise NotImplementedError(
            f"provider {self.provider_id or type(self).__name__} 未实现 detect(video_path)"
        )


def missing_subject_detector_provider_methods(impl: Any) -> list[str]:
    """注册期协议校验：返回缺失的必需属性/方法（空列表 = 符合协议）。"""
    if impl is None:
        return ["provider_id", "is_available", "detect_frames"]
    missing: list[str] = []
    if not str(getattr(impl, "provider_id", "") or "").strip():
        missing.append("provider_id")
    if not callable(getattr(impl, "is_available", None)):
        missing.append("is_available")
    if not callable(getattr(impl, "detect_frames", None)):
        missing.append("detect_frames")
    return missing


class SubjectDetectorRegistry:
    """线程安全的主体检测 Provider 注册表（类级单例，支撑热插拔与优先级解析）。"""

    _lock = threading.RLock()
    _providers: dict[str, SubjectDetectorProvider] = {}
    _owners: dict[str, str] = {}

    @classmethod
    def register(
        cls,
        provider: SubjectDetectorProvider,
        owner: str = "",
        *,
        config: dict[str, Any] | None = None,
    ) -> str:
        provider_id = str(getattr(provider, "provider_id", "") or "").strip()
        if not provider_id:
            raise ValueError("SubjectDetectorProvider 必须提供非空 provider_id")
        owner_str = str(owner or "")
        try:
            setattr(provider, "_registry_owner", owner_str)
        except Exception:
            pass
        if config is not None:
            configure = getattr(provider, "configure", None)
            if callable(configure):
                try:
                    configure(dict(config))
                except Exception:
                    pass
            else:
                try:
                    setattr(provider, "_registry_config", dict(config))
                except Exception:
                    pass
        with cls._lock:
            cls._providers[provider_id] = provider
            cls._owners[provider_id] = owner_str
        return provider_id

    @classmethod
    def get(cls, provider_id: str) -> Optional[SubjectDetectorProvider]:
        with cls._lock:
            return cls._providers.get(str(provider_id or ""))

    @classmethod
    def unregister(cls, provider_id: str) -> bool:
        pid = str(provider_id or "")
        with cls._lock:
            existed = cls._providers.pop(pid, None) is not None
            cls._owners.pop(pid, None)
        return existed

    @classmethod
    def unregister_owner(cls, owner: str) -> list[str]:
        target = str(owner or "")
        removed: list[str] = []
        with cls._lock:
            for pid, provider in list(cls._providers.items()):
                # 实例上的归属标记优先于 _owners：测试/恢复流程直接替换 _providers 时
                # 不会因陈旧 _owners 误删刚恢复的 Provider。
                prov_owner_attr = getattr(provider, "_registry_owner", None)
                prov_owner = (
                    str(prov_owner_attr)
                    if prov_owner_attr is not None
                    else str(cls._owners.get(pid, "") or "")
                )
                if target and prov_owner == target:
                    cls._providers.pop(pid, None)
                    cls._owners.pop(pid, None)
                    removed.append(pid)
        # 清理不存在于 _providers 的陈旧归属键（例如测试直接 clear() 后）
        with cls._lock:
            for pid in [k for k in cls._owners if k not in cls._providers]:
                cls._owners.pop(pid, None)
        return removed

    @classmethod
    def clear(cls) -> None:
        with cls._lock:
            cls._providers.clear()
            cls._owners.clear()

    @classmethod
    def snapshot(cls) -> dict[str, Any]:
        """导出当前注册表快照（供测试隔离与回滚）。"""
        with cls._lock:
            return {"providers": dict(cls._providers), "owners": dict(cls._owners)}

    @classmethod
    def restore(cls, snapshot: dict[str, Any] | dict[str, SubjectDetectorProvider]) -> None:
        """从 ``snapshot`` 或直接 dict 恢复注册表。"""
        with cls._lock:
            cls._providers.clear()
            cls._owners.clear()
            if not isinstance(snapshot, dict):
                return
            if "providers" in snapshot and isinstance(snapshot.get("providers"), dict):
                cls._providers.update(snapshot["providers"])
                owners = snapshot.get("owners")
                if isinstance(owners, dict):
                    cls._owners.update(owners)
                return
            cls._providers.update(snapshot)
            for pid, provider in cls._providers.items():
                owner = str(getattr(provider, "_registry_owner", "") or "")
                if owner:
                    cls._owners[pid] = owner

    @staticmethod
    def _is_available(provider: SubjectDetectorProvider) -> bool:
        try:
            return bool(provider.is_available())
        except Exception:
            return False

    @classmethod
    def _configured_providers(cls):
        from clipwright.services.provider_sources import subject_detector_sources

        with cls._lock:
            providers = dict(cls._providers)
            owners = dict(cls._owners)
        sources = subject_detector_sources()
        for pid, provider in providers.items():
            source = sources.get(pid)
            configure = getattr(provider, "with_config", None)
            if source and source["config"] and callable(configure):
                providers[pid] = configure(source["config"])
        return providers, owners, sources

    @classmethod
    def detection_candidates(
        cls, preferred_id: str | None = None, fallback_id: str | None = None,
    ) -> tuple[list[SubjectDetectorProvider], str, str]:
        """Resolve an invocation's instances and fingerprint its effective selection."""
        providers, owners, sources = cls._configured_providers()
        available = [provider for provider in providers.values() if cls._is_available(provider)]
        pref = str(preferred_id or "").strip()
        order = list(dict.fromkeys(pid for pid in (pref, *sources, fallback_id) if pid))
        ranks = {pid: index for index, pid in enumerate(order)}
        available.sort(key=lambda provider: (
            ranks.get(provider.provider_id, len(ranks)),
            -int(getattr(provider, "priority", 0) or 0),
            provider.provider_id,
        ))
        effective_preferred = next((pid for pid in order if pid in providers), pref)
        identity = []
        for provider in available:
            pid = provider.provider_id
            source = sources.get(pid, {})
            read_config = getattr(provider, "cache_config", None)
            identity.append((
                pid, owners.get(pid), type(provider).__module__, type(provider).__qualname__,
                source.get("id"), source.get("updated_at"),
                read_config() if callable(read_config) else {},
            ))
        signature = hashlib.sha256(json.dumps(identity, sort_keys=True, default=str).encode()).hexdigest()
        return available, effective_preferred, signature

    @classmethod
    def resolve_candidates(cls, preferred_id: str | None = None) -> list[SubjectDetectorProvider]:
        """Return configured providers by preference, then by descending priority."""
        return cls.detection_candidates(preferred_id)[0]

    @classmethod
    def resolve(cls, preferred_id: str | None = None) -> Optional[SubjectDetectorProvider]:
        """解析最优可用 Provider：首选可用即优先，否则按优先级最高选择；空返回 None。"""
        candidates = cls.resolve_candidates(preferred_id)
        return candidates[0] if candidates else None

    @classmethod
    def list_providers(cls) -> list[dict[str, Any]]:
        """导出 Provider 元数据列表（供 API / 工具诊断展示）。"""
        providers, owners_snapshot, _sources = cls._configured_providers()
        items = providers.items()
        out: list[dict[str, Any]] = []
        for pid, provider in sorted(
            items,
            key=lambda kv: (
                -int(getattr(kv[1], "priority", 0) or 0),
                kv[0],
            ),
        ):
            owner = str(
                getattr(provider, "_registry_owner", owners_snapshot.get(pid, "")) or ""
            )
            out.append(
                {
                    "provider_id": pid,
                    "id": pid,
                    "display_name": str(
                        getattr(provider, "display_name", "") or pid
                    ),
                    "priority": int(getattr(provider, "priority", 0) or 0),
                    "is_local": bool(getattr(provider, "is_local", True)),
                    "available": cls._is_available(provider),
                    "config_schema": dict(getattr(provider, "config_schema", {}) or {}),
                    "capabilities": dict(getattr(provider, "capabilities", {}) or {}),
                    "owner": owner,
                }
            )
        return out

    list_metadata = list_providers


#: 默认注册表别名（类本身即单例）。
default_registry = SubjectDetectorRegistry
subject_detector_registry = SubjectDetectorRegistry


__all__ = [
    "ANCHOR_CENTER",
    "ANCHOR_LEFT",
    "ANCHOR_NONE",
    "ANCHOR_RIGHT",
    "VALID_ANCHORS",
    "FrameSubjectObservation",
    "NormalizedBox",
    "SampledFrame",
    "SubjectDetectionResult",
    "SubjectDetectorProvider",
    "SubjectDetectorRegistry",
    "SubjectShotSegment",
    "default_registry",
    "missing_subject_detector_provider_methods",
    "subject_detector_registry",
]

"""文字动画 Engine 接口（engine 不实现任何 motion）。

`TextAnimationEngine` 只做：
- style 归一化/校验；
- 从 registry 解析 `TextMotionProvider`；
- 校验 provider 返回的 MGDef；
- 生成 HTML/预览计划；
- 所有文字 clip 的统一 `apply_style`。

fade/slide/scale/typewriter/... 的实现由 `text-motion-core` 插件提供。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol

from clipwright.animation.text_style import normalize_motion, normalize_style


class TextMotionError(RuntimeError):
    code = "TEXT_MOTION_ERROR"


class TextMotionUnavailable(TextMotionError):
    code = "TEXT_MOTION_UNAVAILABLE"


class TextMotionPlanInvalid(TextMotionError):
    code = "TEXT_MOTION_PLAN_INVALID"


@dataclass
class TextMotionRequest:
    text: str
    style: dict[str, Any]
    motion: dict[str, Any]
    width: int
    height: int
    duration_sec: float
    base_mg_def: dict[str, Any] = field(default_factory=dict)
    primitives: Any = None


@dataclass
class MotionPlan:
    mg_def: dict[str, Any]
    provider_id: str
    provider_version: str = ""
    fidelity: str = "exact"
    preview_ops: list[dict[str, Any]] = field(default_factory=list)


@dataclass
class TextPlan:
    provider_id: str
    mg_def: dict[str, Any]
    width: int
    height: int
    duration_sec: float
    fidelity: str
    preview_ops: list[dict[str, Any]] = field(default_factory=list)
    style: dict[str, Any] = field(default_factory=dict)
    motion: dict[str, Any] = field(default_factory=dict)
    params: dict[str, Any] = field(default_factory=dict)


def _flatten_params(raw: Any) -> dict[str, Any]:
    """将 schema dict 参数（{"type": "string", "default": "..."}）解包为平面值。"""
    if not isinstance(raw, dict):
        return {}
    out: dict[str, Any] = {}
    for k, v in raw.items():
        if isinstance(v, dict):
            dval = v.get("default")
            if dval is not None:
                out[k] = dval
        elif v is not None:
            out[k] = v
    return out


class TextMotionProvider(Protocol):
    id: str
    version: str

    def supports(self, *, text: str, style: dict, motion: dict) -> bool: ...
    def plan(self, request: TextMotionRequest) -> MotionPlan: ...


class TextMotionRegistry:
    _providers: dict[str, tuple[str, TextMotionProvider]] = {}

    @classmethod
    def register(cls, provider: TextMotionProvider, *, plugin_id: str = "") -> str | None:
        motion_id = str(getattr(provider, "id", "") or "")
        if not motion_id:
            return "text_motion provider 缺少 id"
        if motion_id in cls._providers:
            owner, _ = cls._providers[motion_id]
            if owner != plugin_id and owner != "__bundled__":
                return f"text_motion:{motion_id} 已被 {owner} 注册"
        cls._providers[motion_id] = (plugin_id, provider)
        return None

    @classmethod
    def unregister_plugin(cls, plugin_id: str) -> list[str]:
        removed = [mid for mid, (owner, _) in cls._providers.items() if owner == plugin_id]
        for mid in removed:
            cls._providers.pop(mid, None)
        return removed

    @classmethod
    def has(cls, motion_type: str) -> bool:
        return str(motion_type or "") in cls._providers

    @classmethod
    def get(cls, provider_id: str):
        entry = cls._providers.get(str(provider_id or ""))
        return entry[1] if entry else None

    @classmethod
    def resolve(cls, motion_type: str) -> TextMotionProvider:
        entry = cls._providers.get(str(motion_type or ""))
        if entry is None:
            raise TextMotionUnavailable(f"没有 text_motion provider: {motion_type!r}")
        return entry[1]

    @classmethod
    def list(cls) -> list[dict[str, str]]:
        return [
            {"id": mid, "plugin_id": owner,
             "version": str(getattr(provider, "version", "") or "")}
            for mid, (owner, provider) in sorted(cls._providers.items())
        ]


class TextAnimationEngine:
    @staticmethod
    def resolve_style_pack(pack_id: str) -> dict[str, Any]:
        from clipwright.animation.text_plugin_registry import TextStylePackRegistry
        pack = TextStylePackRegistry.get(pack_id)
        if not pack:
            raise TextMotionUnavailable(f"没有 text_style_pack: {pack_id!r}")
        return dict(pack.get("style") or {})

    @staticmethod
    def resolve_asset(pack_id: str, asset_id: str) -> dict[str, Any]:
        from clipwright.animation.text_plugin_registry import TextAssetPackRegistry
        pack = TextAssetPackRegistry.get(pack_id)
        if not pack:
            raise TextMotionUnavailable(f"没有 text_asset_pack: {pack_id!r}")
        for asset in pack.get("assets") or []:
            if str(asset.get("id") or "") != str(asset_id or ""):
                continue
            out = dict(asset)
            rel = str(out.get("path") or "")
            if not rel or Path(rel).is_absolute() or ".." in Path(rel).parts:
                raise TextMotionUnavailable(f"asset path 非法: {rel!r}")
            if not Path(rel).exists():
                raise TextMotionUnavailable(f"asset 文件不存在: {rel!r}")
            return out
        raise TextMotionUnavailable(f"asset_pack {pack_id!r} 没有 asset: {asset_id!r}")

    def capabilities(self) -> dict[str, Any]:
        try:
            from clipwright.animation.text_plugin_registry import (
                TextAssetPackRegistry, TextPromptPackRegistry, TextStylePackRegistry,
            )
            packs = {
                "prompts": [x["id"] for x in TextPromptPackRegistry.list()],
                "styles": [x["id"] for x in TextStylePackRegistry.list()],
                "assets": [x["id"] for x in TextAssetPackRegistry.list()],
            }
        except Exception:
            packs = {"prompts": [], "styles": [], "assets": []}
        return {"motions": TextMotionRegistry.list(),
                "style_schema": 1,
                "renderer": "mg_hyperframes", "packs": packs}

    def plan(self, *, text: str, style: dict, motion: dict,
             width: int, height: int, display_sec: float,
             base_mg_def: dict | None = None,
             provider_id: str | None = None,
             style_pack_id: str | None = None,
             params: dict[str, Any] | None = None) -> TextPlan:
        if style_pack_id:
            style = {**self.resolve_style_pack(style_pack_id), **dict(style or {})}
        normalized_style = normalize_style(style)
        motion_type = provider_id or str(motion.get("type") or "fade_in")
        provider = TextMotionRegistry.resolve(motion_type)
        normalized_motion = normalize_motion({**motion, "type": motion_type}, text=text)
        _base = dict(base_mg_def or {})
        _base.setdefault("animation_id", f"text_{motion_type}")
        _base.setdefault("duration_sec", float(display_sec))
        _base.setdefault("width", int(width))
        _base.setdefault("height", int(height))
        resolved_params = {
            **_flatten_params(_base.get("params")),
            **_flatten_params(params),
        }
        request = TextMotionRequest(
            text=str(text), style=normalized_style, motion=normalized_motion,
            width=int(width), height=int(height), duration_sec=float(display_sec),
            base_mg_def=_base, primitives=_primitives(),
        )
        plan = provider.plan(request)
        if isinstance(plan, MotionPlan) and isinstance(plan.mg_def, dict):
            # provider 可能带着超出 display_sec 的 keyframe 时间；夹取后必须排序、
            # 合并重叠时间戳并保持 [0, _dur] 端点完整，防止短片段被 validator 判非单调。
            _dur = round(max(0.1, float(display_sec)), 3)
            plan.mg_def["duration_sec"] = _dur
            for _e in plan.mg_def.get("elements") or []:
                if not isinstance(_e, dict):
                    continue
                if str(_e.get("type") or "").lower() == "text" and "color" in _e:
                    _c = _e.pop("color")
                    if "font_color" not in _e:
                        _e["font_color"] = _c
                raw_kfs = _e.get("keyframes")
                if not isinstance(raw_kfs, list) or not raw_kfs:
                    continue
                kfs = [kf for kf in raw_kfs if isinstance(kf, dict)]
                for _kf in kfs:
                    try:
                        _kf["time"] = round(max(0.0, min(_dur, float(_kf.get("time") or 0))), 3)
                    except (TypeError, ValueError):
                        _kf["time"] = 0.0
                kfs.sort(key=lambda item: float(item["time"]))
                deduped: list[dict[str, Any]] = []
                for _kf in kfs:
                    if deduped and float(_kf["time"]) <= float(deduped[-1]["time"]) + 1e-9:
                        for pk, pv in _kf.items():
                            if pk != "time":
                                deduped[-1][pk] = pv
                    else:
                        deduped.append(_kf)
                if deduped and float(deduped[0]["time"]) > 1e-6:
                    deduped.insert(0, {"time": 0.0, "opacity": 0})
                if deduped and float(deduped[-1]["time"]) < _dur - 1e-6:
                    end_props = {k: v for k, v in deduped[-1].items() if k not in ("time", "easing")}
                    if not end_props:
                        end_props = {"opacity": 1}
                    deduped.append({"time": _dur, **end_props})
                _e["keyframes"] = deduped
        if not isinstance(plan, MotionPlan):
            raise TextMotionPlanInvalid(f"{motion_type} provider 返回非法 plan")
        from clipwright.animation.mg.validator import validate_mg_json
        ok, errors = validate_mg_json(plan.mg_def)
        if not ok:
            raise TextMotionPlanInvalid(
                f"{motion_type} 返回非法 MGDef: {'; '.join(errors[:5])}")
        _preview_ops = list(plan.preview_ops or [])
        if not _preview_ops:
            _preview_ops = [{"kind": "mg_def", "fidelity": plan.fidelity}]
        return TextPlan(
            provider_id=plan.provider_id or motion_type,
            mg_def=plan.mg_def, width=int(width), height=int(height),
            duration_sec=float(display_sec), fidelity=plan.fidelity,
            preview_ops=_preview_ops,
            style=normalized_style, motion=normalized_motion,
            params=resolved_params,
        )

    def compile_motion_spec(self, spec, *, width: int, height: int,
                            fps: float = 30.0,
                            params: dict[str, Any] | None = None) -> TextPlan:
        from clipwright.animation.motion_compiler import compile_motion_spec
        plan = compile_motion_spec(spec, width=width, height=height, fps=fps)
        return TextPlan(provider_id="motion_spec", mg_def=plan.mg_def, width=width,
                        height=height, duration_sec=float(spec.duration_sec),
                        fidelity=plan.fidelity, preview_ops=plan.preview_ops,
                        params=_flatten_params(params))

    def render_html(self, plan: TextPlan, *, fps: float = 30.0,
                    params: dict[str, Any] | None = None) -> str:
        from clipwright.animation.mg_renderer import MGRenderer
        merged_params = {
            **_flatten_params(getattr(plan, "params", None)),
            **_flatten_params(params),
        }
        return MGRenderer.render(plan.mg_def, params=merged_params, width=plan.width,
                                 height=plan.height, fps=float(fps))

    def apply_style(self, clip: Any, *, style: dict, motion: dict,
                    width: int, height: int, fps: float = 30.0,
                    params: dict[str, Any] | None = None) -> Any:
        """所有文字 clip 的唯一写入口；无 provider 直接失败。"""
        meta = dict(getattr(clip, "metadata", None) or {})
        _pack_id = str(meta.get("asset_pack_id") or "")
        if _pack_id:
            meta["resolved_asset"] = self.resolve_asset(
                _pack_id, str(meta.get("asset_id") or ""))
        base = meta.get("mg_def") if isinstance(meta.get("mg_def"), dict) else {}
        effective_params = {
            **_flatten_params(base.get("params")),
            **_flatten_params(meta.get("mg_params")),
            **_flatten_params(params),
        }
        if isinstance(meta.get("motion_spec"), dict):
            from clipwright.animation.motion_spec import MotionSpec
            plan = self.compile_motion_spec(
                MotionSpec.model_validate(meta["motion_spec"]),
                width=int(width), height=int(height),
                fps=float(fps), params=effective_params,
            )
        else:
            plan = self.plan(
                text=str(clip.text or ""), style=style, motion=motion,
                width=int(width), height=int(height),
                display_sec=float(clip.duration_sec or 3), base_mg_def=base,
                style_pack_id=str(meta.get("style_pack_id") or "") or None,
                params=effective_params,
            )
        _asset = meta.get("resolved_asset")
        if isinstance(_asset, dict) and _asset.get("kind") == "texture":
            _asset_path = str(_asset.get("path") or "")
            if _asset_path:
                plan.mg_def.setdefault("elements", []).insert(0, {
                    "type": "shape", "shape": "rect", "x": 0, "y": 0,
                    "width": int(width), "height": int(height),
                    "background": "#00000000", "background_image": _asset_path,
                    "keyframes": [{"time": 0.0, "opacity": 0.9},
                                  {"time": float(clip.duration_sec or 3), "opacity": 0.9}],
                })
        html = self.render_html(plan, fps=float(fps), params=effective_params)
        meta.update({
            "style": plan.style, "motion": plan.motion, "mg_def": plan.mg_def,
            "mg_html": html, "mg_params": dict(plan.params or effective_params),
            "renderer": "mg_hyperframes",
            "text_provider_id": plan.provider_id, "fidelity": plan.fidelity,
            "preview_ops": list(plan.preview_ops or []),
            "apply_text_style": True,
        })
        clip.metadata = meta
        return clip


_ENGINE = TextAnimationEngine()


def get_engine() -> TextAnimationEngine:
    return _ENGINE


def _primitives():
    from clipwright.animation import text_primitives
    return text_primitives

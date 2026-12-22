"""视频类型制作 API — 自定义视频类型的 CRUD + 预览。

用户可通过此 API 创建、编辑、删除自定义视频类型定义，
定义以 YAML 格式存储在 user_types/ 目录下。
"""

from __future__ import annotations

import time
from pathlib import Path
from typing import Any, Optional

import yaml
from fastapi import APIRouter, Depends, File, HTTPException, UploadFile
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field, field_validator

from clipwright.category.registry import CategoryRegistry
from clipwright.config import logger
from clipwright.paths import anchor
from clipwright.schema.category_spec import (
    SLOT_ALIASES,
    SLOT_KEYS,
    ParamRule,
    PromptBundle,
    PromptSlot,
    SignatureTrait,
    SpecIssue,
    TypeDeclares,
    detect_prompt_injection,
    validate_bundle,
)
from clipwright.schema.creative_bundle import (
    CreativeBundle,
    migrate_legacy_type_to_bundle,
)
from clipwright.security import validate_id
from clipwright.services.creative_skill_store import get_creative_skill_store
from clipwright.services.type_plugin_requirements import (
    check_type_plugin_requirements,
    delete_type_plugin_requirements,
    read_type_plugin_requirements,
    resolve_bundle_plugin_requirements,
    write_type_plugin_requirements,
)
from clipwright.services.visual_theme_store import get_visual_theme_store

router = APIRouter(prefix="/api/type-maker", tags=["type-maker"])


async def _guard_type_id(type_id: str | None = None) -> None:
    """路由级守卫：type_id 出现在路径中时校验合法性（防路径遍历）。"""
    if type_id is not None:
        validate_id(type_id, "type_id")


router.dependencies = [Depends(_guard_type_id)]

# 用户自定义类型存储目录
_USER_TYPES_DIR = anchor("user_types")
_USER_COVERS_DIR = _USER_TYPES_DIR / "covers"
_BUILTIN_COVERS_DIR = Path(__file__).resolve().parent.parent / "category" / "covers"
_COVER_EXTS = (".jpg", ".jpeg", ".png", ".webp")
_COVER_MIME_EXT = {
    "image/jpeg": ".jpg",
    "image/jpg": ".jpg",
    "image/png": ".png",
    "image/webp": ".webp",
}
_MAX_COVER_BYTES = 5 * 1024 * 1024  # 5 MiB

# P3-14: 转场类型白名单——/preview 与 create 共用（旧实现两处字面量不一致）
_ALLOWED_TRANSITIONS = frozenset({"cut", "fade", "dissolve", "wipe", "glitch", "pixel_dissolve", "slide"})


# ── 请求/响应模型 ──────────────────────────────


class ShotParams(BaseModel):
    """镜头级剪辑参数。"""
    min_shot_sec: float = Field(default=1.0, description="最短镜头时长(秒)")
    max_shot_sec: float = Field(default=10.0, description="最长镜头时长(秒)")
    transition_type: str = Field(default="cut", description="默认转场: cut/fade/dissolve/wipe")
    transition_duration_sec: float = Field(default=0.5, description="转场时长(秒)")
    cut_on_beat: bool = Field(default=False, description="是否踩点剪辑")


class PersonaMappingItem(BaseModel):
    """Persona 参数映射规则。"""
    source: str = Field(description="Persona 参数路径")
    transform: str = Field(default="direct", description="转换方式: direct/scale/lookup")
    scale_factor: float = Field(default=1.0, description="缩放因子(scale模式)")


class TypeDefinition(BaseModel):
    """视频类型定义（支持新版六元 CreativeBundle 与历史 YAML 兼容）。"""
    model_config = {"extra": "forbid"}  # A-06：未知字段直接 400，不再静默丢弃

    id: str = Field(description="类型唯一标识 (英文, 如 my_knowledge)")
    name: str = Field(description="显示名称")
    description: str = Field(default="", description="类型描述")
    # ── 六元组合蓝图（2026-12-21 P0 #11 一等契约）──
    bundle: Optional[CreativeBundle] = Field(
        default=None,
        description="六元组合蓝图（语义能力 / Skill / 素材库 / CSS 视觉主题 / 动画风格 / 导演提示词）",
    )
    forked_from: str = Field(default="", description="克隆二创来源类型 ID")
    legacy_compat: dict[str, Any] = Field(
        default_factory=dict,
        description="历史 YAML 迁移留痕（只读展示）",
    )
    # ── 历史兼容字段（仍允许旧测试/旧调用传入，不再由新 UI 暴露）──
    shot_params: ShotParams = Field(default_factory=ShotParams)
    persona_mapping: dict[str, PersonaMappingItem] = Field(default_factory=dict)
    post_process: dict[str, Any] = Field(default_factory=dict, description="后处理配置")
    tags: list[str] = Field(default_factory=list)
    cover_image: str = Field(default="", description="封面图文件名或站内 URL")
    sort_order: int = Field(default=100, description="创作台展示排序权重（越小越靠前）")
    # ── 类型规范（PRD Part I F1/F3/F14，A-06）──
    prompts: dict[str, PromptSlot] = Field(default_factory=dict, description="10 槽位提示词")
    param_rules: list[ParamRule] = Field(default_factory=list, description="机器可读参数规则")
    signature_traits: list[SignatureTrait] = Field(default_factory=list, description="同一性指标")
    declares: TypeDeclares = Field(default_factory=TypeDeclares, description="类型声明块")
    waivers: list[str] = Field(default_factory=list, description="不可执行数字的豁免理由")

    @property
    def prompt_bundle(self) -> PromptBundle:
        if self.prompts:
            return PromptBundle(slots=dict(self.prompts))
        if self.bundle is not None and self.bundle.prompts.slots:
            return self.bundle.prompts.normalized()
        return PromptBundle()

    def effective_bundle(self) -> CreativeBundle:
        if self.bundle is not None:
            b = self.bundle.model_copy(deep=True)
            if not b.prompts.slots and self.prompts:
                b.prompts = PromptBundle(slots=dict(self.prompts))
            return b.normalized()
        return migrate_legacy_type_to_bundle(self.model_dump(mode="json"))

    @field_validator("prompts")
    @classmethod
    def _known_slots_only(cls, value: dict[str, PromptSlot]) -> dict[str, PromptSlot]:
        unknown = [key for key in value if key not in SLOT_KEYS and key not in SLOT_ALIASES]
        if unknown:
            raise ValueError(f"未知提示词槽位: {unknown}；合法槽位: {list(SLOT_KEYS)}")
        return value


class TypeForkRequest(BaseModel):
    """一键克隆（Fork）内置或自定义类型入参。"""
    new_id: str = Field(description="新类型 ID（小写字母/数字/下划线/连字符）")
    new_name: Optional[str] = Field(default=None, description="可选新展示名")


class ValidateResult(BaseModel):
    ok: bool
    errors: list[dict[str, Any]] = Field(default_factory=list)
    warnings: list[dict[str, Any]] = Field(default_factory=list)


class TypeListItem(BaseModel):
    """类型列表项（含六元摘要，供目录页与 /create 轻量展示）。"""
    id: str
    name: str
    description: str
    builtin: bool
    tags: list[str] = Field(default_factory=list)
    cover_url: str = Field(default="", description="可直接加载的封面图 API 地址")
    sort_order: int = Field(default=100)
    visual_theme_id: str = Field(default="")
    preview_swatches: list[str] = Field(default_factory=list)
    skill_ids: list[str] = Field(default_factory=list)
    capability_count: int = Field(default=0)
    forked_from: str = Field(default="")
    required_plugins: list[str] = Field(default_factory=list)
    plugins_ready: bool = Field(default=True)
    missing_plugins: list[str] = Field(default_factory=list)
    disabled_plugins: list[str] = Field(default_factory=list)


def _bundle_list_summary(bundle: Optional[CreativeBundle]) -> dict[str, Any]:
    if bundle is None:
        return {
            "visual_theme_id": "",
            "preview_swatches": [],
            "skill_ids": [],
            "capability_count": 0,
        }
    nb = bundle.normalized()
    theme = get_visual_theme_store().get_theme(nb.visual_theme_id) if nb.visual_theme_id else None
    cap_count = len(set(nb.capabilities.preferred + nb.capabilities.required))
    return {
        "visual_theme_id": nb.visual_theme_id,
        "preview_swatches": list(theme.preview_swatches) if theme is not None else [],
        "skill_ids": list(nb.skills),
        "capability_count": cap_count,
    }


def _resolve_cover_file(type_id: str) -> Optional[Path]:
    """三层优先级定位类型封面图：用户封面 → 插件自带封面 → 内置核心封面。"""
    # 1. 用户自定义/覆盖封面
    if _USER_COVERS_DIR.exists():
        for ext in _COVER_EXTS:
            cand = _USER_COVERS_DIR / f"{type_id}{ext}"
            if cand.is_file():
                return cand
    # 2. 插件显式声明的 cover_path（仅接受真实存在的受支持图片文件）
    plugin = CategoryRegistry.get(type_id)
    raw_plugin_cover = str(getattr(plugin, "cover_path", "") or "").strip() if plugin else ""
    if raw_plugin_cover:
        p = Path(raw_plugin_cover)
        if p.is_file() and p.suffix.lower() in _COVER_EXTS:
            return p
    # 3. 内置核心封面
    if _BUILTIN_COVERS_DIR.exists():
        for ext in _COVER_EXTS:
            cand = _BUILTIN_COVERS_DIR / f"{type_id}{ext}"
            if cand.is_file():
                return cand
    return None


def _cover_url_for(type_id: str, cover_image: str = "") -> str:
    """为类型解析前端可直接访问的封面图 URL（天然经 /api 代理）。"""
    if _resolve_cover_file(type_id) is not None:
        return f"/api/type-maker/covers/{type_id}"
    raw = str(cover_image or "").strip()
    if raw.startswith("/api/"):
        return raw
    return ""


# ── API 端点 ───────────────────────────────────


@router.get("/list", response_model=list[TypeListItem])
async def list_types() -> list[TypeListItem]:
    """列出所有视频类型（内置 + 插件 + 自定义），按 sort_order 稳定排序。"""
    result: list[TypeListItem] = []
    seen_ids: set[str] = set()

    for item in CategoryRegistry.list():
        tid = str(item["id"])
        seen_ids.add(tid)
        plugin = CategoryRegistry.get(tid)
        cb = plugin.get_creative_bundle() if plugin is not None and hasattr(plugin, "get_creative_bundle") else None
        summary = _bundle_list_summary(cb)
        pcheck = check_type_plugin_requirements(tid, bundle=cb, base_dir=_USER_TYPES_DIR)
        result.append(
            TypeListItem(
                id=tid,
                name=str(item.get("name") or tid),
                description=str(item.get("description") or ""),
                builtin=bool(item.get("builtin", False)),
                tags=[str(t) for t in (item.get("tags") or []) if str(t).strip()],
                cover_url=_cover_url_for(tid, str(item.get("cover_image") or "")),
                sort_order=int(item.get("sort_order", 100) or 100),
                forked_from=str(getattr(plugin, "forked_from", "") or ""),
                required_plugins=[p.plugin_id for p in pcheck.required_plugins],
                plugins_ready=pcheck.ok,
                missing_plugins=list(pcheck.missing_plugins),
                disabled_plugins=list(pcheck.disabled_plugins),
                **summary,
            )
        )

    # 兜底补充磁盘上尚未热注册的自定义 YAML
    if _USER_TYPES_DIR.exists():
        for f in sorted(_USER_TYPES_DIR.glob("*.yaml")) + sorted(_USER_TYPES_DIR.glob("*.yml")):
            try:
                config = yaml.safe_load(f.read_text(encoding="utf-8"))
                tid = str(config.get("id") or "") if isinstance(config, dict) else ""
                if tid and tid not in seen_ids:
                    seen_ids.add(tid)
                    cb = migrate_legacy_type_to_bundle(config)
                    summary = _bundle_list_summary(cb)
                    pcheck = check_type_plugin_requirements(tid, bundle=cb, base_dir=_USER_TYPES_DIR)
                    result.append(
                        TypeListItem(
                            id=tid,
                            name=str(config.get("name") or tid),
                            description=str(config.get("description") or ""),
                            builtin=False,
                            tags=[str(t) for t in (config.get("tags") or []) if str(t).strip()],
                            cover_url=_cover_url_for(tid, str(config.get("cover_image") or "")),
                            sort_order=int(config.get("sort_order", 500) or 500),
                            forked_from=str(config.get("forked_from") or ""),
                            required_plugins=[p.plugin_id for p in pcheck.required_plugins],
                            plugins_ready=pcheck.ok,
                            missing_plugins=list(pcheck.missing_plugins),
                            disabled_plugins=list(pcheck.disabled_plugins),
                            **summary,
                        )
                    )
            except Exception:
                # P1-16: 引用未定义的 config_path 会从 except 里抛 NameError → 整个列表 500
                logger.warning("Failed to parse type config: %s", f.name, exc_info=True)
                continue

    result.sort(key=lambda x: (x.sort_order, x.id))
    return result


@router.get("/covers/{type_id}")
async def get_type_cover(type_id: str) -> FileResponse:
    """获取视频类型封面图（三层优先级：用户封面 → 插件封面 → 内置核心封面）。"""
    path = _resolve_cover_file(type_id)
    if path is None:
        raise HTTPException(status_code=404, detail=f"Cover for type '{type_id}' not found")
    return FileResponse(
        path=str(path),
        headers={"Cache-Control": "public, max-age=86400"},
    )


@router.post("/{type_id}/cover")
async def upload_type_cover(type_id: str, file: UploadFile = File(...)) -> dict[str, str]:
    """为指定视频类型上传/替换封面图（限制 PNG/JPEG/WEBP，≤ 5 MiB）。"""
    if CategoryRegistry.get(type_id) is None and _find_yaml(type_id) is None:
        raise HTTPException(status_code=404, detail=f"Type '{type_id}' not found")
    ctype = (file.content_type or "").lower().split(";")[0].strip()
    ext = _COVER_MIME_EXT.get(ctype)
    if not ext:
        suffix = Path(file.filename or "").suffix.lower()
        if suffix in _COVER_EXTS:
            ext = ".jpg" if suffix == ".jpeg" else suffix
    if not ext:
        raise HTTPException(status_code=400, detail="仅支持 PNG / JPEG / WEBP 格式封面图")

    content = await file.read(_MAX_COVER_BYTES + 1)
    if len(content) > _MAX_COVER_BYTES:
        raise HTTPException(status_code=413, detail="封面图体积不能超过 5 MiB")
    if not content:
        raise HTTPException(status_code=400, detail="上传文件为空")

    _USER_COVERS_DIR.mkdir(parents=True, exist_ok=True)
    # 清理该 type_id 先前的不同后缀旧封面，避免扩展名遮蔽
    for old_ext in _COVER_EXTS:
        old = _USER_COVERS_DIR / f"{type_id}{old_ext}"
        if old.exists() and old_ext != ext:
            old.unlink(missing_ok=True)

    target = _USER_COVERS_DIR / f"{type_id}{ext}"
    tmp = target.with_suffix(f"{ext}.part")
    tmp.write_bytes(content)
    tmp.replace(target)

    # 若存在自定义 YAML，顺手同步 cover_image 字段
    yaml_path = _find_yaml(type_id)
    if yaml_path is not None:
        try:
            cfg = yaml.safe_load(yaml_path.read_text(encoding="utf-8"))
            if isinstance(cfg, dict):
                cfg["cover_image"] = target.name
                yaml_path.write_text(
                    yaml.dump(cfg, allow_unicode=True, default_flow_style=False, sort_keys=False),
                    encoding="utf-8",
                )
        except Exception:
            logger.warning("同步类型 %s 的 cover_image 到 YAML 失败", type_id, exc_info=True)

    return {"cover_url": f"/api/type-maker/covers/{type_id}?v={int(time.time())}"}


@router.post("/resolve-plugin-requirements", response_model=dict)
async def resolve_plugin_requirements_preview(payload: dict[str, Any]) -> dict:
    """干跑解析六元蓝图触发的插件依赖 JSON（供创建/编辑类型页实时预览 `.plugins.json`）。"""
    tid = str(payload.get("id") or payload.get("type_id") or "").strip()
    tname = str(payload.get("name") or payload.get("type_name") or tid).strip()
    raw_bundle = payload.get("bundle")
    try:
        cb = CreativeBundle.model_validate(raw_bundle) if isinstance(raw_bundle, dict) else CreativeBundle()
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=400, detail=f"bundle 格式非法: {exc}") from exc
    manifest = resolve_bundle_plugin_requirements(cb, type_id=tid, type_name=tname)
    check = check_type_plugin_requirements(tid or "_draft", bundle=cb, base_dir=_USER_TYPES_DIR)
    return {
        "manifest": manifest.model_dump(mode="json"),
        "check": check.model_dump(mode="json"),
    }


@router.get("/{type_id}/plugin-requirements", response_model=dict)
async def get_type_plugin_requirements(type_id: str) -> dict:
    """获取指定视频类型的插件依赖 JSON 清单（`<type_id>.plugins.json`）与实时就绪检查。"""
    plugin = CategoryRegistry.get(type_id)
    yaml_path = _find_yaml(type_id)
    if plugin is None and yaml_path is None:
        raise HTTPException(status_code=404, detail=f"Type '{type_id}' not found")

    cb: Optional[CreativeBundle] = None
    tname = type_id
    if yaml_path is not None:
        cfg = yaml.safe_load(yaml_path.read_text(encoding="utf-8")) or {}
        cb = migrate_legacy_type_to_bundle(cfg)
        tname = str(cfg.get("name") or type_id)
    elif plugin is not None:
        tname = str(getattr(plugin, "display_name", type_id) or type_id)
        if hasattr(plugin, "get_creative_bundle"):
            cb = plugin.get_creative_bundle()

    manifest = read_type_plugin_requirements(type_id, base_dir=_USER_TYPES_DIR)
    if manifest is None:
        manifest = resolve_bundle_plugin_requirements(cb, type_id=type_id, type_name=tname)
    check = check_type_plugin_requirements(type_id, bundle=cb, base_dir=_USER_TYPES_DIR)
    return {
        "manifest": manifest.model_dump(mode="json"),
        "check": check.model_dump(mode="json"),
    }


@router.get("/{type_id}")
async def get_type(type_id: str) -> dict:
    """获取视频类型详细定义。"""
    plugin = CategoryRegistry.get(type_id)
    if plugin is None:
        raise HTTPException(status_code=404, detail=f"Type '{type_id}' not found")

    # 尝试读取 YAML 源文件
    yaml_path = _find_yaml(type_id)
    if yaml_path:
        config = yaml.safe_load(yaml_path.read_text(encoding="utf-8")) or {}
        cb = migrate_legacy_type_to_bundle(config)
        config["bundle"] = cb.model_dump(mode="json")
        config.setdefault("forked_from", "")
        config.setdefault("builtin", False)
        config["_source_file"] = str(yaml_path)
        config["cover_url"] = _cover_url_for(type_id, str(config.get("cover_image") or ""))
        manifest = read_type_plugin_requirements(type_id, base_dir=_USER_TYPES_DIR) or resolve_bundle_plugin_requirements(
            cb, type_id=type_id, type_name=str(config.get("name") or type_id),
        )
        pcheck = check_type_plugin_requirements(type_id, bundle=cb, base_dir=_USER_TYPES_DIR)
        config["plugin_requirements"] = manifest.model_dump(mode="json")
        config["plugin_check"] = pcheck.model_dump(mode="json")
        return config

    # 内置/插件类型：统一返回完整六元 CreativeBundle + 规范声明（详情页完整可读）
    bundle = plugin.get_prompt_bundle()
    creative_bundle = plugin.get_creative_bundle()
    manifest = read_type_plugin_requirements(type_id, base_dir=_USER_TYPES_DIR) or resolve_bundle_plugin_requirements(
        creative_bundle, type_id=type_id, type_name=str(plugin.display_name or plugin.plugin_id),
    )
    pcheck = check_type_plugin_requirements(type_id, bundle=creative_bundle, base_dir=_USER_TYPES_DIR)
    # 内置插件的镜头参数仅作历史兼容返回，前端不再展示滑块
    from clipwright.schema.persona import ParameterLayer
    try:
        translated = plugin.translate_persona(ParameterLayer(persona_id=plugin.plugin_id))
        raw_shot = plugin.get_shot_params(translated)
    except Exception as exc:  # noqa: BLE001
        logger.debug("内置类型 %s 参数推导失败: %s", type_id, exc)
        raw_shot = {}
    shot_params = {
        "min_shot_sec": round(float(raw_shot.get("min_shot_ms", 1000)) / 1000, 3),
        "max_shot_sec": round(float(raw_shot.get("max_shot_ms", 10000)) / 1000, 3),
        "transition_type": "cut",
        "transition_duration_sec": 0.5,
        "cut_on_beat": False,
    }
    return {
        "id": plugin.plugin_id,
        "name": plugin.display_name or plugin.plugin_id,
        "description": plugin.description,
        "builtin": bool(getattr(plugin, "is_builtin", False)),
        "forked_from": str(getattr(plugin, "forked_from", "") or ""),
        "tags": list(getattr(plugin, "tags", []) or []),
        "cover_url": _cover_url_for(plugin.plugin_id, str(getattr(plugin, "cover_image", "") or "")),
        "sort_order": int(getattr(plugin, "sort_order", 100) or 100),
        "bundle": creative_bundle.model_dump(mode="json"),
        "plugin_requirements": manifest.model_dump(mode="json"),
        "plugin_check": pcheck.model_dump(mode="json"),
        "shot_params": shot_params,
        "prompts": {k: v.model_dump(mode="json") for k, v in (bundle.slots or {}).items()},
        "param_rules": [r.model_dump(mode="json") for r in plugin.get_param_rules()],
        "signature_traits": [t.model_dump(mode="json") for t in plugin.get_signature_traits()],
        "declares": plugin.get_declares().model_dump(mode="json"),
        "waivers": [],
    }


def _dump_type_yaml_dict(definition: TypeDefinition) -> dict[str, Any]:
    """序列化为六元优先 YAML（若显式提供 bundle，则自动回填顶层 prompts 以保持旧读取器兼容）。"""
    data = definition.model_dump(mode="json")
    eff = definition.effective_bundle()
    data["bundle"] = eff.model_dump(mode="json")
    if not data.get("prompts") and eff.prompts.slots:
        data["prompts"] = {k: v.model_dump(mode="json") for k, v in eff.prompts.slots.items()}
    return data


@router.post("/{type_id}/fork", response_model=dict)
async def fork_type(type_id: str, req: TypeForkRequest) -> dict:
    """一键克隆（Fork）任意内置或自定义类型为可编辑的用户六元视频类型。"""
    source_plugin = CategoryRegistry.get(type_id)
    source_yaml = _find_yaml(type_id)
    if source_plugin is None and source_yaml is None:
        raise HTTPException(status_code=404, detail=f"Type '{type_id}' not found")

    new_id = (req.new_id or "").strip().lower()
    validate_id(new_id, "new_id")
    _USER_TYPES_DIR.mkdir(parents=True, exist_ok=True)
    target_yaml = _USER_TYPES_DIR / f"{new_id}.yaml"
    if target_yaml.exists() or CategoryRegistry.get(new_id) is not None:
        raise HTTPException(status_code=409, detail=f"Type '{new_id}' already exists")

    # 读取源类型的完整六元蓝图与元数据
    if source_yaml is not None:
        src_cfg = yaml.safe_load(source_yaml.read_text(encoding="utf-8")) or {}
        src_name = str(src_cfg.get("name") or type_id)
        src_desc = str(src_cfg.get("description") or "")
        src_tags = [str(t) for t in (src_cfg.get("tags") or []) if str(t).strip()]
        src_bundle = migrate_legacy_type_to_bundle(src_cfg)
    else:
        assert source_plugin is not None
        src_name = str(getattr(source_plugin, "display_name", "") or type_id)
        src_desc = str(getattr(source_plugin, "description", "") or "")
        src_tags = [str(t) for t in (getattr(source_plugin, "tags", []) or []) if str(t).strip()]
        src_bundle = source_plugin.get_creative_bundle()

    # 若源类型存在封面图，一并复制到用户封面目录
    copied_cover = ""
    src_cover = _resolve_cover_file(type_id)
    if src_cover is not None and src_cover.is_file():
        _USER_COVERS_DIR.mkdir(parents=True, exist_ok=True)
        dst_cover = _USER_COVERS_DIR / f"{new_id}{src_cover.suffix.lower()}"
        dst_cover.write_bytes(src_cover.read_bytes())
        copied_cover = dst_cover.name

    forked_def = TypeDefinition(
        id=new_id,
        name=(req.new_name or f"{src_name}（自定义副本）").strip(),
        description=src_desc,
        tags=src_tags,
        cover_image=copied_cover,
        sort_order=200,
        forked_from=type_id,
        bundle=src_bundle,
        prompts=dict(src_bundle.prompts.slots),
    )
    data = _dump_type_yaml_dict(forked_def)
    target_yaml.write_text(
        yaml.dump(data, allow_unicode=True, default_flow_style=False, sort_keys=False),
        encoding="utf-8",
    )
    plugin_manifest = resolve_bundle_plugin_requirements(
        src_bundle, type_id=new_id, type_name=forked_def.name,
    )
    req_json_path = write_type_plugin_requirements(
        new_id, plugin_manifest, base_dir=_USER_TYPES_DIR,
    )

    try:
        _hot_register(target_yaml)
    except Exception as exc:
        target_yaml.unlink(missing_ok=True)
        delete_type_plugin_requirements(new_id, base_dir=_USER_TYPES_DIR)
        raise HTTPException(status_code=400, detail=f"克隆类型注册失败，已回滚: {exc}") from exc

    logger.info("克隆视频类型: %s -> %s", type_id, new_id)
    return {
        "status": "forked",
        "id": new_id,
        "forked_from": type_id,
        "cover_url": _cover_url_for(new_id, copied_cover),
        "bundle": src_bundle.model_dump(mode="json"),
        "plugin_requirements": plugin_manifest.model_dump(mode="json"),
        "plugin_requirements_file": str(req_json_path),
    }


@router.post("/create", response_model=dict)
async def create_type(definition: TypeDefinition) -> dict:
    """创建自定义视频类型（同步生成 `<type_id>.plugins.json` 插件依赖声明）。"""
    validate_id(definition.id, "type_id")
    _validate_definition(definition)  # B23: 引用/取值检查
    _USER_TYPES_DIR.mkdir(parents=True, exist_ok=True)
    yaml_path = _USER_TYPES_DIR / f"{definition.id}.yaml"

    if yaml_path.exists():
        raise HTTPException(status_code=409, detail=f"Type '{definition.id}' already exists")

    if CategoryRegistry.get(definition.id) is not None:
        raise HTTPException(status_code=409, detail=f"Type '{definition.id}' conflicts with existing type")

    data = _dump_type_yaml_dict(definition)
    yaml_path.write_text(
        yaml.dump(data, allow_unicode=True, default_flow_style=False, sort_keys=False),
        encoding="utf-8",
    )
    plugin_manifest = resolve_bundle_plugin_requirements(
        definition.effective_bundle(),
        type_id=definition.id,
        type_name=definition.name,
    )
    req_json_path = write_type_plugin_requirements(
        definition.id, plugin_manifest, base_dir=_USER_TYPES_DIR,
    )

    # 热注册到 CategoryRegistry
    try:
        _hot_register(yaml_path)
    except Exception as e:
        # 热注册失败回滚 — 删除刚写的文件，避免半注册残留
        yaml_path.unlink(missing_ok=True)
        delete_type_plugin_requirements(definition.id, base_dir=_USER_TYPES_DIR)
        raise HTTPException(status_code=400, detail=f"类型注册失败，已回滚: {e}") from e

    logger.info("创建自定义视频类型: %s (required_plugins=%s)", definition.id, [p.plugin_id for p in plugin_manifest.required_plugins])
    return {
        "status": "created",
        "id": definition.id,
        "file": str(yaml_path),
        "plugin_requirements_file": str(req_json_path),
        "plugin_requirements": plugin_manifest.model_dump(mode="json"),
    }


@router.put("/{type_id}", response_model=dict)
async def update_type(type_id: str, definition: TypeDefinition) -> dict:
    """更新自定义视频类型（同步刷新 `<type_id>.plugins.json` 插件依赖声明）。"""
    yaml_path = _find_yaml(type_id)
    if yaml_path is None:
        raise HTTPException(
            status_code=404,
            detail=f"Custom type '{type_id}' not found (builtin types cannot be modified)",
        )

    if definition.id != type_id:
        raise HTTPException(status_code=400, detail="Cannot change type ID after creation")

    _validate_definition(definition)  # B23
    data = _dump_type_yaml_dict(definition)
    backup = yaml_path.read_text(encoding="utf-8") if yaml_path.exists() else None
    old_manifest = read_type_plugin_requirements(type_id, base_dir=_USER_TYPES_DIR)
    yaml_path.write_text(
        yaml.dump(data, allow_unicode=True, default_flow_style=False, sort_keys=False),
        encoding="utf-8",
    )
    plugin_manifest = resolve_bundle_plugin_requirements(
        definition.effective_bundle(),
        type_id=type_id,
        type_name=definition.name,
    )
    req_json_path = write_type_plugin_requirements(
        type_id, plugin_manifest, base_dir=_USER_TYPES_DIR,
    )

    # 热更新注册表（B24: 失败回滚旧配置）
    CategoryRegistry.unregister(type_id)
    try:
        _hot_register(yaml_path)
    except Exception as e:
        if backup is not None:
            yaml_path.write_text(backup, encoding="utf-8")
        if old_manifest is not None:
            write_type_plugin_requirements(type_id, old_manifest, base_dir=_USER_TYPES_DIR)
        else:
            delete_type_plugin_requirements(type_id, base_dir=_USER_TYPES_DIR)
        try:
            _hot_register(yaml_path)
        except Exception:
            pass
        raise HTTPException(status_code=400, detail=f"类型更新注册失败，已回滚: {e}") from e

    logger.info("更新自定义视频类型: %s", type_id)
    return {
        "status": "updated",
        "id": type_id,
        "plugin_requirements_file": str(req_json_path),
        "plugin_requirements": plugin_manifest.model_dump(mode="json"),
    }


@router.delete("/{type_id}")
async def delete_type(type_id: str) -> dict:
    """删除自定义视频类型（同时清理 `<type_id>.plugins.json`）。"""
    yaml_path = _find_yaml(type_id)
    if yaml_path is None:
        raise HTTPException(status_code=404, detail=f"Custom type '{type_id}' not found")

    CategoryRegistry.unregister(type_id)
    yaml_path.unlink()
    delete_type_plugin_requirements(type_id, base_dir=_USER_TYPES_DIR)
    logger.info("删除自定义视频类型: %s", type_id)
    return {"status": "deleted", "id": type_id}


@router.post("/preview")
async def preview_type(definition: TypeDefinition) -> dict:
    """预览类型定义 — 验证配置合法性并返回翻译示例。"""
    errors: list[str] = []

    if not definition.id or not definition.id.replace("_", "").replace("-", "").isalnum():
        errors.append("id 只能包含字母、数字、下划线和连字符")

    sp = definition.shot_params
    if sp.min_shot_sec <= 0:
        errors.append("min_shot_sec 必须大于 0")
    if sp.max_shot_sec < sp.min_shot_sec:
        errors.append("max_shot_sec 不能小于 min_shot_sec")
    if sp.transition_type not in _ALLOWED_TRANSITIONS:
        errors.append(f"不支持的转场类型: {sp.transition_type}")

    # 模拟翻译
    sample_persona = {
        "rhythm": {"cut_density_tier": "high"},
        "visual": {"animation_style": "smooth_fade"},
    }
    translated: dict[str, Any] = {}
    for key, mapping in definition.persona_mapping.items():
        parts = mapping.source.split(".")
        val: Any = sample_persona
        for p in parts:
            if isinstance(val, dict):
                val = val.get(p)
            else:
                val = None
                break
        if val is not None:
            translated[key] = val

    return {
        "valid": len(errors) == 0,
        "errors": errors,
        "shot_params": sp.model_dump(),
        "sample_translation": translated,
    }


# ── 辅助函数 ───────────────────────────────────


def _validate_definition(definition: TypeDefinition) -> None:
    """B23: 类型定义引用/取值检查（创建/更新前）。"""
    errors: list[str] = []
    sp = definition.shot_params
    if sp.transition_type not in _ALLOWED_TRANSITIONS:
        errors.append(f"不支持的转场类型: {sp.transition_type}")
    if sp.min_shot_sec <= 0:
        errors.append("min_shot_sec 必须 > 0")
    if sp.max_shot_sec < sp.min_shot_sec:
        errors.append("max_shot_sec 不能小于 min_shot_sec")
    if sp.transition_duration_sec < 0:
        errors.append("transition_duration_sec 不能为负")
    for key, item in definition.persona_mapping.items():
        if not item.source:
            errors.append(f"映射项 {key} 缺少 source")
        if item.transform not in ("direct", "scale", "lookup"):
            errors.append(f"映射项 {key} 的 transform 不支持: {item.transform}")
    # A-06：规范契约校验（悬空数字 / 规则自洽 / 指标与 genre 矛盾 / 槽位合法）
    for issue in spec_issues(definition):
        if issue.severity == "error":
            errors.append(f"[{issue.code}] {issue.message}")
    if errors:
        raise HTTPException(status_code=400, detail="；".join(errors))


def spec_issues(definition: TypeDefinition) -> list[Any]:
    """把 TypeDefinition 转成规范校验问题列表（供 create/update 与 /validate 共用）。

    兼容六元 bundle 与历史 prompts：
    - 若使用六元 bundle：校验提示词越权注入（error），以及引用的 Skill / CSS 主题存在性（warning）；
    - 若完全未写 prompts（老类型）：不强制 genre，保持历史 YAML 零破坏。
    """
    issues: list[Any] = []
    if definition.bundle is not None:
        eff = definition.effective_bundle()
        issues.extend(detect_prompt_injection(eff.prompts))
        skill_store = get_creative_skill_store()
        for sid in eff.skills:
            if not skill_store.exists(sid):
                issues.append(
                    SpecIssue(
                        code="unknown_skill",
                        message=f"引用的 CreativeSkill「{sid}」当前不存在",
                        severity="warning",
                        where="bundle.skills",
                    )
                )
        theme_store = get_visual_theme_store()
        if eff.visual_theme_id and not theme_store.exists(eff.visual_theme_id):
            issues.append(
                SpecIssue(
                    code="unknown_visual_theme",
                    message=f"引用的 CSS 视觉主题「{eff.visual_theme_id}」当前不存在",
                    severity="warning",
                    where="bundle.visual_theme_id",
                )
            )

    legacy_issues = validate_bundle(
        definition.prompt_bundle,
        definition.param_rules,
        definition.signature_traits,
    )
    if definition.bundle is not None:
        # 六元模式下不因为自然语言里的“前 15 秒 / 3 层”而强制要求写死 param_rules
        legacy_issues = [i for i in legacy_issues if i.code != "dangling_number"]
    if not (definition.prompts or {}) and definition.bundle is None:
        legacy_issues = [issue for issue in legacy_issues if issue.code != "genre_required"]
    elif definition.bundle is not None and not definition.prompt_bundle.slots:
        legacy_issues = [issue for issue in legacy_issues if issue.code != "genre_required"]

    seen_codes = {(i.code, i.where, i.message) for i in issues}
    for i in legacy_issues:
        key = (i.code, i.where, i.message)
        if key not in seen_codes:
            seen_codes.add(key)
            issues.append(i)
    return issues


def _coerce_definition(payload: dict[str, Any]) -> TypeDefinition:
    """宽松构造（/validate 用）：允许前端只提交部分字段。"""
    return TypeDefinition(**payload)


@router.post("/validate", response_model=ValidateResult)
async def validate_type(payload: dict[str, Any]) -> ValidateResult:
    """干跑校验：不落盘，返回全部错误与告警。"""
    try:
        definition = _coerce_definition(payload)
    except Exception as exc:  # noqa: BLE001 - 结构错误一律 400 语义
        return ValidateResult(
            ok=False,
            errors=[{"code": "invalid_definition", "message": str(exc), "where": ""}],
        )
    issues = spec_issues(definition)
    return ValidateResult(
        ok=not any(i.severity == "error" for i in issues),
        errors=[
            {"code": i.code, "message": i.message, "where": i.where}
            for i in issues
            if i.severity == "error"
        ],
        warnings=[
            {"code": i.code, "message": i.message, "where": i.where}
            for i in issues
            if i.severity != "error"
        ],
    )


@router.post("/switch", response_model=dict)
async def switch_type(payload: dict[str, Any]) -> dict:
    """类型切换（V19）：``type_deformation`` 时的唯一合法出路之一。

    只记录 ``from_type → to_type`` 与理由，**不修改任何类型定义**——
    切换的语义是"换一套规范重新出片"。
    """
    try:
        return run_switch(payload)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


def run_switch(payload: dict[str, Any]) -> dict[str, Any]:
    """纯逻辑实现（便于单测）；切换类型时同步重算有效六元蓝图。"""
    from clipwright.services.blueprint_resolver import BlueprintResolver
    from clipwright.services.type_switch import append_switch, plan_switch, switch_note

    record = plan_switch(
        str(payload.get("from_type") or ""),
        str(payload.get("to_type") or ""),
        reason=str(payload.get("reason") or ""),
        require_known=not bool(payload.get("allow_unknown")),
    )
    if not bool(payload.get("skip_plugin_check")):
        pcheck = check_type_plugin_requirements(record.to_type, base_dir=_USER_TYPES_DIR)
        if not pcheck.ok:
            raise ValueError(pcheck.message)
    path = payload.get("log_path")
    if path:
        append_switch(str(path), record)
    persona_id = str(payload.get("persona_id") or "").strip() or None
    effective_bp = BlueprintResolver().resolve(record.to_type, persona_id=persona_id)
    return {
        "ok": True,
        **record.as_dict(),
        "note": switch_note(record),
        "effective_blueprint": effective_bp.model_dump(mode="json"),
    }


@router.post("/{type_id}/genre-check", response_model=dict)
async def genre_check(type_id: str, payload: dict[str, Any]) -> dict:
    """干跑类型同一性校验（A-10 / F12）：给时间线，返回指标与逐条判定。

    L1 恒开；L2/L3 裁判由 ``payload.enable_genre_judge`` 或服务端配置
    ``CLIPWRIGHT_GENRE_JUDGE_ENABLED`` 控制（D7 默认关）。
    """
    try:
        return await run_genre_check_async(type_id, payload)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


def _prepare_genre_check(type_id: str, payload: dict[str, Any]):
    """把 payload 变成 (spec, timeline, measured)；非法输入抛 ValueError。"""
    from clipwright.schema.timeline import Timeline
    from clipwright.services.mv_cues import build_grid
    from clipwright.services.trait_collector import collect_traits
    from clipwright.services.type_spec_runtime import load_spec

    raw_timeline = payload.get("timeline")
    if not isinstance(raw_timeline, dict):
        raise ValueError("payload.timeline 必须是时间线 JSON 对象")
    try:
        timeline = Timeline(**raw_timeline)
    except Exception as exc:  # noqa: BLE001 - 结构错误一律 400 语义
        raise ValueError(f"时间线非法: {exc}") from exc

    spec = load_spec(type_id)
    grid = None
    bpm = float(payload.get("bpm") or 0)
    if bpm > 0:
        grid = build_grid(bpm, float(payload.get("beat_zero_sec") or 0))

    measured = collect_traits(
        timeline,
        scenes=payload.get("scenes"),
        grid=grid,
    )
    return spec, timeline, measured


def _genre_result(type_id: str, spec, measured, report) -> dict[str, Any]:
    cb = getattr(spec, "creative_bundle", None)
    bundle_summary = (
        {
            "visual_theme_id": cb.visual_theme_id,
            "skills": list(cb.skills),
            "anti_patterns": cb.prompts.text_of("anti_patterns"),
            "animation_genre": cb.animation_style.genre,
        }
        if cb is not None
        else None
    )
    return {
        "type_id": type_id,
        "traits_declared": len(spec.traits),
        "measured": measured,
        "ok": report.ok,
        "judge": report.judge,
        "judge_detail": report.judge_detail,
        "summary": report.summary(),
        "traits": [item.model_dump() for item in report.traits],
        "mismatches": report.mismatches,
        "warnings": report.warnings,
        "bundle_summary": bundle_summary,
    }


def run_genre_check(type_id: str, payload: dict[str, Any]) -> dict[str, Any]:
    """纯逻辑实现（**只跑 L1**，便于单测）：时间线 + 类型 → 指标 + 判定。"""
    from clipwright.services.genre_conformance import check_conformance

    spec, _timeline, measured = _prepare_genre_check(type_id, payload)
    report = check_conformance(spec.traits, measured, enable_genre_judge=False)
    return _genre_result(type_id, spec, measured, report)


async def run_genre_check_async(
    type_id: str,
    payload: dict[str, Any],
    *,
    llm: Any = None,
) -> dict[str, Any]:
    """含 LLM 裁判的完整实现（V17）：开关关时行为与 ``run_genre_check`` 一致。"""
    from clipwright.services.genre_conformance import acheck_conformance
    from clipwright.services.genre_judge import judge_enabled, llm_judge

    spec, timeline, measured = _prepare_genre_check(type_id, payload)
    enabled = judge_enabled(payload)
    judge_fn: Any = None
    if enabled:

        async def _judge(traits, measured_now, report):
            return await llm_judge(
                traits,
                measured_now,
                report,
                type_id=type_id,
                timeline=timeline,
                llm=llm,
            )

        judge_fn = _judge

    report = await acheck_conformance(
        spec.traits,
        measured,
        enable_genre_judge=enabled,
        judge=judge_fn,
    )
    return _genre_result(type_id, spec, measured, report)
@router.post("/resolve", response_model=dict)
async def resolve_type(payload: dict[str, Any]) -> dict:
    """干跑裁决：给定用户参数，返回最终参数 + 冲突 + 变形判定。"""
    from clipwright.services.prompt_authority import PromptAuthority

    try:
        definition = _coerce_definition(payload)
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    user_params = payload.get("user_params") or {}
    authority = PromptAuthority(
        prompts=definition.prompt_bundle,
        rules=definition.param_rules,
        traits=definition.signature_traits,
        category_id=definition.id,
    )
    resolution = authority.resolve(user=user_params)
    return {
        "params": resolution.params,
        "trace": resolution.trace,
        "conflicts": [c.model_dump() for c in resolution.conflicts],
        "traits": [t.model_dump() for t in resolution.traits],
        "deformation": resolution.deformation,
        "prompts": resolution.prompts,
        "dropped_slots": resolution.dropped_slots,
    }


def _find_yaml(type_id: str) -> Optional[Path]:
    """查找类型对应的 YAML 文件。"""
    if not _USER_TYPES_DIR.exists():
        return None
    for ext in (".yaml", ".yml"):
        p = _USER_TYPES_DIR / f"{type_id}{ext}"
        if p.exists():
            return p
    return None


def _hot_register(yaml_path: Path) -> None:
    """热注册单个 YAML 类型到 CategoryRegistry。"""
    try:
        from clipwright.category.dynamic import DynamicCategoryPlugin
        config = yaml.safe_load(yaml_path.read_text(encoding="utf-8"))
        if config and "id" in config:
            if CategoryRegistry.get(config["id"]) is None:
                CategoryRegistry.register(DynamicCategoryPlugin(config))
    except Exception as e:
        logger.warning("热注册类型失败 %s: %s", yaml_path.name, e)

"""Provider 源配置 API（B2）——「模型提供商」页的后端。

端点（全部 admin 门禁，密钥只回显掩码）：
- GET    /api/providers?kind=            源列表（脱敏）
- POST   /api/providers                  新建源
- GET    /api/providers/roles            角色绑定总览
- PUT    /api/providers/roles            绑定/解绑角色 {role, source_id, model}
- GET    /api/providers/{id}             源详情（脱敏）
- PUT    /api/providers/{id}             更新源（api_keys 传掩码=保留旧值）
- DELETE /api/providers/{id}             删除源（自动解绑角色）
- POST   /api/providers/{id}/models      覆盖模型清单
- POST   /api/providers/{id}/models/upsert  自定义模型（新增/覆盖）
- DELETE /api/providers/{id}/models/{model_id} 删除模型（解绑引用它的角色）
- POST   /api/providers/{id}/models/fetch     获取模型列表（调用 provider 实现，失败静默返回 []）
- GET    /api/providers/schemas            插件声明的 provider 配置 schema（B1-T5，schema 驱动表单）
"""
from __future__ import annotations

import asyncio
from typing import Any, Optional

from fastapi import APIRouter, Body, HTTPException, Request

from clipwright.api.plugin import _require_admin  # 复用同一 admin 门禁语义
from clipwright.config import logger
from clipwright.services import provider_sources as ps

router = APIRouter(prefix="/api/providers", tags=["providers"])


@router.get("")
async def list_providers(kind: str = "", request: Request = None) -> dict[str, Any]:
    _require_admin(request)
    return {"sources": ps.list_sources(kind), "roles": ps.get_roles()}


@router.post("")
async def create_provider(payload: dict[str, Any] = Body(...), request: Request = None) -> dict[str, Any]:
    _require_admin(request)
    try:
        return ps.create_source(payload)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.get("/available")
async def available_providers(request: Request = None) -> dict[str, Any]:
    """各类型可选的 provider 名（**门面驱动**，含插件贡献）。

    P4/P5：前端下拉的选项来源必须是 ContributionRegistry，而不是硬编码列表——
    插件注册的 llm_provider/tts_provider/embedding_provider/rerank_provider
    在这里自动出现（启停插件即时生效）。
    """
    _require_admin(request)
    from clipwright.providers.embedding import embedding_provider_names
    from clipwright.providers.rerank import rerank_provider_names
    from clipwright.providers.tts import tts_aliases, tts_provider_names
    from clipwright.plugins.contribution import ContributionKind, ContributionRegistry

    # B7-T7.2：LLM 实现归插件，engine 不再懒注册内置补位
    out: dict[str, list[str]] = {}
    # P2：provider 的**展示元数据**（显示名 / 是否需要上传器 / 是否支持克隆）随列表下发。
    # 前端不得靠厂商硬编码表补 label（插件新增 provider 会以裸 id 出现、提示语也不对）。
    # 只透传白名单键，避免把插件内部字段泄给 UI。
    meta_out: dict[str, dict[str, dict[str, object]]] = {}
    for kind, names in (
        (ContributionKind.LLM_PROVIDER, None),
        (ContributionKind.TTS_PROVIDER, None),
        (ContributionKind.EMBEDDING_PROVIDER, embedding_provider_names),
        (ContributionKind.RERANK_PROVIDER, rerank_provider_names),
        # 第 20 类：图像生成（image-provider-plugin PRD M2）
        (ContributionKind.IMAGE_PROVIDER, None),
        # M4：主体检测（B4.1/B4.2）
        (ContributionKind.SUBJECT_DETECTOR_PROVIDER, None),
    ):
        listed = names() if names else [c.id for _, c in ContributionRegistry.list(kind)]
        if kind is ContributionKind.SUBJECT_DETECTOR_PROVIDER:
            try:
                from clipwright.providers.subject_base import SubjectDetectorRegistry

                for info in SubjectDetectorRegistry.list_providers():
                    pid = str(info.get("provider_id") or "")
                    if pid and pid not in listed:
                        listed.append(pid)
            except Exception:
                pass
        out[kind.value] = sorted(set(listed))
        kind_meta: dict[str, dict[str, object]] = {}
        for _, item in ContributionRegistry.list(kind):
            raw = item.meta if isinstance(item.meta, dict) else {}
            picked = {
                k: raw[k]
                for k in ("name", "needs_uploader", "clone_supported", "local", "env_key")
                if k in raw
            }
            if kind is ContributionKind.SUBJECT_DETECTOR_PROVIDER:
                for k in ("priority", "is_local", "available"):
                    if k in raw:
                        picked[k] = raw[k]
                cfg_schema = raw.get("config_schema")
                if isinstance(cfg_schema, dict) and cfg_schema:
                    picked["config_schema"] = cfg_schema
            if picked:
                kind_meta[item.id] = picked
        if kind is ContributionKind.SUBJECT_DETECTOR_PROVIDER:
            try:
                from clipwright.providers.subject_base import SubjectDetectorRegistry

                for info in SubjectDetectorRegistry.list_providers():
                    pid = str(info.get("provider_id") or "")
                    if not pid:
                        continue
                    entry = kind_meta.setdefault(pid, {})
                    entry.setdefault("name", info.get("display_name") or pid)
                    entry.setdefault("local", bool(info.get("is_local", True)))
                    entry["is_local"] = bool(info.get("is_local", True))
                    entry["priority"] = int(info.get("priority", 0) or 0)
                    entry["available"] = bool(info.get("available", False))
                    cfg_schema = info.get("config_schema")
                    if isinstance(cfg_schema, dict) and cfg_schema:
                        entry.setdefault("config_schema", cfg_schema)
            except Exception:
                pass
        if kind_meta:
            meta_out[kind.value] = kind_meta
    if meta_out:
        out["provider_meta"] = meta_out  # type: ignore[assignment]
    # 角色 ←→ 期望的 provider 类型（前端把「角色分配」渲染到对应 tab）
    out["role_kinds"] = {
        "main": "llm", "flash": "llm", "vision": "llm",
        "animation_planner": "llm", "animation_codegen": "llm",
        "embed": "embedding", "rerank": "rerank", "tts": "tts",
        "image": "image",
    }
    # tts_provider 的别名（历史 id → 规范 id）也要给前端做兼容显示
    # 别名单一真相在 providers/tts（T7.5：不再在 API 里写死）
    out["tts_aliases"] = tts_aliases()
    return out


@router.get("/schemas")
async def provider_schemas(kind: str = "", request: Request = None) -> dict[str, Any]:
    """插件声明的 provider 配置 schema（**schema 驱动表单**的唯一数据源）。

    PRD §8 / B1-T5：前端不得按厂商写死字段。这里下发插件在 manifest 里声明的
    `config_schema` 与 `capabilities`，前端按 schema 渲染（`secret: true` 的字段
    走掩码/加密显示）。内置 provider 的字段仍由既有 source 结构描述，不在此列。

    返回 ``{"schemas": {kind: [{id, plugin_id, config_schema, capabilities,
    unknown_capability_keys}]}}``；`kind` 给出时只返回该类型。
    """
    _require_admin(request)
    from clipwright.plugins.provider_decl import all_schemas, schemas_for_kind

    if kind:
        # 接受短名（image）/全名（image_provider），返回键统一为门面全名，
        # 与前端 `schemaFor` 的 `${kind}_provider` 索引一致。
        decl_kind = kind if kind.endswith("_provider") else f"{kind}_provider"
        return {"schemas": {decl_kind: schemas_for_kind(decl_kind)}}
    return {"schemas": all_schemas()}


@router.get("/capabilities")
async def provider_capabilities(
    provider: str = "",
    kind: str = "llm",
    model: str = "",
    request: Request = None,
) -> dict[str, Any]:
    """某个 provider 的**能力协商结果**（H-066 诊断入口）。

    为什么需要：能配 reasoning 强度 ≠ 能看见思考内容。前端如果按 provider 名字猜能力，
    就会给出「点了没反应的按钮」。这里直接问实现：`impl.capabilities(model)`。

    返回 ``{provider, kind, plugin_id, model, capabilities: {...}}``；
    解析不到实现时 ``capabilities=None`` + ``error``（不抛 404：诊断接口要能显示「没装」）。
    """
    _require_admin(request)
    from dataclasses import asdict, is_dataclass

    from clipwright.plugins.contribution import ContributionKind, ContributionRegistry

    decl_kind = kind if kind.endswith("_provider") else f"{kind}_provider"
    try:
        kind_enum = ContributionKind(decl_kind)
    except ValueError:
        raise HTTPException(status_code=400, detail=f"未知的 provider 类型: {kind}")

    impl = ContributionRegistry.resolve(kind_enum, provider) if provider else None
    if impl is None:
        return {"provider": provider, "kind": kind, "plugin_id": "", "model": model,
                "capabilities": None, "error": "未安装或不可用"}

    owner = ContributionRegistry.owner_of(kind_enum, provider)
    caps = None
    error = ""
    try:
        getter = getattr(impl.object, "capabilities", None)
        if callable(getter):
            value = getter(model or str(getattr(impl.object, "default_model", lambda: "")()))
            caps = asdict(value) if is_dataclass(value) else dict(value or {})
    except Exception as e:  # noqa: BLE001 — 诊断接口不因实现异常而失败
        error = f"capabilities() 调用失败: {type(e).__name__}: {e}"

    return {
        "provider": provider,
        "kind": kind,
        "plugin_id": "" if owner == "__builtin__" else owner,
        "model": model,
        "capabilities": caps,
        "error": error,
    }


@router.get("/roles")
async def get_roles(request: Request = None) -> dict[str, Any]:
    _require_admin(request)
    return {"roles": ps.get_roles(), "available": list(ps.ROLES)}


@router.put("/roles")
async def put_role(payload: dict[str, Any] = Body(...), request: Request = None) -> dict[str, Any]:
    _require_admin(request)
    try:
        return ps.set_role(
            str(payload.get("role") or ""),
            payload.get("source_id"),
            str(payload.get("model") or ""),
        )
    except FileNotFoundError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.get("/{source_id}")
async def get_provider(source_id: str, request: Request = None) -> dict[str, Any]:
    _require_admin(request)
    src = ps.get_source(source_id)
    if src is None:
        raise HTTPException(status_code=404, detail=f"源不存在: {source_id}")
    return src


@router.put("/{source_id}")
async def update_provider(source_id: str, payload: dict[str, Any] = Body(...),
                          request: Request = None) -> dict[str, Any]:
    _require_admin(request)
    try:
        return ps.update_source(source_id, payload)
    except FileNotFoundError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.delete("/{source_id}")
async def delete_provider(source_id: str, request: Request = None) -> dict[str, Any]:
    _require_admin(request)
    try:
        return ps.delete_source(source_id)
    except FileNotFoundError as e:
        raise HTTPException(status_code=404, detail=str(e))


@router.post("/{source_id}/models")
async def set_models(source_id: str, payload: dict[str, Any] = Body(...),
                     request: Request = None) -> dict[str, Any]:
    _require_admin(request)
    try:
        return ps.set_models(source_id, payload.get("models"))
    except FileNotFoundError as e:
        raise HTTPException(status_code=404, detail=str(e))


@router.post("/{source_id}/models/upsert")
async def upsert_model(source_id: str, payload: dict[str, Any] = Body(...),
                       request: Request = None) -> dict[str, Any]:
    _require_admin(request)
    try:
        return ps.upsert_model(source_id, payload)
    except FileNotFoundError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.delete("/{source_id}/models/{model_id}")
async def delete_model(source_id: str, model_id: str, request: Request = None) -> dict[str, Any]:
    _require_admin(request)
    try:
        return ps.delete_model(source_id, model_id)
    except FileNotFoundError as e:
        raise HTTPException(status_code=404, detail=str(e))


@router.post("/{source_id}/models/fetch")
async def fetch_models(source_id: str, request: Request = None) -> dict[str, Any]:
    """「获取模型列表」（2026-10-28 PRD B6 契约）。

    响应：`{status, models, source_id, provider, note, error_code?}`
    - `status`：`ok` | `empty` | `unsupported` | `error`；失败仍是 HTTP 200（source 不存在 404）；
    - **只有 `status="ok"` 才覆盖已存模型**，空/失败一律保留旧清单，前端可继续手动添加；
    - 旧的 `models` / `note` 字段保留（旧前端只读这两个）。
    """
    _require_admin(request)
    src = ps.get_source(source_id, public=False)
    if src is None:
        raise HTTPException(status_code=404, detail=f"源不存在: {source_id}")
    resolved = ps.resolve_for_source(source_id) if hasattr(ps, "resolve_for_source") else None
    provider = str(src.get("provider") or "")
    try:
        from clipwright.providers.model_listing import list_models_result

        result = await list_models_result(provider, resolved or {},
                                          kind=str(src.get("kind") or ""))
    except Exception as e:  # noqa: BLE001 — 拉取失败不阻断（前端可自定义）
        logger.warning("获取模型列表失败 (%s): %s", provider, e)
        result = None
        body = {
            "status": "error", "error_code": "http_error",
            "models": [], "note": f"获取失败：{e}",
            "source_id": source_id, "provider": provider,
        }
    if result is not None:
        body = {**result.to_public(), "source_id": source_id, "provider": provider}

    if result is not None and result.status == "ok" and result.models:
        ps.set_models(
            source_id,
            [{"id": m, "name": m, "enabled": True} for m in result.models],
        )
        # 回传落库后的形态（含 enabled），前端可直接渲染
        body["models"] = ps.get_source(source_id)["models"]
    elif result is not None and result.status == "ok":
        body["models"] = []
    return body


@router.post("/{source_id}/test")
async def test_source(source_id: str, request: Request = None) -> dict[str, Any]:
    """B3：测试某个源（不改动任何角色绑定）。

    - `llm` / `embedding`：调用 provider 的模型列表端点做一次真实连通性 + 鉴权探测；
    - `rerank`：发一次最小 rerank 请求（两篇文档）；
    - `tts`：无统一探测协议 → 明确返回不支持，而不是假装成功。
    返回 `{ok, latency_ms, detail}`，失败也返回 200（前端按 ok 展示）。
    """
    _require_admin(request)
    import time

    src = ps.get_source(source_id, public=False)
    if src is None:
        raise HTTPException(status_code=404, detail=f"源不存在: {source_id}")
    resolved = ps.resolve_for_source(source_id) or {}
    kind = str(src.get("kind") or "")
    provider = str(src.get("provider") or "")
    started = time.monotonic()

    def _ms() -> int:
        return int((time.monotonic() - started) * 1000)

    if kind in ("llm", "embedding"):
        try:
            from clipwright.providers.model_listing import list_models_for_source
            models = await list_models_for_source(provider, resolved)
            if models:
                return {"ok": True, "latency_ms": _ms(),
                        "detail": f"连通正常，列出 {len(models)} 个模型"}
            return {"ok": False, "latency_ms": _ms(), "detail": (
                "未取到模型列表：可能是鉴权失败、Base URL 不正确，"
                "或该 provider 不支持列表端点（可先用「获取模型列表」看具体提示）"
            )}
        except Exception as e:  # noqa: BLE001 — 探测失败按结果返回
            return {"ok": False, "latency_ms": _ms(), "detail": f"探测异常：{e}"}

    if kind == "rerank":
        try:
            from clipwright.providers.rerank import resolve_rerank_provider
            impl = resolve_rerank_provider(provider or "http")
            if impl is None:
                return {"ok": False, "latency_ms": _ms(), "detail": f"未知 provider: {provider}"}
            client = impl.create_reranker(
                model=str((resolved.get("model") or "")),
                api_key=resolved.get("api_key"), base_url=resolved.get("base_url"),
                timeout_sec=float(resolved.get("timeout_sec") or 0.0),
                proxy=str(resolved.get("proxy") or ""),
                headers=dict(resolved.get("headers") or {}) or None,
            )
            ranked = await client.rerank(query="ping", documents=["a", "b"], top_n=2)
            if ranked:
                return {"ok": True, "latency_ms": _ms(),
                        "detail": f"rerank 返回 {len(ranked)} 条结果"}
            return {"ok": False, "latency_ms": _ms(),
                    "detail": "rerank 无结果（检查端点路径/密钥；本地模型请确认已加载）"}
        except Exception as e:  # noqa: BLE001
            return {"ok": False, "latency_ms": _ms(), "detail": f"探测异常：{e}"}

    if kind == "image":
        # image-provider-plugin PRD M2：调用 provider 的 probe()；未实现则如实
        # 说明「未声明 probe」，不假装成功、也不替插件猜协议。
        try:
            from clipwright.plugins.contribution import ContributionKind, ContributionRegistry

            impl = ContributionRegistry.resolve(ContributionKind.IMAGE_PROVIDER, provider)
            if impl is None:
                return {"ok": False, "latency_ms": _ms(),
                        "detail": f"未安装图像 provider: {provider or '（未选择）'}"}
            probe_fn = getattr(impl.object, "probe", None)
            if not callable(probe_fn):
                return {"ok": False, "latency_ms": _ms(),
                        "detail": "该 provider 未声明 probe()（无法做鉴权探测）"}
            # 源配置（含解密后的 api_key）由宿主注入；插件不读配置文件。
            try:
                ok = await asyncio.wait_for(probe_fn(resolved), timeout=20.0)
            except TypeError:
                # 兼容旧实现（probe() 无参）
                ok = await asyncio.wait_for(probe_fn(), timeout=20.0)
            return {"ok": bool(ok), "latency_ms": _ms(),
                    "detail": "探测通过" if ok else "探测失败（检查密钥/Base URL）"}
        except Exception as e:  # noqa: BLE001 — 探测失败按结果返回
            return {"ok": False, "latency_ms": _ms(), "detail": f"探测异常：{e}"}

    return {"ok": False, "latency_ms": _ms(),
            "detail": f"{kind} 类型暂不支持探测（语音合成无统一握手协议）"}


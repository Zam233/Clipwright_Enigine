"""`generate_mg_batch` —— 一批 MG 动画一次提交。

Engine 负责并发与逐项失败；实际 MG 生成仍复用 `animation.mg.MGGenerator`。
"""

from __future__ import annotations

import asyncio
import copy
import inspect
import math
import time
import uuid
from pathlib import Path
from typing import Any

from clipwright.schema.tool import ToolExecResult, ToolStatus
from clipwright.tool.base import BaseTool
from clipwright.animation.mg.validator import validate_mg_json
from clipwright.tool.animation_validate import color_issues
from clipwright.animation.mg_renderer import MGRenderer
from clipwright.services import tool_jobs
from clipwright.tool.batch_contract import attach_batch_contract

_BATCH_CACHE: dict[str, dict[str, Any]] = {}
_MAX_BATCH_CACHE = 64


async def _call_supported_kwargs(fn: Any, **kwargs: Any) -> Any:
    """透传全部上下文参数，同时兼容仅接收子集关键字参数的测试桩。"""
    try:
        sig = inspect.signature(fn)
        params = sig.parameters
        has_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
        if has_var_kw:
            return await fn(**kwargs)
        filtered = {k: v for k, v in kwargs.items() if k in params}
        return await fn(**filtered)
    except (TypeError, ValueError):
        return await fn(**kwargs)


def _coerce_category_ctx(raw: Any) -> Any:
    if raw is None:
        return None
    from clipwright.animation.type_specs import CategoryAnimationContext
    if isinstance(raw, CategoryAnimationContext):
        return raw
    if isinstance(raw, dict):
        return CategoryAnimationContext(
            plugin_id=str(raw.get("plugin_id") or ""),
            tone=str(raw.get("tone") or ""),
            density=str(raw.get("density") or ""),
            audience=str(raw.get("audience") or ""),
            notes=tuple(str(n) for n in (raw.get("notes") or ())),
        )
    return None


def _coerce_persona_ctx(raw: Any) -> Any:
    if raw is None:
        return None
    from clipwright.animation.type_specs import PersonaAnimationContext
    if isinstance(raw, PersonaAnimationContext):
        return raw
    if isinstance(raw, dict):
        return PersonaAnimationContext(
            persona_id=str(raw.get("persona_id") or ""),
            palette=tuple(str(c) for c in (raw.get("palette") or ())),
            font=str(raw.get("font") or ""),
            motion_speed=str(raw.get("motion_speed") or ""),
            style_description=str(raw.get("style_description") or ""),
            fingerprint=str(raw.get("fingerprint") or ""),
        )
    return None


def _preview(mg_def: dict[str, Any], workspace_root: str, project_id: str) -> dict[str, str]:
    if not mg_def:
        return {}
    try:
        html = MGRenderer.render(mg_def)
    except Exception:
        return {}
    root = Path(workspace_root) if workspace_root else None
    if root is None and project_id:
        try:
            from clipwright.services.workspace import Workspace

            ws = Workspace(str(project_id))
            root = ws.dirs().root if ws.exists else None
        except Exception:
            root = None
    path = ""
    if root is not None:
        target = root / "cache" / "animation_preview" / f"mg_{uuid.uuid4().hex[:10]}.html"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(html, encoding="utf-8")
        path = str(target)
    return {"path": path, "html": html[:20000]}


class GenerateMGBatchTool(BaseTool):
    """批量生成 MG 动画；单批最多 12 项。"""

    name = "generate_mg_batch"
    capability = "generate_mg_batch"
    capability_priority = 10
    permission_tier = "costly"
    agent_callable = True
    dry_run_capable = False
    dependencies: list[str] = []
    description = (
        "批量生成 MG 动画：items[] 每项 {description,text_content,persona_style?,scene_context?}；"
        "逐项返回 mg_def/status/error，单批最多 12 项。"
    )
    parameters_schema = {
        "type": "object",
        "properties": {
            "items": {
                "type": "array",
                "maxItems": 12,
                "items": {
                    "type": "object",
                    "properties": {
                        "description": {"type": "string"},
                        "text_content": {"type": "string"},
                        "type_id": {"type": "string"},
                        "duration_s": {"type": "number"},
                        "mg_def": {"type": "object"},
                        "persona_style": {"type": "object"},
                        "scene_context": {"type": "object"},
                        "category": {"type": "object"},
                        "persona": {"type": "object"},
                        "category_context": {"type": "object"},
                        "vision_prompt": {"type": "string"},
                        "web_context": {"type": "string"},
                        "prior_fingerprints": {"type": "array", "items": {"type": "string"}},
                        "width": {"type": "integer"},
                        "height": {"type": "integer"},
                        "fps": {"type": "number"},
                        "allow_opaque_background": {"type": "boolean"},
                        "type_guidance": {"type": "string"},
                        "params": {"type": "object"},
                    },
                    "required": ["description", "text_content"],
                },
            },
            "concurrency": {"type": "integer", "default": 2, "minimum": 1, "maximum": 4},
            "task_id": {"type": "string"},
            "idempotency_key": {"type": "string"},
            "workspace_root": {"type": "string"},
            "project_id": {"type": "string"},
            "pipeline_id": {"type": "string"},
        },
        "required": ["items"],
    }

    async def execute(
        self, *, items: list[dict[str, Any]] | None = None,
        concurrency: int = 2, pipeline_id: str = "", task_id: str = "",
        idempotency_key: str = "", workspace_root: str = "", project_id: str = "", **kwargs: Any,
    ) -> ToolExecResult:
        if idempotency_key and idempotency_key in _BATCH_CACHE:
            return ToolExecResult(status=ToolStatus.SUCCESS, tool_name=self.name,
                                  output=copy.deepcopy(_BATCH_CACHE[idempotency_key]))
        raw_items = (
            list(items) if isinstance(items, (list, tuple))
            else ([] if items is None else [items])
        )
        if not raw_items:
            return ToolExecResult(status=ToolStatus.ERROR, tool_name=self.name,
                                  error="items 不能为空")
        if len(raw_items) > 12:
            return ToolExecResult(status=ToolStatus.ERROR, tool_name=self.name,
                                  error=f"items 最多 12 项（收到 {len(raw_items)}）")
        try:
            from clipwright.animation.mg import generator as _gen_mod
            if not hasattr(_gen_mod, "MGGenerator"):
                raise ImportError("MGGenerator missing")
        except Exception as exc:  # noqa: BLE001
            return ToolExecResult(status=ToolStatus.NOT_FOUND, tool_name=self.name,
                                  error=f"MG 生成器不可用: {exc}")
        try:
            conc_val = max(1, min(4, int(concurrency or 2)))
        except (TypeError, ValueError):
            conc_val = 2
        sem = asyncio.Semaphore(conc_val)

        async def _one(index: int, row: Any) -> dict[str, Any]:
            started = time.monotonic()
            if tool_jobs.is_cancelled(job.job_id):
                return {"index": index, "status": "skipped", "error": "cancelled"}
            if not isinstance(row, dict):
                return {
                    "index": index, "status": "failed", "mg_def": None,
                    "error": "item 必须是对象",
                    "duration_ms": int((time.monotonic() - started) * 1000),
                }
            async with sem:
                try:
                    # 每项独立实例化 MGGenerator，避免并发共享 _active_plan / _last_failure 状态污染
                    gen = _gen_mod.MGGenerator()

                    supplied = row.get("mg_def")
                    if isinstance(supplied, dict) and supplied:
                        supplied_copy = copy.deepcopy(supplied)
                        valid, issues = validate_mg_json(supplied_copy)
                        issues = list(issues) + color_issues(supplied_copy)
                        valid = valid and not issues
                        result = {"success": valid, "mg_def": supplied_copy if valid else None,
                                  "issues": issues, "method": "supplied",
                                  "error": "" if valid else "; ".join(issues[:3])}
                        ok = valid
                        preview = _preview(supplied_copy, workspace_root, project_id) if ok else {}
                        raw_params = row.get("params") or supplied_copy.get("params") or {}
                        return {
                            "index": index, "status": "ok" if ok else "failed",
                            "mg_def": result.get("mg_def") if ok else None,
                            "html": preview.get("html", ""), "issues": issues,
                            "params": copy.deepcopy(raw_params) if isinstance(raw_params, dict) else {},
                            "preview_path": preview.get("path", ""),
                            "method": "supplied",
                            "error": "" if ok else str(result.get("error") or "")[:300],
                            "duration_ms": int((time.monotonic() - started) * 1000),
                        }

                    p_style = copy.deepcopy(row.get("persona_style")) if isinstance(row.get("persona_style"), dict) else {}
                    s_ctx = copy.deepcopy(row.get("scene_context")) if isinstance(row.get("scene_context"), dict) else {}
                    c_ctx = copy.deepcopy(row.get("category_context")) if isinstance(row.get("category_context"), dict) else {}
                    prior_fps = copy.deepcopy(list(row.get("prior_fingerprints") or ()))
                    v_prompt = str(row.get("vision_prompt") or "")
                    w_ctx = str(row.get("web_context") or "")
                    try:
                        fps_val = float(row.get("fps") or 30.0)
                    except (TypeError, ValueError):
                        fps_val = 30.0
                    raw_dur = row.get("duration_s")
                    dur_opt: float | None = None
                    if raw_dur is not None:
                        try:
                            d_f = float(raw_dur)
                            if math.isfinite(d_f) and d_f > 0:
                                dur_opt = d_f
                        except (TypeError, ValueError):
                            dur_opt = None
                    w_val = int(row["width"]) if row.get("width") else None
                    h_val = int(row["height"]) if row.get("height") else None

                    type_id = str(row.get("type_id") or "")
                    item_params: dict[str, Any] = {}
                    if type_id:
                        from clipwright.animation.type_specs import get_spec

                        spec = get_spec(type_id)
                        if spec is None:
                            raise ValueError(f"未注册的动画类型: {type_id}")
                        typed = await _call_supported_kwargs(
                            gen.generate_for_type,
                            spec=spec,
                            content=str(row.get("text_content") or ""),
                            duration_s=dur_opt if dur_opt is not None else 4.0,
                            category=_coerce_category_ctx(row.get("category")),
                            persona=_coerce_persona_ctx(row.get("persona")),
                            persona_style=p_style,
                            scene_context=s_ctx,
                            category_context=c_ctx,
                            vision_prompt=v_prompt,
                            web_context=w_ctx,
                            prior_fingerprints=prior_fps,
                            width=w_val,
                            height=h_val,
                            fps=fps_val,
                            pipeline_id=pipeline_id or None,
                        )
                        result = typed.to_dict() if hasattr(typed, "to_dict") else dict(typed)
                        ok = bool(result.get("ok")) and bool(result.get("mg_def"))
                        raw_dict = result.get("raw") if isinstance(result.get("raw"), dict) else {}
                        raw_p = raw_dict.get("params") or result.get("params") or {}
                        if isinstance(raw_p, dict):
                            item_params = copy.deepcopy(raw_p)
                    else:
                        gen_kwargs: dict[str, Any] = {
                            "description": str(row.get("description") or ""),
                            "text_content": str(row.get("text_content") or ""),
                            "persona_style": p_style,
                            "scene_context": s_ctx,
                            "category_context": c_ctx,
                            "vision_prompt": v_prompt,
                            "web_context": w_ctx,
                            "pipeline_id": pipeline_id or None,
                            "width": w_val,
                            "height": h_val,
                            "fps": fps_val,
                            "allow_opaque_background": bool(row.get("allow_opaque_background", False)),
                            "type_guidance": str(row.get("type_guidance") or ""),
                        }
                        if dur_opt is not None:
                            gen_kwargs["duration_s"] = dur_opt
                        result = await _call_supported_kwargs(gen.generate, **gen_kwargs)
                        ok = bool(result.get("success", True)) and bool(result.get("mg_def"))
                        raw_p = result.get("params") or {}
                        if isinstance(raw_p, dict):
                            item_params = copy.deepcopy(raw_p)
                    # R4：写入时间线前再过一次 validator（生成器可能已修复，但这里给最终 gate）
                    if ok and isinstance(result.get("mg_def"), dict):
                        _valid, _issues = validate_mg_json(result["mg_def"])
                        _issues = list(_issues) + color_issues(result["mg_def"])
                        if not _valid or _issues:
                            ok = False
                            result["issues"] = list(result.get("issues") or []) + _issues
                    preview = (
                        _preview(result.get("mg_def") or {}, workspace_root, project_id)
                        if ok else {}
                    )
                    html_out = str(result.get("html") or "") or preview.get("html", "")
                    return {
                        "index": index,
                        "status": "ok" if ok else "failed",
                        "mg_def": result.get("mg_def") if ok else None,
                        "html": html_out,
                        "params": item_params,
                        "issues": result.get("issues") or [],
                        "motion": result.get("motion") or {},
                        "method": result.get("method", ""),
                        "prompt_version": result.get("prompt_version", ""),
                        "readability_fix": result.get("readability_fix") or [],
                        "fallback_template": result.get("fallback_template"),
                        "generation_id": result.get("generation_id", ""),
                        "preview_path": preview.get("path", ""),
                        "duration_s": dur_opt,
                        "error": "" if ok else str(result.get("error") or "MG generation failed")[:300],
                        "duration_ms": int((time.monotonic() - started) * 1000),
                    }
                except Exception as exc:  # noqa: BLE001 — 单项失败隔离
                    return {
                        "index": index, "status": "failed", "mg_def": None,
                        "error": f"{type(exc).__name__}: {exc}"[:300],
                        "duration_ms": int((time.monotonic() - started) * 1000),
                    }

        job = tool_jobs.create("generate_mg_batch", len(raw_items))
        heartbeat = tool_jobs.start_heartbeat(task_id, job)
        progress = {"ok": 0, "failed": 0}

        async def _tracked(index: int, row: Any) -> dict[str, Any]:
            result = await _one(index, row)
            if result.get("status") == "ok":
                progress["ok"] += 1
            else:
                progress["failed"] += 1
            tool_jobs.update(job.job_id, completed=progress["ok"],
                             failed=progress["failed"])
            tool_jobs.emit_progress(task_id, job)
            return result

        try:
            results = await asyncio.gather(*[_tracked(i, r) for i, r in enumerate(raw_items)])
        finally:
            tool_jobs.stop_heartbeat(heartbeat)
        ok_count = sum(1 for x in results if x["status"] == "ok")
        tool_jobs.finish(job.job_id, failed=len(results) - ok_count,
                         error="" if ok_count else "所有 MG 生成任务均失败")
        output = attach_batch_contract({
                "job_id": job.job_id,
                "items": results,
                "summary": {"total": len(results), "ok": ok_count, "failed": len(results) - ok_count},
            }, job_id=job.job_id)
        if idempotency_key and ok_count > 0:
            if len(_BATCH_CACHE) >= _MAX_BATCH_CACHE:
                oldest = next(iter(_BATCH_CACHE))
                _BATCH_CACHE.pop(oldest, None)
            _BATCH_CACHE[idempotency_key] = copy.deepcopy(output)
        return ToolExecResult(
            status=ToolStatus.SUCCESS if ok_count else ToolStatus.ERROR,
            tool_name=self.name,
            error="" if ok_count else "所有 MG 生成任务均失败",
            output=output,
        )

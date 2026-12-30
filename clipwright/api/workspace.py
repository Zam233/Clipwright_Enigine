"""工作区 API（PRD docs/workspace-prd-2026-10-24.md §7.2）。

端点：

- ``POST   /api/workspace``                      创建/取回（幂等）
- ``GET    /api/workspace/{project_id}``         状态（计数/索引/预算/健康）
- ``POST   /api/workspace/{project_id}/scan``    触发扫描（dry_run 只列将新增）
- ``GET    /api/workspace/{project_id}/materials`` 素材列表
- ``POST   /api/workspace/{project_id}/materials`` 上传（写 materials/ 后排索引）
- ``DELETE /api/workspace/{project_id}/materials/{sha256}`` 只删索引记录（purge 才删盘）
- ``GET    /api/workspace/{project_id}/events``  SSE（扫描/索引进度）

安全：``root`` 只能落在 ``settings.workspace_dir`` 内（不接受任意绝对路径写盘）；
上传文件名做 basename 清洗，不允许 ``../``。
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import time
import uuid
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Body, File, Form, HTTPException, Query, Request, UploadFile
from fastapi.responses import StreamingResponse

from clipwright.config import logger, settings
from clipwright.services import workspace as ws_mod
from clipwright.services.workspace import Workspace, WorkspaceError, kind_of

router = APIRouter(prefix="/api/workspace", tags=["workspace"])

#: 单文件上传硬上限（devplan T3.1）。前端也会在选完文件时先拦一次（提示分批/压缩），
#: 但**真正的边界在后端**：客户端的检查随时可以被绕过或版本不一致。
UPLOAD_MAX_BYTES = 2 * 1024 ** 3          # 2 GiB
#: 流式写盘分块大小。1 MiB 是"内存占用可忽略"与"系统调用次数不过多"的折中。
UPLOAD_CHUNK_BYTES = 1024 * 1024


class CreateWorkspaceBody(dict):
    """（仅为文档可读性；实际用 Body(...) 收 dict）"""


def _ws(project_id: str) -> Workspace:
    try:
        return Workspace(project_id)
    except WorkspaceError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e


def _safe_name(name: str) -> str:
    base = Path(str(name or "")).name.replace("\\", "/").split("/")[-1].strip()
    if not base or base in (".", ".."):
        raise HTTPException(status_code=400, detail="非法文件名")
    return base


def workspace_roots() -> list[Path]:
    """可选的工作区父目录集合（PRD §17.8）：`settings.workspace_roots` + 默认 `workspace_dir`。"""
    roots: list[Path] = []
    try:
        roots.append(ws_mod.workspace_root().resolve())
    except Exception:  # noqa: BLE001 — 默认根不可用不影响其它候选
        pass
    for raw in (getattr(settings, "workspace_roots", None) or []):
        try:
            p = Path(str(raw)).expanduser().resolve()
            if p.is_dir() and p not in roots:
                roots.append(p)
        except Exception:  # noqa: BLE001
            continue
    return roots


def _check_root_allowed(root: str) -> Path:
    """显式 root 必须落在**某个允许的父目录**内（PRD §17.8，白名单从 1 个变成 1..N 个）。"""
    p = Path(root).expanduser().resolve()
    for allowed in workspace_roots():
        try:
            p.relative_to(allowed)
            return p
        except ValueError:
            continue
    allowed_txt = "、".join(str(r) for r in workspace_roots()) or "（无可用根）"
    raise HTTPException(
        status_code=400,
        detail=f"root 必须位于允许的父目录之一内（{allowed_txt}），收到 {p}",
    )


@router.get("/roots")
async def list_workspace_roots() -> dict[str, Any]:
    """可选的工作区父目录（前端 04 步下拉用，PRD §17.8）。"""
    items = []
    for p in workspace_roots():
        items.append({"path": str(p), "writable": _is_writable(p), "default": p == (
            Path(str(ws_mod.workspace_root())).resolve())})
    return {"roots": items}


def _is_writable(path: Path) -> bool:
    """试写探测：真正建/删一个临时文件，而不是看权限位（Windows 上权限位不可靠）。"""
    probe = path / f".write_probe_{uuid.uuid4().hex[:6]}"
    try:
        probe.write_text("ok", encoding="utf-8")
        probe.unlink(missing_ok=True)
        return True
    except OSError:
        return False


@router.post("")
async def create_workspace(payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
    """创建或取回工作区（幂等：已存在只更新开关）。"""
    project_id = str(payload.get("project_id") or "").strip()
    if not project_id:
        raise HTTPException(status_code=400, detail="project_id 不能为空")
    root = str(payload.get("root") or "").strip()
    root_path = _check_root_allowed(root) if root else None
    ws = _ws(project_id)
    try:
        meta = ws.ensure(
            name=str(payload.get("name") or ""),
            auto_index=payload.get("auto_index"),
            vision=payload.get("vision"),
            # 关键：把 root 真的传下去（审计 P0-3：旧实现只校验、不落地）
            root=root_path,
        )
    except OSError as e:
        raise HTTPException(status_code=409, detail=f"工作区不可写：{e}") from e
    return ws.status() | {"meta": meta}


@router.get("/{project_id}")
async def get_workspace(project_id: str) -> dict[str, Any]:
    ws = _ws(project_id)
    status = ws.status()
    if not status.get("exists"):
        raise HTTPException(status_code=404, detail="工作区不存在（先 POST /api/workspace 创建）")
    return status


@router.post("/{project_id}/enable")
async def enable_workspace(project_id: str, payload: dict[str, Any] = Body(default={})) -> dict[str, Any]:
    """开关：自动扫描 / 视觉解读（不重建目录）。"""
    ws = _ws(project_id)
    if not ws.exists:
        raise HTTPException(status_code=404, detail="工作区不存在")
    try:
        meta = ws.ensure(auto_index=payload.get("auto_index"), vision=payload.get("vision"))
    except Exception as e:  # noqa: BLE001
        raise HTTPException(status_code=409, detail=str(e)) from e
    return ws.status() | {"meta": meta}


@router.post("/{project_id}/scan")
async def scan_workspace(project_id: str, payload: dict[str, Any] = Body(default={})) -> dict[str, Any]:
    """触发扫描；``dry_run=true`` 只列出将新增的文件，不写注册表。"""
    from clipwright.services.workspace_index import scan_and_index

    ws = _ws(project_id)
    if not ws.exists:
        raise HTTPException(status_code=404, detail="工作区不存在")
    report = await scan_and_index(
        ws,
        dry_run=bool(payload.get("dry_run")),
        vision=payload.get("vision"),
    )
    return report


@router.get("/{project_id}/reports")
async def list_workspace_reports(project_id: str, limit: int = Query(default=50)) -> dict[str, Any]:
    """列出工作区报告（v2 DTO）：不含 headline/preview/next_for。

    机器事实以 `task_id + run_id` 回查 RunStore（summary/handoff_summary/report_state/
    cost_unknown）；报告文件只是正文载体。正文用 `GET .../reports/{seq}`。
    """
    from clipwright.services import run_store, stage_report

    ws = _ws(project_id)
    if not ws.exists:
        raise HTTPException(status_code=404, detail="工作区不存在")
    items = stage_report.list_reports(ws.dirs().root, limit=int(limit or 50))
    return {"project_id": project_id, "root": str(ws.dirs().root),
            "count": len(items), "reports": [_report_dto(item) for item in items]}


def _report_dto(item: dict[str, Any]) -> dict[str, Any]:
    """报告 DTO v2：磁盘索引 + RunStore 结构化事实，两者都拿不到时显式 unavailable。"""
    from clipwright.services import run_store

    run_id = str(item.get("run_id") or "")
    task_id = str(item.get("task_id") or "")
    stored = None
    if run_id and task_id:
        try:
            stored = run_store.get_for_task(task_id, run_id)
        except Exception:  # noqa: BLE001 — 读不到就按“无结构化事实”处理
            stored = None
    remote = stored.model_dump(mode="json") if stored is not None else {}
    return {
        "schema_version": 2,
        "seq": int(item.get("seq") or 0),
        "run_id": run_id,
        "task_id": task_id,
        "stage": str(item.get("stage") or ""),
        "status": str(item.get("status") or ""),
        "attempt": int(item.get("attempt") or 0),
        "path": str(item.get("path") or ""),
        "summary": str(remote.get("summary") or item.get("preview") or "")[:300],
        "handoff_summary": str(remote.get("handoff_summary") or "")[:600],
        "report_state": str(remote.get("report_state") or (
            "written" if item.get("path") else "unavailable")),
        "cost_usd": remote.get("cost_usd", item.get("cost_usd")),
        "cost_unknown": bool(remote.get("cost_unknown", item.get("cost_usd") is None)),
        "created_at": str(item.get("created_at") or ""),
    }


@router.get("/{project_id}/reports/{seq}")
async def read_workspace_report(project_id: str, seq: int,
                                offset: int = Query(default=0, ge=0),
                                max_chars: int = Query(default=20000)) -> dict[str, Any]:
    """读一份报告正文（offset/max_chars 分页；自由 Markdown，无 section）。"""
    from clipwright.services import stage_report

    ws = _ws(project_id)
    if not ws.exists:
        raise HTTPException(status_code=404, detail="工作区不存在")
    for item in stage_report.list_reports(ws.dirs().root, limit=500):
        if int(item.get("seq") or 0) == int(seq):
            path = Path(str(item["path"]))
            try:
                text = path.read_text(encoding="utf-8")
            except OSError as e:
                raise HTTPException(status_code=409, detail=f"读取报告失败：{e}") from e
            limit = max(200, int(max_chars or 20000))
            start = max(0, int(offset or 0))
            chunk = text[start:start + limit]
            end = start + len(chunk)
            return {
                "project_id": project_id, "schema_version": 2, "seq": seq,
                "run_id": str(item.get("run_id") or ""),
                "stage": str(item.get("stage") or ""),
                "path": str(path),
                "total_chars": len(text), "offset": start,
                "next_offset": end if end < len(text) else None,
                "truncated": end < len(text),
                "report_state": "written",
                "content": chunk,
            }
    raise HTTPException(status_code=404, detail=f"报告 #{seq} 不存在")


@router.get("/{project_id}/docs")
async def list_workspace_docs(project_id: str, max_chars: int = Query(default=20000)) -> dict[str, Any]:
    """列出 `docs/*.md`（创意简报 / 制作规划书，PRD §17.4 / §19.6）。

    `doc_write` 事件到达时前端重新拉一次即可；内容只读（编辑权在主 agent 的 `edit_file`）。
    """
    ws = _ws(project_id)
    if not ws.exists:
        raise HTTPException(status_code=404, detail="工作区不存在")
    docs_dir = ws.dirs().docs
    items: list[dict[str, Any]] = []
    if docs_dir.is_dir():
        limit = max(200, int(max_chars or 20000))
        for path in sorted(docs_dir.glob("*.md")):
            try:
                text = path.read_text(encoding="utf-8")
            except OSError:
                continue
            items.append({
                "name": path.name,
                "path": str(path),
                "bytes": len(text.encode("utf-8")),
                "updated_at": time.strftime(
                    "%Y-%m-%dT%H:%M:%SZ", time.gmtime(path.stat().st_mtime)),
                "content": text[:limit],
                "truncated": len(text) > limit,
            })
    return {"project_id": project_id, "root": str(ws.dirs().root),
            "count": len(items), "docs": items}


@router.get("/{project_id}/analysis")
async def workspace_analysis(
    project_id: str,
    offset: int = Query(default=0, ge=0),
    limit: int = Query(default=50, ge=1, le=200),
    kind: str = Query(default=""),
) -> dict[str, Any]:
    """按资产分页返回工作区素材分析状态（MAT-01 / M4-04）。"""
    from clipwright.services import recognition as rec_mod
    from clipwright.services.workspace_index import analysis_entry_dto

    ws = _ws(project_id)
    if not ws.exists:
        raise HTTPException(status_code=404, detail="工作区不存在")
    registry = ws.load_registry()
    raw_items = list((registry.get("materials") or {}).values())
    if kind:
        raw_items = [m for m in raw_items if m.get("kind") == kind]
    raw_items.sort(key=lambda m: str(m.get("indexed_at") or ""), reverse=True)
    total = len(raw_items)
    page = raw_items[offset: offset + limit]
    items: list[dict[str, Any]] = []
    for m in page:
        merged = dict(m)
        aid = str(merged.get("sha256") or merged.get("asset_id") or "")
        try:
            rec = rec_mod.load_recognition(ws, aid) if aid else None
        except Exception:  # noqa: BLE001
            rec = None
        merged["recognition_summary"] = rec_mod.recognition_summary(rec)
        items.append(analysis_entry_dto(merged))
    return {
        "schema_version": 1,
        "project_id": project_id,
        "total": total,
        "offset": offset,
        "limit": limit,
        "has_more": (offset + len(items)) < total,
        "items": items,
    }


@router.get("/{project_id}/materials")
async def list_materials(project_id: str, kind: str = Query(default="")) -> dict[str, Any]:
    ws = _ws(project_id)
    if not ws.exists:
        raise HTTPException(status_code=404, detail="工作区不存在")
    registry = ws.load_registry()
    items = list((registry.get("materials") or {}).values())
    if kind:
        items = [m for m in items if m.get("kind") == kind]
    items.sort(key=lambda m: str(m.get("indexed_at") or ""), reverse=True)
    # #13：列表项追加识别摘要（status + preview；按 sha256/asset_id 读识别产物）
    from clipwright.services import recognition as rec_mod

    enriched: list[dict[str, Any]] = []
    for m in items[:500]:
        item = dict(m)
        aid = str(item.get("sha256") or item.get("asset_id") or "")
        try:
            rec = rec_mod.load_recognition(ws, aid) if aid else None
        except Exception:  # noqa: BLE001
            rec = None
        item["recognition_summary"] = rec_mod.recognition_summary(rec)
        enriched.append(item)
    return {
        "project_id": project_id,
        "root": str(ws.dirs().root),
        "count": len(items),
        "items": enriched,
        "pending": ws.status()["counts"]["pending"],
    }


@router.get("/{project_id}/materials/{asset_id}/recognition")
async def get_material_recognition(project_id: str, asset_id: str) -> dict[str, Any]:
    """读取素材识别结果（#13）；尚未识别/不存在返回 404。"""
    ws = _ws(project_id)
    if not ws.exists:
        raise HTTPException(status_code=404, detail="工作区不存在")
    from clipwright.services import recognition as rec_mod

    try:
        rec = rec_mod.get_recognition(project_id, asset_id)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    if rec is None:
        raise HTTPException(status_code=404, detail=f"尚未识别: {asset_id}")
    return {"project_id": project_id, **rec.model_dump()}


@router.post("/{project_id}/materials/{asset_id}/recognize")
async def trigger_material_recognition(project_id: str, asset_id: str,
                                       body: dict[str, Any] | None = Body(default=None)) -> dict[str, Any]:
    """触发/重试素材识别（#13）；不经上传也可手动重算。"""
    ws = _ws(project_id)
    if not ws.exists:
        raise HTTPException(status_code=404, detail="工作区不存在")
    from clipwright.services import recognition as rec_mod

    payload = body if isinstance(body, dict) else {}
    features = payload.get("features")
    try:
        res = await rec_mod.submit_recognition(
            project_id, asset_id,
            force=bool(payload.get("force", False)),
            features=features if isinstance(features, list) else None,
            role=str(payload.get("role") or ""),
        )
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return {
        "project_id": project_id,
        "asset_id": res.get("asset_id") or asset_id,
        "status": res.get("status"),
        "recognition": res.get("recognition"),
    }


@router.get("/{project_id}/media-tree")
async def workspace_media_tree(project_id: str, limit: int = Query(default=2000)) -> dict[str, Any]:
    """按**目录结构**列出工作区全部媒体（视频/图片/音频），给左侧资源库用。

    与 `/materials` 的区别（2026-11-02 用户要求）：
    - `/materials` 读的是**索引注册表**，未索引的文件看不到、目录样式也丢了；
    - 这里是**实时目录树**：用户自己建的 `materials/实拍/`、`materials/参考/` 都按原样成组，
      未索引的媒体文件同样出现。系统目录（assets/cache/logs/artifacts/reports/docs…）跳过。
    """
    ws = _ws(project_id)
    if not ws.exists:
        raise HTTPException(status_code=404, detail="工作区不存在")
    return {"project_id": project_id, **ws.media_tree(limit=max(1, min(int(limit or 2000), 5000)))}


@router.post("/{project_id}/materials")
async def upload_material(project_id: str, file: UploadFile = File(...),
                          overwrite: bool = Query(default=False),
                          auto_index: bool = Query(default=True),
                          auto_recognize: bool = Query(default=False)) -> dict[str, Any]:
    """上传到 ``materials/<kind>/``，可选是否同步索引与触发识别。

    架构修订（2026-12-16）：
    - 默认 ``auto_recognize=False``：上传本身只负责安全流式落盘，不再抢跑多模态识别，
      识别权统一交给点击「发送」后唤醒的主 Agent（``asset_recognize`` 语义能力工具）；
    - ``auto_index=False``（``/create`` 发送批传使用）：写盘时流式顺带算 sha256 并写轻量未索引登记，
      毫秒级完成落盘，把探测/视觉/转写全部交给主 Agent 按需编排。

    devplan 2026-11-02 T3.1 三项改动（前两项是缺陷修复）：

    1. **流式写盘**：按 1 MiB 分块写到 ``materials/<kind>/<name>.part``，成功后 ``os.replace`` 原子替换。
    2. **2 GiB 硬上限**：超过直接 413，并删掉 ``.part``（不留垃圾）。
    3. **同名默认 409**：拒绝覆盖；真要覆盖时显式 ``?overwrite=true``。
    """
    from clipwright.services.workspace_index import scan_and_index

    ws = _ws(project_id)
    if not ws.exists:
        raise HTTPException(status_code=404, detail="工作区不存在")
    name = _safe_name(file.filename or f"upload_{uuid.uuid4().hex[:6]}")
    kind = kind_of(name)
    if not kind:
        raise HTTPException(status_code=400, detail=f"不支持的素材类型：{name}")
    target = ws.dirs().materials / kind / name
    target.parent.mkdir(parents=True, exist_ok=True)
    if target.exists() and not overwrite:
        raise HTTPException(
            status_code=409,
            detail=f"同名文件已存在：{kind}/{name}（改名后重传，或显式 overwrite=true）")

    part = target.with_name(target.name + ".part")
    written = 0
    chunk_size = 1024 * 1024
    hasher = hashlib.sha256()
    try:
        with part.open("wb") as fh:
            while True:
                chunk = await file.read(chunk_size)
                if not chunk:
                    break
                written += len(chunk)
                if written > UPLOAD_MAX_BYTES:
                    raise HTTPException(
                        status_code=413,
                        detail=f"文件超过上限 {UPLOAD_MAX_BYTES // (1024 ** 3)} GiB")
                hasher.update(chunk)
                fh.write(chunk)
    except HTTPException:
        part.unlink(missing_ok=True)
        raise
    except Exception as exc:  # noqa: BLE001 — 写盘失败也要清掉半截文件
        part.unlink(missing_ok=True)
        raise HTTPException(status_code=500, detail=f"写盘失败：{type(exc).__name__}") from exc

    if written == 0:
        part.unlink(missing_ok=True)
        raise HTTPException(status_code=400, detail="空文件")
    os.replace(part, target)
    sha = hasher.hexdigest()
    rel = str(target.relative_to(ws.dirs().materials)).replace(os.sep, "/")
    ws_mod.add_event(project_id, "info", f"收到上传：{name}",
                     {"kind": kind, "bytes": written, "overwrite": bool(overwrite),
                      "auto_index": bool(auto_index), "auto_recognize": bool(auto_recognize)})

    if auto_index:
        report = await scan_and_index(ws)
        registry = ws.load_registry()
        sha = str(((registry.get("paths") or {}).get(rel) or {}).get("sha256") or sha)
    else:
        report = {"scanned": 0, "new": 0, "indexed": 0, "deduped": 0, "failed": 0, "skipped": True}
        # 写入轻量未索引登记：零 ffprobe/视觉开销，保证 /materials 与 resolve_asset(sha) 立即寻址
        try:
            st = target.stat()
            registry = ws.load_registry()
            registry.setdefault("materials", {})
            registry.setdefault("paths", {})
            registry["paths"][rel] = {"sha256": sha, "size": written, "mtime": st.st_mtime}
            if sha not in registry["materials"]:
                registry["materials"][sha] = {
                    "sha256": sha,
                    "asset_id": sha,
                    "rel": rel,
                    "path": str(target),
                    "kind": kind,
                    "size": written,
                    "status": "unindexed",
                    "indexed_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                }
            ws.save_registry(registry)
        except Exception as exc:  # noqa: BLE001 — 登记失败不阻断上传
            logger.warning("轻量素材登记失败（继续） %s: %s", rel, exc)

    from clipwright.services import recognition as rec_mod

    asset_id = sha or rel
    if auto_recognize:
        try:
            rec = await rec_mod.submit_recognition(project_id, asset_id, role="")
            asset_id = str(rec.get("asset_id") or asset_id)
            summary = rec_mod.recognition_summary(rec_mod.load_recognition(ws, asset_id))
            rec_payload = {"status": rec.get("status") or summary.get("status"), **summary}
        except Exception as exc:  # noqa: BLE001 — 识别触发失败不能让上传失败
            logger.warning("上传后触发识别失败 %s: %s", rel, exc)
            rec_payload = {"status": "failed", "error": str(exc)[:200], "summary": {}}
    else:
        existing_rec = rec_mod.load_recognition(ws, asset_id)
        summary = rec_mod.recognition_summary(existing_rec)
        rec_payload = {"status": summary.get("status") or "unrecognized", **summary}

    return {
        "project_id": project_id, "saved": str(target), "kind": kind,
        "bytes": written, "overwritten": bool(overwrite), "scan": report,
        "rel_path": rel, "sha256": sha, "asset_id": asset_id,
        "recognition": rec_payload,
    }


ANNOTATION_FRAME_MAX_BYTES = 10 * 1024 * 1024  # 10 MiB / 帧图
_ANNOTATION_EXT_BY_MIME = {
    "image/jpeg": ".jpg",
    "image/jpg": ".jpg",
    "image/png": ".png",
    "image/webp": ".webp",
}


async def _write_annotation_blob(upload: UploadFile, target: Path) -> int:
    part = target.with_name(target.name + ".part")
    written = 0
    try:
        with part.open("wb") as fh:
            while True:
                chunk = await upload.read(256 * 1024)
                if not chunk:
                    break
                written += len(chunk)
                if written > ANNOTATION_FRAME_MAX_BYTES:
                    raise HTTPException(status_code=413, detail="批注帧图超过上限 10 MiB")
                fh.write(chunk)
    except HTTPException:
        part.unlink(missing_ok=True)
        raise
    except Exception as exc:  # noqa: BLE001
        part.unlink(missing_ok=True)
        raise HTTPException(status_code=500, detail=f"批注帧图写盘失败：{type(exc).__name__}") from exc
    if written == 0:
        part.unlink(missing_ok=True)
        raise HTTPException(status_code=400, detail="批注帧图为空")
    os.replace(part, target)
    return written


def _pick_image_ext(upload: UploadFile) -> str:
    ctype = str(upload.content_type or "").split(";")[0].strip().lower()
    if ctype in _ANNOTATION_EXT_BY_MIME:
        return _ANNOTATION_EXT_BY_MIME[ctype]
    suffix = Path(upload.filename or "").suffix.lower()
    if suffix in (".jpg", ".jpeg"):
        return ".jpg"
    if suffix in (".png", ".webp"):
        return suffix
    raise HTTPException(status_code=415, detail=f"不支持的批注帧图格式：{ctype or suffix or 'unknown'}")


@router.post("/{project_id}/annotations/frame")
async def upload_annotation_frames(
    project_id: str,
    comment_id: str = Form(""),
    annotated_frame: UploadFile = File(...),
    crop_frame: UploadFile | None = File(default=None),
) -> dict[str, Any]:
    """M1-BE-2：持久化保存预览批注的整帧标注图与框选裁剪图至 `materials/annotations/`。

    返回工作区相对路径，禁止临时删除（遵守 AGENTS.md 不变量 #18/#22）。
    """
    ws = _ws(project_id)
    if not ws.exists:
        ws, _ = ws_mod.ensure_workspace(project_id, name=project_id)
    raw_cid = str(comment_id or "").strip() or f"vc_{uuid.uuid4().hex[:12]}"
    safe_cid = "".join(ch if ch.isalnum() or ch in ("-", "_") else "_" for ch in raw_cid)[:64]
    if not safe_cid:
        raise HTTPException(status_code=400, detail="无效的 comment_id")

    ann_dir = ws.dirs().materials / "annotations"
    ann_dir.mkdir(parents=True, exist_ok=True)

    full_ext = _pick_image_ext(annotated_frame)
    full_name = f"{safe_cid}_full{full_ext}"
    full_target = ann_dir / full_name
    full_bytes = await _write_annotation_blob(annotated_frame, full_target)
    full_rel = f"materials/annotations/{full_name}"

    crop_rel = ""
    crop_bytes = 0
    if crop_frame is not None and (crop_frame.filename or crop_frame.content_type):
        crop_ext = _pick_image_ext(crop_frame)
        crop_name = f"{safe_cid}_crop{crop_ext}"
        crop_target = ann_dir / crop_name
        crop_bytes = await _write_annotation_blob(crop_frame, crop_target)
        crop_rel = f"materials/annotations/{crop_name}"

    return {
        "project_id": project_id,
        "comment_id": safe_cid,
        "annotated_frame_path": full_rel,
        "crop_frame_path": crop_rel,
        "annotated_bytes": full_bytes,
        "crop_bytes": crop_bytes,
    }


@router.post("/{project_id}/materials/batch")
async def upload_materials_batch(
    project_id: str,
    files: list[UploadFile] = File(...),
    subdir: str = Form("user_uploads"),
    overwrite: bool = Form(False),
) -> dict[str, Any]:
    """批量流式持久化素材至 `materials/<subdir>/`（M1 批注附件 & M3 多图直传共用）。"""
    from clipwright.services.workspace_index import scan_and_index

    ws = _ws(project_id)
    if not ws.exists:
        ws, _ = ws_mod.ensure_workspace(project_id, name=project_id)
    if not files or len(files) > 30:
        raise HTTPException(status_code=400, detail="单次批量上传数量须在 1~30 个文件之间")
    safe_sub = "".join(ch if ch.isalnum() or ch in ("-", "_") else "_" for ch in str(subdir or "user_uploads"))[:48] or "user_uploads"
    dest_dir = ws.dirs().materials / safe_sub
    dest_dir.mkdir(parents=True, exist_ok=True)

    saved: list[dict[str, Any]] = []
    for upload in files:
        base_name = _safe_name(upload.filename or f"upload_{uuid.uuid4().hex[:6]}")
        kind = kind_of(base_name)
        if not kind:
            raise HTTPException(status_code=400, detail=f"不支持的素材类型：{base_name}")
        target = dest_dir / base_name
        if target.exists() and not overwrite:
            stem = target.stem
            suffix = target.suffix
            target = dest_dir / f"{stem}_{uuid.uuid4().hex[:6]}{suffix}"
        part = target.with_name(target.name + ".part")
        written = 0
        try:
            with part.open("wb") as fh:
                while True:
                    chunk = await upload.read(UPLOAD_CHUNK_BYTES)
                    if not chunk:
                        break
                    written += len(chunk)
                    if written > UPLOAD_MAX_BYTES:
                        raise HTTPException(status_code=413, detail=f"文件超过上限：{base_name}")
                    fh.write(chunk)
        except HTTPException:
            part.unlink(missing_ok=True)
            raise
        except Exception as exc:  # noqa: BLE001
            part.unlink(missing_ok=True)
            raise HTTPException(status_code=500, detail=f"批量写盘失败：{type(exc).__name__}") from exc
        if written == 0:
            part.unlink(missing_ok=True)
            continue
        os.replace(part, target)
        rel = f"materials/{safe_sub}/{target.name}"
        saved.append({
            "filename": target.name,
            "kind": kind,
            "path": rel,
            "bytes": written,
        })

    if not saved:
        raise HTTPException(status_code=400, detail="没有有效的非空文件")
    report = await scan_and_index(ws)
    return {
        "project_id": project_id,
        "count": len(saved),
        "items": saved,
        "paths": [it["path"] for it in saved],
        "scan": report,
    }


@router.get("/{project_id}/legacy-assets")
async def workspace_legacy_assets(project_id: str) -> dict[str, Any]:
    """列出**旧素材库**（`assets/files` + `index.json`）的条目——只读（devplan T3.3）。

    为什么要这条：资源库合并后工作区目录树是唯一真相，但历史素材还在旧库里。
    直接把旧库藏起来 = 用户以为素材丢了；自动批量搬 = 大体积复制与磁盘意外。
    所以先给一份只读清单（带"是否已在工作区"），迁移由用户显式点一次。
    """
    from clipwright.services.asset_manager import AssetManager

    ws = _ws(project_id)
    legacy = AssetManager(project_id=project_id)
    rows: list[dict[str, Any]] = []
    for info in await legacy.list_assets():
        path = str(getattr(info, "file_path", "") or "")
        src = Path(path) if path else None
        rows.append({
            "asset_id": getattr(info, "asset_id", ""),
            "filename": getattr(info, "filename", ""),
            "kind": getattr(info, "media_type", "") or "",
            "sha256": getattr(info, "sha256", "") or "",
            "path": path,
            "exists": bool(src and src.exists()),
            "in_workspace": _already_in_materials(ws, getattr(info, "sha256", "") or "",
                                                  getattr(info, "filename", "") or ""),
        })
    return {"project_id": project_id, "count": len(rows), "assets": rows,
            "legacy_dir": str(getattr(legacy, "_library_dir", ""))}


@router.post("/{project_id}/legacy-import")
async def workspace_legacy_import(project_id: str,
                                  dry_run: bool = Query(default=True)) -> dict[str, Any]:
    """把旧素材库**复制**进工作区 `materials/<kind>/`（devplan T3.3）。

    三条纪律：
    - **只复制不移动、不删除源文件**：迁移失败也能回到旧库，用户不会因为点了按钮丢素材；
    - **SHA256 去重**：工作区里已有同内容文件就算 `reused`，不产生第二份；
    - **默认 dry_run**：先给计划，用户确认后再 `dry_run=false` 真复制。
    """
    import shutil

    from clipwright.services.asset_manager import AssetManager, _sha256_of
    from clipwright.services.workspace_index import scan_and_index

    ws = _ws(project_id)
    legacy = AssetManager(project_id=project_id)
    materials = ws.dirs().materials
    planned: list[dict[str, Any]] = []
    migrated = reused = missing = failed = 0
    for info in await legacy.list_assets():
        filename = _safe_name(str(getattr(info, "filename", "") or "asset"))
        kind = kind_of(filename) or "image"
        src = Path(str(getattr(info, "file_path", "") or ""))
        if not src.exists():
            missing += 1
            planned.append({"filename": filename, "status": "missing", "source": str(src)})
            continue
        digest = str(getattr(info, "sha256", "") or "") or _sha256_of(src)
        existing = _find_in_materials_by_sha(materials, digest)
        if existing is not None:
            reused += 1
            planned.append({"filename": filename, "status": "reused",
                            "target": str(existing)})
            continue
        target = materials / kind / filename
        if target.exists():
            target = materials / kind / f"{src.stem}-{digest[:8]}{src.suffix}"
        planned.append({"filename": filename, "status": "copy" if not dry_run else "planned",
                        "target": str(target)})
        if dry_run:
            continue
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, target)
            migrated += 1
        except Exception as exc:  # noqa: BLE001 — 单个失败不中断整批
            failed += 1
            logger.warning("旧素材迁移失败 %s: %s", src, exc)
    report = None
    if not dry_run and migrated > 0:
        report = await scan_and_index(ws)
    return {"project_id": project_id, "dry_run": dry_run, "planned": planned,
            "migrated": migrated, "reused": reused, "missing": missing, "failed": failed,
            "scan": report}


def _already_in_materials(ws: Workspace, sha256: str, filename: str) -> bool:
    """旧素材是否已在工作区（先按 sha256，再按同名文件兜底）。"""
    materials = ws.dirs().materials
    if sha256 and _find_in_materials_by_sha(materials, sha256) is not None:
        return True
    if filename:
        for path in materials.rglob(_safe_name(filename)):
            if path.is_file():
                return True
    return False


def _find_in_materials_by_sha(materials: Path, sha256: str) -> Path | None:
    """在 `materials/` 下按内容摘要找同文件（迁移去重的唯一判据）。"""
    if not sha256 or not materials.exists():
        return None
    from clipwright.services.asset_manager import _sha256_of

    for path in materials.rglob("*"):
        if not path.is_file():
            continue
        try:
            if _sha256_of(path) == sha256:
                return path
        except Exception:  # noqa: BLE001 — 读不了就跳过，不影响其它文件
            continue
    return None


@router.delete("/{project_id}/materials/{sha256}")
async def delete_material(project_id: str, sha256: str,
                          purge: bool = Query(default=False)) -> dict[str, Any]:
    """默认**只删索引记录**（磁盘文件保留）；``purge=true`` 才删文件。"""
    ws = _ws(project_id)
    registry = ws.load_registry()
    entry = (registry.get("materials") or {}).get(sha256)
    if not entry:
        raise HTTPException(status_code=404, detail="素材不存在")
    removed_file = ""
    if purge:
        path = Path(str(entry.get("path") or ""))
        try:
            if path.is_file():
                path.unlink()
                removed_file = str(path)
        except OSError as e:
            raise HTTPException(status_code=409, detail=f"删除文件失败：{e}") from e
    (registry.get("materials") or {}).pop(sha256, None)
    for rel, seen in list((registry.get("paths") or {}).items()):
        if seen.get("sha256") == sha256:
            (registry.get("paths") or {}).pop(rel, None)
    from clipwright.services import workspace_index as idx_mod

    inv = idx_mod.invalidate_asset_index(ws, sha256, registry=registry, save=False)
    ws.save_registry(registry)
    ws_mod.add_event(project_id, "info", f"已移除素材记录 {sha256[:8]}",
                     {"purge": purge, "file": removed_file, "index_deleted": inv.get("index_deleted")})
    return {
        "ok": True,
        "sha256": sha256,
        "purged": bool(purge),
        "removed_file": removed_file,
        "index_deleted": bool(inv.get("index_deleted")),
        "generation": int(inv.get("generation") or 0),
    }


@router.get("/{project_id}/events")
async def workspace_events(project_id: str, since: int = Query(default=0)) -> dict[str, Any]:
    """拉取工作区事件（**JSON，立即返回**）。

    旧实现只有 SSE 版本，普通 GET 会挂到客户端超时（实测 120s 挂死）。
    这里拆成两个端点：本端点返回数组，`/events/stream` 才是长连接。
    """
    _ws(project_id)
    batch = ws_mod.events(project_id, since=int(since or 0))
    return {
        "project_id": project_id,
        "events": batch,
        "last_seq": int(batch[-1]["seq"]) if batch else int(since or 0),
    }


@router.get("/{project_id}/events/stream")
async def workspace_events_stream(project_id: str,
                                  since: int = Query(default=0),
                                  request: Request = None) -> StreamingResponse:
    """SSE：和 pipeline trace 同构（seq 游标 + data: 帧）。仅在显式订阅时挂起。"""
    _ws(project_id)

    async def gen():
        cursor = int(since or 0)
        idle = 0
        while True:
            # BE-09（审计 PRD §5E P3）：客户端断开（页面关闭/切走）后协程继续
            # 空转写 keep-alive，永不退出。每轮检测断连提前结束。
            if request is not None and await request.is_disconnected():
                return
            batch = ws_mod.events(project_id, since=cursor)
            for ev in batch:
                cursor = ev["seq"]
                yield f"id: {cursor}\ndata: {json.dumps(ev, ensure_ascii=False)}\n\n"
                idle = 0
            if not batch:
                idle += 1
                if idle % 15 == 0:
                    # 发标准 data 帧 ping（EventSource.onmessage 会忽略 ": comment" 注释行，导致静默误报）
                    yield f"data: {json.dumps({'type': 'ping', 't': int(time.time())})}\n\n"
            await asyncio.sleep(1)

    return StreamingResponse(gen(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "Connection": "keep-alive", "X-Accel-Buffering": "no"})


def _check_file_allowed(raw: str) -> Path:
    """产物路径校验：必须存在，且落在允许的工作区根之内（不接受任意绝对路径）。"""
    if not str(raw or "").strip():
        raise HTTPException(status_code=400, detail="path 不能为空")
    try:
        p = Path(str(raw)).expanduser().resolve()
    except OSError:
        raise HTTPException(status_code=400, detail=f"路径非法: {raw}")
    for allowed in workspace_roots():
        try:
            p.relative_to(allowed)
            break
        except ValueError:
            continue
    else:
        allowed_txt = "、".join(str(r) for r in workspace_roots()) or "（无可用根）"
        raise HTTPException(
            status_code=403,
            detail=f"path 必须位于工作区内（{allowed_txt}），收到 {p}",
        )
    if not p.exists():
        raise HTTPException(status_code=404, detail=f"文件不存在: {p}")
    return p


_TEXT_SUFFIXES = {
    ".md", ".txt", ".json", ".jsonl", ".log", ".csv", ".yaml", ".yml",
    ".py", ".ts", ".tsx", ".js", ".html", ".css", ".srt", ".vtt", ".edl",
}
_MEDIA_TYPES = {
    ".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
    ".webp": "image/webp", ".gif": "image/gif",
    ".mp4": "video/mp4", ".webm": "video/webm", ".mov": "video/quicktime",
    ".mp3": "audio/mpeg", ".wav": "audio/wav", ".m4a": "audio/mp4",
}


@router.get("/artifact/file")
async def read_workspace_file(path: str = Query(...),
                             max_chars: int = Query(default=400000)) -> dict[str, Any]:
    """读取工作区内的**文本**产物（产物预览页用：报告 / 规划书 / 日志 / 时间线 json）。

    二进制（图片/音视频）不在这里返回：前端直接用 `/file/raw` 交给 <img>/<video>。
    """
    p = _check_file_allowed(path)
    suffix = p.suffix.lower()
    if suffix not in _TEXT_SUFFIXES:
        raise HTTPException(
            status_code=415,
            detail=f"不是文本文件（{suffix or '无扩展名'}）：用 /api/workspace/artifact/raw 或系统打开",
        )
    try:
        text = p.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        raise HTTPException(status_code=500, detail=f"读取失败: {exc}")
    truncated = len(text) > max_chars
    return {
        "path": str(p),
        "name": p.name,
        "size": p.stat().st_size,
        "suffix": suffix,
        "text": text[:max_chars],
        "truncated": truncated,
        "chars": len(text),
    }


@router.get("/artifact/raw")
async def raw_workspace_file(path: str = Query(...)):
    """原样返回工作区内的文件字节（图片/音视频预览用）。"""
    from fastapi.responses import FileResponse

    p = _check_file_allowed(path)
    suffix = p.suffix.lower()
    media_type = _MEDIA_TYPES.get(suffix, "application/octet-stream")
    return FileResponse(str(p), media_type=media_type, filename=p.name)


@router.post("/reveal")
async def reveal_workspace_path(payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
    """用**系统默认方式**打开一个工作区文件（前端 Ctrl/⌘ + 点击产物走这条）。

    为什么需要后端：浏览器只能下载或在自身里渲染，无法让 Windows 用默认程序打开
    `<盘符>:\...` 这种本地路径。这里做的是"交给操作系统"，因此必须严格校验路径在
    工作区内，并且只在有桌面会话时生效（失败如实返回，不假装已打开）。
    """
    p = _check_file_allowed(str(payload.get("path") or ""))
    import os
    import subprocess
    import sys

    def _open() -> None:
        if hasattr(os, "startfile"):
            os.startfile(str(p))          # type: ignore[attr-defined] — 仅 Windows
        elif sys.platform == "darwin":
            subprocess.Popen(["open", str(p)])
        else:
            subprocess.Popen(["xdg-open", str(p)])

    try:
        await asyncio.to_thread(_open)
    except Exception as exc:  # noqa: BLE001 — 打不开要如实说
        logger.warning("系统打开失败 %s: %s", p, exc)
        raise HTTPException(
            status_code=500,
            detail=f"系统打开失败：{type(exc).__name__}: {exc}（后端可能没有桌面会话）",
        )
    return {"opened": True, "path": str(p)}


__all__ = ["router"]


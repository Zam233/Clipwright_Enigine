"""项目管理 API — RESTful CRUD matching frontend Project contract."""

from __future__ import annotations

import asyncio
import io
import json
import threading
import zipfile
from pathlib import Path
from typing import Any, Optional

from fastapi import APIRouter, File, HTTPException, Query, Request, UploadFile
from fastapi.responses import StreamingResponse
from pydantic import BaseModel

from clipwright.authz import current_user_id, enforce_owner, filter_by_owner
from clipwright.config import logger
from clipwright.services.project_manager import ProjectManager
from clipwright.services.project_memory import (
    SECTIONS,
    append_entries,
    load_memory,
    memory_path,
    parse_memory,
    render_summary,
    save_memory,
)

router = APIRouter(prefix="/api/project", tags=["project"])
_manager = ProjectManager()


def _load_owned(request: Request, project_id: str) -> dict[str, Any]:
    """加载项目并校验所有权（P3-3B）。"""
    try:
        data = _manager.load(project_id)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    if data is None:
        raise HTTPException(status_code=404, detail=f"Project {project_id} not found")
    enforce_owner(request, data.get("owner_id"), "项目")
    return data


# ── Background thumbnail helper (fire-and-forget) ──

def _bg_thumbnail(project_id: str) -> None:
    """Regenerate thumbnail in a background thread.

    This is intentionally fire-and-forget: the PUT response returns
    immediately while the thumbnail is produced asynchronously.  Failures
    are logged but never surface to the caller.
    """
    try:
        _manager.regenerate_thumbnail(project_id)
    except Exception as exc:
        logger.warning("bg thumbnail failed for %s: %s", project_id, exc)


# ── Request models ──

class ProjectCreateRequest(BaseModel):
    name: str = ""
    timeline: Any = None
    persona_id: str | None = None
    plugin_id: str | None = None
    folder: str = ""
    tags: list[str] | None = None
    agent_state: Any = None


class ProjectUpdateRequest(BaseModel):
    name: str | None = None
    timeline: Any = None
    persona_id: str | None = None
    plugin_id: str | None = None
    folder: str | None = None
    tags: list[str] | None = None
    agent_state: Any = None  # 需求对话/简报/规划书/执行日志，随项目持久化
    expect_revision: int | None = None


class EditProposalCreateRequest(BaseModel):
    base_revision: int
    target_clip_ids: list[str]
    replacement: dict[str, Any]
    allow_fields: list[str] = ["asset", "source_window"]
    task_id: str = ""
    run_id: str = ""
    board_revision: int = 0
    policy_digest: str = ""


class EditProposalApplyRequest(BaseModel):
    base_revision: int
    idempotency_key: str


class EditProposalUndoRequest(BaseModel):
    current_revision: int
    idempotency_key: str


class RenameRequest(BaseModel):
    name: str


class FolderRequest(BaseModel):
    folder: str


class TagRequest(BaseModel):
    tag: str


class FolderRenameRequest(BaseModel):
    old: str
    new: str


class FolderDeleteRequest(BaseModel):
    name: str


class MemoryWriteRequest(BaseModel):
    """PUT 全量写入：整份 Markdown 覆盖（人工编辑用）。"""
    content: str = ""


class MemoryAppendRequest(BaseModel):
    """POST 追加：`{section: [text, ...]}` 或 `[[section, text], ...]`。"""
    entries: Any = None
    source: str = ""


# ── Routes ──

def _as_label(value: Any) -> str:
    """项目名/文件夹名必须是字符串。

    2026-10-31 实测：库里存在 `"name": {"name": "guard-smoke"}` 这种记录（早期脚本
    直接写盘留下的），前端 `{proj.name}` 把它当子节点渲染 → 整页崩在
    `Objects are not valid as a React child (found: object with keys {name})`。
    脏数据已经落盘了，读出来的时候必须在 API 边界收口：宁可显示 JSON 文本，也不让
    非字符串流到渲染层。
    """
    if isinstance(value, str):
        return value
    if value is None:
        return ""
    if isinstance(value, dict):
        for key in ("name", "title", "label", "text"):
            inner = value.get(key)
            if isinstance(inner, str) and inner:
                return inner
    if isinstance(value, (list, tuple)) and value:
        return _as_label(value[0])
    try:
        import json as _json
        return _json.dumps(value, ensure_ascii=False)
    except Exception:  # noqa: BLE001
        return str(value)


def _normalize_project_row(row: dict[str, Any]) -> dict[str, Any]:
    """把项目摘要里的展示字段收成字符串/字符串数组（只改出站，不改盘上数据）。"""
    if not isinstance(row, dict):
        return row
    out = dict(row)
    out["name"] = _as_label(row.get("name"))
    out["folder"] = _as_label(row.get("folder"))
    tags = row.get("tags")
    if isinstance(tags, list):
        out["tags"] = [_as_label(t) for t in tags if _as_label(t)]
    elif tags in (None, ""):
        out["tags"] = []
    else:
        out["tags"] = [_as_label(tags)]
    return out


@router.post("")
async def create_project(req: ProjectCreateRequest, request: Request) -> dict[str, Any]:
    """Create a new project (backend assigns id; P3-3B: 记录 owner_id)。

    轮 81：owner_id 随首次写入落盘（消灭二次写失败 → 无主项目 → 用户看不到
    自己项目的竞态窗口）。
    """
    uid = current_user_id(request)
    data = _manager.create(
        name=req.name,
        timeline=req.timeline,
        persona_id=req.persona_id,
        plugin_id=req.plugin_id,
        folder=req.folder,
        tags=req.tags,
        agent_state=req.agent_state,
        owner_id=uid or "",
    )
    # 审计
    from clipwright import audit
    audit.record("project_create", uid, {"project_id": data["id"], "name": data.get("name", "")})
    return data


@router.get("")
async def list_projects(
    request: Request,
    folder: str | None = Query(None),
    tag: str | None = Query(None),
    trash: bool = Query(False, description="A2: 列出回收站项目（仅软删除的）"),
) -> list[dict[str, Any]]:
    """List all projects, optionally filtered by folder/tag（P3-3B: 按 owner 过滤；A2: trash=1 仅列出回收站）。"""
    rows = _manager.list_projects(folder=folder, tag=tag, only_deleted=trash)
    return [_normalize_project_row(r) for r in filter_by_owner(request, rows)]


@router.post("/folders/rename")
async def rename_folder(req: FolderRenameRequest) -> dict[str, Any]:
    """Rename a folder label across all projects."""
    updated = _manager.rename_folder(req.old, req.new)
    return {"updated": updated}


@router.post("/folders/delete")
async def delete_folder(req: FolderDeleteRequest) -> dict[str, Any]:
    """Unfile all projects in a folder (clears folder field, never deletes projects)."""
    updated = _manager.delete_folder(req.name)
    return {"updated": updated}


@router.get("/{project_id}")
async def get_project(project_id: str, request: Request) -> dict[str, Any]:
    """Load a project by id（P3-3B: 校验所有权）。"""
    return _normalize_project_row(_load_owned(request, project_id))


@router.get("/{project_id}/termination")
async def get_project_termination(project_id: str, request: Request) -> dict[str, Any]:
    """读项目级终止策略（devplan 2026-11-02 §6/§7）。

    返回 `{policy, resolved, overridable}`：
    - `policy`    = 项目里显式写过的键（空 dict = 跟随全局）；
    - `resolved`  = 「项目 > 全局 > 默认」解析后的最终快照，前端可以直接展示"这一条
      片子实际按多少轮收口"；
    - `overridable` = 允许项目级覆盖的键名（前端据此渲染表单，不硬编码）。
    """
    _load_owned(request, project_id)  # P3-3B
    from clipwright.services import agent_policy as _policy

    resolved = _policy.resolve(project_id)
    return {
        "project_id": project_id,
        "policy": _policy.project_policy(project_id),
        "resolved": resolved.model_dump(),
        "overridable": list(_policy._OVERRIDABLE),
    }


@router.patch("/{project_id}/termination")
async def set_project_termination(project_id: str, request: Request) -> dict[str, Any]:
    """写项目级终止策略（只改 `agent_state.termination`，保留 agent_state 其它键）。

    body 里值为 `null` / `""` 表示**清除该键**（回退全局）。只接受白名单内的键，
    未知键直接 400 —— 项目配置不是任意配置的入口。
    """
    _load_owned(request, project_id)  # P3-3B
    from clipwright.services import agent_policy as _policy

    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        body = {}
    if not isinstance(body, dict):
        raise HTTPException(status_code=400, detail="请求体必须是 JSON 对象")
    patch = body.get("policy") if isinstance(body.get("policy"), dict) else body
    try:
        _policy.set_project_policy(project_id, dict(patch))
    except KeyError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return await get_project_termination(project_id, request)


@router.put("/{project_id}")
async def update_project(project_id: str, req: ProjectUpdateRequest, request: Request) -> dict[str, Any]:
    """Update an existing project.

    When the request includes a ``timeline`` (or any content change), a
    background thread regenerates the thumbnail asynchronously so the
    PUT response is never delayed by FFmpeg.
    """
    _load_owned(request, project_id)  # P3-3B
    update_data = req.model_dump(exclude_unset=True)
    # ── 时间线「谁最后写的」语义（2026-11-02 用户要求）────────────────────────
    # 编辑器保存时必须显式打上 `last_writer = "editor:<user>"`，否则 agent 的中间回写
    # 分辨不出"这份内容是它自己写的，还是用户手工改的"，只能靠片段数猜测（旧实现）。
    # 两种保存要分开处理：
    #   ① 内容与磁盘一致（只是自动保存/切换标签）→ 打 editor 标记但**保留** agent_sig，
    #      agent 后续还能继续增量回写（否则用户一开编辑器，时间轴就再也不更新了）；
    #   ② 内容真的变了（用户改过）→ 清掉 agent_sig，agent 中间回写就此停手，只等收尾全量。
    try:
        _incoming = update_data.get("timeline")
        if isinstance(_incoming, dict):
            from clipwright.authz import current_user_id
            from clipwright.services.task_project_sync import (
                LAST_WRITER_EDITOR, _signature, stamp_writer,
            )

            _cur = (_manager.load(project_id) or {}).get("timeline") or {}
            _same = _signature(_incoming) == _signature(_cur)
            _uid = current_user_id(request) or ""
            _writer = f"{LAST_WRITER_EDITOR}:{_uid}" if _uid else LAST_WRITER_EDITOR
            _stamped = stamp_writer(_incoming, _writer, sig=False)
            if _same:
                # 内容没变：指纹沿用磁盘上那份，agent 可以继续写
                _keep_sig = str((_cur.get("metadata") or {}).get("agent_sig") or "")
                if _keep_sig:
                    _stamped.setdefault("metadata", {})["agent_sig"] = _keep_sig
            else:
                _n_new = sum(len(t.get("clips") or []) for t in (_incoming.get("tracks") or []))
                _n_cur = sum(len(t.get("clips") or []) for t in (_cur.get("tracks") or []))
                logger.info(
                    "项目 %s 时间线由编辑器改写（last_writer=%s）：%d → %d 片段；"
                    "agent 的中间回写将从这里停手", project_id, _writer, _n_cur, _n_new,
                )
            update_data["timeline"] = _stamped
    except Exception as _cmp_err:  # noqa: BLE001 — 打标失败不影响保存
        logger.debug("时间线写入者打标失败 %s: %s", project_id, _cmp_err)
    expect_rev = update_data.pop("expect_revision", None)
    try:
        from clipwright.services.project_manager import ProjectRevisionConflict

        data = _manager.save(project_id, update_data, expect_revision=expect_rev)
    except ProjectRevisionConflict as exc:
        raise HTTPException(
            status_code=409,
            detail={
                "code": "revision_mismatch",
                "message": str(exc),
                "expected_revision": exc.expected_revision,
                "actual_revision": exc.actual_revision,
            },
        )
    except FileNotFoundError:
        raise HTTPException(status_code=404, detail=f"Project {project_id} not found")
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))

    # Fire-and-forget background thumbnail generation
    if "timeline" in update_data:
        threading.Thread(target=_bg_thumbnail, args=(project_id,), daemon=True).start()

    return data


@router.delete("/{project_id}")
async def delete_project(project_id: str, request: Request) -> dict[str, Any]:
    """Delete a project（P3-3B: 校验所有权）。"""
    _load_owned(request, project_id)
    try:
        ok = _manager.delete(project_id)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    if not ok:
        raise HTTPException(status_code=404, detail=f"Project {project_id} not found")
    # 审计
    from clipwright import audit
    audit.record("project_delete", current_user_id(request), {"project_id": project_id})
    return {"status": "deleted", "id": project_id}


# 回收站（软删除 / 恢复 / 永久删除）

@router.post("/{project_id}/trash")
async def trash_project(project_id: str, request: Request) -> dict[str, Any]:
    """移入回收站（软删除，可恢复）（A2 + P3-3B 校验所有权）。"""
    _load_owned(request, project_id)
    try:
        ok = _manager.soft_delete(project_id)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    if not ok:
        raise HTTPException(status_code=404, detail=f"Project {project_id} not found")
    from clipwright import audit
    audit.record("project_trash", current_user_id(request), {"project_id": project_id})
    return {"status": "trashed", "id": project_id}


@router.post("/{project_id}/restore")
async def restore_project(project_id: str, request: Request) -> dict[str, Any]:
    """从回收站恢复项目（A2 + P3-3B 校验所有权）。"""
    _load_owned(request, project_id)
    try:
        ok = _manager.restore(project_id)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    if not ok:
        raise HTTPException(status_code=404, detail=f"Project {project_id} not found")
    from clipwright import audit
    audit.record("project_restore", current_user_id(request), {"project_id": project_id})
    return {"status": "restored", "id": project_id}


@router.delete("/{project_id}/trash")
async def purge_project(project_id: str, request: Request) -> dict[str, Any]:
    """从回收站永久删除（A2 + P3-3B 校验所有权）。"""
    _load_owned(request, project_id)
    try:
        ok = _manager.delete(project_id)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    if not ok:
        raise HTTPException(status_code=404, detail=f"Project {project_id} not found")
    from clipwright import audit
    audit.record("project_purge", current_user_id(request), {"project_id": project_id})
    return {"status": "purged", "id": project_id}


@router.get("/{project_id}/archive")
async def archive_project(project_id: str, request: Request) -> StreamingResponse:
    """P8: 项目归档 zip 导出 — project.json + 时间线引用的本地媒体 + 成片。

    批6.5 修复：媒体重名消歧（旧实现同名互相覆盖）；project.json 写入
    archive_media_map 重映射表并在时间线内替换为归档相对路径（旧实现保留
    绝对路径，归档自不可恢复）；成片一并打包。
    """
    data = _load_owned(request, project_id)
    name = (data.get("name") or project_id).strip() or project_id

    buf = io.BytesIO()
    media_map: dict[str, str] = {}   # 原始绝对路径 → 归档内相对路径
    remap = {}                        # timeline 内 asset_id 替换表
    used_names: set[str] = set()

    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        # 1. 时间线引用的本地媒体（白名单校验 + 存在性 + 重名消歧）
        seen: set[str] = set()
        timeline = data.get("timeline") or {}
        for track in timeline.get("tracks", []):
            for clip in (track.get("clips") or []):
                path = (clip or {}).get("asset_id") or ""
                if not path or path in seen:
                    continue
                seen.add(path)
                p = Path(path)
                try:
                    from clipwright.security import assert_allowed_path
                    assert_allowed_path(p)
                except Exception:
                    continue  # 白名单外路径不入归档（防路径穿越）
                if not p.is_file():
                    continue
                stem = "".join(
                    c if (c.isalnum() or c in "._-") else "_" for c in p.stem
                )[:60] or "media"
                arc_name = f"{stem}{p.suffix.lower()}"
                k = 2
                while arc_name in used_names:  # 重名消歧
                    arc_name = f"{stem}_{k}{p.suffix.lower()}"
                    k += 1
                used_names.add(arc_name)
                arc = f"{project_id}/media/{arc_name}"
                # 媒体文件 ZIP_STORED（MP4/JPG 压缩无收益纯烧 CPU）
                zi = zipfile.ZipInfo(arc)
                zi.compress_type = zipfile.ZIP_STORED
                zi.external_attr = 0o644 << 16
                with open(p, "rb") as mf:
                    zf.writestr(zi, mf.read())
                media_map[path] = f"media/{arc_name}"
                remap[path] = f"media/{arc_name}"
        # 2. 成片（agent_state.output_path 指向的渲染产物）
        output_path = ((data.get("agent_state") or {}) if isinstance(data.get("agent_state"), dict) else {}).get("output_path", "")
        if output_path:
            op = Path(output_path)
            try:
                from clipwright.security import assert_allowed_path
                assert_allowed_path(op)
            except Exception:
                op = None
            if op and op.is_file():
                arc = f"{project_id}/renders/{op.name}"
                zf.write(op, arcname=arc)
                media_map[output_path] = f"renders/{op.name}"
        # 3. project.json——时间线内 asset_id 已替换为归档相对路径，
        #    并附 archive_media_map 供导入还原
        def _remap_paths(obj):
            if isinstance(obj, dict):
                return {
                    k: (_remap_paths(v) if k != "asset_id" else remap.get(v, v))
                    for k, v in obj.items()
                }
            if isinstance(obj, list):
                return [_remap_paths(v) for v in obj]
            return obj
        exported = _remap_paths(data)
        exported["archive_media_map"] = media_map
        exported["archive_format"] = "clipwright-v1"
        zf.writestr(f"{project_id}/project.json",
                    json.dumps(exported, ensure_ascii=False, default=str, indent=2))
        # 4. V8：项目决策记忆 `memory.md`（有才打包，无则跳过）
        mem = load_memory(_project_dir_of(project_id))
        if not mem.is_empty():
            zf.writestr(f"{project_id}/memory.md", mem.to_markdown())

    buf.seek(0)
    from urllib.parse import quote
    safe_name = "".join(c for c in name if c.isalnum() or c in "-_.")[:60] or "project"
    # RFC 5987: 文件名用 UTF-8 百分号编码，避免 CJK 在 latin-1 header 中报错
    return StreamingResponse(
        buf,
        media_type="application/zip",
        headers={
            "Content-Disposition":
                f"attachment; filename=\"project.zip\"; filename*=UTF-8''{quote(safe_name + '.zip')}",
        },
    )


@router.post("/import-archive")
async def import_archive(request: Request, file: UploadFile = File(...)) -> dict[str, Any]:
    """批6.5：导入项目归档 zip — 解包媒体到 PluginData/archives/<新id>/，
    按 archive_media_map 还原时间线 asset_id，重建项目。"""
    import uuid as _uuid

    # file.size 预检（旧实现先全量 read 再检查 → 2GB 上传也先吃满内存）
    if file.size and file.size > 500 * 1024 * 1024:
        raise HTTPException(status_code=413, detail="归档过大（上限 500MB）")
    try:
        zf = zipfile.ZipFile(file.file)
    except zipfile.BadZipFile:
        raise HTTPException(status_code=400, detail="非法的 zip 归档")
    names = zf.namelist()
    # 防 zip slip：拒绝绝对路径与 ..
    for n in names:
        pn = Path(n)
        if pn.is_absolute() or ".." in pn.parts:
            raise HTTPException(status_code=400, detail="归档内含不安全路径")
    pj_name = next((n for n in names if n.endswith("project.json")), None)
    if not pj_name:
        raise HTTPException(status_code=400, detail="归档缺少 project.json")
    try:
        data = json.loads(zf.read(pj_name))
    except Exception:
        raise HTTPException(status_code=400, detail="project.json 解析失败")
    if not isinstance(data, dict):
        raise HTTPException(status_code=400, detail="project.json 结构非法")

    new_id = f"proj_{_uuid.uuid4().hex[:12]}"
    media_root = Path("PluginData") / "archives" / new_id
    media_map = data.get("archive_media_map") or {}
    # 解包媒体
    # 解压炸弹防护——累计解压大小上限 2GB
    import shutil
    total_uncompressed = sum(i.file_size for i in zf.infolist())
    if total_uncompressed > 2 * 1024 * 1024 * 1024:
        raise HTTPException(status_code=413, detail="归档解压后过大（上限 2GB）")
    for orig, arc_rel in media_map.items():
        arc_path = f"{Path(pj_name).parent.as_posix()}/{arc_rel}"
        if arc_path not in names:
            continue
        # 路径穿越防护：解析后必须仍在 media_root 内
        dest = (media_root / arc_rel).resolve()
        if not dest.is_relative_to(media_root.resolve()):
            continue
        dest.parent.mkdir(parents=True, exist_ok=True)
        # 流式解包（1MB 块，不再全量读入内存）
        with zf.open(arc_path) as src_f, open(dest, "wb") as dst_f:
            shutil.copyfileobj(src_f, dst_f, length=1024 * 1024)
    # 时间线 asset_id 重映射到解包后的本地路径（导出时已是 media/... 相对路径）
    def _local_asset(v):
        s = str(v or "")
        if s.startswith("media/"):
            cand = media_root / s
            if cand.exists():
                return str(cand)
        return v

    def _remap(obj):
        if isinstance(obj, dict):
            return {k: (_local_asset(v) if k == "asset_id" else _remap(v))
                    for k, v in obj.items()}
        if isinstance(obj, list):
            return [_remap(v) for v in obj]
        return obj
    data.pop("archive_media_map", None)
    data.pop("archive_format", None)
    exported_tl = _remap(data.get("timeline"))

    pm = _manager
    created = pm.create(
        name=str(data.get("name") or "导入项目")[:80],
        timeline=exported_tl,
        persona_id=data.get("persona_id"),
        plugin_id=data.get("plugin_id"),
        agent_state=data.get("agent_state"),
    )
    from clipwright import audit
    audit.record("project_import", current_user_id(request),
                 {"project_id": created.get("id")})
    # V8：归档里带了 `memory.md` 就一并还原（决策记忆不该在归档往返中丢失）
    mem_name = next((n for n in names if n.endswith("memory.md")), None)
    memory_restored = False
    if mem_name:
        try:
            restored = parse_memory(zf.read(mem_name).decode("utf-8"))
            if not restored.is_empty():
                save_memory(_project_dir_of(created.get("id") or ""), restored)
                memory_restored = True
        except Exception as exc:  # 记忆还原失败不影响项目导入本身
            logger.warning("归档记忆还原失败: %s", exc)
    return {"status": "imported", "id": created.get("id"),
            "name": created.get("name"), "media_count": len(media_map),
            "memory_restored": memory_restored}


@router.post("/{project_id}/duplicate")
async def duplicate_project(project_id: str, request: Request) -> dict[str, Any]:
    """Deep-copy a project with a new id（P3-3B: 校验所有权，副本归属当前用户）。"""
    _load_owned(request, project_id)
    owner_id = current_user_id(request)
    try:
        dup = _manager.duplicate(project_id)
        # BE-08（审计 PRD §5E P2）：owner 补写失败不能 `except Exception: pass`
        # ——那会返回一个**无主副本**，任何人都可能接管/访问它。
        # 账号系统已剥离（2026-11-08），owner_id 恒为 None：没有归属可写，
        # 也没有"无主"风险，直接返回副本即可。若未来恢复多用户，这里的
        # save 失败必须回滚/删除副本并返回 500，而不是静默吞掉。
        dup_id = str(dup.get("id") or "")
        if owner_id and dup_id:
            try:
                _manager.save(dup_id, {"owner_id": owner_id})
            except Exception as exc:
                logger.error("副本 owner 写失败，回滚删除无主副本 %s: %s", dup_id, exc)
                try:
                    _manager.delete(dup_id)
                except Exception:  # noqa: BLE001 — 删除失败时至少不让它悄悄漏出去
                    logger.error("无主副本回滚删除失败 %s（需人工清理）", dup_id)
                raise HTTPException(status_code=500, detail="副本归属写入失败，已回滚") from exc
        return dup
    except HTTPException:
        raise
    except FileNotFoundError:
        raise HTTPException(status_code=404, detail=f"Project {project_id} not found")
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.patch("/{project_id}/rename")
async def rename_project(project_id: str, req: RenameRequest, request: Request) -> dict[str, Any]:
    """Rename a project（P3-3B）。"""
    _load_owned(request, project_id)
    try:
        return _manager.rename(project_id, req.name)
    except FileNotFoundError:
        raise HTTPException(status_code=404, detail=f"Project {project_id} not found")
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.patch("/{project_id}/folder")
async def set_folder(project_id: str, req: FolderRequest, request: Request) -> dict[str, Any]:
    """Set project folder（P3-3B）。"""
    _load_owned(request, project_id)
    try:
        return _manager.set_folder(project_id, req.folder)
    except FileNotFoundError:
        raise HTTPException(status_code=404, detail=f"Project {project_id} not found")
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.post("/{project_id}/tags")
async def add_tag(project_id: str, req: TagRequest, request: Request) -> dict[str, Any]:
    """Add a tag to a project（P3-3B）。"""
    _load_owned(request, project_id)
    try:
        return _manager.add_tag(project_id, req.tag)
    except FileNotFoundError:
        raise HTTPException(status_code=404, detail=f"Project {project_id} not found")
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.delete("/{project_id}/tags/{tag}")
async def remove_tag(project_id: str, tag: str, request: Request) -> dict[str, Any]:
    """Remove a tag from a project（P3-3B）。"""
    _load_owned(request, project_id)
    try:
        return _manager.remove_tag(project_id, tag)
    except FileNotFoundError:
        raise HTTPException(status_code=404, detail=f"Project {project_id} not found")
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.get("/{project_id}/thumbnail")
async def get_thumbnail(project_id: str, request: Request, force: bool = Query(False)):
    """Get project thumbnail image.

    When *force* is ``True`` the thumbnail is regenerated even if it is
    already up-to-date (stale-aware check is skipped).
    """
    import os
    from pathlib import Path
    from fastapi.responses import FileResponse

    data = _load_owned(request, project_id)  # P3-3B

    thumb_path = data.get("thumbnail")
    if thumb_path and Path(thumb_path).exists() and not force:
        return FileResponse(thumb_path, media_type="image/jpeg")

    # Try to generate (or regenerate when force=True)
    # BE-09（审计 PRD §5E P3）：regenerate_thumbnail 内部跑 ffmpeg 是同步阻塞调用，
    # 旧实现在 async 端点里直接调 → 事件循环被卡住，所有并发请求排队。
    # 挪到线程池执行。
    result = await asyncio.to_thread(_manager.regenerate_thumbnail, project_id, force=force)
    if result and Path(result).exists():
        return FileResponse(result, media_type="image/jpeg")

    raise HTTPException(status_code=404, detail="No thumbnail available")


# ── V8：项目决策记忆 `memory.md` 四段式 ──

def _project_dir_of(project_id: str) -> Path:
    """项目目录（`project.json` / `memory.md` 同级的目录）。"""
    return _manager.project_dir(project_id)


def _memory_payload(memory, project_id: str) -> dict[str, Any]:
    return {
        "project_id": project_id,
        "path": str(memory_path(_project_dir_of(project_id))),
        "sections": {s: [e.text for e in (memory.entries.get(s) or [])] for s in SECTIONS},
        "entries": {
            s: [{"text": e.text, "at": e.at, "source": e.source} for e in (memory.entries.get(s) or [])]
            for s in SECTIONS
        },
        "count": memory.count(),
        "empty": memory.is_empty(),
        "markdown": memory.to_markdown(),
    }


@router.get("/{project_id}/memory")
async def get_project_memory(project_id: str, request: Request) -> dict[str, Any]:
    """读取项目决策记忆（四段式 `memory.md`）。

    文件不存在时返回空记忆而不是 404 —— 新项目本来就没有记忆，前端不必特判。
    """
    _load_owned(request, project_id)  # P3-3B
    memory = load_memory(_project_dir_of(project_id))
    return _memory_payload(memory, project_id)


@router.put("/{project_id}/memory")
async def put_project_memory(
    project_id: str, req: MemoryWriteRequest, request: Request
) -> dict[str, Any]:
    """全量覆盖项目记忆（人工编辑 `memory.md` 后保存）。"""
    _load_owned(request, project_id)  # P3-3B
    memory = parse_memory(req.content)
    save_memory(_project_dir_of(project_id), memory)
    return _memory_payload(memory, project_id)


@router.post("/{project_id}/memory/append")
async def append_project_memory(
    project_id: str, req: MemoryAppendRequest, request: Request
) -> dict[str, Any]:
    """向项目记忆追加条目（Agent 收尾/关键决策时记账；不做覆盖，保住人工编辑）。"""
    _load_owned(request, project_id)  # P3-3B
    raw = req.entries
    if isinstance(raw, dict):
        items: list[tuple[str, str]] = []
        for section, texts in raw.items():
            # 注意：字符串可迭代，不特判会把 "竖屏科普" 拆成单字条目
            if isinstance(texts, str):
                items.append((section, texts))
            else:
                items.extend((section, str(t)) for t in texts)
    elif isinstance(raw, (list, tuple)):
        items = []
        for item in raw:
            if isinstance(item, (list, tuple)) and len(item) >= 2:
                items.append((str(item[0]), str(item[1])))
    else:
        raise HTTPException(status_code=400, detail="entries 必须是 {段名: [文本]} 或 [[段名, 文本]]")
    if not items:
        raise HTTPException(status_code=400, detail="entries 不能为空")
    try:
        memory = append_entries(_project_dir_of(project_id), items, source=req.source)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return _memory_payload(memory, project_id)


@router.get("/{project_id}/memory/summary")
async def get_project_memory_summary(
    project_id: str, request: Request, limit: int = Query(5, ge=1, le=50)
) -> dict[str, Any]:
    """紧凑摘要（喂给 LLM 的形态）；空记忆返回空串。"""
    _load_owned(request, project_id)  # P3-3B
    memory = load_memory(_project_dir_of(project_id))
    return {
        "project_id": project_id,
        "count": memory.count(),
        "summary": render_summary(memory, limit=limit),
    }


# ── M4-02: 局部修改提案、幂等应用、取消与稳定版本撤销 ──────────────


@router.post("/{project_id}/edit-proposals")
async def create_edit_proposal(
    project_id: str, req: EditProposalCreateRequest, request: Request
) -> dict[str, Any]:
    """创建局部剪辑修改提案并计算差异与冲突（不改动原项目时间线）。"""
    _load_owned(request, project_id)
    from clipwright.services import edit_proposals as ep

    try:
        return ep.create_proposal(
            _manager,
            project_id,
            base_revision=req.base_revision,
            target_clip_ids=req.target_clip_ids,
            replacement=req.replacement,
            allow_fields=req.allow_fields,
            task_id=req.task_id,
            run_id=req.run_id,
            board_revision=req.board_revision,
            policy_digest=req.policy_digest,
        )
    except ep.ProposalError as exc:
        raise HTTPException(
            status_code=exc.status_code,
            detail={"code": exc.code, "message": exc.message, **exc.extra},
        )


@router.post("/{project_id}/edit-proposals/{proposal_id}/apply")
async def apply_edit_proposal(
    project_id: str, proposal_id: str, req: EditProposalApplyRequest, request: Request
) -> dict[str, Any]:
    """幂等应用局部修改提案（严格校验修订号、锁与依赖摘要）。"""
    _load_owned(request, project_id)
    from clipwright.services import edit_proposals as ep

    try:
        return ep.apply_proposal(
            _manager,
            project_id,
            proposal_id,
            base_revision=req.base_revision,
            idempotency_key=req.idempotency_key,
        )
    except ep.ProposalError as exc:
        raise HTTPException(
            status_code=exc.status_code,
            detail={"code": exc.code, "message": exc.message, **exc.extra},
        )


@router.post("/{project_id}/edit-proposals/{proposal_id}/cancel")
async def cancel_edit_proposal(
    project_id: str, proposal_id: str, request: Request
) -> dict[str, Any]:
    """幂等取消待应用提案（不改项目时间线）。"""
    _load_owned(request, project_id)
    from clipwright.services import edit_proposals as ep

    try:
        return ep.cancel_proposal(_manager, project_id, proposal_id)
    except ep.ProposalError as exc:
        raise HTTPException(
            status_code=exc.status_code,
            detail={"code": exc.code, "message": exc.message, **exc.extra},
        )


@router.post("/{project_id}/edit-proposals/{proposal_id}/undo")
async def undo_edit_proposal(
    project_id: str, proposal_id: str, req: EditProposalUndoRequest, request: Request
) -> dict[str, Any]:
    """按稳定 pre_apply_version_id 撤销提案；存在后续手改则返回 409 保留新稿。"""
    _load_owned(request, project_id)
    from clipwright.services import edit_proposals as ep

    try:
        return ep.undo_proposal(
            _manager,
            project_id,
            proposal_id,
            current_revision=req.current_revision,
            idempotency_key=req.idempotency_key,
        )
    except ep.ProposalError as exc:
        raise HTTPException(
            status_code=exc.status_code,
            detail={"code": exc.code, "message": exc.message, **exc.extra},
        )

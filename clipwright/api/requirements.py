"""需求工作台 API — 对话式创作方案 + 规划书 + SSE 流式。"""

from __future__ import annotations

import asyncio
import json
import time
from typing import Any, Optional

from fastapi import APIRouter, HTTPException, Request, UploadFile, File, Form
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

from clipwright.config import logger, settings
from clipwright.services.requirements_service import RequirementsService

router = APIRouter(prefix="/api/requirements", tags=["requirements"])

_service = RequirementsService()


# ── 请求模型 ──────────────────────────────────

# 需求会话归属表（对齐管线 _pipeline_owners 机制）
_session_owners: dict[str, str] = {}

# P3-13: proceed 幂等统一到共享存储（与 /pipeline/run-async 共用键空间）
from clipwright.services import idempotency as _idem


def _proceed_idem_hit(key: str, running: dict, tasks: dict) -> Optional[str]:
    """轮70（D10）：proceed 幂等命中——目标仍在运行/排队则返回既有 id。

    `agent_mode=on` 时目标可能是**任务**（`task_*`）而不是管线：任务只登记在
    `api.task._RUNNING` 里，不进 `_running_pipelines`/`_pipeline_tasks`。旧实现只查后两张表，
    于是双击 proceed 会各建一个 Task、双倍扣费（审计 P1-1）。这里补查任务表。
    """
    pid = _idem.lookup(key)
    if not pid:
        return None
    if pid in running or pid in tasks:
        return pid
    if pid.startswith("task_"):
        try:
            from clipwright.api.task import _RUNNING as _TASK_RUNNING

            if pid in _TASK_RUNNING:
                return pid
        except Exception:  # noqa: BLE001 — 任务表不可用不影响老路径
            return None
    return None


def _require_session_owner(request: Request, session_id: str) -> None:
    """jwt 模式下校验会话所有权；无主记录放行（兼容 off 模式与历史会话）。"""
    from clipwright.authz import current_user_id, is_admin

    uid = current_user_id(request)
    if uid is None or is_admin(request):
        return
    if _session_owners.get(session_id) not in (uid, None):
        raise HTTPException(status_code=403, detail=f"无权访问会话 {session_id}")


class InitRequest(BaseModel):
    topic: str = ""
    persona_id: str = ""
    category_plugin_id: str = ""
    script_text: str = ""
    audio_duration_sec: float = 0
    extra: dict[str, Any] = {}
    # #13：主输入框复合内容原文 + 原素材引用（asset_id/path/role），均由模型解构后归档
    intake_text: str = ""
    source_assets: list[dict[str, Any]] = Field(default_factory=list)
    tts_preference: dict[str, Any] = Field(default_factory=dict)


class HarnessStartRequest(BaseModel):
    """2026-12-16 真 Harness 入口：点击「发送」后直接建会话并唤醒主 Agent 自主识别与决策。"""
    project_id: str
    intake_text: str = ""
    source_assets: list[dict[str, Any]] = Field(default_factory=list)
    tts_preference: dict[str, Any] = Field(default_factory=dict)
    category_plugin_id: str = ""
    persona_id: str = "default"
    material_source_ids: list[str] = Field(default_factory=list)
    workspace_name: str = ""


from clipwright.schema.visual_comment import (
    VisualComment,
    VisualCommentBatchRequest,
    VisualCommentPatchRequest,
)
from clipwright.services import visual_comment_service as _vc_service


class ChatRequest(BaseModel):
    session_id: str
    message: str
    # 发起对话所在的编辑器项目（可为空）。续跑主 agent 时用它定位工作区，
    # 否则会退回用 session_id 建一个**新的**工作区，docs/ 与成片都对不上。
    project_id: str = ""
    # M1-BE-2：预览画布框选批注列表（可选）
    visual_comments: list[VisualComment] = Field(default_factory=list)
    # M1/M3：随消息附带的已持久化工作区素材相对路径（可选）
    attached_material_paths: list[str] = Field(default_factory=list)
    # R4-BE-1（#5）：用户在 Copilot 输入栏通过 @幕/@片段/@轨道 显式引用的上下文实体
    context_refs: list[dict[str, Any]] = Field(default_factory=list)
    # #13：复合内容原文 + 原素材引用（可选）
    intake_text: str = ""
    source_assets: list[dict[str, Any]] = Field(default_factory=list)


class EditRequest(BaseModel):
    session_id: str
    message: str
    timeline: dict[str, Any] = {}
    selected_clip_ids: list[str] = []
    # PRD W3：与 /intent 同源的选区快照；/edit 是降级路径，同样应带上它，
    # 否则降级后模型看不到"用户在改哪几个片段"
    selection_summary: str = ""
    selection_truncated: bool = False
    # 区域级返工 — 编辑范围（秒）；提供时仅返回/改写该时间窗内的片段
    region_start_sec: float | None = None
    region_end_sec: float | None = None


#: 选区上限（PRD W3.1）：超过这个数的"选中"多半是误操作（全选/Ctrl+A），
#: 逐条喂给模型既贵又没有意义；前端也会先截断，后端这里是**权威上限**。
MAX_SELECTED_CLIPS = 20
#: 选区摘要字符上限（PRD W3.1）：按行组织的 clip 摘要，超了截断并标记 truncated。
MAX_SELECTION_SUMMARY_CHARS = 8000


class IntentRequest(BaseModel):
    """R6：自然语言指令 → 意图 → 落位预览（**不修改时间线**）。"""
    message: str
    timeline: dict[str, Any] = {}
    selected_clip_ids: list[str] = []
    # PRD W3：选区快照。前端在"发送那一刻"冻结，服务端用它做子集校验 +
    # 作为模型可见的确定性上下文（不再依赖自然语言标签）。
    selection_summary: str = ""
    selection_truncated: bool = False
    region_start_sec: float | None = None
    region_end_sec: float | None = None
    project_id: str = ""


class IntentApplyRequest(IntentRequest):
    """R7：意图 → 补丁 → dry-run（可选执行）。继承 `/intent` 的入参，多三项。"""
    apply: bool = False
    answers: dict[str, str] = {}
    intent_raw: dict[str, Any] = {}


class ProceedRequest(BaseModel):
    session_id: str
    persona_id: str = ""
    category_plugin_id: str = ""
    extra_params: dict[str, Any] = {}
    # 修复：管线完成后把 final_timeline 保存到该项目（防止内存结果 60s 清理后丢失）
    project_id: str = ""
    # beat-sync 开关与 BPM——EditAgent 读取 cut_on_beat/bpm（卡点剪辑），
    # 但此前全仓无任何写入方，功能永久禁用
    cut_on_beat: bool = False
    beat_bpm: float = Field(default=0, ge=0, le=300)
    # #13：入口复合文本与口播原片/素材引用（原样透传到任务上下文/黑板）
    intake_text: str = ""
    source_assets: list[dict[str, Any]] = Field(default_factory=list)
    tts_preference: dict[str, Any] = Field(default_factory=dict)


# ── API 端点 ─────────────────────────────────

@router.post("/init")
async def init_session(req: InitRequest, request: Request) -> dict:
    """初始化需求对话会话。"""
    user_inputs = {
        "topic": req.topic,
        "persona_id": req.persona_id,
        "category_plugin_id": req.category_plugin_id,
        "script_text": req.script_text,
        "audio_duration_sec": req.audio_duration_sec,
        **req.extra,
    }
    # #13：主输入框复合输入 + 原素材引用 → 模型解构（保留原文）
    if req.intake_text.strip() or req.source_assets:
        try:
            intake = await _service.parse_intake(req.intake_text, req.source_assets)
        except Exception as _intake_err:  # noqa: BLE001 — 解析失败不阻断建会话
            logger.warning("复合输入解构失败（保留原文）: %s", _intake_err)
            intake = {
                "raw": req.intake_text, "parsed": {}, "source_assets": req.source_assets,
                "parse_status": "failed", "error": str(_intake_err)[:300],
            }
        user_inputs["intake"] = intake
        user_inputs["intake_text"] = req.intake_text
        user_inputs["source_assets"] = req.source_assets
        parsed = intake.get("parsed") if isinstance(intake.get("parsed"), dict) else {}
        if not str(user_inputs.get("topic") or "").strip() and parsed.get("topic"):
            user_inputs["topic"] = str(parsed["topic"])
        if not str(user_inputs.get("script_text") or "").strip() and parsed.get("script"):
            user_inputs["script_text"] = str(parsed["script"])
    session = await asyncio.to_thread(_service.create_session, user_inputs)
    # 登记会话归属（jwt 模式下其余端点据此校验）
    from clipwright.authz import current_user_id
    _session_owners[session.get("session_id", "")] = current_user_id(request) or ""
    # 轮72：归属表上限——会话本身有 TTL，此处防长进程无限增长
    # （被淘汰的会话在 _require_session_owner 中与未知会话同语义：放行）
    if len(_session_owners) > 500:
        for _k in list(_session_owners)[: len(_session_owners) - 500]:
            _session_owners.pop(_k, None)
    return session


@router.post("/harness-start")
async def harness_start_session(req: HarnessStartRequest, request: Request) -> dict:
    """真 Harness 首轮启动：点击「发送」后立即创建会话并唤醒主 Agent 自主识别素材与口播。"""
    try:
        res = await _service.start_harness_session(
            project_id=req.project_id,
            intake_text=req.intake_text,
            source_assets=list(req.source_assets),
            tts_preference=dict(req.tts_preference),
            category_plugin_id=req.category_plugin_id,
            persona_id=req.persona_id,
            material_source_ids=list(req.material_source_ids),
            workspace_name=req.workspace_name,
            request=request,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    from clipwright.authz import current_user_id

    _session_owners[res.get("session_id", "")] = current_user_id(request) or ""
    if len(_session_owners) > 500:
        for _k in list(_session_owners)[: len(_session_owners) - 500]:
            _session_owners.pop(_k, None)
    return res


@router.post("/edit")
async def edit_timeline(req: EditRequest, request: Request) -> dict:
    _require_session_owner(request, req.session_id)
    """时间线编辑：按选中素材 + 自然语言指令，三路分发（换素材 / 重做动画 / 数值调整）。

    整体用 wait_for 兜底：即使底层 Agent/LLM 意外卡死，也保证在时限内返回可重试错误。
    """
    EDIT_HARD_TIMEOUT = 0  # 0 = 不设超时（必须走 timeouts.wait_or_run，不能直接给 wait_for）
    # PRD W3.2：降级路径也要过同一套选区校验（上限 20 / 必须是本时间线里的片段）。
    # `/edit` 的 timeline 是宽松 dict，这里只抽 clip id 集合做校验，不做模型校验。
    _validate_selection(req, _ids_of_timeline_dict(req.timeline))
    try:
        from clipwright.services.timeouts import wait_or_run

        result = await wait_or_run(
            _service.edit_timeline(
                req.session_id, req.message, req.timeline, req.selected_clip_ids,
                region_start_sec=req.region_start_sec,
                region_end_sec=req.region_end_sec,
            ),
            EDIT_HARD_TIMEOUT,
        )
        if "error" in result:
            raise HTTPException(status_code=404, detail=result["error"])
        return result
    except asyncio.TimeoutError:
        logger.error(
            "时间线编辑处理超时（>%ss），会话 %s 可能卡死", EDIT_HARD_TIMEOUT, req.session_id
        )
        raise HTTPException(status_code=504, detail="处理超时，请稍后重试")
    except HTTPException:
        raise
    except Exception as e:
        logger.exception("Timeline edit error: %s", e)
        raise HTTPException(status_code=500, detail="时间线编辑失败，请稍后重试")


class _ClipIds:
    """只携带 clip id 集合的轻量时间线视图（给 `/edit` 的宽松 dict 用）。"""
    def __init__(self, ids: list[str]) -> None:
        self.tracks = [type("_T", (), {"clips": [type("_C", (), {"id": i})() for i in ids]})()]


def _ids_of_timeline_dict(timeline: Any) -> _ClipIds:
    ids: list[str] = []
    for track in ((timeline or {}).get("tracks") or []):
        if not isinstance(track, dict):
            continue
        for clip in (track.get("clips") or []):
            if isinstance(clip, dict) and clip.get("id"):
                ids.append(str(clip["id"]))
    return _ClipIds(ids)

def _validate_selection(req: Any, timeline: Any) -> None:
    """选区快照的服务端校验（PRD W3.2）。

    为什么必须在这里校验而不是信前端：
    - **跨项目**：前端可能带着上一个项目/上一个版本的 clip id，模型照着改会改到不存在的片段；
    - **超过上限**：全选把几十个片段塞进提示词，既贵又让模型抓不到重点。
    子集校验的判据是"这些 id 必须在本次提交的 timeline 里真实存在"——客户端时间线就是
    用户眼前那份，对不上说明快照过期，应当让用户重选而不是猜。
    """
    ids = list(getattr(req, "selected_clip_ids", []) or [])
    if len(ids) > MAX_SELECTED_CLIPS:
        raise HTTPException(
            status_code=400,
            detail=f"一次最多选择 {MAX_SELECTED_CLIPS} 个片段（当前 {len(ids)} 个），请缩小选区")
    if not ids:
        return
    known: set[str] = set()
    for track in getattr(timeline, "tracks", []) or []:
        for clip in getattr(track, "clips", []) or []:
            cid = str(getattr(clip, "id", "") or "")
            if cid:
                known.add(cid)
    missing = [cid for cid in ids if cid not in known]
    if missing:
        raise HTTPException(
            status_code=400,
            detail=("选区里有 {} 个片段不在当前时间线中（可能已删除或来自其它项目）：{}"
                    .format(len(missing), ", ".join(missing[:5]))))

@router.post("/{session_id}/intent")
async def preview_intent(session_id: str, req: IntentRequest, request: Request) -> dict:
    """R6：把一句自然语言指令解析成**剪辑意图**并落位到具体片段（预览，不修改时间线）。

    返回：`intent`（人话总结）、`resolution`（影响的片段 + 预览清单）、
    `questions`（必须由用户拍板的问题，带具体选项）、`problems`（校验错误/警告）、
    `blocked`（有硬错误时为 True，此时不落位——幻觉操作在这里被拦住）。

    前端"意图确认卡"直接渲染本响应；确认后的执行在 R7 的 apply 通路。
    """
    _require_session_owner(request, session_id)
    from clipwright.schema.timeline import Timeline
    from clipwright.services.intent_resolver import preview_intent as _preview

    try:
        timeline = Timeline.model_validate(req.timeline) if req.timeline else Timeline(id="empty")
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"时间线数据非法: {str(exc)[:120]}")
    _validate_selection(req, timeline)
    region = ((req.region_start_sec, req.region_end_sec)
              if req.region_start_sec is not None and req.region_end_sec is not None else None)
    try:
        result = await asyncio.wait_for(
            _preview(
                req.message, timeline=timeline, session_id=session_id,
                selected_clip_ids=req.selected_clip_ids, region=region,
                project_id=req.project_id or None,
                llm=getattr(_service, "_llm", None),
            ),
            timeout=1800,
        )
    except asyncio.TimeoutError:
        raise HTTPException(status_code=504, detail="意图解析超时，请简化指令后重试")
    except Exception as exc:
        logger.exception("意图预览失败: %s", exc)
        raise HTTPException(status_code=500, detail="意图解析失败")
    return {"session_id": session_id, **result}


@router.post("/{session_id}/intent/apply")
async def apply_intent(session_id: str, req: IntentApplyRequest, request: Request) -> dict:
    """R7：把意图**编译成时间线补丁**，dry-run 校验后（可选）真正执行。

    与 `/intent` 的关系：`/intent` 负责"说清要干什么"（只读预览），本端点负责"干"。
    `apply=false`（默认）时返回补丁 + dry-run 报告，**不修改时间线**；
    `apply=true` 时只有 dry-run 无硬错误才执行，并在响应里回传新的 `timeline`。

    `answers` 是用户在确认卡上做的选择（`{问题码: 选项值}`），会回填进意图；
    `intent_raw` 可传入 `/intent` 已解析过的意图，保证"执行的就是用户确认的那份"，
    避免同一句话被解析两次得出不同结果。

    响应：`patch`（补丁明细）、`report`（dry-run：预览文案 + 前后片段数/时长 + 问题）、
    `applied`（是否真的落了）、`blocked`（有硬错误或仍有未答问题）、`timeline`（仅 applied 时）。
    """
    _require_session_owner(request, session_id)
    from clipwright.schema.timeline import Timeline
    from clipwright.services.intent_apply import plan_validate_apply

    try:
        timeline = Timeline.model_validate(req.timeline) if req.timeline else Timeline(id="empty")
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"时间线数据非法: {str(exc)[:120]}")
    # 与 /intent 同一套校验：确认执行的这次请求也必须过子集/上限检查
    _validate_selection(req, timeline)
    region = ((req.region_start_sec, req.region_end_sec)
              if req.region_start_sec is not None and req.region_end_sec is not None else None)
    try:
        result = await asyncio.wait_for(
            plan_validate_apply(
                req.message, timeline=timeline, session_id=session_id,
                selected_clip_ids=req.selected_clip_ids, region=region,
                project_id=req.project_id or None,
                answers=req.answers, intent_raw=req.intent_raw or None,
                llm=getattr(_service, "_llm", None), apply=req.apply,
            ),
            timeout=1800,
        )
    except asyncio.TimeoutError:
        raise HTTPException(status_code=504, detail="意图执行超时，请简化指令后重试")
    except Exception as exc:
        logger.exception("意图执行失败: %s", exc)
        raise HTTPException(status_code=500, detail="意图执行失败")
    return {"session_id": session_id, **result}


@router.post("/chat")
async def chat_message(req: ChatRequest, request: Request) -> dict:
    _require_session_owner(request, req.session_id)
    """发送对话消息（非流式）。

    整体用 wait_for 兜底：即使底层 LLM/线程意外卡死（asyncio.to_thread 的线程
    无法被取消），也保证在时限内返回一个可重试的错误响应，而不是让请求永久挂起。
    """
    # 秒：长文稿（40+ 段）逐段标注（≈6min）+ 规划书翻译（带原文，最长约 15min）
    # 都需要余量；旧值 660 会被长文稿打满 → 504。这里留 40 分钟。
    CHAT_HARD_TIMEOUT = 0  # 0 = 不设超时（必须走 timeouts.wait_or_run，不能直接给 wait_for）
    try:
        from clipwright.services.timeouts import wait_or_run

        result = await wait_or_run(
            _service.chat(
                req.session_id,
                req.message,
                request=request,
                project_id=req.project_id,
                visual_comments=[c.model_dump(mode="json") for c in req.visual_comments],
                attached_material_paths=list(req.attached_material_paths),
                context_refs=list(req.context_refs),
                intake_text=req.intake_text,
                source_assets=list(req.source_assets),
            ),
            CHAT_HARD_TIMEOUT,
        )
        if "error" in result:
            raise HTTPException(status_code=404, detail=result["error"])
        return result
    except asyncio.TimeoutError:
        logger.error("需求对话处理超时（>%ss），会话 %s 可能卡死，返回可重试错误", CHAT_HARD_TIMEOUT, req.session_id)
        raise HTTPException(status_code=504, detail="处理超时，请稍后重试")
    except HTTPException:
        raise
    except Exception as e:
        logger.exception("Chat error: %s", e)
        raise HTTPException(status_code=500, detail="会话处理失败，请稍后重试")


@router.post("/{session_id}/stop")
async def stop_session_task(session_id: str, request: Request) -> dict:
    """用户点「停止」：中止该会话正在跑的任务，恢复可对话状态，并留一条显式记录。

    前端在任务运行期间显示「停止任务」按钮；点击后调用这里。返回体带 `note`，
    前端可直接把它当一条消息上屏（后端同时已写进会话消息与时间线，
    续跑的主 agent 因此知道"是用户主动喊停"，不会误判成异常终止）。
    """
    _require_session_owner(request, session_id)
    result = await _service.stop_task(session_id)
    return {"session_id": session_id, **result}


@router.post("/chat/stream/{session_id}")
async def chat_stream(
    session_id: str,
    message: str = Form(...),
    project_id: str = Form(""),
    visual_comments_json: str = Form(""),
    attached_material_paths_json: str = Form(""),
    context_refs_json: str = Form(""),
    intake_text: str = Form(""),
    source_assets_json: str = Form(""),
    request: Request = None,
):
    _require_session_owner(request, session_id)
    parsed_comments: list[dict[str, Any]] = []
    if visual_comments_json.strip():
        try:
            raw_list = json.loads(visual_comments_json)
            if not isinstance(raw_list, list):
                raise ValueError("visual_comments_json must be a JSON array")
            parsed_comments = [
                VisualComment.model_validate(item).model_dump(mode="json")
                for item in raw_list
            ]
        except Exception as exc:
            raise HTTPException(status_code=422, detail=f"无效的 visual_comments_json: {exc}") from exc

    parsed_materials: list[str] = []
    if attached_material_paths_json.strip():
        try:
            raw_paths = json.loads(attached_material_paths_json)
            if not isinstance(raw_paths, list):
                raise ValueError("attached_material_paths_json must be a JSON array")
            parsed_materials = [str(p).strip() for p in raw_paths if str(p or "").strip()]
        except Exception as exc:
            raise HTTPException(status_code=422, detail=f"无效的 attached_material_paths_json: {exc}") from exc

    parsed_context_refs: list[dict[str, Any]] = []
    if context_refs_json.strip():
        try:
            raw_refs = json.loads(context_refs_json)
            if isinstance(raw_refs, list):
                parsed_context_refs = [dict(x) for x in raw_refs if isinstance(x, dict)]
        except Exception as exc:
            raise HTTPException(status_code=422, detail=f"无效的 context_refs_json: {exc}") from exc

    parsed_source_assets: list[dict[str, Any]] = []
    if source_assets_json.strip():
        try:
            raw_assets = json.loads(source_assets_json)
            if isinstance(raw_assets, list):
                parsed_source_assets = [dict(x) for x in raw_assets if isinstance(x, dict)]
        except Exception as exc:
            raise HTTPException(status_code=422, detail=f"无效的 source_assets_json: {exc}") from exc

    """SSE 流式对话 — 逐块推送状态和结果。"""
    async def event_stream():
        try:
            async for chunk in _service.stream_chat(
                session_id,
                message,
                request=request,
                project_id=project_id,
                visual_comments=parsed_comments,
                attached_material_paths=parsed_materials,
                context_refs=parsed_context_refs,
                intake_text=intake_text,
                source_assets=parsed_source_assets,
            ):
                yield f"data: {json.dumps(chunk, ensure_ascii=False)}\n\n"
        except Exception as e:
            logger.exception("SSE stream error: %s", e)
            yield f"data: {json.dumps({'type': 'error', 'data': '对话处理失败，请稍后重试'}, ensure_ascii=False)}\n\n"
        yield "data: [DONE]\n\n"

    return StreamingResponse(
        event_stream(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


# ── M1-BE-2：预览画布框选批注 CRUD & 批量提交 ──────────────────────

@router.get("/{session_id}/comments")
async def list_visual_comments(
    session_id: str,
    project_id: str = "",
    request: Request = None,
) -> dict[str, Any]:
    _require_session_owner(request, session_id)
    items = await asyncio.to_thread(
        _vc_service.list_comments, session_id, project_id=project_id,
    )
    return {
        "session_id": session_id,
        "project_id": project_id,
        "count": len(items),
        "comments": [c.model_dump(mode="json") for c in items],
    }


@router.post("/{session_id}/comments")
async def submit_visual_comments(
    session_id: str,
    req: VisualCommentBatchRequest,
    request: Request = None,
) -> dict[str, Any]:
    _require_session_owner(request, session_id)
    try:
        saved = await asyncio.to_thread(
            _vc_service.upsert_batch,
            session_id,
            req.comments,
            project_id=req.project_id,
            force_status="resolving" if req.trigger_agent else "submitted",
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    saved_dicts = [c.model_dump(mode="json") for c in saved]
    chat_result: dict[str, Any] | None = None
    if req.trigger_agent:
        summary_msg = (req.message or "").strip() or (
            f"请根据以下 {len(saved)} 条预览画布框选批注定向修改对应场景与素材。"
        )
        chat_result = await _service.chat(
            session_id,
            summary_msg,
            request=request,
            project_id=req.project_id,
            visual_comments=saved_dicts,
        )
    return {
        "session_id": session_id,
        "project_id": req.project_id,
        "count": len(saved_dicts),
        "comments": saved_dicts,
        **({"chat_result": chat_result} if chat_result is not None else {}),
    }


@router.patch("/{session_id}/comments/{comment_id}")
async def patch_visual_comment(
    session_id: str,
    comment_id: str,
    req: VisualCommentPatchRequest,
    project_id: str = "",
    request: Request = None,
) -> dict[str, Any]:
    _require_session_owner(request, session_id)
    updated = await asyncio.to_thread(
        _vc_service.update_comment,
        session_id,
        comment_id,
        req,
        project_id=project_id or req.project_id,
    )
    if updated is None:
        raise HTTPException(status_code=404, detail=f"批注不存在: {comment_id}")
    return {"session_id": session_id, "comment": updated.model_dump(mode="json")}


@router.delete("/{session_id}/comments/{comment_id}")
async def delete_visual_comment(
    session_id: str,
    comment_id: str,
    project_id: str = "",
    request: Request = None,
) -> dict[str, Any]:
    _require_session_owner(request, session_id)
    deleted = await asyncio.to_thread(
        _vc_service.delete_comment,
        session_id,
        comment_id,
        project_id=project_id,
    )
    if not deleted:
        raise HTTPException(status_code=404, detail=f"批注不存在: {comment_id}")
    return {"session_id": session_id, "comment_id": comment_id, "deleted": True}


@router.post("/upload/{session_id}")
async def upload_file(
    request: Request,
    session_id: str,
    file: UploadFile = File(...),
):
    """上传参考文件（图片/文档等）。"""
    if not session_id:
        raise HTTPException(status_code=400, detail="session_id required")
    _require_session_owner(request, session_id)

    import tempfile
    import os
    suffix = os.path.splitext(file.filename or "file")[1] or ".bin"
    # 类型与大小限制（multipart 豁免全局 20MB 上限 → 此前完全无界）
    if suffix.lower() not in (".txt", ".md", ".pdf", ".docx", ".png", ".jpg",
                              ".jpeg", ".webp", ".gif", ".srt"):
        raise HTTPException(status_code=415, detail=f"不支持的文件类型: {suffix}")
    # B-06 / BE-01（审计 PRD §1 + §5E P1）：旧实现先 `await file.read()` 整块读进
    # 内存再比较 20MB —— 上传 1–2GB 附件会直接把内存吃满（OOM），413 在整读之后
    # 才执行等于没有保护。改为**分块读取并逐块累计**，超限立即 413 并清理临时文件。
    limit = 20 * 1024 * 1024
    chunk_size = 1024 * 1024
    tmp_path = ""
    total = 0
    try:
        with tempfile.NamedTemporaryFile(delete=False, suffix=suffix) as tmp:
            tmp_path = tmp.name
            while True:
                chunk = await file.read(chunk_size)
                if not chunk:
                    break
                total += len(chunk)
                if total > limit:
                    raise HTTPException(status_code=413, detail="文件过大（上限 20MB）")
                tmp.write(chunk)
    except HTTPException:
        if tmp_path:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
        raise
    except Exception as e:
        if tmp_path:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
        logger.exception("附件落盘失败: %s", e)
        raise HTTPException(status_code=500, detail="附件写入失败，请重试")

    try:
        # process_upload is async — await it directly (asyncio.to_thread would only
        # create an unawaited coroutine and never execute it)
        result = await _service.process_upload(session_id, tmp_path, file.filename or "file")
        return result
    except HTTPException:
        raise
    except Exception as e:
        logger.exception("Upload error: %s", e)
        # B-06：解析类错误（损坏的 docx/pdf 等）要给用户**可执行**的信息，
        # 不能一律「稍后重试」——那既误导又让人无从下手。
        raw = str(e)
        parse_hint = any(k in raw.lower() for k in (
            "zip", "pdf", "docx", "decode", "parse", "utf-8", "unicodedata", "cannot read"))
        if parse_hint:
            raise HTTPException(
                status_code=422,
                detail={"filename": file.filename or "", "format": suffix.lstrip("."),
                        "reason": raw[:200] or "文件内容无法解析"},
            )
        raise HTTPException(status_code=500, detail="会话处理失败，请稍后重试")
    finally:
        try:
            os.unlink(tmp_path)
        except Exception:
            pass


@router.get("/session/{session_id}")
async def get_session(session_id: str, request: Request) -> dict:
    _require_session_owner(request, session_id)
    """获取会话完整状态。"""
    session = await asyncio.to_thread(_service.get_session, session_id)
    if session is None:
        raise HTTPException(status_code=404, detail=f"Session not found: {session_id}")
    return session


@router.get("/plan/{session_id}")
async def get_plan(session_id: str, request: Request) -> dict:
    _require_session_owner(request, session_id)
    """获取规划书。"""
    plan = await asyncio.to_thread(_service.get_plan, session_id)
    if plan is None:
        raise HTTPException(status_code=404, detail="Plan not found or not yet generated")
    return plan


# ── ask_user（PRD §15.5 / M5c）：需求会话自己的问答与事件，
#    前端不得用任务 API（/api/task/{id}/...）承载需求会话 ──────────


class AnswerBody(BaseModel):
    """需求会话回答（支持单选、多选 option_ids、批量多题 answers 与自由文本）。"""

    question_id: str = ""
    option_id: Optional[str] = None
    option_ids: list[str] = Field(default_factory=list)
    answers: Optional[dict[str, Any]] = None
    text: Optional[str] = None


@router.get("/{session_id}/questions")
async def list_questions(session_id: str, request: Request, status: str = "all") -> dict:
    """该会话的问题列表。`status=pending` 只要待答，`all` 给全部（含已答/已失效）。"""
    _require_session_owner(request, session_id)
    if status == "pending":
        items = await asyncio.to_thread(_service.pending_questions, session_id)
    else:
        items = await asyncio.to_thread(_service.questions, session_id)
    return {"session_id": session_id, "items": items, "status": status}


@router.post("/{session_id}/answer")
async def answer_question(session_id: str, body: AnswerBody, request: Request) -> dict:
    """回答问题并让 agent 继续。

    错误码与任务侧一致：404 会话/问题不存在（含跨会话答别人的问题）、
    409 已答过/已取消、410 已失效（超时或服务重启）、400 参数不合法。
    """
    _require_session_owner(request, session_id)
    from clipwright.services.ask_user import AskUserError

    result = await _service.answer_question(
        session_id,
        question_id=body.question_id,
        option_id=body.option_id,
        option_ids=body.option_ids or None,
        answers=body.answers,
        text=body.text,
    )
    # 错误判定只看 `error`：成功响应里也可能有 `answer` 字段，
    # 而 `already_answered` 的 detail 会带上上一次的 answer——旧条件会把它当成功。
    if "error" in result:
        code = result.get("error")
        http_status = int(result.get("http_status") or 400)
        detail = {k: v for k, v in result.items() if k not in ("error", "http_status")}
        detail.setdefault("reason", code)
        raise HTTPException(status_code=http_status, detail=detail)
    return result


@router.get("/{session_id}/messages")
async def list_messages(session_id: str, request: Request,
                        before_id: str = "", limit: int = 50) -> dict:
    """需求消息历史分页（unified-stream PRD §M4）：向上翻不重复、不丢。

    `before_id` = 上一页最早那条的 id；`has_more=false` 表示到头了。
    """
    _require_session_owner(request, session_id)
    return _service.list_messages(session_id, before_id=before_id, limit=limit)


@router.get("/{session_id}/events")
async def session_events(session_id: str, request: Request,
                         since_seq: int = 0, before_seq: int = 0,
                         limit: int = 200) -> dict:
    """会话事件（`question`/`answer` 等）：刷新/重连时按 seq 补齐。

    需求会话的事件流与任务事件共用同一套事件模型，但键是
    `requirements:<session_id>`——所以这里**不**访问任务事件 API。
    """
    _require_session_owner(request, session_id)
    from clipwright.services import ask_user as _ask_user
    from clipwright.services import task_events as _events

    stream_id = _ask_user.session_stream_id(session_id)
    limit = max(1, min(int(limit or 200), 1000))
    events = _events.events_since(stream_id, max(0, int(since_seq or 0)),
                                  include_spilled=True)
    if before_seq:
        # 往前翻：只给 seq < before_seq 的那一段（最新的 limit 条）
        events = [e for e in events if e.seq < int(before_seq)]
        page = events[-limit:]
        return {
            "session_id": session_id,
            "items": [e.model_dump() for e in page],
            "has_more": len(events) > len(page),
            "latest_seq": page[-1].seq if page else 0,
        }
    page = events[:limit]
    latest = events[-1].seq if events else _events.last_seq(stream_id)
    return {
        "session_id": session_id,
        "items": [e.model_dump() for e in page],
        "has_more": len(events) > len(page),
        "latest_seq": latest,
    }


@router.get("/{session_id}/timeline")
async def session_timeline(session_id: str, request: Request,
                           since_seq: int = 0, until_seq: int = 0,
                           before_seq: int = 0, limit: int = 200,
                           resolve: int = 1) -> dict:
    """会话时间线（唯一有序流，PRD agent-session-timeline §5.1）。

    前端刷新/重连**只读这一个接口**：条目已按 `seq` 升序，不需要任何本地排序。
    `resolve=1`（默认）时 `content` 已解析（大 payload 从 `items/<seq>.json` 读回）；
    `resolve=0` 只给索引（轨迹/调试用，避免一次 500 次文件读）。
    `before_seq` 是"加载更早"（`seq < before_seq` 的最后 `limit` 条）。
    """
    _require_session_owner(request, session_id)
    from clipwright.services import session_log as _session_log
    from clipwright.services import session_projection as _projection
    from clipwright.services.requirements_service import ensure_timeline_backfilled

    # 存量会话回填（T1）：老会话磁盘上零条目，直接读会显示"没有内容"
    backfilled = await asyncio.to_thread(ensure_timeline_backfilled, session_id, None)
    log = _session_log.get_log(session_id)
    # 再同步投影一次：刷新/重连时任务事件必须已经在流里（PRD §5.3）
    await asyncio.to_thread(_projection.project, session_id)
    # 首次进入（三个游标都没给）必须给**最新**一页，而不是最老一页。
    # 旧实现 since_seq=0 → `list_items` 按 seq 升序取前 limit 条：会话攒到 1591 条后，
    # 刷新只能看到 seq 1..500（开局的需求问答），主 agent 后面的动画/web_search 全"消失"
    # ——用户 2026-11-02 实测就是这么丢的。`before_seq = latest+1` 取尾部，
    # 并且 `has_more` 正好表示"还有更早的"，与前端「加载更早」语义一致。
    _since = max(0, int(since_seq or 0))
    _until = max(0, int(until_seq or 0))
    _before = max(0, int(before_seq or 0))
    if not _since and not _until and not _before:
        _before = int(await asyncio.to_thread(log.latest_seq) or 0) + 1
    page = await asyncio.to_thread(
        log.list_items, since_seq=_since,
        until_seq=_until, before_seq=_before,
        limit=limit, resolve_content=bool(resolve),
    )
    return {"session_id": session_id, "backfilled": backfilled, **page}


@router.get("/{session_id}/timeline/stream")
async def session_timeline_stream(session_id: str, request: Request,
                                  since_seq: int = -1):
    """会话时间线实时流（PRD §5.2）。

    帧协议：`snapshot`（补齐断线窗口）→ `append` / `chunk` / `patch` / `finish`，
    空转每 10s 一帧 `ping`。`chunk` 只带 `seq + delta`——这就是流式渲染本身。
    `since_seq=-1`（默认）只推订阅之后的新帧。
    """
    _require_session_owner(request, session_id)

    async def event_stream():
        from clipwright.services import session_log as _session_log

        log = _session_log.get_log(session_id)
        # 先订阅再拉历史：中间产生的帧进队列，靠 seq 去重，不会漏
        queue, _loop = log.subscribe()
        try:
            start = log.latest_seq() if since_seq < 0 else max(0, int(since_seq))
            if since_seq >= 0:
                page = await asyncio.to_thread(
                    log.list_items, since_seq=start, limit=_session_log.MAX_PAGE)
                _items = page.get("items") or []
                _first_seq = int(_items[0].get("seq") or 0) if _items else int(start) + 1
                _older = await asyncio.to_thread(
                    log.list_items, before_seq=_first_seq, limit=1)
                # 增量 snapshot 的 has_more 只表示“snapshot 内无更多”，不能拿它
                # 覆盖前端首屏分页；单独给“snapshot 之前是否还有更早条目”。
                frame = {"op": "snapshot", **page,
                         "has_more_before": bool(_older.get("items"))}
                yield f"data: {json.dumps(frame, ensure_ascii=False)}\n\n"
            while True:
                try:
                    item = await asyncio.wait_for(queue.get(), timeout=10.0)
                except asyncio.TimeoutError:
                    yield f"data: {json.dumps({'op': 'ping', 't': int(time.time())})}\n\n"
                    continue
                yield f"data: {json.dumps(item, ensure_ascii=False)}\n\n"
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 — 流断要能自愈，重连按 since_seq 补齐
            logger.exception("会话时间线流失败: %s", exc)
            yield f"data: {json.dumps({'op': 'error', 'detail': '时间线流中断'}, ensure_ascii=False)}\n\n"
        finally:
            log.unsubscribe(queue)

    return StreamingResponse(
        event_stream(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


class PlanDispatchBody(BaseModel):
    """PRD plan-dispatch §4.1：`retry=true` 按同一 brief 重新建任务。"""

    retry: bool = False


@router.post("/{session_id}/plan/dispatch")
async def dispatch_plan(session_id: str, request: Request,
                        body: Optional[PlanDispatchBody] = None) -> dict:
    """**主 agent 派发"生成制作规划书"**（D1，幂等）。

    旧实现里"确认简报 → 生成规划书"是需求服务内联跑 `stage_subagent.run_inline`，
    主 agent 全程不参与：没有思考、没有派发轨迹、`run_id` 无处可查。这里改成建一个
    `plan_only` 任务由 kernel 派 `structure`，产物落 `reports/plan.json`，
    需求侧读产物回填 `session.production_plan`。

    幂等键 `session_id:brief_hash`：同 brief 且任务还在跑 → 返回既有 `task_id`
    （`reused=true`）。`retry=true` 强制重建（失败重试用）。
    """
    _require_session_owner(request, session_id)
    result = await _service.dispatch_plan(
        session_id, retry=bool(body.retry) if body else False,
    )
    if "error" in result:
        code = result.get("error")
        http_status = int(result.get("http_status") or 400)
        detail = {k: v for k, v in result.items() if k not in ("error", "http_status")}
        detail.setdefault("reason", code)
        raise HTTPException(status_code=http_status, detail=detail)
    return result


def _opt_bool(value) -> bool | None:
    """user_inputs 里的开关可能是 bool / "true" / "1"，统一归一化（None 表示沿用工作区现值）。"""
    if value is None or isinstance(value, bool):
        return value
    text = str(value).strip().lower()
    if not text:
        return None
    return text in {"1", "true", "yes", "on", "是", "开"}


async def _proceed_as_task(*, session: dict, req: "ProceedRequest", request: Request,
                           user_inputs: dict, plan_data: dict | None,
                           pipeline_req, pipeline_id: str) -> dict:
    """agent_mode=on 的分支：需求确认 → 主 Agent 任务（PRD §6.1）。

    - 先确保工作区存在（后面的 material 步骤直接从工作区索引检索）；
    - Task 的 extra 带上 workspace_root / session_id / production_plan，执行器
      （执行器 → 老管线）就能拿到完整上下文；
    - 返回体保留 ``pipeline_id``（值 = task id），前端老代码不会立刻炸。
    """
    from clipwright.api.task import _register_owner, _schedule
    from clipwright.schema.task import TaskLimits, TaskRequest
    from clipwright.services.agent_kernel import AgentKernel
    from clipwright.services.workspace import ensure_workspace

    ws_project_id = str(getattr(req, "project_id", "") or req.session_id)
    ws_name = str(user_inputs.get("workspace_name") or ws_project_id)
    ws, _ws_meta = ensure_workspace(
        ws_project_id,
        name=ws_name,
        auto_index=_opt_bool(user_inputs.get("workspace_auto_index")),
        vision=_opt_bool(user_inputs.get("workspace_vision")),
    )

    # 需求文档落盘（PRD §17.4 / §18.3）：brief.md + plan.md 是主 agent 每一步都要读的东西。
    # 这是**唯一**触发点（requirements 不是 delegate 阶段）——放在这里而不是阶段里。
    _docs: dict[str, str] = {}
    try:
        _docs = ws.write_docs(session.get("creative_brief"), plan_data)
    except Exception as _doc_err:  # noqa: BLE001 — 文档写失败不阻断开工，但要在日志里可见
        logger.warning("需求文档落盘失败（继续）: %s", _doc_err)

    # B8（2026-10-28 PRD）：文案 artifact 化。全文落 docs/script.md，
    # 上下文里只放「路径 + 全长 + sha256 + 前 N 字」，子 agent 需要全文时按
    # input_refs 取原文件并校验 hash（旧实现只把文案塞进 extra，超预算就被裁掉）。
    _script_meta: dict[str, str] = {}
    _script_text = str(
        user_inputs.get("script_text")
        or (pipeline_req.extra_params or {}).get("script_text")
        or ""
    )
    if _script_text.strip():
        try:
            _script_meta = ws.write_script(_script_text)
        except Exception as _script_err:  # noqa: BLE001 — 落盘失败不阻断开工
            logger.warning("文案落盘失败（继续，仅有内联文案）: %s", _script_err)

    # dry-run 预览（PRD closeout B2）：用户勾了"只预览"就必须只预览。
    # 之前它只落在 `pipeline_req.dry_run` 这个随老管线一起失效的字段上，
    # Task 路径完全看不到 → 勾了预览照样真跑真扣钱。
    _dry_run = bool(
        getattr(pipeline_req, "dry_run", False)
        or (pipeline_req.extra_params or {}).get("dry_run")
        or (getattr(req, "extra_params", None) or {}).get("dry_run")
    )
    extra = dict(pipeline_req.extra_params)
    extra.update({
        "workspace_root": str(ws.dirs().root),
        "workspace_project_id": ws.project_id,
        # 发起项目的 id：任务收尾要把成片时间线写回它（services/task_project_sync.py）。
        # 旧实现只把 project_id 当工作区 id 用，于是任务跑完项目里仍是 0 轨。
        **({"proceed_project_id": str(req.project_id).strip()}
           if str(getattr(req, "project_id", "") or "").strip() else {}),
        "session_id": req.session_id,
        "production_plan": plan_data,
        "creative_brief": session.get("creative_brief"),
        "docs": _docs,
        # B8：文案 artifact（全文路径 / 字数 / sha256），供 context_loader 与 input_refs 使用
        **({"script_path": _script_meta["script"],
            "script_chars": int(_script_meta["script_chars"]),
            "script_sha256": _script_meta["script_sha256"]} if _script_meta else {}),
        # Task 执行侧唯一读的口径（见 agent_kernel._run_tool_loop）
        "dry_run": _dry_run,
    })
    # #13：原素材识别摘要注入任务上下文（口播原片/素材 → 主 Agent 可自主决定如何使用）
    try:
        from clipwright.services import recognition as _rec_mod

        _source_media: list[dict[str, Any]] = []
        for _asset in (extra.get("source_assets") or [])[:30]:
            if not isinstance(_asset, dict):
                continue
            _ref = str(_asset.get("asset_id") or _asset.get("rel_path") or _asset.get("path") or "").strip()
            if not _ref:
                continue
            _rec = None
            try:
                _rec = _rec_mod.get_recognition(ws.project_id, _ref)
            except Exception:  # noqa: BLE001 — 识别读取失败不阻断开工
                _rec = None
            _item = {"asset_id": _ref, "recognition": _rec_mod.recognition_summary(_rec)}
            if _asset.get("role"):
                _item["role"] = str(_asset.get("role"))
            _source_media.append(_item)
        if _source_media:
            extra["source_media"] = _source_media
        # 2026-12-16：透传用户配音偏好与主 Agent 首轮已落账的 audio_strategy（零重复识别、防误配音）
        _tts_pref = dict(req.tts_preference or {}) or dict(user_inputs.get("tts_preference") or {})
        if _tts_pref:
            extra["tts_preference"] = _tts_pref
        _saved_strategy = _rec_mod.load_audio_strategy(ws)
        if _saved_strategy is not None:
            extra["audio_strategy"] = _saved_strategy.model_dump()
        elif isinstance(user_inputs.get("audio_strategy"), dict):
            extra["audio_strategy"] = dict(user_inputs["audio_strategy"])
    except Exception as _rec_err:  # noqa: BLE001
        logger.warning("任务上下文注入识别摘要失败（继续）: %s", _rec_err)
    task_req = TaskRequest(
        topic=str(pipeline_req.topic or req.session_id),
        persona_id=pipeline_req.persona_id,
        category_plugin_id=pipeline_req.category_plugin_id,
        duration_sec=float(user_inputs.get("audio_duration_sec") or 0),
        plan_only=False,
        extra=extra,
    )
    # 预算（E2E 2026-10-30 实测）：一条 60 秒 6 场景的片子，主 agent 要结构/素材/
    # 粗剪/动画/音频各跑一遍，再按降级返工 1-2 轮，加上 Kernel 补派——80 轮会被
    # "返工到一半"截断，结果是有时间线却报 failed。`TaskRequest` 没有 limits 字段
    # （传进去会被静默忽略），必须显式交给 `create`。
    kernel = AgentKernel()
    task = kernel.create(task_req, limits=TaskLimits(max_turns=160, max_tool_calls=800))
    task.session_id = str(getattr(req, "session_id", "") or "")
    # 继承首轮 Harness 规划任务的黑板（含 audio_strategy 等已落账决策，不变量 #18）
    try:
        _prev_tid = str(user_inputs.get("harness_intake_task_id") or "").strip()
        if _prev_tid and _prev_tid != task.id:
            kernel.seed_blackboard(_prev_tid, task.id)
        if isinstance(extra.get("audio_strategy"), dict):
            from clipwright.services import task_blackboard as _bb_init

            _bb_init.put(task.id, "audio_strategy", dict(extra["audio_strategy"]), by="master_agent")
    except Exception as _seed_err:  # noqa: BLE001
        logger.warning("proceed 继承黑板失败（继续）%s: %s", task.id, _seed_err)
    _register_owner(task.id, request)
    # 会话↔项目绑定：任务结束要把成片时间线写回**这个项目**。旧实现从不写这条绑定，
    # 于是 `task_project_sync.project_id_of()` 在续跑/派发任务上恒拿不到项目 id →
    # 那一轮跑出的（含「动画轨」的）时间线根本不落项目（用户 2026-11-02 实测）。
    try:
        from clipwright.services.session_log import get_log as _get_log

        _pid = str(getattr(req, "project_id", "") or "").strip()
        if _pid:
            _get_log(req.session_id, project_id=_pid)
    except Exception as _bindp_err:  # noqa: BLE001 — 绑定失败不阻断开工
        logger.warning("会话绑定项目失败（继续）%s: %s", req.session_id, _bindp_err)
    # 时间线：任务归到这个会话，之后 tool/skill/subagent/report 事件自动投影进同一份流
    try:
        from clipwright.services import session_projection as _projection

        _projection.bind(req.session_id, task.id)
    except Exception as _bind_err:  # noqa: BLE001 — 绑定失败不阻断开工
        logger.warning("任务绑定会话时间线失败（继续）: %s", _bind_err)
    await kernel.plan(task)
    _schedule(task.id)
    await asyncio.to_thread(
        _service._persist,
        req.session_id, "pipeline_running",
        session.get("messages", []),
        session.get("creative_brief"),
        session.get("production_plan"),
        session.get("user_inputs", {}),
    )
    # 用户 2026-10-31：任务失败/结束时主 agent 必须**把会话窗口放开**，
    # 否则 status 永远停在 pipeline_running → 输入框隐藏 → 用户既不能给主 agent
    # 说话，也不能重新发起。这里挂一个终态监听，按任务结论把会话拉回可对话状态。
    try:
        from clipwright.services.async_util import spawn_background

        spawn_background(
            _service.watch_task_session(req.session_id, task.id),
            name=f"req-session-watch-{task.id}",
        )
    except Exception as _watch_err:  # noqa: BLE001 — 监听挂不上不影响开工
        logger.warning("会话终态监听挂载失败（继续）: %s", _watch_err)
    logger.info("proceed 双轨：session=%s → task=%s（workspace=%s）",
                req.session_id, task.id, ws.dirs().root)
    # 幂等键重新绑定到 **task.id**：进入本函数前绑的是 `pl_xxx`，但 task 路径返回
    # `task_yyy`——不重绑的话双击 proceed 会各建一个 Task、双倍扣费（审计 P1-1）。
    try:
        _idem_key = request.headers.get("Idempotency-Key", "") or f"sess:{req.session_id}"
        _idem.bind(_idem_key, task.id)
    except Exception as _idem_err:  # noqa: BLE001 — 幂等登记失败不影响本次创建
        logger.warning("proceed 幂等键重绑失败（task=%s）: %s", task.id, _idem_err)
    return {
        "session_id": req.session_id,
        # 兼容字段：老前端读 pipeline_id
        "pipeline_id": task.id,
        "task_id": task.id,
        "status": "pipeline_started",
        "mode": "task",
        "workspace_root": str(ws.dirs().root),
        "plan": task.plan.model_dump(mode="json") if task.plan else None,
    }


@router.post("/proceed")
async def proceed_to_pipeline(req: ProceedRequest, request: Request) -> dict:
    _require_session_owner(request, req.session_id)
    """确认规划书 → 启动管线，返回 pipeline_id 供前端追踪（SSE + result）。"""
    session = await asyncio.to_thread(_service.get_session, req.session_id)
    if not session:
        raise HTTPException(status_code=404, detail="Session not found")

    plan_data = session.get("production_plan")
    if not plan_data:
        raise HTTPException(status_code=400, detail="Plan not ready")

    import uuid
    from clipwright.authz import current_user_id
    from clipwright.schema.pipeline import PipelineRequest
    from clipwright.services.trace import create_trace
    from clipwright.api.pipeline import (
        _pipeline_tasks, _running_pipelines, pipeline_timeout_sec,
    )

    # proceed 与 /run-async 同权——预算熔断检查（原路径完全绕过预算）
    from clipwright.services.budget import check_budget
    allowed, used = await check_budget()
    if not allowed:
        raise HTTPException(
            status_code=429,
            detail=f"本月 LLM token 预算已耗尽（已用 {used}），无法启动管线",
        )

    uid = current_user_id(request)

    # 轮70（D10）：proceed 幂等——双击/网络重试命中在跑的管线时返回同一 pipeline_id，
    # 不再起第二条管线（旧实现每次调用都新建 pipeline_id）
    _idem_key = request.headers.get("Idempotency-Key", "") or f"sess:{req.session_id}"
    _existing = _proceed_idem_hit(_idem_key, _running_pipelines, _pipeline_tasks)
    if _existing:
        logger.info("proceed 幂等命中: %s → %s", _idem_key, _existing)
        # 幂等命中的目标可能是 Task（task_*）。只回 pipeline_id 会让前端把它当成
        # 已下线的老管线（不切换任务、不挂 Task 事件流）；两条轨道的字段必须同形。
        is_task = str(_existing).startswith("task_")
        return {
            "session_id": req.session_id,
            "pipeline_id": _existing,
            **({"task_id": _existing, "mode": "task"} if is_task else {"mode": "pipeline"}),
            "status": "pipeline_started", "idempotent": True,
        }

    # 预先生成 pipeline_id 并建立 trace，使前端可立即订阅 SSE / 轮询 result
    pipeline_id = f"pl_{uuid.uuid4().hex[:12]}"
    _idem.bind(_idem_key, pipeline_id)
    create_trace(pipeline_id)

    user_inputs = session.get("user_inputs", {})
    # 长视频管线耗时随配音时长增长（逐场景素材处理），动态调高超时避免误超时。
    # 前后端共用统一公式（audio×6 / scene×360 / min 1800），与前端 ReviewPanel 对齐。
    _audio_dur = float(user_inputs.get("audio_duration_sec", 0) or 0)
    _scene_count = int((plan_data or {}).get("scene_count", 0) or 0)
    # 规划书未给出场景数时按音频时长估算（约每 15 秒一个场景）兜底，保证场景余量不失效。
    if _scene_count <= 0 and _audio_dur > 0:
        _scene_count = int(_audio_dur / 15)
    _pipeline_timeout = pipeline_timeout_sec(_audio_dur, _scene_count)
    # 接通 animation_intents 通道——需求会话简报中的动画意图此前从未
    # 放入 extra_params，StructureAgent（extra_params.get("animation_intents")）
    # 永远读到空，聊天里确认的动画意图从不影响成片
    _cb = session.get("creative_brief") or {}
    _raw_intents = _cb.get("animation_intents") if isinstance(_cb, dict) else None
    if not isinstance(_raw_intents, list):
        _draft = _cb.get("brief_draft") if isinstance(_cb, dict) else None
        _raw_intents = _draft.get("animation_intents") if isinstance(_draft, dict) else None
    animation_intents = _raw_intents if isinstance(_raw_intents, list) else []
    pipeline_req = PipelineRequest(
        persona_id=req.persona_id or user_inputs.get("persona_id", "default"),
        category_plugin_id=req.category_plugin_id or user_inputs.get("category_plugin_id", "knowledge_longform"),
        topic=user_inputs.get("topic", ""),
        extra_params={
            "script_text": user_inputs.get("script_text", ""),
            "audio_duration_sec": user_inputs.get("audio_duration_sec", 0),
            "audio_path": user_inputs.get("audio_path", ""),
            "video_mode": user_inputs.get("video_mode", "voiceover"),
            "split_mode": user_inputs.get("split_mode", "period"),
            "auto_dub": user_inputs.get("auto_dub", True),
            # subtitle_enabled 不再硬编码 True（客户端/会话可关）
            "subtitle_enabled": bool(user_inputs.get("subtitle_enabled", True)),
            "voice_id": user_inputs.get("voice_id", ""),
            "dub_segments": user_inputs.get("dub_segments", []),
            # 用户选择的素材源透传（旧实现遗漏 → 永远检索全部源/占位）
            "material_source_ids": user_inputs.get("material_source_ids", []),
            # animation_intents 通道补上缺失的插入行（C2 修复的遗留缺口）
            "animation_intents": animation_intents,
            "creative_brief": session.get("creative_brief"),
            "production_plan": session.get("production_plan"),
            # #13：入口复合输入 + 素材引用（任务上下文/黑板可见）
            "intake": user_inputs.get("intake") if isinstance(user_inputs.get("intake"), dict) else {},
            "source_assets": user_inputs.get("source_assets") or [],
            # V58：管线带上会话 id，结构阶段的规划偏离才能写回本会话的规划书
            "session_id": req.session_id,
            "pipeline_timeout_sec": _pipeline_timeout,
            # beat-sync 透传（用户 extra_params 显式值优先）
            **({"cut_on_beat": True, "bpm": float(req.beat_bpm)}
               if req.cut_on_beat and req.beat_bpm > 0 else {}),
            **req.extra_params,
        },
        # dry-run 预览模式（仅生成粗剪时间线，跳过动画/音频/质检）
        dry_run=bool(req.extra_params.get("dry_run", False)),
        use_v2=True,
    )
    # ── 单轨（PRD master-agent-prd-2026-10-26 §4.1 P2）──
    # 创作只有一条路：主 Agent（Task）。老 6 阶段管线的执行引擎已在 M3 删除。
    # M3（modern-agent PRD §4.1/§5.4）：创作只有一条路——主 Agent（Task）。
    # 老 6 阶段管线的执行引擎已物理删除，所以这里既没有"agent_mode=off 就走老管线"的
    # 分支，也不会因为 agent_mode 忘记配而给出一个"当前没有可用创作通道"的 409：
    # Task 恒可用，缺的只是模型凭据（那条会在 Kernel 里如实失败，而不是在这里假装）。
    return await _proceed_as_task(
        session=session, req=req, request=request,
        user_inputs=user_inputs, plan_data=plan_data,
        pipeline_req=pipeline_req, pipeline_id=pipeline_id,
    )


@router.get("/{session_id}/plan/quote")
async def get_plan_quote(session_id: str, request: Request) -> dict[str, Any]:
    """M3-BE-1：基于当前规划书与插件自声明单价表产出执行前预估报价。"""
    _require_session_owner(request, session_id)
    session = await asyncio.to_thread(_service.get_session, session_id)
    if not session:
        raise HTTPException(status_code=404, detail="Session not found")
    plan_data = session.get("production_plan")
    if not isinstance(plan_data, dict):
        raise HTTPException(status_code=400, detail="Plan not ready")
    from clipwright.services.cost_estimator import collect_plugin_unit_prices, estimate_plan_quote

    quote = estimate_plan_quote(plan_data, plugin_unit_prices=collect_plugin_unit_prices())
    return {"session_id": session_id, "quote": quote.model_dump(mode="json")}


@router.patch("/{session_id}/plan")
async def patch_plan(
    session_id: str,
    body: dict[str, Any],
    request: Request,
) -> dict[str, Any]:
    """M3-BE-1：对规划书做字段级局部修订（视觉总纲/转场/配乐/分幕补丁），免整份重写。"""
    _require_session_owner(request, session_id)
    from clipwright.schema.requirements import PlanPatchRequest

    try:
        validated = PlanPatchRequest.model_validate(body)
    except Exception as exc:
        raise HTTPException(status_code=422, detail=f"无效的规划书修订请求: {exc}") from exc

    updated = await asyncio.to_thread(
        _service.patch_production_plan,
        session_id,
        validated.model_dump(mode="json", exclude_none=True),
    )
    if updated is None:
        raise HTTPException(status_code=404, detail="Session or production plan not found")
    return {
        "session_id": session_id,
        "production_plan": updated,
        "quote": updated.get("quote"),
    }


@router.patch("/{session_id}/plan/subtitle-chapter")
async def patch_plan_subtitle_chapter(
    session_id: str,
    body: dict[str, Any],
    request: Request,
) -> dict[str, Any]:
    """规划书阶段保存字幕与章节设置（仅保存配置，关闭项生产期 0 生成）。"""
    _require_session_owner(request, session_id)
    from clipwright.schema.subtitle import ChapterProductionConfig, SubtitleProductionConfig

    patch_payload: dict[str, Any] = {}
    try:
        if isinstance(body.get("subtitle_config"), dict):
            patch_payload["subtitle_config"] = SubtitleProductionConfig.model_validate(
                body["subtitle_config"]
            ).model_dump(mode="json")
        if isinstance(body.get("chapter_config"), dict):
            patch_payload["chapter_config"] = ChapterProductionConfig.model_validate(
                body["chapter_config"]
            ).model_dump(mode="json")
    except Exception as exc:
        raise HTTPException(status_code=422, detail=f"无效的字幕/章节配置: {exc}") from exc

    updated = await asyncio.to_thread(_service.patch_production_plan, session_id, patch_payload)
    if updated is None:
        raise HTTPException(status_code=404, detail="Session or production plan not found")
    return {
        "session_id": session_id,
        "subtitle_config": updated.get("subtitle_config"),
        "chapter_config": updated.get("chapter_config"),
        "production_plan": updated,
    }






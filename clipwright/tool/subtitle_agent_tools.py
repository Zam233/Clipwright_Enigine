"""主 Agent 引擎级字幕与章节全能编辑工具集（S2-BE-3）。

提供 4 个 Engine 层内置工具（`agent_callable=True`），让 LLM 可通过自然语言调整字幕与章节的方方面面：
1. `subtitle_config_update`：总开关、字体/字重/字号/每行字数、字色/描边、位置/Y偏移、双语、关键词高亮、逐字高亮、章节开关（自动串联惰性生成与永久留存）
2. `subtitle_batch_edit`：查找替换（含正则）、批量改样式、时间偏移、合并短句、逐条编辑文本/译文/关键词
3. `subtitle_pipeline_action`：错字校对（proofread）、词级重新对齐（realign）、按标点重切（resegment）、导入/导出
4. `chapter_manage`：列出、自动生成、增删改章节与开关章节标签/章节卡
"""

from __future__ import annotations

from typing import Any, Optional

from clipwright.schema.subtitle import ChapterItem, ChapterProductionConfig
from clipwright.schema.timeline import Timeline
from clipwright.schema.tool import ToolExecResult, ToolStatus
from clipwright.services import subtitle_production as sp
from clipwright.services.project_manager import ProjectManager
from clipwright.services.subtitle import SubtitleCapabilityUnavailableError
from clipwright.tool.base import BaseTool


def _load_project_timeline(project_id: str) -> tuple[Optional[dict[str, Any]], Optional[Timeline], Optional[str]]:
    pid = str(project_id or "").strip()
    if not pid:
        return None, None, "缺少 project_id（需要绑定项目才能持久化修改字幕）"
    mgr = ProjectManager()
    try:
        proj = mgr.load(pid)
    except Exception as exc:  # noqa: BLE001
        return None, None, f"加载项目失败: {exc}"
    if proj is None:
        return None, None, f"项目 {pid} 不存在"
    raw_tl = proj.get("timeline")
    tl = Timeline.model_validate(raw_tl) if isinstance(raw_tl, dict) else Timeline()
    return proj, tl, None


def _resolve_active_task_id(project_id: str, explicit_task_id: str = "") -> str:
    tid = str(explicit_task_id or "").strip()
    if tid:
        return tid
    try:
        from clipwright.services import agent_kernel as _ak
        for cand_id, task in reversed(list(getattr(_ak, "_TASKS", {}).items())):
            ctx = getattr(task, "context", None)
            extra = getattr(ctx, "extra_params", {}) if ctx is not None else {}
            task_pid = str(
                getattr(task, "project_id", "")
                or (extra.get("project_id") if isinstance(extra, dict) else "")
                or ""
            ).strip()
            if task_pid == project_id:
                return str(cand_id)
    except Exception:  # noqa: BLE001
        pass
    return ""


def _save_project_timeline(
    project_id: str,
    proj: dict[str, Any],
    timeline: Timeline,
    *,
    task_id: str = "",
    tool_name: str = "subtitle_tool",
) -> None:
    proj["timeline"] = timeline.model_dump(mode="json")
    ProjectManager().save(project_id, proj)

    # 推送既有 `artifact` (kind="timeline") 事件，让编辑器 SSE 实时热刷新时间轴与画布（PRD §5）
    resolved_tid = _resolve_active_task_id(project_id, task_id)
    if resolved_tid:
        try:
            from clipwright.services.task_events import emit

            tracks = len(timeline.tracks or [])
            clips = sum(len(t.clips or []) for t in (timeline.tracks or []))
            emit(
                resolved_tid,
                "artifact",
                f"字幕工具 {tool_name} 已更新项目 {project_id} 时间线（{tracks} 轨 / {clips} 片段）",
                {
                    "kind": "timeline",
                    "project_id": project_id,
                    "tracks": tracks,
                    "clips": clips,
                    "incremental": True,
                    "source": tool_name,
                },
                span="tool",
            )
        except Exception:  # noqa: BLE001
            pass


def _extract_project_context(proj: dict[str, Any]) -> tuple[str, str, Optional[dict[str, Any]]]:
    agent_state = proj.get("agent_state") if isinstance(proj.get("agent_state"), dict) else {}
    plan = agent_state.get("production_plan") if isinstance(agent_state.get("production_plan"), dict) else None
    script_text = str(agent_state.get("script_text") or proj.get("script_text") or "").strip()
    audio_path = str(agent_state.get("audio_path") or proj.get("audio_path") or "").strip()
    return script_text, audio_path, plan


class SubtitleConfigUpdateTool(BaseTool):
    name = "subtitle_config_update"
    description = (
        "更新项目全局字幕与章节设置（总开关、字体/字重/字号/每行字数、字色/描边、位置/Y偏移、"
        "双语语种、关键词高亮、逐字高亮、章节标签/章节卡）。开启尚未生成的特性时自动按需调用 LLM/插件生成并永久留存；"
        "关闭已有特性时仅隐藏不删除数据。"
    )
    capability = "subtitle_config_update"
    permission_tier = "write_local"
    agent_callable = True
    dry_run_capable = False
    supported_agents: tuple[str, ...] = ("master", "edit", "audio", "scene")
    parameters_schema = {
        "type": "object",
        "properties": {
            "project_id": {"type": "string", "description": "项目 ID（宿主自动注入）"},
            "enabled": {"type": "boolean", "description": "是否开启字幕（关闭后数据永久留存）"},
            "font_family": {"type": "string", "description": "字体名"},
            "font_weight": {"type": "integer", "description": "字重 400-900"},
            "font_size": {"type": "integer", "description": "基准字号 20-120"},
            "max_chars_per_line": {"type": "integer", "description": "每行最大字数 8-36"},
            "font_color": {"type": "string", "description": "主字色 hex"},
            "stroke_color": {"type": "string", "description": "描边色 hex/rgba"},
            "stroke_width": {"type": "number", "description": "描边宽度 px"},
            "position": {"type": "string", "enum": ["bottom", "high", "top"]},
            "offset_y_px": {"type": "integer", "description": "垂直偏移 px (-300..300)"},
            "bilingual_lang": {"type": "string", "enum": ["off", "en", "ja", "ko", "es"]},
            "keyword_highlight": {"type": "boolean"},
            "keyword_color": {"type": "string"},
            "keyword_scale": {"type": "number"},
            "word_highlight": {"type": "boolean"},
            "word_highlight_color": {"type": "string"},
            "chapter_tag_enabled": {"type": "boolean"},
            "chapter_card_enabled": {"type": "boolean"},
            "force_regenerate": {"type": "boolean", "default": False},
        },
        "required": ["project_id"],
    }

    async def execute(self, **kwargs: Any) -> ToolExecResult:
        project_id = str(kwargs.get("project_id") or "")
        proj, tl, err = _load_project_timeline(project_id)
        if err or proj is None or tl is None:
            return ToolExecResult(status=ToolStatus.ERROR, tool_name=self.name, error=err or "项目不可用")

        sub_keys = {
            "enabled", "font_family", "font_weight", "font_size", "max_chars_per_line",
            "font_color", "stroke_color", "stroke_width", "position", "offset_y_px",
            "bilingual_lang", "bilingual_font_scale", "keyword_highlight", "keyword_color",
            "keyword_scale", "word_highlight", "word_highlight_color", "word_dim_opacity",
        }
        chap_keys = {"chapter_tag_enabled", "chapter_card_enabled", "chapter_tag_position"}
        sub_patch = {k: kwargs[k] for k in sub_keys if k in kwargs and kwargs[k] is not None}
        chap_patch = {k: kwargs[k] for k in chap_keys if k in kwargs and kwargs[k] is not None}
        script_text, audio_path, plan = _extract_project_context(proj)
        try:
            res = await sp.apply_subtitle_and_chapter_config(
                tl,
                project_id=project_id,
                subtitle_patch=sub_patch,
                chapter_patch=chap_patch,
                auto_ensure=True,
                force_regenerate=bool(kwargs.get("force_regenerate", False)),
                script_text=script_text,
                audio_path=audio_path,
                plan=plan,
            )
            _save_project_timeline(project_id, proj, tl, task_id=str(kwargs.get("task_id") or ""), tool_name=self.name)
            return ToolExecResult(status=ToolStatus.SUCCESS, tool_name=self.name, output=res)
        except SubtitleCapabilityUnavailableError as exc:
            return ToolExecResult(status=ToolStatus.NOT_FOUND, tool_name=self.name, error=str(exc))
        except Exception as exc:  # noqa: BLE001
            return ToolExecResult(status=ToolStatus.ERROR, tool_name=self.name, error=str(exc))


class SubtitleBatchEditTool(BaseTool):
    name = "subtitle_batch_edit"
    description = (
        "批量编辑当前项目字幕片段：支持普通/正则查找替换（含双语）、批量改样式或恢复全局样式、"
        "整体时间偏移(±ms)、合并相邻短句，以及按 clip_id 逐条改文/改译文/改关键词。"
    )
    capability = "subtitle_batch_edit"
    permission_tier = "write_local"
    agent_callable = True
    dry_run_capable = True
    supported_agents: tuple[str, ...] = ("master", "edit", "scene")
    parameters_schema = {
        "type": "object",
        "properties": {
            "project_id": {"type": "string"},
            "scope": {"type": "object", "description": "{clip_ids?, scene_ids?, start_sec?, end_sec?}"},
            "find_replace": {"type": "object", "description": "{find, replace, regex?, case_sensitive?, include_bilingual?}"},
            "style_patch": {"type": "object", "description": "批量局部样式或 {reset_to_global: true}"},
            "shift_ms": {"type": "integer", "description": "整体时间偏移毫秒数"},
            "merge_ids": {"type": "array", "items": {"type": "string"}},
            "edits": {"type": "array", "items": {"type": "object"}},
            "dry_run": {"type": "boolean", "default": False},
        },
        "required": ["project_id"],
    }

    async def execute(self, **kwargs: Any) -> ToolExecResult:
        project_id = str(kwargs.get("project_id") or "")
        proj, tl, err = _load_project_timeline(project_id)
        if err or proj is None or tl is None:
            return ToolExecResult(status=ToolStatus.ERROR, tool_name=self.name, error=err or "项目不可用")
        try:
            dry_run = bool(kwargs.get("dry_run", False))
            res = sp.batch_edit_captions(
                tl,
                scope=kwargs.get("scope"),
                find_replace=kwargs.get("find_replace"),
                style_patch=kwargs.get("style_patch"),
                shift_ms=int(kwargs.get("shift_ms") or 0),
                merge_ids=kwargs.get("merge_ids"),
                edits=kwargs.get("edits"),
                dry_run=dry_run,
            )
            if not dry_run:
                _save_project_timeline(project_id, proj, tl, task_id=str(kwargs.get("task_id") or ""), tool_name=self.name)
            return ToolExecResult(status=ToolStatus.SUCCESS, tool_name=self.name, output=res)
        except Exception as exc:  # noqa: BLE001
            return ToolExecResult(status=ToolStatus.ERROR, tool_name=self.name, error=str(exc))


class SubtitlePipelineActionTool(BaseTool):
    name = "subtitle_pipeline_action"
    description = (
        "执行项目级字幕专业操作：proofread（对照原稿错字校对）、realign（词级重新对齐）、"
        "resegment（按标点与最大字数重切）、import（导入 SRT/VTT/ASS/JSON）、export（导出字幕）。"
    )
    capability = "subtitle_pipeline_action"
    permission_tier = "costly"
    agent_callable = True
    dry_run_capable = False
    supported_agents: tuple[str, ...] = ("master", "edit", "audio")
    parameters_schema = {
        "type": "object",
        "properties": {
            "project_id": {"type": "string"},
            "action": {"type": "string", "enum": ["proofread", "realign", "resegment", "import", "export"]},
            "reference_script": {"type": "string"},
            "apply": {"type": "boolean", "default": True},
            "max_chars_per_line": {"type": "integer"},
            "split_mode": {"type": "string", "enum": ["punctuation", "sentence"]},
            "format": {"type": "string", "enum": ["auto", "srt", "vtt", "ass", "json"]},
            "content": {"type": "string"},
            "mode": {"type": "string", "enum": ["replace", "append"]},
            "include_bilingual": {"type": "boolean", "default": False},
            "styled": {"type": "boolean", "default": False},
        },
        "required": ["project_id", "action"],
    }

    async def execute(self, **kwargs: Any) -> ToolExecResult:
        project_id = str(kwargs.get("project_id") or "")
        action = str(kwargs.get("action") or "").strip().lower()
        proj, tl, err = _load_project_timeline(project_id)
        if err or proj is None or tl is None:
            return ToolExecResult(status=ToolStatus.ERROR, tool_name=self.name, error=err or "项目不可用")
        script_text, _, _ = _extract_project_context(proj)
        apply_flag = bool(kwargs.get("apply", True))
        try:
            if action == "proofread":
                ref = str(kwargs.get("reference_script") or script_text)
                res = await sp.proofread_timeline_captions(tl, reference_script=ref, apply=apply_flag)
                if apply_flag and res.get("applied_count", 0) > 0:
                    _save_project_timeline(project_id, proj, tl, task_id=str(kwargs.get("task_id") or ""), tool_name=self.name)
                return ToolExecResult(status=ToolStatus.SUCCESS, tool_name=self.name, output=res)
            if action == "realign":
                res = await sp.realign_timeline_captions(
                    tl,
                    max_scene_drift_sec=float(kwargs.get("max_scene_drift_sec", 0.15) or 0.15),
                )
                _save_project_timeline(project_id, proj, tl, task_id=str(kwargs.get("task_id") or ""), tool_name=self.name)
                return ToolExecResult(status=ToolStatus.SUCCESS, tool_name=self.name, output=res)
            if action == "resegment":
                res = await sp.resegment_timeline_captions(
                    tl,
                    max_chars_per_line=kwargs.get("max_chars_per_line"),
                    split_mode=str(kwargs.get("split_mode") or "punctuation"),
                    apply=apply_flag,
                )
                if apply_flag:
                    _save_project_timeline(project_id, proj, tl, task_id=str(kwargs.get("task_id") or ""), tool_name=self.name)
                return ToolExecResult(status=ToolStatus.SUCCESS, tool_name=self.name, output=res)
            if action == "import":
                res = await sp.import_timeline_captions(
                    tl,
                    content=str(kwargs.get("content") or ""),
                    fmt=str(kwargs.get("format") or "auto"),
                    mode=str(kwargs.get("mode") or "replace"),
                )
                _save_project_timeline(project_id, proj, tl, task_id=str(kwargs.get("task_id") or ""), tool_name=self.name)
                return ToolExecResult(status=ToolStatus.SUCCESS, tool_name=self.name, output=res)
            if action == "export":
                res = await sp.export_timeline_captions(
                    tl,
                    fmt=str(kwargs.get("format") or "srt"),
                    include_bilingual=bool(kwargs.get("include_bilingual", False)),
                    styled=bool(kwargs.get("styled", False)),
                )
                return ToolExecResult(status=ToolStatus.SUCCESS, tool_name=self.name, output=res)
            return ToolExecResult(status=ToolStatus.ERROR, tool_name=self.name, error=f"不支持的 action: {action}")
        except SubtitleCapabilityUnavailableError as exc:
            return ToolExecResult(status=ToolStatus.NOT_FOUND, tool_name=self.name, error=str(exc))
        except Exception as exc:  # noqa: BLE001
            return ToolExecResult(status=ToolStatus.ERROR, tool_name=self.name, error=str(exc))


class ChapterManageTool(BaseTool):
    name = "chapter_manage"
    description = "管理视频章节（list/auto_generate/upsert/delete/toggle），支持切换章节标签角标与章节过渡卡。"
    capability = "chapter_manage"
    permission_tier = "write_local"
    agent_callable = True
    dry_run_capable = False
    supported_agents: tuple[str, ...] = ("master", "edit")
    parameters_schema = {
        "type": "object",
        "properties": {
            "project_id": {"type": "string"},
            "action": {"type": "string", "enum": ["list", "auto_generate", "upsert", "delete", "toggle"]},
            "chapters": {"type": "array", "items": {"type": "object"}},
            "chapter_ids": {"type": "array", "items": {"type": "string"}},
            "chapter_tag_enabled": {"type": "boolean"},
            "chapter_card_enabled": {"type": "boolean"},
            "chapter_tag_position": {"type": "string", "enum": ["top_left", "top_right"]},
        },
        "required": ["project_id", "action"],
    }

    async def execute(self, **kwargs: Any) -> ToolExecResult:
        project_id = str(kwargs.get("project_id") or "")
        action = str(kwargs.get("action") or "list").strip().lower()
        proj, tl, err = _load_project_timeline(project_id)
        if err or proj is None or tl is None:
            return ToolExecResult(status=ToolStatus.ERROR, tool_name=self.name, error=err or "项目不可用")
        _, _, plan = _extract_project_context(proj)
        try:
            if action == "list":
                return ToolExecResult(
                    status=ToolStatus.SUCCESS,
                    tool_name=self.name,
                    output=tl.chapter_config.model_dump(mode="json"),
                )
            if action == "auto_generate":
                res = await sp.ensure_subtitle_feature(tl, project_id=project_id, feature="chapters", force=True, plan=plan)
                _save_project_timeline(project_id, proj, tl, task_id=str(kwargs.get("task_id") or ""), tool_name=self.name)
                return ToolExecResult(
                    status=ToolStatus.SUCCESS,
                    tool_name=self.name,
                    output={"chapter_config": tl.chapter_config.model_dump(mode="json"), "count": res.total_count},
                )
            if action == "upsert":
                incoming = [ChapterItem.model_validate(x) for x in (kwargs.get("chapters") or []) if isinstance(x, dict)]
                by_id = {c.id: c for c in tl.chapter_config.chapters}
                for item in incoming:
                    by_id[item.id] = item
                tl.chapter_config.chapters = sorted(by_id.values(), key=lambda c: (c.start_sec, c.index))
                _save_project_timeline(project_id, proj, tl, task_id=str(kwargs.get("task_id") or ""), tool_name=self.name)
                return ToolExecResult(
                    status=ToolStatus.SUCCESS,
                    tool_name=self.name,
                    output=tl.chapter_config.model_dump(mode="json"),
                )
            if action == "delete":
                drop = set(str(x) for x in (kwargs.get("chapter_ids") or []))
                tl.chapter_config.chapters = [c for c in tl.chapter_config.chapters if c.id not in drop]
                _save_project_timeline(project_id, proj, tl, task_id=str(kwargs.get("task_id") or ""), tool_name=self.name)
                return ToolExecResult(
                    status=ToolStatus.SUCCESS,
                    tool_name=self.name,
                    output=tl.chapter_config.model_dump(mode="json"),
                )
            if action == "toggle":
                patch = {
                    k: kwargs[k]
                    for k in ("chapter_tag_enabled", "chapter_card_enabled", "chapter_tag_position")
                    if k in kwargs and kwargs[k] is not None
                }
                if patch:
                    tl.chapter_config = ChapterProductionConfig.model_validate(
                        {**tl.chapter_config.model_dump(mode="json"), **patch}
                    )
                    _save_project_timeline(project_id, proj, tl, task_id=str(kwargs.get("task_id") or ""), tool_name=self.name)
                return ToolExecResult(
                    status=ToolStatus.SUCCESS,
                    tool_name=self.name,
                    output=tl.chapter_config.model_dump(mode="json"),
                )
            return ToolExecResult(status=ToolStatus.ERROR, tool_name=self.name, error=f"不支持的 action: {action}")
        except Exception as exc:  # noqa: BLE001
            return ToolExecResult(status=ToolStatus.ERROR, tool_name=self.name, error=str(exc))


__all__ = [
    "ChapterManageTool",
    "SubtitleBatchEditTool",
    "SubtitleConfigUpdateTool",
    "SubtitlePipelineActionTool",
]

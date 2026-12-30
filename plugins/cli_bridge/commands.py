"""Clipwright CLI Bridge 完整命令树（M3-04 · CLI-03 / CLI-04 / CLI-05 / CLI-07）。

覆盖外部 AI Agent 接管 Clipwright 所需的全部核心命令域：
status / health / doctor / task / agent / tool / skill / project / workspace /
edit / render / persona / voice / type / material / subtitle / plugin / provider /
skill-doc / prompt。

设计亮点：
- 全局参数（`--url` / `--token` / `--timeout` / `--json` / `--quiet`）支持出现在子命令前或后，
  彻底避免外部 Agent 调整参数顺序时触发 argparse 报错；
- 复杂参数支持直接 JSON 字符串、`@path/to/file.json` 或 `-`（stdin）；
- 统一 JSON 信封 `{"ok": true, "command": "...", "data": ...}` 与退出码 `0/2/3/4/5`。
"""

from __future__ import annotations

import argparse
import json
import shutil
import sys
from pathlib import Path
from typing import Any, Optional, Sequence

import httpx

from plugins.cli_bridge.client import (
    ClipwrightHttpClient,
    CliError,
    EXIT_AUTH_DENIED,
    EXIT_INVALID_ARGS,
    EXIT_OK,
    EXIT_TASK_FAILED,
    load_json_arg,
    resolve_connection,
)
from plugins.cli_bridge.prompt_builder import (
    SKILL_DOC_PATH,
    build_agent_prompts,
    resolve_effective_api_info,
)

TOP_LEVEL_COMMANDS: tuple[str, ...] = (
    "status",
    "health",
    "doctor",
    "task",
    "agent",
    "tool",
    "skill",
    "project",
    "workspace",
    "edit",
    "render",
    "persona",
    "voice",
    "type",
    "material",
    "subtitle",
    "plugin",
    "provider",
    "skill-doc",
    "prompt",
)

_DANGEROUS_TOOLS_BLOCKED = frozenset({"run_shell", "run_python"})


class _ArgParseError(CliError):
    def __init__(self, message: str) -> None:
        super().__init__(message, code="invalid_args", exit_code=EXIT_INVALID_ARGS)


class _StrictArgumentParser(argparse.ArgumentParser):
    """把 argparse 错误转为结构化 CliError，避免 --json 模式污染 stdout。"""

    def error(self, message: str) -> None:  # type: ignore[override]
        raise _ArgParseError(message)


def _extract_global_flags(argv: Sequence[str]) -> tuple[dict[str, Any], list[str]]:
    """从任意位置提取全局参数，让 `--json`/`--url`/`--token` 放前放后都生效。"""
    globals_cfg: dict[str, Any] = {
        "url": "",
        "token": "",
        "timeout": 120.0,
        "as_json": False,
        "quiet": False,
    }
    rest: list[str] = []
    i = 0
    items = list(argv)
    while i < len(items):
        tok = items[i]
        if tok == "--json":
            globals_cfg["as_json"] = True
            i += 1
            continue
        if tok in ("-q", "--quiet"):
            globals_cfg["quiet"] = True
            i += 1
            continue
        if tok == "--url" and i + 1 < len(items):
            globals_cfg["url"] = items[i + 1]
            i += 2
            continue
        if tok.startswith("--url="):
            globals_cfg["url"] = tok.split("=", 1)[1]
            i += 1
            continue
        if tok == "--token" and i + 1 < len(items):
            globals_cfg["token"] = items[i + 1]
            i += 2
            continue
        if tok.startswith("--token="):
            globals_cfg["token"] = tok.split("=", 1)[1]
            i += 1
            continue
        if tok == "--timeout" and i + 1 < len(items):
            try:
                globals_cfg["timeout"] = float(items[i + 1])
            except ValueError as exc:
                raise _ArgParseError(f"--timeout 必须是数字: {items[i + 1]}") from exc
            i += 2
            continue
        if tok.startswith("--timeout="):
            raw_t = tok.split("=", 1)[1]
            try:
                globals_cfg["timeout"] = float(raw_t)
            except ValueError as exc:
                raise _ArgParseError(f"--timeout 必须是数字: {raw_t}") from exc
            i += 1
            continue
        rest.append(tok)
        i += 1
    return globals_cfg, rest


def build_parser() -> _StrictArgumentParser:
    parser = _StrictArgumentParser(
        prog="clipwright-cli",
        description="Clipwright 外部 Agent 接管 CLI（支持短别名 cw；所有命令支持 --json / --url / --token）",
    )
    sub = parser.add_subparsers(dest="domain", metavar="<command>")

    # ── 1. 系统诊断 ──
    sub.add_parser("status", help="查看后端运行状态")
    sub.add_parser("health", help="查看后端详细健康检查")
    sub.add_parser("doctor", help="综合诊断连通性、鉴权、阶段 Agent、工具面与插件状态")

    # ── 2. 任务托管（MasterAgent）──
    p_task = sub.add_parser("task", help="管理整片创作任务（create/list/get/events/wait/control）")
    s_task = p_task.add_subparsers(dest="action", metavar="<action>")

    pt_create = s_task.add_parser("create", help="创建任务（默认 --plan-only，传 --start 立即执行）")
    pt_create.add_argument("--topic", required=True, help="创作主题或一句话需求")
    pt_create.add_argument("--persona", default="", help="Persona ID")
    pt_create.add_argument("--category", default="", help="Category 插件 ID")
    pt_create.add_argument("--duration", type=float, default=0.0, help="目标时长（秒）")
    pt_create.add_argument("--session-id", default="", help="关联会话 ID")
    pt_create.add_argument("--plan-only", action="store_true", default=True, help="只建单规划，不自动执行整条管线")
    pt_create.add_argument("--start", action="store_true", help="立即启动 MasterAgent 全自动执行")
    pt_create.add_argument("--extra", default="", help="附加参数 JSON / @file.json")

    s_task.add_parser("list", help="列出任务")
    for act, hlp in (
        ("get", "查看任务详情"),
        ("result", "获取任务最终产物摘要"),
        ("pause", "暂停任务"),
        ("resume", "恢复任务"),
        ("cancel", "取消任务"),
        ("questions", "查看等待人工回答的问题列表"),
        ("to-project", "将任务产物转为项目"),
    ):
        p = s_task.add_parser(act, help=hlp)
        p.add_argument("task_id")

    pt_ev = s_task.add_parser("events", help="读取任务事件（支持 --stream 实时 SSE 转 NDJSON）")
    pt_ev.add_argument("task_id")
    pt_ev.add_argument("--since-seq", type=int, default=0)
    pt_ev.add_argument("--stream", action="store_true")

    pt_wait = s_task.add_parser("wait", help="等待任务结束或进入 waiting_user（实时消费 SSE）")
    pt_wait.add_argument("task_id")
    pt_wait.add_argument("--since-seq", type=int, default=0)
    pt_wait.add_argument("--stream", action="store_true", help="等待期间逐行输出 NDJSON 事件")

    pt_inj = s_task.add_parser("inject", help="向运行中任务注入人工指令")
    pt_inj.add_argument("task_id")
    pt_inj.add_argument("--text", required=True)

    pt_ans = s_task.add_parser("answer", help="回答 waiting_user 提问")
    pt_ans.add_argument("task_id")
    pt_ans.add_argument("--question-id", required=True)
    pt_ans.add_argument("--option-id", default=None)
    pt_ans.add_argument("--text", default=None)

    # ── 3. 阶段子 Agent 自由调度 ──
    p_ag = sub.add_parser("agent", help="自由调度 Clipwright 各个阶段子 Agent 与黑板")
    s_ag = p_ag.add_subparsers(dest="action", metavar="<action>")
    s_ag.add_parser("list", help="列出全部可调度阶段子 Agent 及其输入/输出契约")

    pa_run = s_ag.add_parser("run", help="独立运行指定阶段子 Agent（structure/material/edit/animation/audio/quality/requirements）")
    pa_run.add_argument("stage", help="阶段名")
    pa_run.add_argument("--task", required=True, dest="task_id", help="所属任务 ID")
    pa_run.add_argument("--brief", default="", help="阶段任务简报/指令")
    pa_run.add_argument("--inputs", default="", help="显式输入 JSON / @file.json（省略则自动读黑板）")
    pa_run.add_argument("--input-refs", nargs="*", default=[], help="工作区 artifact 路径引用列表")
    pa_run.add_argument("--args", default="", help="附加参数 JSON / @file.json")
    pa_run.add_argument("--timeout-sec", type=float, default=0.0)
    pa_run.add_argument("--dry-run", action="store_true")
    pa_run.add_argument("--no-merge", action="store_true", help="跑完不写回黑板")
    pa_run.add_argument("--refresh", action="store_true", help="跳过幂等复用强制重跑")

    pa_bb = s_ag.add_parser("blackboard", help="查看任务黑板摘要与 artifact 索引")
    pa_bb.add_argument("--task", required=True, dest="task_id")
    pa_bb.add_argument("--include-values", action="store_true")

    pa_runs = s_ag.add_parser("runs", help="列出任务下全部阶段 run 记录")
    pa_runs.add_argument("--task", required=True, dest="task_id")

    pa_ins = s_ag.add_parser("inspect", help="查看单条 run 详情")
    pa_ins.add_argument("--task", required=True, dest="task_id")
    pa_ins.add_argument("--run", required=True, dest="run_id")

    pa_msg = s_ag.add_parser("message", help="向指定阶段 run 追问")
    pa_msg.add_argument("--task", required=True, dest="task_id")
    pa_msg.add_argument("--run", required=True, dest="run_id")
    pa_msg.add_argument("--text", required=True)

    pa_rep = s_ag.add_parser("replay", help="重放指定阶段 run")
    pa_rep.add_argument("--task", required=True, dest="task_id")
    pa_rep.add_argument("--run", required=True, dest="run_id")

    pa_sub = s_ag.add_parser("subagents", help="列出任务下的子代理列表")
    pa_sub.add_argument("--task", required=True, dest="task_id")

    # ── 4. 原子能力工具 ──
    p_tool = sub.add_parser("tool", help="查询与调用原子能力工具（含 video_timeline_grid 等）")
    s_tool = p_tool.add_subparsers(dest="action", metavar="<action>")
    ptl = s_tool.add_parser("list", help="列出可用工具面与权限档位")
    ptl.add_argument("--tier", default="", choices=["", "read", "write_local", "costly"])
    ptl.add_argument("--available-only", action="store_true")
    s_tool.add_parser("schema", help="输出工具 JSON Schema 目录")
    ptr = s_tool.add_parser("run", help="执行指定原子工具或语义能力（禁止 dangerous 档直调）")
    ptr.add_argument("name", help="工具名或语义能力名（如 video_timeline_grid）")
    ptr.add_argument("--params", default="{}", help="参数 JSON / @file.json / -")
    s_tool.add_parser("jobs", help="查看长耗时工具任务列表")

    # ── 5. 可组合技能 ──
    p_skill = sub.add_parser("skill", help="列出与执行可组合技能")
    s_skill = p_skill.add_subparsers(dest="action", metavar="<action>")
    s_skill.add_parser("list", help="列出已注册技能")
    psr = s_skill.add_parser("run", help="执行指定技能")
    psr.add_argument("name")
    psr.add_argument("--params", default="{}")

    # ── 6. 项目管理 ──
    p_proj = sub.add_parser("project", help="项目管理（list/get/create/delete/memory/timeline）")
    s_proj = p_proj.add_subparsers(dest="action", metavar="<action>")
    s_proj.add_parser("list", help="列出项目")
    for act, hlp in (("get", "获取项目详情"), ("delete", "删除项目"), ("timeline", "获取项目时间线")):
        p = s_proj.add_parser(act, help=hlp)
        p.add_argument("project_id")
    ppc = s_proj.add_parser("create", help="创建新项目")
    ppc.add_argument("--name", required=True)
    ppc.add_argument("--extra", default="")
    ppm = s_proj.add_parser("memory", help="读取或追加项目记忆")
    ppm.add_argument("project_id")
    ppm.add_argument("--append", default="")

    # ── 7. 工作区与素材 ──
    p_ws = sub.add_parser("workspace", help="工作区文件树、素材上传、索引与产物读取")
    s_ws = p_ws.add_subparsers(dest="action", metavar="<action>")
    for act, hlp in (
        ("tree", "查看工作区目录树"),
        ("media-tree", "查看工作区媒体目录树"),
        ("artifacts", "列出工作区产物"),
    ):
        p = s_ws.add_parser(act, help=hlp)
        p.add_argument("workspace_id")
    pwu = s_ws.add_parser("upload", help="上传本地素材到工作区")
    pwu.add_argument("workspace_id")
    pwu.add_argument("file_path")
    pwu.add_argument("--kind", default="video", choices=["video", "audio", "image"])
    pwu.add_argument("--overwrite", action="store_true")
    pwi = s_ws.add_parser("index", help="触发工作区内容索引")
    pwi.add_argument("workspace_id")
    pwr = s_ws.add_parser("read-artifact", help="读取指定工作区产物内容")
    pwr.add_argument("workspace_id")
    pwr.add_argument("artifact_path")

    # ── 8. 智能剪辑与提案 ──
    p_edit = sub.add_parser("edit", help="局部剪辑提案、口播剪辑规划与 EDL")
    s_edit = p_edit.add_subparsers(dest="action", metavar="<action>")
    pe_prop = s_edit.add_parser("proposals", help="管理项目局部剪辑提案")
    pe_prop.add_argument("op", choices=["list", "create", "apply", "undo"])
    pe_prop.add_argument("--project", required=True, dest="project_id")
    pe_prop.add_argument("--proposal-id", default="")
    pe_prop.add_argument("--body", default="{}")
    pe_sp = s_edit.add_parser("speech-plan", help="查看或修改任务口播剪辑规划")
    pe_sp.add_argument("op", choices=["get", "patch"])
    pe_sp.add_argument("--task", required=True, dest="task_id")
    pe_sp.add_argument("--body", default="{}")

    # ── 9. 渲染与导出 ──
    p_ren = sub.add_parser("render", help="成片渲染、队列监控与下载")
    s_ren = p_ren.add_subparsers(dest="action", metavar="<action>")
    s_ren.add_parser("presets", help="列出渲染导出预设")
    s_ren.add_parser("backends", help="列出可用渲染后端")
    s_ren.add_parser("queue", help="查看渲染队列")
    prs = s_ren.add_parser("start", help="启动渲染任务")
    prs.add_argument("--project", default="", dest="project_id")
    prs.add_argument("--body", default="{}")
    prst = s_ren.add_parser("status", help="查询渲染状态")
    prst.add_argument("render_id")
    prw = s_ren.add_parser("wait", help="流式等待渲染队列任务完成")
    prw.add_argument("task_id")
    prw.add_argument("--stream", action="store_true")
    prd = s_ren.add_parser("download", help="下载成片文件")
    prd.add_argument("filename")
    prd.add_argument("-o", "--output", required=True, help="本地保存路径")

    # ── 10. 创作资产目录 ──
    p_per = sub.add_parser("persona", help="查询 Persona 人格目录")
    s_per = p_per.add_subparsers(dest="action", metavar="<action>")
    s_per.add_parser("list")
    ppg = s_per.add_parser("get")
    ppg.add_argument("persona_id")

    p_vc = sub.add_parser("voice", help="查询音色与 TTS")
    s_vc = p_vc.add_subparsers(dest="action", metavar="<action>")
    s_vc.add_parser("list")

    p_tp = sub.add_parser("type", help="查询视频类型规范目录")
    s_tp = p_tp.add_subparsers(dest="action", metavar="<action>")
    s_tp.add_parser("list")

    p_mat = sub.add_parser("material", help="检索素材源")
    s_mat = p_mat.add_subparsers(dest="action", metavar="<action>")
    pms = s_mat.add_parser("search")
    pms.add_argument("query")
    pms.add_argument("--top-k", type=int, default=8)
    pms.add_argument("--media-type", default="all")

    p_sub = sub.add_parser("subtitle", help="字幕管线辅助查询")
    s_sub = p_sub.add_subparsers(dest="action", metavar="<action>")
    psubs = s_sub.add_parser("get")
    psubs.add_argument("project_id")

    # ── 11. 插件与供应商 ──
    p_pl = sub.add_parser("plugin", help="插件管理（list/health/contributions/enable/disable）")
    s_pl = p_pl.add_subparsers(dest="action", metavar="<action>")
    s_pl.add_parser("list")
    s_pl.add_parser("health")
    plc = s_pl.add_parser("contributions")
    plc.add_argument("--kind", default="")
    plc.add_argument("--slot", default="")
    plc.add_argument("--owner", default="")
    for act in ("enable", "disable"):
        p = s_pl.add_parser(act)
        p.add_argument("plugin_id")

    p_pv = sub.add_parser("provider", help="模型/TTS/视觉供应商状态与 Schema")
    s_pv = p_pv.add_subparsers(dest="action", metavar="<action>")
    s_pv.add_parser("list")
    s_pv.add_parser("schemas")

    # ── 12. 技能文档与提示词分发 ──
    p_sd = sub.add_parser("skill-doc", help="查看或安装面向外部 AI 的 SKILL.md")
    s_sd = p_sd.add_subparsers(dest="action", metavar="<action>")
    s_sd.add_parser("path", help="输出 SKILL.md 本地绝对路径")
    s_sd.add_parser("print", help="输出 SKILL.md 全文")
    psdi = s_sd.add_parser("install", help="安装 SKILL.md 到外部 Agent 技能目录")
    psdi.add_argument("--target", default="", help="目标目录（默认 ~/.agents/skills/clipwright-cli）")
    psdi.add_argument("--force", action="store_true", help="覆盖已存在的 SKILL.md")

    p_pr = sub.add_parser("prompt", help="生成可直接粘贴给外部 Agent 的接管提示词")
    p_pr.add_argument(
        "--agent",
        default="generic",
        choices=["generic", "claude", "codex", "openclaw", "stage"],
    )

    return parser


def _emit_ok(command: str, data: Any, *, as_json: bool, quiet: bool) -> int:
    if quiet:
        return EXIT_OK
    if as_json:
        print(json.dumps({"ok": True, "command": command, "data": data}, ensure_ascii=False))
    else:
        if isinstance(data, str):
            print(data)
        else:
            print(json.dumps(data, ensure_ascii=False, indent=2))
    return EXIT_OK


def _emit_error(err: CliError, *, as_json: bool) -> int:
    if as_json:
        print(json.dumps(err.to_dict(), ensure_ascii=False))
    else:
        print(f"错误 [{err.code}]: {err.message}", file=sys.stderr)
    return err.exit_code


def _require_action(ns: argparse.Namespace, domain: str) -> str:
    act = getattr(ns, "action", None)
    if not act:
        raise _ArgParseError(f"{domain} 需要指定子操作，运行 `cw {domain} --help` 查看")
    return str(act)


def _handle_skill_doc(ns: argparse.Namespace) -> tuple[str, Any]:
    act = _require_action(ns, "skill-doc")
    if not SKILL_DOC_PATH.is_file():
        raise CliError(f"未找到 SKILL.md: {SKILL_DOC_PATH}", code="missing_skill_doc", exit_code=EXIT_TASK_FAILED)
    if act == "path":
        return "skill-doc.path", {"path": str(SKILL_DOC_PATH)}
    if act == "print":
        return "skill-doc.print", SKILL_DOC_PATH.read_text(encoding="utf-8")
    if act == "install":
        dest_dir = (
            Path(ns.target).expanduser().resolve()
            if ns.target
            else (Path.home() / ".agents" / "skills" / "clipwright-cli")
        )
        dest_file = dest_dir / "SKILL.md"
        if dest_file.exists() and not ns.force:
            raise CliError(
                f"目标文件已存在（传 --force 覆盖）: {dest_file}",
                code="already_exists",
                exit_code=EXIT_INVALID_ARGS,
            )
        dest_dir.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(SKILL_DOC_PATH, dest_file)
        installed_files = [str(dest_file)]
        ref_src = SKILL_DOC_PATH.parent / "REFERENCE.md"
        if ref_src.is_file():
            ref_dst = dest_dir / "REFERENCE.md"
            shutil.copyfile(ref_src, ref_dst)
            installed_files.append(str(ref_dst))
        return "skill-doc.install", {
            "installed_to": str(dest_file),
            "installed_files": installed_files,
            "source": str(SKILL_DOC_PATH),
        }
    raise _ArgParseError(f"未知 skill-doc 子命令: {act}")


def _handle_prompt(ns: argparse.Namespace, *, url: str, token: str) -> tuple[str, Any]:
    api_url, api_token = resolve_effective_api_info(
        client_api_url=url,
        client_api_token=token,
    )
    prompts = build_agent_prompts(api_url=api_url, api_token=api_token)
    kind = ns.agent
    if kind in ("claude", "codex", "openclaw"):
        key = "agents"
    elif kind == "stage":
        key = "stage_dispatch"
    else:
        key = "generic"
    return f"prompt.{kind}", prompts[key]


def _execute_http_command(
    ns: argparse.Namespace,
    client: ClipwrightHttpClient,
    *,
    as_json: bool,
) -> tuple[str, Any, int]:
    domain = ns.domain

    if domain in ("status", "health"):
        data = client.request_json("GET", "/health")
        return domain, data, EXIT_OK

    if domain == "doctor":
        health = client.request_json("GET", "/health")
        stages = client.request_json("GET", "/api/task/stages")
        plugins = client.request_json("GET", "/api/plugin/health")
        tools = client.request_json("GET", "/api/tools")
        return "doctor", {
            "url": client.config.base_url,
            "token_configured": bool(client.config.token),
            "health": health,
            "stages_count": stages.get("count", len(stages.get("stages") or [])),
            "stages": [s.get("stage") for s in (stages.get("stages") or [])],
            "tools_count": tools.get("count", 0),
            "plugin_health": plugins.get("overall", "unknown"),
        }, EXIT_OK

    if domain == "task":
        act = _require_action(ns, "task")
        if act == "create":
            extra = load_json_arg(ns.extra, default={}) if ns.extra else {}
            if not isinstance(extra, dict):
                raise _ArgParseError("--extra 必须是 JSON 对象")
            body = {
                "topic": ns.topic,
                "persona_id": ns.persona,
                "category_plugin_id": ns.category,
                "duration_sec": ns.duration,
                "session_id": ns.session_id,
                "plan_only": not bool(ns.start),
                "extra": extra,
            }
            return "task.create", client.request_json("POST", "/api/task", json_body=body), EXIT_OK
        if act == "list":
            return "task.list", client.request_json("GET", "/api/task"), EXIT_OK
        if act == "get":
            return "task.get", client.request_json("GET", f"/api/task/{ns.task_id}"), EXIT_OK
        if act == "result":
            return "task.result", client.request_json("GET", f"/api/task/{ns.task_id}/result"), EXIT_OK
        if act in ("pause", "resume", "cancel", "to-project"):
            return f"task.{act}", client.request_json("POST", f"/api/task/{ns.task_id}/{act}"), EXIT_OK
        if act == "questions":
            return "task.questions", client.request_json("GET", f"/api/task/{ns.task_id}/questions"), EXIT_OK
        if act == "inject":
            return "task.inject", client.request_json(
                "POST", f"/api/task/{ns.task_id}/inject", json_body={"text": ns.text},
            ), EXIT_OK
        if act == "answer":
            body: dict[str, Any] = {"question_id": ns.question_id}
            if ns.option_id is not None:
                body["option_id"] = ns.option_id
            if ns.text is not None:
                body["text"] = ns.text
            return "task.answer", client.request_json(
                "POST", f"/api/task/{ns.task_id}/answer", json_body=body,
            ), EXIT_OK
        if act == "events":
            if ns.stream:
                count = 0
                for ev in client.stream_sse(
                    f"/api/task/{ns.task_id}/events/stream",
                    params={"since_seq": ns.since_seq},
                ):
                    print(json.dumps(ev, ensure_ascii=False), flush=True)
                    count += 1
                    if ev.get("kind") == "task_end" or ev.get("event") == "task_end":
                        break
                return "task.events", {"streamed": count}, EXIT_OK
            return "task.events", client.request_json(
                "GET", f"/api/task/{ns.task_id}/events", params={"since_seq": ns.since_seq},
            ), EXIT_OK
        if act == "wait":
            last_ev: dict[str, Any] = {}
            for ev in client.stream_sse(
                f"/api/task/{ns.task_id}/events/stream",
                params={"since_seq": ns.since_seq},
            ):
                last_ev = ev
                if ns.stream:
                    print(json.dumps(ev, ensure_ascii=False), flush=True)
                kind = str(ev.get("kind") or ev.get("event") or "")
                if kind in ("task_end", "waiting_user", "question"):
                    break
            status_kind = str(last_ev.get("kind") or last_ev.get("event") or "")
            detail = last_ev.get("detail") if isinstance(last_ev.get("detail"), dict) else {}
            if status_kind in ("waiting_user", "question") or detail.get("error"):
                return "task.wait", {"terminal_event": last_ev}, EXIT_TASK_FAILED
            return "task.wait", {"terminal_event": last_ev}, EXIT_OK

    if domain == "agent":
        act = _require_action(ns, "agent")
        if act == "list":
            return "agent.list", client.request_json("GET", "/api/task/stages"), EXIT_OK
        if act == "run":
            inputs_obj = load_json_arg(ns.inputs, default={}) if ns.inputs else {}
            args_obj = load_json_arg(ns.args, default={}) if ns.args else {}
            if not isinstance(inputs_obj, dict) or not isinstance(args_obj, dict):
                raise _ArgParseError("--inputs 与 --args 必须是 JSON 对象")
            body = {
                "brief": ns.brief,
                "inputs": inputs_obj,
                "input_refs": list(ns.input_refs or []),
                "args": args_obj,
                "timeout_sec": ns.timeout_sec,
                "dry_run": bool(ns.dry_run),
                "merge": not bool(ns.no_merge),
                "refresh": bool(ns.refresh),
            }
            data = client.request_json(
                "POST", f"/api/task/{ns.task_id}/stages/{ns.stage}/run", json_body=body,
            )
            st = str(((data.get("result") or {}) if isinstance(data, dict) else {}).get("status") or "")
            exit_c = EXIT_TASK_FAILED if st == "failed" else EXIT_OK
            return f"agent.run.{ns.stage}", data, exit_c
        if act == "blackboard":
            return "agent.blackboard", client.request_json(
                "GET",
                f"/api/task/{ns.task_id}/blackboard",
                params={"include_values": "true" if ns.include_values else "false"},
            ), EXIT_OK
        if act == "runs":
            return "agent.runs", client.request_json("GET", f"/api/task/{ns.task_id}/runs"), EXIT_OK
        if act == "inspect":
            return "agent.inspect", client.request_json(
                "GET", f"/api/task/{ns.task_id}/runs/{ns.run_id}",
            ), EXIT_OK
        if act == "message":
            return "agent.message", client.request_json(
                "POST",
                f"/api/task/{ns.task_id}/runs/{ns.run_id}/message",
                json_body={"text": ns.text},
            ), EXIT_OK
        if act == "replay":
            return "agent.replay", client.request_json(
                "POST", f"/api/task/{ns.task_id}/runs/{ns.run_id}/replay",
            ), EXIT_OK
        if act == "subagents":
            return "agent.subagents", client.request_json("GET", f"/api/task/{ns.task_id}/subagents"), EXIT_OK

    if domain == "tool":
        act = _require_action(ns, "tool")
        if act == "list":
            params: dict[str, Any] = {}
            if ns.tier:
                params["tier"] = ns.tier
            if ns.available_only:
                params["available_only"] = "true"
            return "tool.list", client.request_json("GET", "/api/tools", params=params), EXIT_OK
        if act == "schema":
            return "tool.schema", client.request_json("GET", "/api/tools/schema"), EXIT_OK
        if act == "jobs":
            return "tool.jobs", client.request_json("GET", "/api/tool/jobs"), EXIT_OK
        if act == "run":
            tname = str(ns.name or "").strip()
            if tname in _DANGEROUS_TOOLS_BLOCKED:
                raise CliError(
                    f"CLI 禁止直接调用 dangerous 档工具: {tname}（须经执行网关与人工授权）",
                    code="dangerous_tool_blocked",
                    exit_code=EXIT_AUTH_DENIED,
                    status=403,
                )
            # 先查本地/远端权限档位，阻断任何标记为 dangerous 的工具
            try:
                from clipwright.tool.capabilities import resolve_any

                resolved = resolve_any(tname)
                if resolved is not None and str(getattr(resolved, "permission_tier", "")) == "dangerous":
                    raise CliError(
                        f"CLI 禁止直接调用 dangerous 档工具: {tname}",
                        code="dangerous_tool_blocked",
                        exit_code=EXIT_AUTH_DENIED,
                        status=403,
                    )
            except CliError:
                raise
            except Exception:  # noqa: BLE001 — 远端模式允许无本地注册表
                pass

            params_obj = load_json_arg(ns.params, default={})
            if not isinstance(params_obj, dict):
                raise _ArgParseError("--params 必须是 JSON 对象")
            return "tool.run", client.request_json(
                "POST", "/api/tool/execute", json_body={"name": tname, "params": params_obj},
            ), EXIT_OK

    if domain == "skill":
        act = _require_action(ns, "skill")
        if act == "list":
            return "skill.list", client.request_json("GET", "/api/skill/list"), EXIT_OK
        if act == "run":
            params_obj = load_json_arg(ns.params, default={})
            if not isinstance(params_obj, dict):
                raise _ArgParseError("--params 必须是 JSON 对象")
            return "skill.run", client.request_json(
                "POST", "/api/skill/execute", json_body={"name": ns.name, "params": params_obj},
            ), EXIT_OK

    if domain == "project":
        act = _require_action(ns, "project")
        if act == "list":
            return "project.list", client.request_json("GET", "/api/project"), EXIT_OK
        if act == "get":
            return "project.get", client.request_json("GET", f"/api/project/{ns.project_id}"), EXIT_OK
        if act == "delete":
            return "project.delete", client.request_json("DELETE", f"/api/project/{ns.project_id}"), EXIT_OK
        if act == "timeline":
            data = client.request_json("GET", f"/api/project/{ns.project_id}")
            return "project.timeline", (data.get("timeline") if isinstance(data, dict) else data), EXIT_OK
        if act == "create":
            extra = load_json_arg(ns.extra, default={}) if ns.extra else {}
            if not isinstance(extra, dict):
                raise _ArgParseError("--extra 必须是 JSON 对象")
            body = {"name": ns.name, **extra}
            return "project.create", client.request_json("POST", "/api/project", json_body=body), EXIT_OK
        if act == "memory":
            if ns.append:
                return "project.memory.append", client.request_json(
                    "POST", f"/api/project/{ns.project_id}/memory/append", json_body={"text": ns.append},
                ), EXIT_OK
            return "project.memory", client.request_json("GET", f"/api/project/{ns.project_id}/memory"), EXIT_OK

    if domain == "workspace":
        act = _require_action(ns, "workspace")
        if act == "tree":
            return "workspace.tree", client.request_json("GET", f"/api/workspace/{ns.workspace_id}/tree"), EXIT_OK
        if act == "media-tree":
            return "workspace.media-tree", client.request_json(
                "GET", f"/api/workspace/{ns.workspace_id}/media-tree",
            ), EXIT_OK
        if act == "artifacts":
            return "workspace.artifacts", client.request_json(
                "GET", f"/api/artifacts/{ns.workspace_id}",
            ), EXIT_OK
        if act == "read-artifact":
            return "workspace.read-artifact", client.request_json(
                "GET", f"/api/artifacts/{ns.workspace_id}/read", params={"path": ns.artifact_path},
            ), EXIT_OK
        if act == "index":
            return "workspace.index", client.request_json(
                "POST", f"/api/workspace/{ns.workspace_id}/index",
            ), EXIT_OK
        if act == "upload":
            fp = Path(ns.file_path).expanduser()
            if not fp.is_file():
                raise _ArgParseError(f"待上传文件不存在: {fp}")
            with fp.open("rb") as fh:
                data = client.request_json(
                    "POST",
                    f"/api/workspace/{ns.workspace_id}/upload",
                    params={"kind": ns.kind, "overwrite": "true" if ns.overwrite else "false"},
                    files={"file": (fp.name, fh)},
                )
            return "workspace.upload", data, EXIT_OK

    if domain == "edit":
        act = _require_action(ns, "edit")
        if act == "proposals":
            body = load_json_arg(ns.body, default={}) if ns.body else {}
            if ns.op == "list":
                return "edit.proposals.list", client.request_json(
                    "GET", f"/api/project/{ns.project_id}/edit-proposals",
                ), EXIT_OK
            if ns.op == "create":
                return "edit.proposals.create", client.request_json(
                    "POST", f"/api/project/{ns.project_id}/edit-proposals", json_body=body,
                ), EXIT_OK
            if ns.op in ("apply", "undo"):
                if not ns.proposal_id:
                    raise _ArgParseError(f"edit proposals {ns.op} 需要 --proposal-id")
                return f"edit.proposals.{ns.op}", client.request_json(
                    "POST",
                    f"/api/project/{ns.project_id}/edit-proposals/{ns.proposal_id}/{ns.op}",
                    json_body=body,
                ), EXIT_OK
        if act == "speech-plan":
            if ns.op == "get":
                return "edit.speech-plan.get", client.request_json(
                    "GET", f"/api/task/{ns.task_id}/speech-edit-plan",
                ), EXIT_OK
            body = load_json_arg(ns.body, default={})
            return "edit.speech-plan.patch", client.request_json(
                "PATCH", f"/api/task/{ns.task_id}/speech-edit-plan", json_body=body,
            ), EXIT_OK

    if domain == "render":
        act = _require_action(ns, "render")
        if act == "presets":
            return "render.presets", client.request_json("GET", "/api/render/presets"), EXIT_OK
        if act == "backends":
            return "render.backends", client.request_json("GET", "/api/render/backends"), EXIT_OK
        if act == "queue":
            return "render.queue", client.request_json("GET", "/api/render/queue"), EXIT_OK
        if act == "start":
            body = load_json_arg(ns.body, default={}) if ns.body else {}
            if not isinstance(body, dict):
                raise _ArgParseError("--body 必须是 JSON 对象")
            if ns.project_id:
                body.setdefault("project_id", ns.project_id)
            return "render.start", client.request_json("POST", "/api/render/start", json_body=body), EXIT_OK
        if act == "status":
            return "render.status", client.request_json("GET", f"/api/render/status/{ns.render_id}"), EXIT_OK
        if act == "wait":
            last_ev: dict[str, Any] = {}
            for ev in client.stream_sse(f"/api/render/queue/stream/{ns.task_id}"):
                last_ev = ev
                if ns.stream:
                    print(json.dumps(ev, ensure_ascii=False), flush=True)
                if str(ev.get("status") or "") in ("completed", "done", "failed", "cancelled"):
                    break
            st = str(last_ev.get("status") or "")
            return "render.wait", {"terminal_event": last_ev}, (
                EXIT_TASK_FAILED if st in ("failed", "cancelled") else EXIT_OK
            )
        if act == "download":
            return "render.download", client.download_file(
                f"/api/render/download/{ns.filename}", Path(ns.output),
            ), EXIT_OK

    if domain == "persona":
        act = _require_action(ns, "persona")
        if act == "list":
            return "persona.list", client.request_json("GET", "/api/persona"), EXIT_OK
        if act == "get":
            return "persona.get", client.request_json("GET", f"/api/persona/{ns.persona_id}"), EXIT_OK

    if domain == "voice":
        act = _require_action(ns, "voice")
        if act == "list":
            return "voice.list", client.request_json("GET", "/api/voice/list"), EXIT_OK

    if domain == "type":
        act = _require_action(ns, "type")
        if act == "list":
            return "type.list", client.request_json("GET", "/api/type"), EXIT_OK

    if domain == "material":
        act = _require_action(ns, "material")
        if act == "search":
            return "material.search", client.request_json(
                "GET",
                "/api/material/search",
                params={"q": ns.query, "top_k": ns.top_k, "media_type": ns.media_type},
            ), EXIT_OK

    if domain == "subtitle":
        act = _require_action(ns, "subtitle")
        if act == "get":
            return "subtitle.get", client.request_json(
                "GET", f"/api/project/{ns.project_id}/subtitles",
            ), EXIT_OK

    if domain == "plugin":
        act = _require_action(ns, "plugin")
        if act == "list":
            return "plugin.list", client.request_json("GET", "/api/plugin/list"), EXIT_OK
        if act == "health":
            return "plugin.health", client.request_json("GET", "/api/plugin/health"), EXIT_OK
        if act == "contributions":
            params: dict[str, Any] = {}
            if ns.kind:
                params["kind"] = ns.kind
            if ns.slot:
                params["slot"] = ns.slot
            if ns.owner:
                params["owner"] = ns.owner
            return "plugin.contributions", client.request_json(
                "GET", "/api/plugin/contributions", params=params,
            ), EXIT_OK
        if act in ("enable", "disable"):
            return f"plugin.{act}", client.request_json(
                "POST", f"/api/plugin/{ns.plugin_id}/{act}",
            ), EXIT_OK

    if domain == "provider":
        act = _require_action(ns, "provider")
        if act == "list":
            return "provider.list", client.request_json("GET", "/api/providers/available"), EXIT_OK
        if act == "schemas":
            return "provider.schemas", client.request_json("GET", "/api/providers/schemas"), EXIT_OK

    raise _ArgParseError(f"未处理的命令组合: {domain}")


class CliBridgeExtension:
    """实现 CLI_EXTENSION 协议的插件命令分发器（可注入 httpx.BaseTransport 供测试）。"""

    def __init__(self, *, transport: Optional[httpx.BaseTransport] = None) -> None:
        self._transport = transport

    def list_commands(self) -> list[str]:
        return list(TOP_LEVEL_COMMANDS)

    def dispatch(self, argv: Sequence[str]) -> int:
        as_json = "--json" in argv
        try:
            gcfg, clean_argv = _extract_global_flags(argv)
            as_json = bool(gcfg["as_json"])
            quiet = bool(gcfg["quiet"])

            parser = build_parser()
            if not clean_argv:
                if as_json:
                    return _emit_ok(
                        "help",
                        {"commands": list(TOP_LEVEL_COMMANDS), "usage": "cw <command> --help"},
                        as_json=True,
                        quiet=quiet,
                    )
                parser.print_help()
                return EXIT_OK

            try:
                ns = parser.parse_args(clean_argv)
            except SystemExit as exc:
                return int(exc.code) if isinstance(exc.code, int) else EXIT_OK

            if not ns.domain:
                parser.print_help()
                return EXIT_OK

            # 纯本地命令：无需连通后端即可运行
            if ns.domain == "skill-doc":
                cmd_name, data = _handle_skill_doc(ns)
                return _emit_ok(cmd_name, data, as_json=as_json, quiet=quiet)
            if ns.domain == "prompt":
                cmd_name, data = _handle_prompt(ns, url=gcfg["url"], token=gcfg["token"])
                return _emit_ok(cmd_name, data, as_json=as_json, quiet=quiet)

            conn = resolve_connection(
                url=gcfg["url"],
                token=gcfg["token"],
                timeout_sec=gcfg["timeout"],
            )
            with ClipwrightHttpClient(conn, transport=self._transport) as client:
                cmd_name, data, exit_code = _execute_http_command(ns, client, as_json=as_json)
            if exit_code != EXIT_OK:
                if as_json:
                    print(json.dumps({
                        "ok": False,
                        "command": cmd_name,
                        "data": data,
                        "error": {"code": "task_not_completed", "message": "任务未正常完成或等待人工确认"},
                    }, ensure_ascii=False))
                else:
                    print(json.dumps(data, ensure_ascii=False, indent=2), file=sys.stderr)
                return exit_code
            return _emit_ok(cmd_name, data, as_json=as_json, quiet=quiet)

        except CliError as exc:
            return _emit_error(exc, as_json=as_json)
        except Exception as exc:  # noqa: BLE001 — 严禁裸 Traceback 污染 --json stdout
            return _emit_error(
                CliError(f"未预期异常: {type(exc).__name__}: {exc}", code="internal_error"),
                as_json=as_json,
            )


__all__ = [
    "TOP_LEVEL_COMMANDS",
    "build_parser",
    "CliBridgeExtension",
]

"""外部 Agent 接管提示词构建器（M3-03 · CLI-06 / CLI-07）。

由前端顶部栏 `[CLI]` 小面板（经只读工具 `cli_bridge_info`）与命令行 `cw prompt` 共用，
确保界面复制的提示词与 CLI 输出同源一致。

按用户 2026-12-30 裁定：直接内联当前配置的 `CLIPWRIGHT_API_TOKEN`（未配置时自然省略），
让用户点击复制后即可直接粘贴给外部 Agent 开箱使用。
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

SKILL_DOC_PATH = Path(__file__).resolve().parent / "SKILL.md"


def resolve_effective_api_info(
    *,
    client_api_url: str = "",
    client_api_token: str = "",
) -> tuple[str, str]:
    """解析当前有效后端 URL 与 API Token（前端传入优先，其次后端 settings/env）。"""
    try:
        from clipwright.config import settings

        default_port = int(getattr(settings, "port", 8080) or 8080)
        srv_token = str(getattr(settings, "api_token", "") or "").strip()
    except Exception:  # noqa: BLE001
        default_port = 8080
        srv_token = ""

    url = (
        str(client_api_url or "").strip()
        or str(os.environ.get("CLIPWRIGHT_API_URL") or "").strip()
        or f"http://localhost:{default_port}"
    ).rstrip("/")
    token = (
        str(client_api_token or "").strip()
        or srv_token
        or str(os.environ.get("CLIPWRIGHT_API_TOKEN") or "").strip()
    )
    return url, token


def _auth_flags(api_url: str, api_token: str) -> str:
    base = f"--url {api_url}"
    if api_token:
        return f"{base} --token {api_token}"
    return base


def _env_block(api_url: str, api_token: str) -> str:
    lines = [f'export CLIPWRIGHT_API_URL="{api_url}"']
    if api_token:
        lines.append(f'export CLIPWRIGHT_API_TOKEN="{api_token}"')
    return "\n".join(lines)


def build_agent_prompts(
    *,
    api_url: str,
    api_token: str = "",
    skill_path: str | Path | None = None,
) -> dict[str, str]:
    """生成三套场景化外部 Agent 接管提示词。"""
    sp = str(Path(skill_path).resolve() if skill_path else SKILL_DOC_PATH)
    flags = _auth_flags(api_url, api_token)
    env_lines = _env_block(api_url, api_token)
    token_line = f"- API Token: `{api_token}`\n" if api_token else "- API Token: 未启用令牌（本地直连）\n"

    prompt_generic = (
        "请接管本地 Clipwright 视频编排引擎来协助我制作与剪辑视频。\n\n"
        "## 连接信息\n"
        f"- 后端地址: `{api_url}`\n"
        f"{token_line}"
        f"- CLI 命令: `cw`（完整名 `clipwright-cli`，或 `python -m clipwright.cli`）\n"
        f"- 完整技能说明书（务必先阅读）: `{sp}`\n\n"
        "## 第一步（立即执行）\n"
        f"1. 先阅读 `{sp}` 了解全部命令、阶段契约与退出码；\n"
        f"2. 运行 `cw {flags} doctor --json` 确认后端与已启用阶段 Agent 就绪；\n"
        "3. 根据我的需求选择：\n"
        "   - 整片托管：`cw task create` → `cw task wait --stream` → `cw render start`；\n"
        "   - 自由编排（推荐）：`cw agent run structure|material|edit|animation|audio|quality` 自由调度各子 Agent，并用 `cw tool run video_timeline_grid` 看片定位切点。\n"
        "4. 所有机器读取一律附加 `--json`，需要实时进度时附加 `--stream`。"
    )

    prompt_agents = (
        "# Claude Code / Codex / OpenClaw 一键接入 Clipwright\n\n"
        "## 1) 设置环境变量（当前终端会话）\n"
        f"```bash\n{env_lines}\n```\n\n"
        "## 2) 安装 Skill 到你的 Agent 技能目录（可选，装一次永久生效）\n"
        "```bash\n"
        "cw skill-doc install\n"
        "# 或直接读取原文件：\n"
        f"# {sp}\n"
        "```\n\n"
        "## 3) 直接发给 Agent 的开工指令\n"
        f"请先阅读 `{sp}`，然后运行 `cw {flags} doctor --json` 与 `cw {flags} agent list --json` 检查 Clipwright 状态，准备就绪后听我指示调度各阶段 Agent 剪辑视频。"
    )

    prompt_stage_dispatch = (
        "# 外部 Agent 自由调度各阶段子 Agent 速查\n\n"
        f"# 0. 健康检查与列出阶段\n"
        f"cw {flags} doctor --json\n"
        f"cw {flags} agent list --json\n\n"
        f"# 1. 创建任务容器（不自动跑全流程，由你亲自调度）\n"
        f'cw {flags} task create --topic "你的视频主题" --plan-only --json\n\n'
        f"# 2. 用时间轴网格工具先看清长视频结构\n"
        f'cw {flags} tool run video_timeline_grid --params \'{{"video_path":"materials/video/raw.mp4"}}\' --json\n\n'
        f"# 3. 按需自由调度任意单个阶段子 Agent（可随时读黑板/重跑/追问）\n"
        f'cw {flags} agent run structure --task <TASK_ID> --brief "拆分 6 个场景" --json\n'
        f'cw {flags} agent run material  --task <TASK_ID> --brief "优先工作区实拍，其余走 Pexels 共享池" --json\n'
        f'cw {flags} agent blackboard    --task <TASK_ID> --json\n'
        f'cw {flags} agent run edit      --task <TASK_ID> --brief "按旁白节奏粗剪" --json\n'
        f'cw {flags} agent run animation --task <TASK_ID> --brief "关键数据处加图表动画" --json\n'
        f'cw {flags} agent run audio     --task <TASK_ID> --brief "配音混音并对齐字幕" --json\n'
        f'cw {flags} agent run quality   --task <TASK_ID> --json\n\n'
        f"# 4. 渲染交付\n"
        f"cw {flags} render start --project <PROJECT_ID> --json"
    )

    return {
        "generic": prompt_generic,
        "agents": prompt_agents,
        "stage_dispatch": prompt_stage_dispatch,
    }


def build_cli_info_payload(
    *,
    client_api_url: str = "",
    client_api_token: str = "",
) -> dict[str, Any]:
    """构建供前端顶部栏 `[CLI]` 小面板消费的结构化信息（只读）。"""
    from clipwright.schema.stage import STAGE_NAMES

    api_url, api_token = resolve_effective_api_info(
        client_api_url=client_api_url,
        client_api_token=client_api_token,
    )
    prompts = build_agent_prompts(api_url=api_url, api_token=api_token)
    return {
        "status_badge": f"CLI 就绪 · {len(STAGE_NAMES)} 个阶段 Agent 可调度",
        "api_url": api_url,
        "api_token": api_token,
        "token_configured": bool(api_token),
        "stages": list(STAGE_NAMES),
        "skill_path": str(SKILL_DOC_PATH),
        "prompt_generic": prompts["generic"],
        "prompt_agents": prompts["agents"],
        "prompt_stage_dispatch": prompts["stage_dispatch"],
    }


__all__ = [
    "SKILL_DOC_PATH",
    "resolve_effective_api_info",
    "build_agent_prompts",
    "build_cli_info_payload",
]

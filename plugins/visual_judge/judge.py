"""VLM 视觉体检插件核心实现（M4-BE-1 · Plugin 层）。

严守插件化边界：
- 具体的 5 维度视觉打分与缺陷检测逻辑全部落在插件层；
- 输出符合中立 `JudgeVerdict` 字典契约，供 Engine 决定是否触发 Stage B 局部修复或幕 Subagent 重录；
- 先执行确定性规则初检（检测未转义 `\\n`、画布越界、空图源/外链拦截、极小字号），
  若外部传入 VLM 回调或帧图，则融合多模态评分。
"""

from __future__ import annotations

import re
from typing import Any, Awaitable, Callable, Optional

from clipwright.schema.tool import ToolExecResult, ToolStatus
from clipwright.tool.base import BaseTool

_LITERAL_ESCAPED_NL = re.compile(r"\\n|\\t|\\r")
_EXTERNAL_URL_RE = re.compile(r"^https?://", re.IGNORECASE)


def evaluate_visual_rules(
    *,
    mg_def: Optional[dict[str, Any]] = None,
    texts: Optional[list[str]] = None,
    frame_paths: Optional[list[str]] = None,
    canvas_width: int = 1920,
    canvas_height: int = 1080,
) -> dict[str, Any]:
    """确定性视觉体检规则（无需网络即可抓出未转义 \\n、越界、外链图片与过小字号）。"""
    issues: list[dict[str, Any]] = []
    dims = {
        "layout": 5.0,
        "readability": 5.0,
        "subject_fidelity": 5.0,
        "text_hygiene": 5.0,
        "aesthetic_harmony": 5.0,
    }

    def _add_issue(code: str, dim: str, penalty: float, message: str, suggested_fix: str, severity: str = "error") -> None:
        dims[dim] = max(1.0, round(dims[dim] - penalty, 2))
        issues.append({
            "code": code,
            "dimension": dim,
            "severity": severity,
            "message": message,
            "suggested_fix": suggested_fix,
        })

    # 1. 独立文本列表检查（台词/字幕/引文）
    for idx, txt in enumerate(texts or []):
        s = str(txt or "")
        if _LITERAL_ESCAPED_NL.search(s):
            _add_issue(
                "escaped_newline_leak",
                "text_hygiene",
                2.5,
                f"文本第 {idx + 1} 项包含字面转义符（如 \\n）：{s[:40]}",
                "将字面 '\\n' 替换为真实换行符或拆分为两行元素",
            )

    # 2. 结构化 mg_def 几何与安全体检
    if isinstance(mg_def, dict):
        w = int(mg_def.get("width") or canvas_width)
        h = int(mg_def.get("height") or canvas_height)
        elements = mg_def.get("elements") or []
        if not elements:
            _add_issue(
                "empty_elements",
                "layout",
                3.0,
                "mg_def.elements 为空，画面无可见内容",
                "补充至少一个标题或主体元素",
            )
        for idx, el in enumerate(elements):
            if not isinstance(el, dict):
                continue
            etype = str(el.get("type") or "")
            if etype == "text":
                content = str(el.get("content") or "")
                if _LITERAL_ESCAPED_NL.search(content):
                    _add_issue(
                        "escaped_newline_leak",
                        "text_hygiene",
                        2.5,
                        f"元素 #{idx} 文本残留字面转义符：{content[:40]}",
                        "将 content 中的 '\\n' 替换为真实换行符",
                    )
                fs = el.get("font_size")
                if isinstance(fs, (int, float)) and fs < 18:
                    _add_issue(
                        "font_too_small",
                        "readability",
                        1.5,
                        f"元素 #{idx} 字号过小（{fs}px < 18px）",
                        "调大 font_size 至 >= 28px 以保证手机端可读",
                        severity="warning",
                    )
            if etype == "image":
                src = str(el.get("src") or "").strip()
                if not src:
                    _add_issue(
                        "missing_image_src",
                        "subject_fidelity",
                        3.0,
                        f"图片元素 #{idx} 缺少 src",
                        "绑定工作区已校验本地素材路径",
                    )
                elif _EXTERNAL_URL_RE.match(src):
                    _add_issue(
                        "external_image_url_blocked",
                        "subject_fidelity",
                        3.5,
                        f"图片元素 #{idx} 禁止使用外部 http(s) 链接：{src[:60]}",
                        "先经插件下载落盘到工作区 materials/ 再引用本地路径",
                    )
            x = el.get("x")
            y = el.get("y")
            ew = el.get("width")
            eh = el.get("height")
            if isinstance(x, (int, float)) and isinstance(ew, (int, float)):
                if x < -20 or x + ew > w + 20:
                    _add_issue(
                        "horizontal_overflow",
                        "layout",
                        2.0,
                        f"元素 #{idx} 水平越界（x={x}, width={ew}, canvas={w}）",
                        f"收紧 x 与 width 使元素完全落在 [40, {w - 40}] 安全区内",
                    )
            if isinstance(y, (int, float)) and isinstance(eh, (int, float)):
                if y < -20 or y + eh > h + 20:
                    _add_issue(
                        "vertical_overflow",
                        "layout",
                        2.0,
                        f"元素 #{idx} 垂直越界（y={y}, height={eh}, canvas={h}）",
                        f"收紧 y 与 height 使元素完全落在 [40, {h - 40}] 安全区内",
                    )

    avg_score = round(sum(dims.values()) / len(dims), 2)
    has_error = any(it.get("severity") == "error" for it in issues)
    passed = (not has_error) and avg_score >= 4.0

    repair_target = "none"
    if not passed:
        if any(it.get("code") in ("missing_image_src", "external_image_url_blocked") for it in issues):
            repair_target = "scene_agent"
        else:
            repair_target = "stage_b"

    return {
        "passed": passed,
        "score": avg_score,
        "dimensions": dims,
        "issues": issues,
        "repair_target": repair_target,
        "checked_frames": len(frame_paths or []),
    }


class VisualJudgeTool(BaseTool):
    name = "visual_judge"
    capability = "visual_judge"
    permission_tier = "costly"
    dry_run_capable = True
    supported_agents: tuple[str, ...] = ("master", "material", "animation", "quality", "scene")
    description = "对渲染帧或结构化动画执行 5 维度视觉体检并产出可执行修复定位（JudgeVerdict）"

    def __init__(
        self,
        *,
        vlm_evaluator: Optional[Callable[..., Awaitable[dict[str, Any]]]] = None,
    ) -> None:
        super().__init__()
        self._vlm_evaluator = vlm_evaluator

    async def execute(
        self,
        mg_def: Optional[dict[str, Any]] = None,
        texts: Optional[list[str]] = None,
        frame_paths: Optional[list[str]] = None,
        canvas_width: int = 1920,
        canvas_height: int = 1080,
        **kwargs: Any,
    ) -> ToolExecResult:
        verdict = evaluate_visual_rules(
            mg_def=mg_def,
            texts=texts,
            frame_paths=frame_paths,
            canvas_width=canvas_width,
            canvas_height=canvas_height,
        )
        if self._vlm_evaluator is not None and frame_paths:
            try:
                vlm_res = await self._vlm_evaluator(frame_paths=frame_paths, base_verdict=verdict)
                if isinstance(vlm_res, dict):
                    if isinstance(vlm_res.get("issues"), list):
                        verdict["issues"].extend(vlm_res["issues"])
                    if isinstance(vlm_res.get("score"), (int, float)):
                        verdict["score"] = round(min(verdict["score"], float(vlm_res["score"])), 2)
                    if vlm_res.get("passed") is False:
                        verdict["passed"] = False
                        if verdict["repair_target"] == "none":
                            verdict["repair_target"] = str(vlm_res.get("repair_target") or "stage_b")
            except Exception:
                # VLM 回调异常时保留确定性体检结果，不阻断流水线
                pass
        return ToolExecResult(
            status=ToolStatus.SUCCESS,
            tool_name=self.name,
            output=verdict,
        )

"""Adapters: legacy tool results -> first-class Observation/Failure."""
from __future__ import annotations

import re
from typing import Any

from .contracts import Failure, Observation


def _code_for(text: str) -> tuple[str, str]:
    t = text.lower()
    if "font" in t and ("font_face" in t or "未注册" in t):
        return "MG_FONT_UNREGISTERED", "typography"
    if "多行" in t or "y/bbox" in t:
        return "MG_LAYOUT_MULTILINE_OVERLAP", "layout"
    if "lint" in t:
        return "MG_HTML_LINT", "lint"
    if "expecting" in t or "json" in t and "parse" in t:
        return "MG_JSON_PARSE", "schema"
    if "shape" in t and "missing" in t:
        return "MG_SHAPE_MISSING", "schema"
    if "easing" in t:
        return "MG_EASING_UNSUPPORTED", "schema"
    return "MG_TOOL_FAILED", "tool"


def failures_from_mg_def(mg_def: dict[str, Any]) -> list[Failure]:
    out: list[Failure] = []
    for i, el in enumerate(mg_def.get("elements") or []):
        for j, kf in enumerate(el.get("keyframes") or []):
            for prop in ("x", "y", "content"):
                if prop in kf:
                    out.append(Failure(
                        "MG_KEYFRAME_LAYOUT_PROP", "schema", scope="element",
                        location={"element_index": i, "keyframe_index": j, "path": f"elements[{i}].keyframes[{j}].{prop}"},
                        expected="translate_x/translate_y（x/y/content 为静态字段）",
                        observed=kf.get(prop),
                        fix_hint="删除该 keyframe 的布局/文本字段，用 translate_* 表达运动",
                    ))
    return out


def failures_from_result(result: dict[str, Any]) -> list[Failure]:
    out: list[Failure] = []
    raw_issues = result.get("issues")
    if isinstance(raw_issues, list):
        for it in raw_issues:
            if not isinstance(it, dict):
                continue
            sev = str(it.get("severity") or "error").strip().lower()
            if sev not in ("error", "blocking", "fatal", "critical"):
                continue
            # 仅消费结构化视觉体检 issue（visual_judge），避免误伤普通工具输出的字符串 issues
            if not any(k in it for k in ("failure_id", "dimension", "code")):
                continue
            fid = str(it.get("failure_id") or it.get("code") or "MG_VISUAL_BLOCKING")
            category = str(it.get("dimension") or it.get("category") or "visual")
            observed = str(
                it.get("message") or it.get("observation") or it.get("code") or fid
            )
            loc: dict[str, Any] = {"failure_id": fid}
            if isinstance(it.get("element_index"), int):
                loc["element_index"] = int(it["element_index"])
            out.append(
                Failure(
                    "MG_VISUAL_BLOCKING",
                    category,
                    severity="blocking",
                    scope="artifact",
                    location=loc,
                    observed=observed,
                    fix_hint=str(it.get("suggested_fix") or observed),
                    retryable=True,
                )
            )
    errors = list(result.get("qa_errors") or [])
    if result.get("error"):
        errors.append(str(result["error"]))
    for text in errors:
        code, category = _code_for(str(text))
        loc = {}
        m = re.search(r"elements\[(\d+)\]", str(text))
        if m:
            loc["element_index"] = int(m.group(1))
        out.append(Failure(code, category, scope="element" if loc else "tool",
            location=loc, observed=str(text), fix_hint=str(text), retryable=True))
    return out


def observation_from_result(tool: str, result: Any) -> Observation:
    if not isinstance(result, dict):
        return Observation(tool=tool, status="ok" if result is not None else "failed",
            summary=str(result)[:300], data={"result": result})
    failures = tuple(failures_from_result(result))
    ok = bool(result.get("success")) and not any(f.severity == "blocking" for f in failures)
    return Observation(
        tool=tool,
        status="ok" if ok else "failed",
        summary=str(result.get("method") or result.get("error") or "done")[:300],
        artifact_ref=str(result.get("path") or result.get("preview", {}).get("path") or ""),
        failures=failures,
        data=result,
    )

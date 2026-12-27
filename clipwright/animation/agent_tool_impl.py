"""M1 handlers for animation Tool registry."""
from __future__ import annotations

from typing import Any

from clipwright.animation.agent_tools import bind_animation_tool
from clipwright.animation.brief import build_brief
from clipwright.animation.mg.semantic_layout import semantic_layout_errors
from clipwright.animation.prompting import build_animation_plan
from clipwright.animation.qa import qa_report


async def build_animation_brief(description: str = "", category_context: dict | None = None,
                                duration_sec: float = 4.0, **_: Any) -> dict[str, Any]:
    return build_brief(description, category_context, duration_sec).as_dict()


async def build_shot_plan(description: str = "", category_context: dict | None = None,
                          duration_sec: float = 4.0, **_: Any) -> dict[str, Any]:
    return build_animation_plan(description, category_context, duration_sec).as_dict()


async def build_draft_spec(description: str = "", text_content: str = "", **_: Any) -> dict[str, Any]:
    parts = [p.strip() for p in str(text_content).split("|") if p.strip()]
    return {"roles": [{"role": "hero" if i == 0 else "support", "content": p} for i, p in enumerate(parts)],
            "intent": description, "constraints": {"max_elements": 5, "duplicate_text": False}}


async def validate_layout(mg_def: dict | None = None, **_: Any) -> dict[str, Any]:
    errors = semantic_layout_errors(mg_def or {}, (mg_def or {}).get("params"))
    return {"ok": not errors, "errors": errors}


async def qa_mg(mg_def: dict | None = None, **_: Any) -> dict[str, Any]:
    return qa_report(mg_def or {})


async def repair_mg(mg_def: dict | None = None, errors: list[str] | None = None,
                    description: str = "", text_content: str = "", **_: Any) -> dict[str, Any]:
    from clipwright.animation.mg.generator import MGGenerator
    gen = MGGenerator()
    repaired = await gen._call_llm_repair(
        mg_def or {}, list(errors or [])[:10], description, text_content,
        {}, {}, {}, "",
    )
    return {"ok": bool(repaired), "mg_def": repaired or mg_def, "errors": errors or []}


async def render_preview(mg_def: dict | None = None, params: dict | None = None,
                         width: int = 1920, height: int = 1080, fps: float = 30.0, **_: Any) -> dict[str, Any]:
    import httpx
    async with httpx.AsyncClient(timeout=600) as client:
        from clipwright.config import settings
        base = f"http://127.0.0.1:{getattr(settings, 'port', 8080)}"
        resp = await client.post(f"{base}/api/animation/preview", json={
            "mg_json": mg_def or {}, "params": params or {},
            "width": width, "height": height, "fps": fps,
        })
        resp.raise_for_status()
        return resp.json()


async def research_sources(query: str = "", agent: Any = None, **_: Any) -> dict[str, Any]:
    from clipwright.animation.assets import gather_sources
    if agent is None:
        return {"sources": [], "note": "agent capability unavailable"}
    return {"sources": await gather_sources(agent, query)}


async def inspect_reference(video_path: str = "", out_dir: str = "", **_: Any) -> dict[str, Any]:
    import json
    import subprocess
    import sys
    if not video_path:
        return {"error": "video_path required"}
    script = "scripts/inspect_reference.py"
    args = [sys.executable, script, video_path]
    if out_dir:
        args += ["--out", out_dir]
    try:
        out = subprocess.check_output(args, cwd=".")
        raw = out.decode("utf-8", "ignore") or "{}"
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, dict) else {"error": "inspect_reference 非对象 JSON", "raw": raw}
    except (json.JSONDecodeError, ValueError, TypeError) as exc:
        return {"error": f"inspect_reference JSON 无法解析: {exc}"}
    except Exception as exc:
        return {"error": f"inspect_reference 执行失败: {exc}"}


async def generate_mg(description: str = "", text_content: str = "", persona_style: dict | None = None,
                      scene_context: dict | None = None, category_context: dict | None = None,
                      vision_prompt: str = "", web_context: str = "",
                      allow_opaque_background: bool = False, background_reason: str = "",
                      background_mode: str = "", background_value: str = "",
                      duration_s: float | None = None, duration_sec: float | None = None,
                      width: int = 1920, height: int = 1080, fps: float = 30.0, **_: Any) -> dict[str, Any]:
    from clipwright.animation.mg.generator import MGGenerator
    from clipwright.animation.mg_renderer import MGRenderer

    mode_norm = str(background_mode or "").strip().lower()
    eff_allow_opaque = bool(allow_opaque_background) or mode_norm in ("color", "image", "opaque")
    eff_dur = duration_s if duration_s is not None else duration_sec

    gen = MGGenerator()
    last: dict[str, Any] = {}
    for _ in range(2):
        last = await gen.generate(
            description=description, text_content=text_content,
            persona_style=persona_style or {}, scene_context=scene_context or {},
            category_context=category_context or {}, vision_prompt=vision_prompt,
            web_context=web_context, width=width, height=height, fps=fps,
            allow_opaque_background=eff_allow_opaque,
            duration_s=eff_dur,
        )
        if last.get("success") and last.get("mg_def"):
            mg_def = last["mg_def"]
            style_modified = False
            if mode_norm == "color" and background_value:
                mg_def.setdefault("style", {})["background"] = str(background_value)
                style_modified = True
            elif mode_norm == "image" and background_value:
                mg_def.setdefault("style", {})["background_image"] = str(background_value)
                style_modified = True
            elif mode_norm == "transparent":
                st = mg_def.setdefault("style", {})
                st["background"] = "transparent"
                st.pop("background_image", None)
                style_modified = True

            if style_modified:
                try:
                    eff_w = int(width or mg_def.get("width") or 1920)
                    eff_h = int(height or mg_def.get("height") or 1080)
                    eff_fps = float(fps or mg_def.get("fps") or 30.0)
                    last["html"] = MGRenderer.render(
                        mg_def, mg_def.get("params") or {},
                        width=eff_w, height=eff_h, fps=eff_fps,
                    )
                except Exception:
                    pass

            from clipwright.animation.agentic.adapters import failures_from_mg_def
            fs = failures_from_mg_def(mg_def)
            if fs:
                last["success"] = False
                last["qa_errors"] = [f.observed for f in fs]
                last["error"] = "keyframes 含静态字段 x/y/content"
            style_dict = mg_def.get("style") or {}
            last["background_decision"] = {
                "mode": mode_norm or ("opaque" if eff_allow_opaque else "transparent"),
                "reason": str(background_reason or ""),
                "value": str(
                    background_value
                    or style_dict.get("background_image")
                    or style_dict.get("background")
                    or "transparent"
                ),
            }
            return last
    return last




async def preview_html(mg_def: dict | None = None, params: dict | None = None,
                       width: int | None = None, height: int | None = None,
                       fps: float | None = None, out_dir: str | None = None,
                       root: str = ".", **_: Any) -> dict[str, Any]:
    from pathlib import Path
    from clipwright.animation.agentic.frames import write_preview_html
    mg = mg_def or {}
    eff_w = int(width or mg.get("width") or 1920)
    eff_h = int(height or mg.get("height") or 1080)
    eff_fps = float(fps or mg.get("fps") or 30.0)
    eff_params = params if params is not None else (mg.get("params") or {})
    target = Path(out_dir) if out_dir else None
    if target is not None and not target.is_absolute():
        target = Path(root or ".") / target
    path = write_preview_html(mg, eff_params, eff_w, eff_h, eff_fps, out_dir=target)
    return {
        "success": True,
        "path": str(path),
        "html": str(path),
        "render": False,
        "width": eff_w,
        "height": eff_h,
        "duration_sec": float(mg.get("duration_sec") or 0.0),
    }


def _aligned_backgrounds(items: list, times: list[float]) -> list[str | None]:
    """Select matching frames in local animation time and retain missing positions."""
    def path_of(item: Any) -> str | None:
        path = item.get("path") if isinstance(item, dict) else item
        return str(path) if path else None

    if not items:
        return [None] * len(times)
    if len(items) == 1:
        return [path_of(items[0])] * len(times)
    timed = []
    for item in items:
        if isinstance(item, dict):
            local_time = item.get("time_sec", item.get("time"))
            if isinstance(local_time, (int, float)) and path_of(item):
                timed.append((float(local_time), path_of(item)))
    if timed and (len(timed) == len(items) or all(isinstance(item, dict) for item in items)):
        return [min(timed, key=lambda sample: (abs(sample[0] - t), sample[0]))[1] for t in times]
    return [path_of(items[index]) if index < len(items) else None for index in range(len(times))]


import inspect


def _call_capture_compat(capture_fn, hp, times, base, eff_w, eff_h, geometry):
    """Pass evidence to current capture; tolerate third-party/legacy test doubles."""
    if "evidence" in inspect.signature(capture_fn).parameters:
        return capture_fn(hp, times, base, None, width=eff_w, height=eff_h, evidence=geometry)
    return capture_fn(hp, times, base, None, width=eff_w, height=eff_h)


async def capture_preview_frames(html_path: str = "", times: list[float] | None = None,
                                 background: str = "#111111",
                                 duration_sec: float | None = None,
                                 duration_s: float | None = None,
                                 width: int | None = None,
                                 height: int | None = None,
                                 mg_def: dict | None = None,
                                 out_dir: str | None = None,
                                 times_are_progress: bool | None = None,
                                 background_paths: list | None = None,
                                 background_frames: list | None = None,
                                 bg_frames: list | None = None,
                                 background_video: str = "",
                                 background_start_sec: float = 0.0,
                                 background_end_sec: float | None = None,
                                 background_required: bool = False,
                                 fps: float = 30.0,
                                 composite: bool = False,
                                 **_: Any) -> dict[str, Any]:
    import asyncio
    import math
    import re
    import tempfile
    from pathlib import Path

    from PIL import Image

    from clipwright.animation.agentic.frames import (
        capture_frames, composite_overlay_frames, extract_video_frames, times_from_progress,
    )

    hp = Path(html_path) if html_path else None
    if hp is None or not html_path or not hp.is_file():
        return {"success": False, "frames": [], "error": "html_path 不存在或未提供"}

    html_text = ""
    try:
        html_text = hp.read_text(encoding="utf-8", errors="ignore")
    except Exception:
        html_text = ""

    raw_dur = duration_sec if duration_sec is not None else (
        duration_s if duration_s is not None else (mg_def or {}).get("duration_sec")
    )
    if raw_dur is None:
        md = re.search(r'data-duration=["\']([0-9.]+)["\']', html_text)
        if md:
            try:
                raw_dur = float(md.group(1))
            except ValueError:
                raw_dur = None
    try:
        dur = max(0.01, float(raw_dur if raw_dur is not None else 1.0))
    except (TypeError, ValueError):
        dur = 1.0

    eff_w = int(width or (mg_def or {}).get("width") or 0)
    eff_h = int(height or (mg_def or {}).get("height") or 0)
    if not eff_w:
        mw = re.search(r'data-width=["\'](\d+)["\']', html_text)
        eff_w = int(mw.group(1)) if mw else 1920
    if not eff_h:
        mh = re.search(r'data-height=["\'](\d+)["\']', html_text)
        eff_h = int(mh.group(1)) if mh else 1080

    raw_times = []
    for item in times or []:
        try:
            value = float(item)
        except (TypeError, ValueError):
            continue
        if math.isfinite(value):
            raw_times.append(value)
    if not raw_times:
        resolved_times = times_from_progress(dur)
    elif times_are_progress is True or (times_are_progress is None and all(0.0 <= t <= 1.0 for t in raw_times)):
        resolved_times = times_from_progress(dur, raw_times)
    else:
        resolved_times = [min(dur, max(0.0, t)) for t in raw_times]

    base = Path(out_dir) if out_dir else Path(tempfile.mkdtemp(prefix="frames-", dir=hp.parent))
    base.mkdir(parents=True, exist_ok=True)
    geometry: list[dict[str, Any]] = []
    try:
        frames = await asyncio.to_thread(
            _call_capture_compat, capture_frames, hp, resolved_times, base, eff_w, eff_h, geometry,
        )
    except Exception as exc:
        return {"success": False, "frames": [], "evidence_status": "unavailable", "error": str(exc)[:500]}
    if len(frames) != len(resolved_times):
        return {"success": False, "frames": [], "evidence_status": "unavailable", "error": "抽帧数量不足"}

    raw_bg = background_paths if background_paths is not None else (
        background_frames if background_frames is not None else bg_frames
    )
    bg_video = background_video or (str((mg_def or {}).get("background_video") or "") if composite else "")
    if raw_bg:
        background_slots = _aligned_backgrounds(list(raw_bg), resolved_times)
    elif bg_video:
        # The source video window is half-open. At animation 100%, sample its last displayable frame.
        bg_start = float(background_start_sec)
        bg_end = float(background_end_sec) if background_end_sec is not None else bg_start + dur
        last = max(bg_start, bg_end - 1 / max(1.0, float(fps or 30.0)))
        source_times = [min(last, bg_start + t) for t in resolved_times]
        try:
            extracted = await asyncio.to_thread(
                extract_video_frames, bg_video, source_times, base / "source", keep_slots=True,
            )
            background_slots = [str(path) if path is not None else None for path in extracted]
        except Exception:
            background_slots = [None] * len(resolved_times)
    else:
        background_slots = [None] * len(resolved_times)

    def usable(path: str | None) -> bool:
        if not path:
            return False
        try:
            with Image.open(path) as img:
                img.verify()
        except (OSError, SyntaxError, ValueError):
            return False
        return True

    matte = base / "review_matte.png"
    try:
        Image.new("RGBA", (eff_w, eff_h), background).save(matte)
    except ValueError:
        Image.new("RGBA", (eff_w, eff_h), "#111111").save(matte)
    background_slots = [path if usable(path) else None for path in background_slots]
    aligned = [path or str(matte) for path in background_slots]
    display = await asyncio.to_thread(composite_overlay_frames, aligned, frames, base / "composited",
                                      width=eff_w, height=eff_h)
    backing = [str(path) for path in display]
    if geometry and any(item["backing_path"] != str(frame) for item, frame in zip(geometry, frames)):
        backing = [str(path) for path in await asyncio.to_thread(
            composite_overlay_frames, aligned, [item["backing_path"] for item in geometry], base / "backing",
            width=eff_w, height=eff_h,
        )]
    missing_background = (background_required or bool(raw_bg) or bool(bg_video)) and not all(background_slots)
    evidence_status = "incomplete_background" if missing_background else "complete"
    return {
        "success": len(display) == len(frames),
        "status": "degraded" if missing_background else "ok",
        "frames": [str(path) for path in display],
        "raw_frames": [str(path) for path in frames],
        "background_frames": background_slots,
        "backing_frames": backing,
        "geometry": geometry,
        "composited": any(background_slots),
        "background_required": bool(background_required),
        "evidence_status": evidence_status,
        "times": resolved_times,
        "width": eff_w,
        "height": eff_h,
        "duration_sec": dur,
    }


async def inspect_frames(frames: list[str] | None = None, brief: str = "", **_: Any) -> dict[str, Any]:
    from pathlib import Path
    from clipwright.animation.agentic.frames import inspect_frames as _inspect
    result = await _inspect([Path(f) for f in (frames or [])], brief)
    if not isinstance(result, dict):
        return {"findings": [], "success": False, "qa_errors": ["inspect_frames 返回非对象"]}
    findings = [f for f in (result.get("findings") or []) if isinstance(f, dict)]
    result["findings"] = findings
    blocking = [f for f in findings if str(f.get("severity") or "") == "blocking"]
    err = str(result.get("error") or "").strip()
    qa_errors = [str(f.get("observation") or f) for f in blocking]
    if err:
        qa_errors.append(err)
    result["success"] = (not blocking) and (not err)
    result["qa_errors"] = qa_errors
    return result


async def revise_mg(mg_def: dict | None = None, findings: list[dict] | None = None,
                    brief: str = "", params: dict | None = None,
                    width: int | None = None, height: int | None = None,
                    fps: float | None = None, **_: Any) -> dict[str, Any]:
    import json
    from clipwright.animation.mg.generator import MGGenerator
    from clipwright.animation.mg.validator import repair_mg_json, validate_mg_json
    from clipwright.animation.mg_renderer import MGRenderer
    from clipwright.services.llm import LLMService

    norm_findings: list[dict[str, Any]] = []
    for item in findings or []:
        if isinstance(item, dict):
            entry = dict(item)
        elif item is not None:
            entry = {"observation": str(item)}
        else:
            continue
        if not entry.get("observation") and entry.get("message"):
            entry["observation"] = str(entry["message"])
        norm_findings.append(entry)
    findings = norm_findings
    base_mg = dict(mg_def or {})
    system = ("你是 MG 动画修复器。根据视觉质检 findings 修改完整 mg_def。"
              "只输出完整合法 JSON；必须保留 animation_id/duration_sec/width/height/elements/params/style。"
              "不要输出解释、markdown、diff。视觉问题优先用设计手段解决，不要只改一个字段。"
              "elements[].type 支持 text/shape/line/circle/ring/arc/bg/image/group/counter/svg_path/clip_wipe/backdrop_card；"
              "矩形必须是 type=shape, shape=rect，不能写 type=rect。"
              "若 findings 提示 low_contrast 且背景偏亮，优先将文字 font_color 改为高对比深色（如 #0f172a / #1e293b），"
              "或在文字区域下方放置深色半透明衬底卡片（type=shape/backdrop_card, background=\"rgba(15,23,42,0.84)\"）配浅色文字，保证对比度 >= 4.5。"
              "每个 element 至少 2 个 keyframes，第一帧 time=0，time 严格递增；"
              "keyframes 禁止 x/y/content，位移用 translate_x/translate_y；shape 只能是 rect/ellipse。")
    user = json.dumps(
        {"brief": brief, "findings": findings or [], "mg_def": base_mg},
        ensure_ascii=False, default=str,
    )
    gen = MGGenerator()
    fixed: dict[str, Any] | None = None
    try:
        resp = await LLMService().generate(messages=[{"role": "system", "content": system},
                                                     {"role": "user", "content": user}])
        if getattr(resp, "success", True):
            fixed = gen._parse_llm_response(str(getattr(resp, "content", "") or ""))
    except Exception:
        fixed = None

    if not fixed and findings:
        user2 = json.dumps(
            {"brief": brief, "findings": findings[:1], "mg_def": base_mg},
            ensure_ascii=False, default=str,
        )
        try:
            resp2 = await LLMService().generate(messages=[{"role": "system", "content": system},
                                                          {"role": "user", "content": user2}])
            if getattr(resp2, "success", True):
                fixed = gen._parse_llm_response(str(getattr(resp2, "content", "") or ""))
        except Exception:
            fixed = None

    if not isinstance(fixed, dict) or not fixed:
        return {"success": False, "repaired": False, "mg_def": mg_def, "findings": findings or [],
                "qa_errors": ["revise_mg JSON 无法解析"]}

    for key in ("animation_id", "width", "height", "duration_sec", "fps", "params", "style"):
        if key not in fixed and key in base_mg:
            fixed[key] = base_mg[key]

    fixed, _fixes = repair_mg_json(fixed)
    ok, errors = validate_mg_json(fixed)
    html = ""
    if ok:
        eff_params = params if params is not None else (fixed.get("params") or base_mg.get("params") or {})
        eff_w = int(width or fixed.get("width") or base_mg.get("width") or 1920)
        eff_h = int(height or fixed.get("height") or base_mg.get("height") or 1080)
        eff_fps = float(fps or fixed.get("fps") or base_mg.get("fps") or 30.0)
        try:
            html = MGRenderer.render(fixed, eff_params, width=eff_w, height=eff_h, fps=eff_fps)
        except Exception as exc:
            return {
                "success": False,
                "repaired": False,
                "mg_def": fixed,
                "html": "",
                "findings": findings or [],
                "qa_errors": [f"revise_mg HTML 渲染失败: {exc}"],
            }
    return {
        "success": bool(ok),
        "repaired": bool(ok),
        "mg_def": fixed,
        "html": html,
        "findings": findings or [],
        "qa_errors": [] if ok else errors,
    }




async def workspace_tree(root: str = ".", glob: str = "**/*", max_depth: int = 6,
                         include_dirs: bool = False, **_: Any) -> dict[str, Any]:
    from clipwright.animation.agentic.workspace_tools import workspace_tree as _tree
    return _tree(root, glob, max_depth, include_dirs)


async def read_file(root: str = ".", path: str = "", mode: str = "text", **_: Any) -> dict[str, Any]:
    from clipwright.animation.agentic.workspace_tools import read_file as _read
    return _read(root, path, mode)

def _expand_mg_def_for_visual_judge(
    mg_def: dict[str, Any] | None,
    params: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    """在送入 visual_judge 前展开元素文本里的 {param} 占位符，确保确定性重叠/越界检测基于真实文案。"""
    if not isinstance(mg_def, dict):
        return mg_def
    merged: dict[str, str] = {}
    raw_defs = mg_def.get("params")
    if isinstance(raw_defs, dict):
        for k, v in raw_defs.items():
            if isinstance(v, dict) and v.get("default") is not None:
                merged[str(k)] = str(v["default"])
            elif isinstance(v, (str, int, float)):
                merged[str(k)] = str(v)
    if isinstance(params, dict):
        for k, v in params.items():
            if v is not None:
                merged[str(k)] = str(v)
    if not merged:
        return mg_def

    def _fill_str(text: str) -> str:
        out = text
        for k, v in merged.items():
            token = "{" + k + "}"
            if token in out:
                out = out.replace(token, v)
        return out

    def _walk(nodes: Any) -> Any:
        if not isinstance(nodes, list):
            return nodes
        res = []
        for el in nodes:
            if not isinstance(el, dict):
                res.append(el)
                continue
            copy_el = dict(el)
            if isinstance(copy_el.get("content"), str):
                copy_el["content"] = _fill_str(copy_el["content"])
            if isinstance(copy_el.get("children"), list):
                copy_el["children"] = _walk(copy_el["children"])
            res.append(copy_el)
        return res

    expanded = dict(mg_def)
    if isinstance(mg_def.get("elements"), list):
        expanded["elements"] = _walk(mg_def["elements"])
    return expanded


async def visual_judge(
    mg_def: dict | None = None,
    texts: list[str] | None = None,
    frame_paths: list[str] | None = None,
    mode: str | None = None,
    allow_opaque_background: bool | None = None,
    **kwargs: Any,
) -> dict[str, Any]:
    """M2 B2.2：对当前 mg_def / 抽帧执行确定性硬检 + 可选 VLM 视觉体检。"""
    evidence_status = str(kwargs.pop("evidence_status", "") or "")
    judge_params = kwargs.pop("params", None)
    effective_mg_def = _expand_mg_def_for_visual_judge(mg_def, judge_params)
    try:
        from plugins.visual_judge.judge import VisualJudgeTool

        res = await VisualJudgeTool().execute(
            mg_def=effective_mg_def,
            texts=texts,
            frame_paths=frame_paths,
            mode=mode,
            allow_opaque_background=allow_opaque_background,
            **kwargs,
        )
        verdict = dict(res.output or {})
    except Exception as exc:  # noqa: BLE001 — 插件缺失/异常时如实失败，不伪造通过
        return {
            "success": False,
            "passed": False,
            "issues": [{
                "failure_id": "VISUAL_JUDGE_UNAVAILABLE",
                "code": "visual_judge_unavailable",
                "dimension": "aesthetic_harmony",
                "severity": "error",
                "message": f"visual_judge 不可用: {exc}",
                "suggested_fix": "检查 plugins/visual_judge 插件与依赖",
            }],
            "findings": [{
                "severity": "blocking",
                "category": "visual",
                "observation": f"visual_judge 不可用: {exc}",
            }],
            "qa_errors": [],
        }
    issues = [it for it in (verdict.get("issues") or []) if isinstance(it, dict)]
    blocking = [
        it for it in issues
        if str(it.get("severity") or "error").strip().lower()
        in ("error", "blocking", "fatal", "critical")
    ]
    passed = bool(verdict.get("passed")) and not blocking
    verdict["passed"] = passed
    verdict["success"] = passed
    verdict["findings"] = [
        {
            "severity": "blocking",
            "category": str(it.get("dimension") or it.get("category") or "visual"),
            "observation": str(it.get("message") or it.get("code") or ""),
            "failure_id": str(it.get("failure_id") or it.get("code") or ""),
            "code": str(it.get("code") or ""),
            "suggested_fix": str(it.get("suggested_fix") or ""),
        }
        for it in blocking
    ]
    # qa_errors 保持空：结构化 issues 已由 adapters.failures_from_result 转成 Failure，避免重复记账
    verdict["qa_errors"] = []
    checked_frames = int(verdict.get("checked_frames") or 0)
    vlm = verdict.get("vlm") if isinstance(verdict.get("vlm"), dict) else {}
    effective_mode = str(verdict.get("mode") or mode or "fast_deterministic")
    degraded_reasons: list[str] = []
    if checked_frames == 0:
        degraded_reasons.append("no_pixel_frames")
    if evidence_status == "incomplete_background":
        degraded_reasons.append("incomplete_background")
    if effective_mode == "full_vlm":
        if not vlm.get("used"):
            degraded_reasons.append(
                "vlm_fallback_deterministic" if vlm.get("attempted") else "vlm_unavailable"
            )
    verdict["evidence_status"] = evidence_status or (
        "complete" if checked_frames else "no_pixel_frames"
    )
    verdict["degraded_reasons"] = degraded_reasons
    verdict["status"] = (
        "failed" if not passed else ("degraded" if degraded_reasons else "ok")
    )
    verdict["success"] = passed
    return verdict


async def set_clip_framing(clip_id: str = "", framing_keyframes: list | None = None,
                          timeline: Any = None, task_id: str = "", dry_run: bool = False,
                          **_: Any) -> dict[str, Any]:
    from clipwright.tool.clip_framing_tool import SetClipFramingTool

    # An in-memory active timeline is the authoritative animation working copy.
    effective_task_id = "" if timeline is not None else str(task_id or "")
    res = await SetClipFramingTool().execute(
        clip_id=clip_id, framing_keyframes=framing_keyframes,
        timeline=timeline, task_id=effective_task_id, dry_run=bool(dry_run),
    )
    out = dict(res.output or {})
    ok = str(getattr(res, "status", "") or "").rsplit(".", 1)[-1].lower() in ("success", "ok")
    out["success"] = ok
    if not ok:
        out["error"] = str(res.error or out.get("error") or "set_clip_framing failed")
    return out


def install_animation_tool_handlers() -> None:
    for name, handler in {
        "build_animation_brief": build_animation_brief,
        "build_shot_plan": build_shot_plan,
        "build_draft_spec": build_draft_spec,
        "generate_mg": generate_mg,
        "validate_layout": validate_layout,
        "qa_mg": qa_mg,
        "repair_mg": repair_mg,
        "render_preview": render_preview,
        "research_sources": research_sources,
        "inspect_reference": inspect_reference,
        "preview_html": preview_html,
        "capture_preview_frames": capture_preview_frames,
        "inspect_frames": inspect_frames,
        "visual_judge": visual_judge,
        "revise_mg": revise_mg,
        "set_clip_framing": set_clip_framing,
        "workspace_tree": workspace_tree,
        "read_file": read_file,
    }.items():
        bind_animation_tool(name, handler)

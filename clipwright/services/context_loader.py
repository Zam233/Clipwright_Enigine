"""决策上下文装载（PRD §17.6 / §17.11）。

**唯一入口**：主 agent 每跳决策前都从这里拿上下文，禁止别处再拼 prompt。
装载五类来源，按优先级从后往前裁剪（超预算时先丢最低优先级的细节）：

    ① docs/brief.md 摘要 + docs/plan.md 场景表
    ② 已有产物 preview
    ③ 最近 3 份报告的「结果如何 / 给下一位」
    ④ 上一步 failure 全文（由调用方传入）
    ⑤ 剩余预算/墙钟/回合（由调用方传入）

返回 `{text, sources[], trimmed[], bytes}`，调用方负责 emit `context_loaded`。
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from clipwright.config import logger, settings

DEFAULT_BUDGET_CHARS = 60000
#: 各段默认上限（字符）
LIMITS = {"brief": 400, "plan": 1400, "artifacts": 600, "reports": 1800,
          "failure": 900, "script": 2000}


def _budget() -> int:
    return int(getattr(settings, "context_budget_chars", DEFAULT_BUDGET_CHARS)
               or DEFAULT_BUDGET_CHARS)


def _workspace_root(task: Any) -> Path | None:
    try:
        request = getattr(task, "request", task)
        extra = dict(getattr(request, "extra", {}) or {})
        root = str(extra.get("workspace_root") or "")
        if root and Path(root).is_dir():
            return Path(root)
        from clipwright.services.workspace import Workspace

        ws = Workspace(str(getattr(task, "id", "") or ""))
        if ws.exists:
            return ws.dirs().root
    except Exception:  # noqa: BLE001 — 拿不到工作区就退化为无文档上下文
        return None
    return None


def _read(path: Path, limit: int) -> str:
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return ""
    return text[:limit] if limit > 0 else text


def _scenes_table(plan_md: str, limit: int) -> str:
    """从 plan.md 里抽场景表（优先 `## scenes`/表格；否则整篇截断）。"""
    if not plan_md:
        return ""
    for marker in ("## scenes", "## 场景", "## 分镜"):
        idx = plan_md.find(marker)
        if idx >= 0:
            return plan_md[idx: idx + limit]
    return plan_md[:limit]


def _latest_subject_cache(root: Path | None, timeline: Any = None) -> dict[str, Any] | None:
    """Read a subject detection cache only when it matches the current timeline media."""
    if root is None:
        return None
    cache_dir = root / ".clipwright_cache" / "subject_detector"
    if not cache_dir.is_dir():
        return None
    candidates: list[dict[str, Any]] = []
    if timeline is not None:
        tracks = timeline.get("tracks") if isinstance(timeline, dict) else getattr(timeline, "tracks", None)
        for track in tracks or []:
            kind = str(
                track.get("kind") if isinstance(track, dict) else getattr(track, "kind", "")
            ).lower()
            if kind not in ("video", "image"):
                continue
            clips = track.get("clips") if isinstance(track, dict) else getattr(track, "clips", None)
            for clip in clips or []:
                meta = (
                    clip.get("metadata") if isinstance(clip, dict) else getattr(clip, "metadata", None)
                ) or {}
                if meta.get("storyboard_anchor"):
                    continue
                raw = meta.get("local_path") or meta.get("source_path") or (
                    clip.get("asset_id") if isinstance(clip, dict) else getattr(clip, "asset_id", "")
                )
                source = str(raw or "").strip()
                if not source or source.startswith(("http://", "https://", "data:")):
                    continue
                path = Path(source)
                if not path.is_absolute():
                    try:
                        from clipwright.security import safe_join
                        path = safe_join(root, source)
                    except Exception:
                        continue
                try:
                    stat = path.resolve().stat()
                except OSError:
                    continue
                offset = float((clip.get("source_offset_sec") if isinstance(clip, dict)
                                else getattr(clip, "source_offset_sec", 0.0)) or 0.0)
                dur = float((clip.get("duration_sec") if isinstance(clip, dict)
                             else getattr(clip, "duration_sec", 0.0)) or 0.0)
                candidates.append({
                    "path": str(path.resolve()), "mtime_ns": stat.st_mtime_ns,
                    "size": stat.st_size, "start": offset, "end": offset + max(0.05, dur),
                })
        if not candidates:
            return None
    try:
        files = sorted(
            (p for p in cache_dir.glob("*.json") if p.is_file()),
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )
    except OSError:
        return None
    for path in files[:32]:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError, ValueError):
            continue
        if not isinstance(data, dict) or "subject_anchor" not in data:
            continue
        if timeline is None:
            return data
        cached_path = str(data.get("video_path") or "").strip()
        if not cached_path:
            continue
        try:
            cached_resolved = str(Path(cached_path).resolve())
        except OSError:
            continue
        for cand in candidates:
            same_path = cached_resolved.casefold() == cand["path"].casefold()
            if not same_path:
                continue
            if data.get("source_mtime_ns") is not None and int(data["source_mtime_ns"]) != cand["mtime_ns"]:
                continue
            if data.get("source_size") is not None and int(data["source_size"]) != cand["size"]:
                continue
            if data.get("source_mtime_ns") is None and data.get("source_size") is None:
                continue
            try:
                c_start = float(data.get("start_sec", 0.0) or 0.0)
                c_end = float(data.get("end_sec", c_start) or c_start)
            except (TypeError, ValueError):
                continue
            if c_end >= cand["start"] - 1e-3 and c_start <= cand["end"] + 1e-3:
                return data
    return None


def _composition_context_digest(
    task: Any, root: Path | None
) -> tuple[str, dict[str, Any] | None]:
    """M4：把口播节拍 / 字幕带 / 人物安全区注入 Harness 主 Agent 上下文。"""
    try:
        request = getattr(task, "request", task)
        extra = dict(getattr(request, "extra", {}) or {})
    except Exception:  # noqa: BLE001
        return "", None

    timeline: Any = None
    subject: dict[str, Any] | None = None
    try:
        from clipwright.services import task_blackboard as bb

        board = bb.get(str(getattr(task, "id", "") or ""))
        if isinstance(board, dict):
            timeline = board.get("final_timeline") or board.get("timeline")
            subject = (
                board.get("composition_context")
                or board.get("subject_detection")
                or board.get("frame_subject_detect")
                or board.get("subject_detect")
            )
    except Exception:  # noqa: BLE001
        pass
    if timeline is None and isinstance(extra.get("timeline"), dict):
        timeline = extra.get("timeline")
    if subject is None:
        subject = (
            extra.get("composition_context")
            or extra.get("subject_detection")
            or extra.get("frame_subject_detect")
            or extra.get("subject_detect")
            or extra.get("speech_context")
        )
    if not isinstance(subject, dict):
        subject = None

    # timeline.metadata.composition_context 也可以携带上一次 AnimationAgent 的装配结果
    if timeline is not None and subject is None:
        meta = getattr(timeline, "metadata", None)
        if isinstance(meta, dict):
            cand = meta.get("composition_context") or meta.get("subject_detection")
            if isinstance(cand, dict):
                subject = cand

    speech: dict[str, Any] = {}
    if timeline is not None:
        try:
            from clipwright.animation.speech_beats import extract_speech_context

            speech = extract_speech_context(timeline)
        except Exception as exc:  # noqa: BLE001 — 上下文辅助失败不阻断装载
            logger.debug("context_loader: speech context 提取失败: %s", exc)
            speech = {}
    if not subject:
        subject = _latest_subject_cache(root, timeline)
    if not speech and isinstance(subject, dict) and isinstance(subject.get("speech_beats"), list):
        band = subject.get("caption_band") if isinstance(subject.get("caption_band"), dict) else {}
        beats = list(subject.get("speech_beats") or [])
        speech = {
            "beats": beats,
            "caption_band": band,
            "speech_beat_count": len(beats),
            "emphasis_beat_count": sum(1 for b in beats if isinstance(b, dict) and b.get("emphasis")),
            "beats_per_sec": 0.0,
        }
    band = speech.get("caption_band") if isinstance(speech.get("caption_band"), dict) else {}
    beats = list(speech.get("beats") or speech.get("triggers") or [])
    subject_dict = subject if isinstance(subject, dict) else {}
    subject_core = (
        subject_dict.get("subject_detection")
        if isinstance(subject_dict.get("subject_detection"), dict)
        else subject_dict
    )
    anchor = str(
        subject_core.get("subject_anchor")
        or subject_dict.get("subject_anchor")
        or "none"
    )
    avoid = (
        subject_dict.get("recommended_avoid_boxes")
        or subject_core.get("recommended_avoid_boxes")
        or []
    )
    safe_zones = (
        subject_dict.get("safe_zones")
        or subject_core.get("safe_zones")
        or {}
    )
    has_caption = bool(band.get("present") or band.get("height_px"))
    has_subject = bool(
        avoid
        or (isinstance(subject_core, dict) and subject_core.get("available"))
        or anchor not in ("", "none")
        or (isinstance(safe_zones, dict) and bool(safe_zones))
    )
    if not beats and not has_caption and not has_subject:
        return "", None

    lines: list[str] = []
    if has_caption:
        lines.append(
            f"- 动态字幕带 caption_band: y={band.get('y')}, height={band.get('height')}, "
            f"height_px={band.get('height_px')}（所有动画与人物构图不得遮挡）"
        )
    else:
        lines.append("- 动态字幕带 caption_band: 当前无字幕轨（如后续生成需预留底部安全区）")
    lines.append(
        f"- 口播词级节拍 speech_beats: 共 {len(beats)} 个（强调 {speech.get('emphasis_beat_count', 0)} 个，"
        f"密度 {speech.get('beats_per_sec', 0.0)}/s）"
    )
    for beat in beats[:12]:
        if not isinstance(beat, dict):
            continue
        mark = "强调" if beat.get("emphasis") else "常规"
        at = beat.get("trigger_sec", beat.get("time_sec", 0.0))
        lines.append(f"  - [{at}s] ({mark}) {str(beat.get('text') or '')[:40]}")
    if has_subject:
        lines.append(
            f"- 人物位置/锚点 subject_anchor={anchor}；"
            f"推荐避让框 recommended_avoid_boxes={json.dumps(avoid[:8], ensure_ascii=False)[:500]}"
        )
        if safe_zones:
            lines.append(
                "- 安全区 safe_zones=" + json.dumps(safe_zones, ensure_ascii=False)[:350]
            )
    else:
        lines.append(
            "- 人物位置/安全区：尚未检测；口播/实拍构图前可按需调用语义能力 "
            "`frame_subject_detect` 获取 subject_anchor、safe_zones 与 recommended_avoid_boxes"
        )
    lines.append(
        "- 自主构图（禁止写死分屏条件）：综合人物位置 + 口播要点密度 + 视觉风格，"
        "自主决定侧栏伴随、人物平滑侧移分屏（set_clip_framing 设置平滑 framing_keyframes）、"
        "肩部轻量浮窗或短时全屏动画切出；必须避让人物安全区与底部字幕带。"
    )
    text = "\n".join(lines)[:2400]
    src = {
        "name": "composition_context",
        "bytes": len(text),
        "missing": False,
        "speech_beats": len(beats),
        "caption_band": has_caption,
        "subject_available": has_subject,
    }
    return text, src


def load(task: Any, *, failure: dict[str, Any] | None = None,
         budget_note: str = "") -> dict[str, Any]:
    """装载上下文；返回 `{text, sources, trimmed, bytes}`。"""
    budget = _budget()
    sources: list[dict[str, Any]] = []
    trimmed: list[str] = []
    parts: list[tuple[str, str, int]] = []  # (key, text, priority) 数字越小越优先保留

    root = _workspace_root(task)

    # ① 需求文档
    brief_txt = plan_txt = ""
    if root is not None:
        brief_txt = _read(root / "docs" / "brief.md", LIMITS["brief"])
        plan_full = _read(root / "docs" / "plan.md", 20000)
        plan_txt = _scenes_table(plan_full, LIMITS["plan"])
        sources.append({"name": "docs/brief.md", "bytes": len(brief_txt),
                        "missing": not brief_txt})
        sources.append({"name": "docs/plan.md", "bytes": len(plan_txt),
                        "missing": not plan_txt})

    # ①0 本轮用户指令（续跑场景最高优先级：用户刚说的这句必须排在最前面）
    instr_txt = _instruction_digest(task)
    if instr_txt:
        parts.append(("instruction", "## 本轮用户指令（最高优先级）\n" + instr_txt, 0))
        sources.append({"name": "user_instruction", "bytes": len(instr_txt),
                        "missing": False})

    # ①0a 预览画布框选批注（M1-BE-3：与用户指令同为最高优先级，附多模态帧图路径）
    vc_txt, vc_attachments, vc_count = _visual_comments_digest(task, root)
    if vc_txt:
        parts.append(("visual_comments", "## 预览框选批注（Visual Comments，必须逐条处理）\n" + vc_txt, 0))
        sources.append({
            "name": "visual_comments",
            "bytes": len(vc_txt),
            "count": vc_count,
            "attachments": len(vc_attachments),
            "missing": False,
        })

    # ①0a2 本轮随消息上传的持久化本地素材路径（M1 批注附件 & M3 多图直传）
    mat_txt, mat_attachments = _attached_materials_digest(task)
    if mat_txt:
        parts.append(("attached_materials", "## 用户本轮附带素材（已持久化至工作区）\n" + mat_txt, 1))
        sources.append({
            "name": "attached_materials",
            "bytes": len(mat_txt),
            "count": len(mat_attachments),
            "missing": False,
        })

    # ①0a3 用户在 Copilot 输入栏通过 @幕/@片段/@轨道 显式引用的上下文实体（R4-BE-1 · #5）
    ref_txt, ref_count = _context_refs_digest(task)
    if ref_txt:
        parts.append(("context_refs", "## Explicit User Mentions (@Refs)\n" + ref_txt, 0))
        sources.append({
            "name": "context_refs",
            "bytes": len(ref_txt),
            "count": ref_count,
            "missing": False,
        })

    # ①0a2b #13：入口复合输入原文/解构 + 原素材识别摘要（高优先级，避免被预算裁掉）
    intake_txt, intake_count = _harness_intake_digest(task)
    if intake_txt:
        parts.append(("harness_intake", intake_txt, 0))
        sources.append({
            "name": "harness_intake",
            "bytes": len(intake_txt),
            "count": intake_count,
            "missing": False,
        })

    # ①0a2c 六元组合蓝图摘要（渐进式披露：只列 Skill 摘要与触发条件，正文由 Agent 按需 read_creative_skill 读取）
    bp_txt, bp_skills_count = _creative_blueprint_digest(task)
    if bp_txt:
        parts.append(("creative_blueprint", bp_txt, 0))
        sources.append({
            "name": "creative_blueprint",
            "bytes": len(bp_txt),
            "count": bp_skills_count,
            "missing": False,
        })

    # ①0a2d M4：口播词级节拍 / 动态字幕带 / frame_subject_detect 安全区（自主构图依据）
    comp_txt, comp_src = _composition_context_digest(task, root)
    if comp_txt:
        parts.append(("composition", "## 口播节拍与自主构图上下文（M4）\n" + comp_txt, 2))
        if comp_src:
            sources.append(comp_src)

    # ①0b 会话对话 + 上一轮执行轨迹（工具 / 技能 / 子 agent）
    conv_txt, run_txt, sess_sources = _session_digest(task)
    for entry in sess_sources:
        sources.append(entry)
    if conv_txt:
        parts.append(("conversation", "## 会话对话（最近，越靠后越新）\n" + conv_txt, 1))
    if run_txt:
        parts.append((
            "prev_run",
            "## 上一轮执行轨迹（派过哪些子 agent、调过哪些工具/技能、降级与汇报）\n"
            + run_txt,
            3,
        ))
    if brief_txt:
        parts.append(("brief", "## 需求简报\n" + brief_txt, 1))
    if plan_txt:
        parts.append(("plan", "## 制作规划书（场景表）\n" + plan_txt, 2))
    # 不静默继续（PRD M23）：需求文档缺失必须显式写进上下文，让主 agent 有机会先补需求
    missing_docs = [n for n in ("brief", "plan")
                    if not (brief_txt if n == "brief" else plan_txt)]
    if missing_docs:
        parts.append((
            "missing_docs",
            "## ⚠ 需求文档缺失\n"
            f"docs/{'、docs/'.join(f'{n}.md' for n in missing_docs)} 不存在。"
            "可以先用需求对话补齐，或确认按当前简报继续（你的选择会被记录）。",
            0,
        ))

    # ①b 文案 artifact（B8）：全文**不塞进上下文**，只给「路径 + 全长 + sha256 + 前 N 字」。
    # 这样 10k 字脚本不会把其他段挤没，子 agent 要全文时按路径读并校验 hash。
    script_txt, script_src = _script_digest(task, root)
    if script_src is not None:
        sources.append(script_src)
    if script_txt:
        parts.append(("script", "## 文案（artifact）\n" + script_txt, 1))

    # ② 产物 preview
    arts = _artifacts_preview(task, root)
    if arts:
        parts.append(("artifacts", "## 已有产物\n" + arts, 3))
        sources.append({"name": "artifacts", "bytes": len(arts), "missing": False})

    # ②b 记忆召回（PRD §2.5 / §5.5 M4）：语义记忆 + 本任务情景记忆，带来源
    mem_txt, mem_refs = _memory_digest(task)
    if mem_txt:
        parts.append(("memory", "## 相关记忆（含来源）\n" + mem_txt, 3))
        sources.append({"name": "memory", "bytes": len(mem_txt), "missing": False,
                        "recall": mem_refs})

    # ③ 最近报告
    if root is not None:
        reports_txt, n_reports = _reports_digest(root, LIMITS["reports"])
        if reports_txt:
            parts.append(("reports", "## 最近报告（子 agent 写给主 agent 的信）\n" + reports_txt, 4))
            sources.append({"name": "reports", "bytes": len(reports_txt),
                            "missing": False, "count": n_reports})

    # ④ 上一步失败
    if failure:
        txt = _failure_text(failure, LIMITS["failure"])
        if txt:
            parts.append(("failure", "## 上一步失败\n" + txt, 5))
            sources.append({"name": "failure", "bytes": len(txt), "missing": False})

    # ⑤ 预算/墙钟
    if budget_note:
        parts.append(("limits", "## 剩余额度\n" + budget_note, 6))

    # —— 溢出裁剪：保留优先级高的段，低优先级截断并记录 ——
    parts.sort(key=lambda p: p[2])
    out: list[str] = []
    used = 0
    for key, text, _prio in parts:
        remain = budget - used
        if remain <= 120:
            trimmed.append(key)
            continue
        if len(text) > remain:
            out.append(text[:remain] + "\n…（已截断）")
            trimmed.append(key)
            used = budget
        else:
            out.append(text)
            used += len(text)

    text = "\n\n".join(out).strip() or "（无历史上下文）"
    all_attachments = [*vc_attachments, *mat_attachments]
    return {
        "text": text,
        "sources": sources,
        "trimmed": trimmed,
        "bytes": len(text),
        "budget": budget,
        "attachments": all_attachments,
    }


def _visual_comments_digest(
    task: Any,
    root: Path | None,
) -> tuple[str, list[dict[str, Any]], int]:
    """抽取本轮预览框选批注与命中 Clip 上下文，同时收集多模态图片附件列表（M1-BE-3）。"""
    try:
        request = getattr(task, "request", task)
        extra = dict(getattr(request, "extra", {}) or {})
    except Exception:  # noqa: BLE001
        return "", [], 0

    raw_comments = extra.get("visual_comments")
    if not isinstance(raw_comments, list) or not raw_comments:
        return "", [], 0

    timeline: dict[str, Any] | None = None
    try:
        from clipwright.services import task_blackboard as bb

        board = bb.get(str(getattr(task, "id", "") or ""))
        if isinstance(board, dict):
            tl = board.get("timeline") or board.get("final_timeline")
            if isinstance(tl, dict):
                timeline = tl
    except Exception:  # noqa: BLE001
        timeline = None
    if timeline is None and isinstance(extra.get("timeline"), dict):
        timeline = extra["timeline"]

    from clipwright.services.visual_comment_service import resolve_clip_context

    lines: list[str] = []
    attachments: list[dict[str, Any]] = []
    count = 0
    for idx, item in enumerate(raw_comments, start=1):
        try:
            ctx = resolve_clip_context(timeline, item)
        except Exception as exc:  # noqa: BLE001
            logger.warning("解析预览批注上下文失败（跳过第 %d 条）: %s", idx, exc)
            continue
        count += 1
        bbox = ctx["bbox"]
        bbox_str = f"x={bbox['x']:.3f}, y={bbox['y']:.3f}, w={bbox['w']:.3f}, h={bbox['h']:.3f}"
        scene_label = ctx["scene_id"] or "未归幕"
        lines.append(
            f"### 批注 #{idx}（{ctx['comment_id']}）\n"
            f"- 时间点：{ctx['timecode']}（{ctx['time_sec']:.2f}s） · 所属幕：{scene_label}\n"
            f"- 框选区域（归一化）：{bbox_str}\n"
            f"- 用户批注：{ctx['comment']}"
        )
        if ctx["scene_span"]:
            sp = ctx["scene_span"]
            lines.append(
                f"- 幕区间：{sp.get('scene_id')}《{sp.get('title', '')}》"
                f"（{sp.get('start_sec', 0)}s–{sp.get('end_sec', 0)}s）"
            )
        if ctx["matched_clips"]:
            clip_json = json.dumps(ctx["matched_clips"], ensure_ascii=False)
            if len(clip_json) > 2000:
                clip_json = clip_json[:2000] + "…"
            lines.append(f"- 命中片段与素材：{clip_json}")
        frame_refs: list[str] = []
        for role, rel in (
            ("annotated_frame", ctx.get("annotated_frame_path") or ""),
            ("crop_frame", ctx.get("crop_frame_path") or ""),
        ):
            if not rel:
                continue
            exists = bool(root is not None and (root / rel).is_file())
            frame_refs.append(f"{role}={rel}")
            attachments.append({
                "kind": "image",
                "role": role,
                "comment_id": ctx["comment_id"],
                "path": rel,
                "exists": exists,
            })
        for mat_rel in ctx.get("attached_material_paths") or []:
            if not mat_rel:
                continue
            exists = bool(root is not None and (root / mat_rel).is_file())
            frame_refs.append(f"material={mat_rel}")
            attachments.append({
                "kind": "material",
                "role": "comment_material",
                "comment_id": ctx["comment_id"],
                "path": mat_rel,
                "exists": exists,
            })
        if frame_refs:
            lines.append("- 帧图与附件：" + "；".join(frame_refs))

    return "\n\n".join(lines), attachments, count


def _attached_materials_digest(task: Any) -> tuple[str, list[dict[str, Any]]]:
    """汇总本轮随对话附带的持久化工作区素材相对路径。"""
    try:
        request = getattr(task, "request", task)
        extra = dict(getattr(request, "extra", {}) or {})
    except Exception:  # noqa: BLE001
        return "", []
    paths = [str(p).strip() for p in (extra.get("attached_material_paths") or []) if str(p or "").strip()]
    if not paths:
        return "", []
    lines = [f"- `{p}`" for p in paths]
    attachments = [{"kind": "material", "role": "user_upload", "path": p} for p in paths]
    return "\n".join(lines), attachments


def _context_refs_digest(task: Any) -> tuple[str, int]:
    """R4-BE-1（#5）：将用户显式 `@幕/@片段/@轨道` 引用解析为高优先级上下文区块。"""
    try:
        request = getattr(task, "request", task)
        extra = dict(getattr(request, "extra", {}) or {})
    except Exception:  # noqa: BLE001
        return "", 0
    raw_refs = extra.get("context_refs")
    if not isinstance(raw_refs, list) or not raw_refs:
        return "", 0

    timeline: dict[str, Any] | None = None
    try:
        from clipwright.services import task_blackboard as bb

        board = bb.get(str(getattr(task, "id", "") or ""))
        if isinstance(board, dict):
            tl = board.get("timeline") or board.get("final_timeline")
            if isinstance(tl, dict):
                timeline = tl
    except Exception:  # noqa: BLE001
        timeline = None
    if timeline is None and isinstance(extra.get("timeline"), dict):
        timeline = extra["timeline"]

    scenes_by_id = {
        str(s.get("scene_id") or s.get("id") or ""): s
        for s in ((timeline or {}).get("scenes") or [])
        if isinstance(s, dict)
    }
    tracks_by_id: dict[str, dict[str, Any]] = {}
    clips_by_id: dict[str, dict[str, Any]] = {}
    for tr in ((timeline or {}).get("tracks") or []):
        if not isinstance(tr, dict):
            continue
        tid = str(tr.get("id") or "")
        if tid:
            tracks_by_id[tid] = tr
        for c in (tr.get("clips") or []):
            if isinstance(c, dict) and c.get("id"):
                clips_by_id[str(c["id"])] = c

    lines: list[str] = []
    valid_count = 0
    for item in raw_refs[:20]:
        if not isinstance(item, dict):
            continue
        kind = str(item.get("kind") or "").strip().lower()
        ref_id = str(item.get("id") or "").strip()
        label = str(item.get("label") or ref_id).strip()
        if kind not in ("scene", "clip", "track") or not ref_id:
            continue
        valid_count += 1
        detail = ""
        if kind == "scene" and ref_id in scenes_by_id:
            sc = scenes_by_id[ref_id]
            detail = f"（范围 {sc.get('start_sec', 0)}s–{sc.get('end_sec', 0)}s，状态 {sc.get('status', 'unknown')}）"
        elif kind == "clip" and ref_id in clips_by_id:
            cl = clips_by_id[ref_id]
            snippet = str(cl.get("text") or cl.get("asset_id") or "")[:60]
            detail = f"（类型 {cl.get('kind', '')}，起点 {cl.get('start_sec', 0)}s，时长 {cl.get('duration_sec', 0)}s{f'，内容 {snippet}' if snippet else ''}）"
        elif kind == "track" and ref_id in tracks_by_id:
            tr = tracks_by_id[ref_id]
            detail = f"（轨道类型 {tr.get('kind', '')}，含 {len(tr.get('clips') or [])} 个片段）"
        lines.append(f"- **@{kind}:{ref_id}** `{label}`{detail}")
    return "\n".join(lines), valid_count


def _creative_blueprint_digest(task: Any) -> tuple[str, int]:
    """将 task.request.extra['creative_blueprint']（或即时解析的蓝图）渲染为渐进式披露摘要。

    关键约束：只注入 Skill 名称 + 一句话 summary + trigger_when，绝不把长 SKILL.md 全文塞进上下文，
    引导主/子 Agent 按需调用 ``read_creative_skill(skill_id=...)``。
    """
    req = getattr(task, "request", None)
    extra = getattr(req, "extra", None) if req is not None else None
    bp = extra.get("creative_blueprint") if isinstance(extra, dict) else None

    if not isinstance(bp, dict) and req is not None:
        cid = str(getattr(req, "category_plugin_id", "") or "").strip()
        pid = str(getattr(req, "persona_id", "") or "").strip()
        if cid or (pid and pid != "default"):
            try:
                from clipwright.services.blueprint_resolver import resolve_creative_blueprint

                bp = resolve_creative_blueprint(cid or "knowledge_longform", pid or None).model_dump(mode="json")
            except Exception:
                bp = None

    if not isinstance(bp, dict) or not bp.get("type_id"):
        return "", 0

    lines: list[str] = ["## 生效创作工艺蓝图（VideoType × Persona 六元合成）"]
    type_label = f"{bp.get('type_name') or bp.get('type_id')} (`{bp.get('type_id')}`)"
    if bp.get("persona_id"):
        persona_label = f"{bp.get('persona_name') or bp.get('persona_id')} (`{bp.get('persona_id')}`)"
        lines.append(f"- 生效组合：{type_label} + 创作人格 {persona_label}")
    else:
        lines.append(f"- 生效类型：{type_label}（未叠加个人 Persona）")

    if bp.get("positioning"):
        lines.append(f"- 频道定位：{bp['positioning']}")
    if bp.get("voice_id"):
        lines.append(f"- 绑定音色：`{bp['voice_id']}`（若素材含清晰原声口播，仍遵循原声优先原则）")

    # 1. 语义能力
    caps = bp.get("capabilities") if isinstance(bp.get("capabilities"), dict) else {}
    pref = caps.get("preferred") or []
    dis = caps.get("disabled") or []
    if pref:
        lines.append(f"- 优先语义能力：{', '.join(str(x) for x in pref[:12])}")
    if dis:
        lines.append(f"- 明确禁用能力：{', '.join(str(x) for x in dis[:12])}")

    # 2. 渐进式 Skill 目录
    skills = bp.get("skills") if isinstance(bp.get("skills"), list) else []
    if skills:
        lines.append("- 已挂载创作方法论 Skill（**按需调用 `read_creative_skill(skill_id=...)` 阅读完整 SKILL.md**）：")
        for s in skills[:10]:
            if isinstance(s, dict):
                sid = s.get("id", "")
                sname = s.get("name", sid)
                trig = s.get("trigger_when") or s.get("summary") or ""
                lines.append(f"  - `{sid}`（{sname}）：{str(trig)[:120]}")

    # 3. 绑定素材库
    sources = bp.get("media_sources") or []
    if sources:
        lines.append(f"- 素材库优先级：{' > '.join(str(s) for s in sources[:8])}")

    # 4. CSS 视觉主题与动画语言
    vtheme = bp.get("visual_theme") if isinstance(bp.get("visual_theme"), dict) else None
    if vtheme:
        lines.append(
            f"- 视频视觉主题：{vtheme.get('name', vtheme.get('id', ''))} (`{vtheme.get('id', '')}`) — "
            f"{str(vtheme.get('description') or '')[:100]}"
        )
    anim = bp.get("animation_style") if isinstance(bp.get("animation_style"), dict) else {}
    if anim.get("genre") or anim.get("motion_temperament"):
        anim_desc = " / ".join(
            x for x in [anim.get("genre"), anim.get("motion_temperament")] if x
        )
        lines.append(f"- 动效语言：{anim_desc}")
    if anim.get("visual_metaphors"):
        lines.append(f"- 偏好视觉隐喻：{'、'.join(str(x) for x in anim['visual_metaphors'][:6])}")
    if anim.get("forbidden_effects"):
        lines.append(f"- 禁用特效：{'、'.join(str(x) for x in anim['forbidden_effects'][:6])}")

    # 5. 核心导演提示词与反模式
    prompts = bp.get("prompts") if isinstance(bp.get("prompts"), dict) else {}
    slots = prompts.get("slots") if isinstance(prompts.get("slots"), dict) else prompts
    for key, label in (("genre", "工艺总纲"), ("anti_patterns", "反模式红线"), ("lexicon", "表达口吻")):
        slot = slots.get(key)
        txt = slot.get("text", "") if isinstance(slot, dict) else (slot if isinstance(slot, str) else "")
        if txt.strip():
            lines.append(f"- {label}：{txt.strip()[:280]}")

    # 5.5 子 Agent 软性编排建议（软建议，非强约束，由主 Agent 自主编排）
    orch_raw = bp.get("stage_orchestration")
    if hasattr(orch_raw, "model_dump"):
        orch_raw = orch_raw.model_dump(mode="json")
    orch = orch_raw if isinstance(orch_raw, dict) else {}
    order = [
        str(x).strip() for x in (orch.get("recommended_order") or []) if str(x).strip()
    ]
    optional = [
        str(x).strip() for x in (orch.get("optional_stages") or []) if str(x).strip()
    ]
    notes_raw = orch.get("stage_notes") if isinstance(orch.get("stage_notes"), dict) else {}
    notes = {
        str(k).strip(): str(v).strip()
        for k, v in notes_raw.items()
        if str(k).strip() and str(v).strip()
    }
    rationale = str(orch.get("rationale") or "").strip()
    if order or optional or notes or rationale:
        lines.append(
            "- 子 Agent 软性编排建议（软建议，非强约束，"
            "由主 Agent 结合实际需求自主编排；可跳过可选阶段或按需调整顺序）："
        )
        if order:
            lines.append(f"  - 推荐顺序（仅供参考）：{' → '.join(order)}")
        if optional:
            lines.append(f"  - 可选/可跳过阶段：{'、'.join(optional)}")
        if notes:
            lines.append("  - 阶段备注：")
            for stage_name, note in notes.items():
                lines.append(f"    - {stage_name}：{note}")
        if rationale:
            lines.append(f"  - 建议依据：{rationale}")

    # 6. Persona 真实范例摘录
    exemplars = bp.get("exemplars") if isinstance(bp.get("exemplars"), list) else []
    if exemplars:
        lines.append(f"- 创作者代表作范例（共 {len(exemplars)} 条，节选前 2 条）：")
        for ex in exemplars[:2]:
            if isinstance(ex, dict):
                title = ex.get("title") or ex.get("kind") or "范例"
                snippet = str(ex.get("content_text") or ex.get("takeaway") or "").strip()[:140]
                if snippet:
                    lines.append(f"  - [{title}] {snippet}")

    return "\n".join(lines), len(skills)


def _harness_intake_digest(task: Any) -> tuple[str, int]:
    """#13：入口复合输入原文/解构 + 原始素材清单（含未识别状态）+ 配音偏好与当前裁决。"""
    try:
        request = getattr(task, "request", task)
        extra = dict(getattr(request, "extra", {}) or {})
    except Exception:  # noqa: BLE001
        return "", 0
    intake = extra.get("intake") if isinstance(extra.get("intake"), dict) else {}
    source_media = extra.get("source_media") if isinstance(extra.get("source_media"), list) else []
    source_assets = extra.get("source_assets") if isinstance(extra.get("source_assets"), list) else []
    tts_pref = extra.get("tts_preference") if isinstance(extra.get("tts_preference"), dict) else {}
    audio_strategy = extra.get("audio_strategy") if isinstance(extra.get("audio_strategy"), dict) else {}
    lines: list[str] = []
    raw = str(intake.get("raw") or extra.get("intake_text") or "").strip()
    if raw:
        lines.append("## 用户复合输入（原文）\n" + raw[:5000])
    parsed = intake.get("parsed") if isinstance(intake.get("parsed"), dict) else {}
    if parsed:
        lines.append("## 复合输入解构（仅参考，不得改写原文约束）\n" + json.dumps(parsed, ensure_ascii=False)[:4000])

    # 合并 source_media（带识别摘要）与 source_assets（原始未识别清单）
    merged: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    for m in source_media[:30]:
        if isinstance(m, dict):
            aid = str(m.get("asset_id") or m.get("rel_path") or "")
            if aid:
                seen_ids.add(aid)
            merged.append(m)
    for a in source_assets[:30]:
        if not isinstance(a, dict):
            continue
        aid = str(a.get("asset_id") or a.get("rel_path") or a.get("path") or "")
        if aid and aid in seen_ids:
            continue
        if aid:
            seen_ids.add(aid)
        merged.append({
            "asset_id": aid,
            "rel_path": str(a.get("rel_path") or ""),
            "file_name": str(a.get("file_name") or ""),
            "kind": str(a.get("kind") or ""),
            "role": str(a.get("role") or ""),
            "recognition": {"status": str(a.get("status") or "unrecognized"), "summary": {}},
        })

    if merged:
        rows: list[str] = []
        has_unrecognized = False
        for m in merged[:30]:
            rec = m.get("recognition") if isinstance(m.get("recognition"), dict) else {}
            st = str(rec.get("status") or "unrecognized")
            if st in ("unrecognized", "pending"):
                has_unrecognized = True
            summ = rec.get("summary") if isinstance(rec.get("summary"), dict) else {}
            parts = [f"asset_id={m.get('asset_id', '')}"]
            if m.get("rel_path"):
                parts.append(f"rel_path={m.get('rel_path')}")
            if m.get("file_name"):
                parts.append(f"name={m.get('file_name')}")
            if m.get("kind"):
                parts.append(f"kind={m.get('kind')}")
            if m.get("role"):
                parts.append(f"role={m.get('role')}")
            parts.append(f"status={st}")
            if summ:
                parts.append(f"summary={json.dumps(summ, ensure_ascii=False)[:400]}")
            rows.append("- " + " ".join(parts))
        header = (
            "## 已上传素材清单（存在未识别素材，请先按需调用 `asset_recognize` 识别画面与口播后再做配音与规划决策）"
            if has_unrecognized
            else "## 已上传素材识别摘要（如需完整转写/切点请调用 `read_asset_recognition`）"
        )
        lines.append(header + "\n" + "\n".join(rows))

    if tts_pref:
        lines.append(
            "## 用户配音偏好（tts_preference，需结合素材识别结果调用 `set_audio_strategy` 落账）\n"
            + json.dumps(tts_pref, ensure_ascii=False)[:1000]
        )
    if audio_strategy:
        lines.append(
            "## 当前已落账配音策略（audio_strategy）\n"
            + json.dumps(audio_strategy, ensure_ascii=False)[:1000]
        )

    if not lines:
        return "", 0
    return "\n\n".join(lines), len(merged)


def _script_digest(task: Any, root: Path | None) -> tuple[str, dict[str, Any] | None]:
    """文案 artifact 摘要（B8）：`(上下文片段, sources 条目)`。

    优先用 `extra["script_path"]`（proceed 时落的 `docs/script.md`），否则回落到
    `<workspace>/docs/script.md`。内容只取前 `LIMITS["script"]` 字，并如实标出
    `truncated / chars / sha256`——调用方据此知道"是不是全文"。
    """
    path: Path | None = None
    try:
        request = getattr(task, "request", task)
        extra = dict(getattr(request, "extra", {}) or {})
        raw = str(extra.get("script_path") or "")
        if raw:
            path = Path(raw)
    except Exception:  # noqa: BLE001
        path = None
    if path is None and root is not None:
        candidate = root / "docs" / "script.md"
        if candidate.is_file():
            path = candidate
    if path is None or not path.is_file():
        return "", None

    try:
        full = path.read_text(encoding="utf-8")
    except OSError:
        return "", {"name": "script", "bytes": 0, "missing": True, "path": str(path)}

    import hashlib

    limit = int(LIMITS.get("script") or 2000)
    body = full[:limit]
    truncated = len(full) > limit
    src = {
        "name": "script",
        "bytes": len(body),
        "chars": len(full),
        "sha256": hashlib.sha256(full.encode("utf-8")).hexdigest(),
        "path": str(path),
        "truncated": truncated,
        "missing": False,
    }
    head = (
        f"- 文件：{path}\n"
        f"- 全文长度：{len(full)} 字（sha256={src['sha256'][:16]}…）\n"
        f"- 下面是前 {len(body)} 字{'（已截断，需要全文请按 input_refs 读取该文件）' if truncated else ''}\n\n"
    )
    return head + body, src


def _memory_digest(task: Any) -> tuple[str, list[dict[str, Any]]]:
    """记忆召回摘要：返回 `(文本, 召回证据)`。

    召回证据要进 `context_loaded`——"模型为什么这么决定"必须能追到具体条目，
    不能只有一句"参考了历史经验"。
    """
    task_id = str(getattr(task, "id", "") or "")
    try:
        request = getattr(task, "request", task)
        topic = str(getattr(request, "topic", "") or "")
    except Exception:  # noqa: BLE001
        topic = ""
    try:
        from clipwright.services import memory

        hits = memory.recall(topic or "创作", task_id=task_id, k=4)
    except Exception as exc:  # noqa: BLE001 — 记忆不可用不能阻断装载
        logger.warning("记忆召回失败: %s", exc)
        return "", []
    if not hits:
        return "", []
    lines: list[str] = []
    refs: list[dict[str, Any]] = []
    for hit in hits:
        prov = hit.get("provenance") or {}
        src = prov.get("source") or hit.get("layer")
        lines.append(f"- [{hit.get('layer')}/{hit.get('kind') or 'fact'}] "
                     f"{str(hit.get('text'))[:200]}（来源：{src}）")
        refs.append({"id": hit.get("id"), "layer": hit.get("layer"),
                     "score": hit.get("score"), "source": src})
    return "\n".join(lines), refs


def _artifacts_preview(task: Any, root: Path | None) -> str:
    lines: list[str] = []
    board_names: list[str] = []
    try:
        from clipwright.services import task_blackboard as bb

        board = bb.get(str(getattr(task, "id", "") or ""))
        board_names = list(board)
        for name, value in list(board.items())[:12]:
            if isinstance(value, dict):
                preview = {k: value[k] for k in list(value)[:3]}
            elif isinstance(value, list):
                preview = f"{len(value)} 项"
            else:
                preview = str(value)[:80]
            lines.append(f"- {name}: {str(preview)[:160]}")
        # 时间线里可能是 **远程 URL 资产**（Pexels 等图库直链）：渲染期由 ffmpeg
        # 按 URL 取流，不出现在 materials/ 里。不说明白模型会以为"整条片子的素材
        # 根本不存在"，然后把回合全花在反复下载/校验上（E2E 2026-10-30 实测
        # 160 回合耗尽）。所以这里显式给出"远程/本地"分布。
        _tl = board.get("final_timeline") or board.get("timeline")
        if isinstance(_tl, dict):
            remote = local = 0
            for track in _tl.get("tracks") or []:
                for clip in track.get("clips") or []:
                    asset = str(clip.get("asset_id") or "")
                    if not asset:
                        continue
                    if asset.startswith(("http://", "https://")):
                        remote += 1
                    else:
                        local += 1
            if remote or local:
                note = (f"- 时间线资产：本地 {local} 条"
                        + (f"、远程 {remote} 条（http(s) 直链，渲染时自动取流，"
                           f"**不算素材缺失**，不要再重复下载）" if remote else ""))
                lines.append(note)
    except Exception:  # noqa: BLE001
        pass
    # 黑板为空时**不能**拿磁盘文件冒充黑板内容（E2E 2026-10-30 真实事故）：
    # 模型看到 workspace 里有 art_*.json 就以为产物可用，直接派 edit/material，
    # 结果 48 次调用全部"缺输入"并耗尽回合闸。必须把"黑板空"和"磁盘有文件"
    # 这两件事分开说，并给出可执行动作。
    if not lines and root is not None:
        art_dir = root / "artifacts"
        disk: list[str] = []
        if art_dir.is_dir():
            for p in sorted(art_dir.glob("*"))[:12]:
                disk.append(f"- {p.name}（{p.stat().st_size} 字节，仅磁盘文件）")
        if disk:
            lines.append("黑板当前为空：以下文件只在磁盘上，**不在黑板**，阶段子 agent 读不到：")
            lines.extend(disk)
            lines.append(
                "正确做法：要么先用 read_artifact 读入并用 `inputs` 显式传（形如 "
                "{\"timeline\": {\"artifact\": \"art_xxx\", \"path\": \"...\"}}），"
                "要么先派 `structure` 产出 script_skeleton/scenes 再往下走。"
                "直接派 edit/material 一定会因缺输入失败。"
            )
        else:
            lines.append("黑板当前为空（无产物、无磁盘 artifact）：先派 structure。")
    # 状态快照（2026-10-30）：把"磁盘上有什么产物 / 派过哪些子 agent"直接摆出来。
    # 现场：模型每轮都重新 list_dir/read_artifact 摸底（一次任务 121/161 次），
    # 回合全花在"确认现状"上。已知的现状就写在上下文里，别让它去问。
    try:
        from clipwright.services import agent_run as _agent_run

        runs = _agent_run.list_runs(str(getattr(task, "id", "") or ""))
    except Exception:  # noqa: BLE001 — run 表不可用就跳过
        runs = []
    if runs:
        brief_runs = []
        for r in runs[-8:]:
            brief_runs.append(
                f"{r.get('stage') or r.get('role')}#{r.get('attempt')}"
                f" {r.get('status')}"
                + (f"(降级{len(r.get('degradations') or [])})"
                   if r.get("degradations") else ""))
        lines.append("- 已派发的子 agent：" + " / ".join(brief_runs))
    if root is not None:
        art_dir = root / "artifacts"
        names: list[str] = []
        if art_dir.is_dir():
            for p2 in sorted(art_dir.glob("*.json"))[:8]:
                names.append(f"{p2.stem}({max(1, p2.stat().st_size // 1024)}KB)")
        if names:
            lines.append("- 磁盘产物：" + " / ".join(names)
                         + "（已在上面列出，不用再 list_artifacts 摸底）")
    return "\n".join(lines)


def _reports_digest(root: Path, limit: int) -> tuple[str, int]:
    try:
        from clipwright.services import stage_report

        items = stage_report.list_reports(root, limit=3)
    except Exception:  # noqa: BLE001
        return "", 0
    if not items:
        return "", 0
    chunks: list[str] = []
    for m in items:
        head = f"### #{m['seq']} {m['stage']}（{m['status']}）"
        # v2：优先用同一 run 的结构化交接摘要（handoff_summary）；
        # 拿不到（无工作区/旧报告）才退回正文首段。next_for 已删除。
        body = ""
        run_id = str(m.get("run_id") or "")
        task_id = str(m.get("task_id") or "")
        if run_id and task_id:
            try:
                from clipwright.services import run_store

                stored = run_store.get_for_task(task_id, run_id)
                if stored is not None:
                    body = str(stored.handoff_summary or "").strip()
            except Exception:  # noqa: BLE001 — 交接摘要读不到不阻断上下文
                body = ""
        body = body or str(m.get("preview") or "").strip()
        chunks.append(f"{head}\n{body[:600]}")
    return "\n\n".join(chunks)[:limit], len(items)


def _failure_text(failure: dict[str, Any], limit: int) -> str:
    lines = [f"- 类别：{failure.get('category')}", f"- 可重试性：{failure.get('retryable')}",
             f"- 阻塞点：{str(failure.get('blocking_point') or '')[:300]}"]
    for need in (failure.get("needs") or [])[:3]:
        if isinstance(need, dict):
            lines.append(f"- 缺输入：{need.get('field')}（来自 {need.get('from_stage') or need.get('from')}）")
    for ev in (failure.get("evidence") or [])[:3]:
        if isinstance(ev, dict):
            lines.append(f"- 证据[{ev.get('kind')}]：{str(ev.get('text'))[:200]}")
    return "\n".join(lines)[:limit]


# ── 会话 / 上一轮执行轨迹（2026-10-31 用户要求）─────────────────────────
#
# 补的是主 agent 的「我记得刚才发生了什么」：
#   ① 会话对话（用户说了什么、自己承诺了什么）；
#   ② 上一轮执行轨迹（派过哪些子 agent、调过哪些工具/技能、哪一步降级/失败）。
#
# 为什么必须补：任务被中止后用户再说一句，主 agent 起的是**新任务**——`context_digest`
# 是空的，而 `load()` 以前只装 docs / 产物 / 记忆 / 报告，于是它对"上一轮干了什么、
# 用户刚提了什么要求"一无所知，只能从零摸索。数据源用**会话时间线**（session_log）：
# 它是服务端唯一有序流，任务事件已由 session_projection 投影进去，落盘、可读、跨进程存活。

SESSION_LIMITS = {"instruction": 1200, "conversation": 1500, "prev_run": 1800}


def _session_id_of(task: Any) -> str:
    try:
        request = getattr(task, "request", task)
        extra = dict(getattr(request, "extra", {}) or {})
        return str(extra.get("session_id") or "")
    except Exception:  # noqa: BLE001
        return ""


def _text_of(value: Any) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, (int, float, bool)):
        return str(value)
    if isinstance(value, dict):
        for key in ("delta", "text", "content", "markdown", "summary", "reply"):
            inner = value.get(key)
            if isinstance(inner, str) and inner.strip():
                return inner
        try:
            return json.dumps(value, ensure_ascii=False)
        except Exception:  # noqa: BLE001
            return str(value)
    if isinstance(value, list):
        return "、".join(_text_of(v) for v in value[:8])
    return "" if value is None else str(value)


def _short(text: Any, limit: int) -> str:
    body = " ".join(_text_of(text).split())
    return body[:limit] + ("…" if len(body) > limit else "")


def _plain_text(value: Any) -> str:
    """只认**真正的文本**：dict 一律当噪声（会话流里 `content` 也可能是事件 detail，
    例如 `{"kind": "preamble", "round": 12}` —— 那些不是"对话内容"，塞进上下文
    只会把模型的注意力从用户诉求上带走）。"""
    if isinstance(value, str):
        return " ".join(value.split())
    if isinstance(value, dict):
        for key in ("delta", "text", "content", "markdown", "summary", "reply"):
            inner = value.get(key)
            if isinstance(inner, str) and inner.strip():
                return " ".join(inner.split())
    return ""


def _instruction_digest(task: Any) -> str:
    """本轮用户指令（续跑时由 requirements 写进 `extra["user_instruction"]`）。"""
    try:
        request = getattr(task, "request", task)
        extra = dict(getattr(request, "extra", {}) or {})
        text = str(extra.get("user_instruction") or "").strip()
        prev_task = str(extra.get("previous_task_id") or "")
        prev_terminal = str(extra.get("previous_terminal_reason") or "")
        prev_blocker = str(extra.get("previous_blocker_code") or "")
        prev_closeout = str(extra.get("previous_closeout_status") or "")
        resume = dict(extra.get("resume") or {}) if isinstance(extra.get("resume"), dict) else {}
        done_stages = [str(s) for s in (resume.get("completed_stages") or []) if str(s)]
    except Exception:  # noqa: BLE001
        return ""
    if not text:
        return ""
    suffix = ""
    if prev_task:
        suffix = (f"\n（上一轮任务 {prev_task} 已结束；这是同一会话的**续跑**，"
                  "不是新项目：接着做完没做完的事，不要从头重做）")
        if done_stages:
            suffix += ("\n（已完成阶段：" + "、".join(done_stages) +
                       "；黑板产物已继承，先读产物，不要重复派这些阶段）")
        # devplan T3.4：把"上一轮为什么结束"说给新任务听。
        # capped 尤其要说清楚——它意味着**有交付但没做完**，最容易让模型误判成
        # "上一轮已经完成了"，于是重新规划一遍并覆盖已有产物。
        if prev_terminal == "capped":
            suffix += (f"\n（上一轮因运行上限进入收口：收尾报告 "
                       f"{prev_closeout or 'unknown'}，**不等于任务已完成**；"
                       "先读 reports/agent-closeout.json 看还缺什么，再接着做）")
        elif prev_terminal == "blocked":
            suffix += (f"\n（上一轮因阻塞结束{('：' + prev_blocker) if prev_blocker else ''}；"
                       "先确认那个阻塞是否还在，再决定换策略还是继续）")
        elif prev_terminal == "user_cancelled":
            suffix += "\n（上一轮是**用户主动喊停**的，不是异常退出；按新指令接着做即可）"
        elif prev_terminal:
            suffix += f"\n（上一轮终态：{prev_terminal}）"
    return text[:SESSION_LIMITS["instruction"]] + suffix


def _session_digest(task: Any) -> tuple[str, str, list[dict[str, Any]]]:
    """从会话时间线取 `(对话摘要, 上一轮轨迹摘要, sources)`。"""
    sid = _session_id_of(task)
    if not sid:
        return "", "", []
    try:
        from clipwright.services.session_log import get_log

        items = (get_log(sid).tail(260) or {}).get("items") or []
    except Exception as exc:  # noqa: BLE001 — 时间线不可用不能阻断装载
        logger.warning("会话上下文不可用 %s: %s", sid, exc)
        return "", "", []
    if not items:
        return "", "", []

    conv: list[str] = []
    trace: list[str] = []
    for it in items:
        if not isinstance(it, dict):
            continue
        kind = str(it.get("type") or "")
        meta = it.get("meta") or {}
        content = it.get("content")
        state = str(it.get("state") or "")
        if kind == "content":
            role = str(meta.get("role") or "")
            raw = _plain_text(content)
            if not raw:
                continue                      # 事件 detail 不是对话（见 _plain_text）
            text = raw[:160] + ("…" if len(raw) > 160 else "")
            if role == "user":
                conv.append(f"- 用户：{text}")
            elif role == "assistant":
                conv.append(f"- 主 agent：{text}")
            continue
        if kind in ("tool", "skill", "subagent"):
            name = (meta.get("tool") or meta.get("skill") or meta.get("agent")
                    or _plain_text(content) or str(meta.get("message") or "")[:60])
            status = meta.get("status") or state
            owner = str(meta.get("agent") or "")
            owner_tag = f"@{owner}" if owner and owner not in (name, "") else ""
            line = f"- [{kind}{owner_tag}] {name} {status}".strip()
            err = meta.get("error")
            if err:
                line += f"（{_short(err, 90)}）"
            trace.append(line)
        elif kind == "stage":
            trace.append(f"- [阶段] {meta.get('stage') or _short(content, 40)} "
                         f"{meta.get('status') or state}".strip())
        elif kind == "degradation":
            facts = _plain_text(content)
            if not facts:
                stage = str(meta.get("stage") or "")
                knd = str(meta.get("kind") or "")
                facts = " ".join(x for x in (stage, knd) if x) or str(
                    meta.get("message") or ""
                )[:140]
            trace.append(f"- [降级] {_short(facts, 140)}")
        elif kind == "report":
            bullets = meta.get("bullets")
            head = ""
            if isinstance(bullets, list) and bullets:
                head = _short(bullets[0], 160)
            if not head:
                head = _short(content, 160)
            if head:
                trace.append(f"- [汇报] {head}")

    conv_txt = "\n".join(conv[-12:])[:SESSION_LIMITS["conversation"]]
    # 轨迹去重（连续重复的同一行没有信息量，只会白占预算）
    dense: list[str] = []
    for line in trace:
        if dense and dense[-1] == line:
            continue
        dense.append(line)
    run_txt = "\n".join(dense[-26:])[:SESSION_LIMITS["prev_run"]]
    sources = [{
        "name": "session_timeline",
        "bytes": len(conv_txt) + len(run_txt),
        "missing": not (conv_txt or run_txt),
        "items": len(items),
        "tools": sum(1 for t in trace if t.startswith("- [tool")),
        "subagents": sum(1 for t in trace if t.startswith("- [subagent")),
        "stages": sum(1 for t in trace if t.startswith("- [阶段")),
    }]
    return conv_txt, run_txt, sources


__all__ = ["DEFAULT_BUDGET_CHARS", "LIMITS", "load"]
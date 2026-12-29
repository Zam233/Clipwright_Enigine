"""质检 Agent（QualityAgent）— 风格一致性与合规校验。

检查项：
1. 时长合规（已有）
2. 轨道完整性（已有）
3. 节奏方差分析 — 镜头时长是否太均匀（缺少起伏）
4. 动画覆盖率 — 文字轨是否有动画
5. 转场覆盖率 — 视频片段之间是否有转场
5b. 轨道相邻性（整数 tick 精确判定）— 视频轨片段重叠 / 间隙
6. 音量峰值检查
7. 空镜头检测 — video/image 素材黑帧/全白帧（frame_validator，有界并行）
8. 动画生效检查 — renderer 降级 / mg_html 缺失 / clip 越界
9. 帧级素材匹配（视觉 LLM 门控）— 关键 scene 抽帧 → VisionService 分析 →
    与文案做 token 重叠打分，低于阈值产出 material_match 错误问题
    （触发 redo_agent="material"，复用与 material_agent 相同的 enable_visual_llm 开关）
10. LLM 语义质检（enable_semantic_qa 门控，默认关闭）— 文案与创意简报一致性 +
    错别字/风格；LLM 失败/超时/非 JSON 一律静默跳过（零行为变化）

质检 Agent 只检测与报告，绝不自动替换素材或重跑管线。
"""

from __future__ import annotations

import asyncio
import os
import re
import statistics
from typing import Any

from clipwright.agents.base import BaseAgent
from clipwright.config import logger
from clipwright.schema.agent import (
    AgentContext,
    AgentDecision,
    QualityInput,
    QualityIssue,
    QualityOutput,
)
from clipwright.schema.timeline import Clip, ClipKind, Timeline, Track
from clipwright.tool.registry import ToolRegistry
# PRD W4.3：提示词已搬到 clipwright/prompts.py（文案逐字一致）
from clipwright.prompts import QUALITY_SEMANTIC_QA_SYSTEM  # noqa: E402
from clipwright.utils.color_contrast import (
    luminance_to_rgb,
    parse_color,
    rgb_to_hex,
    wcag_contrast_ratio,
)

# 空镜头检测有界抽样参数（Bounded sampling）
_MAX_FRAME_CHECK_CLIPS = 30  # 单次质检最多校验的 video/image clip 数，超限跳过并 note
_FRAME_CHECK_CONCURRENCY = 4  # frame_validator 并行度（Semaphore）
_FRAME_CHECK_TIMEOUT_SEC = 30.0  # 单 clip 帧校验超时（秒），超时记 warning
_ANIMATION_RENDERERS = ("hyperframes", "mg_hyperframes")  # 允许的动画渲染器
_FLOAT_EPS = 1e-6
# 轮 84（数码评测专项）：语义质检默认开启的类型——型号/参数/文案一致性
# 是这两类内容的发布硬要求；其余类型维持默认关闭（显式设置仍可覆盖）
_SEMANTIC_QA_DEFAULT_ON = {"digital_review", "knowledge_longform"}
_GLOSSARY_MAX_ISSUES = 10  # 词表校验最多报的问题数，防长文本刷屏


def select_glossary(brief: dict | None, extra_params: dict | None = None) -> list:
    """术语表：请求 extra 优先，其次 brief.glossary；都没有则空列表。"""
    for source in ((extra_params or {}).get("glossary"), (brief or {}).get("glossary")):
        if isinstance(source, list) and source:
            return [str(x) for x in source if str(x).strip()]
    return []


def _is_visual_kind(kind: object) -> bool:
    """视频/图片轨道，或插件注册的 ClipKind（M4：渲染前也按视觉轨参与质检）。"""
    text = str(kind or "")
    if text in (ClipKind.VIDEO.value, ClipKind.IMAGE.value):
        return True
    try:
        from clipwright.services.clip_kind_registry import ClipKindRegistry

        return ClipKindRegistry.is_plugin_kind(text)
    except Exception:  # noqa: BLE001 — 注册表不可用时退回内置判定
        return False


def _timeline_sha(timeline: Any) -> str:
    """时间线当前字节的 sha256（证据绑定的基准版本）。"""
    import hashlib

    try:
        raw = timeline.model_dump_json()
    except Exception:  # noqa: BLE001 — 非 pydantic 对象退化为 str
        raw = str(timeline)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _bind_issue_evidence(issues: list[Any], *, timeline_sha: str = "") -> list[Any]:
    """B19：给每条 issue 绑 clip_id / artifact_sha / evidence。

    clip_id 来自 `location`（`clip:<id>` / `track:<id>/clip:<id>`）或已填的 clip_id；
    证据行保留原描述 + 定位，供主 Agent / 复审直接回查。
    """
    for issue in issues or []:
        loc = str(getattr(issue, "location", "") or "")
        clip_id = str(getattr(issue, "clip_id", "") or "")
        if not clip_id and loc:
            for part in loc.replace("\\", "/").split("/"):
                if part.startswith("clip:"):
                    clip_id = part.split(":", 1)[1]
                    break
        if clip_id:
            issue.clip_id = clip_id
        if timeline_sha and not getattr(issue, "artifact_sha", ""):
            issue.artifact_sha = timeline_sha
        if not getattr(issue, "evidence", None):
            ev = [f"{getattr(issue, 'severity', '')}：{getattr(issue, 'message', '')}"]
            if loc:
                ev.append(f"location={loc}")
            issue.evidence = ev
    return issues


def _build_redo_request(errors: list[Any], *, redo_agent: str, timeline_sha: str) -> dict | None:
    """B19：错误 → 结构化 redo_request；与 needs 互斥（这里永不产出 needs）。"""
    if not errors or not redo_agent:
        return None
    clip_ids = {str(getattr(i, "clip_id", "") or "") for i in errors}
    scope = f"clip:{clip_ids.pop()}" if len(clip_ids) == 1 and "" not in clip_ids else "global"
    return {
        "scope": scope,
        "target_stage": str(redo_agent),
        "base_artifact_sha": timeline_sha,
        "issue_ids": [
            f"{getattr(i, 'category', '')}:{getattr(i, 'clip_id', '') or 'global'}"
            for i in errors[:20]
        ],
    }


def _enabled_clips(timeline: Timeline):
    for track in timeline.tracks or []:
        if getattr(track, "muted", False):
            continue
        for clip in track.clips or []:
            if getattr(clip, "enabled", True) and clip.duration_sec > 0:
                yield track, clip


def _renderable_animation(track: Track, clip: Any) -> bool:
    meta = clip.metadata or {}
    mg = meta.get("mg_def")
    if isinstance(mg, dict) and mg.get("elements"):
        return True
    if str(meta.get("mg_html") or "").strip():
        return True
    if track.kind == ClipKind.ANIMATION and str(clip.asset_id or "").strip():
        return True
    motion = meta.get("motion_spec")
    if isinstance(motion, dict) and motion:
        return True
    return bool(clip.text and (meta.get("text_anim_type") or meta.get("text_animation")))


def animation_coverage_required(timeline: Timeline, category_id: str = "") -> bool:
    from clipwright.animation.catalog import AnimationCatalog
    from clipwright.services.type_spec_runtime import required_markers

    meta = timeline.metadata or {}
    if meta.get("pure_animation") or meta.get("mode") == "full_animation":
        return True
    if category_id and required_markers(category_id):
        return True
    for track, clip in _enabled_clips(timeline):
        if track.kind not in (ClipKind.VIDEO, ClipKind.IMAGE):
            continue
        description = (clip.metadata or {}).get("description")
        if isinstance(description, str) and any(
            mark.get("type") != "transition"
            for mark in AnimationCatalog.parse_marker_from_description(description)
        ):
            return True
    return False


def has_animation_coverage(timeline: Timeline) -> bool:
    return any(_renderable_animation(track, clip) for track, clip in _enabled_clips(timeline))


class QualityAgent(BaseAgent[QualityInput, QualityOutput]):
    """质检 Agent：校验时间线是否符合 Persona 规范和硬约束。"""

    agent_name = "quality_agent"
    #: 能力 → 优先实现（插件可按 capability 声明接管）
    capability_prefer: dict[str, tuple[str, ...]] = {}
    #: 仅列引擎层内置工具；插件工具（如 visual_judge / pv_engine）由插件侧声明 `supported_agents` 动态并入 `effective_tool_whitelist()`。
    tool_whitelist: tuple[str, ...] = ()

    async def execute(
        self, input_data: QualityInput, context: AgentContext
    ) -> QualityOutput:
        issues: list[QualityIssue] = []
        constraints = input_data.constraints or {}
        timeline = input_data.timeline

        # 质检深度默认策略 — basic（仅结构/时长/节奏，零媒体/LLM 开销）
        #   standard（默认，现有行为）/ deep（强制视觉 LLM + 语义质检）。
        # 显式设置 quality_depth 时以它为准，否则沿用各自的独立门控默认值。
        qdepth = str(constraints.get("quality_depth", "standard")).lower()
        enable_visual = constraints.get("enable_visual_llm", False)
        # 轮 84（数码评测专项）：语义质检对评测/知识类默认开启——型号/参数/文案
        # 一致性是这两类内容的发布硬要求；其余类型维持默认关闭。
        # A-08：优先读类型声明（declares.semantic_qa_default），
        # 未声明时回落到旧集合 _SEMANTIC_QA_DEFAULT_ON（D4：本期迁出，一周期后删）。
        from clipwright.services.type_spec_runtime import declare_flag

        semantic_default = declare_flag(
            context.category_plugin_id,
            "semantic_qa_default",
            context.category_plugin_id in _SEMANTIC_QA_DEFAULT_ON,
        )
        enable_semantic = constraints.get("enable_semantic_qa", semantic_default)
        if qdepth == "basic":
            enable_visual = enable_semantic = False
        elif qdepth == "deep":
            enable_visual = enable_semantic = True
        # standard：保持门控开关原样

        if timeline is None:
            return QualityOutput(
                decision=AgentDecision.FAIL,
                passed=False,
                issues=[QualityIssue(severity="error", category="structure", message="时间线为空")],
            )

        # ── 0. 简报特殊要求 → 作为 info 提示（供审阅参考）──
        try:
            brief = input_data.creative_brief or {}
            special = brief.get("special_requirements")
            if isinstance(special, list) and special:
                for req in special[:5]:
                    # info → warning（客户端仅展示 error/warning 级，
                    # info 意味着用户确认的特殊要求在结果页完全不可见）
                    issues.append(QualityIssue(
                        severity="warning", category="brief_requirement",
                        message=f"简报要求（请人工核对是否落实）: {req}",
                    ))
        except Exception:
            logger.exception("简报要求核对失败（该项质检结果缺失）")

        # ── 1. 时长校验 ──
        max_duration = constraints.get("max_duration_sec", 900)
        if timeline.duration_sec > max_duration:
            issues.append(QualityIssue(
                severity="error", category="duration",
                message=f"视频时长 {timeline.duration_sec:.0f}s 超过上限 {max_duration}s",
            ))

        # 最短时长门接入 Persona constraints.min_duration_sec（旧实现硬编码 10s）
        min_duration = constraints.get("min_duration_sec", 10)
        if timeline.duration_sec < min_duration:
            issues.append(QualityIssue(
                severity="warning", category="duration",
                message=(f"视频时长仅 {timeline.duration_sec:.0f}s，"
                         f"低于 Persona 最短要求 {min_duration}s"),
            ))

        # ── 2. 轨道完整性 ──
        tracks = timeline.tracks or []
        if not tracks:
            issues.append(QualityIssue(
                severity="error", category="structure",
                message="时间线没有轨道",
            ))
            return QualityOutput(
                decision=AgentDecision.FAIL, passed=False, issues=issues,
            )

        enabled = list(_enabled_clips(timeline))
        video_clips = [clip for track, clip in enabled if _is_visual_kind(track.kind)]
        if not video_clips and not any(
            _renderable_animation(track, clip)
            or (track.kind in (ClipKind.TEXT, ClipKind.CAPTION) and bool(clip.text))
            for track, clip in enabled
        ):
            issues.append(QualityIssue(
                severity="error", category="structure",
                message="时间线没有可渲染的视频、图片、动画或文字片段",
            ))

        # ── 3. 节奏方差分析 ──
        if len(video_clips) >= 3:
            durations = [c.duration_sec for c in video_clips]
            avg_dur = statistics.mean(durations)
            if len(durations) > 1:
                variance = statistics.stdev(durations) / max(avg_dur, 0.1)
                if variance < 0.15:
                    issues.append(QualityIssue(
                        severity="warning", category="rhythm",
                        message=f"镜头时长方差过小 ({variance:.2f})，剪辑节奏缺少起伏，"
                                f"建议混合短/长镜头（当前平均 {avg_dur:.1f}s）",
                    ))
                elif variance > 1.0:
                    issues.append(QualityIssue(
                        severity="info", category="rhythm",
                        message=f"镜头时长方差较大 ({variance:.2f})，节奏变化丰富",
                    ))
            # 检查是否有过长镜头
            long_clips = [c for c in video_clips if c.duration_sec > 20]
            if long_clips:
                issues.append(QualityIssue(
                    severity="info", category="rhythm",
                    message=f"有 {len(long_clips)} 个镜头超过 20 秒"
                            f"（最长 {max(c.duration_sec for c in long_clips):.0f}s），"
                            f"可能显得拖沓",
                ))

        # ── 4. 动画覆盖率 ──
        text_clips = [clip for track, clip in enabled if track.kind in (ClipKind.TEXT, ClipKind.CAPTION)]
        animation_coverage = sum(_renderable_animation(track, clip) for track, clip in enabled)
        animation_required = animation_coverage_required(timeline, context.category_plugin_id)
        if not animation_coverage and (animation_required or text_clips):
            issues.append(QualityIssue(
                severity="error" if animation_required else "warning", category="animation",
                message="动画覆盖率为 0：未找到可渲染的动画片段",
                location="text_tracks",
            ))
        elif animation_coverage:
            issues.append(QualityIssue(
                severity="info", category="animation",
                message=f"已有 {animation_coverage} 个可渲染动画片段",
            ))

        # ── 5. 转场检查 ──
        transition_count = 0
        for track in tracks:
            for clip in track.clips:
                if clip.transition_in or clip.transition_out:
                    transition_count += 1

        # 按轨道计算间隔（避免跨轨道误报）
        clip_gaps = sum(max(0, len(t.clips) - 1) for t in tracks
                        if _is_visual_kind(t.kind))
        if clip_gaps > 0 and transition_count == 0:
            issues.append(QualityIssue(
                severity="info", category="transition",
                message=f"{clip_gaps} 个片段间无转场效果（默认硬切）",
            ))

        # ── 5b. 轨道相邻性（整数 tick 精确判定，O1 第二阶段）──
        # 视频/图片轨是**顺序拼接**：上一段终点与下一段起点必须严格相接。
        # 重叠会让裁剪/顺序对不上；间隙不会渲染成黑帧（渲染端按顺序 concat），
        # 而是让成片比时间线短——两者都是浮点秒判不准的结构问题，故用 tick 判。
        try:
            adjacency = timeline.adjacency_issues()
        except Exception as exc:  # 结构异常不应让质检整体失败
            logger.debug("QualityAgent: 相邻性检查跳过: %s", exc)
            adjacency = []
        _video_track_ids = {t.id for t in tracks if _is_visual_kind(t.kind)}
        overlaps = [a for a in adjacency if a["kind"] == "overlap" and a["track_id"] in _video_track_ids]
        gaps = [a for a in adjacency if a["kind"] == "gap" and a["track_id"] in _video_track_ids]
        if overlaps:
            worst = min(overlaps, key=lambda a: a["delta_ticks"])
            issues.append(QualityIssue(
                severity="warning", category="structure",
                message=f"{len(overlaps)} 处视频片段重叠（最大 {-worst['delta_sec']:.3f}s："
                        f"{worst['prev']} 与 {worst['next']}），渲染按顺序拼接会与时间线不一致",
            ))
        if gaps:
            largest = max(gaps, key=lambda a: a["delta_ticks"])
            issues.append(QualityIssue(
                severity="info", category="structure",
                message=f"{len(gaps)} 处视频片段间隙（最大 {largest['delta_sec']:.3f}s："
                        f"{largest['prev']} 与 {largest['next']}），间隙不会渲染成黑帧，成片会变短",
            ))

        # ── 5c. 渲染后复核结论（V4 残余）──
        # 渲染阶段如果开了复核（切点复核图 + 全片总览图 + 视觉打分），结论会随
        # RenderResult.review_findings 带出来；调用方放进 constraints 后这里消费，
        # 转成质检问题并复用既有「分类 → redo_agent」映射，于是复核"看见了"就能派工。
        try:
            review_findings = (constraints or {}).get("review_findings") or []
            if review_findings:
                from clipwright.services.post_review import to_quality_issues

                for item in to_quality_issues(list(review_findings)):
                    issues.append(QualityIssue(**item))
        except Exception as exc:  # 复核结论形状异常不应让质检失败
            logger.debug("QualityAgent: 复核结论消费跳过: %s", exc)

        # ── 6. 音量检查 ──
        audio_clips = []
        for track in tracks:
            if track.kind == ClipKind.AUDIO:
                audio_clips.extend(track.clips)

        for clip in audio_clips:
            if clip.volume is not None and clip.volume > 1.0:
                issues.append(QualityIssue(
                    severity="warning", category="audio",
                    message=f"音频 clip {clip.id} 音量 {clip.volume} 超过 1.0，可能爆音",
                ))

        if not audio_clips:
            issues.append(QualityIssue(
                severity="warning", category="audio",
                message="没有音频轨道，视频将无声",
            ))

        # ── 6b. 批2 质检补盲：字幕缺失 / 画面-音频时长不一致 ──
        try:
            has_text = any(
                t.kind in (ClipKind.CAPTION, ClipKind.TEXT) and t.clips
                for t in tracks
            )
            if not has_text:
                issues.append(QualityIssue(
                    severity="warning", category="duration",
                    message="时间线无任何字幕/文字 clip，成片将无字幕",
                ))
            video_dur = sum(
                c.duration_sec for t in tracks if t.kind == ClipKind.VIDEO
                for c in t.clips
            )
            audio_ends = [
                c.start_sec + c.duration_sec
                for t in tracks if t.kind == ClipKind.AUDIO for c in t.clips
                if not (getattr(c, "metadata", {}) or {}).get("bgm")
            ]
            audio_end = max(audio_ends) if audio_ends else 0.0
            if audio_end > 0 and abs(video_dur - audio_end) > 1.5:
                issues.append(QualityIssue(
                    severity="warning", category="duration",
                    message=(f"画面轨总长 {video_dur:.1f}s 与音频终点 {audio_end:.1f}s "
                             f"不一致（偏差 {abs(video_dur - audio_end):.1f}s）"),
                ))
        except Exception:
            logger.exception("音画时长一致性校验失败（该项质检结果缺失）")

        # ── 7. 空镜头检测（frame_validator，有界并行；不检查音频轨）──
        # 批A(R7)：受 quality_depth 门控——basic 跳过（远程逐 clip ffprobe
        # 最多 30×30s，纯校验即拖慢管线数分钟）
        if qdepth != "basic":
            await self._check_blank_shots(video_clips, issues)

        # ── 8. 动画生效检查 ──
        self._check_animations(tracks, timeline, issues)

        # ── 9. 帧级素材匹配检查（视觉 LLM 门控；C3 quality_depth 归一）──
        # 与 material_agent 共用 enable_visual_llm 开关；仅在开启时执行，
        # 避免新增一条常开视觉路径。检查结果进 _quality_issues →
        # redo_agent 建议 material 重做素材。
        if enable_visual:
            frame_issues = await self._check_frame_matches(timeline, context, constraints, enabled=True)
            issues.extend(frame_issues)

        # ── 10. LLM 语义质检（enable_semantic_qa 门控；C3 quality_depth 归一）──
        # 文案与简报一致性 + 错别字/风格；复用视觉 LLM 门控开关模式，
        # 默认关闭；LLM 失败/超时/非 JSON 静默跳过（零行为变化）。
        if enable_semantic:
            # 批D(D3)：proceed 复用路径下简报摘要随 script_skeleton.brief
            # 流转——creative_brief 缺失（raw /run-async）时回退使用
            _brief_for_qa = input_data.creative_brief
            if not _brief_for_qa:
                _sk = getattr(input_data, "script_skeleton", None) or {}
                _sk_brief = _sk.get("brief") if isinstance(_sk, dict) else None
                if isinstance(_sk_brief, dict) and _sk_brief:
                    _brief_for_qa = _sk_brief
            semantic_issues = await self._check_semantic_qa(
                timeline, _brief_for_qa, context
            )
            issues.extend(semantic_issues)

        # ── 11. 术语词表校验（轮 84 数码评测专项；glossary 非空才执行）──
        # 型号/参数/品牌词拼写是评测类发布的硬约束；纯确定性检查（编辑距离
        # ≤2 的近似词 → error），零 LLM 开销。
        glossary = select_glossary(input_data.creative_brief, context.extra_params)
        if isinstance(glossary, list) and glossary:
            issues.extend(self._check_glossary(timeline, [str(t) for t in glossary if str(t).strip()]))

        # ── 10.5 类型同一性（A-09 / PRD F12）──
        # L1 可测代理恒开（零 LLM 成本）：用 signature_traits 判"这是不是该类型的片子"；
        # L2/L3 LLM 裁判默认关闭（D7），关闭时在 info 里显式声明"未做复核"，不许装作判过。
        issues.extend(await _check_type_conformance(timeline, context))

        # ── 10.6 PV 引擎审计（PRD F10）──
        # 有 metadata.pv 的字幕 → 用引擎自己的规则再质检一遍（R01–R11），
        # FAIL 记 error、WARN 记 warning；引擎未配置则显式记 info，
        # 让报告里能看出"这项没做"，而不是假装做过。
        issues.extend(await self._check_pv_engine(timeline))

        issues.extend(self._check_text_animation_style(timeline))
        issues.extend(self._check_text_contrast_rules(timeline, constraints))
        # 持久化视觉证据（由真实抽帧 visual_judge 落盘）必须优先于任何静态回退；
        # 即使能力插件此刻未加载，failed/degraded 事实也必须被质检保留。
        handled_visual_clip_ids: set[str] = set()
        for track in timeline.tracks or []:
            for clip in track.clips or []:
                meta = getattr(clip, "metadata", None) or {}
                mg_def = meta.get("mg_def") if isinstance(meta, dict) else None
                if not isinstance(mg_def, dict) or not mg_def:
                    continue
                status, review_issues = self._persisted_visual_review_issues(clip, mg_def)
                if status:
                    handled_visual_clip_ids.add(str(getattr(clip, "id", "") or ""))
                    issues.extend(review_issues)
        if self.resolve_tool("visual_judge") is not None:
            issues.extend(await self._check_visual_judge_clips(
                timeline, skip_clip_ids=handled_visual_clip_ids,
            ))
        else:
            issues.extend(self._check_mg_clip_rules(
                timeline, skip_clip_ids=handled_visual_clip_ids,
            ))


        # M4-05：若存在已导出成片，调用真实解码复核并回填独立交付质量状态（不修改任务终态）
        _exported_path = str(
            getattr(input_data, "exported_video_path", "")
            or (context.extra_params or {}).get("exported_video_path")
            or ((getattr(timeline, "metadata", None) or {}).get("last_export_path"))
            or ""
        ).strip()
        _all_gaps = list(getattr(input_data, "material_gaps", None) or []) + list(
            getattr(input_data, "edit_gaps", None) or []
        )
        _audio_strat = str((context.extra_params or {}).get("audio_strategy") or "use_original_speech")
        _delivery_status = "needs_material" if _all_gaps else "unverified"
        if _exported_path:
            try:
                from clipwright.services.render_qa import verify_exported_timeline

                _qa_res = verify_exported_timeline(
                    _exported_path,
                    timeline.model_dump(mode="json"),
                    audio_strategy=_audio_strat,
                    unresolved_gaps=_all_gaps,
                )
                _delivery_status = str(_qa_res.get("delivery_status") or _delivery_status)
                for _item in _qa_res.get("issues") or []:
                    if not isinstance(_item, dict):
                        continue
                    _kind = str(_item.get("kind") or "export_qa")
                    _cat = "audio" if "audio" in _kind else "structure"
                    issues.append(QualityIssue(
                        severity=str(_item.get("severity") or "warning"),
                        category=_cat,
                        message=(
                            f"导出解码复核[{_kind}] @{_item.get('time_sec', 0)}s："
                            f"预期 {_item.get('expected')}，实测 {_item.get('actual')}"
                        ),
                        location=f"{_item.get('time_sec', 0)}s",
                        clip_id=str(_item.get("clip_id") or ""),
                        evidence=[
                            f"expected={_item.get('expected')}",
                            f"actual={_item.get('actual')}",
                            f"suggestion={_item.get('suggestion')}",
                        ],
                    ))
            except Exception as _qa_exc:  # noqa: BLE001
                logger.warning("QualityAgent: 导出成片解码复核跳过: %s", _qa_exc)
                _delivery_status = "unverified"

        # ── 判定 ──
        # 2026-11-15 用户裁定：主观语义/简报口径/类型一致性属于“请人工核对”的
        # 提示，不应把整条成片卡死在 render 之前。硬门禁只保留技术性类别
        # （素材缺失/时间线结构/时长节奏/动画/音频/术语）。
        _SUBJECTIVE = {"semantic", "brief_requirement", "type_conformance"}
        for i in issues:
            if i.severity == "error" and i.category in _SUBJECTIVE:
                i.severity = "warning"
                if not i.message.startswith("（主观项，提示）"):
                    i.message = "（主观项，提示）" + i.message
        errors = [i for i in issues if i.severity == "error"]
        decision = AgentDecision.FAIL if errors else AgentDecision.PASS

        # 依据 error 类别建议重做的 Agent（取最上游责任方，下游会联动重做）：
        #   material / material_match → material（重新选材，配合重选循环）
        #   structure/duration/rhythm → edit（重建粗剪时间线）
        #   semantic → edit（C6: 文案错别字/简报偏差多源于文案与结构，映射 edit；
        #              原映射缺失使语义错误既不触发自愈也不令管线失败）
        #   animation/transition      → animation
        #   audio                     → audio
        # 修复：删除复制粘贴产生的重复块——旧实现 audio 分支立即被
        # redo_agent="edit" 覆盖（audio 类 error 会错误重做 edit），且后两个
        # 分支永不可达。保留单一映射表。
        redo_agent = ""
        error_cats = {i.category for i in errors}
        if error_cats & {"material", "material_match"}:
            redo_agent = "material"
        elif error_cats & {"structure", "duration", "rhythm", "semantic"}:
            redo_agent = "edit"
        elif error_cats & {"animation", "transition", "text_style", "contrast"}:
            redo_agent = "animation"
        elif "audio" in error_cats:
            redo_agent = "audio"

        # 轮 84（评分闭环）：确定性 0-100 质量分（error -25 / warning -8 / info -2）
        score = self._compute_score(issues)

        # B19：证据绑定（时间线 sha + 片段 id）与结构化 redo 请求
        _tl_sha = _timeline_sha(timeline)
        _bind_issue_evidence(issues, timeline_sha=_tl_sha)
        _redo = _build_redo_request(errors, redo_agent=redo_agent, timeline_sha=_tl_sha)

        return QualityOutput(
            decision=decision,
            passed=len(errors) == 0,
            issues=issues,
            fix_suggestions=[i.message for i in issues if i.severity in ("error", "warning")],
            redo_agent=redo_agent,
            score=score,
            redo_request=_redo,
            delivery_status="failed" if errors else _delivery_status,
        )

    @staticmethod
    def _check_text_animation_style(timeline) -> list:
        """文字动画必须带样式/时长依据，且不能同一窗多条关键词（PRD FR-7）。"""
        from clipwright.schema.agent import QualityIssue

        issues: list[QualityIssue] = []
        texts = [
            (t, c) for t in timeline.tracks if str(t.kind) == "text"
            for c in (t.clips or [])
        ]
        for t, c in texts:
            meta = getattr(c, "metadata", None) or {}
            style = meta.get("style") or {}
            fill_raw = QualityAgent._clip_text_color(meta, c)
            fill_parsed = parse_color(fill_raw)
            is_pure_white = bool(fill_parsed and fill_parsed[:3] == (255, 255, 255))
            has_box = bool(style.get("box"))
            try:
                has_stroke = float(style.get("stroke_width") or getattr(c, "stroke_width", 0) or 0) > 0
            except (TypeError, ValueError):
                has_stroke = False
            has_shadow = bool(style.get("shadow_color") or getattr(c, "shadow_color", ""))
            if is_pure_white and not (has_box or has_stroke or has_shadow):
                issues.append(QualityIssue(
                    severity="warning", category="text_style",
                    message=f"文字动画 {c.id} 是纯白字且无描边/阴影/底板，可读性差",
                    location=c.id,
                ))
            _spec = meta.get("motion_spec")
            if isinstance(_spec, dict):
                try:
                    from clipwright.animation.motion_spec import MotionSpec
                    from clipwright.animation.motion_spec_validator import validate_motion_spec
                    _v = validate_motion_spec(MotionSpec.model_validate(_spec))
                    if not _v.ok:
                        issues.append(QualityIssue(
                            severity="error", category="animation",
                            message=f"文字动画 {c.id} MotionSpec 非法: {'; '.join(_v.errors[:3])}",
                            location=c.id,
                        ))
                    for _w in _v.warnings[:3]:
                        issues.append(QualityIssue(
                            severity="warning", category="animation",
                            message=f"文字动画 {c.id}: {_w}", location=c.id,
                        ))
                except Exception as _exc:
                    issues.append(QualityIssue(
                        severity="error", category="animation",
                        message=f"文字动画 {c.id} MotionSpec 解析失败: {_exc}",
                        location=c.id,
                    ))
            _provider = str(meta.get("text_provider_id") or "")
            if _provider and _provider != "motion_spec":
                try:
                    from clipwright.animation.text_engine import TextMotionRegistry
                    _has_provider = TextMotionRegistry.has(_provider)
                except Exception:
                    _has_provider = False
                if not _has_provider:
                    issues.append(QualityIssue(
                        severity="error", category="animation",
                        message=f"文字动画 {c.id} 需要 text_motion provider {_provider}，当前不可用",
                        location=c.id,
                    ))
            if str(meta.get("fidelity") or "") == "unsupported":
                issues.append(QualityIssue(
                    severity="error", category="animation",
                    message=f"文字动画 {c.id} 的 provider 声明 fidelity=unsupported",
                    location=c.id,
                ))
            if not str(meta.get("duration_reason") or "").strip():
                issues.append(QualityIssue(
                    severity="warning", category="text_style",
                    message=f"文字动画 {c.id} 缺少 duration_reason（时长无内容依据）",
                    location=c.id,
                ))
        # 样式多样性：全片文字都白字无底板 → 说明“可配置样式”没有兑现
        _fills = {str(((getattr(c, "metadata", None) or {}).get("style") or {}).get("fill") or "").lower()
                  for _, c in texts}
        _any_box = any(bool(((getattr(c, "metadata", None) or {}).get("style") or {}).get("box"))
                       for _, c in texts)
        if len(texts) >= 5 and len(_fills - {""}) <= 1 and not _any_box:
            issues.append(QualityIssue(
                severity="warning", category="text_style",
                message="全片文字样式单一（全部白字且无底板），样式契约未在成片兑现",
                location="text_tracks",
            ))

        # 同一时间窗最多 1 条关键词文字动画
        def _span(c):
            try:
                st = float(c.start_sec or 0)
                du = float(c.duration_sec or 0)
            except (TypeError, ValueError):
                return None
            return st, st + du

        for i, (_, a) in enumerate(texts):
            sa = _span(a)
            if sa is None:
                continue
            a0, a1 = sa
            for _, b in texts[i + 1:]:
                sb = _span(b)
                if sb is None:
                    continue
                b0, b1 = sb
                if min(a1, b1) - max(a0, b0) > 0.2:
                    issues.append(QualityIssue(
                        severity="error", category="text_style",
                        message=f"文字动画 {a.id} 与 {b.id} 时间重叠，会叠字",
                        location=a.id,
                    ))
        return issues


    async def _check_pv_engine(self, timeline: Timeline) -> list[QualityIssue]:
        """把引擎侧的规则审计并入质检（只处理元数据里声明 ``metadata.pv`` 的字幕）。"""
        pv_clips = [
            c for t in timeline.tracks for c in t.clips
            if str(getattr(c, "kind", "")) in ("caption", "text")
            and ((getattr(c, "metadata", None) or {}).get("pv") or {}).get("enabled", True)
            and bool(((getattr(c, "metadata", None) or {}).get("pv") or {}))
        ]
        if not pv_clips:
            return []
        if self.resolve_tool("pv_audit") is None:
            return [QualityIssue(severity="info", category="animation",
                                 message="pv_engine: skipped（未配置引擎，PV 规则未跑）")]
        try:
            tl = timeline.model_dump(mode="json")
            made = await asyncio.wait_for(
                self.call_tool("pv_timeline", timeline=tl), timeout=60,
            )
            path = str(((made.output or {}) if made.status == "success" else {}).get("project_path") or "")
            if not path:
                return [QualityIssue(severity="info", category="animation",
                                     message="pv_engine: 项目转换失败，PV 规则未跑")]
            audit = await asyncio.wait_for(self.call_tool("pv_audit", shots=path), timeout=180)
            out = audit.output or {}
            results: list[QualityIssue] = []
            for rule in out.get("rules") or []:
                level = str(rule.get("level") or "")
                if level not in ("FAIL", "WARN"):
                    continue
                results.append(QualityIssue(
                    severity="error" if level == "FAIL" else "warning",
                    category="animation",
                    message=f"[pv {rule.get('id')}] {str(rule.get('message') or '')[:160]}",
                ))
            if not results and out.get("verdict") == "error":
                results.append(QualityIssue(
                    severity="warning", category="animation",
                    message=f"pv_engine: 审计未跑通（{str(out.get('error') or '')[:80]}）",
                ))
            return results
        except asyncio.TimeoutError:
            return [QualityIssue(severity="warning", category="animation",
                                 message="pv_engine: 审计超时，已跳过")]
        except Exception as exc:  # noqa: BLE001 — 引擎侧异常不该判片子不合格
            logger.warning("QualityAgent: pv_engine 审计跳过: %s", exc)
            return [QualityIssue(severity="info", category="animation",
                                 message=f"pv_engine: 审计跳过（{str(exc)[:80]}）")]

    @staticmethod
    def _compute_score(issues: list[QualityIssue]) -> int:
        """由 issue 列表推导 0-100 质量分（确定性权重，无 LLM）。

        权重：error -25（致命缺陷）、warning -8（观感缺陷）、info -2（提示）。
        passed 判定不使用该分数——分数是审阅参考与可选门槛
        （extra_params.quality_min_score，默认 0 = 不启用）。
        """
        penalty = sum(
            -25 if i.severity == "error" else (-8 if i.severity == "warning" else -2)
            for i in issues
        )
        return max(0, min(100, 100 + penalty))

    # ── 帧级素材匹配检查 ─────────────────────────────────

    @staticmethod
    def _clip_expected_text(clip: Clip) -> str:
        """关键片段的期望文案：优先取注入的场景描述，其次素材标题。"""
        meta = clip.metadata or {}
        return str(meta.get("description") or meta.get("source_title") or "").strip()

    @staticmethod
    def _clip_media_source(clip: Clip) -> str:
        """关键片段的帧提取源：metadata 中的本地路径/URL，或 asset_id（处理后的媒体路径）。"""
        meta = clip.metadata or {}
        return str(meta.get("local_path") or meta.get("url") or clip.asset_id or "").strip()

    async def _check_frame_matches(
        self,
        timeline: Timeline,
        context: AgentContext,
        constraints: dict[str, Any],
        enabled: bool = False,
    ) -> list[QualityIssue]:
        """帧级素材匹配检查（视觉 LLM 门控）。

        Gate: ``constraints["enable_visual_llm"]`` —— 与 material_agent 的
        material_plugin_config 使用同一开关；关闭时直接返回空（不引入常开视觉路径）。
        C3: quality_depth 归一后由调用方传入 enabled（basic=关，deep=强制开）。

        开启时对有界的关键 scene（有文案 + 可提取帧源的 video/image clip，最多
        ``quality_check_max_clips`` 个）抽帧 → VisionService 分析 → 用与
        material_agent 一致的 token 重叠启发式打分；低于阈值产出
        ``material_match`` 错误问题（触发 redo_agent="material"）。
        """
        if not enabled:
            return []

        threshold = float(constraints.get("material_match_threshold", 0.35))
        frame_count = int(constraints.get("quality_frame_count", 1))
        max_clips = int(constraints.get("quality_check_max_clips", 3))

        # 有界关键 scene 子集：优先 metadata 带描述的片段
        key_clips: list[tuple[Clip, str, dict[str, Any]]] = []
        for track in timeline.tracks or []:
            if track.kind not in (ClipKind.VIDEO, ClipKind.IMAGE):
                continue
            for clip in track.clips:
                expected_text = self._clip_expected_text(clip)
                source = self._clip_media_source(clip)
                if expected_text and source:
                    key_clips.append((clip, expected_text, {
                        "local_path": source,
                        "duration_sec": clip.duration_sec,
                    }))
                if len(key_clips) >= max_clips:
                    break
            if len(key_clips) >= max_clips:
                break

        if not key_clips:
            return []

        from clipwright.agents.material_agent import _heuristic_title_match_score
        from clipwright.services.vision import VisionService
        from clipwright.tool.frame_extractor import extract_frames

        issues: list[QualityIssue] = []
        for clip, expected_text, asset in key_clips:
            frame_paths: list[str] = []
            try:
                frame_paths = await extract_frames(asset, frame_count=frame_count)
                if not frame_paths:
                    continue
                service = VisionService()
                analyses = await asyncio.gather(
                    *(service.analyze_image(p) for p in frame_paths)
                )
                tags = list({str(t) for a in analyses for t in a.get("tags", []) if t})
                descriptions = [
                    str(a.get("description", "")) for a in analyses if a.get("description")
                ]
                description = " | ".join(descriptions)
                score = _heuristic_title_match_score(description, tags, expected_text)
                if score < threshold:
                    issues.append(QualityIssue(
                        severity="error",
                        category="material_match",
                        message=(
                            f"素材帧与文案不匹配: clip={clip.id} 匹配分 {score:.2f} "
                            f"(阈值 {threshold:.2f})，建议重做素材匹配"
                        ),
                        location=clip.id,
                    ))
            except Exception as e:
                logger.debug("QualityAgent: 帧匹配检查跳过 clip=%s: %s", clip.id, e)
            finally:
                for p in frame_paths:
                    try:
                        os.remove(p)
                    except OSError:
                        pass
        return issues

    # ── LLM 语义质检（enable_semantic_qa 门控）─────────────

    async def _check_semantic_qa(
        self,
        timeline: Timeline,
        creative_brief: dict[str, Any] | None,
        context: AgentContext,
    ) -> list[QualityIssue]:
        """LLM 语义质检：文案与创意简报一致性 + 错别字/风格。

        Gate: ``constraints["enable_semantic_qa"]``（默认关闭）——与视觉 LLM
        （enable_visual_llm）共用同一 constraints 门控模式；关闭或 LLM
        失败/超时/非 JSON 时直接返回空（零行为变化）。

        LLM 输出仅作数据消费：severity 仅接受 error/warning/info（其余丢弃），
        category 固定为 ``semantic``，location 取首个关键片段 ID。
        """
        # 收集关键片段文案（有文案的 video/image clip，最多 3 个）
        clip_copy: list[tuple[str, str]] = []  # (clip_id, text)
        for track in timeline.tracks or []:
            if track.kind not in (ClipKind.VIDEO, ClipKind.IMAGE):
                continue
            for clip in track.clips:
                text = self._clip_expected_text(clip)
                if not text and clip.text:
                    text = str(clip.text).strip()
                if text:
                    clip_copy.append((clip.id, text))
                    if len(clip_copy) >= 3:
                        break
            if len(clip_copy) >= 3:
                break

        if not clip_copy:
            return []

        # 简报上下文（缺省时占位，避免拼接 None）
        brief = creative_brief or {}
        brief_lines = [
            f"- {key}: {value}"
            for key in ("special_requirements", "overview")
            if (value := brief.get(key)) is not None
        ]
        brief_text = "\n".join(brief_lines) or "（无简报内容）"

        clips_text = "\n".join(f"[{cid}] {text}" for cid, text in clip_copy)
        from clipwright.plugins.prompt_overrides import resolve_constant
        system_prompt = resolve_constant("QUALITY_SEMANTIC_QA_SYSTEM")
        # V1/V15：类型身份 + 质检阶段规范（该类型特有的检查点/反模式）
        from clipwright.services.type_prompts import compose as compose_type_prompt

        system_prompt = compose_type_prompt(
            system_prompt, getattr(context, "category_plugin_id", "") or "", "quality"
        )
        user_prompt = (
            "【创意简报】\n"
            f"{brief_text}\n\n"
            "【视频文案】\n"
            f"{clips_text}\n\n"
            "请检查文案与简报的一致性、错别字与风格问题。"
            '输出格式: {"issues": [{"severity": "error|warning|info", '
            '"category": "semantic", "message": "问题描述"}]}\n'
            "其中 severity 仅可为 error / warning / info。"
        )

        try:
            from clipwright.agents.base import unified_llm_call
            from clipwright.services.llm import LLMService

            result = await unified_llm_call(
                "QualityAgent.semantic_qa",
                lambda: LLMService().structured_output(
                    system_prompt=system_prompt,
                    user_prompt=user_prompt,
                    use_flash=True,
                    pipeline_id=context.pipeline_id,
                ),
                retries=1, timeout=900,
            )
        except Exception as e:
            # LLM 失败/超时 → 静默跳过（零行为变化）
            logger.debug("QualityAgent: 语义质检 LLM 调用失败，跳过: %s", e)
            return []

        # structured_output 已剥离 markdown 围栏并做 JSON 解析；解析失败时
        # 返回 {"content": ...}（无 issues 键），同样视为无可用结果
        raw_issues = result.get("issues") if isinstance(result, dict) else None
        if not isinstance(raw_issues, list):
            logger.debug("QualityAgent: 语义质检返回缺少 issues 列表，跳过")
            return []

        issues: list[QualityIssue] = []
        for item in raw_issues:
            if not isinstance(item, dict):
                continue
            severity = str(item.get("severity", "")).strip().lower()
            if severity not in ("error", "warning", "info"):
                continue
            message = str(item.get("message", "")).strip()
            if not message:
                continue
            issues.append(QualityIssue(
                severity=severity,
                category="semantic",
                message=message,
                location=clip_copy[0][0],
            ))

        if issues:
            from clipwright.services.trace import add_event

            add_event(
                context.pipeline_id,
                "quality",
                "llm",
                f"语义质检: {len(issues)} 条问题",
                {"issues": [i.model_dump() for i in issues]},
            )

        return issues

    # ── 空镜头检测 ──

    @staticmethod
    def _clip_media_path(clip: Clip) -> str:
        """解析 clip 的本地/远程媒体路径（metadata 优先，回退 asset_id）。"""
        meta = clip.metadata or {}
        path = meta.get("local_path") or meta.get("url") or clip.asset_id or ""
        return str(path).strip()

    # ── 11. 术语词表校验（轮 84 数码评测专项）──────────────

    @staticmethod
    def _levenshtein(a: str, b: str, cap: int = 3) -> int:
        """编辑距离（带提前截断上限，避免长串无谓计算）。"""
        if abs(len(a) - len(b)) > cap:
            return cap + 1
        prev = list(range(len(b) + 1))
        for i, ca in enumerate(a, 1):
            cur = [i]
            for j, cb in enumerate(b, 1):
                cur.append(min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + (ca != cb)))
            if min(cur) > cap:
                return cap + 1
            prev = cur
        return prev[-1]

    def _check_glossary(self, timeline: Timeline, terms: list[str]) -> list[QualityIssue]:
        """词表校验：字幕/文字轨中出现词表术语的「近似变体」→ error。

        评测类视频的型号/参数拼写是发布硬约束（如 RTX 5080 写成 5080Ti）。
        确定性检查：精确命中放行；编辑距离 ≤2 的滑窗片段（词长 ≥4）判疑似
        错误。纯文本计算，零 LLM/媒体开销。最多报 _GLOSSARY_MAX_ISSUES 条。
        """
        issues: list[QualityIssue] = []
        if timeline is None or not terms:
            return issues
        texts: list[str] = []
        for t in timeline.tracks:
            if t.kind not in (ClipKind.CAPTION, ClipKind.TEXT):
                continue
            for c in t.clips:
                txt = (getattr(c, "text", "") or "").strip()
                if txt:
                    texts.append(txt)
        if not texts:
            return issues

        import re as _re

        for term in terms:
            if len(term) < 3:
                continue
            if any(term in txt for txt in texts):
                continue  # 精确命中
            # 滑窗近似匹配：短词（≤3 字）误报率高，仅允许距离 1
            max_dist = 1 if len(term) <= 3 else 2
            lo, hi = len(term) - max_dist, len(term) + max_dist
            for txt in texts:
                found = None
                # 从最长窗口降序匹配：报告最接近词表词形的片段（如「安兔免」
                # 而非其前缀「安兔」）
                for size in range(hi, max(2, lo) - 1, -1):
                    for start in range(0, max(1, len(txt) - size + 1)):
                        token = txt[start:start + size]
                        if token == term or not token.strip():
                            continue
                        # 词边界检查：窗口边缘紧贴 ASCII 字母/数字时视为更长
                        # 单词的内部片段（如 "RTX 50" ⊂ "RTX 5080Ti"），跳过，
                        # 避免把正确产品名的子串误判为近似词
                        prev_ch = txt[start - 1] if start > 0 else ""
                        next_ch = txt[start + size] if start + size < len(txt) else ""
                        if (prev_ch.isascii() and prev_ch.isalnum()) or (
                            next_ch.isascii() and next_ch.isalnum()
                        ):
                            continue
                        if self._levenshtein(token, term, cap=max_dist) <= max_dist:
                            found = token
                            break
                    if found:
                        break
                if found:
                    issues.append(QualityIssue(
                        severity="error", category="glossary",
                        message=(f"术语疑似拼写错误：文本出现「{found}」，"
                                 f"词表术语为「{term}」"),
                    ))
                    break
            if len(issues) >= _GLOSSARY_MAX_ISSUES:
                break
        return issues

    async def _check_blank_shots(
        self, video_clips: list[Clip], issues: list[QualityIssue]
    ) -> None:
        """空镜头检测：并行有界调用 frame_validator，is_blank/is_white → error(material)。

        工具失败/超时 → warning（不升级为 error，避免误判）；单次最多校验 30 个
        clip，超出部分跳过并附 note。只校验 video/image 轨内容，不检查音频轨。
        """
        if not video_clips:
            return

        # 轮 81：出片硬门——全占位时间线（asset_id 为空的文字/纯色占位）此前
        # 一路 COMPLETED。占位占比过高 → error 级，接入自愈/门禁阻止「全占位
        # 成片当成功交付」。
        placeholders = [c for c in video_clips if not (c.asset_id or "").strip()]
        if video_clips and len(placeholders) / len(video_clips) > 0.5:
            issues.append(QualityIssue(
                severity="error", category="material",
                message=(f"时间线中 {len(placeholders)}/{len(video_clips)} 个画面片段为无素材占位"
                         "（素材检索失败或素材不可用），成片将为文字/纯色占位；"
                         "请检查素材源配置或 API Key"),
            ))

        to_check = video_clips[:_MAX_FRAME_CHECK_CLIPS]
        if len(video_clips) > _MAX_FRAME_CHECK_CLIPS:
            issues.append(QualityIssue(
                severity="info", category="material",
                message=f"素材数量超过单次质检上限 {_MAX_FRAME_CHECK_CLIPS}，"
                        f"跳过 {len(video_clips) - _MAX_FRAME_CHECK_CLIPS} 个未校验",
            ))

        sem = asyncio.Semaphore(_FRAME_CHECK_CONCURRENCY)

        async def _check_one(clip: Clip) -> None:
            async with sem:
                path = self._clip_media_path(clip)
                if not path:
                    return  # 无路径无法校验 → 跳过
                try:
                    result = await asyncio.wait_for(
                        # 能力动态解析：插件声明 capability="frame_check" 即可接管
                        self.call_tool("frame_check", video_url=path),
                        timeout=_FRAME_CHECK_TIMEOUT_SEC,
                    )
                except asyncio.TimeoutError:
                    issues.append(QualityIssue(
                        severity="warning", category="material",
                        message=f"素材 {clip.id} 帧校验超时，跳过校验",
                        location=clip.id,
                    ))
                    return
                except Exception as exc:  # noqa: BLE001 — 工具异常按 warning 处理
                    issues.append(QualityIssue(
                        severity="warning", category="material",
                        message=f"素材 {clip.id} 帧校验失败: {str(exc)[:120]}",
                        location=clip.id,
                    ))
                    return
                output = (result.output or {}) if getattr(result, "output", None) else {}
                if not output.get("valid"):
                    issues.append(QualityIssue(
                        severity="warning", category="material",
                        message=f"素材 {clip.id} 帧校验不可用"
                                f"（{str(output.get('error', 'unknown'))[:120]}）",
                        location=clip.id,
                    ))
                    return
                if output.get("is_blank") or output.get("is_white"):
                    issues.append(QualityIssue(
                        severity="error", category="material",
                        message=f"素材 {clip.id} 为空镜头/全白帧，需重新选材",
                        location=clip.id,
                    ))

        await asyncio.gather(*(_check_one(c) for c in to_check))

    # ── 动画生效检查 ──

    @staticmethod
    def _clip_text_color(meta: dict, clip: Any) -> str:
        style = meta.get("style") if isinstance(meta.get("style"), dict) else {}
        for cand in (
            meta.get("font_color"),
            meta.get("text_color"),
            meta.get("color"),
            meta.get("fill"),
            style.get("fill"),
            style.get("color"),
            style.get("font_color"),
            getattr(clip, "font_color", "") or "",
        ):
            if isinstance(cand, str) and cand.strip():
                return cand.strip()
        return ""

    @staticmethod
    def _bg_for_clip(meta: dict, timeline: Any = None) -> tuple[str | None, str]:
        """解析 clip 的背景色（显式 bg_color 优先，其次 bg_luminance 等灰反推）。"""
        style = meta.get("style") if isinstance(meta.get("style"), dict) else {}
        for cand in (
            meta.get("bg_color"),
            meta.get("background_color"),
            style.get("background"),
            style.get("bg_color"),
            meta.get("background"),
        ):
            if isinstance(cand, str) and cand.strip().lower() not in ("", "transparent", "none"):
                if parse_color(cand) is not None:
                    return cand.strip(), "bg_color"
        for cand in (
            meta.get("bg_luminance"),
            meta.get("background_luminance"),
            style.get("bg_luminance"),
        ):
            if isinstance(cand, (int, float)):
                lum = float(cand)
                if lum > 1.5:
                    lum /= 255.0
                rgb = luminance_to_rgb(max(0.0, min(1.0, lum)))
                return rgb_to_hex(rgb), f"bg_luminance={cand}"
        return None, ""

    @staticmethod
    def _check_text_contrast_rules(timeline: Timeline, constraints: dict[str, Any] | None = None) -> list[QualityIssue]:
        """确定性对比度硬检（支持 #ffffffff / #RRGGBBAA 8 位 hex）。

        对文字/字幕轨读取 font_color/style.fill，并结合 bg_color 或 bg_luminance
        估算背景亮度，WCAG 对比度 < 4.5 时产出 error(text_style) → redo_agent=animation。
        """
        issues: list[QualityIssue] = []
        try:
            min_ratio = float((constraints or {}).get("min_contrast_ratio", 4.5) or 4.5)
        except (TypeError, ValueError):
            min_ratio = 4.5
        for track in timeline.tracks or []:
            if track.kind not in (ClipKind.TEXT, ClipKind.CAPTION):
                continue
            for clip in track.clips or []:
                meta = getattr(clip, "metadata", None) or {}
                if not isinstance(meta, dict):
                    meta = {}
                fg = QualityAgent._clip_text_color(meta, clip)
                if not fg or parse_color(fg) is None:
                    continue
                bg, bg_note = QualityAgent._bg_for_clip(meta, timeline)
                if not bg:
                    continue
                ratio = wcag_contrast_ratio(fg, bg)
                if ratio is None:
                    continue
                if ratio < min_ratio:
                    issues.append(QualityIssue(
                        severity="error",
                        category="text_style",
                        message=(
                            f"文字 clip {clip.id} 对比度不足 contrast={ratio:.2f} < {min_ratio:g}"
                            f"（font_color={fg} 对背景 {bg} {bg_note}），"
                            "高亮背景上的浅色/白字不可读，需重做动画配色"
                        ),
                        location=clip.id,
                    ))
        return issues

    @staticmethod
    def _check_mg_clip_rules(
        timeline: Timeline, skip_clip_ids: set[str] | None = None,
    ) -> list[QualityIssue]:
        """共享确定性视觉规则：对 clip.metadata.mg_def 做文本卫生/空关键帧/对比度硬检。"""
        issues: list[QualityIssue] = []
        skip_ids = skip_clip_ids or set()
        for track in timeline.tracks or []:
            for clip in track.clips or []:
                if str(getattr(clip, "id", "") or "") in skip_ids:
                    continue
                meta = getattr(clip, "metadata", None) or {}
                if not isinstance(meta, dict):
                    continue
                mg = meta.get("mg_def")
                if not isinstance(mg, dict):
                    continue
                style = mg.get("style") if isinstance(mg.get("style"), dict) else {}
                bg: str | None = None
                sb = style.get("background")
                if (
                    isinstance(sb, str)
                    and sb.strip().lower() not in ("", "transparent", "none")
                    and parse_color(sb) is not None
                ):
                    bg = sb
                elif isinstance(mg.get("bg_luminance"), (int, float)):
                    lum = float(mg["bg_luminance"])
                    if lum > 1.5:
                        lum /= 255.0
                    bg = rgb_to_hex(luminance_to_rgb(max(0.0, min(1.0, lum))))
                for idx, el in enumerate(mg.get("elements") or []):
                    if not isinstance(el, dict):
                        continue
                    etype = str(el.get("type") or "")
                    if etype == "text":
                        content = str(el.get("content") or "")
                        if re.search(r"\\n|\\t|\\r", content):
                            issues.append(QualityIssue(
                                severity="error", category="text_style",
                                message=f"文字动画 {clip.id} 元素 #{idx} 文本残留字面转义符（如 \\n）",
                                location=clip.id,
                            ))
                    if "keyframes" in el and isinstance(el.get("keyframes"), list) and len(el["keyframes"]) == 0:
                        issues.append(QualityIssue(
                            severity="error", category="animation",
                            message=f"文字动画 {clip.id} 元素 #{idx} keyframes 为空，动画不会生效",
                            location=clip.id,
                        ))
                    if bg and etype in ("text", "counter"):
                        el_style = el.get("style") if isinstance(el.get("style"), dict) else {}
                        fg = (
                            el.get("font_color")
                            or el.get("text_color")
                            or el.get("color")
                            or el_style.get("color")
                            or el_style.get("fill")
                        )
                        ratio = wcag_contrast_ratio(fg, bg) if fg else None
                        if ratio is not None and ratio < 4.5:
                            issues.append(QualityIssue(
                                severity="error", category="text_style",
                                message=(
                                    f"文字动画 {clip.id} 元素 #{idx} 对比度不足 "
                                    f"contrast={ratio:.2f} < 4.5（{fg} 对 {bg}）"
                                ),
                                location=clip.id,
                            ))
        return issues

    @staticmethod
    def _persisted_visual_review_issues(
        clip: Any, mg_def: dict[str, Any],
    ) -> tuple[str, list[QualityIssue]]:
        """将生成链落盘的视觉复核结论转换为质检问题。

        返回 `(status, issues)`；`status` 为空表示缺少可用证据（或指纹已过期），
        调用方应回退静态/工具检查。
        """
        from clipwright.animation.agentic_runtime import mg_fingerprint

        meta = getattr(clip, "metadata", None) or {}
        if not isinstance(meta, dict):
            return "", []
        review = meta.get("visual_review")
        status = ""
        findings: list[Any] = []
        reasons: list[str] = []
        if isinstance(review, dict):
            review_fp = str(review.get("mg_fingerprint") or "").strip()
            current_fp = mg_fingerprint(mg_def)
            if review_fp and review_fp != current_fp:
                return "", []
            status = str(review.get("status") or "").strip().lower()
            raw_findings = meta.get("visual_findings") or []
            findings = raw_findings if isinstance(raw_findings, list) else []
            raw_reasons = review.get("degraded_reasons") or []
            if isinstance(raw_reasons, list):
                reasons = [str(x) for x in raw_reasons if str(x).strip()]
            if not reasons and review.get("evidence_status") == "incomplete_background":
                reasons = ["incomplete_background"]
        else:
            status = str(meta.get("visual_status") or "").strip().lower()
        clip_id = str(getattr(clip, "id", "") or "")
        if status == "ok":
            return "ok", []
        if status == "degraded":
            detail = ", ".join(reasons) or "visual_evidence_degraded"
            return "degraded", [QualityIssue(
                severity="warning", category="animation",
                message=f"视觉质检降级（{clip_id}）: {detail}",
                location=clip_id,
            )]
        if status == "failed":
            observations = [
                str(item.get("observation") or item.get("message") or "")
                for item in findings
                if isinstance(item, dict)
                and str(item.get("severity") or "error").strip().lower()
                in ("error", "blocking", "fatal", "critical", "high")
            ]
            detail = "；".join(x for x in observations if x) or "视觉质检未通过"
            return "failed", [QualityIssue(
                severity="error", category="animation",
                message=f"持久视觉质检失败（{clip_id}）: {detail}",
                location=clip_id,
            )]
        return "", []

    async def _check_visual_judge_clips(
        self, timeline: Timeline, skip_clip_ids: set[str] | None = None,
    ) -> list[QualityIssue]:
        """能力可用时经语义能力 visual_judge 抽检带 mg_def 的动画片段。"""
        skip_ids = skip_clip_ids or set()
        mg_clips: list[tuple[Any, dict[str, Any]]] = []
        for track in timeline.tracks or []:
            for clip in track.clips or []:
                if str(getattr(clip, "id", "") or "") in skip_ids:
                    continue
                meta = getattr(clip, "metadata", None) or {}
                if isinstance(meta, dict) and isinstance(meta.get("mg_def"), dict) and meta["mg_def"]:
                    mg_clips.append((clip, meta["mg_def"]))
        if not mg_clips:
            return []
        issues: list[QualityIssue] = []
        for clip, mg_def in mg_clips:
            try:
                res = await self.call_tool(
                    "visual_judge",
                    mg_def=mg_def,
                    texts=[getattr(clip, "text", "")] if getattr(clip, "text", "") else None,
                    mode="fast_deterministic",
                )
            except Exception as exc:  # noqa: BLE001 — 能力异常不阻断质检
                logger.debug("QualityAgent: visual_judge 调用跳过 clip=%s: %s", getattr(clip, "id", ""), exc)
                continue
            status = str(getattr(res, "status", "")).lower()
            if not status.endswith("success"):
                continue
            verdict = getattr(res, "output", None) or {}
            if not isinstance(verdict, dict):
                continue
            added_blocking = False
            for it in verdict.get("issues") or []:
                if not isinstance(it, dict):
                    continue
                if str(it.get("severity") or "error").strip().lower() not in ("error", "blocking"):
                    continue
                dim = str(it.get("dimension") or "").lower()
                code = str(it.get("code") or "").lower()
                if code in ("low_contrast", "duplicate_text", "escaped_newline_leak") or dim in (
                    "readability", "text_hygiene"
                ):
                    category = "text_style"
                elif dim == "subject_fidelity":
                    category = "material"
                else:
                    category = "animation"
                added_blocking = True
                issues.append(QualityIssue(
                    severity="error",
                    category=category,
                    message=(
                        f"[{it.get('failure_id') or code or 'visual'}] "
                        f"{it.get('message') or it.get('code') or '视觉体检未通过'}"
                    ),
                    location=getattr(clip, "id", None),
                ))
            verdict_status = str(verdict.get("status") or "").strip().lower()
            if verdict.get("passed") is False and not added_blocking:
                issues.append(QualityIssue(
                    severity="error", category="animation",
                    message=f"视觉体检未通过（status={verdict_status or 'failed'}）",
                    location=getattr(clip, "id", None),
                ))
            elif verdict_status == "degraded":
                issues.append(QualityIssue(
                    severity="warning", category="animation",
                    message=f"视觉体检降级（{getattr(clip, 'id', '')}）: {verdict.get('degraded_reasons') or 'visual_evidence_degraded'}",
                    location=getattr(clip, "id", None),
                ))
        return issues

    def _check_animations(
        self, tracks: list[Track], timeline: Timeline, issues: list[QualityIssue]
    ) -> None:
        """动画生效检查：renderer 降级 / mg_html 缺失 → warning(animation)；越界 → warning。

        只检查 animation 轨 clip；质检只报告，不自动替换。
        """
        for track in tracks:
            if track.kind != ClipKind.ANIMATION:
                continue
            for clip in track.clips:
                meta = clip.metadata or {}
                renderer = str(meta.get("renderer", "") or "").strip() or "drawtext"
                reason = str(meta.get("mg_fallback_template") or "hyperframes 不可用/降级")
                html_missing = not str(meta.get("mg_html", "") or "").strip()
                mg_def_present = bool(meta.get("mg_def"))
                if renderer not in _ANIMATION_RENDERERS:
                    issues.append(QualityIssue(
                        severity="warning", category="animation",
                        message=f"动画 clip {clip.id} 未走 hyperframes 渲染"
                                f"（renderer={renderer}），已降级: {reason}",
                        location=clip.id,
                    ))
                elif html_missing:
                    if renderer == "mg_hyperframes":
                        issues.append(QualityIssue(
                            severity="warning", category="animation",
                            message=f"动画 clip {clip.id} mg_hyperframes 缺少 mg_html"
                                    f"（{reason}），动画可能未生效",
                            location=clip.id,
                        ))
                    if not mg_def_present:
                        issues.append(QualityIssue(
                            severity="error", category="animation",
                            message=f"动画 clip {clip.id} 缺少 mg_html 且无 mg_def"
                                    f"（renderer={renderer}），动画无法渲染（需重做动画）",
                            location=clip.id,
                        ))
                # 越界检查
                end = clip.start_sec + clip.duration_sec
                if clip.start_sec < 0 or end > timeline.duration_sec + _FLOAT_EPS:
                    issues.append(QualityIssue(
                        severity="warning", category="animation",
                        message=f"动画 clip {clip.id} 越界"
                                f"（{clip.start_sec:.1f}s~{end:.1f}s 超出时间线 "
                                f"{timeline.duration_sec:.1f}s）",
                        location=clip.id,
                    ))


# ── A-09：类型同一性校验（模块级，便于单测与复用）──────────────────────────


async def _check_type_conformance(timeline, context) -> list[QualityIssue]:
    """用 ``signature_traits`` 判"这是不是该类型的片子"（PRD F12 L1 + V17 L2）。

    - L1 可测代理恒开（零 LLM 成本）；
    - L2/L3 LLM 裁判默认关闭（D7）；开启时真调 LLM 并把判据写进问题清单，
      关闭时追加一条 info 明确"未做复核"（绝不假装判过）；
    - 类型未声明 ``signature_traits`` → 返回空（零行为变化）。
    """
    category_id = getattr(context, "category_plugin_id", "") or ""
    if not category_id or timeline is None:
        return []
    try:
        from clipwright.services.genre_conformance import acheck_conformance
        from clipwright.services.genre_judge import judge_enabled, llm_judge
        from clipwright.services.trait_collector import collect_traits
        from clipwright.services.type_spec_runtime import load_spec

        spec = load_spec(category_id)
        if not spec.traits:
            return []

        extra = getattr(context, "extra_params", {}) or {}
        grid = None
        try:
            from clipwright.services.mv_cues import build_grid

            bpm = float(extra.get("bpm") or 0)
            if bpm > 0:
                grid = build_grid(bpm, float(extra.get("beat_zero_sec") or 0))
        except Exception:  # noqa: BLE001 - 网格不可用不影响 L1
            grid = None

        measured = collect_traits(timeline, grid=grid)
        enabled = judge_enabled(extra)
        judge_fn = None
        if enabled:

            async def _judge(traits, measured_now, report):
                return await llm_judge(
                    traits,
                    measured_now,
                    report,
                    type_id=category_id,
                    timeline=timeline,
                )

            judge_fn = _judge

        report = await acheck_conformance(
            spec.traits,
            measured,
            enable_genre_judge=enabled,
            judge=judge_fn,
        )
    except Exception as exc:  # noqa: BLE001 - 校验失败不得让质检整体崩
        logger.warning("类型同一性校验失败（已跳过）: %s", exc)
        return []

    out: list[QualityIssue] = []
    for item in report.traits:
        if item.passed:
            continue
        out.append(
            QualityIssue(
                severity="error" if item.enforce == "strict" else "warning",
                category="type_conformance",
                message=(
                    f"类型「{category_id}」指标不符：{item.render()}"
                    + (f"（{item.reason}）" if item.reason else "")
                ),
            )
        )
    if report.judge == "skipped":
        out.append(
            QualityIssue(
                severity="info",
                category="type_conformance",
                message="未做 LLM 同一性复核（D7 默认关闭）；L1 可测指标已计算",
            )
        )
    elif report.judge == "mismatch":
        # V17：裁判判错配 → 进 error（带判据），让重做循环知道"指标可能都过了，
        # 但形态不是这个类型"，否则只按 strict 指标重做会一直改不动气质。
        detail = report.judge_detail or {}
        reasons = [str(r) for r in (detail.get("reasons") or []) if str(r).strip()]
        evidence = detail.get("evidence") or []
        rendered_evidence = "；".join(
            f"{e.get('metric')}={e.get('value')}（应 {e.get('expectation')}）"
            for e in evidence
            if isinstance(e, dict) and e.get("metric")
        )
        message = "类型同一性裁判判为错配（LLM 裁判）"
        if reasons:
            message += "：" + "；".join(reasons[:4])
        if rendered_evidence:
            message += f"。证据：{rendered_evidence}"
        out.append(
            QualityIssue(severity="error", category="type_conformance", message=message)
        )
    return out


async def check_timeline_with_visual_judge(
    agent: Any,
    timeline: Any,
) -> dict[str, Any]:
    """M4-BE-1：质检阶段经语义能力 `visual_judge` 抽检时间线 MG/文字片段（缺插件时优雅跳过）。"""
    checked = 0
    passed = 0
    scores: list[float] = []
    issues: list[QualityIssue] = []

    for track in getattr(timeline, "tracks", None) or []:
        for clip in getattr(track, "clips", None) or []:
            meta = getattr(clip, "metadata", None) or {}
            mg_def = meta.get("mg_def") if isinstance(meta, dict) else None
            txt = getattr(clip, "text", None) or ""
            if not mg_def and not txt:
                continue
            res = await agent.call_tool(
                "visual_judge",
                mg_def=mg_def if isinstance(mg_def, dict) else None,
                texts=[txt] if txt else [],
            )
            status = str(getattr(res, "status", "")).lower()
            if status.endswith("not_found"):
                return {"skipped": True, "checked": 0, "passed": 0, "issues": []}
            if status.endswith("success") and isinstance(res.output, dict):
                checked += 1
                verdict = res.output
                if verdict.get("passed"):
                    passed += 1
                if isinstance(verdict.get("score"), (int, float)):
                    scores.append(float(verdict["score"]))
                for it in verdict.get("issues") or []:
                    if isinstance(it, dict):
                        issues.append(
                            QualityIssue(
                                severity="error" if it.get("severity") == "error" else "warning",
                                category="visual_judge",
                                message=str(it.get("message") or it.get("code") or "视觉体检未通过"),
                            )
                        )

    return {
        "skipped": False,
        "checked": checked,
        "passed": passed,
        "avg_score": round(sum(scores) / len(scores), 2) if scores else None,
        "issues": issues,
    }


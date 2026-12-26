"""B3.4 纯动画全片端到端测试（StyleBible → 三层动画轨 → 真实 FFmpeg 直出 MP4）。

覆盖：
- 零实拍素材、多幕/竖屏/主题切换下的 StyleBible 一致性与 WCAG 对比度；
- StructureAgent 纯动画完整分镜输出；
- EditAgent 纯动画骨架（无任何非空 video clip，保留 audio/caption/分镜标记）；
- AnimationAgent 三层画布（bg_anim / main_anim / accent_anim）+ 合法 MGDef；
- 可选 `image_generate` 能力：空 URL / 不可用 / 合法 data URI 消费与干净降级；
- RenderService 真实 FFmpeg 渲染：音轨、字幕、非空动画像素、bt709、
  有损重编码 1–2 代、AV sync ≤ 0.1s；
- 空视觉时间线快速失败。
"""

from __future__ import annotations

import base64
import io
import json
import shutil
import subprocess
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

import pytest
from PIL import Image

from clipwright.agents.animation_agent import AnimationAgent
from clipwright.agents.edit_agent import EditAgent
from clipwright.agents.quality_agent import QualityAgent
from clipwright.agents.structure_agent import StructureAgent
from clipwright.animation import mg_fastpath
from clipwright.animation.mg.validator import validate_mg_json
from clipwright.animation.style_bible import StyleBible
from clipwright.config import settings
from clipwright.schema.agent import (
    AgentContext,
    AgentDecision,
    AnimationInput,
    EditInput,
    QualityInput,
    StructureInput,
)
from clipwright.schema.timeline import Timeline
from clipwright.schema.tool import ToolExecResult, ToolStatus
from clipwright.services import render as render_mod
from clipwright.services.blueprint_resolver import BlueprintResolver
from clipwright.services.render import RenderService
from clipwright.tool.base import BaseTool
from clipwright.tool.registry import ToolRegistry
from clipwright.utils.color_contrast import wcag_contrast_ratio
from plugins.visual_judge.judge import evaluate_visual_rules


class _OfflineLLM:
    """测试内离线 LLM：任何调用立即失败，确保不触网。"""

    last_usage = None

    async def structured_output(self, **_: Any) -> Any:
        raise RuntimeError("offline test LLM disabled")

    async def ask(self, *_a: Any, **_kw: Any) -> Any:
        raise RuntimeError("offline test LLM disabled")

    async def with_tools(self, *_a: Any, **_kw: Any) -> Any:
        raise RuntimeError("offline test LLM disabled")


def _require_ffmpeg() -> None:
    assert shutil.which("ffmpeg") and shutil.which("ffprobe"), "ffmpeg/ffprobe required"


def _make_sine_wav(path: Path, duration_sec: float = 3.0, freq: int = 440) -> Path:
    _require_ffmpeg()
    subprocess.run(
        [
            "ffmpeg", "-y", "-loglevel", "error", "-f", "lavfi",
            "-i", f"sine=frequency={freq}:duration={duration_sec}",
            "-ar", "16000", "-ac", "1", str(path),
        ],
        check=True,
        capture_output=True,
    )
    assert path.is_file() and path.stat().st_size > 1000
    return path


def _probe_mp4(path: Path) -> dict[str, Any]:
    _require_ffmpeg()
    p = subprocess.run(
        [
            "ffprobe", "-v", "error", "-show_format", "-show_streams",
            "-of", "json", str(path),
        ],
        check=True,
        capture_output=True,
        text=True,
    )
    data = json.loads(p.stdout or "{}")
    streams = data.get("streams") or []
    fmt = data.get("format") or {}
    video = next((s for s in streams if s.get("codec_type") == "video"), None)
    audio = next((s for s in streams if s.get("codec_type") == "audio"), None)
    return {
        "video": video,
        "audio": audio,
        "has_audio": audio is not None,
        "width": int((video or {}).get("width") or 0),
        "height": int((video or {}).get("height") or 0),
        "color_space": str((video or {}).get("color_space") or ""),
        "color_primaries": str((video or {}).get("color_primaries") or ""),
        "color_transfer": str((video or {}).get("color_transfer") or ""),
        "pix_fmt": str((video or {}).get("pix_fmt") or ""),
        "avg_frame_rate": str((video or {}).get("avg_frame_rate") or ""),
        "duration": float(fmt.get("duration") or (video or {}).get("duration") or 0.0),
        "video_duration": float((video or {}).get("duration") or 0.0),
        "audio_duration": float((audio or {}).get("duration") or 0.0),
    }


def _assert_av_sync(
    info: dict[str, Any], *, max_drift_sec: float = 0.1, expected_duration: float | None = None
) -> None:
    assert info["video"] is not None and info["audio"] is not None and info["has_audio"] is True
    video, audio = info["video"], info["audio"]
    v_dur = float(info["video_duration"] or 0.0)
    a_dur = float(info["audio_duration"] or 0.0)
    assert v_dur > 0 and a_dur > 0, f"invalid stream durations v={v_dur} a={a_dur}"
    v_start = float(video.get("start_time") or 0.0)
    a_start = float(audio.get("start_time") or 0.0)
    for label, delta in (
        ("start", v_start - a_start),
        ("duration", v_dur - a_dur),
        ("end", (v_start + v_dur) - (a_start + a_dur)),
    ):
        assert abs(delta) <= max_drift_sec + 1e-9, f"AV sync {label} drift {delta:.3f}s"
    if expected_duration is not None:
        assert abs(v_dur - expected_duration) <= max_drift_sec, (
            f"video duration {v_dur:.3f}s vs expected {expected_duration:.3f}s"
        )


def _count_lossy_reencodes(cmds: list[list[str]]) -> int:
    lossless_or_alpha = {"copy", "qtrle", "prores", "prores_ks", "ffv1", "png", "rawvideo"}
    video_exts = {".mp4", ".mkv", ".mov", ".webm", ".ts"}
    count = 0
    for cmd in cmds:
        if not cmd:
            continue
        exe = Path(str(cmd[0])).stem.lower()
        if "ffmpeg" not in exe:
            continue
        out_path = str(cmd[-1])
        if Path(out_path).suffix.lower() not in video_exts:
            continue
        out_name = Path(out_path).name.lower()
        if (
            "trim_cache" in out_path.lower()
            or out_name.startswith(("trim_", "fallback_", "gap"))
        ):
            continue
        vcodec = ""
        for idx, tok in enumerate(cmd[:-1]):
            if tok in ("-c:v", "-vcodec", "-codec:v", "-c:v:0", "-codec:v:0"):
                vcodec = str(cmd[idx + 1]).strip().lower()
            elif tok == "-c" and idx + 1 < len(cmd):
                vcodec = str(cmd[idx + 1]).strip().lower()
        if vcodec in lossless_or_alpha or "-vn" in cmd:
            continue
        count += 1
    return count


def _record_render_cmds(monkeypatch: pytest.MonkeyPatch) -> list[list[str]]:
    cmds: list[list[str]] = []
    orig = render_mod.run_tracked_ff

    def _spy(cmd: list[str], **kw: Any) -> Any:
        cmds.append(list(cmd))
        return orig(cmd, **kw)

    monkeypatch.setattr(render_mod, "run_tracked_ff", _spy)
    return cmds


def _extract_frame(video: Path, time_sec: float, out_png: Path) -> Image.Image:
    _require_ffmpeg()
    subprocess.run(
        [
            "ffmpeg", "-y", "-loglevel", "error",
            "-ss", f"{time_sec:.3f}", "-i", str(video),
            "-frames:v", "1", str(out_png),
        ],
        check=True,
        capture_output=True,
    )
    return Image.open(out_png).convert("RGB")


@contextmanager
def _tool_registry_snapshot() -> Iterator[None]:
    tool_items = dict(ToolRegistry._tools)
    shadowed = dict(ToolRegistry._shadowed)
    fallbacks = {k: list(v) for k, v in ToolRegistry._FALLBACK_CHAINS.items()}
    try:
        yield
    finally:
        ToolRegistry._tools.clear()
        ToolRegistry._tools.update(tool_items)
        ToolRegistry._shadowed.clear()
        ToolRegistry._shadowed.update(shadowed)
        ToolRegistry._FALLBACK_CHAINS.clear()
        ToolRegistry._FALLBACK_CHAINS.update(fallbacks)


def _pure_context(
    *,
    pipeline_id: str,
    topic: str = "纯动画原理",
    extra: dict[str, Any] | None = None,
) -> AgentContext:
    params: dict[str, Any] = {
        "mode": "full_animation",
        "forbid_ai_image": True,
    }
    if extra:
        params.update(extra)
    return AgentContext(
        pipeline_id=pipeline_id,
        persona_id="default",
        category_plugin_id="explainer_animation",
        topic=topic,
        extra_params=params,
    )


def _sample_scenes() -> list[dict[str, Any]]:
    return [
        {
            "scene_id": "s1",
            "title": "原理",
            "narration": "纯动画原理拆解",
            "duration_sec": 1.0,
            "description": "【逻辑动画】bar_chart：核心指标",
        },
        {
            "scene_id": "s2",
            "title": "流程",
            "narration": "三步完成生成",
            "duration_sec": 1.0,
            "description": "【逻辑动画】flow_chart：三步流程",
        },
        {
            "scene_id": "s3",
            "title": "结论",
            "narration": "数据驱动表达",
            "duration_sec": 1.0,
            "description": "【逻辑动画】comparison：方案对比",
        },
    ]


def _animation_layers(timeline: Timeline) -> dict[str, Any]:
    return {
        str(t.metadata.get("layer")): t
        for t in timeline.tracks
        if str(t.kind) == "animation" and t.metadata.get("layer")
    }


def _assert_valid_three_layers(timeline: Timeline) -> dict[str, Any]:
    layers = _animation_layers(timeline)
    assert {"bg_anim", "main_anim", "accent_anim"} <= set(layers)
    bible = timeline.metadata.get("style_bible") or {}
    palette = bible.get("palette") or {}
    assert palette.get("background") and palette.get("text")
    for layer_name, track in layers.items():
        assert track.clips, f"{layer_name} has no clip"
        for clip in track.clips:
            mg_def = clip.metadata.get("mg_def")
            assert isinstance(mg_def, dict), f"{layer_name} missing mg_def"
            ok, errs = validate_mg_json(mg_def, strict_endpoints=True)
            assert ok, f"{layer_name}: {errs}"
            fast_ok, fast_reason = mg_fastpath.fastpath_eligible(mg_def)
            assert fast_ok, f"{layer_name} not fastpath eligible: {fast_reason}"
            has_bg_el = any(e.get("type") == "bg" for e in mg_def.get("elements") or [])
            if layer_name == "bg_anim":
                bg_els = [e for e in mg_def["elements"] if e.get("type") == "bg"]
                assert bg_els and str(bg_els[0].get("background")).lower() == str(
                    palette.get("background")
                ).lower()
                verdict = evaluate_visual_rules(mg_def=mg_def, allow_opaque_background=True)
                assert verdict["passed"] is True, (layer_name, verdict)
                verdict_strict = evaluate_visual_rules(
                    mg_def=mg_def, allow_opaque_background=False
                )
                assert verdict_strict["passed"] is False
            else:
                assert not has_bg_el, f"{layer_name} must stay transparent"
                verdict = evaluate_visual_rules(mg_def=mg_def, allow_opaque_background=False)
                assert verdict["passed"] is True, (layer_name, verdict)
    return layers


# ── 1. StyleBible 多幕 / 竖屏 / 主题一致性 ───────────────────────────────────


def test_b34_style_bible_consistent_across_20_scenes_90s_and_themes() -> None:
    eff = BlueprintResolver().resolve("explainer_animation")
    paper = StyleBible.from_blueprint(eff)
    assert paper.visual_theme_id == "warm_paper_handdrawn"
    assert paper.palette["background"] == "#f5efe6"
    assert "#111111" not in str(paper.palette).lower()
    assert wcag_contrast_ratio(paper.palette["text"], paper.palette["background"]) >= 4.5
    assert paper.typography.font_family and paper.typography.weight and paper.typography.scale
    assert paper.background.mode and paper.background.pattern and paper.background.color
    assert paper.motion.curve_personality and paper.motion.easing and paper.motion.transition

    # 20 幕 / 90s 场景全片 token 严格一致，重复合成结果确定
    tokens_20 = [paper.scene_style(i) for i in range(20)]
    assert all(tok == tokens_20[0] for tok in tokens_20)
    tokens_90 = [paper.scene_style(i) for i in range(90)]
    assert all(tok == tokens_90[0] for tok in tokens_90)
    assert paper.scene_style(0) == paper.scene_style(21)
    again = StyleBible.from_blueprint(
        {"visual_theme_id": "warm_paper_handdrawn", "scene_count": 90, "duration_sec": 90}
    )
    assert again.to_dict()["palette"] == paper.palette
    assert again.to_dict()["typography"] == paper.typography.model_dump(mode="json")

    # 差异化主题：editorial_dark_gold 真实暗底高对比，不得退化为同一色板
    gold = StyleBible.from_blueprint(
        {"visual_theme_id": "editorial_dark_gold", "scene_count": 15}
    )
    assert gold.palette["background"] == "#0f1115"
    assert gold.palette["background"] != paper.palette["background"]
    assert gold.palette != paper.palette
    assert wcag_contrast_ratio(gold.palette["text"], gold.palette["background"]) >= 4.5
    gold_tokens = [gold.scene_style(i) for i in range(15)]
    assert all(tok == gold_tokens[0] for tok in gold_tokens)
    assert gold.motion.curve_personality != paper.motion.curve_personality or (
        gold.background.pattern != paper.background.pattern
        or gold.palette["text"] != paper.palette["text"]
    )


# ── 2. StructureAgent 纯动画完整分镜 ─────────────────────────────────────────


async def test_b34_structure_agent_outputs_pure_animation_storyboard(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "llm_api_key", "")
    agent = StructureAgent()
    agent._llm = _OfflineLLM()  # type: ignore[assignment]
    ctx = _pure_context(pipeline_id="b34_structure", topic="聊透纯动画拆解")
    out = await agent.execute(
        StructureInput(
            context=ctx,
            creative_blueprint={"visual_theme_id": "warm_paper_handdrawn"},
        ),
        ctx,
    )
    assert out.decision == AgentDecision.PASS
    assert out.scenes
    for scene in out.scenes:
        assert scene.get("visual_metaphor")
        assert scene.get("camera_type") and scene.get("composition")
        assert isinstance(scene.get("background_intent"), dict) and scene["background_intent"]
        assert isinstance(scene.get("transition_intent"), dict) and scene["transition_intent"]
        assert scene.get("animation_layers") == ["bg_anim", "main_anim", "accent_anim"]
        assert "【" in scene.get("description", "") and "需补充素材" not in scene["description"]
    assert out.script_skeleton.get("mode") == "full_animation"
    assert out.script_skeleton.get("pure_animation") is True
    assert out.script_skeleton["style_bible"]["palette"]["background"] == "#f5efe6"


# ── 3. 纯动画端到端：零素材 → StyleBible → 三层 MG → 真实 FFmpeg 成片 ───────


async def test_b34_zero_footage_pure_animation_pipeline_real_mp4_render(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _require_ffmpeg()
    monkeypatch.setattr(settings, "llm_api_key", "")

    ctx = _pure_context(pipeline_id="b34_pipeline_render")
    edit_agent = EditAgent()
    edit_agent._llm = _OfflineLLM()  # type: ignore[assignment]
    edit_out = await edit_agent.execute(
        EditInput(
            context=ctx,
            candidate_clips=[],
            script_skeleton={"scenes": _sample_scenes()},
        ),
        ctx,
    )
    assert edit_out.decision == AgentDecision.PASS
    edit_tl = edit_out.timeline
    assert edit_tl is not None
    assert not any(t.kind == "video" and t.clips for t in edit_tl.tracks)
    assert edit_tl.metadata.get("mode") == "full_animation"
    assert edit_tl.metadata.get("pure_animation") is True
    assert edit_tl.metadata["style_bible"]["palette"]["background"] == "#f5efe6"
    assert len(edit_tl.metadata.get("pure_animation_scenes") or []) == 3
    assert any(t.kind == "audio" and t.clips for t in edit_tl.tracks)
    caption_track = next(t for t in edit_tl.tracks if t.kind == "caption")
    assert caption_track.clips

    anim_agent = AnimationAgent()
    anim_agent._llm = _OfflineLLM()  # type: ignore[assignment]
    anim_out = await anim_agent.execute(
        AnimationInput(timeline=edit_tl, context=ctx), ctx
    )
    assert anim_out.decision == AgentDecision.PASS
    timeline = anim_out.timeline
    assert timeline is not None
    layers = _assert_valid_three_layers(timeline)
    assert len(layers["bg_anim"].clips) == 3
    assert len(layers["main_anim"].clips) == 3
    assert len(layers["accent_anim"].clips) == 3
    assert timeline.metadata["pure_animation"] is True
    assert timeline.metadata["style_bible"]["palette"]["background"] == "#f5efe6"

    # 全片 3 幕共用同一 StyleBible 色板/字体（无逐幕漂移）
    bg_colors = {
        e.get("background")
        for clip in layers["bg_anim"].clips
        for e in clip.metadata["mg_def"]["elements"]
        if e.get("type") == "bg"
    }
    assert bg_colors == {"#f5efe6"}
    title_colors = {
        e.get("font_color")
        for clip in layers["main_anim"].clips
        for e in clip.metadata["mg_def"]["elements"]
        if e.get("type") == "text"
    }
    assert title_colors == {timeline.metadata["style_bible"]["palette"]["text"]}

    wav = _make_sine_wav(tmp_path / "narration.wav", duration_sec=3.0)
    quality_out = await QualityAgent().execute(
        QualityInput(
            context=ctx,
            timeline=timeline,
            constraints={"quality_depth": "basic"},
        ),
        ctx,
    )
    assert quality_out.passed, quality_out.issues
    cmds = _record_render_cmds(monkeypatch)
    svc = RenderService(work_dir=str(tmp_path / "wd_render"))
    out_mp4 = tmp_path / "pure_pipeline.mp4"
    res = await svc.render(
        timeline,
        str(out_mp4),
        width=640,
        height=360,
        fps=10,
        audio_file_path=str(wav),
        force_render=True,
    )
    assert res.success is True, res.error
    target = Path(res.output_path or out_mp4)
    assert target.is_file() and target.stat().st_size > 10_000

    info = _probe_mp4(target)
    assert info["video"] is not None and info["has_audio"] is True
    assert info["width"] == 640 and info["height"] == 360
    assert info["color_space"] == "bt709"
    assert info["color_primaries"] in ("", "bt709")
    assert info["pix_fmt"] == "yuv420p"
    _assert_av_sync(info, max_drift_sec=0.1, expected_duration=3.0)
    assert 1 <= _count_lossy_reencodes(cmds) <= 2

    joined_cmds = " | ".join(" ".join(str(x) for x in c).lower() for c in cmds)
    assert "f5efe6" in joined_cmds, "StyleBible 底色 hex 必须传入 FFmpeg color 画布命令"
    assert ("ass=" in joined_cmds) or ("drawtext" in joined_cmds), "字幕烧录阶段缺失"

    # 成片像素：亮暖纸底 + 非空动画像素 + 字幕带深色描边像素 + 幕间变化
    mid_frame = _extract_frame(target, 1.4, tmp_path / "mid.png")
    corner = mid_frame.getpixel((5, 5))
    assert corner[0] > 215 and corner[1] > 205 and corner[2] > 195, corner
    pixels = list(mid_frame.getdata())
    changed = sum(
        1
        for r, g, b in pixels
        if abs(r - corner[0]) + abs(g - corner[1]) + abs(b - corner[2]) > 40
    )
    assert changed > max(500, len(pixels) // 100), f"动画像素过少: changed={changed}"

    y0 = int(360 * 0.82)
    band = [
        mid_frame.getpixel((x, y))
        for y in range(y0, 360)
        for x in range(640)
    ]
    dark_caption_pixels = sum(
        1
        for r, g, b in band
        if (0.2126 * r + 0.7152 * g + 0.0722 * b) < 150
    )
    assert dark_caption_pixels > 100, f"字幕带缺少可见文字像素: {dark_caption_pixels}"

    f_start = _extract_frame(target, 0.4, tmp_path / "early.png")
    f_late = _extract_frame(target, 2.4, tmp_path / "late.png")
    diff_pixels = sum(
        1 for a, b in zip(f_start.getdata(), f_late.getdata()) if a != b
    )
    assert diff_pixels > 500, f"成片应随幕演进变化，差异像素过少: {diff_pixels}"


# ── 4. 竖屏多幕 & 主题切换（1080x1920 三层合法布局）─────────────────────────


async def test_b34_vertical_pure_animation_layers_and_theme_palette(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "llm_api_key", "")
    ctx = _pure_context(
        pipeline_id="b34_vertical",
        topic="竖屏纯动画",
        extra={"orientation": "portrait"},
    )
    scenes = [
        {
            "scene_id": "s1",
            "title": "竖屏开场",
            "narration": "纵向构图三步拆解",
            "duration_sec": 0.8,
            "description": "【逻辑动画】bar_chart：核心指标",
        },
        {
            "scene_id": "s2",
            "title": "竖屏结论",
            "narration": "安全区不挡字幕",
            "duration_sec": 0.8,
            "description": "【逻辑动画】flow_chart：收束流程",
        },
    ]
    edit_agent = EditAgent()
    edit_agent._llm = _OfflineLLM()  # type: ignore[assignment]
    edit_out = await edit_agent.execute(
        EditInput(
            context=ctx,
            candidate_clips=[],
            script_skeleton={"scenes": scenes},
        ),
        ctx,
    )
    assert edit_out.decision == AgentDecision.PASS and edit_out.timeline is not None
    assert edit_out.timeline.width == 1080 and edit_out.timeline.height == 1920

    anim_agent = AnimationAgent()
    anim_agent._llm = _OfflineLLM()  # type: ignore[assignment]
    anim_out = await anim_agent.execute(
        AnimationInput(timeline=edit_out.timeline, context=ctx), ctx
    )
    assert anim_out.decision == AgentDecision.PASS and anim_out.timeline is not None
    timeline = anim_out.timeline
    assert timeline.width == 1080 and timeline.height == 1920
    layers = _assert_valid_three_layers(timeline)
    for track in layers.values():
        for clip in track.clips:
            mg_def = clip.metadata["mg_def"]
            assert mg_def["width"] == 1080 and mg_def["height"] == 1920
            for elem in mg_def["elements"]:
                if elem.get("type") == "bg":
                    continue
                if isinstance(elem.get("x"), (int, float)) and isinstance(
                    elem.get("width"), (int, float)
                ):
                    assert elem["x"] >= 0 and elem["x"] + elem["width"] <= 1080
                if isinstance(elem.get("y"), (int, float)) and isinstance(
                    elem.get("height"), (int, float)
                ):
                    assert elem["y"] >= 0 and elem["y"] + elem["height"] <= 1920
    assert timeline.metadata["style_bible"]["palette"]["background"] == "#f5efe6"

    # 主题切换：editorial_dark_gold 必须真实改变三层动画配色（不被暖纸硬编码劫持）
    gold_ctx = _pure_context(
        pipeline_id="b34_editorial",
        topic="黑金纯动画",
        extra={"creative_blueprint": {"visual_theme_id": "editorial_dark_gold"}},
    )
    gold_edit_agent = EditAgent()
    gold_edit_agent._llm = _OfflineLLM()  # type: ignore[assignment]
    gold_edit = await gold_edit_agent.execute(
        EditInput(
            context=gold_ctx,
            candidate_clips=[],
            script_skeleton={"scenes": scenes[:1]},
        ),
        gold_ctx,
    )
    assert gold_edit.decision == AgentDecision.PASS and gold_edit.timeline is not None
    gold_anim_agent = AnimationAgent()
    gold_anim_agent._llm = _OfflineLLM()  # type: ignore[assignment]
    gold_anim = await gold_anim_agent.execute(
        AnimationInput(timeline=gold_edit.timeline, context=gold_ctx), gold_ctx
    )
    assert gold_anim.decision == AgentDecision.PASS and gold_anim.timeline is not None
    gold_layers = _assert_valid_three_layers(gold_anim.timeline)
    gold_palette = gold_anim.timeline.metadata["style_bible"]["palette"]
    assert gold_palette["background"] == "#0f1115"
    assert gold_palette != timeline.metadata["style_bible"]["palette"]
    gold_bg_el = gold_layers["bg_anim"].clips[0].metadata["mg_def"]["elements"][0]
    assert gold_bg_el["type"] == "bg" and gold_bg_el["background"] == "#0f1115"
    gold_text_colors = {
        e.get("font_color")
        for e in gold_layers["main_anim"].clips[0].metadata["mg_def"]["elements"]
        if e.get("type") == "text"
    }
    assert gold_text_colors == {gold_palette["text"]}


# ── 5. 可选 image_generate 能力：空 URL 回退 / 不可用 / 合法 URL 消费 ─────────


async def test_b34_animation_agent_optional_image_generate_fallback_and_consume(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "llm_api_key", "")
    ctx = _pure_context(pipeline_id="b34_imggen", topic="生图降级")
    ctx.extra_params.pop("forbid_ai_image", None)

    async def _fresh_skeleton() -> Timeline:
        agent = EditAgent()
        agent._llm = _OfflineLLM()  # type: ignore[assignment]
        out = await agent.execute(
            EditInput(
                context=ctx,
                candidate_clips=[],
                script_skeleton={"scenes": _sample_scenes()[:1]},
            ),
            ctx,
        )
        assert out.decision == AgentDecision.PASS and out.timeline is not None
        return out.timeline

    calls = {"n": 0}

    class _EmptyUrlImageTool(BaseTool):
        name = "image_generate"
        capability = "image_generate"
        permission_tier = "costly"
        supported_agents = ("animation",)
        description = "offline stub: returns empty url"

        async def execute(self, **kw: Any) -> ToolExecResult:
            calls["n"] += 1
            return ToolExecResult(
                status=ToolStatus.SUCCESS, tool_name=self.name, output={"url": ""}
            )

    # 1) 能力可用但返回空 URL → 尝试调用一次，干净回退矢量/MG
    with _tool_registry_snapshot():
        ToolRegistry.register(_EmptyUrlImageTool())
        agent = AnimationAgent()
        agent._llm = _OfflineLLM()  # type: ignore[assignment]
        tl = await _fresh_skeleton()
        out = await agent.execute(AnimationInput(timeline=tl, context=ctx), ctx)
        assert out.decision == AgentDecision.PASS and out.timeline is not None
        assert calls["n"] == 1
        meta = out.timeline.metadata
        assert meta["pure_animation_image_generate"]["status"] == "empty_url"
        assert meta["pure_animation_image_generate"]["fallback"] == "vector_mg"
        _assert_valid_three_layers(out.timeline)

    # 2) 能力不可用 → 直接跳过，不抛异常
    agent2 = AnimationAgent()
    agent2._llm = _OfflineLLM()  # type: ignore[assignment]
    tl2 = await _fresh_skeleton()
    out2 = await agent2.execute(AnimationInput(timeline=tl2, context=ctx), ctx)
    assert out2.decision == AgentDecision.PASS and out2.timeline is not None
    assert out2.timeline.metadata["pure_animation_image_generate"]["status"] == "unavailable"
    _assert_valid_three_layers(out2.timeline)

    # 3) 能力返回合法 data URI → 被消费进 main_anim 的 image 元素且仍满足 validator
    buf = io.BytesIO()
    Image.new("RGB", (32, 24), (232, 106, 51)).save(buf, format="PNG")
    data_uri = "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode("ascii")
    valid_calls = {"n": 0}

    class _ValidUrlImageTool(BaseTool):
        name = "image_generate"
        capability = "image_generate"
        permission_tier = "costly"
        supported_agents = ("animation",)
        description = "offline stub: returns data uri"

        async def execute(self, **kw: Any) -> ToolExecResult:
            valid_calls["n"] += 1
            return ToolExecResult(
                status=ToolStatus.SUCCESS, tool_name=self.name, output={"url": data_uri}
            )

    with _tool_registry_snapshot():
        ToolRegistry.register(_ValidUrlImageTool())
        agent3 = AnimationAgent()
        agent3._llm = _OfflineLLM()  # type: ignore[assignment]
        tl3 = await _fresh_skeleton()
        out3 = await agent3.execute(AnimationInput(timeline=tl3, context=ctx), ctx)
        assert out3.decision == AgentDecision.PASS and out3.timeline is not None
        assert valid_calls["n"] == 1
        meta3 = out3.timeline.metadata
        assert meta3["pure_animation_image_generate"]["status"] == "consumed"
        assert meta3.get("generated_image_consumed") is True
        layers3 = _animation_layers(out3.timeline)
        main_mg = layers3["main_anim"].clips[0].metadata["mg_def"]
        ok, errs = validate_mg_json(main_mg, strict_endpoints=True)
        assert ok, errs
        image_elements = [e for e in main_mg["elements"] if e.get("type") == "image"]
        assert image_elements and image_elements[0].get("src") == data_uri


# ── 6. 空视觉时间线快速失败 ──────────────────────────────────────────────────


async def test_b34_empty_visual_timeline_fails_fast(tmp_path: Path) -> None:
    tl = Timeline(id="b34_empty", width=640, height=360, fps=25, duration_sec=2.0, tracks=[])
    svc = RenderService(work_dir=str(tmp_path / "wd_empty"))
    out = tmp_path / "empty.mp4"
    try:
        res = await svc.render(tl, str(out), width=640, height=360, fps=25)
    except (ValueError, RuntimeError):
        res = None
    if res is not None:
        assert res.success is False
        assert bool(res.error)
    assert not out.exists() or out.stat().st_size == 0


def test_b31_security_contrast_on_mid_luminance_and_custom_bg() -> None:
    from clipwright.animation.style_bible import StyleBible
    from clipwright.utils.color_contrast import wcag_contrast_ratio

    for bg, fg in (("#999999", "#eeeeee"), ("#777777", "#eeeeee"), ("#f5efe6", "#1e293b")):
        bible = StyleBible.from_blueprint({"palette": {"background": bg, "text": fg}})
        assert wcag_contrast_ratio(bible.text_color, bible.background_color) >= 4.5
        assert wcag_contrast_ratio(bible.palette["primary"], bible.background_color) >= 4.5


def test_b31_resolve_theme_switch_and_persona_single_colors() -> None:
    from clipwright.animation.style_bible import StyleBible, resolve_style_bible

    existing = StyleBible.from_blueprint({"visual_theme_id": "warm_paper_handdrawn"}).to_dict()
    switched = resolve_style_bible(
        creative_blueprint={"visual_theme_id": "editorial_dark_gold"},
        existing=existing,
    )
    assert switched.visual_theme_id == "editorial_dark_gold"
    assert switched.palette["background"] == "#0f1115"
    assert switched.palette["text"] == "#f4f1ea"
    assert switched.motion_tone == "crisp_editorial"

    editorial = StyleBible.from_blueprint({"visual_theme_id": "editorial_dark_gold"}).to_dict()
    persona = resolve_style_bible(
        existing=editorial,
        visual_config={
            "primary_color": "#ff0000",
            "accent_color": "#00ff00",
            "background_color": "#101010",
        },
    )
    assert persona.palette["primary"] == "#ff0000"
    assert persona.palette["accent"] == "#00ff00"
    assert persona.palette["background"] == "#101010"
    assert persona.background.gradient[0] == "#101010"


def test_b31_custom_background_refreshes_derived_gradient() -> None:
    from clipwright.animation.style_bible import StyleBible

    bible = StyleBible.from_blueprint({
        "visual_theme_id": "warm_paper_handdrawn",
        "palette": {"background": "#000000", "text": "#ffffff"},
    })
    assert bible.palette["background"] == "#000000"
    assert bible.background.color == "#000000"
    assert bible.background.gradient[0] == "#000000"
    assert "#f5efe6" not in bible.background.gradient


def test_b31_persona_background_override_keeps_surface_text_readable_and_consistent() -> None:
    from clipwright.animation.style_bible import StyleBible, resolve_style_bible
    from clipwright.utils.color_contrast import wcag_contrast_ratio

    warm = StyleBible.from_blueprint({"visual_theme_id": "warm_paper_handdrawn"}).to_dict()
    from_existing = resolve_style_bible(
        existing=warm,
        visual_config={"background_color": "#101010"},
    )
    fresh = StyleBible.from_blueprint({
        "visual_theme_id": "warm_paper_handdrawn",
        "visual_config": {"background_color": "#101010"},
    })
    for bible in (from_existing, fresh):
        assert bible.palette["background"] == "#101010"
        assert wcag_contrast_ratio(bible.palette["text"], bible.palette["surface"]) >= 4.5
        assert wcag_contrast_ratio(bible.palette["text"], bible.palette["background"]) >= 4.5
        assert bible.background.gradient[0] == "#101010"
    assert from_existing.palette == fresh.palette
    assert from_existing.background.gradient == fresh.background.gradient


async def test_pure_storyboard_changes_rendered_intent_and_invalidates_layers(monkeypatch):
    monkeypatch.setattr(settings, "llm_api_key", "")
    ctx = _pure_context(pipeline_id="storyboard_rerun", extra={"width": 640, "height": 360})
    scenes = _sample_scenes()
    scenes[0].update(camera_type="push_in", composition="center", transition_intent={"type": "cut"})
    scenes[1].update(camera_type="pan_right", composition="left", transition_intent={"type": "wipe_left"})
    edit = EditAgent()
    edit._llm = _OfflineLLM()
    edited = await edit.execute(EditInput(context=ctx, script_skeleton={"scenes": scenes}), ctx)
    assert edited.timeline is not None

    async def animate(timeline, blueprint=None):
        agent = AnimationAgent()
        agent._llm = _OfflineLLM()
        result = await agent.execute(
            AnimationInput(timeline=timeline, context=ctx, creative_blueprint=blueprint), ctx,
        )
        assert result.decision == AgentDecision.PASS
        return result.timeline

    def spec(timeline, layer, index):
        return _animation_layers(timeline)[layer].clips[index].metadata["mg_def"]

    first = await animate(edited.timeline)
    _assert_valid_three_layers(first)
    before_main = spec(first, "main_anim", 1)
    before_accent = spec(first, "accent_anim", 1)
    assert len(spec(first, "bg_anim", 1)["elements"]) >= 12
    assert any(any(k.get("translate_x", 0) for k in e.get("keyframes", []))
               for e in before_main["elements"] if e.get("type") == "shape")
    reused = await animate(first.model_copy(deep=True))
    assert reused.metadata["pure_animation_build"]["reused_layers"] is True
    assert reused.metadata["style_bible"] == first.metadata["style_bible"]

    changed = first.model_copy(deep=True)
    changed.metadata["pure_animation_scenes"][1].update(
        description="方案比较", visual_metaphor="左右对照卡片",
        camera_type="pull_out", composition="right", transition_intent={"type": "cut"},
    )
    rerun = await animate(changed)
    assert rerun.metadata["pure_animation_build"]["reused_layers"] is False
    assert spec(rerun, "main_anim", 1) != before_main
    assert spec(rerun, "accent_anim", 1) != before_accent
    assert spec(rerun, "main_anim", 0) == spec(first, "main_anim", 0)
    rethemed = await animate(rerun.model_copy(deep=True), {"visual_theme_id": "tech_slate_cyan"})
    assert rethemed.metadata["pure_animation_build"]["reused_layers"] is False
    assert spec(rethemed, "bg_anim", 1) != spec(rerun, "bg_anim", 1)
    assert _assert_valid_three_layers(rethemed)


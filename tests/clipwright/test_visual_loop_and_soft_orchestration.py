"""M2 第一阶段回归：B2.1 frame_context_sample / B2.2 visual loop / B2.6 QualityAgent。

覆盖：
- FrameContextSampleTool 真实视频抽帧（首/中/尾）、9 宫格亮度、主色、CAPTION 字幕带、dry_run、缺失报错
- composite_overlay_frames 真实分辨率 alpha 合成 与 0/25/50/75/100% 抽帧链路
- evaluate_visual_rules 确定性硬检：8 位 hex 对比度、重叠/重复文本、越界、空 keyframes、外链/缺失图片、静止帧差
- full_vlm 档位走 LLMService(role='vision')：失败/异常回落确定性，VLM pass 不可覆盖确定性失败
- AnimationAgentRuntime 真视觉闭环：capture→visual_judge→revise_mg（按 failure_id）→re-judge，最多 2 轮，
  通过清理 FailureLedger，持续缺陷不可 can_final
- QualityAgent 8 位 hex 高亮背景对比度、text_style→animation 重做、mg_html 缺失与 0 覆盖率
- 孤岛模块 two_stage.py / renderer.py / style_frames.py 已归档不存在
"""
from __future__ import annotations

import asyncio
import json
import subprocess
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from PIL import Image

from clipwright.animation import agent_tool_impl
from clipwright.animation.agentic import frames as frames_mod
from clipwright.animation.agentic.contracts import Failure, Observation
from clipwright.animation.agentic.ledger import FailureLedger
from clipwright.animation.agentic_loop import AgentAction
from clipwright.animation import agentic_runtime as rt_mod
from clipwright.animation.agentic_runtime import AnimationAgentRuntime
from clipwright.agents.quality_agent import QualityAgent
from clipwright.config import settings
from clipwright.schema.agent import AgentContext, QualityInput
from clipwright.schema.timeline import Clip, ClipKind, Timeline, Track
from clipwright.schema.tool import ToolStatus
from clipwright.tool import register_builtin_tools
from clipwright.tool.frame_context_tool import FrameContextSampleTool
from clipwright.utils.color_contrast import parse_color, wcag_contrast_ratio
from plugins.visual_judge.judge import VisualJudgeTool, evaluate_visual_rules

REPO_ROOT = Path(__file__).resolve().parents[2]


def _make_png(path: Path, size: tuple[int, int], color: tuple[int, int, int, int]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGBA", size, color).save(path)
    return path


def _make_bg_video(path: Path, *, duration: float = 3.0, size: tuple[int, int] = (320, 180)) -> Path:
    w, h = size
    cmd = [
        "ffmpeg", "-y", "-loglevel", "error",
        "-f", "lavfi", "-i", f"color=c=#182030:s={w}x{h}:r=25:d={duration}",
        "-c:v", "libx264", "-pix_fmt", "yuv420p", str(path),
    ]
    subprocess.run(cmd, capture_output=True, check=True)
    return path


def _good_text_mg(*, text: str = "清晰标题", width: int = 640, height: int = 360) -> dict[str, Any]:
    return {
        "animation_id": "good_visual_mg",
        "width": width,
        "height": height,
        "duration_sec": 3.0,
        "elements": [
            {
                "type": "text",
                "content": text,
                "x": 60,
                "y": 120,
                "width": width - 120,
                "height": 80,
                "font_size": 56,
                "font_color": "#0f172a",
                "keyframes": [
                    {"time": 0.0, "opacity": 1.0},
                    {"time": 3.0, "opacity": 1.0},
                ],
            }
        ],
    }


def _bad_escape_mg(tag: str = "bad") -> dict[str, Any]:
    return {
        "animation_id": f"loop_{tag}",
        "width": 640,
        "height": 360,
        "duration_sec": 3.0,
        "elements": [
            {
                "type": "text",
                "content": "第一行\\n第二行",
                "x": 60,
                "y": 120,
                "width": 520,
                "height": 80,
                "font_size": 56,
                "font_color": "#0f172a",
                "keyframes": [
                    {"time": 0.0, "opacity": 1.0},
                    {"time": 3.0, "opacity": 1.0},
                ],
            }
        ],
    }


# ── B2.1 FrameContextSampleTool ──────────────────────────────────────────────


@pytest.mark.asyncio
async def test_frame_context_sample_extracts_frames_luma_and_caption_bands(tmp_path: Path) -> None:
    vid = _make_bg_video(tmp_path / "ctx.mp4", duration=3.0, size=(320, 180))
    timeline = {
        "width": 320,
        "height": 180,
        "duration_sec": 3.0,
        "tracks": [
            {
                "id": "cap",
                "kind": "caption",
                "index": 1,
                "clips": [
                    {
                        "id": "c1",
                        "kind": "caption",
                        "start_sec": 0.5,
                        "duration_sec": 2.0,
                        "text": "第一行字幕",
                        "metadata": {"font_size": 30},
                    }
                ],
            }
        ],
    }
    tool = FrameContextSampleTool()
    assert tool.capability == "frame_context_sample"
    assert tool.permission_tier == "read"
    assert tool.dry_run_capable is True

    res = await tool.execute(
        video_path=str(vid), start_sec=0.5, end_sec=2.5,
        timeline=timeline, out_dir=str(tmp_path / "ctx_out"),
    )
    assert res.status == ToolStatus.SUCCESS
    out = res.output
    assert len(out["frames"]) == 3
    assert all(Path(p).is_file() for p in out["frames"])
    assert out["width"] == 320 and out["height"] == 180
    assert out["duration_sec"] == pytest.approx(3.0, abs=0.15)
    assert len(out["luma_grid"]) == 3 and all(len(row) == 3 for row in out["luma_grid"])
    assert out["dominant_colors"] and all(c.startswith("#") for c in out["dominant_colors"])
    assert out["caption_bands"] and out["caption_height"] > 0
    assert out["caption_windows"][0]["start_sec"] == pytest.approx(0.5)
    assert out["caption_windows"][0]["end_sec"] == pytest.approx(2.5)

    dry = await tool.execute(video_path=str(vid), dry_run=True)
    assert dry.status == ToolStatus.SUCCESS
    assert dry.output["dry_run"] is True
    assert dry.output["frames"] == []

    missing = await tool.execute(video_path=str(tmp_path / "no_such.mp4"))
    assert missing.status == ToolStatus.ERROR
    assert missing.error and "不存在" in missing.error

    register_builtin_tools()
    registered = __import__("clipwright.tool.registry", fromlist=["ToolRegistry"]).ToolRegistry.get(
        "frame_context_sample"
    )
    assert registered is not None and registered.permission_tier == "read"
    assert registered.dry_run_capable is True


# ── B2.2 frames composite + 5-point progress pipeline ────────────────────────


def test_composite_overlay_frames_real_alpha_resolution(tmp_path: Path) -> None:
    bg = _make_png(tmp_path / "bg.png", (640, 360), (10, 20, 30, 255))
    # 前景故意用 320x180 不同分辨率：合成结果必须按背景真实分辨率 640x360
    fg = _make_png(tmp_path / "fg.png", (320, 180), (255, 0, 0, 128))
    out = frames_mod.composite_overlay_frames([bg] * 5, [fg] * 5, out_dir=tmp_path / "comp")
    assert len(out) == 5
    with Image.open(out[0]) as im:
        assert im.size == (640, 360)
        r, g, b = im.convert("RGB").getpixel((320, 180))
    assert abs(r - 133) <= 4 and abs(g - 10) <= 4 and abs(b - 15) <= 4
    assert frames_mod.times_from_progress(4.0) == [0.0, 1.0, 2.0, 3.0, 4.0]


@pytest.mark.asyncio
async def test_capture_preview_frames_composites_at_5_progress_points(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    html = tmp_path / "p.html"
    html.write_text('<html data-width="640" data-height="360"><div data-duration="4.0"></div></html>')
    bg = _make_png(tmp_path / "bg_cap.png", (640, 360), (10, 20, 30, 255))
    fg_dir = tmp_path / "fg_cap"

    def fake_capture(html_path, times, out_dir=None, background="#111111", width=None, height=None):
        fg_dir.mkdir(parents=True, exist_ok=True)
        paths = []
        for i, _t in enumerate(times):
            p = _make_png(fg_dir / f"fg_{i}.png", (640, 360), (255, 0, 0, 128))
            paths.append(p)
        return paths

    monkeypatch.setattr(frames_mod, "capture_frames", fake_capture)
    res = await agent_tool_impl.capture_preview_frames(
        html_path=str(html),
        duration_sec=4.0,
        width=640,
        height=360,
        background_paths=[str(bg)] * 5,
        out_dir=str(tmp_path / "cap_out"),
    )
    assert res["success"] is True
    assert res["times"] == [0.0, 1.0, 2.0, 3.0, 4.0]
    assert res.get("composited") is True
    assert len(res["frames"]) == 5
    assert all(Path(p).is_file() for p in res["frames"])
    with Image.open(res["frames"][0]) as im:
        r, g, b = im.convert("RGB").getpixel((320, 180))
    assert abs(r - 133) <= 4 and abs(g - 10) <= 4


# ── B2.2 visual_judge deterministic checks & full_vlm fallback ───────────────


def test_visual_judge_deterministic_checks_and_real_background_contrast(tmp_path: Path) -> None:
    bright = _make_png(tmp_path / "bright.png", (640, 360), (248, 249, 250, 255))
    dark = _make_png(tmp_path / "dark.png", (640, 360), (15, 23, 42, 255))

    # 8 位 hex 白字 + 高亮真实背景 → WCAG 对比度不足
    bad = _good_text_mg()
    bad["elements"][0]["font_color"] = "#ffffffff"
    verdict = evaluate_visual_rules(mg_def=bad, frame_paths=[str(bright)], mode="fast_deterministic")
    assert verdict["passed"] is False
    contrast_issues = [i for i in verdict["issues"] if i["code"] == "low_contrast"]
    assert contrast_issues and contrast_issues[0]["failure_id"] and contrast_issues[0]["message"]
    assert contrast_issues[0]["contrast_ratio"] < 4.5

    # 白字 + 暗背景应通过（且 8 位 hex 解析正确）
    ok = _good_text_mg(text="清晰白字")
    ok["elements"][0]["font_color"] = "#f8fafcff"
    ok_verdict = evaluate_visual_rules(mg_def=ok, frame_paths=[str(dark)], mode="fast_deterministic")
    assert ok_verdict["passed"] is True
    assert wcag_contrast_ratio("#f8fafcff", "#0f172a") >= 4.5
    assert parse_color("#ffffffff") == (255, 255, 255, 1.0)

    # 空 keyframes + 重复文字/重叠 + 外链图片 + 字面 \n
    messy = {
        "animation_id": "messy",
        "width": 640,
        "height": 360,
        "duration_sec": 3.0,
        "elements": [
            {
                "type": "text", "content": "叠字\\n测试", "x": 20, "y": 20,
                "width": 300, "height": 60, "font_size": 48, "keyframes": [],
            },
            {
                "type": "text", "content": "叠字\\n测试", "x": 30, "y": 30,
                "width": 300, "height": 60, "font_size": 48,
                "keyframes": [{"time": 0.0, "opacity": 1.0}],
            },
            {
                "type": "image", "src": "https://evil.example/x.png", "x": 400, "y": 200,
                "width": 100, "height": 100,
                "keyframes": [{"time": 0.0, "opacity": 1.0}],
            },
            {
                "type": "text", "content": "出画文本", "x": 600, "y": 330,
                "width": 300, "height": 80, "font_size": 48,
                "keyframes": [{"time": 0.0, "opacity": 1.0}],
            },
        ],
    }
    messy_verdict = evaluate_visual_rules(mg_def=messy, mode="fast_deterministic")
    assert messy_verdict["passed"] is False
    codes = {i["code"] for i in messy_verdict["issues"]}
    assert {"escaped_newline_leak", "empty_keyframes", "duplicate_text", "text_overlap",
            "external_image_url_blocked", "horizontal_overflow"} <= codes
    assert all(i.get("failure_id") and i.get("code") and i.get("message") for i in messy_verdict["issues"])

    # 静止帧差：两帧完全相同 → static_frames
    f1 = _make_png(tmp_path / "s1.png", (640, 360), (248, 249, 250, 255))
    f2 = _make_png(tmp_path / "s2.png", (640, 360), (248, 249, 250, 255))
    static_verdict = evaluate_visual_rules(
        mg_def=_good_text_mg(), frame_paths=[str(f1), str(f2)], mode="fast_deterministic"
    )
    assert static_verdict["passed"] is False
    assert any(i["code"] == "static_frames" for i in static_verdict["issues"])


def test_visual_judge_full_vlm_role_vision_and_deterministic_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from clipwright.services.llm import LLMService

    bright = _make_png(tmp_path / "vlm_bright.png", (640, 360), (248, 249, 250, 255))
    dark = _make_png(tmp_path / "vlm_dark.png", (640, 360), (15, 23, 42, 255))
    calls: list[dict[str, Any]] = []
    build_calls: list[dict[str, Any]] = []
    response_box: dict[str, Any] = {}

    async def fake_generate(self_svc: Any, messages: list[dict[str, Any]], **kwargs: Any):
        calls.append({"messages": messages, "kwargs": kwargs})
        return response_box["resp"]

    def fake_build(**kwargs: Any):
        build_calls.append(dict(kwargs))
        return object()

    monkeypatch.setattr(LLMService, "generate", fake_generate)
    monkeypatch.setattr(LLMService, "build_client", staticmethod(fake_build))
    monkeypatch.setattr(settings, "vision_llm_model", "vision-test", raising=False)

    # 1) VLM 返回 pass 也不能覆盖确定性失败（#ffffffff 对高亮背景）
    bad = _good_text_mg()
    bad["elements"][0]["font_color"] = "#ffffffff"
    response_box["resp"] = SimpleNamespace(
        success=True,
        content=json.dumps({"verdict": "pass", "score": 4.8, "findings": []}),
    )
    verdict = evaluate_visual_rules(mg_def=bad, frame_paths=[str(bright)], mode="full_vlm")
    assert verdict["passed"] is False
    assert verdict["vlm"]["used"] is True
    assert build_calls and build_calls[0].get("role") == "vision"
    assert calls and any(
        isinstance(m.get("content"), list) and any(
            isinstance(part, dict) and part.get("type") == "image_url"
            for part in m["content"]
        )
        for m in calls[0]["messages"]
    )

    # 2) VLM 返回 blocking finding 时拦截（确定性原本通过）
    good = _good_text_mg()
    response_box["resp"] = SimpleNamespace(
        success=True,
        content=json.dumps({
            "verdict": "fail",
            "score": 3.2,
            "findings": [{"severity": "blocking", "category": "legibility", "observation": "文字压线"}],
        }),
    )
    vlm_reject = evaluate_visual_rules(mg_def=good, frame_paths=[str(bright)], mode="full_vlm")
    assert vlm_reject["passed"] is False
    assert any("文字压线" in i["message"] for i in vlm_reject["issues"])

    # 3) VLM 失败 → 回落确定性且不假通过：坏确定性结果仍 False，好确定性结果仍 True
    response_box["resp"] = SimpleNamespace(success=False, content="503 upstream down")
    fallback_bad = evaluate_visual_rules(mg_def=bad, frame_paths=[str(bright)], mode="full_vlm")
    assert fallback_bad["passed"] is False
    assert fallback_bad["issues"]
    assert fallback_bad["vlm"]["used"] is False
    assert fallback_bad["vlm"]["fallback"] == "deterministic"

    response_box["resp"] = SimpleNamespace(success=False, content="503 upstream down")
    fallback_good = evaluate_visual_rules(mg_def=good, frame_paths=[str(bright)], mode="full_vlm")
    assert fallback_good["passed"] is True

    # 4) fast_deterministic 档位不触发任何 LLM 调用
    calls.clear()
    fast = evaluate_visual_rules(mg_def=good, frame_paths=[str(bright)], mode="fast_deterministic")
    assert fast["passed"] is True and not calls


# ── B2.2 AnimationAgentRuntime true visual loop ──────────────────────────────


def test_runtime_visual_loop_repairs_and_clears_ledger(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert 1 <= AnimationAgentRuntime.MAX_REVISE_ROUNDS <= 2
    bright = _make_png(tmp_path / "rt_bright.png", (640, 360), (248, 249, 250, 255))
    bad_mg = _bad_escape_mg("init")
    good_mg = _good_text_mg(text="修复后标题")
    calls: list[str] = []
    revise_findings: list[list[dict[str, Any]]] = []

    async def fake_call(name: str, **kwargs: Any) -> dict[str, Any]:
        calls.append(name)
        if name == "generate_mg":
            return {"success": True, "mg_def": bad_mg}
        if name == "preview_html":
            return {"success": True, "path": str(tmp_path / "preview.html")}
        if name == "capture_preview_frames":
            return {"success": True, "frames": [str(bright)]}
        if name == "visual_judge":
            return await agent_tool_impl.visual_judge(**kwargs)
        if name == "revise_mg":
            revise_findings.append(list(kwargs.get("findings") or []))
            return {"success": True, "mg_def": good_mg, "html": "<html></html>"}
        raise AssertionError(f"unexpected tool {name}")

    monkeypatch.setattr(rt_mod, "call_animation_tool", fake_call)
    monkeypatch.setattr(settings, "vision_llm_model", "", raising=False)

    async def decide(_obs):
        return AgentAction("final", "")

    rt = AnimationAgentRuntime(max_rounds=15, max_calls=25)
    result = asyncio.run(rt.run(decide))
    assert result.status == "ok", result
    assert calls.count("visual_judge") == 2
    assert calls.count("revise_mg") == 1
    assert revise_findings and revise_findings[0]
    first_finding = revise_findings[0][0]
    assert first_finding.get("failure_id") and first_finding.get("observation")
    assert any(getattr(o, "tool", "") == "visual_judge" for o in result.observations)
    assert not any(
        isinstance(o, dict) and o.get("kind") in ("unverified_visual", "unresolved_failures")
        for o in result.observations
    )


def test_runtime_visual_loop_caps_at_2_rounds_and_never_fakes_final(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bright = _make_png(tmp_path / "rt_bright2.png", (640, 360), (248, 249, 250, 255))
    state = {"rev": 0}
    calls: list[str] = []

    async def fake_call(name: str, **kwargs: Any) -> dict[str, Any]:
        calls.append(name)
        if name == "generate_mg":
            return {"success": True, "mg_def": _bad_escape_mg("persistent0")}
        if name == "preview_html":
            return {"success": True, "path": str(tmp_path / "p.html")}
        if name == "capture_preview_frames":
            return {"success": True, "frames": [str(bright)]}
        if name == "visual_judge":
            return await agent_tool_impl.visual_judge(**kwargs)
        if name == "revise_mg":
            state["rev"] += 1
            # 每次修复产出新 sha 但缺陷仍在（持续缺陷）
            return {"success": True, "mg_def": _bad_escape_mg(f"persistent{state['rev']}")}
        raise AssertionError(f"unexpected tool {name}")

    monkeypatch.setattr(rt_mod, "call_animation_tool", fake_call)
    monkeypatch.setattr(settings, "vision_llm_model", "", raising=False)

    async def decide(_obs):
        return AgentAction("final", "")

    rt = AnimationAgentRuntime(max_rounds=20, max_calls=35)
    result = asyncio.run(rt.run(decide))
    assert AnimationAgentRuntime.MAX_REVISE_ROUNDS == 2
    assert calls.count("revise_mg") == 2
    assert calls.count("visual_judge") == 3
    assert result.status == "failed"
    assert result.error == "visual_unresolved"
    assert any(
        isinstance(o, dict) and o.get("kind") == "unresolved_failures"
        for o in result.observations
    )


def test_runtime_visual_pass_does_not_reset_inspect_blocking_revise_cap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """visual_judge 通过不得清零修订预算：inspect_frames 持续 blocking 最多修复 2 轮后 failed。"""
    import copy

    bright = _make_png(tmp_path / "rt_inspect_bright.png", (640, 360), (248, 249, 250, 255))
    calls: list[str] = []
    rev = {"n": 0}

    def _next_good() -> dict[str, Any]:
        mg = copy.deepcopy(_good_text_mg(text=f"标题{rev['n']}"))
        mg["animation_id"] = f"good_visual_mg_{rev['n']}"
        return mg

    async def fake_call(name: str, **kwargs: Any) -> dict[str, Any]:
        calls.append(name)
        if name == "generate_mg":
            return {"success": True, "mg_def": _good_text_mg(text="标题0")}
        if name == "preview_html":
            return {"success": True, "path": str(tmp_path / "inspect_preview.html")}
        if name == "capture_preview_frames":
            return {"success": True, "frames": [str(bright)]}
        if name == "visual_judge":
            return await agent_tool_impl.visual_judge(**kwargs)
        if name == "inspect_frames":
            return {
                "frames": kwargs.get("frames") or [str(bright)],
                "findings": [{
                    "severity": "blocking",
                    "category": "legibility",
                    "observation": "文字压线",
                }],
            }
        if name == "revise_mg":
            rev["n"] += 1
            return {"success": True, "mg_def": _next_good(), "html": "<html></html>"}
        raise AssertionError(f"unexpected tool {name}")

    monkeypatch.setattr(rt_mod, "call_animation_tool", fake_call)
    # vision 可用 → runtime 会强制 inspect_frames，且 visual_judge 确定性通过
    monkeypatch.setattr(settings, "vision_llm_model", "vision-model", raising=False)

    async def decide(_obs):
        return AgentAction("final", "")

    rt = AnimationAgentRuntime(max_rounds=30, max_calls=50, default_args={"require_vision_inspect": True})
    result = asyncio.run(rt.run(decide))
    assert calls.count("visual_judge") == 3
    assert calls.count("inspect_frames") == 3
    assert calls.count("revise_mg") == 2, calls
    assert result.status == "failed"
    assert result.error


def test_generate_mg_via_agentic_production_budget_two_revises_and_no_duplicate_visual_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """production 预算覆盖首轮失败→修复1仍失败→修复2成功；vision 不可用且 visual_judge 已通过时不重跑。"""
    from clipwright.agents.animation_agent import AnimationAgent

    bright = _make_png(tmp_path / "prod_bright.png", (640, 360), (248, 249, 250, 255))
    calls: list[str] = []
    rev = {"n": 0}
    revise_findings: list[list[dict[str, Any]]] = []

    async def fake_call(name: str, **kwargs: Any) -> dict[str, Any]:
        calls.append(name)
        if name == "generate_mg":
            return {"success": True, "mg_def": _bad_escape_mg("prod0")}
        if name == "preview_html":
            return {"success": True, "path": str(tmp_path / "prod_preview.html")}
        if name == "capture_preview_frames":
            return {"success": True, "frames": [str(bright)]}
        if name == "visual_judge":
            return await agent_tool_impl.visual_judge(**kwargs)
        if name == "revise_mg":
            rev["n"] += 1
            revise_findings.append(list(kwargs.get("findings") or []))
            if rev["n"] == 1:
                return {
                    "success": True,
                    "mg_def": _bad_escape_mg("prod1"),
                    "html": "<html></html>",
                    "repaired": True,
                }
            return {
                "success": True,
                "mg_def": _good_text_mg(text="修复后标题"),
                "html": "<html></html>",
                "repaired": True,
            }
        raise AssertionError(f"unexpected tool {name}")

    class _FinalLLM:
        async def generate(self, **kwargs: Any) -> SimpleNamespace:
            return SimpleNamespace(
                content="",
                tool_calls=[SimpleNamespace(name="final", arguments="{}")],
            )

    monkeypatch.setattr(rt_mod, "call_animation_tool", fake_call)
    monkeypatch.setattr(settings, "vision_llm_model", "", raising=False)

    orig_run = AnimationAgentRuntime.run
    run_calls = {"n": 0}

    async def _spy_run(self_rt: Any, *args: Any, **kwargs: Any):
        run_calls["n"] += 1
        return await orig_run(self_rt, *args, **kwargs)

    monkeypatch.setattr(AnimationAgentRuntime, "run", _spy_run)

    agent = AnimationAgent()
    agent._llm = _FinalLLM()
    out = asyncio.run(
        agent._generate_mg_via_agentic(
            description="核心结论",
            text_content="核心结论",
            persona_style={},
            scene_context={},
            category_context={},
            vision_prompt="",
            web_context="",
            duration_s=3.0,
        )
    )
    assert run_calls["n"] == 1, "visual_judge 已通过时必须复用证据，不得再起第二次 rt.run"
    assert calls.count("generate_mg") == 1
    assert calls.count("revise_mg") == 2
    assert calls.count("visual_judge") == 3
    assert calls.count("preview_html") == 3
    assert calls.count("capture_preview_frames") == 3
    assert "inspect_frames" not in calls
    assert all(
        any(f.get("failure_id") and f.get("observation") for f in fs) for fs in revise_findings
    )
    assert out.get("success") is True
    assert out["mg_def"]["elements"][0]["content"] == "修复后标题"
    assert out["mg_def"].get("agentic") is True
    assert out.get("visual_findings") == []


# ── B2.6 QualityAgent 守门 ───────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_quality_agent_8hex_contrast_and_redo_animation_rules() -> None:
    ctx = AgentContext(
        pipeline_id="qa_m2", persona_id="default", category_plugin_id="knowledge_longform"
    )
    tl = Timeline(
        id="qa_m2",
        width=1920,
        height=1080,
        fps=30,
        duration_sec=3.0,
        tracks=[
            Track(
                id="v0", name="v", kind=ClipKind.VIDEO, index=0,
                clips=[Clip(id="vc", kind=ClipKind.VIDEO, asset_id="v.mp4", track_id="v0",
                            start_sec=0.0, duration_sec=3.0)],
            ),
            Track(
                id="t0", name="t", kind=ClipKind.TEXT, index=1,
                clips=[Clip(id="tc", kind=ClipKind.TEXT, asset_id="", track_id="t0",
                            start_sec=0.0, duration_sec=3.0, text="白字",
                            metadata={"font_color": "#ffffffff", "bg_luminance": 0.92})],
            ),
        ],
    )
    out = await QualityAgent().execute(
        QualityInput(timeline=tl, context=ctx, constraints={"quality_depth": "basic"}), ctx
    )
    assert out.issues
    assert out.redo_agent == "animation"
    contrast_issues = [
        i for i in out.issues
        if i.category == "text_style" and ("对比度" in i.message or "contrast" in i.message.lower())
    ]
    assert contrast_issues and contrast_issues[0].severity == "error"
    # 0 动画覆盖率升级为 warning
    assert any(i.category == "animation" and "覆盖率为 0" in i.message for i in out.issues)


@pytest.mark.asyncio
async def test_quality_agent_flags_missing_mg_html_and_mg_def_defects() -> None:
    ctx = AgentContext(pipeline_id="qa_mg", persona_id="default", category_plugin_id="test")
    tl = Timeline(
        id="qa_mg", width=640, height=360, fps=30, duration_sec=3.0,
        tracks=[
            Track(
                id="v0", name="v", kind=ClipKind.VIDEO, index=0,
                clips=[Clip(id="vc", kind=ClipKind.VIDEO, asset_id="v.mp4", track_id="v0",
                            start_sec=0.0, duration_sec=3.0)],
            ),
            Track(
                id="a0", name="a", kind=ClipKind.ANIMATION, index=1,
                clips=[Clip(
                    id="anim_bad", kind=ClipKind.ANIMATION, asset_id="", track_id="a0",
                    start_sec=0.0, duration_sec=3.0,
                    metadata={
                        "renderer": "mg_hyperframes",
                        "mg_html": "",
                        "mg_def": {
                            "animation_id": "anim_bad",
                            "width": 640,
                            "height": 360,
                            "style": {"background": "#f8f9fa"},
                            "elements": [{
                                "type": "text", "content": "坏字\\n换行",
                                "x": 40, "y": 40, "width": 400, "height": 80,
                                "font_size": 48, "font_color": "#ffffffff",
                                "keyframes": [],
                            }],
                        },
                    },
                )],
            ),
        ],
    )
    out = await QualityAgent().execute(
        QualityInput(timeline=tl, context=ctx, constraints={"quality_depth": "basic"}), ctx
    )
    assert out.passed is False
    assert out.redo_agent == "animation"
    messages = "\n".join(i.message for i in out.issues)
    assert "缺少 mg_html" in messages
    assert "keyframes 为空" in messages
    assert "残留字面转义" in messages
    assert "对比度不足" in messages


def test_dead_island_modules_are_removed() -> None:
    for rel in ("two_stage.py", "renderer.py", "style_frames.py"):
        assert not (REPO_ROOT / "clipwright" / "animation" / rel).exists()


# ── M2-B5 软性编排 / F22 解耦 / B2.7 Golden 回归 ───────────────────────────────


def test_stage_orchestration_hint_contract_and_bundle_normalization() -> None:
    from pydantic import ValidationError

    from clipwright.schema.creative_bundle import CreativeBundle, StageOrchestrationHint

    hint = StageOrchestrationHint(
        recommended_order=[" structure ", "audio", "audio", "edit", "animation", "quality"],
        optional_stages=["material", "material"],
        stage_notes={" audio ": "  先音后画  "},
        rationale="  先音后画  ",
    )
    assert hint.normalized().model_dump() == {
        "recommended_order": ["structure", "audio", "edit", "animation", "quality"],
        "optional_stages": ["material"],
        "stage_notes": {"audio": "先音后画"},
        "rationale": "先音后画",
    }
    assert StageOrchestrationHint().is_empty() is True
    for kwargs in (
        {"recommended_order": ["edit", "unknown_stage"]},
        {"optional_stages": ["unknown_stage"]},
        {"stage_notes": {"unknown_stage": "x"}},
        {"stage_notes": {"edit": 123}},
        {"unexpected_field": "x"},
    ):
        with pytest.raises(ValidationError):
            StageOrchestrationHint(**kwargs)
    bundle = CreativeBundle(stage_orchestration=hint).normalized()
    assert bundle.stage_orchestration.recommended_order == [
        "structure", "audio", "edit", "animation", "quality",
    ]


def test_blueprint_resolver_merges_stage_orchestration_with_provenance() -> None:
    from clipwright.category.builtin_bundles import BUILTIN_TYPE_BUNDLES
    from clipwright.schema.creative_bundle import CreativeBundle, StageOrchestrationHint
    from clipwright.services.blueprint_resolver import BlueprintResolver

    base = BUILTIN_TYPE_BUNDLES["explainer_animation"].stage_orchestration
    resolver = BlueprintResolver()
    eff = resolver.resolve(
        type_id="explainer_animation",
        persona_bundle_override=CreativeBundle(
            stage_orchestration=StageOrchestrationHint(
                stage_notes={"animation": "Persona 覆盖备注"}
            )
        ),
    )
    assert eff.stage_orchestration.recommended_order == base.recommended_order
    assert eff.stage_orchestration.stage_notes["animation"] == "Persona 覆盖备注"
    assert eff.stage_orchestration.stage_notes["audio"] == base.stage_notes["audio"]
    assert eff.provenance.stage_orchestration == "merged"

    custom = CreativeBundle(
        stage_orchestration=StageOrchestrationHint(
            recommended_order=["structure", "audio", "edit", "quality"],
            optional_stages=["material"],
            rationale="自定义类型软建议",
        )
    )
    eff2 = resolver.resolve(
        type_id="explainer_animation",
        type_bundle_override=custom,
        user_overrides={"stage_orchestration": {"stage_notes": {"edit": "用户局部覆盖"}}},
    )
    assert eff2.stage_orchestration.recommended_order == [
        "structure", "audio", "edit", "quality",
    ]
    assert eff2.stage_orchestration.stage_notes["edit"] == "用户局部覆盖"
    assert eff2.stage_orchestration.rationale == "自定义类型软建议"
    assert eff2.provenance.stage_orchestration == "override"


def test_all_12_official_types_bundles_have_differentiated_soft_orchestration(
    tmp_path: Path,
) -> None:
    from clipwright.category.builtin_bundles import BUILTIN_TYPE_BUNDLES
    from clipwright.category.registry import CategoryRegistry
    from clipwright.plugins.loader import PluginLoader

    saved_plugins = dict(CategoryRegistry._plugins)
    saved_owner = dict(CategoryRegistry._owner_plugin)
    saved_builtin = set(CategoryRegistry._builtin_ids)
    bundles: dict[str, Any] = dict(BUILTIN_TYPE_BUNDLES)
    try:
        loader = PluginLoader(plugin_dir=REPO_ROOT / "plugins", data_dir=tmp_path / "PluginData")
        for pid in ("shortform_category", "gaming_category", "news_category", "tutorial_category"):
            plugin = CategoryRegistry.get(pid) or loader.load(pid)
            assert plugin is not None, pid
            assert hasattr(plugin, "get_creative_bundle"), pid
            bundles[pid] = plugin.get_creative_bundle()
    finally:
        CategoryRegistry._plugins.clear()
        CategoryRegistry._plugins.update(saved_plugins)
        CategoryRegistry._owner_plugin.clear()
        CategoryRegistry._owner_plugin.update(saved_owner)
        CategoryRegistry._builtin_ids.clear()
        CategoryRegistry._builtin_ids.update(saved_builtin)

    valid_stages = {"structure", "material", "edit", "animation", "audio", "quality"}
    orders: set[tuple[str, ...]] = set()
    for tid, bundle in bundles.items():
        hint = bundle.stage_orchestration
        assert hint.recommended_order, f"{tid} 缺非空 recommended_order"
        assert set(hint.recommended_order) <= valid_stages, tid
        assert hint.rationale.strip(), tid
        orders.add(tuple(hint.recommended_order))
    assert len(bundles) >= 12
    assert len(orders) >= 5, "12 类型不应共用同一固定顺序"
    explainer = bundles["explainer_animation"].stage_orchestration
    assert "material" in explainer.optional_stages
    assert explainer.recommended_order.index("audio") < explainer.recommended_order.index("edit")
    assert explainer.recommended_order.index("audio") < explainer.recommended_order.index("animation")
    talking = bundles["talking_head"].stage_orchestration
    assert talking.recommended_order.index("audio") < talking.recommended_order.index("animation")
    assert "material" in talking.optional_stages
    for edit_first in ("kichiku_fastcut", "lyric_mv"):
        order = bundles[edit_first].stage_orchestration.recommended_order
        assert order.index("edit") < order.index("audio"), edit_first


def test_soft_orchestration_decouples_hard_closure_inputs_and_track_merge() -> None:
    from clipwright.schema.agent import AudioInput, EditInput
    from clipwright.services import stage_closure, stage_inputs, stage_merge, task_blackboard

    assert stage_closure.validate_plan(
        ["structure", "audio", "edit", "animation", "quality"]
    ) == []
    assert stage_closure.validate_plan(
        ["structure", "material", "edit", "animation", "audio", "quality"]
    ) == []
    assert stage_closure.replan_plan("animation") == ["animation"]
    assert stage_closure.closure("edit") == []

    task = SimpleNamespace(
        id="t_visual_soft",
        request=SimpleNamespace(persona_id="p", category_plugin_id="c", topic="x", extra={}),
    )
    assert stage_inputs.preflight(
        "audio", task=task, board={"script_skeleton": {"scenes": []}}
    ) == []
    assert stage_inputs.preflight(
        "edit", task=task, board={"script_skeleton": {"scenes": []}}
    ) == []
    edit_missing = stage_inputs.preflight("edit", task=task, board={})
    assert edit_missing and edit_missing[0]["category"] == "input_insufficient"
    assert any("script_skeleton" in str(e) for e in edit_missing)
    quality_missing = stage_inputs.preflight("quality", task=task, board={})
    assert quality_missing and quality_missing[0]["category"] == "input_insufficient"
    assert any("timeline" in str(e) for e in quality_missing)

    edit_inp = stage_inputs.assemble("edit", task=task, board={"script_skeleton": {"scenes": []}})
    audio_inp = stage_inputs.assemble("audio", task=task, board={"script_skeleton": {"scenes": []}})
    assert isinstance(edit_inp, EditInput) and list(edit_inp.candidate_clips) == []
    assert isinstance(audio_inp, AudioInput) and audio_inp.timeline is None

    tid = "t_visual_soft_merge"
    task_blackboard.clear(tid)
    try:
        def _timeline(kind: str, clip_id: str) -> dict[str, Any]:
            return {
                "id": f"tl_{kind}", "width": 640, "height": 360, "fps": 25,
                "duration_sec": 2.0,
                "tracks": [{
                    "id": f"tr_{kind}", "name": kind, "kind": kind, "index": 0,
                    "clips": [{
                        "id": clip_id, "kind": kind, "asset_id": f"{kind}.bin",
                        "track_id": f"tr_{kind}", "start_sec": 0.0, "duration_sec": 2.0,
                    }],
                }],
            }

        written, errs = stage_merge.merge(
            "audio",
            {
                "timeline": _timeline("audio", "a1"),
                "captions": [{"text": "你好", "start_sec": 0.0, "duration_sec": 1.0}],
            },
            task_id=tid,
        )
        assert not errs and "final_timeline" in written
        written, errs = stage_merge.merge(
            "edit", {"timeline": _timeline("video", "v1")}, task_id=tid
        )
        assert not errs and "final_timeline" in written
        written, errs = stage_merge.merge(
            "animation", {"timeline": _timeline("animation", "an1")}, task_id=tid
        )
        assert not errs and "final_timeline" in written
        board = task_blackboard.get(tid)
        kinds = {t.get("kind") for t in (board.get("final_timeline") or {}).get("tracks", [])}
        assert {"audio", "video", "animation"} <= kinds
        assert board.get("captions")
        conflict_w, conflict_e = stage_merge.merge(
            "structure", {"script_skeleton": {"scenes": []}}, task_id=tid, expect_revision=999,
        )
        assert not conflict_w and any("board_conflict" in e for e in conflict_e)
    finally:
        task_blackboard.clear(tid)


def test_context_loader_and_kernel_inject_soft_orchestration_hint_non_binding() -> None:
    from clipwright.schema.task import Task, TaskRequest
    from clipwright.services import agent_kernel, context_loader

    hint = {
        "recommended_order": ["structure", "audio", "edit", "animation", "quality"],
        "optional_stages": ["material"],
        "stage_notes": {"audio": "先锁定配音时长与节拍"},
        "rationale": "先音后画",
    }
    task = Task(
        id="t_visual_soft_ctx",
        request=TaskRequest(
            topic="软编排上下文",
            category_plugin_id="explainer_animation",
            extra={
                "creative_blueprint": {
                    "type_id": "explainer_animation",
                    "type_name": "科普动画",
                    "stage_orchestration": hint,
                }
            },
        ),
    )
    txt = context_loader.load(task)["text"]
    assert "audio" in txt and "先锁定配音时长与节拍" in txt and "先音后画" in txt
    assert any(k in txt for k in ("软建议", "非强约束", "自主"))
    soft = agent_kernel._stage_orchestration_soft_hint(task)
    assert "audio" in soft and "先锁定配音时长与节拍" in soft
    assert any(k in soft for k in ("软建议", "非强约束", "自主"))


def test_audio_first_audio_agent_feeds_edit_agent_without_candidate_clips(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from clipwright.agents.audio_agent import AudioAgent
    from clipwright.agents.edit_agent import EditAgent
    from clipwright.schema.agent import AudioInput, EditInput

    monkeypatch.setattr(settings, "llm_api_key", "", raising=False)
    ctx = AgentContext(
        pipeline_id="t_visual_audio_first",
        persona_id="default",
        category_plugin_id="explainer_animation",
        topic="先音后画",
        extra_params={},
    )
    skeleton = {
        "scenes": [
            {"title": "开场", "description": "第一句旁白。", "duration_sec": 1.5},
            {"title": "要点", "description": "核心数据显著提升。", "duration_sec": 2.0},
        ]
    }
    audio_out = asyncio.run(
        AudioAgent().execute(AudioInput(context=ctx, script_skeleton=skeleton), ctx)
    )
    assert audio_out.audio_timeline is not None
    assert audio_out.captions and all(c.get("words") for c in audio_out.captions)
    assert audio_out.captions[0]["start_sec"] == pytest.approx(0.0)

    edit_ctx = AgentContext(
        pipeline_id="t_visual_audio_first_edit",
        persona_id="default",
        category_plugin_id="explainer_animation",
        topic="先音后画",
        extra_params={},
    )
    edit_inp = EditInput(
        context=edit_ctx,
        script_skeleton=skeleton,
        candidate_clips=[],
        audio_timeline=audio_out.audio_timeline,
        captions=audio_out.captions,
    )
    edit_out = asyncio.run(EditAgent().execute(edit_inp, edit_ctx))
    assert edit_out.timeline is not None
    track_kinds = {str(t.kind) for t in edit_out.timeline.tracks}
    assert {"video", "caption", "audio"} <= track_kinds
    caption_track = next(t for t in edit_out.timeline.tracks if str(t.kind) == "caption")
    assert caption_track.clips and caption_track.clips[0].metadata.get("words")
    assert (
        edit_out.timeline.metadata.get("audio_first") is True
        or edit_out.timeline.metadata.get("narration_anchored") is True
    )


def test_golden_12_suite_contract_offline() -> None:
    from clipwright.animation import mg_fastpath
    from clipwright.animation.mg.type_generation import motion_report
    from clipwright.animation.mg.validator import validate_mg_json
    from clipwright.animation.mg_renderer import MGRenderer
    from tests.clipwright.golden.test_animation_golden_suite import GOLDEN_CASES

    assert len(GOLDEN_CASES) >= 12
    fastpath_eligible = 0
    for case in GOLDEN_CASES:
        mg = case["mg_def"]
        ok, errs = validate_mg_json(mg, strict_endpoints=True)
        assert ok, (case["id"], errs)
        verdict = evaluate_visual_rules(mg_def=mg)
        assert verdict.get("passed") is True or verdict.get("verdict") == "pass", (
            case["id"], verdict,
        )
        html = MGRenderer.render(mg, base_dir=case.get("base_dir"))
        assert "<html" in html.lower()
        rep = motion_report(mg, float(mg["duration_sec"]))
        assert int(rep.get("moving_count", 0) or 0) >= 1, (case["id"], rep)
        eligible, _ = mg_fastpath.fastpath_eligible(mg)
        if eligible:
            fastpath_eligible += 1
    assert fastpath_eligible >= 4

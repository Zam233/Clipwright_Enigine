# -*- coding: utf-8 -*-
"""B0.5 MGGenerator 修复与回归测试。"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from clipwright.animation.mg import generator as gen_mod
from clipwright.animation.mg.generator import (
    MGGenerator,
    _RESIDUAL_PLACEHOLDER_RE,
    _mg_cache_clear,
    _mg_cache_key,
    _repair_truncated_json,
    _strip_think_blocks,
)


def _make_gen(llm) -> MGGenerator:
    g = object.__new__(MGGenerator)
    g._llm = llm
    g._storage = SimpleNamespace(save=lambda *a, **kw: "noop")
    g._config = {
        "llm": {"temperature": 0.4, "max_tokens": 2048, "timeout": 30},
        "generation": {"max_retries": 0, "check_gate": "off"},
        "critique": {"enabled": False},
        "prompt": {"system_template": ""},
    }
    g._last_failure = {}
    g._motion_gate_enabled = False
    g._active_plan = None
    return g


class _CaptureLLM:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls: list[dict] = []

    async def generate(self, **kwargs):
        self.calls.append(kwargs)
        item = self.responses.pop(0) if self.responses else SimpleNamespace(content="", success=True)
        if isinstance(item, dict):
            return SimpleNamespace(
                content=json.dumps(item, ensure_ascii=False),
                success=True,
                raw_response=None,
            )
        if isinstance(item, str):
            return SimpleNamespace(content=item, success=True, raw_response=None)
        return item


def _valid_mg(dur: float = 3.0, extra_field: str = "") -> dict:
    mg = {
        "animation_id": "mg_b05",
        "duration_sec": dur,
        "width": 1920,
        "height": 1080,
        "elements": [
            {
                "id": "t0",
                "type": "text",
                "content": extra_field or "主标题",
                "x": "center",
                "y": "center",
                "font_size": 56,
                "font_color": "#ffffff",
                "text_shadow": "0 4px 10px rgba(0,0,0,0.8)",
                "keyframes": [
                    {"time": 0.0, "opacity": 0, "translate_x": -100},
                    {"time": dur, "opacity": 1, "translate_x": 0},
                ],
            }
        ],
    }
    return mg


def setup_function(_func) -> None:
    _mg_cache_clear()


@pytest.mark.asyncio
async def test_long_description_above_2000_chars_not_truncated_and_type_guidance_separated() -> None:
    tail_marker = "TAIL_MARKER_8899"
    long_desc = ("A" * 2400) + tail_marker
    llm = _CaptureLLM([_valid_mg(3.5)])
    g = _make_gen(llm)

    res = await g.generate(
        description=long_desc,
        text_content="测试标题",
        duration_s=3.5,
        type_guidance="类型专有布局规范_XYZ",
    )
    assert res["success"] is True
    assert len(llm.calls) == 1
    msgs = llm.calls[0]["messages"]
    sys_msg = msgs[0]["content"]
    usr_msg = msgs[1]["content"]
    assert "类型专有布局规范_XYZ" in sys_msg
    assert "类型专有布局规范_XYZ" not in usr_msg
    assert tail_marker in usr_msg
    assert "3.50 秒" in usr_msg


def test_strip_think_and_repair_truncated_json() -> None:
    raw = '<think>thinking {"fake": 1}</think>\n{"animation_id": "x", "elements": [{"type": "text", "content": "hi"'
    cleaned = _strip_think_blocks(raw)
    assert cleaned.startswith('{"animation_id": "x"')
    repaired = _repair_truncated_json(cleaned)
    parsed = json.loads(repaired)
    assert parsed["animation_id"] == "x"
    assert parsed["elements"][0]["content"] == "hi"


@pytest.mark.asyncio
async def test_resp_success_false_records_failure_and_avoids_json_parse() -> None:
    bad_resp = SimpleNamespace(
        content="provider rate limit exceeded",
        success=False,
        raw_response=None,
    )
    llm = _CaptureLLM([bad_resp])
    g = _make_gen(llm)

    out = await g._call_llm("desc", "txt", {}, {}, {})
    assert out is None
    assert g._last_failure.get("kind") == "llm_call_fail"
    assert "rate limit" in g._last_failure.get("error", "")


def test_dedupe_prompt_constraints_removes_duplicate_rules() -> None:
    from clipwright.prompts.mg import MG_ORCHESTRATION_CONSTRAINTS, MG_STRICT_JSON_OUTPUT

    tpl = "自定义提示头" + MG_ORCHESTRATION_CONSTRAINTS + MG_STRICT_JSON_OUTPUT
    deduped = MGGenerator._dedupe_prompt_constraints(tpl)
    assert deduped == "自定义提示头"


def test_critique_parse_rejects_out_of_range_and_uses_32000_limit() -> None:
    g = _make_gen(_CaptureLLM([]))
    assert g._parse_critique('{"score": 105, "issues": ["too high"]}') is None
    assert g._parse_critique('{"score": -1, "issues": ["negative"]}') is None
    valid = g._parse_critique('{"score": 82, "issues": ["缺对比"], "suggestions": "加投影"}')
    assert valid == {"score": 82, "issues": ["缺对比"], "suggestions": ["加投影"]}


@pytest.mark.asyncio
async def test_critique_uses_32000_payload_limit_not_8000() -> None:
    big_content = "数据点" * 4000  # > 8000 chars, < 32000 chars
    big_mg = _valid_mg(3.0, extra_field=big_content + "END_SIG_32K")
    llm = _CaptureLLM(['{"score": 88, "issues": [], "suggestions": []}'])
    g = _make_gen(llm)
    g._config["critique"] = {"enabled": True}

    out = await g._critique_quality(big_mg, "测试需求", {}, {})
    assert out is not None and out["score"] == 88
    user_msg = llm.calls[0]["messages"][1]["content"]
    assert "END_SIG_32K" in user_msg


def test_mg_cache_key_covers_all_render_dimensions() -> None:
    base = _mg_cache_key("d", "t", {"primary_color": "#111"}, width=1920, height=1080, fps=30.0, duration_s=3.0, type_guidance="g1")
    assert base != _mg_cache_key("d", "t", {"primary_color": "#111"}, width=1080, height=1920, fps=30.0, duration_s=3.0, type_guidance="g1")
    assert base != _mg_cache_key("d", "t", {"primary_color": "#111"}, width=1920, height=1080, fps=60.0, duration_s=3.0, type_guidance="g1")
    assert base != _mg_cache_key("d", "t", {"primary_color": "#111"}, width=1920, height=1080, fps=30.0, duration_s=5.0, type_guidance="g1")
    assert base != _mg_cache_key("d", "t", {"primary_color": "#111"}, width=1920, height=1080, fps=30.0, duration_s=3.0, type_guidance="g2")
    assert base != _mg_cache_key("d", "t", {"primary_color": "#222"}, width=1920, height=1080, fps=30.0, duration_s=3.0, type_guidance="g1")


@pytest.mark.asyncio
async def test_concurrent_calls_isolate_contextvar_state() -> None:
    class _RoutingLLM:
        def __init__(self) -> None:
            self.calls_by_scene: dict[str, int] = {"场1": 0, "场2": 0}

        async def generate(self, **kwargs):
            usr = kwargs["messages"][-1]["content"]
            if "场1" in usr:
                self.calls_by_scene["场1"] += 1
                await asyncio.sleep(0.01)
                return SimpleNamespace(content=json.dumps(_valid_mg(2.0), ensure_ascii=False), success=True, raw_response=None)
            self.calls_by_scene["场2"] += 1
            await asyncio.sleep(0.01)
            return SimpleNamespace(content=json.dumps(_valid_mg(4.0), ensure_ascii=False), success=True, raw_response=None)

    llm = _RoutingLLM()
    g = _make_gen(llm)

    r1, r2 = await asyncio.gather(
        g.generate(description="场1", text_content="主标题", duration_s=2.0, motion_gate=True, persist=False),
        g.generate(description="场2", text_content="主标题", duration_s=4.0, motion_gate=False, persist=False),
    )
    assert r1["success"] and r2["success"]
    # 场1 (motion_gate=True) 会因单元素触发门禁修补（2 次调用），场2 (motion_gate=False) 不受串扰（仅 1 次调用）
    assert llm.calls_by_scene["场1"] == 2
    assert llm.calls_by_scene["场2"] == 1
    assert g._motion_gate_enabled is False


def test_residual_placeholder_regex_and_build_llm_params_color_keys() -> None:
    assert _RESIDUAL_PLACEHOLDER_RE.findall("hello {accent} and {custom_label}") == ["accent", "custom_label"]
    mg = {
        "params": {
            "accent": {"type": "color", "default": "#123456"},
            "headline": {"type": "string", "default": ""},
        },
        "elements": [{"type": "text", "content": "{headline}", "color": "{accent}"}],
    }
    params = MGGenerator._build_llm_params(mg, "第一段", persona_style={"primary_color": "#FF9900"})
    assert params["accent"] == "#FF9900"
    assert params["headline"] == "第一段"


def test_persona_font_overrides_system_ui_hf_symbols_default() -> None:
    mg = {
        "style": {"font_family": "system-ui, HF Symbols, sans-serif"},
        "elements": [{
            "type": "text",
            "content": "标题",
            "keyframes": [{"time": 0, "opacity": 0}, {"time": 3, "opacity": 1}],
        }],
    }
    out = MGGenerator._apply_persona_font(mg, {"font": "Noto Sans SC"})
    assert out["style"]["font_family"] == "Noto Sans SC"


@pytest.mark.asyncio
async def test_normalize_mg_layout_duration_increase_syncs_keyframe_endpoints(monkeypatch) -> None:
    import clipwright.animation.mg.layout as layout_mod

    def _bump_duration(mg_def):
        bumped = dict(mg_def)
        bumped["duration_sec"] = 5.0
        return bumped, ["extended duration_sec -> 5.0"]

    monkeypatch.setattr(layout_mod, "normalize_mg_layout", _bump_duration)
    g = _make_gen(_CaptureLLM([]))
    res = await g._build_success(
        _valid_mg(3.0),
        params={},
        method="llm",
        persist=False,
    )
    assert res["success"] is True
    assert res["mg_def"]["duration_sec"] == 5.0
    assert res["mg_def"]["elements"][0]["keyframes"][-1]["time"] == 5.0


@pytest.mark.asyncio
async def test_pytest_suppresses_disk_writes_to_generations_dir() -> None:
    gen_dir = Path(gen_mod.__file__).resolve().parent / "generations"
    before = len(list(gen_dir.iterdir())) if gen_dir.exists() else 0

    from clipwright.animation.mg.storage import MGStorage

    # 使用真实 MGStorage 验证在 pytest 下不向源码 generations 目录写入文件
    llm = _CaptureLLM([_valid_mg(3.0)])
    g = object.__new__(MGGenerator)
    g._llm = llm
    g._storage = MGStorage()
    g._config = {
        "llm": {"temperature": 0.4, "max_tokens": 2048, "timeout": 30},
        "generation": {"max_retries": 0, "check_gate": "off"},
        "critique": {"enabled": False},
        "prompt": {"system_template": ""},
    }
    g._last_failure = {}
    g._motion_gate_enabled = False
    g._active_plan = None

    res = await g.generate(description="不写盘测试", text_content="无盘", duration_s=3.0)
    assert res["success"] is True
    after = len(list(gen_dir.iterdir())) if gen_dir.exists() else 0
    assert after == before


@pytest.mark.asyncio
async def test_response_format_json_object_reaches_llm_generate(monkeypatch) -> None:
    import clipwright.providers.base as base_mod
    import clipwright.services.llm as llm_mod
    import clipwright.services.provider_sources as ps_mod

    monkeypatch.setattr(ps_mod, "resolve", lambda _role: {"provider": "openai", "model": "gpt-4o"})
    monkeypatch.setattr(llm_mod, "_resolve_llm_provider", lambda _p: SimpleNamespace())
    monkeypatch.setattr(base_mod, "llm_capabilities", lambda _impl, _model="": SimpleNamespace(json_mode=True))

    llm = _CaptureLLM([_valid_mg(3.0)])
    llm.provider = "openai"
    g = _make_gen(llm)
    res = await g.generate(description="json_mode 开启", text_content="标题", duration_s=3.0, persist=False)
    assert res["success"] is True
    assert len(llm.calls) == 1
    assert llm.calls[0].get("response_format") == {"type": "json_object"}

    monkeypatch.setattr(base_mod, "llm_capabilities", lambda _impl, _model="": SimpleNamespace(json_mode=False))
    llm_off = _CaptureLLM([_valid_mg(3.0)])
    llm_off.provider = "openai"
    g_off = _make_gen(llm_off)
    res_off = await g_off.generate(description="json_mode 关闭", text_content="标题", duration_s=3.0, persist=False)
    assert res_off["success"] is True
    assert "response_format" not in llm_off.calls[0]


@pytest.mark.asyncio
async def test_llm_repair_applies_persona_font_override() -> None:
    invalid_first = {"animation_id": "bad", "elements": []}
    repaired_second = _valid_mg(3.0)
    repaired_second["style"] = {
        "background": "transparent",
        "font_family": "system-ui, HF Symbols, sans-serif",
    }

    llm = _CaptureLLM([invalid_first, repaired_second])
    g = _make_gen(llm)
    g._config["generation"]["lint_gate"] = False
    res = await g.generate(
        description="llm_repair 字体覆盖测试",
        text_content="主标题",
        persona_style={"font": "Noto Sans SC", "primary_color": "#00E5FF"},
        duration_s=3.0,
        persist=False,
    )
    assert res["success"] is True
    assert res["method"] == "llm_repair"
    assert res["mg_def"]["style"]["font_family"] == "Noto Sans SC"


@pytest.mark.asyncio
async def test_cache_hit_preserves_params_parity() -> None:
    mg_with_placeholder = _valid_mg(3.0)
    mg_with_placeholder["params"] = {"headline": {"type": "string", "default": ""}}
    mg_with_placeholder["elements"][0]["content"] = "{headline}"

    llm = _CaptureLLM([mg_with_placeholder])
    g = _make_gen(llm)

    miss = await g.generate(description="缓存 params 一致性", text_content="核心指标", duration_s=3.0, persist=False)
    hit = await g.generate(description="缓存 params 一致性", text_content="核心指标", duration_s=3.0, persist=False)

    assert len(llm.calls) == 1
    assert miss["success"] is True and hit["success"] is True
    assert "params" in hit
    assert hit["params"] == miss["params"]
    assert hit["params"].get("headline") == "核心指标"


@pytest.mark.asyncio
async def test_critique_quality_retries_successfully_with_routed_context(monkeypatch) -> None:
    import clipwright.providers.base as base_mod
    import clipwright.services.llm as llm_mod
    import clipwright.services.provider_sources as ps_mod
    from clipwright.services.model_router import active_route

    observed_routes: list[tuple[str, str] | None] = []

    class _RoutedCritiqueLLM(_CaptureLLM):
        async def generate(self, **kwargs):
            cur = active_route()
            observed_routes.append((cur.provider, cur.model) if cur is not None else None)
            return await super().generate(**kwargs)

    monkeypatch.setattr(ps_mod, "resolve", lambda _role: {"provider": "openai", "model": "gpt-4o"})
    monkeypatch.setattr(llm_mod, "_resolve_llm_provider", lambda _p: SimpleNamespace())
    monkeypatch.setattr(base_mod, "llm_capabilities", lambda _impl, _model="": SimpleNamespace(json_mode=True))

    llm = _RoutedCritiqueLLM([
        "not valid json",
        {"score": 85, "issues": [], "suggestions": []},
    ])
    llm.provider = "openai"
    g = _make_gen(llm)
    g._config["critique"] = {"enabled": True, "temperature": 0.1}

    out = await g._critique_quality(_valid_mg(3.0), "测试需求", {}, {})
    assert out == {"score": 85, "issues": [], "suggestions": []}
    assert len(llm.calls) == 2
    assert observed_routes == [("openai", "gpt-4o"), ("openai", "gpt-4o")]
    assert active_route() is None

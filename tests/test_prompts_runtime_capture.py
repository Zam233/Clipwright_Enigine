"""R4-BE-1（#6）：全量 Agent 提示词运行时捕获快照测试、字符瘦身门禁与插件覆盖生效校验。"""

from __future__ import annotations

import ast
from pathlib import Path
from typing import Any

import pytest

from clipwright import prompts
from clipwright.agents.requirements_agent import _brief_system_prompt
from clipwright.plugins import prompt_overrides
from clipwright.prompts import agents as agent_prompts

#: 重构前 `clipwright/prompts/agents.py` 13 个大写符号总字符基线（实测 6490 字符）
LEGACY_AGENTS_PROMPT_BASELINE_CHARS = 6490


def test_prompts_package_is_pure_text_without_config_or_io() -> None:
    """不变量 #23：`clipwright/prompts/` 下严禁读 settings 配置或做文件/网络 I/O。"""
    prompts_dir = Path(__file__).resolve().parents[1] / "clipwright" / "prompts"
    forbidden_imports = {"os", "pathlib", "httpx", "requests", "urllib", "subprocess"}
    for py_file in prompts_dir.rglob("*.py"):
        tree = ast.parse(py_file.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    assert alias.name.split(".")[0] not in forbidden_imports, f"{py_file} 导入了禁止模块 {alias.name}"
            elif isinstance(node, ast.ImportFrom) and node.module:
                assert node.module.split(".")[0] not in forbidden_imports, f"{py_file} 导入了禁止模块 {node.module}"
                assert "clipwright.config" not in node.module, f"{py_file} 不得读取 config/settings"


def test_legacy_7_agent_prompts_shrunk_by_at_least_20_percent_and_preserve_exports() -> None:
    """重构后保留全部导出符号名，总字符数相比 6490 精简 ≥ 20% 且占位符零损坏。"""
    required_symbols = [
        "COMMON_TOOL_GUIDE",
        "CREATIVE_BRIEF_SYSTEM",
        "PLAN_TRANSLATE_SYSTEM",
        "STRUCTURE_SYSTEM_PROMPT_TPL",
        "STRUCTURE_TOOL_PROMPT",
        "STRUCTURE_MG_DYNAMIC_GUIDE",
        "EDIT_PROFILE_SYSTEM",
        "QUALITY_SEMANTIC_QA_SYSTEM",
        "PLAN_TRANSLATE_HEADER",
        "PROMPT_PLUGIN_EXT_HEADER",
        "PROMPT_WEB_CONTEXT_HEADER",
        "ANIM_MARKER_SYSTEM_HEADER",
        "EDIT_BATCH_GUIDE",
    ]
    total_chars = 0
    for sym in required_symbols:
        val = getattr(agent_prompts, sym)
        assert isinstance(val, str) and len(val) > 0
        assert getattr(prompts, sym) == val
        total_chars += len(val)

    reduction = 1.0 - (total_chars / LEGACY_AGENTS_PROMPT_BASELINE_CHARS)
    assert reduction >= 0.20, f"字符精简比例 {reduction:.1%} 低于 20% 门槛（当前 {total_chars}/{LEGACY_AGENTS_PROMPT_BASELINE_CHARS}）"


def test_runtime_capture_all_templates_have_zero_leftover_placeholders() -> None:
    """运行时展开所有带占位符的提示词与核心 Builder，验证必需段齐全且零残留占位符。"""
    # 1. CREATIVE_BRIEF_SYSTEM 运行时展开
    brief_prompt = _brief_system_prompt()
    assert "{{BRIEF_TEMPLATE}}" not in brief_prompt
    assert "brief_draft" in brief_prompt
    assert "animation_intents" in brief_prompt

    # 2. STRUCTURE_SYSTEM_PROMPT_TPL 格式化
    rendered_struct = prompts.STRUCTURE_SYSTEM_PROMPT_TPL.format(
        tone="硬核科普",
        academic_density="高",
        max_sentence_len=28,
        cut_profile="medium",
        persona_identity="资深科技博主",
        scene_rule="1. 划分 5-8 幕",
        max_duration=180,
        coverage_rule="覆盖全部核心论点",
    )
    assert "{tone}" not in rendered_struct
    assert "{max_duration}" not in rendered_struct
    assert "mg_dynamic" in rendered_struct
    assert "硬核科普" in rendered_struct

    # 3. PLAN_TRANSLATE_HEADER 格式化
    hdr = prompts.PLAN_TRANSLATE_HEADER.format(brief_json='{"title":"demo"}')
    assert "{brief_json}" not in hdr and "demo" in hdr

    # 4. 核心 Builder（build_budget_note / build_stage_b_prompt）
    budget_note = prompts.build_budget_note(remaining=3, max_turns=20, used=17)
    assert "3" in budget_note and "{" not in budget_note

    stage_b = prompts.build_stage_b_prompt(
        blueprint={"clip_id": "c1", "shot_type": "title_reveal", "duration_sec": 3.0},
        visual_direction={"color_palette": {"primary": "#4F6BED"}},
        repair_feedback=["元素重叠"],
    )
    assert "c1" in stage_b and "元素重叠" in stage_b


def test_plugin_prompt_override_takes_effect_and_surfaces_in_4_layer_metadata() -> None:
    """插件覆盖同名提示词符号实时生效，且 all_symbols() 精确反映 4 层覆盖链与 active_layer。"""
    sym = "CREATIVE_BRIEF_SYSTEM"
    original = prompt_overrides.resolve_constant(sym)
    problems = prompt_overrides.register_constant_override(
        "demo_prompt_pack", sym, "CUSTOM_PLUGIN_BRIEF_SYSTEM {{BRIEF_TEMPLATE}}",
    )
    assert problems == []
    try:
        assert prompt_overrides.resolve_constant(sym).startswith("CUSTOM_PLUGIN_BRIEF_SYSTEM")
        expanded = _brief_system_prompt()
        assert expanded.startswith("CUSTOM_PLUGIN_BRIEF_SYSTEM")
        assert "{{BRIEF_TEMPLATE}}" not in expanded

        meta = prompt_overrides.all_symbols()
        entry = next(c for c in meta["constants"] if c["name"] == sym)
        assert entry["active_layer"] == "plugin"
        assert entry["preview"].startswith("CUSTOM_PLUGIN_BRIEF_SYSTEM")
        layer_map = {ly["layer"]: ly for ly in entry["layers"]}
        assert set(layer_map.keys()) == {"builtin", "category", "persona", "skill", "plugin"}
        assert layer_map["plugin"]["active"] is True
        assert layer_map["plugin"]["source_id"] == "demo_prompt_pack"
        assert layer_map["builtin"]["active"] is False
    finally:
        prompt_overrides.clear_plugin("demo_prompt_pack")
        assert prompt_overrides.resolve_constant(sym) == original

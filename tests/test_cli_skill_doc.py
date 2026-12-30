"""M4-02：SKILL.md 规范性、与 CLI 命令面 100% 一致性及子进程纯 JSON stdout 验收测试。"""

from __future__ import annotations

import json
import re
import subprocess
import sys
from pathlib import Path

import yaml

from plugins.cli_bridge.commands import TOP_LEVEL_COMMANDS, build_parser

SKILL_PATH = Path(__file__).resolve().parents[1] / "plugins" / "cli_bridge" / "SKILL.md"
REF_PATH = Path(__file__).resolve().parents[1] / "plugins" / "cli_bridge" / "REFERENCE.md"


def test_cli_skill_doc_frontmatter_and_conciseness():
    assert SKILL_PATH.is_file()
    assert REF_PATH.is_file()
    text = SKILL_PATH.read_text(encoding="utf-8")
    lines = text.splitlines()
    assert len(lines) <= 120, f"SKILL.md should stay concise (got {len(lines)} lines)"

    m = re.match(r"^---\n(.*?)\n---\n", text, re.S)
    assert m is not None, "SKILL.md missing YAML frontmatter"
    fm = yaml.safe_load(m.group(1))
    assert fm["name"] == "clipwright-cli"
    desc = str(fm["description"] or "")
    assert 30 <= len(desc) <= 1024
    assert "Use when" in desc
    assert "REFERENCE.md" in text


def test_cli_skill_doc_matches_commands():
    """SKILL-02：SKILL.md 与 REFERENCE.md 中的全部命令与 cli_bridge 解析器严格一致。"""
    combined = (
        SKILL_PATH.read_text(encoding="utf-8")
        + "\n"
        + REF_PATH.read_text(encoding="utf-8")
    )
    parser = build_parser()
    # 1. 校验 TOP_LEVEL_COMMANDS 全部被文档收录
    for cmd in TOP_LEVEL_COMMANDS:
        assert cmd in combined, f"Top-level CLI command `{cmd}` missing from SKILL.md / REFERENCE.md"

    # 2. 校验文档中所有 `cw <cmd>` 示例引用的顶级命令全部真实存在
    referenced = set(re.findall(r"\bcw\s+([a-z][a-z0-9-]*)\b", combined))
    assert referenced, "Expected concrete `cw <cmd>` examples in SKILL.md"
    unknown = referenced - set(TOP_LEVEL_COMMANDS)
    assert not unknown, f"SKILL.md / REFERENCE.md references unknown CLI commands: {unknown}"

    # 3. 校验关键子命令均可被 parser 正常解析
    for sample in (
        ["doctor"],
        ["agent", "list"],
        ["agent", "run", "edit", "--task", "t1", "--brief", "cut"],
        ["agent", "blackboard", "--task", "t1"],
        ["task", "create", "--topic", "demo", "--plan-only"],
        ["tool", "run", "video_timeline_grid", "--params", "{}"],
        ["skill-doc", "path"],
        ["prompt", "--agent", "claude"],
    ):
        ns = parser.parse_args(sample)
        assert ns.domain == sample[0]


def test_cli_subprocess_stdout_is_pure_json():
    """验证真实子进程 `python -m clipwright.cli --json` 的 stdout 为 100% 纯净 JSON（无日志污染）。"""
    repo_root = Path(__file__).resolve().parents[1]
    proc = subprocess.run(
        [sys.executable, "-m", "clipwright.cli", "--json"],
        cwd=str(repo_root),
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert proc.returncode == 0, f"stderr={proc.stderr}"
    payload = json.loads(proc.stdout.strip())
    assert payload["ok"] is True
    assert set(TOP_LEVEL_COMMANDS) <= set(payload["data"]["commands"])

"""M4-BE 统一 ChatForge 双工坊（TypeForge + PersonaForge）六元蓝图与 SKILL.md 原子落盘测试。"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from clipwright.api import chat_forge as chat_forge_api
from clipwright.api import type_forge as type_forge_api
from clipwright.api import type_maker as type_maker_api
from clipwright.category.registry import CategoryRegistry
from clipwright.config import settings
from clipwright.persona.repository import PersonaRepository
from clipwright.services import creative_bundle_forge
from clipwright.services.chat_forge import ChatForge
from clipwright.services.creative_skill_store import CreativeSkillStore
from clipwright.services.type_forge import TypeForge


def test_type_forge_six_element_patch_and_atomic_forged_skill_commit(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    skill_store = CreativeSkillStore(user_dir=tmp_path / "user_skills")
    monkeypatch.setattr(creative_bundle_forge, "get_creative_skill_store", lambda: skill_store)
    monkeypatch.setattr(type_maker_api, "get_creative_skill_store", lambda: skill_store)
    monkeypatch.setattr(type_maker_api, "_USER_TYPES_DIR", tmp_path / "user_types")
    monkeypatch.setattr(type_maker_api, "_USER_COVERS_DIR", tmp_path / "user_types" / "covers")

    forge = TypeForge()
    forge.SESSIONS_DIR = tmp_path / "tf_sessions"
    forge._sessions.clear()
    monkeypatch.setattr(type_forge_api, "_forge", forge)

    app = FastAPI()
    app.include_router(type_forge_api.router)
    client = TestClient(app)

    # 1. Start session
    r_start = client.post("/api/type-forge/chat/start", json={})
    assert r_start.status_code == 200
    sid = r_start.json()["session_id"]

    # 2. Frontend right-pane PATCH /draft with six-element bundle + forged SKILL.md
    r_patch = client.patch(
        f"/api/type-forge/chat/sessions/{sid}/draft",
        json={
            "draft_patch": {
                "id": "vibe_quant_essay",
                "name": "Vibe 金融深度解析",
                "description": "墨黑骨白极简金融科普",
                "tags": ["知识", "金融"],
                "bundle": {
                    "capabilities": {"preferred": ["web_search"], "required": [], "disabled": []},
                    "skills": ["vibe_code_motion"],
                    "media_sources": ["local"],
                    "visual_theme_id": "vibe_obsidian_wire",
                    "animation_style": {"genre": "vibe_wire", "visual_metaphors": ["几何结构框"]},
                    "prompts": {"slots": {"genre": {"text": "高冷极简金融科普"}}},
                },
                "forged_skills": [
                    {
                        "id": "macro_chart_rhythm",
                        "name": "宏观图表推演法",
                        "summary": "用阶梯折线拆解利率周期",
                        "trigger_when": "讲解宏观金融周期时",
                        "scope": ["master", "animation"],
                        "playbook_md": "# 宏观图表推演\n先画基线再标拐点。",
                        "selected": True,
                    }
                ],
            }
        },
    )
    assert r_patch.status_code == 200
    patched_draft = r_patch.json()["draft"]
    assert patched_draft["bundle"]["visual_theme_id"] == "vibe_obsidian_wire"
    assert len(patched_draft["forged_skills"]) == 1

    # 3. Atomic commit saves BOTH forged SKILL.md and new six-element type
    try:
        r_commit = client.post(
            "/api/type-forge/chat/commit",
            json={"session_id": sid, "type_id": "vibe_quant_essay"},
        )
        assert r_commit.status_code == 200
        body = r_commit.json()
        assert body["id"] == "vibe_quant_essay"
        assert "macro_chart_rhythm" in body["forged_skill_ids"]
        assert skill_store.get_skill("macro_chart_rhythm") is not None
        plugin = CategoryRegistry.get("vibe_quant_essay")
        assert plugin is not None
        assert "macro_chart_rhythm" in plugin.get_creative_bundle().skills
    finally:
        CategoryRegistry.unregister("vibe_quant_essay")


def test_chat_forge_six_element_patch_commit_and_mv_prompt_compat(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    skill_store = CreativeSkillStore(user_dir=tmp_path / "user_skills")
    monkeypatch.setattr(creative_bundle_forge, "get_creative_skill_store", lambda: skill_store)
    monkeypatch.setattr(settings, "persona_dir", tmp_path / "personas")

    forge = ChatForge()
    forge.SESSIONS_DIR = tmp_path / "cf_sessions"
    forge.SESSIONS_DIR.mkdir(parents=True, exist_ok=True)
    forge._sessions.clear()
    monkeypatch.setattr(chat_forge_api, "_forge", forge)

    app = FastAPI()
    app.include_router(chat_forge_api.router)
    client = TestClient(app)

    # 1. Start persona chat session
    r_start = client.post("/api/persona/forge/chat/start", json={"persona_id": ""})
    assert r_start.status_code == 200
    sid = r_start.json()["session_id"]

    # 2. PATCH /draft with v2 bundle + forged skill + identity + exemplars
    r_patch = client.patch(
        f"/api/persona/forge/chat/sessions/{sid}/draft",
        json={
            "identity_patch": {
                "positioning": "犀利科技商业评论人",
                "voice_id": "cosy_zam_01",
                "knowledge_domains": ["AI", "半导体"],
            },
            "bundle_patch": {
                "visual_theme_id": "vibe_obsidian_wire",
                "skills": ["knowledge_abroll_pacing"],
                "capabilities": {"preferred": ["web_search"], "required": [], "disabled": []},
            },
            "forged_skills": [
                {
                    "id": "zam_opening_hook",
                    "name": "Zam 反常识三秒开场法",
                    "summary": "第一句直戳行业反直觉痛点",
                    "trigger_when": "每个视频前 5 秒",
                    "scope": ["master", "structure"],
                    "playbook_md": "# 反常识开场\n直接上结论。",
                    "selected": True,
                }
            ],
            "exemplars": [
                {
                    "id": "ex1",
                    "title": "经典开场",
                    "kind": "hook",
                    "content_text": "所有人都在看大模型参数，但真正的胜负手在电力。",
                }
            ],
        },
    )
    assert r_patch.status_code == 200

    # 3. Commit atomically creates forged skill + v2 PersonaManifest
    r_commit = client.post(
        "/api/persona/forge/chat/commit",
        json={"session_id": sid, "persona_id": "zam_forged_v2", "persona_name": "Zam 2.0"},
    )
    assert r_commit.status_code == 200
    manifest = r_commit.json()
    assert manifest["persona_id"] == "zam_forged_v2"
    assert manifest["voice_id"] == "cosy_zam_01"
    assert manifest["bundle"]["visual_theme_id"] == "vibe_obsidian_wire"
    assert "zam_opening_hook" in manifest["bundle"]["skills"]
    assert len(manifest["exemplars"]) == 1
    assert skill_store.get_skill("zam_opening_hook") is not None

    # 4. mv_prompt scope & /commit-prompt zero-regression check
    r_mv = client.post("/api/persona/forge/chat/start", json={"persona_id": "", "scope": "mv_prompt"})
    assert r_mv.status_code == 200
    assert r_mv.json()["scope"] == "mv_prompt"

"""M1-BE 六元组合底座全量单测：CreativeSkill / VisualStyleTheme / CreativeBundle / BlueprintResolver / 只读工具 / API。"""

from __future__ import annotations

from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from clipwright.api import creative_assets as creative_assets_api
from clipwright.services.capability_matrix import TIER_MAP
from clipwright.schema.category_spec import PromptBundle, PromptSlot
from clipwright.schema.creative_bundle import (
    AnimationStyleGuide,
    CapabilityPrefs,
    CreativeBundle,
    migrate_legacy_persona_to_bundle,
    migrate_legacy_type_to_bundle,
)
from clipwright.schema.creative_skill import (
    CreativeSkillCreateRequest,
    CreativeSkillUpdateRequest,
)
from clipwright.schema.visual_theme import (
    VisualThemeCreateRequest,
    validate_visual_theme_css,
)
from clipwright.services.blueprint_resolver import BlueprintResolver
from clipwright.services.creative_skill_store import CreativeSkillStore
from clipwright.services.visual_theme_store import VisualThemeStore
from clipwright.tool import ToolRegistry, register_builtin_tools
from clipwright.tool.creative_skill_tools import (
    ListCreativeSkillsTool,
    ReadCreativeSkillTool,
)


def test_tier_map_invariant_remains_empty() -> None:
    """不变量 #12 红线：TIER_MAP 必须始终为空。"""
    register_builtin_tools()
    assert TIER_MAP == {}
    list_tool = ToolRegistry.get("list_creative_skills")
    read_tool = ToolRegistry.get("read_creative_skill")
    assert list_tool is not None and list_tool.permission_tier == "read"
    assert read_tool is not None and read_tool.permission_tier == "read"
    assert list_tool.capability == "creative_skill_list"
    assert read_tool.capability == "creative_skill_read"


def test_builtin_creative_skills_loaded_and_crud(tmp_path: Path) -> None:
    store = CreativeSkillStore(user_dir=tmp_path / "user_skills")
    skills = store.list_skills()
    ids = {s.id for s in skills}
    expected = {
        "knowledge_abroll_pacing",
        "data_storytelling_mg",
        "talking_head_tight_cut",
        "vibe_code_motion",
        "handdrawn_explainer_flow",
        "cinematic_chapter_framing",
        "review_spec_comparison",
        "rhythm_beat_montage",
    }
    assert expected.issubset(ids)

    # 读取完整正文
    s = store.get_skill("knowledge_abroll_pacing")
    assert s is not None
    assert "认知负荷" in s.playbook_md
    assert s.source == "builtin"

    # 内置只读不可修改/删除
    with pytest.raises(PermissionError):
        store.update_skill("knowledge_abroll_pacing", CreativeSkillUpdateRequest(name="改名"))
    with pytest.raises(PermissionError):
        store.delete_skill("knowledge_abroll_pacing")

    # 创建、更新、删除自定义 Skill
    created = store.create_skill(
        CreativeSkillCreateRequest(
            id="my_hook_playbook",
            name="我的开场钩子法",
            summary="前 5 秒抛出反直觉问题",
            tags=["开场", "知识"],
            scope=["master", "structure"],
            trigger_when="制作任意知识短视频开头时",
            playbook_md="# 开场钩子\n1. 先抛冲突结论。",
            references={"example.md": "反例：大家好欢迎来到本期视频"},
        )
    )
    assert created.source == "user_forged"
    loaded = store.get_skill("my_hook_playbook")
    assert loaded is not None
    assert "反例" in loaded.references["example.md"]

    updated = store.update_skill("my_hook_playbook", CreativeSkillUpdateRequest(name="我的黄金开场法"))
    assert updated.name == "我的黄金开场法"

    store.delete_skill("my_hook_playbook")
    assert store.get_skill("my_hook_playbook") is None


def test_visual_theme_store_and_css_security(tmp_path: Path) -> None:
    store = VisualThemeStore(user_dir=tmp_path / "user_themes")
    themes = store.list_themes()
    theme_ids = {t.id for t in themes}
    assert {
        "editorial_dark_gold",
        "vibe_obsidian_wire",
        "warm_paper_handdrawn",
        "clean_studio_pop",
        "cinema_amber_noir",
        "tech_slate_cyan",
    }.issubset(theme_ids)

    # 静态安全校验拦截各种恶意 CSS
    for bad_css in [
        "@import url('https://evil.test/x.css');",
        ".cw-theme-root { background: url(https://evil.test/bg.png); }",
        ".cw-theme-root { width: expression(alert(1)); }",
        "<script>alert(1)</script>",
        ".cw-theme-root { background: javascript:alert(1); }",
    ]:
        errs = validate_visual_theme_css(bad_css, {"--cw-bg": "#000000"})
        assert errs, f"应拦截恶意 CSS: {bad_css}"

    # 非法 token 键名拦截
    assert validate_visual_theme_css("", {"--evil-key": "#fff"})

    # 合法用户主题可创建并持久化
    created = store.create_or_update_theme(
        VisualThemeCreateRequest(
            id="my_warm_editorial",
            name="自定义暖杂志",
            tokens={"--cw-bg": "#121212", "--cw-accent": "#FF8800"},
            css_scoped=".cw-theme-root { background: var(--cw-bg); }",
            preview_swatches=["#121212", "#FF8800"],
        )
    )
    assert created.source == "user"
    assert store.get_theme("my_warm_editorial") is not None


def test_blueprint_resolver_merge_and_provenance(tmp_path: Path) -> None:
    skill_store = CreativeSkillStore(user_dir=tmp_path / "user_skills")
    theme_store = VisualThemeStore(user_dir=tmp_path / "user_themes")
    resolver = BlueprintResolver(skill_store=skill_store, theme_store=theme_store)

    type_bundle = CreativeBundle(
        capabilities=CapabilityPrefs(
            preferred=["web_search", "generate_mg_batch"],
            required=["subtitle_align"],
            disabled=["glitch_fx"],
        ),
        skills=["knowledge_abroll_pacing", "data_storytelling_mg"],
        media_sources=["pexels", "local_lib"],
        visual_theme_id="editorial_dark_gold",
        animation_style=AnimationStyleGuide(
            genre="editorial_clean",
            visual_metaphors=["因果图", "时间轴"],
            motion_temperament="克制稳重",
            forbidden_effects=["故障闪烁"],
        ),
        prompts=PromptBundle(
            slots={
                "genre": PromptSlot(text="深度知识解析视频"),
                "edit": PromptSlot(text="论点稳态留白"),
            }
        ),
    )
    persona_bundle = CreativeBundle(
        capabilities=CapabilityPrefs(
            preferred=["web_images"],
            disabled=["generate_mg_batch"],  # Persona 显式禁用应压过 Type preferred
        ),
        skills=["vibe_code_motion"],
        media_sources=["my_private_broll"],
        visual_theme_id="vibe_obsidian_wire",
        animation_style=AnimationStyleGuide(
            genre="vibe_wire",
            visual_metaphors=["几何结构框"],
            forbidden_effects=["卡通贴纸"],
        ),
        prompts=PromptBundle(
            slots={
                "genre": PromptSlot(text="冷静犀利的商业拆解者"),
                "anti_patterns": PromptSlot(text="禁止说教腔"),
            }
        ),
    )

    bp = resolver.resolve(
        type_id="knowledge_longform",
        persona_id="zam",
        user_overrides={"media_sources": ["session_upload_pack"]},
        type_bundle_override=type_bundle,
        persona_bundle_override=persona_bundle,
    )

    # 1. disabled 优先级最高，generate_mg_batch 不应在 preferred 中
    assert "generate_mg_batch" in bp.capabilities.disabled
    assert "generate_mg_batch" not in bp.capabilities.preferred
    assert bp.capabilities.preferred == ["web_images", "web_search"]

    # 2. Persona Skill 在前，Type Skill 在后
    assert [s.id for s in bp.skills] == [
        "vibe_code_motion",
        "knowledge_abroll_pacing",
        "data_storytelling_mg",
    ]
    assert bp.provenance.skills["vibe_code_motion"] == "persona"
    assert bp.provenance.skills["knowledge_abroll_pacing"] == "type"

    # 3. Media sources: user override > persona > type
    assert bp.media_sources == ["session_upload_pack", "my_private_broll", "pexels", "local_lib"]
    assert bp.provenance.media_sources["session_upload_pack"] == "override"
    assert bp.provenance.media_sources["my_private_broll"] == "persona"
    assert bp.provenance.media_sources["pexels"] == "type"

    # 4. Visual theme: Persona 覆写 Type
    assert bp.visual_theme_id == "vibe_obsidian_wire"
    assert bp.visual_theme is not None
    assert bp.provenance.visual_theme == "persona"

    # 5. Animation style: genre 覆写，temperament 沿用 type，metaphors/forbidden 并集
    assert bp.animation_style.genre == "vibe_wire"
    assert bp.provenance.animation_style_genre == "persona"
    assert bp.animation_style.motion_temperament == "克制稳重"
    assert bp.provenance.animation_style_temperament == "type"
    assert set(bp.animation_style.visual_metaphors) == {"因果图", "时间轴", "几何结构框"}
    assert set(bp.animation_style.forbidden_effects) == {"故障闪烁", "卡通贴纸"}

    # 6. Prompts 分层拼接
    assert "[类型工艺] 深度知识解析视频" in bp.prompts.text_of("genre")
    assert "[人格风格] 冷静犀利的商业拆解者" in bp.prompts.text_of("genre")
    assert bp.provenance.prompts["genre"] == "merged"
    assert bp.provenance.prompts["anti_patterns"] == "persona"
    assert bp.provenance.prompts["edit"] == "type"


def test_legacy_migrations_are_lossless() -> None:
    # 旧类型 YAML 迁移
    t_bundle = migrate_legacy_type_to_bundle(
        {
            "prompts": {"genre": "旧知识模板"},
            "shot_params": {"base_shot_ms": 7500, "cut_on_beat": False},
            "animation_style": "editorial_clean",
            "declares": {"requires": ["web_search"]},
        }
    )
    assert "旧知识模板" in t_bundle.prompts.text_of("genre")
    assert "沉稳留白" in t_bundle.prompts.text_of("edit")
    assert t_bundle.animation_style.genre == "editorial_clean"
    assert "web_search" in t_bundle.capabilities.required

    # 旧 Persona parameter.yaml + vision_prompt 迁移
    p_bundle, meta = migrate_legacy_persona_to_bundle(
        {
            "identity": {"positioning": "科技商业拆解者", "knowledge_domains": ["AI", "芯片"]},
            "language": {
                "academic_density": 0.8,
                "forbidden_patterns": ["家人们"],
                "allowed_patterns": ["底层逻辑"],
            },
            "rhythm": {"cut_density_tier": "dense"},
            "visual": {"palette": "tech_cyan", "animation_style": "kinetic_bold"},
            "audio": {"voice_model": "cosy_zam_01"},
        },
        vision_prompt="黑底极简高对比",
    )
    assert meta["positioning"] == "科技商业拆解者"
    assert meta["voice_id"] == "cosy_zam_01"
    assert meta["knowledge_domains"] == ["AI", "芯片"]
    assert "禁止" in p_bundle.prompts.text_of("anti_patterns") or "禁用" in p_bundle.prompts.text_of("anti_patterns")
    assert "底层逻辑" in p_bundle.prompts.text_of("lexicon")
    assert "黑底极简高对比" in p_bundle.prompts.text_of("animation")
    assert p_bundle.visual_theme_id == "tech_slate_cyan"


@pytest.mark.asyncio
async def test_readonly_creative_skill_tools() -> None:
    list_tool = ListCreativeSkillsTool()
    res = await list_tool.execute(scope="animation")
    assert res.status == "success"
    assert res.output["total"] >= 3

    read_tool = ReadCreativeSkillTool()
    r_ok = await read_tool.execute(skill_id="vibe_code_motion")
    assert r_ok.output["found"] is True
    assert "Vibe" in r_ok.output["skill"]["name"]

    r_miss = await read_tool.execute(skill_id="nonexistent_skill_xyz")
    assert r_miss.output["found"] is False


def test_creative_assets_api_routes(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    skill_store = CreativeSkillStore(user_dir=tmp_path / "user_skills")
    theme_store = VisualThemeStore(user_dir=tmp_path / "user_themes")
    monkeypatch.setattr(creative_assets_api, "get_creative_skill_store", lambda: skill_store)
    monkeypatch.setattr(creative_assets_api, "get_visual_theme_store", lambda: theme_store)

    app = FastAPI()
    app.include_router(creative_assets_api.router)
    client = TestClient(app)

    # Skills list & detail
    r = client.get("/api/creative-skills")
    assert r.status_code == 200
    assert len(r.json()) >= 8

    r2 = client.get("/api/creative-skills/knowledge_abroll_pacing")
    assert r2.status_code == 200
    assert r2.json()["id"] == "knowledge_abroll_pacing"

    # Builtin update forbidden
    r_forbid = client.put("/api/creative-skills/knowledge_abroll_pacing", json={"name": "hack"})
    assert r_forbid.status_code == 403

    # Create custom skill
    r_create = client.post(
        "/api/creative-skills",
        json={"id": "api_custom_skill", "name": "API 测试技能", "playbook_md": "# 内容"},
    )
    assert r_create.status_code == 201
    assert r_create.json()["source"] == "user_forged"

    # Visual themes & security rejection
    r_themes = client.get("/api/visual-themes")
    assert r_themes.status_code == 200
    assert len(r_themes.json()) >= 6

    r_bad_css = client.post(
        "/api/visual-themes",
        json={
            "id": "bad_theme",
            "name": "恶意主题",
            "css_scoped": "@import url('https://evil.test/x.css');",
        },
    )
    assert r_bad_css.status_code == 422

    # Blueprint preview
    r_bp = client.get("/api/blueprint/preview", params={"type_id": "knowledge_longform"})
    assert r_bp.status_code == 200
    assert r_bp.json()["type_id"] == "knowledge_longform"

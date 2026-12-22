"""M3-BE Persona v2 六元叠加、存量旧目录无损加载与运行时蓝图注入全量测试。"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from clipwright.api import persona as persona_api
from clipwright.category import KnowledgeLongformPlugin
from clipwright.category.registry import CategoryRegistry
from clipwright.persona.loader import load_persona_manifest
from clipwright.persona.repository import PersonaRepository
from clipwright.schema.category_spec import PromptBundle, PromptSlot
from clipwright.schema.creative_bundle import (
    AnimationStyleGuide,
    CapabilityPrefs,
    CreativeBundle,
)
from clipwright.schema.persona import PersonaExemplar, PersonaManifest
from clipwright.services import context_loader, visual_context
from clipwright.services.blueprint_resolver import BlueprintResolver


def test_persona_v2_crud_summaries_and_vision_prompt_sync(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    repo = PersonaRepository(tmp_path / "personas")
    monkeypatch.setattr(persona_api, "_repo", repo)

    app = FastAPI()
    app.include_router(persona_api.router)
    client = TestClient(app)

    payload = {
        "persona_id": "vibe_critic",
        "persona_name": "冷峻商业拆解官",
        "bio": "用极简几何与犀利案例拆解科技商业",
        "positioning": "硬核科技商业评论人",
        "audience": "关注 AI 与商业战略的从业者",
        "knowledge_domains": ["AI", "芯片", "商业史"],
        "voice_id": "cosy_deep_male_01",
        "bundle": {
            "capabilities": {"preferred": ["web_search"], "required": [], "disabled": []},
            "skills": ["vibe_code_motion"],
            "media_sources": ["local"],
            "visual_theme_id": "vibe_obsidian_wire",
            "animation_style": {
                "genre": "vibe_wire",
                "visual_metaphors": ["几何结构框"],
                "motion_temperament": "锐利克制",
                "forbidden_effects": ["卡通贴纸"],
            },
            "prompts": {
                "slots": {
                    "genre": {"text": "观点锋利，先抛反直觉结论再逐层证伪"},
                    "anti_patterns": {"text": "禁止油腻鸡汤与空洞赞美"},
                }
            },
        },
        "exemplars": [
            {
                "id": "ex1",
                "title": "经典开场",
                "kind": "hook",
                "content_text": "所有人都在吹算力，但真正卡脖子的其实是电力。",
                "takeaway": "第一句制造反差",
            }
        ],
    }

    r_create = client.post("/api/persona/create", json=payload)
    assert r_create.status_code == 200
    created = r_create.json()
    assert created["schema_version"] == 2
    assert created["voice_id"] == "cosy_deep_male_01"
    assert created["bundle"]["visual_theme_id"] == "vibe_obsidian_wire"
    assert created["exemplars"][0]["kind"] == "hook"

    # Summaries 端点返回轻量六元摘要 + 主题色块
    r_sum = client.get("/api/persona/summaries")
    assert r_sum.status_code == 200
    summaries = r_sum.json()
    assert len(summaries) == 1
    assert summaries[0]["persona_id"] == "vibe_critic"
    assert summaries[0]["visual_theme_id"] == "vibe_obsidian_wire"
    assert len(summaries[0]["preview_swatches"]) >= 3
    assert summaries[0]["skill_ids"] == ["vibe_code_motion"]

    # PUT /vision-prompt 同步写入 bundle.prompts.animation 与 vision_prompt.md
    r_vp = client.put(
        "/api/persona/vibe_critic/vision-prompt",
        json={"vision_prompt": "严格使用墨黑背景与 1.5px 骨白细线"},
    )
    assert r_vp.status_code == 200
    r_vp_get = client.get("/api/persona/vibe_critic/vision-prompt")
    assert r_vp_get.status_code == 200
    assert "骨白细线" in r_vp_get.json()["vision_prompt"]

    loaded = repo.load_manifest("vibe_critic")
    assert "骨白细线" in loaded.effective_bundle().prompts.text_of("animation")


def test_real_legacy_disk_personas_load_without_data_loss() -> None:
    """验证现网仓库 personas/ 下真实旧目录（persona.yaml + parameter.yaml）全部无损加载为 v2。"""
    legacy_root = Path(__file__).resolve().parents[2] / "personas"
    if not legacy_root.is_dir():
        pytest.skip("no legacy personas dir")
    loaded_count = 0
    for d in sorted(legacy_root.iterdir()):
        if d.is_dir() and (d / "persona.yaml").is_file():
            manifest = load_persona_manifest(d)
            assert manifest.persona_id
            assert manifest.bundle is not None
            loaded_count += 1
    assert loaded_count >= 1


def test_context_loader_and_visual_context_consume_effective_blueprint(tmp_path: Path) -> None:
    if CategoryRegistry.get("knowledge_longform") is None:
        CategoryRegistry.register(KnowledgeLongformPlugin(), builtin=True)

    repo = PersonaRepository(tmp_path / "personas")
    repo.save_manifest(
        PersonaManifest(
            persona_id="zam_v2",
            persona_name="Zam 商业解析",
            positioning="犀利商业拆解",
            voice_id="voice_zam_99",
            bundle=CreativeBundle(
                capabilities=CapabilityPrefs(preferred=["web_images"]),
                skills=["vibe_code_motion"],
                media_sources=["private_vault"],
                visual_theme_id="vibe_obsidian_wire",
                animation_style=AnimationStyleGuide(
                    genre="vibe_wire",
                    motion_temperament="锐利干净",
                ),
                prompts=PromptBundle(
                    slots={
                        "genre": PromptSlot(text="绝不讲废话"),
                        "animation": PromptSlot(text="深炭黑底配骨白细线"),
                    }
                ),
            ),
            exemplars=[
                PersonaExemplar(
                    id="h1",
                    title="反常识开场",
                    kind="hook",
                    content_text="今天拆一个反常识真相。",
                )
            ],
        )
    )

    bp = BlueprintResolver(persona_repo=repo).resolve(
        type_id="knowledge_longform",
        persona_id="zam_v2",
    )
    bp_dict = bp.model_dump(mode="json")

    # 1. context_loader 生成渐进式披露摘要（含 read_creative_skill 指示，不塞全文）
    fake_task = SimpleNamespace(
        request=SimpleNamespace(
            category_plugin_id="knowledge_longform",
            persona_id="zam_v2",
            extra={"creative_blueprint": bp_dict},
        )
    )
    digest, skill_count = context_loader._creative_blueprint_digest(fake_task)
    assert skill_count >= 2
    assert "vibe_code_motion" in digest
    assert "read_creative_skill" in digest
    assert "vibe_obsidian_wire" in digest
    assert "绝不讲废话" in digest
    # 渐进式披露防线：不应把整篇 SKILL.md 章节正文硬塞进摘要
    assert "stroke-dashoffset" not in digest

    # 2. visual_context 优先消费 creative_blueprint.visual_theme & animation_style & prompts.animation
    vc = visual_context.load("zam_v2", extra={"creative_blueprint": bp_dict})
    assert vc.visual_config["visual_theme_id"] == "vibe_obsidian_wire"
    assert vc.visual_config["animation_style"] == "vibe_wire"
    assert "骨白细线" in vc.vision_prompt

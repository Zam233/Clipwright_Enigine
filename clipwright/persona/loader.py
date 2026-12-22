"""Persona YAML 加载器。"""

from __future__ import annotations

from pathlib import Path
from typing import Optional

import yaml

from clipwright.schema.persona import (
    EmbeddingLayer,
    ExemplarLayer,
    KnowledgeDoc,
    ModelLayer,
    ParameterLayer,
    PersonaManifest,
)


class PersonaLoadError(Exception):
    """Persona 加载失败异常。"""


def load_persona_manifest(persona_dir: Path) -> PersonaManifest:
    """从目录加载 Persona manifesto（persona.yaml）。"""
    manifest_path = persona_dir / "persona.yaml"
    if not manifest_path.exists():
        raise PersonaLoadError(f"Persona manifest not found: {manifest_path}")

    with open(manifest_path, encoding="utf-8") as f:
        data = yaml.safe_load(f)

    manifest = PersonaManifest(**data)

    # 尝试加载各层
    param_path = persona_dir / "parameter.yaml"
    if param_path.exists():
        with open(param_path, encoding="utf-8") as f:
            param_data = yaml.safe_load(f)
        if param_data:
            manifest.parameter = ParameterLayer(**param_data)

    exemplar_dir = persona_dir / "exemplar"
    exemplar_index = exemplar_dir / "index.yaml"
    if exemplar_index.exists():
        with open(exemplar_index, encoding="utf-8") as f:
            exemplar_data = yaml.safe_load(f)
        if exemplar_data:
            manifest.exemplar = ExemplarLayer(**exemplar_data)

    embeddings_dir = persona_dir / "embeddings"
    stats_path = embeddings_dir / "stats.yaml"
    if stats_path.exists():
        with open(stats_path, encoding="utf-8") as f:
            embed_data = yaml.safe_load(f)
        if embed_data:
            manifest.embedding = EmbeddingLayer(**embed_data)

    # 加载 Prompt
    prompt_path = persona_dir / "prompt.md"
    if prompt_path.exists():
        manifest.prompt = prompt_path.read_text(encoding="utf-8")

    # 加载视觉需求 Prompt
    vision_prompt_path = persona_dir / "vision_prompt.md"
    if vision_prompt_path.exists():
        manifest.vision_prompt = vision_prompt_path.read_text(encoding="utf-8")

    # 加载 RAG 知识库
    kdir = persona_dir / "knowledge"
    index_path = kdir / "index.yaml"
    if index_path.exists():
        with open(index_path, encoding="utf-8") as f:
            index_data = yaml.safe_load(f) or []
        docs = []
        for entry in index_data:
            fpath = kdir / entry["file"]
            content = fpath.read_text(encoding="utf-8") if fpath.exists() else ""
            docs.append(KnowledgeDoc(
                id=entry.get("id", ""),
                title=entry.get("title", ""),
                content=content,
                source=entry.get("source", ""),
                created_at=entry.get("created_at", ""),
            ))
        if docs:
            manifest.knowledge = docs

    # ── v2 无损内存兼容迁移（绝不破坏磁盘上的旧 parameter.yaml）──
    if manifest.bundle is None:
        from clipwright.schema.creative_bundle import migrate_legacy_persona_to_bundle

        param_dict = (
            manifest.parameter.model_dump(mode="json")
            if manifest.parameter is not None
            else {}
        )
        migrated_bundle, meta = migrate_legacy_persona_to_bundle(
            param_dict,
            legacy_prompt={"genre": manifest.prompt} if manifest.prompt else None,
            vision_prompt=manifest.vision_prompt or "",
        )
        manifest.bundle = migrated_bundle
        if not manifest.positioning and meta.get("positioning"):
            manifest.positioning = str(meta["positioning"])
        if not manifest.voice_id and meta.get("voice_id"):
            manifest.voice_id = str(meta["voice_id"])
        if not manifest.knowledge_domains and meta.get("knowledge_domains"):
            manifest.knowledge_domains = list(meta["knowledge_domains"])
        if param_dict and manifest.legacy_migrated_from is None:
            manifest.legacy_migrated_from = {"source": "parameter.yaml", "migrated": True}
    elif manifest.vision_prompt and not manifest.bundle.prompts.text_of("animation"):
        from clipwright.schema.category_spec import PromptBundle, PromptSlot

        slots = dict(manifest.bundle.prompts.slots)
        slots["animation"] = PromptSlot(text=manifest.vision_prompt.strip())
        manifest.bundle = manifest.bundle.model_copy(
            update={"prompts": PromptBundle(slots=slots).normalized()}
        )

    return manifest


def load_persona_by_id(
    persona_id: str,
    persona_root: Optional[Path] = None,
) -> PersonaManifest:
    """按 ID 加载 Persona。

    Args:
        persona_id: Persona 唯一 ID（对应 personas/{persona_id}/ 目录）
        persona_root: Persona 根目录，默认使用全局配置路径
    """
    if persona_root is None:
        from clipwright.config import settings
        persona_root = settings.persona_dir

    persona_dir = persona_root / persona_id
    return load_persona_manifest(persona_dir)


def load_persona_or_default(
    persona_id: str,
    persona_root: Optional[Path] = None,
) -> PersonaManifest:
    """按 ID 加载 Persona；不存在时回退到默认 Persona（而非抛异常使管线失败）。"""
    try:
        return load_persona_by_id(persona_id, persona_root)
    except PersonaLoadError:
        from clipwright.config import logger
        logger.warning("Persona %s 不存在，回退到默认 Persona 配置", persona_id)
        pid = persona_id or "default"
        return PersonaManifest(
            persona_id=pid,
            persona_name="默认",
            parameter=ParameterLayer(persona_id=pid),
        )


def resolve_inheritance(
    manifest: PersonaManifest,
    _visited: Optional[set[str]] = None,
) -> PersonaManifest:
    """解析 Persona 的继承链，合并所有覆盖和组合（Phase 4.3：支持多层 + 循环防御）。

    规则：先递归解析父链（祖父 → 父 → 本），子级缺失的字段取最近祖先的值；
    inherits 只可能是同一 owner 的名称，读操作不涉及跨用户。
    """
    if not manifest.inherits:
        return manifest

    from clipwright.config import settings

    _visited = _visited or set()
    if manifest.persona_id in _visited:
        raise PersonaLoadError(
            f"Persona 继承链存在循环: {' -> '.join(list(_visited) + [manifest.persona_id])}"
        )
    _visited.add(manifest.persona_id)

    parent = load_persona_by_id(manifest.inherits, settings.persona_dir)
    parent = resolve_inheritance(parent, _visited)  # 先解析父链（多层）

    for field in ("bundle", "parameter", "exemplar", "embedding", "model"):
        child_val = getattr(manifest, field, None)
        parent_val = getattr(parent, field, None)
        if child_val is None and parent_val is not None:
            try:
                setattr(manifest, field, parent_val.model_copy(deep=True))
            except (ValueError, TypeError):  # noqa: BLE001 — pydantic 某些模型不可原位改，回退构造
                manifest = manifest.model_copy(update={field: parent_val.model_copy(deep=True)})
    return manifest

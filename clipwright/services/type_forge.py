"""TypeForge — 对话式视频类型创建。"""
from __future__ import annotations

import asyncio
import base64
import json
import re
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

from clipwright.config import logger
from clipwright.prompts import TYPE_FORGE_SYSTEM, TYPE_TITLE_SYSTEM
from clipwright.services.llm import LLMService


def _default_draft() -> dict[str, Any]:
    from clipwright.schema.creative_bundle import CreativeBundle

    return {
        "id": "",
        "name": "",
        "description": "",
        "tags": [],
        "bundle": CreativeBundle().model_dump(mode="json"),
        "forged_skills": [],
        "shot_params": {
            "min_shot_sec": 1.0, "max_shot_sec": 4.0,
            "transition_type": "cut", "transition_duration_sec": 0.5,
            "cut_on_beat": False,
        },
        "prompts": {},
        "param_rules": [],
        "signature_traits": [],
        "declares": {},
        "waivers": [],
    }


@dataclass
class TypeForgeSession:
    session_id: str
    messages: list[dict[str, Any]] = field(default_factory=list)
    draft: dict[str, Any] = field(default_factory=_default_draft)
    title: str = ""
    revision: int = 0
    created_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    updated_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))


class TypeForge:
    SESSIONS_DIR = Path("typeforge_sessions")

    def __init__(self) -> None:
        self._llm = LLMService()
        self._sessions: dict[str, TypeForgeSession] = {}
        self.SESSIONS_DIR.mkdir(parents=True, exist_ok=True)
        self._restore()

    def _restore(self) -> None:
        for path in self.SESSIONS_DIR.glob("*.json"):
            try:
                d = json.loads(path.read_text(encoding="utf-8"))
                self._sessions[d["session_id"]] = TypeForgeSession(
                    session_id=d["session_id"],
                    messages=d.get("messages", []),
                    draft=d.get("draft") or _default_draft(),
                    title=d.get("title", ""),
                    revision=int(d.get("revision", 0) or 0),
                )
            except Exception:
                continue

    def _persist(self, s: TypeForgeSession) -> None:
        self.SESSIONS_DIR.mkdir(parents=True, exist_ok=True)
        path = self.SESSIONS_DIR / f"{s.session_id}.json"
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps({
            "session_id": s.session_id, "messages": s.messages,
            "draft": s.draft, "title": s.title, "revision": s.revision,
            "created_at": s.created_at.isoformat(), "updated_at": s.updated_at.isoformat(),
        }, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(path)

    async def start(self) -> dict[str, Any]:
        s = TypeForgeSession(session_id=uuid.uuid4().hex[:12])
        self._sessions[s.session_id] = s
        self._persist(s)
        return {"session_id": s.session_id, "reply": "", "draft": s.draft, "missing_fields": [], "progress": {}}

    def get(self, session_id: str) -> Optional[TypeForgeSession]:
        return self._sessions.get(session_id)

    def detail(self, session_id: str) -> Optional[dict[str, Any]]:
        s = self.get(session_id)
        if not s:
            return None
        return {
            "session_id": s.session_id, "title": s.title, "revision": s.revision,
            "messages": s.messages, "draft": s.draft,
            "created_at": s.created_at.isoformat(), "updated_at": s.updated_at.isoformat(),
        }

    def list_sessions(self) -> list[dict[str, Any]]:
        out = []
        for s in self._sessions.values():
            user = next((m.get("content", "") for m in s.messages if m.get("role") == "user"), "")
            out.append({
                "session_id": s.session_id, "title": s.title or user[:40],
                "message_count": len([m for m in s.messages if m.get("role") == "user"]),
                "updated_at": s.updated_at.isoformat(), "draft_name": s.draft.get("name", ""),
            })
        return sorted(out, key=lambda x: x["updated_at"], reverse=True)

    @staticmethod
    def _extract_json(raw: str) -> dict[str, Any]:
        raw = raw.strip()
        if raw.startswith("```"):
            raw = re.sub(r"^```(?:json)?|```$", "", raw, flags=re.MULTILINE).strip()
        try:
            value = json.loads(raw)
            return value if isinstance(value, dict) else {}
        except json.JSONDecodeError:
            start, end = raw.find("{"), raw.rfind("}")
            if start >= 0 and end > start:
                try:
                    value = json.loads(raw[start:end + 1])
                    return value if isinstance(value, dict) else {}
                except json.JSONDecodeError:
                    pass
        return {}

    def _merge(self, draft: dict[str, Any], update: dict[str, Any]) -> None:
        from clipwright.services.creative_bundle_forge import (
            merge_bundle_draft,
            normalize_forged_skills,
        )

        allowed_transitions = {"cut", "fade", "dissolve", "wipe", "glitch", "pixel_dissolve", "slide"}
        sp = update.get("shot_params")
        if isinstance(sp, dict) and sp.get("transition_type") not in allowed_transitions:
            sp["transition_type"] = "cut"
        if isinstance(update.get("signature_traits"), list):
            update["signature_traits"] = [t for t in update["signature_traits"] if isinstance(t, dict)]

        if isinstance(update.get("bundle"), dict):
            draft["bundle"] = merge_bundle_draft(draft.get("bundle"), update["bundle"])
        if "forged_skills" in update:
            draft["forged_skills"] = normalize_forged_skills(update.get("forged_skills"))

        for key, value in update.items():
            if key in ("bundle", "forged_skills"):
                continue
            if key not in draft:
                continue
            if isinstance(value, dict) and isinstance(draft.get(key), dict):
                draft[key].update(value)
            elif value is not None:
                draft[key] = value

    def patch_draft(self, session_id: str, draft_patch: dict[str, Any]) -> Optional[dict[str, Any]]:
        """同步前端右侧 SixElementBundleEditor 与 forged_skills 的人工勾选修订。"""
        s = self.get(session_id)
        if not s:
            return None
        self._merge(s.draft, dict(draft_patch or {}))
        s.revision += 1
        s.updated_at = datetime.now(timezone.utc)
        self._persist(s)
        return self.detail(session_id)

    async def message(self, session_id: str, text: str, attachments: list[dict[str, Any]] | None = None) -> dict[str, Any]:
        s = self.get(session_id)
        if not s:
            raise KeyError(session_id)
        content = text
        for a in attachments or []:
            data_url = str(a.get("data_url") or "")
            name = str(a.get("name") or "附件")
            if str(a.get("type")) == "image":
                analysis = await self._analyze_image_attachment(data_url)
                content += f"\n\n[图片附件·{name}]\n" + (analysis or "用户上传了一张图片，请结合品类需求理解它。")
            elif data_url:
                try:
                    raw = data_url.split(",", 1)[1] if "," in data_url else data_url
                    text_part = base64.b64decode(raw).decode("utf-8", errors="ignore")
                    content += f"\n\n[文件附件·{name}]\n" + text_part[:8000]
                except Exception:
                    content += f"\n\n[文件附件·{name}] 用户上传了文件，内容无法按文本解析。"
        s.messages.append({"role": "user", "content": content})
        s.updated_at = datetime.now(timezone.utc)
        self._persist(s)
        result = await self._process(s)
        self._persist(s)
        await self._ensure_title(s)
        return result

    async def message_stream(self, session_id: str, text: str, attachments: list[dict[str, Any]] | None = None):
        """SSE 兼容的流式外壳；当前按完整回复分片返回。"""
        yield {"type": "start", "session_id": session_id}
        try:
            result = await self.message(session_id, text, attachments)
        except KeyError:
            yield {"type": "error", "message": "session not found"}
            return
        yield {"type": "delta", "content": result.get("reply", "")}
        yield {"type": "done", **result}

    async def _process(self, s: TypeForgeSession) -> dict[str, Any]:
        from clipwright.services.creative_bundle_forge import build_catalog_context_prompt

        sys_prompt = TYPE_FORGE_SYSTEM + "\n" + build_catalog_context_prompt()
        msgs = [{"role": "system", "content": sys_prompt}]
        msgs += [{"role": m["role"], "content": m.get("content", "")} for m in s.messages]
        try:
            resp = await self._llm.generate(messages=msgs)
            data = self._extract_json(getattr(resp, "content", "") or "")
            if data:
                self._merge(s.draft, data.get("type_draft") or {})
                reply = str(data.get("reply") or "已更新类型草稿。")
                s.messages.append({"role": "assistant", "content": reply})
                s.updated_at = datetime.now(timezone.utc)
                return {
                    "reply": reply, "draft": s.draft,
                    "missing_fields": data.get("missing_fields") or [],
                    "progress": data.get("progress") or {},
                }
        except Exception as e:  # noqa: BLE001
            logger.warning("TypeForge LLM failed: %s", e)
        reply = "暂时无法调用模型。已保留你的描述，请重试。"
        s.messages.append({"role": "assistant", "content": reply})
        s.updated_at = datetime.now(timezone.utc)
        return {"reply": reply, "draft": s.draft, "missing_fields": [], "progress": {}}

    async def _analyze_image_attachment(self, data_url: str) -> str:
        """best-effort 图片分析；失败返回空串。"""
        try:
            from clipwright.config import settings
            if not data_url.startswith("data:") or "," not in data_url:
                return ""
            if not getattr(settings, "enable_visual_llm", False):
                return ""
            header, _, payload = data_url.partition(",")
            if "base64" not in header:
                return ""
            import tempfile
            suffix = ".png" if "png" in header else ".jpg"
            with tempfile.NamedTemporaryFile(delete=False, suffix=suffix) as handle:
                handle.write(base64.b64decode(payload))
                tmp_path = handle.name
            try:
                from clipwright.services.vision import VisionService
                return self._summarize_vision(await VisionService().analyze_image(tmp_path))
            finally:
                Path(tmp_path).unlink(missing_ok=True)
        except Exception as e:  # noqa: BLE001
            logger.debug("TypeForge 图片分析跳过: %s", e)
            return ""

    @staticmethod
    def _summarize_vision(result: Any) -> str:
        if not isinstance(result, dict):
            return ""
        parts: list[str] = []
        for key, label in (("description", "描述"), ("caption", "画面"), ("name", "名称")):
            value = result.get(key)
            if isinstance(value, str) and value.strip():
                parts.append(f"{label}: {value.strip()[:200]}")
        tags = result.get("tags") or result.get("labels")
        if isinstance(tags, list) and tags:
            parts.append("标签: " + ", ".join(str(t) for t in tags[:8]))
        return "；".join(parts)

    async def _ensure_title(self, s: TypeForgeSession) -> None:
        if s.title:
            return
        first = next((m.get("content", "") for m in s.messages if m.get("role") == "user"), "")
        if not first:
            return
        try:
            resp = await asyncio.wait_for(self._llm.generate(messages=[
                {"role": "system", "content": TYPE_TITLE_SYSTEM},
                {"role": "user", "content": first[:1000]},
            ]), timeout=8)
            text = (getattr(resp, "content", "") or "").strip().strip('"“”').strip()
            if text and len(text) <= 40:
                s.title = text
                self._persist(s)
        except Exception as e:  # noqa: BLE001
            logger.debug("TypeForge title failed: %s", e)

    async def commit(self, session_id: str, type_id: str = "", definition: dict[str, Any] | None = None) -> dict[str, Any]:
        from clipwright.services.creative_bundle_forge import (
            commit_forged_skills,
            merge_bundle_draft,
        )

        s = self.get(session_id)
        if not s:
            raise KeyError(session_id)
        payload = dict(definition or s.draft)
        if type_id:
            payload["id"] = type_id
        if not payload.get("id"):
            raise ValueError("type id is required")

        # 原子先落盘勾选的 AI 新建 Skill（forged_skills），并自动挂载到 bundle.skills
        forged_list = payload.pop("forged_skills", None)
        if forged_list is None:
            forged_list = s.draft.get("forged_skills")
        saved_skill_ids = commit_forged_skills(forged_list)
        if saved_skill_ids:
            merged_bundle = merge_bundle_draft(payload.get("bundle"), None)
            existing_skills = list(merged_bundle.get("skills") or [])
            for sid in saved_skill_ids:
                if sid not in existing_skills:
                    existing_skills.append(sid)
            merged_bundle["skills"] = existing_skills
            payload["bundle"] = merged_bundle

        from clipwright.api.type_maker import TypeDefinition, create_type, spec_issues
        try:
            td = TypeDefinition(**payload)
        except Exception as exc:  # noqa: BLE001
            raise ValueError(f"类型定义不合法: {exc}") from exc
        errors = [i.message for i in spec_issues(td) if i.severity == "error"]
        if errors:
            raise ValueError("；".join(errors))
        result = await create_type(td)
        if saved_skill_ids:
            result["forged_skill_ids"] = saved_skill_ids
        s.revision += 1
        s.updated_at = datetime.now(timezone.utc)
        self._persist(s)
        return result

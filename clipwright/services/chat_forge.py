"""ChatForge — 对话式 Persona 智能构建引擎。

不同于 stateless 的 PersonaForge，ChatForge 维护完整的对话状态，
让用户通过与 AI 自然对话来逐步构建 Persona。

支持：
- 多轮对话，AI 逐步追问完善各维度
- 上传知识库/参考文档作为风格依据
- 实时预览 Persona 草稿
- 任何时候可保存/提交
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import re
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone, timedelta
from pathlib import Path
from typing import Any, AsyncIterator, Optional

from clipwright.persona.repository import PersonaRepository
from clipwright.schema.persona import (
    AudioConfig,
    ConstraintsConfig,
    IdentityConfig,
    KnowledgeDoc,
    LanguageConfig,
    ParameterLayer,
    PersonaManifest,
    RhythmConfig,
    VisualConfig,
)
from clipwright.services.llm import LLMService
from clipwright.config import logger
from clipwright.prompts import CHAT_TITLE_SYSTEM
from filelock import FileLock

# ── ChatForgesystem prompt ──

CHAT_SYSTEM_PROMPT = """你是一个专业的视频创作风格顾问。你的工作是通过自然对话，帮助创作者逐步明确自己的风格，并实时构建结构化的 Persona 配置。

## Persona 的六个维度

每个维度你都需要通过对话逐步收集信息：

1. **identity（身份）**：语调（冷峻/热情/学术/吐槽）、知识领域、立场
2. **language（语言）**：学术密度、网络用语比例、句长偏好、句式模式
3. **rhythm（剪辑节奏）**：整体节奏型、基准镜头时长、快慢段落分布
4. **visual（视觉）**：配色方案、文字动画风格、转场偏好
5. **audio（音频）**：BGM 类型偏好、音量风格、音效使用
6. **constraints（约束）**：最长/最短时长、禁用内容

## 对话策略

- **开局**：问一个开放性问题了解创作者的总体风格
- **推进**：基于已有信息追问最缺失的维度，每次最多追问 2 个问题
- **确认**：当用户给出具体描述时，提取关键参数并让用户确认
- **修正**：用户说"不对"或"改一下"时，精确调整对应参数
- **知识库**：如果用户上传了参考文档/脚本，提取其中的风格特征融入 Persona

## 输出格式

每次回应必须返回以下 JSON 结构（不要包含其他内容）：

```json
{
  "reply": "你对用户的自然语言回应，可以提问、确认、总结",
  "persona_draft": {
    "identity": {"tone": "...", "knowledge_domains": [...]},
    "language": {"academic_density": 0.1, "slang_ratio": 0.05, ...},
    "rhythm": {"cut_profile": "...", "base_shot_duration_ms": 5000, ...},
    "visual": {"palette": "...", "animation_styles": {...}, ...},
    "audio": {"bgm_slots": {...}, "target_loudness_lufs": -16, ...},
    "constraints": {"max_duration_sec": 900, ...}
  },
  "missing_dimensions": ["还未收集信息的维度"],
  "progress": {
    "identity": 0.8,
    "language": 0.5,
    "rhythm": 0.3,
    "visual": 0.2,
    "audio": 0.1,
    "constraints": 0.1
  }
}
```

## 注意事项

- persona_draft 必须包含**完整**的六个维度，未确定的字段用合理默认值
- progress 字段记录每个维度的完成度（0-1），帮助用户了解进展
- missing_dimensions 列出还需要追问的维度
- 当所有维度进度 > 0.7 时，建议用户保存
- 不要一次性问太多问题，每次对话自然推进 1-2 个维度
- 如果用户上传了知识库文档，在 persona_draft 的 description 中标注来源
"""


@dataclass
class ChatForgeSession:
    """一次对话创建 Persona 的完整会话状态。"""
    session_id: str
    messages: list[dict[str, Any]] = field(default_factory=list)
    persona_draft: dict[str, Any] = field(default_factory=lambda: _default_draft())
    knowledge_base: list[dict[str, str]] = field(default_factory=list)
    created_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    updated_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    # 会话归属（jwt 模式下用于「我的会话」过滤；off 模式为空串）
    owner_id: str = ""
    revision: int = 0
    committed_persona_id: str = ""
    title: str = ""

    @property
    def is_expired(self) -> bool:
        # 已知限制：1h 内存过期保留（非本需求范围）
        return datetime.now(timezone.utc) - self.updated_at > timedelta(hours=1)


class ChatForgeAttachmentError(ValueError):
    """附件不合法（类型/数量/体积）——由 API 层转 400。"""


def _default_draft() -> dict[str, Any]:
    """生成 Persona 草稿的默认值（v2 六元组合字段 + 历史兼容字段）。"""
    from clipwright.schema.creative_bundle import CreativeBundle

    return {
        "positioning": "",
        "audience": "",
        "bio": "",
        "voice_id": "",
        "knowledge_domains": [],
        "bundle": CreativeBundle().model_dump(mode="json"),
        "forged_skills": [],
        "exemplars": [],
        "identity": {"tone": "", "knowledge_domains": [], "class_perspective": ""},
        "language": {"academic_density": 0.1, "slang_ratio": 0.05, "max_sentence_len": 30, "variance_target": 0.6},
        "rhythm": {"cut_profile": "even_flow", "base_shot_duration_ms": 5000, "cut_density_tier": "medium"},
        "visual": {"palette": "neutral", "animation_styles": {}, "transition_weights": {}},
        "audio": {"bgm_slots": {}, "target_loudness_lufs": -16},
        "constraints": {"max_duration_sec": 900, "min_duration_sec": 30},
    }


class ChatForge:
    """对话式 Persona 构建引擎。"""

    # 单段知识库内容的最大字符数，超过则按 Markdown H1 分段读入
    MAX_KB_CHARS: int = 8000
    # 会话落盘目录（每个 session 一个 JSON；重启后恢复）
    SESSIONS_DIR = Path("chatforge_sessions")
    # 受控附件目录；消息 JSON 只保存 storage_ref，不再内嵌 data URL
    ATTACHMENTS_DIR = Path("chatforge_attachments")
    ATTACHMENT_TTL_DAYS: int = 7
    # 单条消息的附件上限：数量与单张图片的 Base64 体积（4 张 × 8MB ≈ 32MB 会话文件上限）
    MAX_ATTACHMENTS: int = 4
    MAX_ATTACHMENT_CHARS: int = 8 * 1024 * 1024
    MAX_SESSION_ATTACHMENT_BYTES: int = 32 * 1024 * 1024
    # 附件类型白名单
    ATTACHMENT_TYPES = ("image", "file")

    def __init__(self) -> None:
        self._llm = LLMService()
        self._sessions: dict[str, ChatForgeSession] = {}
        self.SESSIONS_DIR.mkdir(parents=True, exist_ok=True)
        self.ATTACHMENTS_DIR.mkdir(parents=True, exist_ok=True)
        self.cleanup_attachments()
        self._restore_sessions()

    # ── B5: 会话落盘 ──

    def _session_path(self, session_id: str) -> Path:
        safe = "".join(c for c in session_id if c.isalnum() or c in "-_")[:64] or "s"
        return self.SESSIONS_DIR / f"{safe}.json"

    def _persist_session(self, session: ChatForgeSession) -> None:
        """把会话状态写到磁盘（消息/草稿/知识库）。"""
        try:
            data = {
                "session_id": session.session_id,
                "messages": session.messages,
                "persona_draft": session.persona_draft,
                "knowledge_base": session.knowledge_base,
                "created_at": session.created_at.isoformat(),
                "updated_at": session.updated_at.isoformat(),
                "owner_id": session.owner_id,
                "revision": session.revision,
                "committed_persona_id": session.committed_persona_id,
                "title": session.title,
            }
            path = self._session_path(session.session_id)
            tmp = path.with_suffix(".tmp")
            tmp.write_text(json.dumps(data, ensure_ascii=False, default=str), encoding="utf-8")
            tmp.replace(path)
        except Exception as e:
            logger.exception("ChatForge 会话落盘失败 %s: %s", session.session_id, e)
            raise

    def _restore_sessions(self) -> None:
        """启动时从磁盘恢复未过期会话。"""
        try:
            for f in self.SESSIONS_DIR.glob("*.json"):
                if f.name.endswith(".tmp"):
                    continue
                try:
                    data = json.loads(f.read_text(encoding="utf-8"))
                    sid = data.get("session_id", "")
                    if not sid:
                        continue
                    session = ChatForgeSession(
                        session_id=sid,
                        messages=data.get("messages", []),
                        persona_draft=data.get("persona_draft", _default_draft()),
                        knowledge_base=data.get("knowledge_base", []),
                        created_at=datetime.fromisoformat(data["created_at"]) if data.get("created_at") else datetime.now(timezone.utc),
                        updated_at=datetime.fromisoformat(data["updated_at"]) if data.get("updated_at") else datetime.now(timezone.utc),
                        owner_id=data.get("owner_id", "") or "",
                        revision=int(data.get("revision", 0) or 0),
                        committed_persona_id=data.get("committed_persona_id", "") or "",
                        title=data.get("title", "") or "",
                    )
                    if not session.is_expired:
                        self._ensure_knowledge_ids(session)
                        self._sessions[sid] = session
                except Exception:
                    continue
        except Exception as e:
            logger.warning("ChatForge 会话恢复失败: %s", e)

    # ── 知识库条目 id（历史数据没有 id，读入时补齐） ──

    @staticmethod
    def _ensure_knowledge_ids(session: ChatForgeSession) -> None:
        """给缺 id 的知识条目补一个稳定 id（老会话 JSON 里没有 id）。"""
        for index, doc in enumerate(session.knowledge_base):
            if not doc.get("id"):
                doc["id"] = f"kb_{index}_{uuid.uuid4().hex[:6]}"

    # ── 会话管理 ──

    def _cleanup_expired(self) -> None:
        now = datetime.now(timezone.utc)
        expired = [sid for sid, s in self._sessions.items() if now - s.updated_at > timedelta(hours=1)]
        for sid in expired:
            del self._sessions[sid]

    def get_session(self, session_id: str) -> Optional[ChatForgeSession]:
        self._cleanup_expired()
        return self._sessions.get(session_id)

    def _require_session(self, session_id: str) -> ChatForgeSession:
        session = self.get_session(session_id)
        if session is None:
            raise KeyError(session_id)
        return session

    def _get_or_create_session(self, session_id: Optional[str] = None) -> ChatForgeSession:
        self._cleanup_expired()
        if session_id and session_id in self._sessions:
            return self._sessions[session_id]
        session = ChatForgeSession(session_id=session_id or uuid.uuid4().hex[:12])
        self._sessions[session.session_id] = session
        return session

    # ── 会话列表 / 删除（历史欠账：只有 start+state，没有列表） ──

    def list_sessions(self, owner_id: str = "", include_all: bool = True) -> list[dict[str, Any]]:
        """列出未过期会话（按最近更新倒序）。

        `owner_id` 非空且 `include_all=False` 时只返回该用户的会话
        （jwt 模式下「我的会话」；off 模式 owner 为空，调用方传 include_all=True）。
        """
        self._cleanup_expired()
        items: list[dict[str, Any]] = []
        for session in self._sessions.values():
            if not include_all and owner_id and session.owner_id and session.owner_id != owner_id:
                continue
            # 「用户消息」不含知识库/系统注入的消息（它们以 [系统] 开头，不是用户说的话）
            user_messages = [
                m for m in session.messages
                if m.get("role") == "user" and not str(m.get("content", "")).startswith("[系统]")
            ]
            # 首条用户消息作为标题（列表页一眼能认出来是哪个会话）
            title = session.title or (user_messages[0]["content"][:40].strip() if user_messages else "")
            items.append({
                "session_id": session.session_id,
                "title": title,
                "message_count": len(user_messages),
                "knowledge_count": len(session.knowledge_base),
                "owner_id": session.owner_id,
                "created_at": session.created_at.isoformat(),
                "updated_at": session.updated_at.isoformat(),
                "progress": self._progress_of(session.persona_draft),
                "draft_summary": self._draft_summary(session.persona_draft),
            })
        items.sort(key=lambda x: x["updated_at"], reverse=True)
        return items

    def delete_session(self, session_id: str) -> bool:
        """删除会话（内存 + 磁盘）。返回是否真的删掉了。"""
        existed = self._sessions.pop(session_id, None) is not None
        try:
            path = self._session_path(session_id)
            if path.exists():
                path.unlink()
                existed = True
        except Exception as e:
            logger.warning("ChatForge 会话删除失败 %s: %s", session_id, e)
        return existed

    def set_session_owner(self, session_id: str, owner_id: str) -> None:
        """记录会话归属（start 时由 API 层写入；jwt 模式下用于列表过滤）。"""
        session = self._sessions.get(session_id)
        if session and owner_id:
            session.owner_id = owner_id
            self._persist_session(session)

    @staticmethod
    def _progress_of(draft: dict[str, Any]) -> dict[str, float]:
        """由草稿推导六维完成度（列表页展示进度；不调 LLM）。"""
        default = _default_draft()
        progress: dict[str, float] = {}
        for dimension, defaults in default.items():
            if not isinstance(defaults, dict) or dimension == "bundle":
                continue
            current = draft.get(dimension) or {}
            if not isinstance(current, dict):
                progress[dimension] = 0.0
                continue
            filled = 0
            total = 0
            for key, default_value in defaults.items():
                total += 1
                value = current.get(key)
                if isinstance(default_value, list):
                    if value:
                        filled += 1
                elif isinstance(default_value, dict):
                    if value:
                        filled += 1
                elif value not in (None, "", default_value):
                    filled += 1
            progress[dimension] = round(filled / total, 2) if total else 0.0
        return progress

    @staticmethod
    def _draft_summary(draft: dict[str, Any]) -> dict[str, str]:
        """草稿摘要（列表页副标题）。"""
        identity = draft.get("identity") or {}
        rhythm = draft.get("rhythm") or {}
        visual = draft.get("visual") or {}
        return {
            "tone": str(identity.get("tone") or ""),
            "cut_profile": str(rhythm.get("cut_profile") or ""),
            "palette": str(visual.get("palette") or ""),
        }

    # ── 知识库 CRUD（历史欠账：只能追加） ──

    def list_knowledge(self, session_id: str) -> Optional[list[dict[str, Any]]]:
        """列出会话知识库条目（含 id / 长度，便于前端编辑）。"""
        session = self._sessions.get(session_id)
        if not session:
            return None
        self._ensure_knowledge_ids(session)
        return [
            {
                "id": doc["id"],
                "source": doc.get("source", ""),
                "chars": len(doc.get("content", "")),
                "preview": (doc.get("content", "") or "")[:120],
            }
            for doc in session.knowledge_base
        ]

    def get_knowledge(self, session_id: str, kb_id: str) -> Optional[dict[str, Any]]:
        """读取单条知识（编辑前先取全文）。"""
        session = self._sessions.get(session_id)
        if not session:
            return None
        self._ensure_knowledge_ids(session)
        for doc in session.knowledge_base:
            if doc["id"] == kb_id:
                return dict(doc)
        return None

    def update_knowledge(
        self,
        session_id: str,
        kb_id: str,
        content: Optional[str] = None,
        source: Optional[str] = None,
    ) -> Optional[dict[str, Any]]:
        """编辑一条知识（内容/来源）。

        只改**存储的上下文**，不重跑 LLM——重跑一次分析要花一次模型调用，
        应该由用户显式决定（前端提供「重新分析」按钮 → 调 `add_knowledge` 的独立重分析入口）。
        返回更新后的条目；会话或条目不存在返回 None。
        """
        session = self._sessions.get(session_id)
        if not session:
            return None
        self._ensure_knowledge_ids(session)
        for doc in session.knowledge_base:
            if doc["id"] != kb_id:
                continue
            if content is not None:
                doc["content"] = content[: self.MAX_KB_CHARS]
            if source is not None and source.strip():
                doc["source"] = source.strip()[:200]
            session.updated_at = datetime.now(timezone.utc)
            self._persist_session(session)
            return dict(doc)
        return None

    def delete_knowledge(self, session_id: str, kb_id: str) -> bool:
        """删除一条知识（连同其分段）。返回是否删掉了。"""
        session = self._sessions.get(session_id)
        if not session:
            return False
        self._ensure_knowledge_ids(session)
        before = len(session.knowledge_base)
        session.knowledge_base = [d for d in session.knowledge_base if d["id"] != kb_id]
        if len(session.knowledge_base) == before:
            return False
        session.updated_at = datetime.now(timezone.utc)
        self._persist_session(session)
        return True

    def clear_knowledge(self, session_id: str) -> int:
        """清空会话知识库，返回删除条数。"""
        session = self._sessions.get(session_id)
        if not session:
            return 0
        removed = len(session.knowledge_base)
        session.knowledge_base = []
        session.updated_at = datetime.now(timezone.utc)
        self._persist_session(session)
        return removed

    # ── 核心对话 ──

    async def start(self, persona_id: str = "") -> dict[str, Any]:
        """开始一个新的对话会话。仅初始化，不触发 AI 回复。"""
        session = self._get_or_create_session()
        logger.info("ChatForge session started: %s", session.session_id)
        # 不调 LLM，等用户发第一条消息再处理
        return {
            "session_id": session.session_id,
            "reply": "",
            "persona_draft": session.persona_draft,
            "missing_dimensions": [
                "identity", "language", "rhythm", "visual", "audio", "constraints",
            ],
            "progress": {k: 0 for k in (
                "identity", "language", "rhythm", "visual", "audio", "constraints",
            )},
        }

    async def message(
        self,
        session_id: str,
        user_message: str,
        persona_id: str = "",
        attachments: Optional[list[dict[str, Any]]] = None,
    ) -> dict[str, Any]:
        """发送一条消息并获取 AI 回复。

        `attachments` 支持图片/文件（历史欠账：原先只收纯文本）：
        - 校验类型/数量/体积（超出即抛 `ChatForgeAttachmentError`，由 API 层转 400）；
        - 图片在视觉能力开启时做一次分析，把**分析文本**作为该轮上下文喂给 LLM；
          未开启时只留一行占位说明（不假装看过图）；
        - 附件与派生文本都随会话落盘，刷新/重启后仍在。
        """
        session = self._require_session(session_id)
        normalized = self._normalize_attachments(attachments)
        entry: dict[str, Any] = {"role": "user", "content": user_message}
        if normalized:
            context = await self._attachments_to_context(normalized)
            entry["attachments"] = self._materialize_attachments(session_id, normalized)
            if context:
                entry["attachment_context"] = context
        session.messages.append(entry)
        session.updated_at = datetime.now(timezone.utc)
        self._persist_session(session)  # B5
        logger.info("ChatForge message: session=%s, len=%d, attachments=%d",
                    session_id, len(user_message), len(normalized))
        result = await self._process(session, user_message, persona_id)
        # 同步路径也必须在 assistant 消息追加后落盘；否则重启后丢最后一条回复。
        self._persist_session(session)
        await self._ensure_title(session)
        return result

    # ── 附件（图/文件消息） ──

    def _normalize_attachments(self, attachments: Optional[list[dict[str, Any]]]) -> list[dict[str, Any]]:
        """校验并归一化附件。非法输入抛 `ChatForgeAttachmentError`。"""
        if not attachments:
            return []
        if len(attachments) > self.MAX_ATTACHMENTS:
            raise ChatForgeAttachmentError(
                f"单条消息最多 {self.MAX_ATTACHMENTS} 个附件（收到 {len(attachments)} 个）")

        normalized: list[dict[str, Any]] = []
        for index, raw in enumerate(attachments):
            if not isinstance(raw, dict):
                raise ChatForgeAttachmentError(f"第 {index + 1} 个附件格式不合法")
            kind = str(raw.get("type") or "").strip().lower()
            if kind not in self.ATTACHMENT_TYPES:
                raise ChatForgeAttachmentError(
                    f"第 {index + 1} 个附件类型不合法（支持 {', '.join(self.ATTACHMENT_TYPES)}）")
            data_url = str(raw.get("data_url") or raw.get("url") or "")
            if not data_url:
                raise ChatForgeAttachmentError(f"第 {index + 1} 个附件缺少 data_url")
            if len(data_url) > self.MAX_ATTACHMENT_CHARS:
                raise ChatForgeAttachmentError(
                    f"第 {index + 1} 个附件过大（上限 {self.MAX_ATTACHMENT_CHARS // (1024 * 1024)}MB）")
            normalized.append({
                "type": kind,
                "name": str(raw.get("name") or f"attachment_{index + 1}")[:200],
                "mime": str(raw.get("mime") or "")[:100],
                "data_url": data_url,
            })
        return normalized

    def _materialize_attachments(
        self, session_id: str, attachments: list[dict[str, Any]],
    ) -> list[dict[str, Any]]:
        """把 data URL 落受控文件，返回不含 base64 的元信息。"""
        out: list[dict[str, Any]] = []
        session_dir = self.ATTACHMENTS_DIR / "".join(
            c for c in session_id if c.isalnum() or c in "-_"
        )[:64]
        session_dir.mkdir(parents=True, exist_ok=True)
        for index, att in enumerate(attachments):
            data_url = str(att.get("data_url") or "")
            if not data_url.startswith("data:") or "," not in data_url:
                raise ChatForgeAttachmentError(f"第 {index + 1} 个附件 data_url 非法")
            header, payload = data_url.split(",", 1)
            if ";base64" not in header:
                raise ChatForgeAttachmentError(f"第 {index + 1} 个附件必须是 base64")
            try:
                raw = base64.b64decode(payload, validate=True)
            except Exception as exc:  # noqa: BLE001
                raise ChatForgeAttachmentError(f"第 {index + 1} 个附件 base64 损坏") from exc
            if len(raw) > self.MAX_ATTACHMENT_CHARS:
                raise ChatForgeAttachmentError(f"第 {index + 1} 个附件过大")
            kind = str(att.get("type") or "file")
            mime = str(att.get("mime") or "application/octet-stream")
            if mime == "application/octet-stream" and header.startswith("data:"):
                mime = header[5:].split(";", 1)[0] or mime
            if kind == "image":
                if raw[:8] == b"\x89PNG\r\n\x1a\n":
                    mime, ext = "image/png", ".png"
                elif raw[:2] == b"\xff\xd8":
                    mime, ext = "image/jpeg", ".jpg"
                elif raw[:4] == b"RIFF" and raw[8:12] == b"WEBP":
                    mime, ext = "image/webp", ".webp"
                else:
                    raise ChatForgeAttachmentError(f"第 {index + 1} 个图片格式不支持")
            else:
                if mime not in ("text/plain", "text/markdown", "application/json"):
                    raise ChatForgeAttachmentError(f"第 {index + 1} 个附件类型不支持")
                ext = ".txt" if mime in ("text/plain", "text/markdown") else ".json"
            digest = hashlib.sha256(raw).hexdigest()
            att_id = f"att_{digest[:16]}"
            filename = f"{att_id}{ext}"
            target = session_dir / filename
            if not target.exists():
                target.write_bytes(raw)
            out.append({
                "id": att_id, "type": kind, "name": str(att.get("name") or filename),
                "mime": mime, "size": len(raw), "sha256": digest,
                "storage_ref": f"{session_dir.name}/{filename}",
            })
        return out

    def store_upload(
        self, session_id: str, filename: str, content_type: str, raw: bytes,
    ) -> dict[str, Any]:
        """multipart 上传入口：校验 MIME/大小/会话配额后落盘。"""
        self._require_session(session_id)
        allowed = {
            "image/png", "image/jpeg", "image/webp",
            "text/plain", "text/markdown", "application/json",
        }
        if content_type not in allowed:
            raise ChatForgeAttachmentError(f"不支持的附件类型: {content_type}")
        if len(raw) > self.MAX_ATTACHMENT_CHARS:
            raise ChatForgeAttachmentError("附件过大")
        session = self._require_session(session_id)
        used = sum(
            int(a.get("size") or 0)
            for m in session.messages for a in (m.get("attachments") or [])
        )
        if used + len(raw) > self.MAX_SESSION_ATTACHMENT_BYTES:
            raise ChatForgeAttachmentError("会话附件总容量超限")
        data_url = f"data:{content_type};base64,{base64.b64encode(raw).decode('ascii')}"
        meta = self._materialize_attachments(session_id, [{
            "type": "image" if content_type.startswith("image/") else "file",
            "name": filename or "attachment", "mime": content_type, "data_url": data_url,
        }])[0]
        return meta

    def read_attachment(self, session_id: str, attachment_id: str) -> Optional[Path]:
        """按会话 + 附件 id 读取受控文件（防路径穿越）。"""
        if not re.fullmatch(r"att_[0-9a-f]{16}", attachment_id):
            return None
        session_dir = self.ATTACHMENTS_DIR / "".join(
            c for c in session_id if c.isalnum() or c in "-_"
        )[:64]
        for path in session_dir.glob(f"{attachment_id}.*"):
            if path.is_file():
                return path
        return None

    def cleanup_attachments(self, max_age_days: int | None = None) -> int:
        """删除超过 TTL 的附件文件；返回删除数量。"""
        import time
        days = max_age_days if max_age_days is not None else self.ATTACHMENT_TTL_DAYS
        cutoff = time.time() - max(1, days) * 86400
        removed = 0
        if not self.ATTACHMENTS_DIR.exists():
            return 0
        for path in self.ATTACHMENTS_DIR.rglob("*"):
            try:
                if path.is_file() and path.stat().st_mtime < cutoff:
                    path.unlink()
                    removed += 1
            except OSError:
                continue
        return removed

    async def _attachments_to_context(self, attachments: list[dict[str, Any]]) -> str:
        """把附件转成喂给 LLM 的文本上下文。

        图片：视觉能力开启时真分析（写临时文件 → `VisionService.analyze_image` → 删文件），
        否则只写一行「用户附了一张图片」——**不编造内容**。
        """
        lines: list[str] = []
        for attachment in attachments:
            name = attachment.get("name", "attachment")
            if attachment.get("type") == "image":
                analysis = await self._analyze_image_attachment(attachment)
                if analysis:
                    lines.append(f"[图片分析·{name}] {analysis}")
                else:
                    lines.append(f"[图片·{name}] 用户附了一张图片（未启用视觉分析，仅作为参考材料）")
            else:
                lines.append(f"[文件·{name}] 用户附了一个文件（未解析内容，仅作为参考材料）")
        if not lines:
            return ""
        return "（用户本轮随消息上传了以下材料）\n" + "\n".join(lines)

    async def _analyze_image_attachment(self, attachment: dict[str, Any]) -> str:
        """对图片附件做一次视觉分析（best-effort，任何失败返回空串）。"""
        try:
            from clipwright.config import settings

            if not getattr(settings, "enable_visual_llm", False):
                return ""
            data_url = attachment.get("data_url", "")
            if "," not in data_url or not data_url.startswith("data:"):
                return ""
            header, _, payload = data_url.partition(",")
            if "base64" not in header:
                return ""
            import base64
            import tempfile

            suffix = ".png" if "png" in header else ".jpg"
            with tempfile.NamedTemporaryFile(delete=False, suffix=suffix) as handle:
                handle.write(base64.b64decode(payload))
                tmp_path = handle.name
            try:
                from clipwright.services.vision import VisionService

                result = await VisionService().analyze_image(tmp_path)
                return self._summarize_vision(result)
            finally:
                try:
                    Path(tmp_path).unlink(missing_ok=True)
                except Exception:
                    pass
        except Exception as exc:
            logger.debug("ChatForge 图片附件分析跳过: %s", exc)
            return ""

    @staticmethod
    def _summarize_vision(result: Any) -> str:
        """把视觉分析结果压成一行文本（字段名不固定，按可用键拼）。"""
        if not isinstance(result, dict):
            return ""
        parts: list[str] = []
        tags = result.get("tags") or result.get("labels")
        if isinstance(tags, list) and tags:
            parts.append("标签: " + ", ".join(str(t) for t in tags[:8]))
        for key, label in (("description", "描述"), ("caption", "画面"), ("name", "名称")):
            value = result.get(key)
            if isinstance(value, str) and value.strip():
                parts.append(f"{label}: {value.strip()[:200]}")
        for key, label in (("dominant_colors", "主色"), ("colors", "主色")):
            value = result.get(key)
            if isinstance(value, list) and value:
                parts.append(f"{label}: " + ", ".join(str(c) for c in value[:5]))
        return "；".join(parts)

    # ── 流式回复（历史欠账：会话此前只能等完整 JSON 再渲染） ──

    async def message_stream(
        self,
        session_id: str,
        user_message: str,
        persona_id: str = "",
        attachments: Optional[list[dict[str, Any]]] = None,
    ) -> AsyncIterator[dict[str, Any]]:
        """流式发送消息：逐块 yield `{"type": "delta"|"done"|"error", ...}`。

        与 `message()` 的差别只在**呈现时机**：这里把 LLM 的增量文本立刻吐出去，
        末尾再做一次与同步路径相同的收尾（合并草稿、落盘、返回完整状态）——
        因此两条路径产出**同一个会话状态**，前端可以随时从中途的流式切回同步接口。

        离线（无 API key）时不假装流式：直接 yield 一次 fallback 文本 + done。
        """
        session = self._require_session(session_id)
        normalized = self._normalize_attachments(attachments)
        entry: dict[str, Any] = {"role": "user", "content": user_message}
        if normalized:
            context = await self._attachments_to_context(normalized)
            entry["attachments"] = self._materialize_attachments(session_id, normalized)
            if context:
                entry["attachment_context"] = context
        session.messages.append(entry)
        session.updated_at = datetime.now(timezone.utc)
        self._persist_session(session)
        logger.info("ChatForge stream: session=%s, len=%d, attachments=%d",
                    session_id, len(user_message), len(normalized))

        if not self._has_api_key():
            fallback = self._fallback_response(session)
            self._persist_session(session)
            yield {"type": "delta", "text": fallback.get("reply", "")}
            yield {"type": "done", **{k: v for k, v in fallback.items() if k != "reply"}}
            return

        system = self._build_system_prompt(session)
        messages = [
            {
                "role": m["role"],
                "content": (str(m.get("content", "")) + (
                    "\n\n" + str(m["attachment_context"]) if m.get("attachment_context") else ""
                )),
            }
            for m in session.messages
        ]
        full_messages = [{"role": "system", "content": system}] + messages

        buffered: list[str] = []
        try:
            async for chunk in self._llm.stream_generate(messages=full_messages):
                text = str(getattr(chunk, "content", "") or "")
                if not text:
                    continue
                buffered.append(text)
                yield {"type": "delta", "text": text}
        except Exception as exc:  # 上游异常：把已产出的文本留住，别让用户白等
            logger.warning("ChatForge 流式生成失败: %s", exc)
            partial = "".join(buffered)
            if partial:
                session.messages.append({"role": "assistant", "content": partial})
                session.updated_at = datetime.now(timezone.utc)
                self._persist_session(session)
            yield {"type": "error", "detail": f"流式生成中断: {exc}", "partial": partial}
            return

        raw = "".join(buffered)
        try:
            result = self._extract_json_from_llm(raw)
            reply = str(result.get("reply", "") or "")
            self._merge_draft(session.persona_draft, result.get("persona_draft", {}) or {})
            session.messages.append({"role": "assistant", "content": reply})
            session.updated_at = datetime.now(timezone.utc)
            self._persist_session(session)
            yield {
                "type": "done",
                "session_id": session.session_id,
                "reply": reply,
                "persona_draft": session.persona_draft,
                "missing_dimensions": result.get("missing_dimensions", []),
                "progress": result.get("progress", {}),
            }
            await self._ensure_title(session)
        except (json.JSONDecodeError, KeyError) as exc:
            # 与同步路径一致：解析失败时把原始文本当回复（宁可展示模型原文，也不吞掉）
            session.messages.append({"role": "assistant", "content": raw})
            session.updated_at = datetime.now(timezone.utc)
            self._persist_session(session)
            yield {
                "type": "done",
                "session_id": session.session_id,
                "reply": raw,
                "persona_draft": session.persona_draft,
                "missing_dimensions": [],
                "progress": {},
                "_parse_error": str(exc),
            }

    async def add_knowledge(
        self,
        session_id: str,
        content: str,
        source: str = "user_upload",
    ) -> dict[str, Any]:
        """添加知识库内容到会话上下文。

        如果内容超过 MAX_KB_CHARS，自动按 Markdown H1（`# 标题`）分段，
        每段作为独立的知识块存入，AI 逐段分析并累积更新 Persona 草稿。
        """
        session = self._get_or_create_session(session_id)
        chunks = self._split_knowledge(content, source)

        for chunk in chunks:
            # 每条知识一个稳定 id（前端编辑/删除要靠它定位）
            session.knowledge_base.append({
                "id": f"kb_{uuid.uuid4().hex[:10]}",
                "source": chunk["source"],
                "content": chunk["content"],
            })

        session.updated_at = datetime.now(timezone.utc)
        self._persist_session(session)  # B5
        total_chars = len(content)

        logger.info("ChatForge knowledge added: session=%s, source=%s, chunks=%d, total_chars=%d",
                     session_id, source, len(chunks), total_chars)

        if len(chunks) == 1:
            # 单块：直接分析
            system_msg = (
                f"[系统] 用户上传了参考文档「{source}」（{total_chars} 字）。"
                f"请分析其中的创作风格、语言习惯、论证结构等特征，更新 Persona 草稿。"
            )
            session.messages.append({"role": "user", "content": system_msg})
            return await self._process(session, system_msg, "")

        else:
            # 多块：逐段送入 AI 累积更新
            headings = [
                c["source"].split(" > ", 1)[-1] for c in chunks
            ]
            intro_msg = (
                f"[系统] 用户上传了参考文档「{source}」（{total_chars} 字），"
                f"包含 {len(chunks)} 个章节：\n" + "\n".join(
                    f"  {i+1}. {h}" for i, h in enumerate(headings)
                ) + "\n将逐段读入分析。"
            )
            session.messages.append({"role": "user", "content": intro_msg})
            result = await self._process(session, intro_msg, "")

            for i, chunk in enumerate(chunks):
                heading = chunk["source"].split(" > ", 1)[-1]
                section_msg = (
                    f"[系统] 第 {i+1}/{len(chunks)} 章：{heading}\n\n"
                    f"{chunk['content']}"
                )
                session.messages.append({"role": "user", "content": section_msg})
                result = await self._process(session, section_msg, "")

            # 全部段落后做一次综合总结
            summary_msg = (
                f"[系统] 「{source}」全部 {len(chunks)} 章已读完。"
                f"请综合所有内容，输出完整的 Persona 草稿。"
            )
            session.messages.append({"role": "user", "content": summary_msg})
            result = await self._process(session, summary_msg, "")

            return result

    async def commit(
        self,
        session_id: str,
        persona_id: str = "",
        persona_name: str = "",
        expected_revision: int | None = None,
        idempotency_key: str = "",
    ) -> PersonaManifest:
        """跨进程锁内执行 commit。"""
        lock_path = self.SESSIONS_DIR / "commits" / ".lock"
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        with FileLock(str(lock_path)):
            return await self._commit_locked(
                session_id, persona_id, persona_name, expected_revision, idempotency_key,
            )

    async def _commit_locked(
        self,
        session_id: str,
        persona_id: str = "",
        persona_name: str = "",
        expected_revision: int | None = None,
        idempotency_key: str = "",
    ) -> PersonaManifest:
        """将当前会话保存为完整的 Persona（含 YAML + Prompt + RAG 知识库）。"""
        session = self._require_session(session_id)
        repo = PersonaRepository.from_settings()
        if expected_revision is not None and expected_revision != session.revision:
            raise ValueError("revision conflict")
        target_id = persona_id or session.committed_persona_id or f"chat_{session.session_id}"

        if idempotency_key:
            key_path = self.SESSIONS_DIR / "commits" / f"{''.join(c for c in idempotency_key if c.isalnum() or c in '-_')[:80]}.json"
            if key_path.exists():
                rec = json.loads(key_path.read_text(encoding="utf-8"))
                return repo.load_manifest(str(rec.get("persona_id") or target_id))

        # 幂等：同一会话已提交过，直接返回已保存的 manifest；不做隐式覆盖。
        if session.committed_persona_id:
            existing = repo.load_manifest(session.committed_persona_id)
            if persona_id and persona_id != session.committed_persona_id:
                raise ValueError("session already committed to another persona")
            return existing
        if repo.exists(target_id):
            raise ValueError(f"persona id already exists: {target_id}")

        # 1. 从对话记录提取 Prompt 指令
        prompt = self._build_prompt_from_session(session.messages)

        # 1b. 从对话记录提取视觉需求 Prompt（画面/视觉相关描述）
        vision_prompt = self._build_vision_prompt_from_session(session.messages)

        # 2. 从知识库提取 KnowledgeDoc 列表
        knowledge_docs = [
            KnowledgeDoc(
                id=f"kb_{i}",
                title=kb["source"],
                content=kb["content"],
                source=kb["source"],
            )
            for i, kb in enumerate(session.knowledge_base)
        ]

        # 3. 编译参数层 + v2 六元蓝图 & 原子落盘 forged_skills
        from clipwright.schema.creative_bundle import CreativeBundle
        from clipwright.schema.persona import PersonaExemplar
        from clipwright.services.creative_bundle_forge import (
            commit_forged_skills,
            merge_bundle_draft,
        )

        manifest = self._draft_to_manifest(
            session.persona_draft,
            target_id,
            persona_name or f"对话创建_{session.session_id[:8]}",
        )
        manifest.schema_version = 2
        if session.persona_draft.get("positioning"):
            manifest.positioning = str(session.persona_draft["positioning"])
        if session.persona_draft.get("audience"):
            manifest.audience = str(session.persona_draft["audience"])
        if session.persona_draft.get("bio"):
            manifest.bio = str(session.persona_draft["bio"])
            if not manifest.description:
                manifest.description = manifest.bio
        if session.persona_draft.get("voice_id"):
            manifest.voice_id = str(session.persona_draft["voice_id"])
        if isinstance(session.persona_draft.get("knowledge_domains"), list) and session.persona_draft["knowledge_domains"]:
            manifest.knowledge_domains = [str(x).strip() for x in session.persona_draft["knowledge_domains"] if str(x).strip()]

        saved_skill_ids = commit_forged_skills(session.persona_draft.get("forged_skills"))
        if isinstance(session.persona_draft.get("bundle"), dict):
            merged_bundle_dict = merge_bundle_draft(session.persona_draft.get("bundle"), None)
            if saved_skill_ids:
                skills_now = list(merged_bundle_dict.get("skills") or [])
                for sid in saved_skill_ids:
                    if sid not in skills_now:
                        skills_now.append(sid)
                merged_bundle_dict["skills"] = skills_now
            manifest.bundle = CreativeBundle.model_validate(merged_bundle_dict)

        raw_exemplars = session.persona_draft.get("exemplars")
        if isinstance(raw_exemplars, list) and raw_exemplars:
            manifest.exemplars = [
                PersonaExemplar.model_validate(ex)
                for ex in raw_exemplars
                if isinstance(ex, dict) and str(ex.get("content_text") or "").strip()
            ]

        # 4. 填入 Prompt + RAG；Prompt 显式写，允许空串清空旧内容
        manifest.prompt = prompt
        if knowledge_docs:
            manifest.knowledge = knowledge_docs

        # 4b. 填入视觉需求 Prompt（no-clobber：不覆盖已存在的 vision_prompt.md）
        if vision_prompt:
            vision_path = repo.root_dir / manifest.persona_id / "vision_prompt.md"
            if vision_path.exists():
                logger.warning("vision_prompt.md 已存在，ChatForge 不覆盖用户创作内容: %s", vision_path)
            else:
                manifest.vision_prompt = vision_prompt

        # 5. 保存到磁盘
        repo.save_manifest(manifest)
        repo.save_prompt(manifest.persona_id, prompt)
        session.committed_persona_id = manifest.persona_id
        session.revision += 1
        self._persist_session(session)
        if idempotency_key:
            key_path.parent.mkdir(parents=True, exist_ok=True)
            key_path.write_text(json.dumps({
                "persona_id": manifest.persona_id, "session_id": session_id,
            }, ensure_ascii=False), encoding="utf-8")

        # 6. 保存对话记录
        transcript_path = repo.root_dir / manifest.persona_id / "chat_transcript.json"
        transcript_path.parent.mkdir(parents=True, exist_ok=True)
        with open(transcript_path, "w", encoding="utf-8") as f:
            json.dump(session.messages, f, ensure_ascii=False, indent=2)

        logger.info("ChatForge commit: session=%s, persona_id=%s, name=%s, knowledge_docs=%d",
                     session_id, manifest.persona_id, persona_name, len(knowledge_docs))

        return manifest

    def patch_draft(
        self,
        session_id: str,
        parameter_patch: dict[str, Any],
        expected_revision: int | None = None,
        *,
        bundle_patch: dict[str, Any] | None = None,
        forged_skills: list[dict[str, Any]] | None = None,
        identity_patch: dict[str, Any] | None = None,
        exemplars: list[dict[str, Any]] | None = None,
    ) -> Optional[dict[str, Any]]:
        """人工修订草稿：支持历史 parameter_patch 与新版六元 bundle_patch / forged_skills / exemplars。"""
        from clipwright.services.creative_bundle_forge import (
            merge_bundle_draft,
            normalize_forged_skills,
        )

        session = self._sessions.get(session_id)
        if not session:
            return None
        if expected_revision is not None and expected_revision != session.revision:
            raise ValueError("revision conflict")
        for key, value in (parameter_patch or {}).items():
            if key not in session.persona_draft:
                continue
            if isinstance(value, dict) and isinstance(session.persona_draft[key], dict):
                session.persona_draft[key].update(value)
            else:
                session.persona_draft[key] = value
        if isinstance(bundle_patch, dict):
            session.persona_draft["bundle"] = merge_bundle_draft(
                session.persona_draft.get("bundle"), bundle_patch,
            )
        if forged_skills is not None:
            session.persona_draft["forged_skills"] = normalize_forged_skills(forged_skills)
        if isinstance(identity_patch, dict):
            for k in ("positioning", "audience", "bio", "voice_id", "knowledge_domains"):
                if k in identity_patch and identity_patch[k] is not None:
                    session.persona_draft[k] = identity_patch[k]
        if exemplars is not None:
            session.persona_draft["exemplars"] = [
                dict(x) for x in exemplars if isinstance(x, dict)
            ]
        session.revision += 1
        session.updated_at = datetime.now(timezone.utc)
        self._persist_session(session)
        return self.get_detail(session_id)

    async def _ensure_title(self, session: ChatForgeSession) -> None:
        """首条用户消息后用 LLM 生成短标题；失败保留空串由前端回退。"""
        if session.title:
            return
        first = next(
            (m.get("content", "") for m in session.messages
             if m.get("role") == "user" and not str(m.get("content", "")).startswith("[系统]")),
            "",
        )
        if not first.strip():
            return
        try:
            resp = await asyncio.wait_for(
                self._llm.generate(messages=[
                    {"role": "system", "content": CHAT_TITLE_SYSTEM},
                    {"role": "user", "content": first[:2000]},
                ]),
                timeout=8,
            )
            if getattr(resp, "success", False):
                title = (getattr(resp, "content", "") or "").strip().strip('"“”').strip()
                if title and len(title) <= 40:
                    session.title = title
                    session.updated_at = datetime.now(timezone.utc)
                    self._persist_session(session)
        except Exception as e:  # noqa: BLE001
            logger.debug("ChatForge 标题生成失败: %s", e)

    def get_detail(self, session_id: str) -> Optional[dict[str, Any]]:
        """会话详情：消息 + 草稿 + Prompt 草稿 + 六维进度。"""
        session = self._sessions.get(session_id)
        if not session:
            return None
        progress = self._progress_of(session.persona_draft)
        return {
            "session_id": session.session_id,
            "revision": session.revision,
            "messages": session.messages,
            "persona_draft": session.persona_draft,
            "prompt_draft": self._build_prompt_from_session(session.messages),
            "vision_prompt_draft": self._build_vision_prompt_from_session(session.messages),
            "progress": progress,
            "missing_dimensions": [k for k, v in progress.items() if v < 0.7],
            "knowledge_base_count": len(session.knowledge_base),
            "created_at": session.created_at.isoformat(),
            "updated_at": session.updated_at.isoformat(),
        }

    def get_state(self, session_id: str) -> Optional[dict[str, Any]]:
        """获取当前会话状态。"""
        session = self._sessions.get(session_id)
        if not session:
            return None
        return {
            "session_id": session.session_id,
            "message_count": len([m for m in session.messages if m["role"] == "user"]),
            "persona_draft": session.persona_draft,
            "knowledge_base_count": len(session.knowledge_base),
            "created_at": session.created_at.isoformat(),
            "updated_at": session.updated_at.isoformat(),
        }

    # ── 内部 ──

    async def _process(
        self,
        session: ChatForgeSession,
        user_msg: Optional[str],
        persona_id: str,
    ) -> dict[str, Any]:
        """处理消息并返回 AI 回复 + 更新后的 Persona。"""
        if not self._has_api_key():
            logger.warning("ChatForge _process: no API key, using fallback")
            return self._fallback_response(session)

        # 构建消息列表
        system = self._build_system_prompt(session)
        messages = [
            {
                "role": m["role"],
                # 附件派生文本（图片分析等）并入该轮上下文：模型看不到图，看的是分析结论
                "content": (str(m.get("content", "")) + (
                    "\n\n" + str(m["attachment_context"]) if m.get("attachment_context") else ""
                )),
            }
            for m in session.messages
        ]

        # 如果用户发送了消息，追加当前消息
        if user_msg:
            pass  # 已在 message() 中追加

        # 调用 LLM（取消防 temperature/max_tokens 等可能不兼容的参数）
        full_messages = [{"role": "system", "content": system}] + messages
        system_len = len(system)
        msg_count = len(full_messages)
        logger.info("ChatForge LLM 请求: system=%d chars, messages=%d 条", system_len, msg_count)
        for i, m in enumerate(full_messages):
            logger.debug("  msg[%d]: role=%s, len=%d", i, m.get("role"), len(m.get("content", "")))
        resp = await self._llm.generate(
            messages=full_messages,
        )

        if not resp.success:
            logger.error("ChatForge LLM 调用失败: status=%d, content=%.200s", resp.status_code or -1, resp.content or "")
            err_detail = f"LLM API 返回 {resp.status_code}，请检查控制台日志"
            if resp.status_code == 500 and resp.content:
                err_detail = f"模型返回错误: {resp.content[:200]}"
            return {
                "session_id": session.session_id,
                "reply": f"抱歉，AI 暂时无法回应。{err_detail}",
                "persona_draft": session.persona_draft,
                "missing_dimensions": [],
                "progress": {},
            }

        # 解析 AI 返回的 JSON（含混合文本处理）
        try:
            raw = resp.content.strip()
            result = self._extract_json_from_llm(raw)

            reply = result.get("reply", "")
            draft_update = result.get("persona_draft", {})

            # 合并更新 Persona 草稿（只覆盖非空字段）
            self._merge_draft(session.persona_draft, draft_update)

            session.messages.append({"role": "assistant", "content": reply})
            session.updated_at = datetime.now(timezone.utc)

            return {
                "session_id": session.session_id,
                "reply": reply,
                "persona_draft": session.persona_draft,
                "missing_dimensions": result.get("missing_dimensions", []),
                "progress": result.get("progress", {}),
            }

        except (json.JSONDecodeError, KeyError) as e:
            logger.warning("ChatForge JSON parse failed: %s, content=%.200s", e, resp.content)
            # JSON 解析失败，把原始内容作为 reply
            reply = resp.content
            session.messages.append({"role": "assistant", "content": reply})
            session.updated_at = datetime.now(timezone.utc)
            return {
                "session_id": session.session_id,
                "reply": reply,
                "persona_draft": session.persona_draft,
                "missing_dimensions": [],
                "progress": {},
                "_parse_error": str(e),
            }

    @staticmethod
    def _extract_json_from_llm(raw: str) -> dict:
        """从 LLM 回复中提取 JSON，处理混合文本。

        AI 的回复可能有多种格式：
        - 纯 JSON:          {"reply":"...", "persona_draft":{...}}
        - markdown 代码块:  ```json\n{"reply":"..."}\n```
        - 文本+JSON混合:    "好的，已经更新。\n\n```json\n{...}\n```"
        - 多个代码块:        ```json\n{...}\n```\n补充\n```json\n{...}\n```
        """
        # 策略 1：尝试直接解析
        text = raw.strip()
        try:
            return json.loads(text)
        except json.JSONDecodeError:
            pass

        # 策略 2：提取 ```json ... ``` 或 ``` ... ``` 代码块
        code_blocks = re.findall(
            r"```(?:json)?\s*\n?(.*?)\n?```",
            text,
            flags=re.DOTALL,
        )
        for block in code_blocks:
            block = block.strip()
            try:
                return json.loads(block)
            except json.JSONDecodeError:
                continue

        # 策略 3：在纯文本中寻找 JSON，处理尾部文本
        def _extract_balanced_json(s: str, start: int) -> str | None:
            """从 start 位置找到匹配的闭合大括号（跳过字符串内的 {}）。"""
            if s[start] != "{":
                return None
            depth = 0
            in_str = False
            escape = False
            for i in range(start, len(s)):
                ch = s[i]
                if escape:
                    escape = False
                    continue
                if ch == "\\" and in_str:
                    escape = True
                    continue
                if ch == '"' and not escape:
                    in_str = not in_str
                    continue
                if in_str:
                    continue
                if ch == "{":
                    depth += 1
                elif ch == "}":
                    depth -= 1
                    if depth == 0:
                        return s[start : i + 1]
            return None

        def _has_expected_keys(obj: dict) -> bool:
            """检查 JSON 对象是否包含 ChatForge 响应应有的顶层键。"""
            return bool(obj.get("reply")) or bool(obj.get("persona_draft"))

        # 按顺序遍历每个顶层 {...}，直到找到含预期键的 JSON
        brace_starts = [m.start() for m in re.finditer(r"\{", text)]
        for start in brace_starts:
            candidate = _extract_balanced_json(text, start)
            if not candidate:
                continue
            try:
                parsed = json.loads(candidate)
                if _has_expected_keys(parsed):
                    return parsed
            except json.JSONDecodeError:
                continue

        # 策略 4：用正则找 "reply" 等关键字附近的 JSON
        for keyword in ['"reply"', '"persona_draft"', '"identity"']:
            idx = text.find(keyword)
            if idx == -1:
                continue
            left = text.rfind("{", 0, idx)
            if left == -1:
                continue
            candidate = _extract_balanced_json(text, left)
            if candidate:
                try:
                    return json.loads(candidate)
                except json.JSONDecodeError:
                    continue

        # 全部失败：抛出原始错误
        raise json.JSONDecodeError(
            f"Cannot extract JSON from LLM response",
            raw[:200],
            0,
        )

    @staticmethod
    def _split_knowledge(content: str, source: str) -> list[dict[str, str]]:
        """按 Markdown H1 分段知识库内容。

        如果内容超过 MAX_KB_CHARS，按 `# ` 一级标题分行读入；
        否则作为单块返回。
        """
        if len(content) <= ChatForge.MAX_KB_CHARS:
            return [{"source": source, "content": content}]

        # 按 H1 分割：匹配行首的 `# `
        sections = re.split(r"^# ", content, flags=re.MULTILINE)
        chunks: list[dict[str, str]] = []

        for section in sections:
            section = section.strip()
            if not section:
                continue
            lines = section.split("\n", 1)
            heading = lines[0].strip()
            body = lines[1].strip() if len(lines) > 1 else ""
            chunk_source = f"{source} > {heading}"
            # 单段超长时截断
            chunk_body = body[:ChatForge.MAX_KB_CHARS] if len(body) > ChatForge.MAX_KB_CHARS else body
            chunks.append({"source": chunk_source, "content": f"# {heading}\n\n{chunk_body}"})

        # 如果 H1 分割失败（没有任何 #），按段落切分
        if not chunks:
            fallback = content[:ChatForge.MAX_KB_CHARS * 2]
            return [{"source": source, "content": fallback}]

        return chunks

    def _build_system_prompt(self, session: ChatForgeSession) -> str:
        """构建包含知识库上下文的系统提示词。"""
        prompt = CHAT_SYSTEM_PROMPT

        if session.knowledge_base:
            # 按 source 分组，展示完整内容
            groups: dict[str, list[str]] = {}
            for doc in session.knowledge_base:
                src = doc["source"]
                # 去掉 " > 标题" 部分以分组
                base_src = src.split(" > ", 1)[0] if " > " in src else src
                groups.setdefault(base_src, []).append(doc["content"])

            kb_text = "\n\n## 用户上传的参考文档\n"
            for src, contents in groups.items():
                kb_text += f"\n### 📄 {src}\n"
                if len(contents) == 1:
                    kb_text += contents[0] + "\n"
                else:
                    kb_text += f"（共 {len(contents)} 个章节，详见对话历史）\n"
            prompt += kb_text

        # 附上当前 Persona 草稿
        prompt += (
            f"\n\n## 当前 Persona 草稿\n"
            f"```json\n{json.dumps(session.persona_draft, ensure_ascii=False, indent=2)}\n```\n"
        )
        return prompt

    @staticmethod
    def _merge_draft(draft: dict, update: dict) -> None:
        """递归合并 Persona 草稿更新。"""
        for key, value in update.items():
            if isinstance(value, dict) and key in draft and isinstance(draft[key], dict):
                draft[key].update({k: v for k, v in value.items() if v})
            elif value:
                draft[key] = value

    @staticmethod
    def _build_prompt_from_session(messages: list[dict]) -> str:
        """从对话记录生成 Prompt 指令。"""
        if not messages:
            return ""
        lines = ["# ChatForge 对话生成的 Persona Prompt", ""]
        # 提取用户的关键描述（保留完整内容，不截断）
        user_statements = [
            m["content"] for m in messages
            if m.get("role") == "user" and not m["content"].startswith("[系统]")
        ]
        if user_statements:
            lines.append("## 用户风格描述")
            for s in user_statements:
                lines.append(f"- {s}")
            lines.append("")
        lines.append("## 说明")
        lines.append("此 Prompt 由 ChatForge 根据对话记录自动生成，")
        lines.append("包含用户在对话中表达的创作风格偏好，")
        lines.append("可在 AI 视频编排时作为系统指令使用。")
        return "\n".join(lines)

    _VISUAL_KEYWORDS = ("画面", "视觉", "风格", "配色", "颜色", "色调", "字体", "动画", "转场", "特效", "镜头", "滤镜")

    @classmethod
    def _build_vision_prompt_from_session(cls, messages: list[dict]) -> str:
        """从对话记录生成视觉需求 Prompt（画面风格/视觉约束）。

        仅提取用户消息中与 画面/视觉/风格/配色/字体/动画/转场 相关的描述，
        完整保留原文（不截断）。无视觉相关描述时返回空串。
        """
        if not messages:
            return ""
        user_statements = [
            m["content"] for m in messages
            if m.get("role") == "user"
            and not m["content"].startswith("[系统]")
            and any(k in m["content"] for k in cls._VISUAL_KEYWORDS)
        ]
        if not user_statements:
            return ""
        lines = ["# ChatForge 对话生成的视觉需求 Prompt", ""]
        lines.append("## 用户视觉/风格描述")
        for s in user_statements:
            lines.append(f"- {s}")
        lines.append("")
        lines.append("## 说明")
        lines.append("此视觉需求 Prompt 由 ChatForge 根据对话记录自动生成，")
        lines.append("包含用户在对话中表达的画面风格与视觉约束，")
        lines.append("可在结构/动画/MG 生成阶段作为视觉约束注入。")
        return "\n".join(lines)

    @staticmethod
    def _draft_to_manifest(
        draft: dict[str, Any],
        persona_id: str,
        persona_name: str,
    ) -> PersonaManifest:
        """将草稿编译为正式的 PersonaManifest（含安全类型转换）。"""
        i = draft.get("identity") or {}
        l = draft.get("language") or {}
        r = draft.get("rhythm") or {}
        v = draft.get("visual") or {}
        a = draft.get("audio") or {}
        c = draft.get("constraints") or {}

        def _safe_float(val: Any, default: float = 0.0) -> float:
            try: return float(val) if val is not None else default
            except (TypeError, ValueError): return default

        def _safe_int(val: Any, default: int = 0) -> int:
            try: return int(val) if val is not None else default
            except (TypeError, ValueError): return default

        def _safe_str(val: Any, default: str = "") -> str:
            return str(val) if val is not None else default

        def _safe_list(val: Any, default: list | None = None) -> list:
            if isinstance(val, list): return val
            return list(default) if default is not None else []

        def _safe_dict(val: Any, default: dict | None = None) -> dict:
            if isinstance(val, dict): return val
            return dict(default) if default is not None else {}

        def _safe_bgm_slots(val: Any) -> dict[str, list[str]]:
            """标准化 bgm_slots：确保值是 list[str]，非 list 的字符串自动包裹。"""
            if not isinstance(val, dict):
                return {}
            result: dict[str, list[str]] = {}
            for k, v in val.items():
                if isinstance(v, list):
                    result[k] = [str(item) for item in v]
                elif isinstance(v, str):
                    result[k] = [v]
                elif v is not None:
                    result[k] = [str(v)]
            return result

        param = ParameterLayer(
            persona_id=persona_id,
            identity=IdentityConfig(
                tone=_safe_str(i.get("tone"), "neutral"),
                knowledge_domains=_safe_list(i.get("knowledge_domains"), []),
                class_perspective=_safe_str(i.get("class_perspective")),
            ),
            language=LanguageConfig(
                academic_density=_safe_float(l.get("academic_density"), 0.1),
                slang_ratio=_safe_float(l.get("slang_ratio"), 0.05),
                max_sentence_len=_safe_int(l.get("max_sentence_len"), 30),
                variance_target=_safe_float(l.get("variance_target"), 0.6),
            ),
            rhythm=RhythmConfig(
                cut_profile=_safe_str(r.get("cut_profile"), "even_flow"),
                # 轮 87：LLM 未给出时不落 5000（保持 None → 类型插件档位生效）
                base_shot_duration_ms=_safe_int(r.get("base_shot_duration_ms"), None),
                cut_density_tier=_safe_str(r.get("cut_density_tier"), "medium"),
            ),
            visual=VisualConfig(
                palette=_safe_str(v.get("palette"), "neutral"),
                animation_styles=_safe_dict(v.get("animation_styles"), {}),
                transition_weights=_safe_dict(v.get("transition_weights"), {}),
            ),
            audio=AudioConfig(
                bgm_slots=_safe_bgm_slots(a.get("bgm_slots")),
                target_loudness_lufs=_safe_float(a.get("target_loudness_lufs"), -16),
            ),
            constraints=ConstraintsConfig(
                max_duration_sec=_safe_int(c.get("max_duration_sec"), 900),
                min_duration_sec=_safe_int(c.get("min_duration_sec"), 30),
            ),
        )

        return PersonaManifest(
            persona_id=persona_id,
            persona_name=persona_name,
            version="1.0.0",
            parameter=param,
            description="由 ChatForge 对话创建",
        )

    @staticmethod
    def _has_api_key() -> bool:
        from clipwright.config import settings
        return bool(settings.llm_api_key)

    @staticmethod
    def _fallback_response(session: ChatForgeSession) -> dict[str, Any]:
        """无 API key 时的回退响应。"""
        reply = (
            "你好！我是帧艺 ClipWright 的创作风格顾问。🎬\n\n"
            "由于没有配置 API key，我将通过预设问题引导你。\n\n"
            "请描述你的视频创作风格，例如：\n"
            "• 你做什么类型的视频？（知识区/数码评测/Vlog/鬼畜）\n"
            "• 你的说话风格是怎样的？（冷峻/热情/学术/吐槽）\n"
            "• 画面有什么偏好？（色调、文字动画、节奏快慢）\n\n"
            "可以一句句告诉我，我会逐步帮你构建 Persona。"
        )
        session.messages.append({"role": "assistant", "content": reply})
        return {
            "session_id": session.session_id,
            "reply": reply,
            "persona_draft": session.persona_draft,
            "missing_dimensions": ["identity", "language", "rhythm", "visual", "audio", "constraints"],
            "progress": {k: 0 for k in ("identity", "language", "rhythm", "visual", "audio", "constraints")},
        }

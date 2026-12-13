"""字幕翻译插件 — 翻译字幕文本，生成双语字幕轨道。

支持翻译引擎：
  - "llm": 使用内置 LLMService（默认）
  - "deepl": DeepL API（需 DEEPL_API_KEY）

注册 Tool（subtitle_translate）和 Skill（bilingual_subtitle）。
"""

from __future__ import annotations

import os
from typing import Any

import httpx

from clipwright.plugins import CapabilityPlugin
from clipwright.plugins.contribution import Contribution, ContributionKind
from clipwright.tool.base import BaseTool
from clipwright.skill.base import BaseSkill
from clipwright.schema.skill import SkillExecResult
from clipwright.schema.plugin import PluginManifest, PluginKind
from clipwright.config import logger


class SubtitleTranslateTool(BaseTool):
    name = "subtitle_translate"
    capability = "subtitle_translate"
    permission_tier = "costly"
    agent_callable = True
    supported_agents: tuple[str, ...] = ("master", "edit", "audio", "scene")
    description = "翻译字幕文本到目标语言"
    parameters_schema = {
        "type": "object",
        "properties": {
            "text": {"type": "string", "description": "要翻译的文本"},
            "target_lang": {"type": "string", "description": "目标语言代码（en/zh/ja/ko 等）"},
            "source_lang": {"type": "string", "description": "源语言代码（留空自动检测）"},
        },
        "required": ["text", "target_lang"],
    }

    def __init__(self, engine: str = "llm") -> None:
        self._engine = engine

    async def execute(self, **kwargs: Any) -> Any:
        from clipwright.schema.tool import ToolExecResult, ToolStatus

        target = str(kwargs.get("target_lang") or "en").strip()
        source = str(kwargs.get("source_lang") or "").strip()
        items = kwargs.get("items")
        if isinstance(items, list):
            clean = [
                {"id": str(it.get("id") or idx), "text": str(it.get("text") or "").strip()}
                for idx, it in enumerate(items)
                if isinstance(it, dict) and str(it.get("text") or "").strip()
            ]
            if not clean:
                return ToolExecResult(
                    status=ToolStatus.SUCCESS,
                    tool_name=self.name,
                    output={"translations": {}, "count": 0, "target_lang": target},
                )
            try:
                translations = await self._translate_batch(clean, target, source)
                return ToolExecResult(
                    status=ToolStatus.SUCCESS,
                    tool_name=self.name,
                    output={"translations": translations, "count": len(translations), "target_lang": target},
                )
            except Exception as exc:  # noqa: BLE001
                return ToolExecResult(status=ToolStatus.ERROR, tool_name=self.name, error=str(exc))

        text = kwargs.get("text", "")
        if not text:
            return {"success": False, "error": "缺少 text"}
        try:
            if self._engine == "deepl":
                return await self._translate_deepl(text, target, source)
            return await self._translate_llm(text, target, source)
        except Exception as e:
            return {"success": False, "error": str(e)}

    async def _translate_batch(self, items: list[dict[str, str]], target: str, source: str) -> dict[str, str]:
        import json
        import re

        if self._engine == "deepl":
            out: dict[str, str] = {}
            for it in items:
                res = await self._translate_deepl(it["text"], target, source)
                if res.get("success") and res.get("translated"):
                    out[it["id"]] = str(res["translated"]).strip()
            return out

        from clipwright.services.llm import LLMService

        llm = LLMService()
        translations: dict[str, str] = {}
        chunk_size = 25
        for start in range(0, len(items), chunk_size):
            chunk = items[start : start + chunk_size]
            prompt = (
                f"Translate each subtitle item below into {target} concisely and naturally for video captions.\n"
                "Return ONLY valid JSON: {\"items\": [{\"id\": \"...\", \"translated\": \"...\"}]}\n"
                f"Input:\n{json.dumps(chunk, ensure_ascii=False)}"
            )
            raw = await llm.ask(prompt, max_tokens=2500)
            m = re.search(r"\{[\s\S]*\}", str(raw or ""))
            if m:
                parsed = json.loads(m.group(0))
                for entry in parsed.get("items") or []:
                    if isinstance(entry, dict) and entry.get("id") and entry.get("translated"):
                        translations[str(entry["id"])] = str(entry["translated"]).strip()
            for it in chunk:
                if it["id"] not in translations:
                    single = await self._translate_llm(it["text"], target, source)
                    if single.get("success") and single.get("translated"):
                        translations[it["id"]] = str(single["translated"]).strip()
        return translations

    async def _translate_llm(self, text: str, target: str, source: str) -> dict:
        from clipwright.services.llm import LLMService
        llm = LLMService()
        prompt = f"Translate the following text to {target}. Only output the translation, nothing else.\n\n{text}"
        result = await llm.ask(prompt)
        return {"success": True, "translated": result.strip(), "engine": "llm"}

    async def _translate_deepl(self, text: str, target: str, source: str) -> dict:
        # 优先使用插件配置 config.yaml 的 deepl_api_key，其次环境变量
        key = (self.config or {}).get("deepl_api_key", "") or os.environ.get("DEEPL_API_KEY", "")
        if not key:
            return {"success": False, "error": "DEEPL_API_KEY 未配置（可在插件配置页设置）"}
        async with httpx.AsyncClient(timeout=15) as c:
            resp = await c.post("https://api-free.deepl.com/v2/translate",
                headers={"Authorization": f"DeepL-Auth-Key {key}"},
                data={"text": text, "target_lang": target.upper(), **({"source_lang": source.upper()} if source else {})})
            resp.raise_for_status()
            translated = resp.json()["translations"][0]["text"]
            return {"success": True, "translated": translated, "engine": "deepl"}


class BilingualSubtitleSkill(BaseSkill):
    name = "bilingual_subtitle"
    description = "将字幕 clip 列表翻译为双语字幕（原文 + 译文）"
    required_tools: list[str] = []

    async def execute(self, **kwargs) -> SkillExecResult:
        clips = kwargs.get("clips", [])
        target = kwargs.get("target_lang", "en")
        tool = SubtitleTranslateTool()
        results = []
        for clip in clips:
            text = clip.get("text", "")
            if not text:
                results.append(clip)
                continue
            tr = await tool.execute(text=text, target_lang=target)
            translated = tr.get("translated", "") if tr.get("success") else ""
            results.append({**clip, "text": f"{text}\n{translated}" if translated else text})
        return SkillExecResult(status="success", skill_name=self.name, output={"clips": results})


class SubtitleTranslatePlugin(CapabilityPlugin):
    manifest = PluginManifest(
        id="subtitle_translate", name="Subtitle Translation", version="1.0.0",
        kind=PluginKind.CAPABILITY,
        description="Translate subtitles via LLM or DeepL API",
        author="Clipwright Team",
    )

    def contributions(self) -> list[Any]:
        """新契约（P1 迁移）：字幕翻译工具 + 双语字幕技能（engine 取自配置）。"""
        engine = (self.config or {}).get("engine", "llm")
        return [
            Contribution(ContributionKind.TOOL, "subtitle_translate",
                         SubtitleTranslateTool(engine=engine)),
            Contribution(ContributionKind.SKILL, "bilingual_subtitle",
                         BilingualSubtitleSkill()),
        ]

    def shutdown(self) -> None:
        pass


__all__ = ["SubtitleTranslatePlugin"]

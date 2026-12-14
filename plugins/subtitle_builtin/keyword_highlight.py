"""字幕语义关键词高亮标注工具（plugins/subtitle_builtin，capability=subtitle_keyword_highlight）。"""

from __future__ import annotations

import json
import re
from typing import Any

from clipwright.config import logger
from clipwright.schema.tool import ToolExecResult, ToolStatus
from clipwright.tool.base import BaseTool

_NUM_OR_PCT_RE = re.compile(r"(?:\d+(?:\.\d+)?%|\d+(?:\.\d+)?[万亿千百倍元个岁年秒帧px]+)")
_QUOTED_RE = re.compile(r"[「『“\"]([^」』”\"]{2,14})[」』”\"]")
_LATIN_TERM_RE = re.compile(r"\b[A-Za-z][A-Za-z0-9_+-]{1,18}\b")


def heuristic_extract_keywords(text: str, max_keywords: int = 2) -> list[dict[str, Any]]:
    """无 LLM 时的确定性启发式重点词抽取（优先数字/百分比、引号词、英文专有名词）。"""
    raw = str(text or "")
    if not raw.strip():
        return []
    hits: list[tuple[int, int, str]] = []
    for pattern, group_idx in ((_QUOTED_RE, 1), (_NUM_OR_PCT_RE, 0), (_LATIN_TERM_RE, 0)):
        for m in pattern.finditer(raw):
            kw = m.group(group_idx).strip()
            if not kw:
                continue
            s = m.start(group_idx)
            e = m.end(group_idx)
            if any(not (e <= hs or s >= he) for hs, he, _ in hits):
                continue
            hits.append((s, e, kw))
            if len(hits) >= max_keywords:
                break
        if len(hits) >= max_keywords:
            break
    hits.sort(key=lambda x: x[0])
    return [{"text": kw, "start": s, "end": e} for s, e, kw in hits[:max_keywords]]


async def extract_keywords_batch(
    items: list[dict[str, Any]],
    *,
    max_per_item: int = 2,
    use_llm: bool = True,
) -> dict[str, list[dict[str, Any]]]:
    """批量为字幕列表标注关键词区间，优先 LLM，不可用或失败时平滑回落启发式。"""
    clean_items = [
        {"id": str(it.get("id") or idx), "text": str(it.get("text") or "").strip()}
        for idx, it in enumerate(items or [])
        if isinstance(it, dict) and str(it.get("text") or "").strip()
    ]
    if not clean_items:
        return {}

    result_map: dict[str, list[dict[str, Any]]] = {}
    if use_llm:
        try:
            from clipwright.config import settings
            from clipwright.services.llm import LLMService

            if settings.llm_api_key or settings.llm_base_url:
                llm = LLMService()
                prompt_lines = [
                    "你是专业短视频字幕导演。请从每条字幕中挑出 0~2 个最值得视觉强调的关键词（核心概念、转折词、数字或专有名词，禁止选整句）。",
                    "严格返回 JSON 对象，格式：{\"items\": [{\"id\": \"...\", \"keywords\": [\"词1\", \"词2\"]}]}",
                    "字幕列表：",
                    json.dumps(clean_items, ensure_ascii=False),
                ]
                raw = await llm.ask("\n".join(prompt_lines), max_tokens=2000)
                text_resp = str(raw or "").strip()
                m = re.search(r"\{[\s\S]*\}", text_resp)
                if m:
                    parsed = json.loads(m.group(0))
                    by_id = {it["id"]: it["text"] for it in clean_items}
                    for entry in parsed.get("items") or []:
                        if not isinstance(entry, dict):
                            continue
                        cid = str(entry.get("id") or "")
                        src = by_id.get(cid, "")
                        if not src:
                            continue
                        spans: list[dict[str, Any]] = []
                        for kw in (entry.get("keywords") or [])[:max_per_item]:
                            kw_s = str(kw or "").strip()
                            if not kw_s or len(kw_s) >= len(src):
                                continue
                            pos = src.find(kw_s)
                            if pos >= 0:
                                spans.append({"text": kw_s, "start": pos, "end": pos + len(kw_s)})
                        result_map[cid] = spans
        except Exception as exc:  # noqa: BLE001 — LLM 失败平滑降级启发式
            logger.debug("subtitle_keyword_highlight: LLM 标注降级启发式: %s", exc)

    for it in clean_items:
        if it["id"] not in result_map:
            result_map[it["id"]] = heuristic_extract_keywords(it["text"], max_keywords=max_per_item)
    return result_map


class SubtitleKeywordHighlightTool(BaseTool):
    """字幕关键词语义高亮标注工具（插件侧声明 supported_agents）。"""

    name = "subtitle_keyword_highlight"
    description = "批量调用 LLM 为字幕片段标注 0~2 个语义重点关键词区间（支持离线启发式兜底）"
    capability = "subtitle_keyword_highlight"
    capability_priority = 10
    permission_tier = "costly"
    agent_callable = True
    supported_agents: tuple[str, ...] = ("master", "edit", "audio", "scene")

    async def execute(
        self,
        *,
        items: list[dict[str, Any]] | None = None,
        max_per_item: int = 2,
        use_llm: bool = True,
        **_kwargs: Any,
    ) -> ToolExecResult:
        mapping = await extract_keywords_batch(
            list(items or []),
            max_per_item=max(1, min(int(max_per_item or 2), 3)),
            use_llm=bool(use_llm),
        )
        return ToolExecResult(
            status=ToolStatus.SUCCESS,
            tool_name=self.name,
            output={"keywords_by_id": mapping, "count": len(mapping)},
        )

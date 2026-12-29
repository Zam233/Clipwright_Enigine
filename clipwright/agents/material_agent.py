"""素材 Agent（MaterialAgent）— 素材智能匹配 + 缓存 + 降级。"""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
from pathlib import Path
from typing import Any

from clipwright.agents.base import BaseAgent
from clipwright.config import logger, settings
from clipwright.material import MaterialRegistry
from clipwright.schema.agent import (
    AgentContext,
    AgentDecision,
    MaterialInput,
    MaterialOutput,
)
from clipwright.services.llm import LLMService
from clipwright.services.trace import add_event
# PRD W4.4：关键词提示词已搬到 clipwright/prompts.py（文案逐字一致）
from clipwright.prompts import (build_material_queries_batch_prompt, build_material_queries_prompt, build_material_english_prompt)  # noqa: E402
from clipwright.plugins.prompt_overrides import safe_builder

# 搜索缓存: query_hash → list[result]
# TTL + LRU 淘汰（原 dict 满后静默拒绝写入，缓存悄悄退化）
_search_cache: dict[str, tuple[float, list[dict]]] = {}
_SEARCH_CACHE_MAX = 200
_SEARCH_CACHE_TTL_SEC = 3600.0

# 有界重选阈值：首轮最优匹配分低于该值 → 触发至多一次补充搜索（防无限成本 D9）。
# 可经 plugin_config.reselect_threshold 覆盖。
_RESELECT_THRESHOLD = 0.45


def _llm_configured() -> bool:
    """是否已配置任何 LLM（主/视觉 LLM 的 api_key 或 base_url，含 Ollama 兼容 API）。"""
    return bool(
        settings.llm_api_key
        or settings.vision_llm_api_key
        or settings.llm_base_url
        or settings.vision_llm_base_url
    )


def annotate_mv_placement(
    scenes: list[dict[str, Any]],
    candidate_clips: list[dict[str, Any]],
    *,
    bits_per_second: float | None = None,
) -> dict[str, Any] | None:
    """把"每段落到哪个镜头"写回场景（S 轨接线；纯逻辑，便于单测）。

    ``candidate_clips`` 是 MaterialAgent 的中间产物（每个场景一条，含
    ``suggested_assets``）；这里把它们摊平成候选池，交给 ``mv_material`` 打分落位。
    返回 ``placement_report``；没有任何候选时返回 ``None``（不产生空噪音）。
    """
    from clipwright.services.mv_cues import build_grid
    from clipwright.services.mv_material import annotate_scenes_with_placement

    pool: list[dict[str, Any]] = []
    for clip in candidate_clips or []:
        for asset in clip.get("suggested_assets") or []:
            if not isinstance(asset, dict):
                continue
            asset_id = asset.get("asset_id") or asset.get("id") or ""
            if not asset_id:
                continue  # 没有 id 的候选落不了位，直接跳过（不产生空引用）
            pool.append(
                {
                    "asset_id": asset_id,
                    "description": asset.get("description") or asset.get("title") or "",
                    "duration_sec": asset.get("duration_sec") or asset.get("duration") or 0.0,
                    "tags": asset.get("tags") or (),
                    "license_ok": bool(asset.get("license_ok", True)),
                }
            )
    if not pool:
        return None
    grid = build_grid(bits_per_second) if bits_per_second and bits_per_second > 0 else None
    report = annotate_scenes_with_placement(scenes, pool, grid=grid)
    # M1-04：按句落位显式写回 candidate_clips[].suggested_assets[]，
    # 不依赖跨阶段共享可变的 scenes 内存对象。
    by_scene_idx = {
        int(c.get("scene_index")): c
        for c in (candidate_clips or [])
        if isinstance(c, dict) and c.get("scene_index") is not None
    }
    for idx, scene in enumerate(scenes or []):
        placement = scene.get("placement")
        refs = list(scene.get("material_refs") or [])
        clip = by_scene_idx.get(idx)
        if not clip or not placement:
            continue
        clip["placement"] = dict(placement)
        if refs:
            clip["material_refs"] = list(refs)
        ref_set = set(refs)
        for asset in clip.get("suggested_assets") or []:
            if not isinstance(asset, dict):
                continue
            aid = str(asset.get("asset_id") or asset.get("id") or "")
            if aid and aid in ref_set:
                asset["placement"] = dict(placement)
                asset["placement_matched"] = True
    return report


# 文本相关性兜底：纯本地分词，零网络。拉丁词整词 + 单个 CJK 字符。
_CJK_RE = re.compile(r"[\u4e00-\u9fff]")
_LATIN_RE = re.compile(r"[a-zA-Z0-9]+")


def _tokenize_text(*parts: Any) -> set[str]:
    """纯文本分词：拉丁单词整词 + 单个 CJK 字符。空/None 安全。"""
    tokens: set[str] = set()
    for part in parts:
        if not part:
            continue
        tokens.update(_LATIN_RE.findall(str(part).lower()))
        tokens.update(_CJK_RE.findall(str(part)))
    return tokens


def _text_relevance_score(
    narration_text: str,
    material_intent: str,
    scene_keywords: list[str],
    asset: Any,
) -> float:
    """C4b 文本相关性兜底分（0-1）— Containment（包含计数）系数。

    公式：|A ∩ B| / min(|A|, |B|)，A = 场景词表（旁白 + 素材意图 + 场景关键词），
    B = 素材词表（title + tags）。任一侧为空 → 0。
    选择 Containment 而非 Jaccard：素材侧词表短（title+tags），该系数衡量
    "素材词汇有多少出现在场景旁白/意图中"，子集命中（如「夜景」⊂「城市夜景」）
    得高分，贴合"该场景旁白/意图是否与素材标题/标签相关"的排序目标。
    """
    if isinstance(asset, dict):
        title = asset.get("title") or ""
        tags = asset.get("tags") or []
    else:
        title = getattr(asset, "title", "") or ""
        tags = getattr(asset, "tags", None) or []
    scene_tokens = _tokenize_text(
        narration_text, material_intent, " ".join(scene_keywords or [])
    )
    asset_tokens = _tokenize_text(title, " ".join(tags))
    if not scene_tokens or not asset_tokens:
        return 0.0
    overlap = len(scene_tokens & asset_tokens)
    return overlap / min(len(scene_tokens), len(asset_tokens))


def _derive_reselect_query(
    narration_text: str,
    material_intent: str,
    scene_keywords: list[str],
) -> str:
    """C4c 重选补充搜索词：本地抽取，零额外 LLM 往返。

    选择本地抽取而非再调一次 _llm_search_queries：后者与首轮同源（标题/关键词/
    描述），很可能产出相同查询命中相同搜索缓存，无法带来新候选；本地抽取以
    narration_text/material_intent 为新词源（正是首轮低分想要补抓的视觉信息），
    且测试可确定性 mock。
    复用 _tokenize_text：拉丁整词视为高信息词直接入查询；CJK 按单字切分不成
    查询词，回退到原始旁白/素材意图文本（截断 80 字）作为查询。
    """
    tokens = _tokenize_text(
        narration_text, material_intent, " ".join(scene_keywords or [])
    )
    latin = sorted(t for t in tokens if _LATIN_RE.fullmatch(t))
    if latin:
        return " ".join(latin)[:80]
    raw = " ".join(filter(None, [narration_text, material_intent])).strip()
    return raw[:80] or " ".join(scene_keywords or [])[:80]


class _CachedResult:
    """缓存结果的轻量封装，使属性访问与 AssetResult 对象一致。"""
    __slots__ = ("asset", "source_name", "score")
    class _Asset:
        __slots__ = ("id", "title", "url", "local_path", "duration_sec", "tags", "type",
                     "license", "license_url", "author", "source_url", "resolution")
        def __init__(self, d: dict):
            self.id = d["asset_id"]
            self.title = d.get("title", "")
            self.url = d.get("url", "")
            self.local_path = d.get("local_path", "")
            self.duration_sec = d.get("duration_sec", 0)
            self.tags = d.get("tags", [])
            self.type = d.get("type", "")
            # license 与对象面对齐（缓存命中/未命中打分行为一致）
            self.license = d.get("license", "")
            # P2-29: 缓存命中路径保留授权四字段（缺失曾导致署名缺失）
            self.license_url = d.get("license_url", "")
            self.author = d.get("author", "")
            self.source_url = d.get("source_url", "")
            self.resolution = d.get("resolution", "")
    def __init__(self, d: dict):
        self.asset = self._Asset(d)
        self.source_name = d.get("source_name", "")
        self.score = d.get("score", 0.0)


# 轮 84（数码评测专项）：品类定向检索提示——搜索词 prompt 此前品类无关，
# 评测类的"产品特写/参数图/跑分对比"镜头意图传不到检索层
_CATEGORY_SEARCH_HINTS: dict[str, str] = {
    "digital_review": (
        "- 数码评测类：优先搜索产品特写（如'智能手机特写''笔记本开箱'）、"
        "参数/数据图表（如'跑分对比图''参数表格'）、使用场景实拍；"
        "涉及具体型号时图库通常无解，改搜同类产品的通用特写\n"
    ),
    "knowledge_longform": (
        "- 知识讲解类：优先搜索与讲解概念对应的具象画面（实验室/城市/历史影像/自然现象），"
        "抽象概念用隐喻画面表达\n"
    ),
}


def _category_search_hint(category_plugin_id: str) -> str:
    """选片规范：优先类型声明（declares.search_hint），其次 material 阶段槽位，最后旧字典。

    V1：material 是 10 槽位里唯一**没有 LLM 消费者**的阶段（选片走检索），所以它的
    自然语言规范在这里落到检索式上——否则该槽位就是"写了没人读"的死配置。
    """
    from clipwright.services.type_spec_runtime import search_hint
    from clipwright.services.type_prompts import first_line

    legacy = _CATEGORY_SEARCH_HINTS.get(category_plugin_id or "", "")
    declared = search_hint(category_plugin_id, legacy)
    if declared:
        return declared
    return first_line(category_plugin_id or "", "material") or legacy


#: 需要"按句落位"的类型（MV/PV）；也可用 ``extra_params.mv_placement`` 显式开启。
_MV_PLACEMENT_CATEGORIES = frozenset({"lyric_mv", "mv", "pv", "music_video"})


def _placement_enabled(context: Any) -> bool:
    extra = getattr(context, "extra_params", {}) or {}
    if extra.get("mv_placement"):
        return True
    return str(getattr(context, "category_plugin_id", "") or "") in _MV_PLACEMENT_CATEGORIES


async def _llm_search_queries_batch(
    scenes: list[dict[str, Any]],
    pipeline_id: str = "",
    persona_style: str = "",
    brief_hint: str = "",
    category_hint: str = "",
) -> list[list[str]] | None:
    """一次 LLM 调用为全部场景生成搜索词（省 N-1 次 LLM 往返）。

    返回顺序与 scenes 对齐的查询词列表；失败/解析不出时返回 None，
    由调用方回退到逐场景生成。
    """
    from clipwright.services.llm import LLMService

    style_hint = f"\n- 优先匹配风格: {persona_style}" if persona_style else ""
    brief_hint_text = f"\n- 简报素材要求: {brief_hint}" if brief_hint else ""

    scene_lines = []
    for i, scene in enumerate(scenes):
        title = scene.get("title", "")
        keywords = ", ".join(scene.get("keywords", []) or [])
        desc = (scene.get("description", "") or "")[:120]
        scene_lines.append(f"[{i + 1}] 标题: {title} | 关键词: {keywords} | 描述: {desc}")

    prompt = safe_builder("build_material_queries_batch_prompt")(
        scene_lines, category_hint=category_hint,
        persona_style=persona_style, brief_hint=brief_hint,
    )

    llm = LLMService()
    try:
        resp = await asyncio.wait_for(llm.ask(prompt, use_flash=True), timeout=900)
        if not (resp.success and resp.content):
            return None
        result: list[list[str]] = [[] for _ in scenes]
        for line in resp.content.strip().splitlines():
            m = re.match(r"^\s*场景?\s*(\d+)\s*[:：]\s*(.+)$", line)
            if not m:
                continue
            idx = int(m.group(1)) - 1
            if 0 <= idx < len(scenes):
                queries = [q.strip() for q in re.split(r"[、,，/|]", m.group(2)) if q.strip()][:5]
                if queries:
                    result[idx] = queries
        if any(result):
            if pipeline_id:
                add_event(pipeline_id, "material", "llm", f"LLM 搜索词批量生成: {len(scenes)} 场景")
            logger.info("MaterialAgent: LLM 批量搜索词=%s", result)
            return result
    except asyncio.TimeoutError:
        logger.warning("MaterialAgent: LLM 批量搜索词生成超时")
    except Exception as e:
        logger.warning("MaterialAgent: LLM 批量搜索词失败: %s", e)
    return None


async def _llm_search_queries(
    scene_title: str,
    keywords: list[str],
    description: str,
    pipeline_id: str = "",
    persona_style: str = "",
    brief_hint: str = "",
) -> list[str]:
    """调用 LLM 生成具体视觉搜索词（考虑 Persona 风格 + 简报素材偏好）。"""
    from clipwright.services.llm import LLMService

    style_hint = f"\n- 优先匹配风格: {persona_style}" if persona_style else ""
    brief_hint_text = f"\n- 简报素材要求: {brief_hint}" if brief_hint else ""

    prompt = safe_builder("build_material_queries_prompt")(
        scene_title, keywords, description,
        persona_style=persona_style, brief_hint=brief_hint,
    )
    if pipeline_id:
        add_event(pipeline_id, "material", "llm", f"LLM 搜索词生成: {scene_title}")

    from clipwright.plugins.prompt_registry import PluginPromptRegistry
    plugin_prompts = PluginPromptRegistry.get_for_agent("material")
    if plugin_prompts:
        prompt += _hdr("PROMPT_PLUGIN_EXT_HEADER") + "\n\n".join(plugin_prompts)

    llm = LLMService()
    try:
        import asyncio
        # 搜索词生成是简单任务 → 使用 flash 轻量模型
        resp = await asyncio.wait_for(llm.ask(prompt, use_flash=True), timeout=900)
        if resp.success and resp.content:
            queries = [q.strip() for q in resp.content.strip().split("\n") if q.strip()][:5]
            if pipeline_id:
                add_event(pipeline_id, "material", "llm_result", f"搜索词: {queries}")
            logger.info("MaterialAgent: LLM 搜索词=%s", queries)
            return queries
    except asyncio.TimeoutError:
        logger.warning("MaterialAgent: LLM 搜索词生成超时")
    except Exception as e:
        logger.warning("MaterialAgent: LLM 搜索词失败: %s", e)

    # 降级：直接用场景标题+关键词
    fallback = [scene_title] + keywords[:2]
    logger.info("MaterialAgent: 降级搜索词=%s", fallback)
    return fallback


def _has_cjk(text: str) -> bool:
    """是否含中日韩字符（判断查询是否需要翻译成英文）。"""
    return any("\u4e00" <= ch <= "\u9fff" for ch in str(text or ""))


async def _to_english_queries(queries: list[str], *, pipeline_id: str = "") -> list[str]:
    """把中文检索词翻成英文（图库是英文索引，中文命中为 0）。

    有界：单次 flash LLM 调用；失败返回 []（调用方保持原行为）。
    """
    import re as _re

    text = " / ".join(str(q) for q in queries if str(q).strip())[:1200]
    if not text:
        return []
    prompt = safe_builder("build_material_english_prompt")(text)
    try:
        resp = await asyncio.wait_for(LLMService().ask(prompt, use_flash=True), timeout=120)
        raw = str(getattr(resp, "content", "") or "").strip()
        if not raw:
            return []
        parts = [p.strip() for p in _re.split(r"[/\n、]", raw) if p.strip()]
        out = [p for p in parts if not _has_cjk(p)][:10]
        if pipeline_id:
            add_event(pipeline_id, "material", "llm_result", f"英文检索词: {out}")
        return out
    except Exception as exc:  # noqa: BLE001 — 翻译失败不阻断选材
        logger.warning("MaterialAgent: 检索词英译失败（保持原查询）: %s", exc)
        return []


async def _validate_video_frame(r: Any, expected_text: str) -> float:
    """校验单个素材候选是否匹配场景，返回 0-1 分。

    合并双契约（按入参形态分派）：
    - r 为素材对象（本地线：MaterialAsset / 搜索结果）→ 本地语义：
      无可访问 URL → 0.0；frame_validator 全黑帧 → 0.0；
      工具失败/无分数 → 标题+tags 与 expected_text 的 token/F1 启发式。
    - r 为 URL 字符串（远程线调用约定）→ 远程语义：
      无 URL → 0.5；全黑帧 → 0.0；超时 → 0.3；失败 → 0.0。
    """
    title, tags, video_url = "", [], ""
    if isinstance(r, str):
        video_url = r
    else:
        title, tags, video_url = _asset_parts(r)

    if not video_url:
        # 本地线：对象形态无可访问 URL → 0.0（不作为最优候选）
        if not isinstance(r, str):
            return 0.0
        return 0.5

    return await _validate_video_frame_inner(r, video_url, title, tags, expected_text)


async def _validate_video_frame_inner(
    r: Any, video_url: str, title: str, tags: list, expected_text: str,
) -> float:
    # 能力动态解析：任何声明 capability="frame_check" 的工具（含插件）都可接管，
    # 没有插件时落到内置 frame_validator；两者都没有才走启发式。
    from clipwright.tool.capabilities import resolve as _resolve_capability
    try:
        tool = _resolve_capability("frame_check")
        if tool is None:
            if isinstance(r, str):
                return 0.5
            return _heuristic_title_match_score(title, tags, expected_text)
        result = await asyncio.wait_for(
            tool.execute(video_url=video_url, expected_text=expected_text),
            timeout=15,
        )
        output = result.output or {}
        if output.get("is_blank"):
            logger.debug("MaterialAgent: 跳过全黑帧 %s", video_url[:40])
            return 0.0
        # 轮 88（P0 修复：选片近似随机）：活版 frame_validator 的 match_score
        # 是「帧健康占比」（无黑帧/过曝样本比例，健康视频恒 1.0），不是语义
        # 相关度——旧实现直接把它当候选分返回，健康视频一律满分，标题相关性
        # 兜底被完全绕过。现在语义启发式为分、帧健康为乘数。
        _sem = _heuristic_title_match_score(title, tags, expected_text)
        _health = output.get("match_score")
        if isinstance(_health, (int, float)):
            return round(_sem * max(0.0, min(1.0, float(_health))), 3)
        return round(_sem, 3)
    except asyncio.TimeoutError:
        logger.debug("MaterialAgent: 帧验证超时 %s", video_url[:40])
        if isinstance(r, str):
            return 0.3
    except Exception as e:
        logger.debug("MaterialAgent: 帧验证失败 %s: %s", video_url[:40], e)
        if isinstance(r, str):
            return 0.0
    if isinstance(r, str):
        return 0.5
    return _heuristic_title_match_score(title, tags, expected_text)


def _search_cache_key(
    query: str,
    source_ids: list[str] | None,
    *,
    project_id: str = "",
    policy_digest: str = "",
    top_k: int = 5,
    index_version: int = 0,
    local_only: bool = False,
) -> str:
    raw = json.dumps(
        {
            "query": query,
            "source_ids": sorted(source_ids) if source_ids is not None else None,
            "project_id": project_id,
            "policy_digest": policy_digest,
            "top_k": int(top_k),
            "index_version": int(index_version),
            "local_only": bool(local_only),
        },
        ensure_ascii=False,
        sort_keys=True,
    )
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:32]


async def _search_with_cache(
    query: str,
    top_k: int = 5,
    source_ids: list[str] | None = None,
    *,
    project_id: str = "",
    policy_digest: str = "",
    index_version: int = 0,
    local_only: bool = False,
) -> list[Any]:
    """带策略隔离缓存的素材搜索（B12 + M1-03: TTL + LRU + 项目/策略键）。"""
    global _search_cache
    import time as _time
    key = _search_cache_key(
        query,
        source_ids,
        project_id=project_id,
        policy_digest=policy_digest,
        top_k=top_k,
        index_version=index_version,
        local_only=local_only,
    )
    entry = _search_cache.get(key)
    if entry is not None:
        ts, data = entry
        if _time.time() - ts <= _SEARCH_CACHE_TTL_SEC:
            logger.debug("MaterialAgent: 缓存命中 %s", query[:30])
            return [_CachedResult(d) for d in data]
        _search_cache.pop(key, None)  # TTL 过期

    # 暗区补齐（PRD modern-agent-review M2）：素材源检索不走 call_tool，
    # 以前只有缓存与 logger。记成内部操作（含耗时/结果数），随阶段轨迹上报。
    from clipwright.services import agent_context as _ctx

    with _ctx.operation(f"material_search:{','.join(source_ids or ['all'])[:40]}",
                        source="internal") as _op:
        try:
            results = await MaterialRegistry.search(
                query=query,
                top_k_per_source=top_k,
                source_ids=source_ids,
                local_only=local_only,
            )
        except Exception as exc:  # noqa: BLE001 — 源失败是降级，不是阶段异常
            from clipwright.services.degradation import note_degradation

            note_degradation(
                "material_search_unavailable",
                detail=f"{type(exc).__name__}: {str(exc)[:200]}",
                scope="stage:material",
                impact="本次查询没有候选，相关场景可能退化为文字占位",
            )
            _op["detail"] = f"搜索失败（{type(exc).__name__}）"
            return []
        _op["detail"] = f"{len(results)} 条结果（query={query[:40]}）"
    # 场景候选排除音频——BGM 由 AudioAgent 独立链路检索；音频混入
    # 视频场景候选会被 video_trim 拒绝，烧掉候选位并把场景挤成占位
    results = [
        r for r in results
        if str(getattr(r.asset, "type", "")) != "audio"
    ]
    # 轮 81：空结果不写缓存——「真无结果」与「源失败/限流」不可区分，
    # 负缓存会把一次 429/网络抖动放大成 TTL 内同查询全部空候选
    if not results:
        return results
    # 只缓存 AssetResult 对象的外部表示
    cached = []
    for r in results:
        cached.append({
            "asset_id": r.asset.id,
            "title": r.asset.title,
            "url": r.asset.url,
            "local_path": r.asset.local_path,
            "duration_sec": r.asset.duration_sec,
            "tags": r.asset.tags,
            "type": getattr(r.asset, "type", ""),
            "license": getattr(r.asset, "license", ""),
            # 轮 82（版权链）：缓存命中路径同样保留授权字段
            "license_url": getattr(r.asset, "license_url", ""),
            "author": getattr(r.asset, "author", ""),
            "source_url": getattr(r.asset, "source_url", ""),
            "resolution": getattr(r.asset, "resolution", ""),
            "source_name": r.source_name,
            "score": r.score,
        })

    if len(_search_cache) >= _SEARCH_CACHE_MAX:
        # LRU——淘汰最旧条目（原实现满后静默拒绝写入）
        oldest = min(_search_cache.items(), key=lambda kv: kv[1][0])
        _search_cache.pop(oldest[0], None)
    _search_cache[key] = (_time.time(), cached)
    return results




# ── 合并：本地线纯函数 helper（本地测试与评分兜底依赖）——
# 与远程线的 _text_relevance_score/_derive_reselect_query 并存，互不调用。

_CJK_CHAR_RE = re.compile(r"[\u4e00-\u9fff]")


_LATIN_TOKEN_RE = re.compile(r"[a-z0-9]+")


_VISION_SCORE_CACHE: dict[str, float] = {}


_VISION_SCORE_CACHE_MAX = 512


_MAX_VALIDATION_ATTEMPTS = 6


_VALIDATION_THRESHOLD = 0.35

# 启发式分词：拉丁词 + CJK 字符


def _text_tokens(text: str) -> set[str]:
    """将文本切分为可比较的 token 集合：拉丁词 + CJK 相邻字符二元组。

    中文无空格分词，用相邻字符二元组（bigram）可避免单字误匹配
    （如「城市夜景」与「风景」共享「景」但不共享二元组）。
    """
    latin = set(_LATIN_TOKEN_RE.findall(text.lower()))
    chars = _CJK_CHAR_RE.findall(text)
    if len(chars) >= 2:
        bigrams = {chars[i] + chars[i + 1] for i in range(len(chars) - 1)}
    else:
        bigrams = set(chars)
    return latin | bigrams


def _heuristic_title_match_score(
    title: str, tags: list[str], expected_text: str
) -> float:
    """标题/标签 vs 场景文本的启发式匹配分 (0-1)。

    评分方法：
    - 分词：拉丁文按单词切分；中文按相邻字符二元组（bigram）切分。
    - 用 F1（调和平均）衡量素材 title+tags 与场景文本的 token 重叠：
      - 完全无关（无重叠 token）→ 0.0
      - 场景 token 被充分覆盖 → 接近 1.0
    - 空素材文本 → 0.0（无法判断，不选为最优）
    - 空场景文本 → 0.5（中性分）
    """
    expected_tokens = _text_tokens(expected_text)
    if not expected_tokens:
        return 0.5
    asset_text = " ".join([title or ""] + list(tags or []))
    asset_tokens = _text_tokens(asset_text)
    if not asset_tokens:
        return 0.0
    overlap = len(expected_tokens & asset_tokens)
    if overlap == 0:
        return 0.0
    precision = overlap / len(asset_tokens)
    recall = overlap / len(expected_tokens)
    denom = precision + recall
    f1 = (2 * precision * recall / denom) if denom > 0 else 0.0
    return min(1.0, f1)


def _asset_parts(asset: Any) -> tuple[str, list[str], str]:
    """提取候选素材的 (title, tags, url)，兼容 Asset 对象 / 搜索结果包装 / dict。"""
    if hasattr(asset, "asset"):
        asset = asset.asset
    if hasattr(asset, "title"):
        return (
            asset.title or "",
            list(asset.tags or []),
            asset.url or asset.local_path or "",
        )
    return (
        asset.get("title", ""),
        list(asset.get("tags", []) or []),
        asset.get("url", "") or asset.get("local_path", ""),
    )


def _split_search_queries(queries: list[str]) -> list[str]:
    """把 LLM 生成的长句/多词搜索词切分为 2-6 字短关键词组合（后处理兜底）。

    - 按 [、,，/|] 与空白切分，过滤空串与单字；
    - 含 CJK 且 >8 字的长短语按 2/3 字滑窗拆成子查询（保留『黑板』『粉笔』等短关键词）；
    - 已是短词 / 空列表 → 原样返回 / 空列表，不崩。
    """
    parts: list[str] = []
    for q in queries or []:
        for seg in re.split(r"[、,，/|；;]+", q):
            for piece in seg.split():
                t = piece.strip()
                if not t or len(t) == 1:
                    continue
                if len(t) > 8 and _CJK_CHAR_RE.search(t):
                    # 长 CJK 短语 → 2/3 字滑窗子查询
                    for size in (3, 2):
                        for i in range(len(t) - size + 1):
                            parts.append(t[i:i + size])
                else:
                    parts.append(t)
    # 去重保序
    seen: set[str] = set()
    out: list[str] = []
    for p in parts:
        if p not in seen:
            seen.add(p)
            out.append(p)
    return out


def clear_material_vision_cache() -> None:
    """清空素材视觉校验缓存（测试/重置用）。"""
    _VISION_SCORE_CACHE.clear()

# 素材校验有界寻源：单场景最多尝试轮数 + 触发重试的最低分数阈值
# （原 2 次重试在素材源命中不佳时过早放弃，改为 6 轮持续寻源）




def orientation_from_brief(
    brief: dict | None, extra_params: dict | None = None,
) -> str:
    """素材方向：显式 extra 优先，其次按 brief.asset_ratio 推导（竖屏比例→portrait）。"""
    explicit = str((extra_params or {}).get("orientation") or "").strip()
    if explicit in ("portrait", "landscape"):
        return explicit
    ratio = str((brief or {}).get("asset_ratio") or "").replace(" ", "")
    return "portrait" if ratio in ("9:16", "3:4", "4:5") else "landscape"


class MaterialAgent(BaseAgent[MaterialInput, MaterialOutput]):
    """素材 Agent：根据脚本骨架语义检索匹配素材，插件工具由插件侧 `supported_agents` 反向声明接入。"""

    agent_name = "material_agent"
    #: 仅列引擎层内置工具；插件工具（如 image_generate / web_images / media_router）由插件侧声明 `supported_agents` 动态并入。
    tool_whitelist: tuple[str, ...] = ()

    @staticmethod
    def _extract_persona_style(persona_config: dict) -> str:
        """从 Persona 配置提取视觉风格关键词（用于搜索和评分）。"""
        visual = persona_config.get("visual", {}) or {}
        identity = persona_config.get("identity", {}) or {}

        parts = []
        tone = identity.get("tone", "")
        palette = visual.get("palette", "")
        anim = visual.get("animation_styles", {}) or {}

        if tone:
            parts.append(tone.replace("_", " "))
        if palette:
            parts.append(palette.replace("_", " "))
        if isinstance(anim, dict) and anim.get("text_intro"):
            style = anim["text_intro"].replace("_", " ")
            parts.append(style)

        return ", ".join(parts) if parts else ""

    def _persona_style_score(
        self, asset_obj, tags: list[str], persona_style: str, persona_config: dict
    ) -> float:
        """根据素材标签与 Persona 风格的匹配度打分。"""
        if not persona_style:
            return 0.5

        score = 0.5

        # 检查素材标签是否匹配 Persona 风格
        style_keywords = persona_style.lower().split(", ")
        asset_str = " ".join((tags or [])).lower()

        matches = sum(1 for kw in style_keywords if kw in asset_str)
        if matches > 0:
            score = min(1.0, 0.5 + matches * 0.15)

        # 检查调色板偏好
        palette = (persona_config.get("visual", {}) or {}).get("palette", "")
        if palette and palette.lower().replace("_", " ") in asset_str:
            score = min(1.0, score + 0.2)

        return score

    async def _validate_via_vision_llm(
        self,
        asset: Any,
        scene_title: str,
        scene_keywords: list[str],
        scene_description: str,
        narration_text: str = "",
        material_intent: str = "",
        frame_count: int = 3,
    ) -> float:
        """使用视觉 LLM 分析候选素材帧内容，返回语义匹配分 (0-1)。

        E10 合并：URL→score 缓存——同素材多场景复用省多模态调用；
        仅缓存成功分数，失败/异常不写缓存。"""
        url = ""
        if hasattr(asset, "asset"):
            url = getattr(asset.asset, "url", "") or getattr(asset.asset, "local_path", "")
        elif hasattr(asset, "url"):
            url = getattr(asset, "url", "") or getattr(asset, "local_path", "")
        elif isinstance(asset, dict):
            url = asset.get("url", "") or asset.get("local_path", "")
        if url and url in _VISION_SCORE_CACHE:
            return _VISION_SCORE_CACHE[url]
        try:
            # 能力动态解析：插件可用 capability="vision_score" 接管视觉打分，
            # 缺实现时返回 NOT_FOUND，下面的 output 兜底保持旧行为。
            from clipwright.tool.capabilities import resolve as _resolve_capability
            from clipwright.tool.registry import ToolRegistry as _ToolRegistry

            _vision_tool = _resolve_capability("vision_score")
            if _vision_tool is None:
                return 0.5
            # 走 BaseAgent.call_tool 而不是直连注册表：视觉打分是 material 阶段最贵、
            # 最容易超时的调用，必须进轨迹与事件流（主 agent 要能看见"这一场打了多久、
            # 失败几次"），否则又变成子 agent 偷偷干活（E2E 2026-10-29 裁定）。
            result = await self.call_tool(
                "vision_score",
                prefer=(_vision_tool.name,),
                asset=asset,
                scene_context={
                    "title": scene_title,
                    "keywords": scene_keywords,
                    "description": scene_description,
                    "narration_text": narration_text,
                    "material_intent": material_intent,
                },
                frame_count=frame_count,
            )
            output = result.output or {}
            score = output.get("score", 0.5)
            extraction_method = output.get("extraction_method", "unknown")
            frames = output.get("frames_analyzed", 0)
            logger.info(
                "MaterialAgent: [视觉LLM] scene=%s score=%.3f method=%s frames=%d",
                scene_title, score, extraction_method, frames,
            )
            score = float(score)
            if url:
                if len(_VISION_SCORE_CACHE) >= _VISION_SCORE_CACHE_MAX:
                    _VISION_SCORE_CACHE.pop(next(iter(_VISION_SCORE_CACHE)))
                _VISION_SCORE_CACHE[url] = score
            return score
        except Exception as e:
            logger.debug("MaterialAgent: 视觉LLM验证失败，降级: %s", e)
            return 0.5

    async def execute(
        self, input_data: MaterialInput, context: AgentContext
    ) -> MaterialOutput:
        try:
            scenes = input_data.script_skeleton.get("scenes", [])
            has_sources = len(MaterialRegistry.list()) > 0
            logger.info("MaterialAgent: %d 个场景, %d 个素材源", len(scenes), len(MaterialRegistry.list()))

            # ── 提取 Persona 视觉风格偏好 ──
            persona_style_keywords = self._extract_persona_style(input_data.persona_config)

            # ── 提取简报素材要求（类型/来源/偏好）──
            brief_material_hint = ""
            try:
                brief = input_data.creative_brief or {}
                mat_req = brief.get("material_requirements") or {}
                if isinstance(mat_req, dict):
                    parts = []
                    for k, label in (("type", "类型"), ("source", "来源"), ("preference", "偏好"), ("timeliness", "时效性")):
                        v = mat_req.get(k)
                        if v:
                            parts.append(f"{label}: {v}")
                    brief_material_hint = "；".join(parts)
            except Exception:
                pass

            if not scenes:
                # D7（PRD §19.5）：scenes 为空是**上游没给**，不是"素材阶段完成"。
                # 旧实现返回 PASS + 空候选，于是 editor 成为第一个失败点且归因 unknown。
                from clipwright.schema.agent import FailureReport, Need

                _reason = "分镜场景为空：structure 没有产出可用 scenes"
                return MaterialOutput(
                    decision=AgentDecision.FAIL,
                    error=_reason,
                    needs=[Need(field="scenes", from_stage="structure",
                                why="素材匹配需要场景（title/description/时长）")],
                    failure=FailureReport(
                        category="input_insufficient",
                        blocking_point=_reason[:200],
                        retryable="needs_upstream",
                        evidence=[{"kind": "empty_scenes", "text": "scenes=[]"}],
                    ),
                    candidate_clips=[],
                    material_notes=["无场景，无法匹配素材"],
                )

            from clipwright.schema.content import INDEX_VERSION as _IDX_VER
            from clipwright.services import content_query as _cq
            from clipwright.services.material_retrieval import (
                build_scope_policy,
                extract_material_needs,
                extract_material_needs_with_llm,
            )

            retrieval_mode = str(
                (context.extra_params or {}).get("material_retrieval_mode")
                or getattr(settings, "material_retrieval_mode", "off")
                or "off"
            ).strip().lower()
            if retrieval_mode not in ("off", "shadow", "on"):
                retrieval_mode = "off"

            scope_policy = build_scope_policy(
                getattr(input_data, "scope_policy", None),
                context.extra_params,
                input_data.creative_brief,
            )
            project_indexes = (
                _cq.load_indexes(scope_policy.project_id or None, policy=scope_policy)
                if (scope_policy.project_id or scope_policy.allowed_project_ids)
                else []
            )
            has_images = bool(getattr(input_data, "image_assets", None))

            if not has_sources and not project_indexes and not has_images:
                logger.warning("MaterialAgent: 无注册素材源，将使用文字占位")
                return MaterialOutput(
                    decision=AgentDecision.PASS,
                    # 无素材源仍然是"完成"（文字占位是合法产物），
                    # 但必须**显式登记降级**，让上层能区分"素材为空"与"素材正常"。
                    degradations=[{
                        "kind": "material_placeholder",
                        "detail": "无注册素材源，所有场景使用文字占位",
                        "scope": "global",
                        "impact": "成片以文字/纯色占位，画面质量显著下降",
                    }],
                    candidate_clips=[{
                        "scene_index": i,
                        "scene_title": scene.get("title", ""),
                        "suggested_assets": [],
                        "score": 0.0,
                        "note": "无注册素材源，将使用文字占位",
                    } for i, scene in enumerate(scenes)],
                    material_gaps=[{
                        "schema_version": 1,
                        "need_id": f"need_scene_{i}",
                        "scene_ids": [str(scene.get("scene_id") or f"scene_{i}")],
                        "missing_action": str(scene.get("title") or ""),
                        "reason": "source_unavailable",
                        "stage": "material",
                        "next_actions": ["upload_project_material", "enable_material_source"],
                    } for i, scene in enumerate(scenes)],
                    material_notes=["无注册素材源，所有场景使用文字占位"],
                )

            source_ids = scope_policy.allowed_source_ids
            if not scope_policy.allow_external_sources:
                # 仅项目或仅本地模式：如果用户没显式给源列表，仅允许本地源；若已给列表，再滤除远端源
                local_ids = [
                    s["id"] for s in MaterialRegistry.list()
                    if MaterialRegistry.get(s["id"]) is not None
                    and MaterialRegistry.is_local_source(MaterialRegistry.get(s["id"]))  # type: ignore[arg-type]
                ]
                if source_ids is None:
                    source_ids = local_ids
                else:
                    source_ids = [sid for sid in source_ids if sid in set(local_ids)]

            # orientation 此前只有读取点。来源：显式 extra → brief.asset_ratio（9:16 竖屏）
            pref_orientation = orientation_from_brief(
                input_data.creative_brief, context.extra_params
            )

            # ── 视觉 LLM 分析开关 ──
            # 显式插件配置优先；未显式配置时，LLM 已配置（含 Ollama base_url）则默认开启；
            # 仅本地处理模式下严禁外发云端视觉/查询
            plugin_config = input_data.material_plugin_config or {}
            use_vision_llm = (
                False if scope_policy.local_only
                else bool(plugin_config.get("enable_visual_llm", _llm_configured()))
            )
            vision_frame_count = int(plugin_config.get("visual_llm_frame_count", 3))
            llm_needs_meta: dict[str, Any] = {"used_llm": False, "mode": retrieval_mode}
            if retrieval_mode in ("on", "shadow") and _llm_configured() and not scope_policy.local_only:
                scene_needs, llm_needs_meta = await extract_material_needs_with_llm(
                    scenes,
                    project_indexes=project_indexes,
                    scope_policy=scope_policy,
                    creative_brief=input_data.creative_brief,
                    llm=getattr(self, "_llm", None),
                )
            else:
                scene_needs = extract_material_needs(
                    scenes,
                    scope_policy=scope_policy,
                    creative_brief=input_data.creative_brief,
                )

            candidate_clips = []

            # ── 断点续跑：复用已有候选，只处理没有候选/上次占位的场景 ──
            _resume = input_data.resume_checkpoint or {}
            _reuse: dict[int, dict[str, Any]] = {}
            for _clip in (_resume.get("partial_outputs") or []):
                if not isinstance(_clip, dict):
                    continue
                try:
                    _idx = int(_clip.get("scene_index"))
                except (TypeError, ValueError):
                    continue
                if _clip.get("suggested_assets"):
                    _reuse[_idx] = _clip
            _pending_indices = [i for i in range(len(scenes)) if i not in _reuse]
            _pending_scenes = [scenes[i] for i in _pending_indices]

            # ── 并行处理场景 ──
            # 每场景的 LLM 搜索词 + 搜索 + 校验相互独立 → 场景级有界并行（默认 4）
            scene_concurrency = max(1, int(getattr(settings, "material_concurrency", 4)))

            # 尝试一次 LLM 调用为全部待处理场景生成搜索词（省 N-1 次往返）；仅本地模式不外发查询
            batch_queries = (
                await _llm_search_queries_batch(
                    _pending_scenes,
                    pipeline_id=context.pipeline_id,
                    persona_style=" ".join(persona_style_keywords),
                    brief_hint=brief_material_hint,
                    category_hint=_category_search_hint(context.category_plugin_id),
                )
                if (_pending_scenes and not scope_policy.local_only and has_sources)
                else []
            )

            # ── M4-02：任务级 Web 共享候选池（WEB-02..WEB-06）──
            # 仅在允许外部源且注册表存在真实外部源时启用；保留单场逻辑作开关回滚与纯本地兼容。
            web_pool_allocations: dict[int, list[dict[str, Any]]] = {}
            web_pool_snapshot: dict[str, Any] = {}
            _ws_root_str = str((context.extra_params or {}).get("workspace_root") or "").strip()
            _allowed_src_set = set(source_ids) if source_ids is not None else None
            _has_external_sources = any(
                (MaterialRegistry.get(s["id"]) is not None)
                and (not MaterialRegistry.is_local_source(MaterialRegistry.get(s["id"])))  # type: ignore[arg-type]
                and (_allowed_src_set is None or s["id"] in _allowed_src_set)
                for s in MaterialRegistry.list()
            )
            if (
                bool(getattr(settings, "web_pool_enabled", True))
                and scope_policy.allow_external_sources
                and _has_external_sources
                and _pending_indices
            ):
                from clipwright.services.web_material_pool import (
                    WebCandidatePool,
                    build_web_search_plan,
                )

                _full_queries: list[list[str] | None] = [None] * len(scenes)
                for _pos, _orig_i in enumerate(_pending_indices):
                    if batch_queries and _pos < len(batch_queries):
                        _full_queries[_orig_i] = batch_queries[_pos]

                _web_plan = build_web_search_plan(
                    scenes,
                    scene_needs=scene_needs,
                    per_scene_queries=_full_queries,
                    policy=scope_policy,
                    skip_scene_indices=set(_reuse.keys()),
                )
                if _web_plan.get("clusters"):
                    _web_pool = WebCandidatePool(
                        policy=scope_policy,
                        target_orientation=pref_orientation,
                        persona_style=" ".join(persona_style_keywords),
                        budget=_web_plan["budget"],
                        source_ids=source_ids,
                    )
                    await _web_pool.populate_from_plan(_web_plan, media_type="all", top_k=8)
                    if use_vision_llm and scope_policy.allow_cloud_processing:
                        _all_exclusions = [
                            ex for n in scene_needs for ex in (n.exclusions or [])
                        ]
                        await _web_pool.triage_with_preview_grid(
                            scene_intent=brief_material_hint or " ".join(persona_style_keywords),
                            exclusions=_all_exclusions,
                            workspace_root=_ws_root_str or None,
                        )
                    _elig = list(_web_plan.get("eligible_scene_indices") or [])
                    web_pool_allocations = _web_pool.allocate_globally(
                        scenes,
                        eligible_scene_indices=_elig,
                        scene_needs=scene_needs,
                        per_scene_queries=_full_queries,
                    )
                    _refined = await _web_pool.refine_gaps(scenes, web_pool_allocations)
                    if _refined > 0:
                        web_pool_allocations = _web_pool.allocate_globally(
                            scenes,
                            eligible_scene_indices=_elig,
                            scene_needs=scene_needs,
                            per_scene_queries=_full_queries,
                        )
                    web_pool_snapshot = _web_pool.write_snapshot(
                        web_pool_allocations,
                        workspace_root=_ws_root_str or None,
                    )
                    add_event(
                        context.pipeline_id,
                        "material",
                        "info",
                        (
                            f"web_pool_built: candidates={web_pool_snapshot.get('total_candidates', 0)}, "
                            f"queries_used={web_pool_snapshot.get('budget', {}).get('used_total', 0)}, "
                            f"budget_remaining={web_pool_snapshot.get('budget', {}).get('remaining_total', 0)}, "
                            f"circuit_open={web_pool_snapshot.get('circuit_open_sources', [])}"
                        ),
                    )

            sem = asyncio.Semaphore(scene_concurrency)

            async def _process_scene(
                i: int, scene: dict[str, Any], *, _batch_query: list[str] | None = None,
            ) -> dict[str, Any]:
                async with sem:
                    return await self._process_scene(
                        i, scene,
                        persona_style_keywords=persona_style_keywords,
                        brief_material_hint=brief_material_hint,
                        source_ids=source_ids,
                        pref_orientation=pref_orientation,
                        use_vision_llm=use_vision_llm,
                        vision_frame_count=vision_frame_count,
                        input_data=input_data,
                        pipeline_id=context.pipeline_id,
                        batch_query=_batch_query,
                        scope_policy=scope_policy,
                        project_indexes=project_indexes,
                        scene_need=scene_needs[i] if i < len(scene_needs) else None,
                        index_version=_IDX_VER,
                        retrieval_mode=retrieval_mode,
                        web_pool_assets=(web_pool_allocations.get(i) if web_pool_snapshot else None),
                    )

            results = await asyncio.gather(
                *(
                    _process_scene(
                        i, scenes[i],
                        _batch_query=(batch_queries[pos] if batch_queries else None),
                    )
                    for pos, i in enumerate(_pending_indices)
                ),
                return_exceptions=True,
            )
            # 进度可见（现代 agent 化）：材料阶段是最长的一段（43 场逐场检索 + 视觉 LLM），
            # 主 agent 不该在 15 分钟里什么都看不到——场景级完成度实时进事件流。
            from clipwright.services.agent_context import emit_progress as _emit_progress

            _ok_scenes = sum(1 for r in results if not isinstance(r, Exception) and r is not None)
            _emit_progress(
                f"素材检索完成：{_ok_scenes}/{len(scenes)} 场有候选"
                f"（异常 {sum(1 for r in results if isinstance(r, Exception))} 场）",
                {"stage": "material", "scenes": len(scenes), "ok": _ok_scenes},
            )
            # 单场景异常降级为空候选占位，不让整 Agent 失败（修复续跑下标映射）
            candidate_clips = []
            material_gaps: list[dict[str, Any]] = []
            for pos, r in enumerate(results):
                orig_i = _pending_indices[pos] if pos < len(_pending_indices) else pos
                if isinstance(r, Exception):
                    logger.warning("MaterialAgent: 场景[%d] 处理异常（降级占位）: %s", orig_i, r)
                    add_event(context.pipeline_id, "material", "warning",
                              f"场景[{orig_i}] 素材搜索异常，降级文字占位: {str(r)[:120]}")
                    candidate_clips.append({
                        "scene_index": orig_i,
                        "scene_title": scenes[orig_i].get("title", "") if orig_i < len(scenes) else "",
                        "suggested_assets": [],
                        "score": 0.0,
                        "note": f"场景处理异常降级: {str(r)[:80]}",
                    })
                    material_gaps.append({
                        "schema_version": 1,
                        "need_id": f"need_scene_{orig_i}",
                        "scene_ids": [str(scenes[orig_i].get("scene_id") or f"scene_{orig_i}")] if orig_i < len(scenes) else [],
                        "reason": "source_unavailable",
                        "stage": "material",
                        "detail": str(r)[:160],
                    })
                elif r is not None:
                    scene_gaps = r.pop("material_gaps", []) or []
                    material_gaps.extend(g for g in scene_gaps if isinstance(g, dict))
                    candidate_clips.append(r)

            # 复用上次已完成场景的候选；只把本轮待处理场景的结果补进来。
            for _idx, _clip in _reuse.items():
                candidate_clips.append(_clip)
            candidate_clips.sort(key=lambda r: int(r.get("scene_index", 0) or 0))

            notes: list[str] = []
            if use_vision_llm:
                notes.append(f"视觉LLM分析已启用 (每候选 {vision_frame_count} 帧)")
            if web_pool_snapshot:
                _wb = web_pool_snapshot.get("budget") or {}
                notes.append(
                    f"Web 共享候选池：{web_pool_snapshot.get('total_candidates', 0)} 条去重候选，"
                    f"外部请求 {_wb.get('used_total', 0)}/{_wb.get('max_requests_per_task', 40)}，"
                    f"版权链 {len(web_pool_snapshot.get('license_manifest') or [])} 条"
                )
            if _reuse:
                notes.append(f"断点续跑：复用 {len(_reuse)} 场已完成候选，仅重试 {len(_pending_indices)} 场")

            # ── 候选素材**真下载**到工作区（material → edit 的缺口，2026-10-31 用户实测）──
            #
            # 症状：material 交了 43 场 / 187 条候选，`url` 全有、`local_path` 全空，
            # `materials/` 目录是空的；下游 edit 拿着 pexels 远程 URL 去 trim，
            # 于是 41 次空剪、最后按墙钟触闸收尾。
            #
            # 根因：素材源（Pexels/JSON）只给 URL，**没有任何地方把这些 URL 下载下来**，
            # 而 edit 阶段不应该做网络 I/O。所以下载落在 material：选完人就下，
            # 回填 `local_path`；下不动就如实登记降级（含真实原因），别让下游猜。
            download_stats = await self._download_candidates(candidate_clips, context)
            if download_stats.get("attempted"):
                ok_n = int(download_stats.get("ok") or 0)
                tried = int(download_stats.get("attempted") or 0)
                reason = str(download_stats.get("reason") or "")
                notes.append(
                    f"素材下载：成功 {ok_n}/{tried}"
                    + (f"；失败原因：{reason[:120]}" if ok_n < tried else "")
                )
                if ok_n < tried:
                    logger.warning(
                        "MaterialAgent: 素材下载失败 %d/%d（原因：%s）",
                        tried - ok_n, tried, reason[:200],
                    )

            # AI 生图能力补齐（仅走语义能力 `image_generate`，遵守不变量 #11/#19）：
            # 当场景显式指定 ai_image_prompt 或素材库检索/下载后仍无本地文件时，
            # 在有界预算内按需调用插件生图；缺插件/未配源/用户禁止生图时静默跳过。
            ai_img_notes = await self._fill_missing_scenes_with_ai_images(
                candidate_clips,
                scenes,
                input_data=input_data,
                context=context,
                persona_style_keywords=persona_style_keywords,
            )
            if ai_img_notes:
                notes.extend(ai_img_notes)

            # S 轨接线：MV 类型（或显式开启）时，把"每句落到哪个镜头"写回场景并留痕
            placement_stats = None
            if _placement_enabled(context):
                try:
                    placement_stats = annotate_mv_placement(
                        scenes,
                        candidate_clips,
                        bits_per_second=float((context.extra_params or {}).get("bpm") or 0) or None,
                    )
                except Exception as exc:  # noqa: BLE001 - 落位失败不得阻断选材
                    logger.warning("MaterialAgent: 素材落位失败（已跳过）: %s", exc)
                    placement_stats = None
            if placement_stats is not None:
                notes.append(
                    f"素材落位：{placement_stats['covered']}/{placement_stats['total']} 段有依据，"
                    f"缺口 {len(placement_stats['gaps'])}、授权不明 {len(placement_stats['rejected'])}"
                )

            # 场景级 note（如 C4c 重选结果）上浮到全局 material_notes
            for r in candidate_clips:
                notes.extend(r.pop("material_notes", []))

            # 占位如实上报（E2E 2026-10-30 用户裁定）：没有匹配到任何素材的场景，
            # 下游 edit 只能落文字/纯色卡——这是"回退画面"，必须登记成降级，
            # 而不是把 `suggested_assets=[]` 当正常产物交上去（主 agent 只有看见它，
            # 才可能重派 material 把占位换成真实画面）。
            placeholders = [
                (int(r.get("scene_index", i)), str(r.get("scene_title") or ""))
                for i, r in enumerate(candidate_clips)
                if not (r.get("suggested_assets") or [])
            ]
            if placeholders:
                scope_preview = "、".join(f"场景[{idx}]" for idx, _ in placeholders[:6])
                more = f" 等 {len(placeholders)} 场" if len(placeholders) > 6 else ""
                placeholder_degradations = [{
                    "kind": "material_placeholder",
                    "detail": f"{scope_preview}{more}无匹配素材，下游只能用文字/纯色占位",
                    "scope": f"scene:{idx}",
                    "impact": f"「{title[:30]}」该段画面是占位卡，不是实拍素材",
                } for idx, title in placeholders[:12]]
                # 下载失败也要登记：只有 URL 没有本地文件 = edit 拿不到东西剪，
                # 这是与"没有候选"不同的失败，主 agent 需要看见真实原因才能改策略。
                if int(download_stats.get("attempted") or 0) > int(download_stats.get("ok") or 0):
                    placeholder_degradations.append({
                        "kind": "material_download_failed",
                        "detail": (f"素材下载失败 {download_stats.get('attempted')}/"
                                   f"{download_stats.get('ok')}："
                                   f"{str(download_stats.get('reason') or '')[:120]}"),
                        "scope": "stage:material",
                        "impact": "候选只有远程 URL、没有本地文件，edit 无法裁剪真实素材",
                    })
                notes.append(
                    f"占位场景 {len(placeholders)}/{len(candidate_clips)} 个"
                    f"（{'、'.join(str(i) for i, _ in placeholders[:8])}）"
                )
                logger.warning(
                    "MaterialAgent: %d/%d 个场景无匹配素材 → 文字/纯色占位（已登记降级）",
                    len(placeholders), len(candidate_clips),
                )
                if retrieval_mode == "shadow":
                    notes.append(
                        f"素材检索影子记录：mode=shadow llm_needs={llm_needs_meta.get('used_llm', False)}"
                    )
                    _ws_root = str((context.extra_params or {}).get("workspace_root") or "").strip()
                    if _ws_root:
                        try:
                            _shadow_path = Path(_ws_root) / "reports" / "shadow-material.json"
                            _shadow_path.parent.mkdir(parents=True, exist_ok=True)
                            _shadow_path.write_text(
                                json.dumps(
                                    {
                                        "mode": "shadow",
                                        "llm_needs_meta": llm_needs_meta,
                                        "scene_count": len(scenes),
                                        "gap_count": len(material_gaps),
                                        "needs": [n.model_dump(mode="json") for n in scene_needs],
                                    },
                                    ensure_ascii=False,
                                    indent=2,
                                ),
                                encoding="utf-8",
                            )
                        except Exception:  # noqa: BLE001 — 影子落盘失败不影响主流程
                            pass
                self._save_checkpoint(input_data, context, candidate_clips)
                return MaterialOutput(
                    decision=AgentDecision.PASS,
                    degradations=placeholder_degradations,
                    candidate_clips=candidate_clips,
                    material_gaps=material_gaps,
                    material_notes=notes,
                )

            # 没有占位场景、但下载失败同样要报：候选全是远程 URL + 本地无文件时，
            # edit 阶段只会产出空剪（2026-10-31 实测 41 次），主 agent 必须看见真原因。
            download_degradations: list[dict[str, Any]] = []
            if int(download_stats.get("attempted") or 0) > int(download_stats.get("ok") or 0):
                download_degradations.append({
                    "kind": "material_download_failed",
                    "detail": (f"素材下载失败：尝试 {download_stats.get('attempted')}、"
                               f"成功 {download_stats.get('ok')}；"
                               f"{str(download_stats.get('reason') or '')[:120]}"),
                    "scope": "stage:material",
                    "impact": "候选只有远程 URL、没有本地文件，edit 无法裁剪真实素材",
                })
            if retrieval_mode == "shadow":
                notes.append(
                    f"素材检索影子记录：mode=shadow llm_needs={llm_needs_meta.get('used_llm', False)}"
                )
                _ws_root = str((context.extra_params or {}).get("workspace_root") or "").strip()
                if _ws_root:
                    try:
                        _shadow_path = Path(_ws_root) / "reports" / "shadow-material.json"
                        _shadow_path.parent.mkdir(parents=True, exist_ok=True)
                        _shadow_path.write_text(
                            json.dumps(
                                {
                                    "mode": "shadow",
                                    "llm_needs_meta": llm_needs_meta,
                                    "scene_count": len(scenes),
                                    "gap_count": len(material_gaps),
                                    "needs": [n.model_dump(mode="json") for n in scene_needs],
                                },
                                ensure_ascii=False,
                                indent=2,
                            ),
                            encoding="utf-8",
                        )
                    except Exception:  # noqa: BLE001 — 影子落盘失败不影响主流程
                        pass
            self._save_checkpoint(input_data, context, candidate_clips)
            return MaterialOutput(
                decision=AgentDecision.PASS,
                degradations=download_degradations,
                candidate_clips=candidate_clips,
                material_gaps=material_gaps,
                material_notes=notes,
            )

        except Exception as e:
            logger.exception("MaterialAgent 失败: %s", e)
            return self.build_error_output(str(e), MaterialOutput)

    def _save_checkpoint(
        self, input_data: MaterialInput, context: AgentContext,
        candidate_clips: list[dict[str, Any]],
    ) -> None:
        """保存 material 断点；只记录有候选的场景，占位场景留给下次重试。"""
        try:
            root = str((getattr(context, "extra_params", None) or {}).get("workspace_root") or "")
            if not root:
                return
            from clipwright.services import checkpoints as _ckpt
            from clipwright.schema.checkpoint import StageCheckpoint

            partial = [c for c in candidate_clips if c.get("suggested_assets")]
            completed = sorted({
                int(c.get("scene_index")) for c in partial
                if c.get("scene_index") is not None
            })
            failures = [
                {"scene_index": int(c.get("scene_index")),
                 "reason": str(c.get("note") or "no_candidate")[:200]}
                for c in candidate_clips
                if not c.get("suggested_assets") and c.get("scene_index") is not None
            ]
            _ckpt.save(root, StageCheckpoint(
                stage="material",
                task_id=str(getattr(context, "pipeline_id", "") or ""),
                input_digest=(
                    (input_data.resume_checkpoint or {}).get("input_digest")
                    if isinstance(input_data.resume_checkpoint, dict) else ""
                ) or "",
                completed_units=completed,
                partial_outputs=partial,
                failures=failures,
            ))
        except Exception as exc:  # noqa: BLE001 — 检查点失败不阻断出片
            logger.warning("MaterialAgent: 保存断点失败（继续）: %s", exc)

    async def _download_candidates(
        self, candidate_clips: list[dict[str, Any]], context: AgentContext,
    ) -> dict[str, Any]:
        """把每个场景的**首选**候选真下载到工作区，回填 `local_path`。

        三条纪律：
        1. **从 material 下载，不让 edit 做网络 I/O**（edit 的职责是剪，不是抓）；
        2. **有预算**：每阶段最多 `_FETCH_MAX` 个、并发 `_FETCH_CONCURRENCY`，
           不做"43 场 × 每条候选 5 条"的全量下载；
        3. **连续失败就停**：离线环境里每个 URL 都要等超时，连续 `_FETCH_BREAKER`
           个失败说明网络不通——立刻停手并记录真实原因，别把阶段时间烧在等超时上。
        """
        import os

        root = str((getattr(context, "extra_params", None) or {}).get("workspace_root") or "")
        if not root:
            # 没有工作区就不下载（落点无处可去），如实说明
            return {"attempted": 0, "ok": 0, "reason": "no workspace_root"}
        try:
            from clipwright.services import web_assets
        except Exception as exc:  # noqa: BLE001 — 下载器不可用不阻断选材
            logger.warning("MaterialAgent: 素材下载器不可用（跳过下载）: %s", exc)
            return {"attempted": 0, "ok": 0, "reason": f"downloader unavailable: {exc}"}

        max_items = int(os.environ.get("CLIPWRIGHT_MATERIAL_FETCH_MAX", "48"))
        concurrency = int(os.environ.get("CLIPWRIGHT_MATERIAL_FETCH_CONCURRENCY", "3"))
        breaker_after = int(os.environ.get("CLIPWRIGHT_MATERIAL_FETCH_BREAKER", "5"))
        # 单文件上限：素材站的"原始尺寸"直链常见 20–40MB，20MB 的默认上限会把它们全挡掉
        max_bytes = int(os.environ.get("CLIPWRIGHT_MATERIAL_FETCH_MAX_BYTES", str(60 * 1024 * 1024)))

        from clipwright.services.web_material_pool import verify_downloaded_media

        targets: list[tuple[dict[str, Any], list[dict[str, Any]]]] = []
        skipped_images = 0
        _VIDEO_EXT = (".mp4", ".webm", ".mov", ".m4v")
        for clip in candidate_clips:
            suggested = [a for a in (clip.get("suggested_assets") or []) if isinstance(a, dict)]
            if not suggested:
                continue
            # 若首选已有有效本地路径，跳过下载
            if str(suggested[0].get("local_path") or "").strip():
                continue
            # 收集该场景可下载的视频候选链（首选 + 最多 2 个备选，用于坏文件自动回退）
            video_chain: list[dict[str, Any]] = []
            for asset in suggested[:3]:
                if str(asset.get("local_path") or "").strip():
                    continue
                url = str(asset.get("url") or "")
                if not url.startswith(("http://", "https://")):
                    continue
                kind = str(asset.get("type") or "")
                is_video = kind == "video" or url.split("?")[0].lower().endswith(_VIDEO_EXT)
                if not is_video:
                    if asset is suggested[0]:
                        skipped_images += 1
                    continue
                video_chain.append(asset)
            if video_chain:
                targets.append((clip, video_chain))
        if not targets:
            return {"attempted": 0, "ok": 0, "reason": "", "skipped_images": skipped_images}
        targets = targets[:max_items]

        stats: dict[str, Any] = {
            "attempted": 0, "ok": 0, "fallback_used": 0,
            "reason": "", "skipped_images": skipped_images,
        }
        stop = {"value": False}
        consecutive_fail = {"n": 0}
        lock = asyncio.Lock()
        sem = asyncio.Semaphore(max(1, concurrency))

        async def _download_and_verify(asset: dict[str, Any]) -> tuple[bool, Any, dict[str, Any], str]:
            res = None
            err = ""
            for attempt in range(2):
                try:
                    res = await web_assets.fetch_and_store(
                        str(asset.get("url") or ""),
                        root=root,
                        title=str(asset.get("title") or ""),
                        skip_robots=True,
                        max_bytes=max_bytes,
                    )
                except Exception as exc:  # noqa: BLE001 — 单条失败如实计
                    res = None
                    err = f"{type(exc).__name__}: {exc}"[:200]
                else:
                    err = "" if getattr(res, "ok", False) else str(getattr(res, "error", "") or "")
                if res is not None and getattr(res, "ok", False):
                    break
                if attempt == 0:
                    await asyncio.sleep(0.8)
            if res is None or not getattr(res, "ok", False):
                return False, res, {}, err or "download failed"

            lp = str(getattr(res, "local_path", "") or "")
            # 下载后实文件核验（WEB-05）：测试里若 mock fetch_and_store 未写实体文件则沿用原路径；
            # 若真实落盘了文件，必须经 ffprobe 验证非空且可解码，损坏时自动触发备选回退。
            if lp and Path(lp).exists():
                ok_v, probe_info, v_err = await asyncio.to_thread(verify_downloaded_media, lp)
                if not ok_v:
                    return False, res, probe_info, f"实文件核验失败: {v_err}"
                return True, res, probe_info, ""
            return True, res, {}, ""

        async def _one(clip: dict[str, Any], chain: list[dict[str, Any]]) -> None:
            async with sem:
                async with lock:
                    if stop["value"]:
                        return
                    stats["attempted"] += 1

                last_err = ""
                for cand_pos, asset in enumerate(chain):
                    ok_dl, res, probe_info, err = await _download_and_verify(asset)
                    if ok_dl:
                        async with lock:
                            asset["local_path"] = str(getattr(res, "local_path", "") or "")
                            asset["local_bytes"] = int(getattr(res, "bytes", 0) or 0)
                            asset["local_sha256"] = str(getattr(res, "sha256", "") or "")
                            if probe_info:
                                asset["verified_probe"] = probe_info
                                if probe_info.get("duration_sec"):
                                    asset["duration_sec"] = probe_info["duration_sec"]
                            # 若是通过备选候选成功，将其提升到 suggested_assets 首位供 edit 直接使用
                            if cand_pos > 0:
                                sug = clip.get("suggested_assets")
                                if isinstance(sug, list) and asset in sug:
                                    sug.remove(asset)
                                    sug.insert(0, asset)
                                stats["fallback_used"] += 1
                            stats["ok"] += 1
                            consecutive_fail["n"] = 0
                        return
                    asset["download_error"] = err
                    last_err = err

                async with lock:
                    consecutive_fail["n"] += 1
                    if not stats["reason"] and last_err:
                        stats["reason"] = last_err
                    if consecutive_fail["n"] >= breaker_after:
                        stop["value"] = True

        await asyncio.gather(*(_one(c, ch) for c, ch in targets), return_exceptions=True)
        if stop["value"]:
            stats["reason"] = (stats["reason"] or "连续下载失败") + "（连续失败即停）"
        logger.info(
            "MaterialAgent: 素材下载 %d/%d 成功（预算 %d，并发 %d）",
            stats["ok"], stats["attempted"], max_items, concurrency,
        )
        return stats

    async def _process_scene(
        self,
        i: int,
        scene: dict[str, Any],
        persona_style_keywords: list[str],
        brief_material_hint: str,
        source_ids: list[str] | None,
        pref_orientation: str,
        use_vision_llm: bool,
        vision_frame_count: int,
        input_data: MaterialInput,
        pipeline_id: str,
        batch_query: list[str] | None = None,
        scope_policy: Any = None,
        project_indexes: list[Any] | None = None,
        scene_need: Any = None,
        index_version: int = 0,
        retrieval_mode: str = "off",
        web_pool_assets: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """处理单个场景：项目索引优先 + 向量/外部搜索（按权限）→ 时序复验 → 统一排名。"""
        from clipwright.services.material_retrieval import (
            DEFAULT_RETRIEVAL_BUDGET,
            extract_material_needs,
            fuse_and_deduplicate_candidates,
            recall_from_image_assets,
            recall_from_project_indexes,
            recall_vector_channels,
            sample_window_keyframes,
            verify_and_rank_candidates,
            verify_candidate_temporal_frames,
        )

        scene_title = scene.get("title", "")
        scene_keywords = scene.get("keywords", [])
        description = scene.get("description", "")
        local_only = bool(getattr(scope_policy, "local_only", False))
        project_id = str(getattr(scope_policy, "project_id", "") or "")
        policy_digest = scope_policy.digest() if scope_policy is not None and hasattr(scope_policy, "digest") else ""

        need = scene_need or extract_material_needs(
            [scene],
            scope_policy=scope_policy,
            creative_brief=input_data.creative_brief,
        )[0]

        # 场景级旁白（仅本场景，不引入整脚本旁白）+ 素材意图（内容/偏好）
        narration_text = scene.get("voiceover_script") or description
        visual_desc = scene.get("visual_description", {}) or {}
        material_intent = " ".join(filter(None, [
            (visual_desc.get("material_content") or "").strip(),
            (visual_desc.get("material_preference") or "").strip(),
        ]))

        # 1) 项目优先召回：显式镜头引用 + 项目内容索引 + 工作区图片（无外部源也生效）
        proj_cands: list[dict[str, Any]] = []
        scene_gaps: list[dict[str, Any]] = []
        if project_indexes:
            p_hits, p_gaps = recall_from_project_indexes(
                need, scene, project_indexes, policy=scope_policy,
            )
            proj_cands.extend(p_hits)
            scene_gaps.extend(g.model_dump(mode="json") for g in p_gaps)
        img_cands = recall_from_image_assets(
            need, scene, getattr(input_data, "image_assets", None) or [],
        )

        is_proof_need = str(getattr(need, "role", "") or "") == "proof"
        if is_proof_need:
            # WEB-04 硬边界：实证需求严禁由开放图库（web_stock）充数
            web_pool_assets = None

        # 如果任务级 Web 共享候选池已为本场景提供外部候选，跳过冗余逐场外部检索；
        # proof 场景仅允许查询本地素材源，不向外部图库发请求。
        effective_scene_source_ids = source_ids
        if is_proof_need and MaterialRegistry.list():
            local_only_ids = [
                s["id"] for s in MaterialRegistry.list()
                if MaterialRegistry.get(s["id"]) is not None
                and MaterialRegistry.is_local_source(MaterialRegistry.get(s["id"]))  # type: ignore[arg-type]
            ]
            if effective_scene_source_ids is None:
                effective_scene_source_ids = local_only_ids
            else:
                effective_scene_source_ids = [
                    sid for sid in effective_scene_source_ids if sid in set(local_only_ids)
                ]

        use_pool_directly = web_pool_assets is not None
        can_query_registry = (
            (not use_pool_directly)
            and (effective_scene_source_ids is None or len(effective_scene_source_ids) > 0)
        )
        if local_only or not can_query_registry:
            search_queries = batch_query or ([str(k) for k in scene_keywords if k] or ([scene_title] if scene_title else []))
        else:
            search_queries = batch_query or await _llm_search_queries(
                scene_title, scene_keywords, description,
                pipeline_id=pipeline_id,
                persona_style=" ".join(persona_style_keywords),
                brief_hint=brief_material_hint,
            )

        all_results = []
        seen_ids = set()

        async def _call_search(query: str) -> list[Any]:
            extra_kw: dict[str, Any] = {}
            if project_id:
                extra_kw["project_id"] = project_id
            if policy_digest:
                extra_kw["policy_digest"] = policy_digest
            if index_version:
                extra_kw["index_version"] = index_version
            if local_only:
                extra_kw["local_only"] = True
            return await _search_with_cache(
                query,
                top_k=5,
                source_ids=effective_scene_source_ids if isinstance(effective_scene_source_ids, list) else None,
                **extra_kw,
            )

        async def _run_queries(queries: list[str]) -> None:
            if not can_query_registry:
                return
            for query in queries:
                results = await _call_search(query)
                for r in results:
                    rid = r.asset.id if hasattr(r, 'asset') else r.get("asset_id", "")
                    if rid and rid not in seen_ids:
                        seen_ids.add(rid)
                        all_results.append(r)
                if len(all_results) >= 15:
                    break

        await _run_queries(search_queries)

        # 中文查询兜底（E2E 2026-10-28）：仅允许外部查询且非仅本地模式时才翻英文重搜
        if (
            can_query_registry
            and not local_only
            and not all_results
            and not proj_cands
            and any(_has_cjk(q) for q in search_queries)
        ):
            translated = await _to_english_queries(search_queries, pipeline_id=pipeline_id)
            if translated:
                logger.info(
                    "MaterialAgent: 场景[%d] 中文查询零命中，改用英文重搜: %s",
                    i, translated[:5],
                )
                await _run_queries(translated)

        logger.info("MaterialAgent: 场景[%d] 去重后 %d 条候选", i, len(all_results))

        validated = []
        # 帧校验并行：对前 4 个候选用有界 gather 校验（限制额外 API 开销），
        # 选择逻辑保持「原顺序第一个 >0.3 命中」，与串行版结果一致。
        # _validate 提升到场景级，供首轮与 C4c 重选复用同一校验路径。
        validate_sem = asyncio.Semaphore(4)
        batch_scores: dict[int, float] = {}

        async def _validate(r, batch_index: int = -1):
            async with validate_sem:
                if use_vision_llm:
                    if batch_index in batch_scores:
                        return (r, batch_scores[batch_index])
                    asset_obj = r.asset if hasattr(r, 'asset') else r
                    score = await self._validate_via_vision_llm(
                        asset_obj,
                        scene_title,
                        scene_keywords,
                        description,
                        narration_text=narration_text,
                        material_intent=material_intent,
                        frame_count=vision_frame_count,
                    )
                else:
                    video_url = ""
                    if hasattr(r, 'asset'):
                        video_url = r.asset.url or r.asset.local_path or ""
                    else:
                        video_url = r.get("url", "") or r.get("local_path", "")
                    if not video_url:
                        return None
                    # 合并：传结果对象（union _validate_video_frame 兼容对象/URL，
                    # 对象形态可走标题启发式兜底，gate_off 场景可得高分）
                    score = await _validate_video_frame(
                        r, f"{scene_title} {' '.join(scene_keywords)}"
                    )
                return (r, score)

        # E2E 2026-10-28：视觉 LLM 打分是**每候选一次多模态调用**。43 场景 × 8 候选
        # × （首轮 + 重选）会把 material 阶段顶到 15 分钟超时（实测超时后主 agent
        # 重试一次，白烧 30 分钟）。有视觉打分时只看前 2 个，够排序用。
        top_candidates = all_results[:2] if use_vision_llm else all_results[:8]
        if use_vision_llm and top_candidates:
            # 一次批量评分替代逐候选调用；失败项留空，下面仍走逐候选兜底。
            try:
                payload = []
                for r in top_candidates:
                    a = r.asset if hasattr(r, "asset") else r
                    if isinstance(a, dict):
                        payload.append(a)
                    else:
                        payload.append({
                            "asset_id": getattr(a, "id", ""),
                            "url": getattr(a, "url", ""),
                            "local_path": getattr(a, "local_path", ""),
                        })
                batch = await self.call_tool(
                    "vision_score_batch",
                    assets=payload,
                    scene_context={
                        "title": scene_title,
                        "keywords": scene_keywords,
                        "description": description,
                        "narration_text": narration_text,
                        "material_intent": material_intent,
                    },
                    frame_count=vision_frame_count,
                )
                if str(batch.status) in ("success", "ok"):
                    for item in (batch.output or {}).get("items") or []:
                        if int(item.get("index", -1)) >= 0 and item.get("status") == "ok":
                            batch_scores[int(item["index"])] = float(item.get("score", 0.5))
            except Exception as exc:  # noqa: BLE001 — 批量失败退回逐候选
                logger.debug("MaterialAgent: 批量视觉评分失败，退回逐候选: %s", exc)
        if top_candidates:
            scores = await asyncio.gather(
                *(_validate(r, pos) for pos, r in enumerate(top_candidates))
            )
            for s in scores:
                if s is not None:
                    validated.append(s)

        if not validated:
            validated = [(r, 0.5) for r in all_results[:5]]

        def _orientation_score(asset_obj) -> float:
            resolution = ""
            if hasattr(asset_obj, 'resolution'):
                resolution = asset_obj.resolution or ""
            elif isinstance(asset_obj, dict):
                resolution = asset_obj.get("resolution", "")
            w, h = 0, 0
            if isinstance(resolution, str) and "x" in resolution:
                try:
                    parts = resolution.split("x")
                    w, h = int(parts[0]), int(parts[1])
                except ValueError:
                    pass
            if w <= 0 or h <= 0:
                return 0.5
            orient = "landscape" if w > h else "portrait"
            match = 1.0 if orient == pref_orientation else 0.3
            quality = min(1.0, (w * h) / (1920 * 1080))
            return match * 0.7 + quality * 0.3

        # 无视觉结果（未启用视觉/校验全失败/占位 0.5）时，
        # 排序键用本地文本相关性分替代占位 0.5；真实校验分（含 frame_validator）仍优先。
        def _match_sort_score(r, ms: float) -> float:
            if ms == 0.5:
                asset_obj = r.asset if hasattr(r, "asset") else r
                return _text_relevance_score(
                    narration_text, material_intent, scene_keywords, asset_obj
                )
            return ms

        # 首轮与 C4c 重选共用：计算统一综合分（final_score + score_parts + 1-based rank），
        # 下游 EditAgent 直接继承名次，不再用原始 score 重排导致交接错位（M1-04）。
        def _rank_candidates(cands: list) -> tuple[list, float]:
            scored_rows: list[tuple[float, str, Any, float, dict[str, float]]] = []
            for r, ms in cands:
                m_part = _match_sort_score(r, ms)
                o_part = _orientation_score(r)
                tags = (
                    r.asset.tags
                    if hasattr(r, "asset") and hasattr(r.asset, "tags")
                    else (r.get("tags", []) if isinstance(r, dict) else [])
                )
                p_part = self._persona_style_score(
                    r, tags, persona_style_keywords, input_data.persona_config,
                )
                composite = round(m_part * 0.5 + o_part * 0.25 + p_part * 0.25, 4)
                tie_id = (
                    str(getattr(r.asset, "id", "") or "")
                    if hasattr(r, "asset")
                    else str(r.get("window_id") or r.get("asset_id") or "")
                )
                scored_rows.append((
                    composite,
                    tie_id,
                    r,
                    ms,
                    {
                        "match": round(m_part, 4),
                        "orientation": round(o_part, 4),
                        "persona": round(p_part, 4),
                    },
                ))
            scored_rows.sort(key=lambda row: (-row[0], row[1]))

            sug = []
            for rank_idx, (composite, _tid, r, ms, parts) in enumerate(scored_rows[:5], start=1):
                if hasattr(r, 'asset'):
                    sug.append({
                        "asset_id": r.asset.id,
                        "title": r.asset.title,
                        "type": r.asset.type,
                        "url": r.asset.url,
                        "local_path": r.asset.local_path,
                        "score": round(ms, 3),
                        "final_score": composite,
                        "rank": rank_idx,
                        "score_parts": parts,
                        "source": r.source_name if hasattr(r, 'source_name') else "",
                        "duration_sec": r.asset.duration_sec,
                        "tags": r.asset.tags,
                        "license": getattr(r.asset, "license", ""),
                        "license_url": getattr(r.asset, "license_url", ""),
                        "author": getattr(r.asset, "author", ""),
                        "source_url": getattr(r.asset, "source_url", ""),
                        "verification": "verified" if (use_vision_llm and ms != 0.5) else "unverified",
                        "availability": "ready",
                    })
                else:
                    sug.append({
                        "asset_id": r.get("asset_id", ""),
                        "title": r.get("title", ""),
                        "type": r.get("type", "video"),
                        "url": r.get("url", ""),
                        "local_path": r.get("local_path", ""),
                        "score": round(ms, 3),
                        "final_score": composite,
                        "rank": rank_idx,
                        "score_parts": parts,
                        "duration_sec": r.get("duration_sec", 0),
                        "tags": r.get("tags", []),
                        "license": r.get("license", ""),
                        "license_url": r.get("license_url", ""),
                        "author": r.get("author", ""),
                        "source_url": r.get("source_url", ""),
                        "verification": r.get("verification", "unverified"),
                        "availability": r.get("availability", "ready"),
                    })
            best = max((ms for _, ms in cands), default=0.0)
            return sug, best

        suggested, best_score = _rank_candidates(validated)

        # ── C4c 有界重选循环：首轮最优分低于阈值 → 至多一次补充搜索（防无限成本 D9）──
        reselect_meta = {"triggered": False, "query": "", "improved_score": 0.0}
        scene_notes: list[str] = []
        plugin_config = input_data.material_plugin_config or {}
        threshold = float(plugin_config.get("reselect_threshold", _RESELECT_THRESHOLD))
        if best_score < threshold and validated and can_query_registry:
            reselect_query = _derive_reselect_query(narration_text, material_intent, scene_keywords)
            reselect_meta["triggered"] = True
            reselect_meta["query"] = reselect_query
            logger.info(
                "MaterialAgent: 场景[%d] 触发重选 阈值=%.2f 当前=%.2f 查询=%s",
                i, threshold, best_score, reselect_query,
            )
            if reselect_query:
                try:
                    reselect_candidates = []
                    new_results = await _call_search(reselect_query)
                    for r in new_results:
                        rid = r.asset.id if hasattr(r, 'asset') else r.get("asset_id", "")
                        if rid and rid not in seen_ids:
                            seen_ids.add(rid)
                            reselect_candidates.append(r)
                    reselect_validated = []
                    if reselect_candidates:
                        scores2 = await asyncio.gather(*(_validate(r) for r in reselect_candidates))
                        for s in scores2:
                            if s is not None:
                                reselect_validated.append(s)
                    if reselect_validated:
                        old_best = best_score
                        validated.extend(reselect_validated)
                        suggested, best_score = _rank_candidates(validated)
                        reselect_meta["improved_score"] = best_score
                        if best_score > old_best:
                            note = f"已按文案重选素材（{reselect_query}）: {old_best:.2f} → {best_score:.2f}"
                            scene_notes.append(note)
                        else:
                            note = f"重选未改善（{reselect_query}）: 保持原素材 {best_score:.2f}"
                            scene_notes.append(note)
                            logger.warning("MaterialAgent: 场景[%d] %s", i, note)
                    else:
                        reselect_meta["improved_score"] = best_score
                        scene_notes.append(
                            f"重选无新增候选（{reselect_query}），保持原素材 {best_score:.2f}"
                        )
                except Exception as e:
                    reselect_meta["improved_score"] = best_score
                    logger.warning("MaterialAgent: 场景[%d] 重选失败: %s", i, e)
                    scene_notes.append(f"重选失败（{reselect_query}），保持原素材 {best_score:.2f}")
            else:
                reselect_meta["triggered"] = False

        # M4-02：若本场景由任务级 Web 共享候选池提供外部候选，将其合入 suggested
        if web_pool_assets:
            suggested = list(web_pool_assets)
            best_score = max(best_score, float(suggested[0].get("score") or 0.0))

        # WEB-04 兜底护栏：任何路径下，role="proof" 场景都不得保留 web_stock 候选
        if is_proof_need and suggested:
            filtered_proof = []
            for cand in suggested:
                origin = str(
                    cand.get("source_origin")
                    or (cand.get("metadata") or {}).get("source_origin")
                    or ""
                ).lower()
                src_id = str(cand.get("source") or "").strip()
                src_obj = MaterialRegistry.get(src_id) if src_id else None
                is_external_stock = (
                    origin == "web_stock"
                    or (src_obj is not None and not MaterialRegistry.is_local_source(src_obj))
                )
                if not is_external_stock:
                    filtered_proof.append(cand)
            suggested = filtered_proof
            if not suggested:
                best_score = 0.0

        # 合并项目镜头/向量/工作区图片与外部源候选（项目优先、同文件不同窗口保留、统一重赋 1-based rank）
        if proj_cands or img_cands or (project_indexes and retrieval_mode in ("on", "shadow")):
            explicit_hits = [c for c in proj_cands if c.get("channel") == "explicit"]
            shot_hits = [c for c in proj_cands if c.get("channel") != "explicit"]
            vec_channels = (
                recall_vector_channels(need, scene, project_indexes, policy=scope_policy)
                if project_indexes
                else {"project_visual_vec": [], "project_semantic": []}
            )
            fused_local = fuse_and_deduplicate_candidates({
                "explicit": explicit_hits,
                "project_shots": shot_hits,
                "project_visual_vec": vec_channels.get("project_visual_vec") or [],
                "project_semantic": vec_channels.get("project_semantic") or [],
                "project_images": img_cands,
                "external_sources": suggested,
            })
            # mode=="on" 且允许视觉复验时，对最靠前的未核实本地视频窗口执行有界多帧时序复验
            if (
                retrieval_mode == "on"
                and use_vision_llm
                and not local_only
                and getattr(self, "_llm", None) is not None
            ):
                _ws_root = str((getattr(input_data.context, "extra_params", None) or {}).get("workspace_root") or "")
                _frame_dir = Path(_ws_root) / "cache" / "temporal_frames" if _ws_root else None
                _checked_n = 0
                _cap_n = int(DEFAULT_RETRIEVAL_BUDGET["max_vision_windows"])
                for cand in fused_local:
                    if _checked_n >= _cap_n:
                        break
                    if cand.get("verification") == "verified" or cand.get("type") == "image":
                        continue
                    lp = str(cand.get("local_path") or "").strip()
                    if not lp or not Path(lp).is_file():
                        continue
                    _checked_n += 1
                    frames = (
                        sample_window_keyframes(cand, _frame_dir, frame_count=vision_frame_count)
                        if _frame_dir is not None
                        else []
                    )
                    v_status, v_conf, v_sum = await verify_candidate_temporal_frames(
                        cand, need, llm=self._llm, local_only=local_only, frame_paths=frames,
                    )
                    cand["verification"] = v_status
                    if v_sum:
                        ev_list = list(cand.get("evidence") or [])
                        ev_list.append({
                            "kind": "visual" if v_status == "verified" else "inferred",
                            "t0_ticks": int(cand.get("source_in_ticks") or 0),
                            "t1_ticks": int(cand.get("source_out_ticks") or 0),
                            "confidence": v_conf,
                            "source": "temporal_vlm",
                            "summary": v_sum,
                        })
                        cand["evidence"] = ev_list

            ranked_all, _excluded = verify_and_rank_candidates(
                fused_local,
                need,
                pref_orientation=pref_orientation,
                persona_style_keywords=persona_style_keywords,
                local_only=local_only,
            )
            if ranked_all and retrieval_mode != "shadow":
                suggested = ranked_all[:5]
                best_score = max(best_score, float(suggested[0].get("final_score") or 0.0))

        if not suggested and not scene_gaps:
            gap_item: dict[str, Any] = {
                "schema_version": 1,
                "need_id": need.need_id,
                "scene_ids": list(need.scene_ids),
                "missing_action": " ".join(need.must_show[:3]) or scene_title,
                "min_duration_ticks": need.min_duration_ticks,
                "reason": "no_match",
                "stage": "material",
                "next_actions": ["upload_project_material", "broaden_query"],
            }
            if is_proof_need:
                gap_item["detail"] = "实证需求(proof)禁止使用外部图库充数，请补充本地实拍素材或改用图表动画"
                gap_item["next_actions"] = ["upload_project_material", "use_data_animation"]
            scene_gaps.append(gap_item)

        return {
            "scene_index": i,
            "scene_id": str(scene.get("scene_id") or scene.get("id") or f"scene_{i}"),
            "scene_title": scene_title,
            "need_id": need.need_id,
            "suggested_assets": suggested,
            "score": best_score,
            "query": " | ".join(search_queries),
            "reselect": reselect_meta,
            "material_notes": scene_notes,
            "material_gaps": scene_gaps,
        }

    async def evaluate_with_visual_judge(
        self,
        *,
        frame_paths: list[str] | None = None,
        texts: list[str] | None = None,
        mg_def: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """M4-BE-1：通过语义能力 `visual_judge` 对候选画面执行 5 维度体检（缺插件时优雅跳过）。"""
        res = await self.call_tool(
            "visual_judge",
            frame_paths=frame_paths or [],
            texts=texts or [],
            mg_def=mg_def,
        )
        if str(getattr(res, "status", "")).lower().endswith("not_found"):
            logger.debug("MaterialAgent: 未安装 visual_judge 插件，跳过视觉体检")
            return {"skipped": True, "reason": "capability_not_found"}
        if str(getattr(res, "status", "")).lower().endswith("success") and isinstance(res.output, dict):
            return dict(res.output)
        return {"skipped": True, "reason": str(getattr(res, "error", "") or "judge_error")}

    @staticmethod
    def _ai_image_forbidden(input_data: Any, context: Any) -> bool:
        """检查用户/简报/插件配置是否明确禁止 AI 生图。"""
        plugin_cfg = dict(getattr(input_data, "material_plugin_config", None) or {})
        extra = dict(getattr(context, "extra_params", None) or {})
        if plugin_cfg.get("allow_ai_image") is False or extra.get("allow_ai_image") is False:
            return True
        if plugin_cfg.get("forbid_ai_image") is True or extra.get("forbid_ai_image") is True:
            return True
        brief = getattr(input_data, "creative_brief", None) or {}
        if isinstance(brief, dict):
            mat_req = brief.get("material_requirements") or {}
            text_blob = " ".join(
                str(v or "")
                for v in (
                    mat_req.get("preference") if isinstance(mat_req, dict) else "",
                    mat_req.get("source") if isinstance(mat_req, dict) else "",
                    brief.get("notes") or "",
                    brief.get("constraints") or "",
                )
            ).lower()
            for marker in ("禁止生图", "禁止ai生图", "不生图", "不用ai生图", "不做ai生图", "no ai image"):
                if marker in text_blob:
                    return True
        return False

    @staticmethod
    def _resolve_workspace_kwargs(context: Any) -> dict[str, str]:
        extra = dict(getattr(context, "extra_params", None) or {})
        out: dict[str, str] = {}
        ws_root = str(extra.get("workspace_root") or "").strip()
        project_id = str(getattr(context, "project_id", "") or extra.get("project_id") or "").strip()
        task_id = str(extra.get("task_id") or getattr(context, "pipeline_id", "") or "").strip()
        if ws_root:
            out["workspace_root"] = ws_root
        if project_id:
            out["project_id"] = project_id
        if task_id:
            out["task_id"] = task_id
        return out

    @staticmethod
    def _normalize_generated_asset(item: dict[str, Any], *, prompt: str, workspace_root: str = "") -> dict[str, Any] | None:
        from pathlib import Path

        if not isinstance(item, dict) or not item.get("ok"):
            return None
        rel_path = str(item.get("rel_path") or "").strip()
        abs_path = str(item.get("abs_path") or "").strip()
        ws = str(item.get("workspace") or workspace_root or "").strip()
        if not abs_path and rel_path and ws:
            abs_path = str((Path(ws) / rel_path).resolve())
        local_path = abs_path or rel_path
        if not local_path:
            return None
        sha = str(item.get("sha256") or "")[:12] or hashlib.sha1(local_path.encode("utf-8")).hexdigest()[:12]
        return {
            "asset_id": f"aiimg_{sha}",
            "title": (prompt or "AI 生成图")[:60],
            "type": "image",
            "url": "",
            "local_path": local_path,
            "rel_path": rel_path,
            "score": 0.72,
            "source": "image_generate",
            "duration_sec": 0.0,
            "tags": ["ai_generated", "image"],
            "provider": str(item.get("provider") or ""),
            "model": str(item.get("model") or ""),
            "reused": bool(item.get("reused", False)),
            "license": "generated",
        }

    async def generate_image_asset(
        self,
        prompt: str,
        *,
        context: AgentContext | None = None,
        size: str = "",
        model: str = "",
        source_id: str = "",
        seed: int | None = None,
    ) -> dict[str, Any] | None:
        """通过语义能力 `image_generate` 生成单张素材图片（缺插件/未配源时优雅返回 None）。"""
        clean_prompt = str(prompt or "").strip()
        if not clean_prompt:
            return None
        kwargs: dict[str, Any] = {"prompt": clean_prompt}
        if size:
            kwargs["size"] = size
        if model:
            kwargs["model"] = model
        if source_id:
            kwargs["source_id"] = source_id
        if seed is not None:
            kwargs["seed"] = seed
        ws_kwargs = self._resolve_workspace_kwargs(context)
        kwargs.update(ws_kwargs)

        res = await self.call_tool("image_generate", **kwargs)
        status = str(getattr(res, "status", "")).lower()
        if status.endswith("not_found"):
            logger.debug("MaterialAgent: image_generate 能力不可用，跳过 AI 生图")
            return None
        if not status.endswith("success") or not isinstance(getattr(res, "output", None), dict):
            logger.warning("MaterialAgent: image_generate 调用失败: %s", getattr(res, "error", ""))
            return None
        return self._normalize_generated_asset(
            res.output,
            prompt=clean_prompt,
            workspace_root=ws_kwargs.get("workspace_root", ""),
        )

    async def generate_image_assets_batch(
        self,
        prompts: list[str],
        *,
        context: AgentContext | None = None,
        size: str = "",
        model: str = "",
        source_id: str = "",
        concurrency: int = 2,
    ) -> list[dict[str, Any]]:
        """通过语义能力 `image_generate_batch` 批量生成素材图片（缺插件时返回空列表）。"""
        clean_prompts = [str(p or "").strip() for p in (prompts or []) if str(p or "").strip()]
        if not clean_prompts:
            return []
        kwargs: dict[str, Any] = {"prompts": clean_prompts[:20], "concurrency": max(1, min(int(concurrency), 4))}
        if size:
            kwargs["size"] = size
        if model:
            kwargs["model"] = model
        if source_id:
            kwargs["source_id"] = source_id
        ws_kwargs = self._resolve_workspace_kwargs(context)
        kwargs.update(ws_kwargs)

        res = await self.call_tool("image_generate_batch", **kwargs)
        status = str(getattr(res, "status", "")).lower()
        if status.endswith("not_found"):
            logger.debug("MaterialAgent: image_generate_batch 能力不可用，跳过批量 AI 生图")
            return []
        out = getattr(res, "output", None)
        if not status.endswith("success") or not isinstance(out, dict):
            logger.warning("MaterialAgent: image_generate_batch 调用失败: %s", getattr(res, "error", ""))
            return []
        ws_root = str(out.get("workspace") or ws_kwargs.get("workspace_root") or "")
        assets: list[dict[str, Any]] = []
        for idx, item in enumerate(out.get("items") or []):
            p_text = clean_prompts[idx] if idx < len(clean_prompts) else ""
            asset = self._normalize_generated_asset(item, prompt=p_text, workspace_root=ws_root)
            if asset is not None:
                assets.append(asset)
        return assets

    async def _fill_missing_scenes_with_ai_images(
        self,
        candidate_clips: list[dict[str, Any]],
        scenes: list[dict[str, Any]],
        *,
        input_data: Any,
        context: AgentContext,
        persona_style_keywords: list[str] | None = None,
    ) -> list[str]:
        """对缺少本地可用素材或显式要求 AI 生图的场景，在有界预算内调用 `image_generate`。"""
        if self._ai_image_forbidden(input_data, context):
            return []
        ws_kwargs = self._resolve_workspace_kwargs(context)
        if not ws_kwargs.get("workspace_root") and not ws_kwargs.get("project_id"):
            return []
        if self.resolve_tool("image_generate") is None:
            return []

        plugin_cfg = dict(getattr(input_data, "material_plugin_config", None) or {})
        max_ai = max(0, min(int(plugin_cfg.get("max_ai_images", 4) or 0), 8))
        if max_ai <= 0:
            return []

        style_suffix = ", ".join(k for k in (persona_style_keywords or []) if k)
        generated_count = 0
        notes: list[str] = []

        for clip in candidate_clips:
            if generated_count >= max_ai:
                break
            idx = int(clip.get("scene_index", 0) or 0)
            scene = scenes[idx] if 0 <= idx < len(scenes) and isinstance(scenes[idx], dict) else {}
            explicit_prompt = str(scene.get("ai_image_prompt") or scene.get("image_prompt") or "").strip()
            existing = list(clip.get("suggested_assets") or [])
            has_local = any(
                isinstance(a, dict) and str(a.get("local_path") or "").strip()
                for a in existing
            )
            if not explicit_prompt and has_local:
                continue

            if explicit_prompt:
                prompt = explicit_prompt
            else:
                parts = [
                    str(scene.get("material_intent") or scene.get("visual_hint") or "").strip(),
                    str(scene.get("title") or clip.get("scene_title") or "").strip(),
                    str(scene.get("narration") or "").strip()[:120],
                ]
                base_desc = "；".join(p for p in parts if p)
                if not base_desc:
                    continue
                prompt = f"{base_desc}，高清无文字插图画面" + (f"，风格：{style_suffix}" if style_suffix else "")

            asset = await self.generate_image_asset(prompt, context=context)
            if asset is None:
                # 若工具中途不可用/失败，不阻断其余流程
                if self.resolve_tool("image_generate") is None:
                    break
                continue
            existing.insert(0, asset)
            clip["suggested_assets"] = existing
            clip["score"] = max(float(clip.get("score") or 0.0), float(asset.get("score") or 0.72))
            generated_count += 1
            notes.append(f"场景[{idx}] 已通过 image_generate 生成配图（{asset.get('rel_path') or asset.get('asset_id')}）")

        if generated_count > 0:
            add_event(
                context.pipeline_id,
                "material",
                "ai_images",
                f"MaterialAgent 已调用 image_generate 补齐 {generated_count} 个场景配图",
            )
        return notes


def _hdr(name: str) -> str:
    """小标题类提示词（B5 常量覆盖）：插件可替换，未覆盖时即 prompts.py 默认值。"""
    from clipwright.plugins.prompt_overrides import resolve_constant

    return resolve_constant(name)

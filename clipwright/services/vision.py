"""视觉识别服务 — 识图 + 自动打标签 + 生成素材。

策略（按优先级）：
1. LLM 多模态（CLIPWRIGHT_VISION_PROVIDER=llm）— 调用已配置的 LLM
   支持 Qwen-VL / Claude 3 Vision / GPT-4V 等
2. transformers 图像分类（默认）— ViT / ResNet 等 HF 模型
3. 保底：文件名 + FFmpeg/ffprobe 元数据分析
"""

from __future__ import annotations

import base64
import json
import subprocess
import time
from pathlib import Path
from typing import Any, Optional

from clipwright.config import logger

# /E9: 视觉识别结果缓存 — {str(path):mtime_ns → result}，TTL 1h，上限 512。
# 多 Agent 重复分析同一图片（AnimationAgent 图片索引 / Quality 帧检查）共享缓存。
_VISION_CACHE: dict[str, tuple[dict[str, Any], float]] = {}
_VISION_CACHE_MAX = 512
_VISION_CACHE_TTL = 3600.0


def clear_vision_cache() -> None:
    """清空视觉识别缓存（测试/重置用）。"""
    _VISION_CACHE.clear()


def _vision_cache_key(image_path: str) -> str:
    """缓存键 = 规范化路径 + 文件 mtime_ns（文件变更后自动失效）。"""
    try:
        st = Path(image_path).stat()
        mtime = getattr(st, "st_mtime_ns", int(st.st_mtime * 1e9))
    except OSError:
        mtime = 0
    return f"{str(Path(image_path).resolve())}:{mtime}"

# 常见视频/图片内容的标签映射（保底方案）
_FALLBACK_TAGS: dict[str, list[str]] = {
    "nature": ["自然", "风光", "风景", "户外"],
    "city": ["城市", "建筑", "街道", "都市"],
    "people": ["人物", "人像", "人群"],
    "tech": ["科技", "数码", "电子", "编程"],
    "food": ["食物", "美食", "餐饮"],
    "animal": ["动物", "宠物"],
    "car": ["汽车", "车辆", "交通"],
    "water": ["水", "海洋", "河流", "湖泊"],
    "sky": ["天空", "云", "日落", "日出"],
    "abstract": ["抽象", "图案", "纹理"],
    "dark": ["暗调", "夜景", "暗色"],
    "bright": ["亮调", "明亮", "高调"],
    "warm": ["暖色", "温暖"],
    "cold": ["冷色", "冷调"],
}

# LLM 识别提示词
_LLM_PROMPT = """请分析这张图片的内容，用中文输出 JSON：
{
  "description": "一句话描述图片内容（20字以内）",
  "tags": ["标签1", "标签2", "标签3"],
  "labels": ["英文标签1", "english_label_2"],
  "scene_type": "indoor/outdoor/abstract/portrait/landscape"
}
只输出 JSON，不要其他内容。"""


class VisionService:
    """图像识别 + 自动标注。"""

    def __init__(self) -> None:
        self._classifier = None
        self._classifier_name = ""

    # ── 公开接口 ──

    async def analyze_image(self, image_path: str, provider: str | None = None) -> dict[str, Any]:
        """分析图片内容，生成标签和描述（E9：path+mtime 缓存，TTL 1h，上限 512）。

        `provider` 可按调用覆盖全局 `settings.vision_provider`（`llm` / `transformers`）：
        内容索引要"本地优先、云端按需"——同一进程里两种调用并存，
        因此**缓存键必须带上 provider**，否则会拿到另一种后端的结果。
        """
        path = Path(image_path)
        if not path.exists():
            return {"tags": [], "description": "", "labels": [], "model": "", "error": "文件不存在"}

        from clipwright.config import settings

        prov = (provider or settings.vision_provider or "").strip().lower()
        key = f"{prov}|{_vision_cache_key(image_path)}"
        cached = _VISION_CACHE.get(key)
        if cached and (time.time() - cached[1]) < _VISION_CACHE_TTL:
            return dict(cached[0])

        # 1. LLM 多模态（Qwen-VL / Claude Vision / GPT-4V）
        if prov == "llm":
            try:
                result = await self._classify_llm(image_path)
                self._cache_store(key, result)
                return result
            except Exception as e:
                logger.debug("LLM 图片识别失败: %s", e)

        # 2. transformers 图像分类
        if prov == "transformers":
            try:
                result = await self._classify_transformers(image_path)
                self._cache_store(key, result)
                return result
            except Exception as e:
                logger.debug("transformers 分类失败: %s", e)

        # 3. 保底：文件名 + 文件信息
        result = self._fallback_analyze(image_path)
        self._cache_store(key, result)
        return result

    @staticmethod
    def _cache_store(key: str, result: dict[str, Any]) -> None:
        """写入缓存并裁剪超限（淘汰最旧条目）。"""
        if len(_VISION_CACHE) >= _VISION_CACHE_MAX and key not in _VISION_CACHE:
            _VISION_CACHE.pop(next(iter(_VISION_CACHE)), None)
        _VISION_CACHE[key] = (result, time.time())

    # ── LLM 多模态 ──

    async def _classify_llm(self, image_path: str) -> dict[str, Any]:
        """使用 LLM 多模态模型（Qwen-VL/Claude/GPT-4V）识别图片。

        优先使用 vision_llm_* 独立配置；未设置时复用主 LLM 参数。
        """
        from clipwright.config import settings
        from clipwright.services.llm import LLMService

        # 使用独立的视觉 LLM 配置（或退回到主 LLM）
        client = LLMService.build_client(
            provider=settings.vision_llm_provider or settings.llm_provider,
            api_key=settings.vision_llm_api_key or settings.llm_api_key,
            model=settings.vision_llm_model or settings.llm_model,
            base_url=settings.vision_llm_base_url or settings.llm_base_url or "",
            # B3：视觉角色绑定优先（设置页「模型提供商」→ 角色 vision）
            role="vision",
        )
        model_name = settings.vision_llm_model or settings.llm_model

        # 获取图片 base64
        with open(image_path, "rb") as f:
            img_b64 = base64.b64encode(f.read()).decode("utf-8")

        # 检测 MIME 类型
        ext = Path(image_path).suffix.lower()
        mime_map = {".jpg": "image/jpeg", ".jpeg": "image/jpeg",
                    ".png": "image/png", ".gif": "image/gif",
                    ".webp": "image/webp"}
        media_type = mime_map.get(ext, "image/jpeg")

        # 按 provider 声明的视觉消息格式构建（B7-T7.5：不再按 provider 名分支）
        vision_prov = settings.vision_llm_provider or settings.llm_provider
        from clipwright.providers.base import llm_vision_message_format
        from clipwright.services.llm import _resolve_llm_provider

        _vision_impl = _resolve_llm_provider(vision_prov)
        _vision_fmt = llm_vision_message_format(_vision_impl) if _vision_impl else "openai"
        if _vision_fmt == "anthropic":
            import asyncio
            messages = [{
                "role": "user",
                "content": [
                    {"type": "text", "text": _LLM_PROMPT},
                    {"type": "image", "source": {
                        "type": "base64",
                        "media_type": media_type,
                        "data": img_b64,
                    }},
                ],
            }]
        else:
            # OpenAI / Ollama / 兼容格式（能力位缺省值）
            data_uri = f"data:{media_type};base64,{img_b64}"
            messages = [{
                "role": "user",
                "content": [
                    {"type": "text", "text": _LLM_PROMPT},
                    {"type": "image_url", "image_url": {"url": data_uri}},
                ],
            }]

        import asyncio
        from functools import partial
        resp = await asyncio.to_thread(
            partial(client.generate, messages=messages),
        )
        if not resp.success:
            raise RuntimeError(f"LLM 识别失败: {resp.content}")

        # 解析 JSON 响应
        content = resp.content.strip()
        # 去除可能的 markdown 代码块包装
        if content.startswith("```"):
            lines = content.splitlines()
            content = "\n".join(l for l in lines if not l.startswith("```"))

        try:
            parsed = json.loads(content)
        except json.JSONDecodeError:
            # 退化为纯文本
            parsed = {"description": content, "tags": [], "labels": []}

        return {
            "tags": parsed.get("tags", []),
            "description": parsed.get("description", content[:100]),
            "labels": parsed.get("labels", []),
            "scene_type": parsed.get("scene_type", ""),
            "model": f"llm/{model_name}",
            # source 是"这次到底有没有真的看图"的判据：llm=真看了；filename=没看
            "source": "llm",
        }

    # ── Transformers 分类 ──

    async def _classify_transformers(self, image_path: str) -> dict[str, Any]:
        """使用 transformers 图像分类模型。"""
        if self._classifier is None:
            from clipwright.config import settings
            from transformers import pipeline
            kwargs: dict[str, Any] = {
                "task": "image-classification",
                "model": settings.vision_model,
                "top_k": settings.vision_top_k,
            }
            if settings.vision_device:
                kwargs["device"] = settings.vision_device
            self._classifier = pipeline(**kwargs)
            self._classifier_name = settings.vision_model.split("/")[-1]

        result = self._classifier(image_path)
        labels = [r["label"] for r in result]
        scores = [round(r["score"], 4) for r in result]

        tags = self._map_labels_to_tags(labels)
        top_label = labels[0] if labels else ""

        return {
            "tags": tags,
            "description": f"内容: {top_label}",
            "labels": labels[:3],
            "scores": scores[:3],
            "model": self._classifier_name,
            "source": "classifier",
        }

    # ── 保底分析 ──

    def _fallback_analyze(self, image_path: str) -> dict[str, Any]:
        """基于文件名 + 文件元信息的保底分析。"""
        path = Path(image_path)
        stem = path.stem.lower()
        tags: list[str] = []
        name_tags = self._extract_name_tags(stem)
        tags.extend(name_tags)
        info = self._get_image_info(image_path)
        w, h = info.get("width", 0), info.get("height", 0)
        if w > h:
            tags.append("横版")
        elif h > w:
            tags.append("竖版")
        else:
            tags.append("方形")
        return {
            "tags": list(set(tags)),
            "description": f"文件: {path.name} ({w}x{h})",
            "labels": [stem],
            "model": "filename",
            "width": w,
            "height": h,
            # 明确标"没看图"：上层据此把 status 打成 degraded，而不是骗成 ok
            "source": "filename",
        }

    # ── 辅助 ──

    def _map_labels_to_tags(self, labels: list[str]) -> list[str]:
        """将模型输出的英文标签映射到中文。"""
        tags: list[str] = []
        label_text = " ".join(labels).lower()
        for keyword, chinese_tags in _FALLBACK_TAGS.items():
            if keyword in label_text:
                tags.extend(chinese_tags)
        if not tags:
            tags.append(labels[0] if labels else "未知")
        return tags[:6]

    @staticmethod
    def _extract_name_tags(stem: str) -> list[str]:
        """从文件名提取关键词标签。"""
        import re
        parts = re.split(r'[_\-\s]+', stem)
        return [p for p in parts if len(p) > 2 and not p.isdigit()]

    @staticmethod
    def _get_image_info(path: str) -> dict[str, Any]:
        """用 ffprobe 获取图片信息。"""
        try:
            result = subprocess.run(
                ["ffprobe", "-v", "error", "-print_format", "json",
                 "-show_format", "-show_streams", path],
                capture_output=True, text=True, timeout=30,
            )
            data = json.loads(result.stdout)
            info: dict[str, Any] = {"width": 0, "height": 0}
            for stream in data.get("streams", []):
                if stream.get("codec_type") == "video":
                    info["width"] = int(stream.get("width", 0))
                    info["height"] = int(stream.get("height", 0))
                    break
            return info
        except Exception as e:
            logger.debug("ffprobe 失败: %s", e)
            return {"width": 0, "height": 0}

    # ── 时间轴网格两阶段解读（M2-02）──

    @staticmethod
    def _build_vision_messages(
        prompt_text: str, image_paths: list[str], *, vision_fmt: str
    ) -> list[dict[str, Any]]:
        mime_map = {
            ".jpg": "image/jpeg",
            ".jpeg": "image/jpeg",
            ".png": "image/png",
            ".gif": "image/gif",
            ".webp": "image/webp",
        }
        parts: list[dict[str, Any]] = [{"type": "text", "text": prompt_text}]
        for img_path in image_paths:
            p = Path(img_path)
            if not p.is_file():
                continue
            b64 = base64.b64encode(p.read_bytes()).decode("utf-8")
            media_type = mime_map.get(p.suffix.lower(), "image/jpeg")
            if vision_fmt == "anthropic":
                parts.append({
                    "type": "image",
                    "source": {"type": "base64", "media_type": media_type, "data": b64},
                })
            else:
                parts.append({
                    "type": "image_url",
                    "image_url": {"url": f"data:{media_type};base64,{b64}"},
                })
        return [{"role": "user", "content": parts}]

    @staticmethod
    def _strip_json_fences(raw: str) -> str:
        text = str(raw or "").strip()
        if text.startswith("```"):
            lines = text.splitlines()
            text = "\n".join(line for line in lines if not line.strip().startswith("```"))
        return text.strip()

    async def _call_multimodal_json(
        self,
        *,
        system_prompt: str,
        user_text: str,
        image_paths: list[str],
    ) -> dict[str, Any]:
        import asyncio
        from functools import partial
        from clipwright.config import settings
        from clipwright.providers.base import llm_vision_message_format
        from clipwright.services.llm import LLMService, _resolve_llm_provider

        vision_prov = settings.vision_llm_provider or settings.llm_provider
        client = LLMService.build_client(
            provider=vision_prov,
            api_key=settings.vision_llm_api_key or settings.llm_api_key,
            model=settings.vision_llm_model or settings.llm_model,
            base_url=settings.vision_llm_base_url or settings.llm_base_url or "",
            role="vision",
        )
        impl = _resolve_llm_provider(vision_prov)
        vfmt = llm_vision_message_format(impl) if impl else "openai"
        full_prompt = f"{system_prompt}\n\n{user_text}" if system_prompt else user_text
        messages = self._build_vision_messages(full_prompt, image_paths, vision_fmt=vfmt)
        resp = await asyncio.to_thread(partial(client.generate, messages=messages))
        if not resp.success:
            raise RuntimeError(f"视觉模型调用失败: {resp.content}")
        cleaned = self._strip_json_fences(resp.content)
        try:
            data = json.loads(cleaned)
            return data if isinstance(data, dict) else {}
        except json.JSONDecodeError:
            return {"overall_arc": cleaned[:200]}

    @staticmethod
    def ground_grid_overview(
        raw_json: dict[str, Any],
        manifest: Any,
        *,
        mode: str = "overview",
    ) -> Any:
        """把 VLM 输出的格号严格反查 Manifest 锁定到真实时间点与整数 ticks（防幻觉）。"""
        from clipwright.schema.timeline_grid import (
            GridOverviewSummary,
            GridSegmentFinding,
            TimelineGridManifest,
        )
        from clipwright.utils.timebase import seconds_to_ticks

        mf = (
            manifest
            if isinstance(manifest, TimelineGridManifest)
            else TimelineGridManifest.model_validate(manifest)
        )
        cell_map = {c.cell_index: c for c in mf.cells}
        valid_indices = sorted(cell_map.keys())
        warnings: list[str] = []

        if not valid_indices:
            return GridOverviewSummary(
                mode="zoom" if mode == "zoom" else "overview",
                source_path=mf.source_path,
                asset_id=mf.asset_id,
                overall_arc=str(raw_json.get("overall_arc") or ""),
                visual_style=str(raw_json.get("visual_style") or ""),
                grounding_warnings=["Manifest 无可用单元格，无法进行格号反查"],
            )

        min_idx, max_idx = valid_indices[0], valid_indices[-1]
        step = max(0.1, float(mf.interval_sec or 1.0))
        dur = float(mf.duration_sec or 0.0)

        def _clamp_cell(val: Any, field_name: str) -> int | None:
            try:
                num = int(val)
            except (TypeError, ValueError):
                warnings.append(f"忽略非法格号 {field_name}={val!r}")
                return None
            if num < min_idx or num > max_idx:
                clamped = max(min_idx, min(max_idx, num))
                warnings.append(f"格号越界已夹紧 {field_name}: {num} -> {clamped}")
                return clamped
            return num

        def _end_sec_for_cell(c_idx: int) -> float:
            c = cell_map[c_idx]
            nxt = cell_map.get(c_idx + 1)
            if nxt is not None and nxt.timestamp_sec > c.timestamp_sec:
                return round(nxt.timestamp_sec, 4)
            est = c.timestamp_sec + step
            if dur > 0:
                return round(min(dur, est), 4)
            return round(est, 4)

        segments: list[GridSegmentFinding] = []
        for item in raw_json.get("segments") or []:
            if not isinstance(item, dict):
                continue
            cs = _clamp_cell(item.get("cell_start"), "segment.cell_start")
            ce = _clamp_cell(item.get("cell_end", cs), "segment.cell_end")
            if cs is None or ce is None:
                continue
            if ce < cs:
                warnings.append(f"分段起止格号倒置已交换: {cs}..{ce}")
                cs, ce = ce, cs
            st_sec = cell_map[cs].timestamp_sec
            en_sec = _end_sec_for_cell(ce)
            segments.append(GridSegmentFinding(
                label=str(item.get("label") or ""),
                cell_start=cs,
                cell_end=ce,
                start_sec=st_sec,
                end_sec=en_sec,
                start_ticks=seconds_to_ticks(st_sec),
                end_ticks=seconds_to_ticks(en_sec),
                summary=str(item.get("summary") or ""),
                subjects=[str(x) for x in (item.get("subjects") or []) if str(x).strip()],
                visual_mood=str(item.get("visual_mood") or ""),
                usable_for_roles=[str(x) for x in (item.get("usable_for_roles") or []) if str(x).strip()],
            ))

        zoom_ranges: list[dict[str, Any]] = []
        for zr in raw_json.get("recommended_zoom_ranges") or []:
            if not isinstance(zr, dict):
                continue
            cs = _clamp_cell(zr.get("cell_start"), "zoom.cell_start")
            ce = _clamp_cell(zr.get("cell_end", cs), "zoom.cell_end")
            if cs is None or ce is None:
                continue
            if ce < cs:
                cs, ce = ce, cs
            st_sec = cell_map[cs].timestamp_sec
            en_sec = _end_sec_for_cell(ce)
            zoom_ranges.append({
                "cell_start": cs,
                "cell_end": ce,
                "start_sec": st_sec,
                "end_sec": en_sec,
                "start_ticks": seconds_to_ticks(st_sec),
                "end_ticks": seconds_to_ticks(en_sec),
                "reason": str(zr.get("reason") or ""),
            })

        black_cells = sorted({
            c.cell_index for c in mf.cells if c.is_black_frame
        } | {
            int(x) for x in (raw_json.get("black_or_unusable_cells") or [])
            if isinstance(x, int) and x in cell_map
        })

        return GridOverviewSummary(
            mode="zoom" if mode == "zoom" else "overview",
            source_path=mf.source_path,
            asset_id=mf.asset_id,
            overall_arc=str(raw_json.get("overall_arc") or ""),
            visual_style=str(raw_json.get("visual_style") or ""),
            segments=segments,
            recommended_zoom_ranges=zoom_ranges,
            black_or_unusable_cells=black_cells,
            cloud_blocked=False,
            grounding_warnings=warnings,
        )

    async def analyze_timeline_grid(
        self,
        manifest: Any,
        *,
        focus: str = "",
        policy: Any = None,
        mode: str = "overview",
    ) -> Any:
        """基于时间轴网格图与 Manifest 执行两阶段（overview/zoom）视觉理解。

        隐私红线：``policy.allow_cloud_processing == False``（即 ``local_only=True``）时
        绝不向云端 VLM 发送网格图像，直接返回纯本地确定性黑场/亮度摘要并置 ``cloud_blocked=True``。
        """
        from clipwright import prompts
        from clipwright.schema.edit_material import MaterialScopePolicy
        from clipwright.schema.timeline_grid import (
            GridOverviewSummary,
            TimelineGridManifest,
        )

        mf = (
            manifest
            if isinstance(manifest, TimelineGridManifest)
            else TimelineGridManifest.model_validate(manifest)
        )
        eff_policy = (
            policy
            if isinstance(policy, MaterialScopePolicy)
            else (MaterialScopePolicy.model_validate(policy) if isinstance(policy, dict) else MaterialScopePolicy())
        )
        det_black = [c.cell_index for c in mf.cells if c.is_black_frame]

        if not eff_policy.allow_cloud_processing:
            return GridOverviewSummary(
                mode="zoom" if mode == "zoom" else "overview",
                source_path=mf.source_path,
                asset_id=mf.asset_id,
                overall_arc="仅本地模式（local_only=True）：已跳过云端 VLM 读图，仅保留确定性亮度与黑场清单。",
                black_or_unusable_cells=det_black,
                cloud_blocked=True,
                grounding_warnings=["local_only 策略阻断云端视觉请求（零外发）"],
            )

        page_paths = [p.image_path for p in mf.pages if p.image_path and Path(p.image_path).is_file()]
        if not page_paths:
            return GridOverviewSummary(
                mode="zoom" if mode == "zoom" else "overview",
                source_path=mf.source_path,
                asset_id=mf.asset_id,
                overall_arc="网格图文件不存在，无法执行视觉解读。",
                black_or_unusable_cells=det_black,
                grounding_warnings=["未找到可读网格图文件"],
            )

        sys_prompt = (
            prompts.VIDEO_TIMELINE_GRID_ZOOM_SYSTEM
            if mode == "zoom"
            else prompts.VIDEO_TIMELINE_GRID_OVERVIEW_SYSTEM
        )
        cell_table = ", ".join(f"#{c.cell_index:02d}={c.timecode}" for c in mf.cells)
        user_text = (
            f"视频: {Path(mf.source_path).name if mf.source_path else mf.asset_id}\n"
            f"总时长: {mf.duration_sec:.2f}s | 采样区间: [{mf.start_sec:.2f}s, {mf.end_sec:.2f}s) | 步长: {mf.interval_sec:.2f}s\n"
            f"格号时间对照表: {cell_table}\n"
            + (f"重点关注: {focus}\n" if focus else "")
        )
        raw = await self._call_multimodal_json(
            system_prompt=sys_prompt,
            user_text=user_text,
            image_paths=page_paths,
        )
        return self.ground_grid_overview(raw, mf, mode=mode)

    async def triage_preview_grid(
        self,
        manifest: Any,
        *,
        scene_intent: str = "",
        exclusions: list[str] | None = None,
        policy: Any = None,
    ) -> list[dict[str, Any]]:
        """对 `frames_mode` 外部图库候选预览网格做单次批量视觉初筛（严格受 local_only 门控）。"""
        from clipwright import prompts
        from clipwright.schema.edit_material import MaterialScopePolicy
        from clipwright.schema.timeline_grid import TimelineGridManifest

        mf = (
            manifest
            if isinstance(manifest, TimelineGridManifest)
            else TimelineGridManifest.model_validate(manifest)
        )
        eff_policy = (
            policy
            if isinstance(policy, MaterialScopePolicy)
            else (MaterialScopePolicy.model_validate(policy) if isinstance(policy, dict) else MaterialScopePolicy())
        )
        if not eff_policy.allow_cloud_processing:
            return []

        page_paths = [p.image_path for p in mf.pages if p.image_path and Path(p.image_path).is_file()]
        if not page_paths:
            return []

        labels_line = ", ".join(
            f"{c.label or f'#{c.cell_index:02d}'}({c.source_ref})" for c in mf.cells
        )
        excl_line = "、".join(str(x) for x in (exclusions or []) if str(x).strip()) or "无"
        user_text = (
            f"候选格对照: {labels_line}\n"
            f"场景视觉意图: {scene_intent or '通用贴合画面'}\n"
            f"明确排除项(exclusions): {excl_line}\n"
        )
        raw = await self._call_multimodal_json(
            system_prompt=prompts.WEB_PREVIEW_GRID_TRIAGE_SYSTEM,
            user_text=user_text,
            image_paths=page_paths,
        )
        scores = raw.get("scores")
        return [s for s in scores if isinstance(s, dict)] if isinstance(scores, list) else []

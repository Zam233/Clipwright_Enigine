"""AnimationCatalog — 动态动画类型目录，供 StructureAgent / AnimationAgent 查询可用类型。

职责：
1. 从 AnimationRegistry 读取已注册的文字动画和逻辑动画
2. 支持插件通过 HookRegistry 扩展逻辑动画类型
3. 提供 StructureAgent 需要的 prompt 友好的动画类型描述
4. 提供 AnimationAgent 需要的标记 → 类型解析
5. 提供入场/出场关键帧生成
"""

from __future__ import annotations

from typing import Any

from clipwright.animation.registry import AnimationRegistry
from clipwright.config import logger
from clipwright.schema.animation import AnimationType

# 内置逻辑动画（由 DiagramSVG 渲染引擎驱动）
_BUILTIN_LOGIC_ANIMATIONS: list[dict[str, str]] = [
    {"id": "diagram", "name": "箭头", "category": "logic",
     "desc": "展示因果关系 A→B→C，逐元素入场，支持渐变阴影"},
    {"id": "causation", "name": "因果", "category": "logic",
     "desc": "因果链条 A → 导致 → B，逐元素入场"},
    {"id": "comparison", "name": "对比", "category": "logic",
     "desc": "对比两个事物 A vs B，渐变背景 + 逐元素入场"},
    {"id": "sequence", "name": "流程", "category": "logic",
     "desc": "步骤/流程/序列，编号圆圈 + 逐元素入场"},
    {"id": "timeline", "name": "时间线", "category": "logic",
     "desc": "历史演进/项目里程碑，水平时间轴 + 节点"},
    {"id": "tree", "name": "层级", "category": "logic",
     "desc": "分类/组织结构/目录树，根节点 + 子节点"},
    {"id": "venn", "name": "维恩", "category": "logic",
     "desc": "交集/包含关系，双圆重叠图"},
    {"id": "bar_chart", "name": "柱状图", "category": "logic",
     "desc": "数据对比，垂直柱状图"},
    {"id": "pie_chart", "name": "饼图", "category": "logic",
     "desc": "占比分布，扇形 + 图例"},
    {"id": "line_chart", "name": "折线图", "category": "logic",
     "desc": "趋势变化，带面积填充 + 数据点"},
]


class AnimationCatalog:
    """动画类型动态目录。"""

    @staticmethod
    def get_text_animations() -> list[dict[str, Any]]:
        """返回所有可用的文字/屏上动画（TEXT + ONSCREEN 合并，来自 AnimationRegistry）。

        ONSCREEN 动画（弹跳进入/模糊进入等）本质也是文字轨入场动画，
        与 TEXT 合并列出使 StructureAgent 可选、resolve_marker 可解析。

        返回格式:
        [
            {"id": "fade_in", "name": "淡入", "desc": "普通文字出现"},
            {"id": "typewriter", "name": "打字", "desc": "逐字出现"},
            ...
        ]
        """
        defs = (AnimationRegistry.list(AnimationType.TEXT)
                + AnimationRegistry.list(AnimationType.ONSCREEN))
        result: list[dict[str, Any]] = []
        seen_names: set[str] = set()
        for d in defs:
            name = d.name or d.animation_id
            if name in seen_names:
                # 同名去重（TEXT 在前，如 淡入 → text_fade_in 优先）
                continue
            seen_names.add(name)
            result.append({
                "id": d.animation_id,
                "name": name,
                "desc": d.description or "",
            })
        return result

    @staticmethod
    def get_logic_animations() -> list[dict[str, Any]]:
        """返回所有可用的逻辑动画（内置 + 插件扩展 + MG 动画）。"""
        result = list(_BUILTIN_LOGIC_ANIMATIONS)

        # 合并 MG 动画（MGRenderer 从内置 clipwright/animation/mg/templates/ 加载）
        try:
            from clipwright.animation.mg_renderer import MGRenderer
            for mg in MGRenderer.list_animations():
                if not any(r["id"] == mg["id"] for r in result):
                    result.append({
                        "id": mg["id"],
                        "name": mg["name"],
                        "category": "logic",
                        "desc": mg.get("description", ""),
                    })
        except Exception:
            pass

        # 合并 DiagramSVG 支持的图解类型（内置 + 插件注册）
        try:
            from clipwright.animation.diagram_svg import DiagramRenderer
            for p in DiagramRenderer.get_supported_presets():
                pid = p["id"]
                if not any(r["id"] == pid for r in result):
                    result.append({
                        "id": pid,
                        "name": p["name"],
                        "category": "logic",
                        "desc": p["desc"],
                    })
        except Exception:
            pass

        # 尝试从插件扩展逻辑动画类型（老接口，兼容）
        try:
            from clipwright.plugins.hooks import HookRegistry, HookPoint
            ctx = HookRegistry.execute(HookPoint.ANIMATION_CATALOG_EXTEND, {})
            extensions = ctx.get("extensions", [])
            for ext in extensions:
                if isinstance(ext, dict) and "id" in ext:
                    pid = ext["id"]
                    if not any(r["id"] == pid for r in result):
                        result.append({
                            "id": pid,
                            "name": ext.get("name", pid),
                            "category": ext.get("category", "logic"),
                            "desc": ext.get("desc", ""),
                        })
        except Exception:
            pass

        return result

    @staticmethod
    def get_transition_animations() -> list[dict[str, Any]]:
        """返回所有已注册的过渡动画（来自 AnimationRegistry TRANSITION 类型）。"""
        from clipwright.schema.animation import AnimationType
        defs = AnimationRegistry.list(AnimationType.TRANSITION)
        return [
            {"id": d.animation_id, "name": d.name or d.animation_id,
             "desc": d.description or "", "duration_sec": d.duration_sec}
            for d in defs
        ]

    @staticmethod
    def get_text_animations_prompt() -> str:
        """生成 StructureAgent 用的文字动画引导文本。"""
        anims = AnimationCatalog.get_text_animations()
        if not anims:
            return ""
        lines = ["## 文字动画标记（作用于文字轨 clip 的入场/出场）"]
        for a in anims:
            name = a.get("name", a["id"])
            desc = a.get("desc", "")
            lines.append(f"  【文字动画】{name} — {desc}")
        lines.append('格式：在场景 description 中写 【文字动画】动画名：要显示的文字')
        lines.append('示例：description: "以中立风格引入话题 【文字动画】淡入：人工智能正在改变世界"')
        return "\n".join(lines)

    @staticmethod
    def get_logic_animations_prompt() -> str:
        """生成 StructureAgent 用的逻辑动画引导文本。"""
        anims = AnimationCatalog.get_logic_animations()
        if not anims:
            return ""
        lines = ["## 逻辑动画标记（独立创建动画轨，展示逻辑关系）"]
        for a in anims:
            name = a.get("name", a["id"])
            desc = a.get("desc", "")
            lines.append(f"  【逻辑动画】{name} — {desc}")
        lines.append('格式：在场景 description 中写 【逻辑动画】动画名：要展示的概念')
        lines.append('示例：description: "技术发展演进 【逻辑动画】箭头：机器学习→深度学习→强化学习"')
        return "\n".join(lines)

    # 别名表：旧广告名/LLM 简称 → 已注册动画 id（命名漂移兼容）
    # 如「弹跳」→「弹跳进入」(scale_bounce)，「左推」→ push_left (transition)
    _MARKER_ALIASES: dict[str, tuple[str, str]] = {
        # 文字/屏上动画简称
        "弹跳": ("scale_bounce", "text"),
        "模糊": ("blur_in", "text"),
        "旋转": ("rotate_in", "text"),
        "脉冲": ("pulse", "text"),
        "放大": ("scale_in", "text"),
        "缩放": ("scale_in", "text"),
        "震动": ("shake", "text"),
        "下滑": ("slide_down", "text"),
        "左滑": ("slide_left", "text"),
        "右滑": ("slide_right", "text"),
        # 转场动画简称
        "淡入淡出": ("crossfade", "transition"),
        "左推": ("push_left", "transition"),
        "右推": ("push_right", "transition"),
        "左擦除": ("wipe_left", "transition"),
        "故障": ("glitch", "transition"),
        "像素溶解": ("pixel_dissolve", "transition"),
    }

    @staticmethod
    def resolve_marker(marker_text: str, expected_type: str = "") -> dict[str, Any]:
        """将标记文字解析为 {type, anim_id, name}。

        支持模糊匹配：精确 name → 别名 → 包含匹配 → id 匹配。
        若传入 expected_type（"text" | "logic" | "transition"），
        仅在对应类别中匹配且未命中时回落到同类别默认动画（避免逻辑/转场动画被
        强行改写为 text_fade_in）。
        """
        marker_text = (marker_text or "").strip()

        # 0. 特殊标记优先匹配 — mg_dynamic 触发 LLM 动态 MG 引擎
        if marker_text == "mg_dynamic":
            return {"type": "logic", "anim_id": "mg_dynamic", "name": "LLM 动态 MG"}

        def _search_in_type(target_type: str) -> dict[str, Any] | None:
            if target_type == "text":
                anims = AnimationCatalog.get_text_animations()
            elif target_type == "logic":
                anims = AnimationCatalog.get_logic_animations()
            elif target_type == "transition":
                anims = AnimationCatalog.get_transition_animations()
            else:
                return None

            # 1. 精确 name
            for a in anims:
                if a["name"] == marker_text:
                    return {"type": target_type, "anim_id": a["id"], "name": a["name"]}

            # 2. 别名
            alias = AnimationCatalog._MARKER_ALIASES.get(marker_text)
            if alias and alias[1] == target_type:
                anim_id, anim_type = alias
                for a in anims:
                    if a["id"] == anim_id:
                        return {"type": anim_type, "anim_id": anim_id, "name": a["name"]}
                logger.warning(
                    "AnimationCatalog: 别名 '%s' 指向未注册动画 '%s', 使用 keyframes 兜底",
                    marker_text, anim_id,
                )
                return {"type": anim_type, "anim_id": anim_id, "name": marker_text}

            # 3. 包含匹配
            if marker_text:
                for a in anims:
                    if a["name"] in marker_text or marker_text in a["name"]:
                        return {"type": target_type, "anim_id": a["id"], "name": a["name"]}

            # 4. id 匹配
            for a in anims:
                if a["id"] == marker_text:
                    return {"type": target_type, "anim_id": a["id"], "name": a["name"]}

            return None

        if expected_type in ("text", "logic", "transition"):
            matched = _search_in_type(expected_type)
            if matched is not None:
                return matched
            if expected_type == "logic":
                logger.warning(
                    "AnimationCatalog: 未匹配逻辑动画 '%s', 回退到 mg_dynamic",
                    marker_text,
                )
                return {"type": "logic", "anim_id": "mg_dynamic", "name": "LLM 动态 MG"}
            if expected_type == "transition":
                logger.warning(
                    "AnimationCatalog: 未匹配转场动画 '%s', 回退到 crossfade",
                    marker_text,
                )
                return {"type": "transition", "anim_id": "crossfade", "name": "淡入淡出"}
            logger.warning("AnimationCatalog: 未匹配文字动画 '%s', 回退到淡入", marker_text)
            return {"type": "text", "anim_id": "text_fade_in", "name": "淡入"}

        # expected_type == ""（如旧格式 【动画】 或外部直接调用）：保持原有跨类查找顺序
        # 1. 精确 name 匹配（文字/屏上 → 逻辑 → 转场）
        for a in AnimationCatalog.get_text_animations():
            if a["name"] == marker_text:
                return {"type": "text", "anim_id": a["id"], "name": a["name"]}
        for a in AnimationCatalog.get_logic_animations():
            if a["name"] == marker_text:
                return {"type": "logic", "anim_id": a["id"], "name": a["name"]}
        for a in AnimationCatalog.get_transition_animations():
            if a["name"] == marker_text:
                return {"type": "transition", "anim_id": a["id"], "name": a["name"]}

        # 2. 别名匹配（旧广告名/简称 → 注册动画）
        alias = AnimationCatalog._MARKER_ALIASES.get(marker_text)
        if alias:
            anim_id, anim_type = alias
            for a in AnimationCatalog.get_text_animations():
                if a["id"] == anim_id:
                    return {"type": anim_type, "anim_id": anim_id, "name": a["name"]}
            for a in AnimationCatalog.get_transition_animations():
                if a["id"] == anim_id:
                    return {"type": anim_type, "anim_id": anim_id, "name": a["name"]}
            # 别名指向未注册动画（如 shake 无 def）→ 仍返回 text 让 keyframes 兜底
            logger.warning("AnimationCatalog: 别名 '%s' 指向未注册动画 '%s', 使用 keyframes 兜底",
                           marker_text, anim_id)
            return {"type": anim_type, "anim_id": anim_id, "name": marker_text}

        # 3. 包含匹配（处理 LLM 加括号/后缀的情况如 "淡入(发光)"）
        if marker_text:
            for a in AnimationCatalog.get_text_animations():
                if a["name"] in marker_text or marker_text in a["name"]:
                    return {"type": "text", "anim_id": a["id"], "name": a["name"]}
            for a in AnimationCatalog.get_logic_animations():
                if a["name"] in marker_text or marker_text in a["name"]:
                    return {"type": "logic", "anim_id": a["id"], "name": a["name"]}
            for a in AnimationCatalog.get_transition_animations():
                if a["name"] in marker_text or marker_text in a["name"]:
                    return {"type": "transition", "anim_id": a["id"], "name": a["name"]}

        # 4. id 匹配
        for a in AnimationCatalog.get_text_animations():
            if a["id"] == marker_text:
                return {"type": "text", "anim_id": a["id"], "name": a["name"]}
        for a in AnimationCatalog.get_logic_animations():
            if a["id"] == marker_text:
                return {"type": "logic", "anim_id": a["id"], "name": a["name"]}
        for a in AnimationCatalog.get_transition_animations():
            if a["id"] == marker_text:
                return {"type": "transition", "anim_id": a["id"], "name": a["name"]}

        # 默认回退
        logger.warning("AnimationCatalog: 未匹配标记 '%s', 回退到淡入", marker_text)
        return {"type": "text", "anim_id": "text_fade_in", "name": "淡入"}

    @staticmethod
    def parse_marker_from_description(desc: str) -> list[dict[str, Any]]:
        """从场景描述中解析所有的动画标记（按出现顺序从左到右扫描）。

        支持格式:
        - 【文字动画】淡入：要显示的文字
        - 【文字动画】打字 — 引言
        - 【逻辑动画】箭头：A→B→C
        - 【逻辑动画】mg_dynamic:{"description":"...","text":"A|B"}（支持多行 JSON 与尾随标点）
        - 【转场动画】淡入淡出 / 【过渡动画】淡入淡出 / 【转场】左推
        - 【动画】淡入（向后兼容）

        Returns:
            [{"type": "text", "anim_id": "text_fade_in", "name": "淡入",
              "text": "要显示的文字", "full_match": "【文字动画】淡入"}, ...]
        """
        import json as _json
        import re

        if not desc or not isinstance(desc, str):
            return []

        tag_re = re.compile(
            r'【(文字动画|逻辑动画|转场动画|过渡动画|转场|动画)】([^：:—\-:\s【\r\n，。；、！？,.;!?]+)'
        )
        next_tag_re = re.compile(
            r'【(?:文字动画|逻辑动画|转场动画|过渡动画|转场|动画)】'
        )
        tag_to_type = {
            "文字动画": "text",
            "逻辑动画": "logic",
            "转场动画": "transition",
            "过渡动画": "transition",
            "转场": "transition",
            "动画": "",
        }
        decoder = _json.JSONDecoder()
        results: list[dict[str, Any]] = []
        pos = 0

        while pos < len(desc):
            m = tag_re.search(desc, pos)
            if not m:
                break

            tag_kind = m.group(1)
            name = m.group(2).strip()
            forced_type = tag_to_type.get(tag_kind, "")
            tail = desc[m.end():]
            next_pos = m.end()
            text = ""

            sep_m = re.match(r'^[ \t]*([：:—\-:])[ \t]*', tail)
            if sep_m:
                after_sep_start = m.end() + sep_m.end()
                after_sep = desc[after_sep_start:]
                json_offset = 0
                if not after_sep.startswith("{") and sep_m.group(1) in (":", "："):
                    nl_json = re.match(r'^\r?\n[ \t]*\{', after_sep)
                    if nl_json:
                        json_offset = nl_json.end() - 1
                json_tail = after_sep[json_offset:]
                if json_tail.startswith("{"):
                    try:
                        payload, json_end = decoder.raw_decode(json_tail)
                    except Exception:
                        payload = None
                        json_end = 0
                    if isinstance(payload, dict):
                        info = AnimationCatalog.resolve_marker(
                            name, expected_type=forced_type
                        )
                        if forced_type:
                            info["type"] = forced_type
                        payload_text = payload.get("text", "") or ""
                        payload_desc = payload.get("description", "") or ""
                        if payload_text:
                            info["text"] = payload_text
                        elif payload_desc:
                            # 无 text 字段 → 回退到 description（截断），绝不保留原始 JSON
                            info["text"] = payload_desc[:50]
                        info["description"] = payload_desc
                        info["style"] = payload.get("style", "") or ""
                        info["payload"] = payload
                        if "data" in payload:
                            info["data"] = payload["data"]
                        info["full_match"] = m.group(0)
                        results.append(info)
                        pos = after_sep_start + json_offset + json_end
                        continue

                    # 损坏的 JSON：不得吞掉后续标记或把原始 { 片段泄露为屏上文字
                    bound_candidates: list[int] = []
                    nt = next_tag_re.search(json_tail)
                    if nt:
                        bound_candidates.append(nt.start())
                    nl_m = re.search(r'\r?\n', json_tail)
                    if nl_m:
                        bound_candidates.append(nl_m.start())
                    end_idx = min(bound_candidates) if bound_candidates else len(json_tail)
                    next_pos = after_sep_start + json_offset + end_idx
                else:
                    bound_candidates = []
                    nt = next_tag_re.search(after_sep)
                    if nt:
                        bound_candidates.append(nt.start())
                    nl_m = re.search(r'\r?\n', after_sep)
                    if nl_m:
                        bound_candidates.append(nl_m.start())
                    end_idx = min(bound_candidates) if bound_candidates else len(after_sep)
                    text = after_sep[:end_idx].strip()
                    next_pos = after_sep_start + end_idx
            else:
                ws_m = re.match(r'^[ \t]+(\S+)', tail)
                if ws_m:
                    token = ws_m.group(1)
                    if not next_tag_re.match(token) and not token.startswith("{"):
                        nt_in_tok = next_tag_re.search(token)
                        if nt_in_tok:
                            text = token[:nt_in_tok.start()].strip()
                            next_pos = m.end() + ws_m.start(1) + nt_in_tok.start()
                        else:
                            text = token.strip()
                            next_pos = m.end() + ws_m.end()

            info = AnimationCatalog.resolve_marker(name, expected_type=forced_type)
            if forced_type:
                info["type"] = forced_type
            if text:
                info["text"] = text
            info["full_match"] = m.group(0)
            results.append(info)
            pos = max(next_pos, m.end())

        return results

    # ── 入场关键帧定义 ──────────────────────────────────

    _ENTRANCE_KEYFRAMES: dict[str, list[dict]] = {
        "text_fade_in": [
            {"time": 0, "properties": {"opacity": 0}},
            {"time": 0.4, "properties": {"opacity": 1}},
        ],
        "text_slide_up": [
            {"time": 0, "properties": {"opacity": 0, "translate_y": 30}},
            {"time": 0.5, "properties": {"opacity": 1, "translate_y": 0}},
        ],
        "fade_in": [
            {"time": 0, "properties": {"opacity": 0}},
            {"time": 0.5, "properties": {"opacity": 1}},
        ],
        "fade_out": [
            {"time": 0, "properties": {"opacity": 1}},
            {"time": 0.5, "properties": {"opacity": 0}},
        ],
        "slide_up_in": [
            {"time": 0, "properties": {"opacity": 0, "translate_y": 60}},
            {"time": 0.6, "properties": {"opacity": 1, "translate_y": 0}},
        ],
        "slide_down_out": [
            {"time": 0, "properties": {"opacity": 1, "translate_y": 0}},
            {"time": 0.5, "properties": {"opacity": 0, "translate_y": 60}},
        ],
        "slide_left_in": [
            {"time": 0, "properties": {"opacity": 0, "translate_x": -80}},
            {"time": 0.5, "properties": {"opacity": 1, "translate_x": 0}},
        ],
        "scale_in": [
            {"time": 0, "properties": {"opacity": 0, "scale_x": 0.5, "scale_y": 0.5}},
            {"time": 0.4, "properties": {"opacity": 1, "scale_x": 1.0, "scale_y": 1.0}},
        ],
        "slide_down": [
            {"time": 0, "properties": {"opacity": 0, "translate_y": -30}},
            {"time": 0.5, "properties": {"opacity": 1, "translate_y": 0}},
        ],
        "slide_left": [
            {"time": 0, "properties": {"opacity": 0, "translate_x": 50}},
            {"time": 0.5, "properties": {"opacity": 1, "translate_x": 0}},
        ],
        "slide_right": [
            {"time": 0, "properties": {"opacity": 0, "translate_x": -50}},
            {"time": 0.5, "properties": {"opacity": 1, "translate_x": 0}},
        ],
        "typewriter": [
            {"time": 0, "properties": {"opacity": 0}},
            {"time": 0.01, "properties": {"opacity": 1}},
        ],
        "char_by_char": [
            {"time": 0, "properties": {"opacity": 0}},
            {"time": 0.01, "properties": {"opacity": 1}},
        ],
        "highlight_flash": [
            {"time": 0, "properties": {"opacity": 1}},
            {"time": 0.1, "properties": {"opacity": 0.4}},
            {"time": 0.2, "properties": {"opacity": 1}},
            {"time": 0.3, "properties": {"opacity": 0.4}},
            {"time": 0.4, "properties": {"opacity": 1}},
        ],
        "shake": [
            {"time": 0, "properties": {"opacity": 1, "translate_x": 0}},
            {"time": 0.08, "properties": {"translate_x": -4}},
            {"time": 0.16, "properties": {"translate_x": 4}},
            {"time": 0.24, "properties": {"translate_x": -2}},
            {"time": 0.32, "properties": {"opacity": 1, "translate_x": 0}},
        ],
        "scale_bounce": [
            {"time": 0, "properties": {"opacity": 0, "scale_x": 0.0, "scale_y": 0.0}},
            {"time": 0.5, "properties": {"opacity": 1, "scale_x": 1.15, "scale_y": 1.15}},
            {"time": 0.8, "properties": {"opacity": 1, "scale_x": 0.95, "scale_y": 0.95}},
            {"time": 1.0, "properties": {"opacity": 1, "scale_x": 1.0, "scale_y": 1.0}},
        ],
        "blur_in": [
            {"time": 0, "properties": {"opacity": 0, "blur": 12}},
            {"time": 0.3, "properties": {"opacity": 0, "blur": 12}},
            {"time": 0.8, "properties": {"opacity": 1, "blur": 0}},
        ],
        "rotate_in": [
            {"time": 0, "properties": {"opacity": 0, "rotate": -45}},
            {"time": 0.3, "properties": {"opacity": 1, "rotate": 5}},
            {"time": 0.5, "properties": {"opacity": 1, "rotate": 0}},
        ],
        "pulse": [
            {"time": 0, "properties": {"opacity": 1, "scale_x": 1.0, "scale_y": 1.0}},
            {"time": 0.25, "properties": {"scale_x": 1.2, "scale_y": 1.2, "opacity": 0.8}},
            {"time": 0.5, "properties": {"scale_x": 1.0, "scale_y": 1.0, "opacity": 1}},
            {"time": 0.75, "properties": {"scale_x": 1.2, "scale_y": 1.2, "opacity": 0.8}},
            {"time": 1.0, "properties": {"scale_x": 1.0, "scale_y": 1.0, "opacity": 1}},
        ],
        # ── Shotcraft 变体（Todo 11 / C5c）──────────────────
        # 径向聚光 + scale 1→1.05 落定 hold（radial spotlight + scale settle + hold）
        "spotlight": [
            {"time": 0, "properties": {"opacity": 0, "scale_x": 1.0, "scale_y": 1.0}},
            {"time": 0.5, "properties": {"opacity": 1, "scale_x": 1.05, "scale_y": 1.05}},
        ],
        # 多元素错峰 0.25s（multi-element stagger 0.25s）
        "row_stagger": [
            {"time": 0, "properties": {"opacity": 0, "translate_y": 24}},
            {"time": 0.25, "properties": {"opacity": 1, "translate_y": 0}},
        ],
        # translate/rotate 翻入 + ease-out（flip-in with ease-out）
        "deal_in": [
            {"time": 0, "properties": {"opacity": 0, "translate_y": 40, "rotate": 10}},
            {"time": 0.5, "properties": {"opacity": 1, "translate_y": 0, "rotate": 0}},
        ],
    }

    # drawtext 无法模拟的属性列表（scale_x/scale_y 被 render 转为 fontsize 表达式，仍可工作）
    _DRAWTEXT_UNSUPPORTED_PROPS = {"rotate", "blur"}

    # ── CSS 动画定义（用于 Hyperframes HTML 渲染） ─────────

    _CSS_ANIMATIONS: dict[str, dict] = {
        "text_fade_in": {
            "class": "hf-fade-in",
            "keyframes": "@keyframes hf-fade-in { 0% { opacity: 0; } 100% { opacity: 1; } }",
            "duration": 0.5, "easing": "ease-out",
        },
        "fade_in": {
            "class": "hf-fade-in",
            "keyframes": "@keyframes hf-fade-in { 0% { opacity: 0; } 100% { opacity: 1; } }",
            "duration": 0.5, "easing": "ease-out",
        },
        "fade_out": {
            "class": "hf-fade-out",
            "keyframes": "@keyframes hf-fade-out { 0% { opacity: 1; } 100% { opacity: 0; } }",
            "duration": 0.5, "easing": "ease-in",
        },
        "slide_up_in": {
            "class": "hf-slide-up-in",
            "keyframes": ("@keyframes hf-slide-up-in { 0% { opacity: 0; "
                          "transform: translate(-50%,-50%) translateY(60px); } "
                          "100% { opacity: 1; transform: translate(-50%,-50%) translateY(0); } }"),
            "duration": 0.6, "easing": "ease-out-cubic",
        },
        "slide_down_out": {
            "class": "hf-slide-down-out",
            "keyframes": ("@keyframes hf-slide-down-out { 0% { opacity: 1; "
                          "transform: translate(-50%,-50%) translateY(0); } "
                          "100% { opacity: 0; transform: translate(-50%,-50%) translateY(60px); } }"),
            "duration": 0.5, "easing": "ease-in-cubic",
        },
        "slide_left_in": {
            "class": "hf-slide-left-in",
            "keyframes": ("@keyframes hf-slide-left-in { 0% { opacity: 0; "
                          "transform: translate(-50%,-50%) translateX(-80px); } "
                          "100% { opacity: 1; transform: translate(-50%,-50%) translateX(0); } }"),
            "duration": 0.5, "easing": "ease-out-cubic",
        },
        "scale_in": {
            "class": "hf-scale-in",
            "keyframes": ("@keyframes hf-scale-in { 0% { opacity: 0; "
                          "transform: translate(-50%,-50%) scale(0.5); } "
                          "100% { opacity: 1; transform: translate(-50%,-50%) scale(1); } }"),
            "duration": 0.4, "easing": "ease-out-quad",
        },
        "typewriter": {
            "class": "hf-typewriter",
            "keyframes": "@keyframes hf-typewriter { 0% { clip-path: inset(0 100% 0 0); } 100% { clip-path: inset(0 0 0 0); } }",
            "duration": 1.5, "easing": "ease-out",
        },
        "char_by_char": {
            "class": "hf-typewriter",
            "keyframes": "@keyframes hf-typewriter { 0% { clip-path: inset(0 100% 0 0); } 100% { clip-path: inset(0 0 0 0); } }",
            "duration": 1.5, "easing": "ease-out",
        },
        "text_slide_up": {
            "class": "hf-slide-up",
            "keyframes": "@keyframes hf-slide-up { 0% { opacity: 0; transform: translate(-50%,-50%) translateY(30px); } 100% { opacity: 1; transform: translate(-50%,-50%) translateY(0); } }",
            "duration": 0.5, "easing": "ease-out",
        },
        "slide_up": {
            "class": "hf-slide-up",
            "keyframes": "@keyframes hf-slide-up { 0% { opacity: 0; transform: translate(-50%,-50%) translateY(30px); } 100% { opacity: 1; transform: translate(-50%,-50%) translateY(0); } }",
            "duration": 0.5, "easing": "ease-out",
        },
        "slide_down": {
            "class": "hf-slide-down",
            "keyframes": "@keyframes hf-slide-down { 0% { opacity: 0; transform: translate(-50%,-50%) translateY(-30px); } 100% { opacity: 1; transform: translate(-50%,-50%) translateY(0); } }",
            "duration": 0.5, "easing": "ease-out",
        },
        "slide_left": {
            "class": "hf-slide-left",
            "keyframes": "@keyframes hf-slide-left { 0% { opacity: 0; transform: translate(-50%,-50%) translateX(50px); } 100% { opacity: 1; transform: translate(-50%,-50%) translateX(0); } }",
            "duration": 0.5, "easing": "ease-out",
        },
        "slide_right": {
            "class": "hf-slide-right",
            "keyframes": "@keyframes hf-slide-right { 0% { opacity: 0; transform: translate(-50%,-50%) translateX(-50px); } 100% { opacity: 1; transform: translate(-50%,-50%) translateX(0); } }",
            "duration": 0.5, "easing": "ease-out",
        },
        "zoom_in": {
            "class": "hf-zoom-in",
            "keyframes": "@keyframes hf-zoom-in { 0% { opacity: 0; transform: translate(-50%,-50%) scale(0.5); } 100% { opacity: 1; transform: translate(-50%,-50%) scale(1); } }",
            "duration": 0.5, "easing": "ease-out",
        },
        "scale_bounce": {
            "class": "hf-scale-bounce",
            "keyframes": "@keyframes hf-scale-bounce { 0% { opacity: 0; transform: translate(-50%,-50%) scale(0); } 50% { opacity: 1; transform: translate(-50%,-50%) scale(1.15); } 80% { transform: translate(-50%,-50%) scale(0.95); } 100% { opacity: 1; transform: translate(-50%,-50%) scale(1); } }",
            "duration": 1.0, "easing": "ease-out",
        },
        "rotate_in": {
            "class": "hf-rotate-in",
            "keyframes": "@keyframes hf-rotate-in { 0% { opacity: 0; transform: translate(-50%,-50%) rotate(-45deg); } 100% { opacity: 1; transform: translate(-50%,-50%) rotate(0); } }",
            "duration": 0.5, "easing": "ease-out",
        },
        "blur_in": {
            "class": "hf-blur-in",
            "keyframes": "@keyframes hf-blur-in { 0% { filter: blur(12px); opacity: 0; } 30% { filter: blur(12px); opacity: 0; } 100% { filter: blur(0); opacity: 1; } }",
            "duration": 0.8, "easing": "ease-out",
        },
        "shake": {
            "class": "hf-shake",
            "keyframes": "@keyframes hf-shake { 0%, 100% { transform: translate(-50%,-50%) translateX(0); } 20% { transform: translate(-50%,-50%) translateX(-4px); } 40% { transform: translate(-50%,-50%) translateX(4px); } 60% { transform: translate(-50%,-50%) translateX(-2px); } 80% { transform: translate(-50%,-50%) translateX(0); } }",
            "duration": 0.4, "easing": "ease-in-out",
        },
        "pulse": {
            "class": "hf-pulse",
            "keyframes": "@keyframes hf-pulse { 0%, 100% { opacity: 1; transform: translate(-50%,-50%) scale(1); } 50% { opacity: 0.8; transform: translate(-50%,-50%) scale(1.2); } }",
            "duration": 0.6, "easing": "ease-in-out",
        },
        "highlight_flash": {
            "class": "hf-glowing",
            "keyframes": "@keyframes hf-glowing { 0%, 100% { filter: brightness(1); } 50% { filter: brightness(1.5); } }",
            "duration": 0.4, "easing": "ease-in-out",
        },
        "glow": {
            "class": "hf-glowing",
            "keyframes": "@keyframes hf-glowing { 0%, 100% { filter: brightness(1); } 50% { filter: brightness(1.5); } }",
            "duration": 0.6, "easing": "ease-in-out",
        },
        # ── Shotcraft 关键帧（Todo 11 / C5c）──────────────────
        # hf-spotlight — 径向聚光 + scale 1→1.05 落定 hold
        "spotlight": {
            "class": "hf-spotlight",
            "keyframes": "@keyframes hf-spotlight { 0% { opacity: 0; transform: translate(-50%,-50%) scale(1); } 35% { opacity: 1; transform: translate(-50%,-50%) scale(1.05); filter: brightness(1.6); } 100% { opacity: 1; transform: translate(-50%,-50%) scale(1.05); filter: brightness(1); } }",
            "duration": 0.8, "easing": "ease-out",
        },
        "mg_spotlight_hero_card": {
            "class": "hf-spotlight",
            "keyframes": "@keyframes hf-spotlight { 0% { opacity: 0; transform: translate(-50%,-50%) scale(1); } 35% { opacity: 1; transform: translate(-50%,-50%) scale(1.05); filter: brightness(1.6); } 100% { opacity: 1; transform: translate(-50%,-50%) scale(1.05); filter: brightness(1); } }",
            "duration": 0.8, "easing": "ease-out",
        },
        # hf-row-stagger — 多元素错峰 0.25s
        "row_stagger": {
            "class": "hf-row-stagger",
            "keyframes": "@keyframes hf-row-stagger { 0% { opacity: 0; transform: translate(-50%,-50%) translateY(24px); } 100% { opacity: 1; transform: translate(-50%,-50%) translateY(0); } }",
            "duration": 0.25, "easing": "ease-out",
        },
        "mg_row_embed": {
            "class": "hf-row-stagger",
            "keyframes": "@keyframes hf-row-stagger { 0% { opacity: 0; transform: translate(-50%,-50%) translateY(24px); } 100% { opacity: 1; transform: translate(-50%,-50%) translateY(0); } }",
            "duration": 0.25, "easing": "ease-out",
        },
        # hf-deal-in — translate/rotate 翻入 + ease-out
        "deal_in": {
            "class": "hf-deal-in",
            "keyframes": "@keyframes hf-deal-in { 0% { opacity: 0; transform: translate(-50%,-50%) translateY(60px) rotate(10deg); } 100% { opacity: 1; transform: translate(-50%,-50%) translateY(0) rotate(0); } }",
            "duration": 0.5, "easing": "ease-out",
        },
        "mg_deck_deal_flyin": {
            "class": "hf-deal-in",
            "keyframes": "@keyframes hf-deal-in { 0% { opacity: 0; transform: translate(-50%,-50%) translateY(60px) rotate(10deg); } 100% { opacity: 1; transform: translate(-50%,-50%) translateY(0) rotate(0); } }",
            "duration": 0.5, "easing": "ease-out",
        },
    }

    _CSS_EXIT_KEYFRAMES = (
        "@keyframes hf-fade-out {"
        "  0% { opacity: 1; }"
        "  100% { opacity: 0; }"
        "}"
        "@keyframes hf-diagram-reveal {"
        "  0% { visibility: hidden; }"
        "  100% { visibility: visible; }"
        "}"
    )

    @staticmethod
    def get_css_animation(anim_id: str) -> dict:
        """返回 CSS 动画定义，找不到时回退到淡入。"""
        return AnimationCatalog._CSS_ANIMATIONS.get(
            anim_id,
            AnimationCatalog._CSS_ANIMATIONS.get("text_fade_in", {
                "class": "hf-fade-in",
                "keyframes": "",
                "duration": 0.5, "easing": "ease-out",
            }),
        )

    @staticmethod
    def get_css_keyframes_all() -> str:
        """返回所有 CSS @keyframes 定义 + 出口淡出。"""
        import re

        seen: set[str] = set()
        seen_names: set[str] = set(
            re.findall(r"@keyframes\s+([A-Za-z0-9_-]+)", AnimationCatalog._CSS_EXIT_KEYFRAMES)
        )
        parts = [AnimationCatalog._CSS_EXIT_KEYFRAMES]
        for anim in AnimationCatalog._CSS_ANIMATIONS.values():
            kfs = anim.get("keyframes", "")
            if not kfs or kfs in seen:
                continue
            names = re.findall(r"@keyframes\s+([A-Za-z0-9_-]+)", kfs)
            if names and all(n in seen_names for n in names):
                continue
            parts.append(kfs)
            seen.add(kfs)
            seen_names.update(names)
        return "\n".join(parts)

    @staticmethod
    def build_full_keyframes(
        anim_id: str, clip_start: float, clip_duration: float
    ) -> list[dict]:
        """生成完整的关键帧序列：入场 + 保持 + 出场（淡出）。

        返回的 keyframe 时间均为绝对时间（视频时间轴）。

        Args:
            anim_id: 动画 ID（如 "text_fade_in"）
            clip_start: clip 在时间轴上的起始时间（秒）
            clip_duration: clip 持续时间（秒）

        Returns:
            [{"time": sec, "properties": {prop: val}}, ...]
        """
        entrance = AnimationCatalog._ENTRANCE_KEYFRAMES.get(anim_id, [
            {"time": 0, "properties": {"opacity": 0}},
            {"time": 0.4, "properties": {"opacity": 1}},
        ])

        # 入场结束时间
        entrance_end = max(kf["time"] for kf in entrance) if entrance else 0.5
        entrance_end = max(entrance_end, 0.3)

        # 出场时长
        exit_dur = min(0.3, clip_duration * 0.15)
        exit_dur = max(exit_dur, 0.15)

        full: list[dict] = []

        # 1. 入场阶段（时间相对 clip_start 偏移）
        for kf in entrance:
            full.append({
                "time": round(clip_start + kf["time"], 2),
                "properties": dict(kf["properties"]),
            })

        # 2. 保持阶段（入场结束 → 出场开始）
        # 入场最后一个 keyframe 的时间即入场结束时间
        entrance_end_abs = clip_start + entrance_end
        exit_start = clip_start + clip_duration - exit_dur

        hold_props = dict(entrance[-1]["properties"])
        hold_props["opacity"] = 1

        # 如果入场结束 < 出场开始，且有足够间隔，添加保持段
        # 注意：entrance 最后一个 keyframe 已经覆盖了 entrance_end_abs 时刻
        # 所以如果入场结束 == 出场开始，不需要额外 hold keyframes
        if exit_start > entrance_end_abs + 0.1:
            full.append({"time": round(exit_start, 2), "properties": hold_props})

        # 3. 出场（淡出）
        exit_end_props = dict(entrance[-1]["properties"])
        exit_end_props["opacity"] = 0

        full.append({"time": round(clip_start + clip_duration, 2), "properties": exit_end_props})

        return full

    @staticmethod
    def get_unsupported_properties(anim_id: str) -> set[str]:
        """返回该动画 ID 中 drawtext 不支持的属性列表。"""
        entrance = AnimationCatalog._ENTRANCE_KEYFRAMES.get(anim_id, [])
        all_props = set()
        for kf in entrance:
            all_props.update(kf.get("properties", {}).keys())
        unsupported = all_props & AnimationCatalog._DRAWTEXT_UNSUPPORTED_PROPS
        return unsupported

    @staticmethod
    def get_entrance_duration(anim_id: str) -> float:
        """返回动画的入场持续时间（秒）。"""
        entrance = AnimationCatalog._ENTRANCE_KEYFRAMES.get(anim_id, [
            {"time": 0, "properties": {"opacity": 0}},
            {"time": 0.4, "properties": {"opacity": 1}},
        ])
        return max(kf["time"] for kf in entrance) if entrance else 0.5

    @staticmethod
    def resolve_persona_style(
        visual_config: dict | None, extra_params: dict | None = None
    ) -> dict[str, Any]:
        """从 Persona 视觉配置中解析文字样式参数。

        Returns:
            {"font_size": int, "font_color": str, "position": str}
        """
        # 只接受显式传入的 visual_config / extra_params；不再从
        # extra_params["visual_config"] 二次兜底（该键已由 visual_context 统一装配，
        # 这里的旧兜底等于第二套来源，容易与 persona 装配结果不一致）。
        config = visual_config or extra_params or {}

        return {
            "font_size": config.get("text_font_size", 48),
            "font_color": config.get("text_color", "#ffffff"),
            "position": config.get("text_position", "bottom"),
            "stroke_width": config.get("text_stroke_width", 1),
            "stroke_color": config.get("text_stroke_color", "#000000"),
            "bg_opacity": config.get("text_bg_opacity", 0.0),
        }

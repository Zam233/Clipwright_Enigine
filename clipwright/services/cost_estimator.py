"""执行前报价聚合框架（M3-BE-1 · Engine 纯聚合器）。

严守插件化边界：
- Engine **绝不写死任何厂商或模型单价**；
- 各项单价必须来自各 Provider / Tool 插件自声明的 `unit_price_usd` 元数据；
- 未声明单价的项如实记入 `unknown_cost_items`，不伪造 0 元报价。
"""

from __future__ import annotations

from typing import Any, Optional

from clipwright.schema.requirements import PlanQuote


def estimate_plan_quote(
    plan: dict[str, Any],
    *,
    plugin_unit_prices: Optional[dict[str, float]] = None,
) -> PlanQuote:
    """基于规划书幕数/镜数/时长 + 插件自声明单价表产出执行前预估报价。"""
    prices = dict(plugin_unit_prices or {})
    scenes = [s for s in (plan.get("scenes") or []) if isinstance(s, dict)]
    scene_count = int(plan.get("scene_count") or len(scenes) or 0)
    shot_count = sum(
        int(s.get("shot_count") or len(s.get("shots") or []) or 1)
        for s in scenes
    ) or scene_count
    total_dur = float(plan.get("total_duration_sec") or 0.0)
    if total_dur <= 0 and scenes:
        total_dur = sum(float(s.get("duration_sec") or s.get("duration") or 0.0) for s in scenes)

    items_spec = [
        ("scene_plan_llm", max(1, scene_count), "幕分镜规划 LLM 调用"),
        ("scene_produce_llm", max(1, scene_count), "幕制作 Subagent 调用"),
        ("visual_judge", max(1, shot_count), "VLM 视觉体检抽检"),
        ("animation_codegen", max(0, sum(1 for s in scenes if s.get("needs_animation") or s.get("animation"))), "动画两阶段生成"),
    ]

    min_cost = 0.0
    max_cost = 0.0
    unknown: list[str] = []
    breakdown: list[dict[str, Any]] = []

    for key, units, label in items_spec:
        if units <= 0:
            continue
        unit_price = prices.get(key)
        if unit_price is None or unit_price < 0:
            unknown.append(key)
            breakdown.append({
                "key": key,
                "label": label,
                "units": units,
                "unit_price_usd": None,
                "cost_unknown": True,
            })
        else:
            lo = round(units * float(unit_price) * 0.85, 4)
            hi = round(units * float(unit_price) * 1.35, 4)
            min_cost += lo
            max_cost += hi
            breakdown.append({
                "key": key,
                "label": label,
                "units": units,
                "unit_price_usd": float(unit_price),
                "estimated_min_usd": lo,
                "estimated_max_usd": hi,
                "cost_unknown": False,
            })

    # 墙钟预估按并发窗口（默认 4–6 并发）折算
    waves = max(1.0, scene_count / 5.0)
    wall_min = round(waves * 35.0 + total_dur * 0.15, 1)
    wall_max = round(waves * 75.0 + total_dur * 0.35, 1)

    return PlanQuote(
        scene_count=scene_count,
        shot_count=shot_count,
        estimated_duration_sec=round(total_dur, 1),
        estimated_wall_sec_min=wall_min,
        estimated_wall_sec_max=wall_max,
        estimated_cost_usd_min=round(min_cost, 4),
        estimated_cost_usd_max=round(max_cost, 4),
        unknown_cost_items=unknown,
        breakdown=breakdown,
    )


def collect_plugin_unit_prices() -> dict[str, float]:
    """从当前已注册 Tool / 插件收集自声明单价（绝不写死任何厂商价格）。"""
    out: dict[str, float] = {}
    try:
        from clipwright.tool.registry import get_tool_registry

        registry = get_tool_registry()
        for tool in registry.list_tools():
            cap = str(getattr(tool, "capability", "") or getattr(tool, "name", "") or "").strip()
            price = getattr(tool, "unit_price_usd", None)
            if cap and isinstance(price, (int, float)) and price >= 0:
                out[cap] = float(price)
    except Exception:
        pass
    return out

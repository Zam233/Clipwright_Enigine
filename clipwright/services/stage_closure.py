"""阶段硬依赖与自愈闭包（PRD §3.7；M2-BE 软性编排解耦）。

**为什么要有独立的一份**：依赖关系原来只存在于老编排器的 DAG 里，而那个模块已在 M3
物理删除。主 Agent 要能回答"阶段重做之后该连带重做谁"，
这件事不能靠 LLM 记性——必须由代码保证。

M2-BE 软性编排（B2.3–B2.5）之后，视频类型的 `stage_orchestration` 只是软建议，
这里**只保留真实硬数据前提**：
- `structure → material`（分镜骨架 → 候选素材）；
- `structure → edit`（脚本分镜是剪辑必需输入，素材可选）；
- `structure → audio`（脚本骨架可先产出配音时间轴；也兼容已有 timeline 后置配音）；
- `animation` 不再硬依赖 `edit`（audio-first / edit-first 都可提供时间线）；
- `quality` 不再硬依赖 `animation`/`audio`（timeline 数据前提由 stage_inputs 校验，
  且任一 edit/animation/audio 阶段合并都会刷新 final_timeline）。
时间线按轨合并保护既有轨（`stage_merge`），因此重做 edit/animation/audio 不会再把
旁白/字幕/动画互相覆盖丢失；传递闭包仍排除 quality（它是裁判，不是被重做的环节）。
"""

from __future__ import annotations

from typing import Any, Iterable

from clipwright.config import logger

#: 同一 (stage, 降级指纹) 允许的重派次数（含第一次）。超过后要求写收据收尾，
#: 否则“确定性失败 → 质检再报 → 再重派”会无限循环（2026-11-15 E2E 实测）。
MAX_REPLAN_PER_FINGERPRINT = 2

#: 阶段硬数据依赖（老编排器 DAG 已删除，这里是唯一真值；软编排建议不在此强制）
STAGE_DEPS: dict[str, tuple[str, ...]] = {
    "structure": (),
    "material": ("structure",),
    "edit": ("structure",),
    "animation": (),
    "audio": ("structure",),
    "quality": (),
}

#: 执行顺序（拓扑序，稳定的常量而不是算出来的，便于日志与断言对齐）
EXECUTION_ORDER: tuple[str, ...] = (
    "structure", "material", "edit", "animation", "audio", "quality",
)


def downstream_of(stage: str) -> list[str]:
    """直接依赖 `stage` 的阶段（一层）。"""
    return [a for a, deps in STAGE_DEPS.items() if stage in deps]


def closure(stage: str) -> list[str]:
    """需要连带重做的下游**传递闭包**（按执行序返回，不含 quality）。"""
    rev: dict[str, set[str]] = {a: set() for a in STAGE_DEPS}
    for dep, bases in STAGE_DEPS.items():
        for base in bases:
            rev.setdefault(base, set()).add(dep)

    closed: set[str] = set()
    frontier = list(rev.get(stage, set()))
    while frontier:
        cur = frontier.pop()
        if cur == "quality" or cur in closed:
            continue
        closed.add(cur)
        frontier.extend(rev.get(cur, set()))
    return [a for a in EXECUTION_ORDER if a in closed]


def replan_plan(redo_agent: str) -> list[str]:
    """质检建议重做时，主 Agent 应该派发的阶段序列（含被重做的那个）。"""
    stage = str(redo_agent or "").strip()
    if stage not in STAGE_DEPS:
        return []
    return [stage] + closure(stage)


def validate_plan(stages: Iterable[str]) -> list[str]:
    """校验一串阶段是否满足依赖（缺前置则返回缺失前置，空列表=合法）。"""
    have: set[str] = set()
    missing: list[str] = []
    for stage in stages:
        for dep in STAGE_DEPS.get(str(stage), ()):
            if dep not in have and dep not in missing:
                missing.append(dep)
        have.add(str(stage))
    return missing


# ── 能力层入口（主 Agent 可调）─────────────────────────────


async def run(task, step) -> dict:  # noqa: ANN001 — 与其它 capability 同签名
    """`replan_closure` / `validate_stage_plan` 能力。"""
    from clipwright.config import settings

    if str(getattr(settings, "agent_mode", "off") or "off").lower() != "on":
        return {
            "status": "refused",
            "error": "agent_mode != on：自愈闭包仅在主 Agent 模式下可用",
            "failure": {"category": "policy_refused", "retryable": "needs_human",
                        "blocking_point": "agent_mode != on", "evidence": []},
        }
    args = dict(getattr(step, "args", {}) or {})
    capability = str(getattr(step, "capability", ""))

    if capability == "validate_stage_plan":
        stages = [str(s) for s in (args.get("stages") or [])]
        if not stages:
            return {"status": "refused", "error": "validate_stage_plan 需要 stages 列表"}
        missing = validate_plan(stages)
        return {
            "status": "ok",
            "output": {"stages": stages, "missing_upstream": missing,
                       "ok": not missing},
        }

    redo = str(args.get("redo_agent") or "").strip()
    if not redo:
        return {
            "status": "refused",
            "error": "replan_closure 需要 redo_agent（质检给出的建议重做阶段）",
            "failure": {"category": "input_insufficient", "retryable": "needs_human",
                        "blocking_point": "缺少 redo_agent", "evidence": []},
        }
    if redo not in STAGE_DEPS:
        return {
            "status": "refused",
            "error": f"未知阶段 {redo}（可选：{'/'.join(EXECUTION_ORDER)}）",
        }
    fingerprint = str(args.get("fingerprint") or args.get("degradation") or "").strip()
    key = f"{redo}|{fingerprint or 'default'}"
    counts: dict[str, int] = getattr(task, "_replan_counts", None) or {}
    attempts = int(counts.get(key, 0))
    if attempts >= MAX_REPLAN_PER_FINGERPRINT:
        logger.warning(
            "replan_closure: %s 的降级指纹 %r 已重派 %d 次，停止重跑并要求收据",
            redo, fingerprint or "default", attempts,
        )
        return {
            "status": "ok",
            "output": {
                "redo_agent": redo,
                "stages": [],
                "exhausted": True,
                "attempts": attempts,
                "reason": (
                    f"{redo} 的同一降级已经重派 {attempts} 次仍未消除——确定性失败，"
                    "继续重跑只会重复同样结果。请按降级接受收据收尾（在结论里标注该项），"
                    "不要再次调用 replan_closure。"
                ),
            },
        }
    counts[key] = attempts + 1
    try:
        setattr(task, "_replan_counts", counts)
    except Exception:  # noqa: BLE001 — task 不可写时退化；调用方仍受本轮逻辑约束
        pass
    plan = replan_plan(redo)
    return {
        "status": "ok",
        "output": {
            "redo_agent": redo,
            "stages": plan,
            "attempt": attempts + 1,
            "max_attempts": MAX_REPLAN_PER_FINGERPRINT,
            "reason": ("重做一个阶段按硬数据前提联动其下游；时间线共轨合并会保护既有轨，"
                       "edit/animation/audio 互不覆写；quality 是裁判，永远不进闭包"),
        },
    }


__all__ = [
    "EXECUTION_ORDER",
    "STAGE_DEPS",
    "closure",
    "downstream_of",
    "replan_plan",
    "run",
    "validate_plan",
]

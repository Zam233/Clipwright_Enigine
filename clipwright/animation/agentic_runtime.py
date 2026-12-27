"""M2 runtime: bind AnimationAgent decisions to Tool/Skill loop.

M2 B2.2 真视觉闭环：
- `capture_preview_frames` 产出真实抽帧（可带背景合成）后，强制经 `visual_judge`
  做确定性硬检 + 可选 VLM 审片；
- 视觉未通过时按 `failure_id` / `observation` 生成 findings 调 `revise_mg` 定向修复；
- 修复后重新 preview → capture → visual_judge 复检，最多 `MAX_REVISE_ROUNDS=2` 轮；
- 通过后清理 FailureLedger 旧失败记录；持续缺陷达上限不可 `can_final()`，不伪造通过。
"""
from __future__ import annotations

import re
from pathlib import Path
from typing import Any, Awaitable, Callable

from clipwright.animation.agent_tools import call_animation_tool
from clipwright.animation.agentic_loop import AgentAction, LoopResult, run_agentic_loop
from clipwright.animation.agentic.adapters import observation_from_result
from clipwright.animation.agentic.ledger import FailureLedger
from clipwright.animation.prompt_skills import SKILLS, compose_skills

_THINK_RE = re.compile(r"<think>.*?</think>", re.DOTALL | re.IGNORECASE)
_BLOCKING_LEVELS = ("error", "blocking", "fatal", "critical")


DECIDE_SYSTEM = """你是 AnimationAgent 的导演循环。决定文字颜色/背景前，必须先 read_file 查看给定的真实背景帧；不要凭 palette 猜颜色。生成 mg_def 后必须 preview_html → capture_preview_frames → visual_judge（必要时 inspect_frames）；有 blocking findings / 视觉体检未通过必须 revise_mg 并按 failure_id 定向修复后重新抽帧复检；没有视觉证据或仍有未解决缺陷时禁止 final。观察里没有 mg_def 时禁止 final。
根据目标与已有观察，选择下一步：
- tool：调用一个动画工具；
- skill：加载一个方法论/规则包；
- final：完成，交给交付/QA。
只输出 JSON：{"kind":"tool|skill|final","name":"...","args":{},"reason":"..."}
不要输出 markdown。args 必须简短；不要复述目标。"""


def mg_fingerprint(mg_def: Any) -> str:
    """mg_def 的稳定指纹（sha256 前 16 位），用于把视觉证据钉在具体版本上。"""
    import hashlib
    import json

    raw = json.dumps(mg_def or {}, ensure_ascii=False, sort_keys=True, default=str)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def _evidence_sha(obs: Any) -> str:
    data = obs.data if hasattr(obs, "data") else (obs if isinstance(obs, dict) else {})
    return str((data or {}).get("evidence_sha") or "")


def _vision_available() -> bool:
    """视觉质检能力是否可用（未配 vision 模型 = 不可用，不伪造通过）。"""
    try:
        from clipwright.config import settings

        return bool(str(getattr(settings, "vision_llm_model", "") or "").strip())
    except Exception:  # noqa: BLE001 — 配置读不到按不可用
        return False


def _valid_frame_paths(data: dict[str, Any]) -> list[str]:
    """从抽帧观察数据中提取真实存在的帧文件路径。"""
    for key in ("frames", "composited_frames", "raw_frames"):
        raw = data.get(key)
        if not isinstance(raw, list):
            continue
        out: list[str] = []
        for item in raw:
            p = item.get("path") if isinstance(item, dict) else item
            if p and Path(str(p)).is_file():
                out.append(str(p))
        if out:
            return out
    return []


def _visual_findings(obs: Any) -> list[dict[str, Any]]:
    """把 visual_judge 的 blocking issues / findings 归一成 revise_mg 的定向修复清单。"""
    data = obs.data if hasattr(obs, "data") else (obs if isinstance(obs, dict) else {})
    if not isinstance(data, dict):
        return []
    out: list[dict[str, Any]] = []
    issues = data.get("issues")
    if isinstance(issues, list) and issues:
        for it in issues:
            if not isinstance(it, dict):
                continue
            sev = str(it.get("severity") or "error").strip().lower()
            if sev not in _BLOCKING_LEVELS:
                continue
            out.append(
                {
                    "failure_id": str(it.get("failure_id") or it.get("code") or ""),
                    "code": str(it.get("code") or ""),
                    "severity": "blocking",
                    "category": str(it.get("dimension") or it.get("category") or "visual"),
                    "observation": str(
                        it.get("message") or it.get("observation") or it.get("code") or "visual defect"
                    ),
                    "suggested_fix": str(it.get("suggested_fix") or ""),
                }
            )
        return out
    findings = data.get("findings")
    if isinstance(findings, list):
        for it in findings:
            if not isinstance(it, dict):
                continue
            if str(it.get("severity") or "blocking").strip().lower() not in _BLOCKING_LEVELS:
                continue
            out.append(
                {
                    "failure_id": str(it.get("failure_id") or it.get("code") or ""),
                    "code": str(it.get("code") or ""),
                    "severity": "blocking",
                    "category": str(it.get("category") or it.get("dimension") or "visual"),
                    "observation": str(it.get("observation") or it.get("message") or ""),
                    "suggested_fix": str(it.get("suggested_fix") or ""),
                }
            )
    return out


def _visual_verdict_passed(obs: Any) -> bool:
    data = obs.data if hasattr(obs, "data") else (obs if isinstance(obs, dict) else {})
    if not isinstance(data, dict):
        return False
    if str(data.get("status") or "").strip().lower() in ("failed", "blocked"):
        return False
    if data.get("passed") is False:
        return False
    if _visual_findings(obs):
        return False
    if data.get("error"):
        return False
    if data.get("success") is False:
        return False
    if data.get("passed") is True:
        return True
    # 兼容旧观测/fake 输出：无 blocking findings、无 error，视为通过
    return True


def _visual_degradation_reason(data: Any, *, v_mode: str) -> str:
    """Return a non-blocking evidence degradation reason, if any."""
    if not isinstance(data, dict):
        return ""
    if str(data.get("status") or "").strip().lower() == "degraded":
        reasons = data.get("degraded_reasons") or []
        if isinstance(reasons, list) and reasons:
            return ",".join(str(item) for item in reasons if str(item).strip())
        return "visual_evidence_degraded"
    if str(data.get("evidence_status") or "") == "incomplete_background":
        return "incomplete_background"
    if v_mode == "full_vlm" and isinstance(data.get("vlm"), dict):
        vlm = data["vlm"]
        if vlm.get("attempted") and not vlm.get("used"):
            return "vlm_fallback_deterministic"
        if not vlm.get("used"):
            return "vlm_unavailable"
    return ""


class AnimationAgentRuntime:
    #: 视觉缺陷最多修复轮次（1..2；持续缺陷达上限后不可 can_final）
    MAX_REVISE_ROUNDS: int = 2

    def __init__(self, *, max_rounds: int = 3, max_calls: int = 8,
                 default_args: dict[str, Any] | None = None, require_mg: bool = True) -> None:
        self.max_rounds = max_rounds
        self.max_calls = max_calls
        self.default_args = dict(default_args or {})
        self.require_mg = require_mg
        from clipwright.animation.agent_tool_impl import install_animation_tool_handlers
        install_animation_tool_handlers()

    async def decide_with_llm(self, llm: Any, goal: str, observations: list[Any]) -> AgentAction:
        """Prefer provider-native tool calls; never parse a free-form JSON blob if tools exist."""
        from clipwright.animation.agent_tools import list_animation_tools
        tools = [t for t in list_animation_tools() if t.name != "render_preview"]
        _props = {
            "workspace_tree": {"root": {"type": "string"}, "glob": {"type": "string"},
                               "max_depth": {"type": "integer"}, "include_dirs": {"type": "boolean"}},
            "read_file": {"root": {"type": "string"}, "path": {"type": "string"},
                          "mode": {"type": "string", "enum": ["text", "image", "binary", "json"]}},
            "generate_mg": {"description": {"type": "string"}, "text_content": {"type": "string"},
                            "background_mode": {"type": "string", "enum": ["transparent", "color", "image"]},
                            "background_value": {"type": "string"},
                            "background_reason": {"type": "string"},
                            "allow_opaque_background": {"type": "boolean"}},
            "preview_html": {"mg_def": {"type": "object"}, "params": {"type": "object"},
                             "width": {"type": "integer"}, "height": {"type": "integer"},
                             "fps": {"type": "number"}},
            "capture_preview_frames": {"html_path": {"type": "string"}, "times": {"type": "array"},
                                       "duration_sec": {"type": "number"},
                                       "width": {"type": "integer"}, "height": {"type": "integer"},
                                       "background": {"type": "string"},
                                       "background_paths": {"type": "array"},
                                       "background_frames": {"type": "array"}},
            "visual_judge": {"mg_def": {"type": "object"}, "texts": {"type": "array"},
                             "frame_paths": {"type": "array"},
                             "mode": {"type": "string", "enum": ["fast_deterministic", "full_vlm"]}},
            "revise_mg": {"mg_def": {"type": "object"}, "findings": {"type": "array"},
                          "brief": {"type": "string"}},
            "set_clip_framing": {
                "clip_id": {"type": "string"},
                "framing_keyframes": {"type": "array", "items": {"type": "object"}},
                "dry_run": {"type": "boolean"},
            },
        }
        schemas = [{
            "type": "function",
            "function": {
                "name": t.name,
                "description": t.description,
                "parameters": {"type": "object", "properties": _props.get(t.name, {}),
                               "additionalProperties": True},
            },
        } for t in tools]
        schemas.append({"type": "function", "function": {
            "name": "final", "description": "结束本轮，交付当前 mg_def",
            "parameters": {"type": "object", "properties": {}, "additionalProperties": True},
        }})
        obs_text = "\n".join(str(o) for o in observations[-6:]) or "（无）"
        prompt = f"目标：{goal}\n\n已有观察：\n{obs_text}\n\n选择下一个工具调用。"
        resp = await llm.generate(
            messages=[{"role": "system", "content": DECIDE_SYSTEM},
                      {"role": "user", "content": prompt}],
            tools=schemas,
        )
        calls = getattr(resp, "tool_calls", None) or []
        if calls:
            tc = calls[0]
            name = str(getattr(tc, "name", "") or "")
            raw_args = getattr(tc, "arguments", "")
            try:
                import json
                if raw_args is None or raw_args == "":
                    args: Any = {}
                elif isinstance(raw_args, str):
                    args = json.loads(raw_args)
                elif isinstance(raw_args, dict):
                    args = dict(raw_args)
                else:
                    return AgentAction("tool", "generate_mg", {}, "tool args 非对象，回退生成")
                if not isinstance(args, dict):
                    return AgentAction("tool", "generate_mg", {}, "tool args 非字典，回退生成")
            except Exception:
                return AgentAction("tool", "generate_mg", {}, "tool args 无法解析，回退生成")
            if name == "final":
                return AgentAction("final", "", {}, "model final")
            if name:
                return AgentAction("tool", name, args, "")
        # Provider without tool-calling: fall back to a single explicit final/parse path.
        import json
        raw = _THINK_RE.sub("", str(getattr(resp, "content", "") or "")).strip()
        start_i, end_i = raw.find("{"), raw.rfind("}")
        if start_i < 0 or end_i <= start_i:
            return AgentAction("tool", "generate_mg", {}, "decision JSON 缺失，回退生成")
        try:
            data = json.loads(raw[start_i:end_i + 1])
        except Exception:
            return AgentAction("tool", "generate_mg", {}, "decision JSON 无法解析，回退生成")
        if not isinstance(data, dict):
            return AgentAction("tool", "generate_mg", {}, "decision JSON 非对象，回退生成")
        if str(data.get("kind")) == "final":
            return AgentAction("final", "", {}, str(data.get("reason") or ""))
        raw_a = data.get("args")
        safe_args = dict(raw_a) if isinstance(raw_a, dict) else {}
        return AgentAction("tool", str(data.get("name") or "generate_mg"),
                           safe_args, str(data.get("reason") or ""))

    async def run(
        self,
        decide: Callable[[list[Any]], Awaitable[AgentAction]],
        *,
        category: str = "",
        shot_type: str = "",
        needs: set[str] | None = None,
        seed_observations: list[Any] | None = None,
    ) -> LoopResult:
        async def load_skill(name: str) -> dict[str, Any]:
            return {"skill": name, "prompt": compose_skills(category=category or name, shot_type=shot_type, needs=needs)}

        ledger = FailureLedger()
        state: dict[str, Any] = {
            "sha": "",
            "visual_revise_rounds": 0,
            "visual_failed_sha": "",
        }
        for _seed in (seed_observations or []):
            _d = _seed.data if hasattr(_seed, "data") else {}
            if isinstance(_d, dict):
                if _d.get("mg_def"):
                    state["sha"] = mg_fingerprint(_d["mg_def"])
                _d.setdefault("evidence_sha", state["sha"])
            ledger.add(_seed)

        async def execute(name: str, args: dict[str, Any]) -> Any:
            merged = {**self.default_args, **args}
            raw_result = await call_animation_tool(name, **merged)
            obs = observation_from_result(name, raw_result)
            data = obs.data if hasattr(obs, "data") else {}
            if isinstance(data, dict):
                if name == "generate_mg" and data.get("mg_def") and (getattr(obs, "ok", False) or not state["sha"]):
                    new_sha = mg_fingerprint(data["mg_def"])
                    if new_sha != state["sha"]:
                        # 仅当 generate_mg 真正产生新版本时重置修订计数；visual_judge 通过不清零，
                        # 避免 visual pass + inspect 持续 blocking 绕过 MAX_REVISE_ROUNDS 上限。
                        state["sha"] = new_sha
                        state["visual_revise_rounds"] = 0
                        state["visual_failed_sha"] = ""
                elif name == "revise_mg" and getattr(obs, "ok", False) and data.get("mg_def"):
                    state["sha"] = mg_fingerprint(data["mg_def"])
                # 证据钉在当前版本：版本一变，旧 preview/frames/inspect/visual 全部失效
                data["evidence_sha"] = state["sha"]
            ledger.add(obs)
            if name == "visual_judge" and _visual_verdict_passed(obs):
                # 视觉复检通过：清理已消解的历史失败记录（同 sha 的视觉失败由 ledger 同工具恢复消解）；
                # 注意：不得清零 visual_revise_rounds（修订预算跨 visual/inspect 共享，直到新版本生成）。
                ledger.clear_resolved()
            return obs

        async def guarded(observations: list[Any]) -> AgentAction:
            action = await decide(observations)
            def data_of(o: Any) -> dict[str, Any]:
                return o.data if hasattr(o, "data") else (o if isinstance(o, dict) else {})

            mg_idx = -1
            for i, o in enumerate(observations):
                if getattr(o, "tool", "") == "revise_mg" and not getattr(o, "ok", True):
                    continue
                if data_of(o).get("mg_def"):
                    mg_idx = i
            mg_obs = observations[mg_idx] if mg_idx >= 0 else None
            current_sha = state["sha"] or (
                mg_fingerprint(data_of(mg_obs)["mg_def"]) if mg_obs is not None else "")

            def _bound(tool: str) -> Any:
                for i in range(len(observations) - 1, -1, -1):
                    o = observations[i]
                    if getattr(o, "tool", "") != tool:
                        continue
                    if i <= mg_idx:
                        continue
                    if current_sha and _evidence_sha(o) == current_sha:
                        return o
                return None

            html_obs = _bound("preview_html")
            frame_obs = _bound("capture_preview_frames")
            inspect_obs = _bound("inspect_frames")
            visual_obs = _bound("visual_judge")
            cap_rev = max(1, min(int(getattr(self, "MAX_REVISE_ROUNDS", 2) or 2), 2))
            v_mode = str(
                self.default_args.get("visual_judge_mode") or "fast_deterministic"
            ).strip().lower()
            require_inspect = bool(self.default_args.get("require_vision_inspect")) or v_mode == "full_vlm"

            def _revise_action(findings: list[dict[str, Any]], reason: str) -> AgentAction:
                return AgentAction(
                    "tool",
                    "revise_mg",
                    {"mg_def": data_of(mg_obs)["mg_def"], "findings": findings},
                    reason,
                )

            def _blocking_inspect_findings() -> list[dict[str, Any]]:
                raw = data_of(inspect_obs).get("findings") if inspect_obs is not None else []
                out: list[dict[str, Any]] = []
                for f in raw or []:
                    if isinstance(f, dict) and str(f.get("severity") or "") == "blocking":
                        item = dict(f)
                        if not item.get("observation"):
                            item["observation"] = str(item.get("message") or "blocking visual finding")
                        out.append(item)
                return out

            if action.kind == "final":
                if not mg_obs:
                    return AgentAction("tool", "generate_mg", {}, "还没有 mg_def")
                if not html_obs:
                    mg_d = data_of(mg_obs)["mg_def"]
                    p_args: dict[str, Any] = {"mg_def": mg_d}
                    if "width" not in self.default_args and mg_d.get("width"):
                        p_args["width"] = mg_d["width"]
                    if "height" not in self.default_args and mg_d.get("height"):
                        p_args["height"] = mg_d["height"]
                    if "fps" not in self.default_args and mg_d.get("fps"):
                        p_args["fps"] = mg_d["fps"]
                    return AgentAction("tool", "preview_html", p_args, "先做浏览器预览")
                if not frame_obs:
                    mg_d = data_of(mg_obs)["mg_def"]
                    c_args: dict[str, Any] = {"html_path": data_of(html_obs).get("path", "")}
                    dur = (
                        mg_d.get("duration_sec")
                        or self.default_args.get("duration_s")
                        or self.default_args.get("duration_sec")
                    )
                    if dur:
                        c_args["duration_sec"] = dur
                    w = self.default_args.get("width") or mg_d.get("width") or data_of(html_obs).get("width")
                    h = self.default_args.get("height") or mg_d.get("height") or data_of(html_obs).get("height")
                    if w:
                        c_args["width"] = w
                    if h:
                        c_args["height"] = h
                    return AgentAction("tool", "capture_preview_frames", c_args, "还没有抽帧证据")

                # ── 真视觉闭环：有真实抽帧 → 强制 visual_judge → 未通过按 failure_id 修复（≤2轮）──
                valid_frames = _valid_frame_paths(data_of(frame_obs))
                if valid_frames and visual_obs is None:
                    v_args: dict[str, Any] = {
                        "mg_def": data_of(mg_obs)["mg_def"],
                        "frame_paths": valid_frames,
                        "mode": v_mode,
                        "evidence_status": str(
                            data_of(frame_obs).get("evidence_status") or "complete"
                        ),
                    }
                    raw_times = data_of(frame_obs).get("times")
                    if isinstance(raw_times, list) and len(raw_times) == len(valid_frames):
                        v_args["frame_times"] = raw_times
                    return AgentAction(
                        "tool", "visual_judge", v_args, "对真实抽帧执行确定性+可选 VLM 视觉体检"
                    )
                if visual_obs is None and not valid_frames:
                    # capture_preview_frames 没有产出可读帧时不能把测试当成已通过。
                    if bool(self.default_args.get("review_only")):
                        return action if action.kind == "final" else AgentAction(
                            "final", "", {}, "复核模式缺少可读抽帧证据，按降级返回"
                        )
                    if not ledger.can_final():
                        return AgentAction("tool", "generate_mg", {}, "缺少可读抽帧证据")
                    return AgentAction("final", "", {}, "抽帧证据不可用，按降级记录")
                if visual_obs is not None and not _visual_verdict_passed(visual_obs):
                    findings = _visual_findings(visual_obs)
                    if not findings:
                        findings = [{"observation": "visual_judge 未通过"}]
                    state["visual_failed_sha"] = current_sha
                    if state["visual_revise_rounds"] < cap_rev:
                        state["visual_revise_rounds"] += 1
                        return _revise_action(
                            findings,
                            f"视觉体检未通过（第 {state['visual_revise_rounds']}/{cap_rev} 轮按 failure_id 定向修复）",
                        )
                    # 达最大修复轮次仍有缺陷：不可 can_final；透传 final 由后置状态改写为 failed
                    return AgentAction(
                        "final", "", {}, "视觉缺陷在最大修复轮次后仍未消除（不可通过）"
                    )

                if inspect_obs is None:
                    if not (require_inspect and _vision_available() and valid_frames):
                        if not ledger.can_final():
                            if bool(self.default_args.get("review_only")):
                                return action
                            return AgentAction("tool", "generate_mg", {}, "存在未解决失败")
                        return action
                    return AgentAction("tool", "inspect_frames",
                                       {"frames": data_of(frame_obs).get("frames", []), "brief": ""},
                                       "full_vlm 档位补充 vision 质检")
                inspect_blocking = _blocking_inspect_findings()
                if inspect_blocking:
                    if state["visual_revise_rounds"] < cap_rev:
                        state["visual_revise_rounds"] += 1
                        return _revise_action(
                            inspect_blocking,
                            f"inspect 仍有 blocking findings（第 {state['visual_revise_rounds']}/{cap_rev} 轮）",
                        )
                    return AgentAction(
                        "final", "", {}, "blocking findings 在最大修复轮次后仍未消除（不可通过）"
                    )
                if not ledger.can_final():
                    if bool(self.default_args.get("review_only")):
                        return action
                    return AgentAction("tool", "generate_mg", {}, "存在未解决失败")
            if action.kind == "final" and not ledger.can_final():
                if bool(self.default_args.get("review_only")):
                    return action
                return AgentAction("tool", "generate_mg", {}, "存在未解决失败")
            return action

        result = await run_agentic_loop(
            decide=guarded,
            execute_tool=execute,
            load_skill=load_skill,
            max_rounds=self.max_rounds,
            max_calls=self.max_calls,
            initial_observations=seed_observations,
        )
        has_mg = any(
            (o.data if hasattr(o, "data") else o).get("mg_def")
            for o in result.observations
            if isinstance(o, dict) or hasattr(o, "data")
        )
        if self.require_mg and not has_mg:
            # 旧实现会在循环结束后偷偷补生成一次并标 "recovered"——那不是 agent 的决定，
            # 也会绕过预算。这里如实判失败，由调用方回退旧引擎或重派。
            result.status = "failed"
            result.error = result.error or "no_mg_def"
            result.observations.append({"tool": "generate_mg", "error": "no_mg_def",
                                        "kind": "failure"})
            return result

        if has_mg:
            current_sha = state["sha"]
            inspect_obs = next(
                (
                    o for o in reversed(result.observations)
                    if getattr(o, "tool", "") == "inspect_frames"
                    and (not current_sha or _evidence_sha(o) == current_sha)
                ),
                None,
            )
            visual_obs = next(
                (
                    o for o in reversed(result.observations)
                    if getattr(o, "tool", "") == "visual_judge"
                    and (not current_sha or _evidence_sha(o) == current_sha)
                ),
                None,
            )
            visual_data = (
                visual_obs.data if hasattr(visual_obs, "data")
                else (visual_obs if isinstance(visual_obs, dict) else {})
            ) or {}
            visual_ok = visual_obs is not None and _visual_verdict_passed(visual_obs)
            v_mode = str(
                self.default_args.get("visual_judge_mode") or "fast_deterministic"
            ).strip().lower()
            degraded_reason = _visual_degradation_reason(visual_data, v_mode=v_mode) if visual_ok else ""
            inspect_blocking_left = False
            if inspect_obs is not None:
                inspect_data = (
                    inspect_obs.data if hasattr(inspect_obs, "data")
                    else (inspect_obs if isinstance(inspect_obs, dict) else {})
                ) or {}
                inspect_findings = inspect_data.get("findings") or []
                inspect_blocking_left = any(
                    isinstance(f, dict) and str(f.get("severity") or "") == "blocking"
                    for f in inspect_findings
                )
            if visual_ok and degraded_reason:
                result.observations.append({
                    "kind": "visual_degraded",
                    "reason": degraded_reason,
                    "impact": "视觉检查仅完成部分证据，交付状态降级",
                })
                if result.status == "ok":
                    result.status = "degraded"
            elif visual_obs is None and not inspect_blocking_left:
                reason = "vision_unavailable" if not _vision_available() else "visual_judge_missing"
                result.observations.append({
                    "kind": "unverified_visual",
                    "reason": reason,
                    "impact": "动画视觉未经质检，交付为 degraded",
                })
                if result.status == "ok":
                    result.status = "degraded"
            unresolved = ledger.unresolved()
            if unresolved or inspect_blocking_left or (visual_obs is not None and not visual_ok):
                result.status = "failed"
                if not result.error:
                    if visual_obs is not None and not visual_ok:
                        result.error = "visual_unresolved"
                    else:
                        result.error = "unresolved_failures"
                if unresolved:
                    result.observations.append({
                        "kind": "unresolved_failures",
                        "failures": [f.to_dict() for f in unresolved[:10]],
                    })
        return result

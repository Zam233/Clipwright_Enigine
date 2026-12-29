"""阶段输入装配（PRD §3.4）：把老编排器 `_dispatch` 里的隐性知识搬成显式函数。

管线时代这段逻辑藏在 `PipelineOrchestratorV2._dispatch`（约 70 行 if/elif）里，
只有走管线才能用。主 Agent 派阶段时必须能复用同一套装配规则，否则两侧会漂移
（同一个 `MaterialInput`，一处填 `script_skeleton`、另一处填 `scenes`）。

**缺键不猜**：必需的键缺失时抛 `StageInputMissing`，由调用方回报
`failure.category="input_insufficient"` 并告诉主 Agent 该先派哪一步。
"""

from __future__ import annotations

from typing import Any, Iterable

from clipwright.config import logger
from clipwright.schema.agent import AgentContext

#: 各阶段的**必需**黑板键（缺则 input_insufficient）
#: M2-B5 软编排：edit 不再强制 candidate_clips（允许纯动画/口播原片时间线），
#: audio 可仅凭 script_skeleton 先行（见 REQUIRED_ANY_OF），quality 仍要求 timeline。
REQUIRED_KEYS: dict[str, tuple[str, ...]] = {
    "requirements": (),
    "structure": (),
    "material": ("script_skeleton",),
    "edit": ("script_skeleton",),
    "animation": (),
    "audio": (),
    "quality": ("timeline",),
}

#: 允许"任一组合满足即可"的必需输入组（外层是候选组合，内层是组合内必须同时具备的键）。
#: 例如 audio 只需 script_skeleton 或 timeline 二者之一；animation 可直接从分镜构造锚点。
REQUIRED_ANY_OF: dict[str, tuple[tuple[str, ...], ...]] = {
    "audio": (("script_skeleton",), ("timeline",)),
    "animation": (("timeline",), ("script_skeleton",)),
}

#: 缺某个键时该先派哪个阶段（给主 Agent 的"下一步建议"，不是一句报错）
KEY_PRODUCER: dict[str, str] = {
    "script_skeleton": "structure",
    "scenes": "structure",
    "candidate_clips": "material",
    "timeline": "edit",
    "audio_timeline": "audio",
    "captions": "audio",
}


def _missing_required(stage: str, available: set[str]) -> list[str]:
    missing = [k for k in REQUIRED_KEYS.get(stage, ()) if k not in available]
    choices = REQUIRED_ANY_OF.get(stage, ())
    if choices and not any(all(k in available for k in choice) for choice in choices):
        for choice in choices:
            for key in choice:
                if key not in missing:
                    missing.append(key)
    return missing


class StageInputMissing(RuntimeError):
    """阶段输入不全（缺黑板键）。"""

    def __init__(self, stage: str, missing: list[str], suggestion: list[str]) -> None:
        self.stage = stage
        self.missing = missing
        self.suggestion = suggestion
        detail = "、".join(missing)
        hint = "、".join(suggestion) or "structure"
        super().__init__(f"阶段 {stage} 缺输入：{detail}（建议先派 {hint}）")


def build_context(task: Any, *, extra: dict[str, Any] | None = None) -> AgentContext:
    """从 Task 造 `AgentContext`（阶段 Agent 的已知签名，字段与原管线一致）。"""
    request = getattr(task, "request", task)
    extra_params: dict[str, Any] = dict(getattr(request, "extra", {}) or {})
    extra_params.update(extra or {})
    task_id = str(getattr(task, "id", "") or extra_params.get("task_id") or "")
    return AgentContext(
        pipeline_id=task_id,                 # 兼容字段：Agent 内部仍按 pipeline_id 记账
        persona_id=str(getattr(request, "persona_id", "") or ""),
        category_plugin_id=str(getattr(request, "category_plugin_id", "") or ""),
        topic=str(getattr(request, "topic", "") or ""),
        extra_params=extra_params,
    )


def missing_keys(stage: str, board: dict[str, Any], override: dict[str, Any] | None = None) -> list[str]:
    available = set(board or {}) | set(override or {})
    return _missing_required(stage, available)


def preflight(stage: str, *, task: Any, board: dict[str, Any] | None = None,
              inputs: dict[str, Any] | None = None) -> list[dict[str, Any]]:
    """派发前预检：构造 Input 并返回可读错误（不执行阶段）。

    R7：把 `glow_color` 之类的 Pydantic 错误挡在 `delegate_agent` 之前，
    避免整段阶段白跑后才在写时间线时失败。
    """
    if stage not in REQUIRED_KEYS:
        # 未知阶段交给阶段 Adapter 的既有 needs 语义，不要在预检层改判为字段错误
        return [{
            "field": "stage", "category": "input_insufficient",
            "message": f"未知阶段: {stage}",
            "suggestion": "检查 delegate_agent 的 stage 是否拼写正确",
        }]
    try:
        assemble(stage, task=task, board=board or {}, override=inputs or {})
        return []
    except StageInputMissing as exc:
        return [{
            "field": key,
            "category": "input_insufficient",
            "message": f"缺少必需输入: {key}",
            "suggestion": f"先派 {KEY_PRODUCER.get(key, 'structure')}",
        } for key in exc.missing]
    except Exception as exc:  # noqa: BLE001 — ValidationError 等
        errors = getattr(exc, "errors", None)
        if callable(errors):
            out=[]
            try:
                for err in errors()[:20]:
                    loc=".".join(str(x) for x in (err.get("loc") or ()))
                    out.append({
                        "field": loc or "inputs",
                        "category": "input_invalid",
                        "message": str(err.get("msg") or "输入校验失败")[:300],
                        "suggestion": "按字段约束修正后重派；颜色字段必须是 #RRGGBB",
                    })
            except Exception:  # noqa: BLE001
                out=[]
            if out:
                return out
        return [{
            "field": "inputs",
            "category": "input_invalid",
            "message": f"{type(exc).__name__}: {exc}"[:300],
            "suggestion": "检查输入 shape 与字段约束",
        }]


def validate_agent_inputs(stage: str, inputs: dict[str, Any] | None = None, *,
                          task: Any, board: dict[str, Any] | None = None
                          ) -> list[dict[str, Any]]:
    """R7 公开入口：派发前校验阶段 inputs，返回可读错误列表。"""
    return preflight(stage, task=task, board=board, inputs=inputs or {})


def validate(stage: str, inputs: dict[str, Any],
             board: dict[str, Any] | None = None) -> list[dict[str, Any]]:
    """校验主 agent 显式给的 inputs；返回 `needs[]`（空列表 = 齐了）。

    与 `assemble` 的区别：**只校验、不填值**。缺什么就报什么，由主 agent 决定补什么。

    `board` 传入时，**黑板里已有的键也算满足**：这些是大对象（分镜/候选素材/
    时间线），由上游阶段产出、`assemble` 会从黑板补齐。E2E 2026-10-28 实测反例：
    严格只认显式键时，模型为了通过校验会把 43 个场景**内联进 tool_call 参数**，
    参数被截断 → `JSONDecodeError: Unterminated string` → 整个任务 failed。
    """
    given = dict(inputs or {})
    have = set(given) | {k for k, v in (board or {}).items() if v not in (None, "", [], {})}
    missing = _missing_required(stage, have)
    needs: list[dict[str, Any]] = []
    for key in missing:
        needs.append({
            "field": key,
            "why": f"{stage} 阶段必需输入",
            "from_stage": KEY_PRODUCER.get(key, "structure"),
        })
    return needs


def suggestions_for(missing: Iterable[str]) -> list[str]:
    out: list[str] = []
    for key in missing:
        producer = KEY_PRODUCER.get(key, "structure")
        if producer not in out:
            out.append(producer)
    return out


#: 引用形状的键（主 agent 按系统提示用 `{"artifact": …, "path": …}` 传大对象）
_REF_KEYS = ("artifact", "artifact_id", "artifact_path", "path", "sha256", "bytes")


def _looks_like_ref(value: Any) -> bool:
    return (isinstance(value, dict) and bool(value)
            and set(value) <= set(_REF_KEYS)
            and any(k in value for k in ("artifact", "artifact_id", "artifact_path", "path")))


def _load_json_under(root: Any, rel: str) -> Any:
    """按工作区根读一个 JSON 文件（找不到返回 None）。"""
    if not root or not rel:
        return None
    try:
        from pathlib import Path

        p = Path(str(rel)).expanduser()
        base = Path(str(root))
        if not p.is_absolute():
            p = base / p
        if not p.is_file():
            alt = base / "artifacts" / f"{p.stem}.json"
            if alt.is_file():
                p = alt
            else:
                return None
        import json as _json

        return _json.loads(p.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001 — 解析失败就当没给，交给缺键校验报错
        return None


def resolve_refs(value: Any, root: Any, *, depth: int = 0) -> Any:
    """把 `{"artifact": …, "path": …}` 引用**解析成真实 JSON**（只读工作区）。

    为什么必须在装配阶段做（用户 2026-11-01 实机）：系统提示要求大对象用
    `inputs` 里的 artifact 引用传，但 `EditInput.candidate_clips: list` 收到
    `{"artifact": "art_x", "path": "artifacts/art_x.json"}` 会直接抛
    `ValidationError: Input should be a valid list` —— edit 阶段永远起不来。
    这里在构造 Input 之前把引用换成内容，两边约定才对得上。
    """
    if depth > 4:
        return value
    if isinstance(value, list):
        return [resolve_refs(v, root, depth=depth + 1) for v in value]
    if not isinstance(value, dict):
        return value
    if _looks_like_ref(value):
        loaded = _load_json_under(
            root, str(value.get("path") or value.get("artifact_path") or ""),
        )
        if loaded is None:
            art = str(value.get("artifact") or value.get("artifact_id") or "")
            if art:
                loaded = _load_json_under(root, f"artifacts/{art}.json")
        if loaded is not None:
            return loaded
        return value
    return {k: resolve_refs(v, root, depth=depth + 1) for k, v in value.items()}


def assemble(stage: str, *, task: Any, board: dict[str, Any],
             context: AgentContext | None = None,
             override: dict[str, Any] | None = None) -> Any:
    """按阶段构造 `XInput`；构造规则与老编排器 `_dispatch` 逐条对应。"""
    ctx = context or build_context(task)
    data: dict[str, Any] = {**(board or {}), **(override or {})}
    # 显式传参里"给了键但是空值"（`scenes: []` / `script_skeleton: {}`）等于没给：
    # 大对象（分镜、候选素材、时间线）本来就该由上游阶段产出、从黑板流下来，
    # 让主 agent 内联 43 个场景既不现实也容易传空。实测（E2E 2026-10-28）：
    # 主 agent 传了空 script_skeleton → `EditAgent: 0 个场景, 0 候选素材`
    # → edit 产出空时间线 → 收尾守门判失败。空值一律回退到黑板。
    # 主 agent 传的大对象常常是**引用**（`{"artifact": …, "path": …}`）而不是内容：
    # 先按工作区把引用换成真实 JSON，否则 `EditInput.candidate_clips: list` 收到 dict
    # 会抛 ValidationError，edit 起不来（用户 2026-11-01 实机）。解析失败的引用保持原样，
    # 由下面的必需键校验给出可读的 `input_insufficient`。
    _ws_root = ctx.extra_params.get("workspace_root") if ctx is not None else None
    if _ws_root:
        try:
            data = resolve_refs(data, _ws_root)
        except Exception as exc:  # noqa: BLE001 — 解析失败不阻断，交给校验
            logger.warning("阶段输入：引用解析失败 %s: %s", stage, exc)
    _flow_keys = (
        "script_skeleton",
        "candidate_clips",
        "material_gaps",
        "cut_decisions",
        "sound_intents",
        "edit_gaps",
        "scenes",
        "timeline",
        "audio_timeline",
        "captions",
    )
    for key in _flow_keys:
        board_value = (board or {}).get(key)
        if key == "timeline":
            # 时间线以**黑板为准**，override 只能补空、不能顶掉黑板现值。
            # 现场（E2E 2026-10-30）：主 agent 派 audio 时带了一个指向 edit 产物的
            # `inputs.timeline` 引用 → audio 拿旧时间线定稿 → 动画阶段加的 10 条文字
            # 动画在成片里全没了（final 4 轨 0 text）。黑板写入本身是有序的
            # （edit → animation → audio），它才是当前真值。
            if board_value and data.get(key) is not board_value:
                if data.get(key):
                    logger.info("阶段输入：%s 的 override.timeline 被黑板现值覆盖"
                                "（避免下游用回退版本定稿）", stage)
                data[key] = board_value
            continue
        # 其余大对象：显式给了非空值就算给了（主 agent 可能有意收窄候选素材/分镜），
        # 只有空值才回退黑板。
        if not data.get(key) and board_value:
            data[key] = board_value
    extra = ctx.extra_params
    # override 也要能覆盖 brief/plan：它们平时来自 request.extra，
    # 但主 Agent 需要能在某一阶段临时改写（例如把用户新要求塞进 constraints/brief）
    brief = data.get("creative_brief", extra.get("creative_brief"))
    plan = data.get("production_plan", extra.get("production_plan"))
    creative_bp = data.get("creative_blueprint", extra.get("creative_blueprint"))
    if not isinstance(creative_bp, dict) and getattr(ctx, "category_plugin_id", None):
        try:
            from clipwright.services.blueprint_resolver import resolve_creative_blueprint

            creative_bp = resolve_creative_blueprint(
                str(ctx.category_plugin_id),
                str(getattr(ctx, "persona_id", "") or "") or None,
            ).model_dump(mode="json")
            extra["creative_blueprint"] = creative_bp
            if isinstance(getattr(ctx, "extra_params", None), dict):
                ctx.extra_params.setdefault("creative_blueprint", creative_bp)
        except Exception:  # noqa: BLE001
            creative_bp = None

    # ── 视觉/Persona 上下文统一装配（PRD §16 R1/R3）──
    # 旧实现：persona_prompt / persona_config / visual_config / vision_prompt 只从黑板取，
    # 而 MERGE_KEYS 从不写这些键 → 真实 pipeline 里四个字段恒空。这里统一走
    # board → extra → persona_store 三级兜底，并且每个阶段共享同一份结果。
    from clipwright.services.visual_context import apply_rhythm_defaults, load as load_visual_context

    visual_ctx = load_visual_context(
        str(getattr(ctx, "persona_id", "") or ""), board=data, extra=extra,
    )
    # persona rhythm（cut_profile / cut_density_tier）此前有读取点但无写入者：
    # 用装配结果补齐 extra 里的空缺键，不改调用方已有的显式值。
    extra = apply_rhythm_defaults(extra, visual_ctx)
    # 把补齐结果写回 context，让下游非 assemble 读取点（type_spec_runtime 的
    # shot_params / cut_profile 等）也拿得到——否则兜底只在本次 Input 构造里有效。
    try:
        context_params = getattr(ctx, "extra_params", None)
        if isinstance(context_params, dict):
            context_params.update({k: v for k, v in extra.items() if k not in context_params})
    except Exception:  # noqa: BLE001
        pass
    vm = visual_ctx.visual_config

    # 主 Agent 的 image_generate 产物只落在 materials/image/，不会自动进入
    # candidate_clips。所有阶段都装配同一份 image_assets，避免只有 animation
    # 能看到新图、edit/material 看不到（2026-11-22 实机）。
    _image_assets: list[dict[str, Any]] = []
    try:
        from clipwright.services.workspace_materials import workspace_image_entries

        _explicit_images = data.get("image_assets")
        if isinstance(_explicit_images, list) and _explicit_images:
            _image_assets = [x for x in _explicit_images if isinstance(x, dict)]
        else:
            _workspace_root = str((extra or {}).get("workspace_root") or "")
            _image_assets = workspace_image_entries(_workspace_root)
    except Exception as exc:  # noqa: BLE001 — 图片索引失败不能阻断阶段
        logger.warning("阶段输入：装配 image_assets 失败（按空处理）: %s", exc)
    if isinstance(getattr(ctx, "extra_params", None), dict):
        ctx.extra_params["image_assets"] = _image_assets

    def _cfg(key: str) -> dict[str, Any]:
        """配置类字段：黑板 → extra（配置通常由 API 透传，不进黑板）。"""
        value = data.get(key)
        if not value:
            value = extra.get(key)
        return dict(value or {}) if isinstance(value, dict) else {}

    # shot_params 此前只有读取点（type_spec_runtime），没有写入者；category 插件
    # 本身提供 get_shot_params()，是明确来源。缺失时补一次，不覆盖显式值。
    if not extra.get("shot_params") and getattr(ctx, "category_plugin_id", None):
        try:
            from clipwright.category.registry import CategoryRegistry

            cat = CategoryRegistry.get(str(ctx.category_plugin_id))
            if cat is not None and hasattr(cat, "get_shot_params"):
                extra["shot_params"] = cat.get_shot_params({}) or {}
                if isinstance(getattr(ctx, "extra_params", None), dict):
                    ctx.extra_params.setdefault("shot_params", extra["shot_params"])
        except Exception:  # noqa: BLE001
            pass

    _available = {k for k, v in data.items() if v is not None}
    miss = _missing_required(stage, _available)
    if miss:
        raise StageInputMissing(stage, miss, suggestions_for(miss))

    if stage == "requirements":
        # 需求阶段只做"规划/改写"，输入是原始需求与已有简报，不产出时间线
        return {
            "topic": ctx.topic,
            "creative_brief": brief,
            "production_plan": plan,
            **data,
            # 显式/工作区图片最后写入：黑板里即使有同名字段，也不能把新图覆盖掉。
            "image_assets": _image_assets,
        }

    if stage == "structure":
        from clipwright.schema.agent import StructureInput

        return StructureInput(
            context=ctx,
            persona_config=visual_ctx.persona_config or data.get("persona_config", {}) or {},
            persona_prompt=visual_ctx.persona_prompt or data.get("persona_prompt"),
            vision_prompt=visual_ctx.vision_prompt or data.get("vision_prompt"),
            rag_context=data.get("rag_context", "") or extra.get("rag_context", "") or "",
            creative_brief=brief,
            creative_blueprint=creative_bp if isinstance(creative_bp, dict) else None,
            production_plan=plan,
            image_assets=_image_assets,
        )

    if stage in ("material", "edit"):
        # 兜底：material/edit 只读 `script_skeleton["scenes"]`，而黑板里 scenes 是
        # **独立的 key**（stage_merge 白名单）。老 StructureOutput 的 script_skeleton
        # 里没有 scenes 时，下游拿到的是 scenes=[] → 「候选素材 0 条」。
        # 这里把黑板上的 scenes 补进去（有则补、无则零变化）。
        skeleton = dict(data.get("script_skeleton", {}) or {})
        if not skeleton.get("scenes") and isinstance(data.get("scenes"), list):
            skeleton["scenes"] = data["scenes"]
        data["script_skeleton"] = skeleton

    if stage == "material":
        from clipwright.schema.agent import MaterialInput

        _scope_policy = data.get("scope_policy") or extra.get("scope_policy")
        return MaterialInput(
            context=ctx,
            script_skeleton=data.get("script_skeleton", {}) or {},
            persona_config=data.get("persona_config", {}) or {},
            material_plugin_config=_cfg("material_plugin_config"),
            creative_brief=brief,
            production_plan=plan,
            image_assets=_image_assets,
            scope_policy=dict(_scope_policy) if isinstance(_scope_policy, dict) else None,
        )

    if stage == "edit":
        from clipwright.schema.agent import EditInput

        _audio_tl_raw = data.get("audio_timeline")
        _captions_raw = data.get("captions")
        _scope_policy = data.get("scope_policy") or extra.get("scope_policy")
        _locks = data.get("locks") or extra.get("locks") or {}
        _mat_gaps = data.get("material_gaps") or []
        return EditInput(
            context=ctx,
            script_skeleton=data.get("script_skeleton", {}) or {},
            candidate_clips=data.get("candidate_clips", []) or [],
            audio_timeline=_as_timeline(_audio_tl_raw) if _audio_tl_raw else None,
            captions=[c for c in _captions_raw if isinstance(c, dict)]
            if isinstance(_captions_raw, list)
            else [],
            creative_brief=brief,
            creative_blueprint=creative_bp if isinstance(creative_bp, dict) else None,
            production_plan=plan,
            image_assets=_image_assets,
            material_gaps=[g for g in _mat_gaps if isinstance(g, dict)]
            if isinstance(_mat_gaps, list)
            else [],
            scope_policy=dict(_scope_policy) if isinstance(_scope_policy, dict) else None,
            locks=dict(_locks) if isinstance(_locks, dict) else {},
        )

    if stage == "animation":
        from clipwright.schema.agent import AnimationInput
        from clipwright.schema.timeline import Timeline

        _animation_tl = _as_timeline(data.get("timeline")) if data.get("timeline") else None
        if _animation_tl is None:
            _animation_tl = _synthetic_animation_timeline(data, ctx, extra, plan)
        return AnimationInput(
            context=ctx,
            timeline=_animation_tl,
            visual_config=vm or data.get("visual_config", {}) or {},
            persona_prompt=visual_ctx.persona_prompt or data.get("persona_prompt"),
            vision_prompt=visual_ctx.vision_prompt or data.get("vision_prompt"),
            image_assets=data.get("image_assets") or _image_assets,
            retry_clip_ids=list(data.get("retry_clip_ids") or []),
            background_context=dict(data.get("background_context") or {}),
            creative_brief=brief,
            creative_blueprint=creative_bp if isinstance(creative_bp, dict) else None,
            production_plan=plan,
            cut_decisions=[c for c in (data.get("cut_decisions") or []) if isinstance(c, dict)]
            if isinstance(data.get("cut_decisions"), list)
            else [],
        )

    if stage == "audio":
        from clipwright.schema.agent import AudioInput

        _timeline_raw = data.get("timeline")
        return AudioInput(
            context=ctx,
            timeline=_as_timeline(_timeline_raw) if _timeline_raw else None,
            script_skeleton=data.get("script_skeleton", {}) or {},
            creative_blueprint=creative_bp if isinstance(creative_bp, dict) else None,
            audio_config=_cfg("audio_config"),
            creative_brief=brief,
            production_plan=plan,
            image_assets=_image_assets,
            sound_intents=[s for s in (data.get("sound_intents") or []) if isinstance(s, dict)]
            if isinstance(data.get("sound_intents"), list)
            else [],
            cut_decisions=[c for c in (data.get("cut_decisions") or []) if isinstance(c, dict)]
            if isinstance(data.get("cut_decisions"), list)
            else [],
        )

    if stage == "quality":
        from clipwright.schema.agent import QualityInput

        _exported = str(
            data.get("exported_video_path")
            or extra.get("exported_video_path")
            or ""
        ).strip()
        return QualityInput(
            context=ctx,
            timeline=_as_timeline(data.get("timeline")),
            constraints=(_cfg("constraints")
                         or dict((visual_ctx.persona_config or {}).get("constraints") or {})),
            creative_brief=brief,
            production_plan=plan,
            image_assets=_image_assets,
            cut_decisions=[c for c in (data.get("cut_decisions") or []) if isinstance(c, dict)]
            if isinstance(data.get("cut_decisions"), list)
            else [],
            sound_intents=[s for s in (data.get("sound_intents") or []) if isinstance(s, dict)]
            if isinstance(data.get("sound_intents"), list)
            else [],
            material_gaps=[g for g in (data.get("material_gaps") or []) if isinstance(g, dict)]
            if isinstance(data.get("material_gaps"), list)
            else [],
            edit_gaps=[g for g in (data.get("edit_gaps") or []) if isinstance(g, dict)]
            if isinstance(data.get("edit_gaps"), list)
            else [],
            exported_video_path=_exported,
        )

    raise ValueError(f"未知阶段: {stage}")


def _synthetic_animation_timeline(
    data: dict[str, Any], ctx: Any, extra: dict[str, Any], plan: Any,
) -> Any:
    """Build an animation anchor timeline when only script_skeleton is available."""
    import copy
    import re
    from clipwright.schema.timeline import Clip, ClipKind, Timeline, Track

    skeleton = dict(data.get("script_skeleton") or {})
    scenes = list(skeleton.get("scenes") or data.get("scenes") or [])
    if not scenes and isinstance(plan, dict):
        scenes = list(plan.get("scenes") or plan.get("raw_scenes") or [])
    if not scenes:
        text = str(
            skeleton.get("voiceover") or skeleton.get("script")
            or (extra or {}).get("script_text") or skeleton.get("topic") or (extra or {}).get("topic") or ""
        ).strip()
        if text:
            scenes = [{
                "title": str(skeleton.get("title") or "口播"),
                "description": text,
                "voiceover_script": text,
            }]
    scene_dicts = [dict(s) if isinstance(s, dict) else {"description": str(s)} for s in scenes]
    audio_tl = None
    raw_audio_tl = data.get("audio_timeline")
    if raw_audio_tl:
        try:
            audio_tl = _as_timeline(raw_audio_tl)
        except Exception:
            audio_tl = None
    items: list[dict[str, Any]] = []
    cursor = 0.0
    for idx, scene in enumerate(scene_dicts):
        text = str(
            scene.get("voiceover_script") or scene.get("narration")
            or scene.get("description") or scene.get("title") or ""
        ).strip()
        try:
            dur = float(scene.get("duration_sec") or scene.get("scene_duration_sec") or 0.0)
        except (TypeError, ValueError):
            dur = 0.0
        if dur <= 0.0:
            units = len(re.findall(r"[\u4e00-\u9fff]|[A-Za-z0-9]+", text))
            dur = max(1.0, min(30.0, round(units / 4.0, 2) if units >= 4 else 2.5))
        try:
            start = float(scene.get("start_sec")) if scene.get("start_sec") is not None else cursor
        except (TypeError, ValueError):
            start = cursor
        item = {
            **scene,
            "scene_id": str(scene.get("scene_id") or f"s{idx + 1}"),
            "title": str(scene.get("title") or f"场景{idx + 1}"),
            "description": str(scene.get("description") or text),
            "narration": str(scene.get("narration") or scene.get("voiceover_script") or text),
            "start_sec": round(max(0.0, start), 3),
            "duration_sec": round(max(0.2, dur), 3),
        }
        items.append(item)
        cursor = max(cursor, item["start_sec"] + item["duration_sec"])
    total = cursor if items else 0.0
    if audio_tl is not None:
        audio_total = float(getattr(audio_tl, "duration_sec", 0.0) or 0.0)
        if audio_total <= 0.0 and getattr(audio_tl, "tracks", None):
            audio_total = float(audio_tl.total_duration_sec or 0.0)
        if audio_total > 0.0 and total > 0.0 and abs(audio_total - total) > 0.05:
            scale = audio_total / total
            for item in items:
                item["start_sec"] = round(item["start_sec"] * scale, 3)
                item["duration_sec"] = round(max(0.2, item["duration_sec"] * scale), 3)
            total = max(item["start_sec"] + item["duration_sec"] for item in items)
        elif audio_total > total:
            total = audio_total
    try:
        width = int((extra or {}).get("width") or getattr(audio_tl, "width", 0) or 1920)
        height = int((extra or {}).get("height") or getattr(audio_tl, "height", 0) or 1080)
        fps = float((extra or {}).get("fps") or getattr(audio_tl, "fps", 0) or 30.0)
    except (TypeError, ValueError):
        width, height, fps = 1920, 1080, 30.0
    pure = str(getattr(ctx, "category_plugin_id", "") or "").strip().lower() == "explainer_animation"
    for key in ("mode", "animation_mode", "video_mode", "render_mode"):
        if str((extra or {}).get(key) or skeleton.get(key) or "").strip().lower() in (
            "full_animation", "pure_animation", "animation_only", "explainer_animation",
        ):
            pure = True
    if (extra or {}).get("full_animation") is True or (extra or {}).get("pure_animation") is True:
        pure = True
    bp = (extra or {}).get("creative_blueprint")
    if isinstance(bp, dict) and str(bp.get("type_id") or bp.get("mode") or "").strip().lower() in (
        "full_animation", "pure_animation", "animation_only", "explainer_animation",
    ):
        pure = True
    if audio_tl is not None:
        timeline = Timeline(**copy.deepcopy(audio_tl.model_dump(mode="json")))
        timeline.width, timeline.height, timeline.fps = width, height, fps
        timeline.tracks = [tr for tr in timeline.tracks if str(tr.kind) not in ("video", "image")]
    else:
        timeline = Timeline(id="tl_storyboard_anchor", width=width, height=height, fps=fps, tracks=[])
    timeline.metadata = {
        **dict(timeline.metadata or {}),
        "storyboard_only": True,
        "script_skeleton": skeleton,
        "animation_scenes": items,
        "storyboard": items,
    }
    if isinstance(skeleton.get("style_bible"), dict):
        timeline.metadata["style_bible"] = copy.deepcopy(skeleton["style_bible"])
    if pure:
        timeline.metadata.update({
            "mode": "full_animation", "pure_animation": True,
            "pure_animation_scenes": items,
        })
    else:
        timeline.metadata["mode"] = "overlay"
        max_idx = max((int(tr.index or 0) for tr in timeline.tracks), default=-1)
        anchor_track = Track(
            id="t_storyboard_anchor", name="分镜锚点", kind=ClipKind.VIDEO,
            index=max_idx + 1, metadata={"storyboard_anchor": True},
        )
        for idx, item in enumerate(items):
            anchor_track.clips.append(Clip(
                id=f"anchor_s{idx + 1}", kind=ClipKind.VIDEO, asset_id="",
                track_id=anchor_track.id, start_sec=float(item["start_sec"]),
                duration_sec=float(item["duration_sec"]),
                text=str(item.get("title") or ""),
                metadata={
                    **{k: copy.deepcopy(v) for k, v in item.items()},
                    "storyboard_anchor": True,
                    "description": str(item.get("description") or ""),
                    "title": str(item.get("title") or ""),
                    "keywords": list(item.get("keywords") or []),
                    "narration": str(item.get("narration") or ""),
                },
            ))
        timeline.tracks.append(anchor_track)
    timeline.duration_sec = round(max(total, timeline.total_duration_sec or 0.0, 0.0), 3)
    return timeline


def _as_timeline(value: Any):
    from clipwright.schema.timeline import Timeline

    if isinstance(value, Timeline):
        return value
    if isinstance(value, dict) and value.get("path"):
        # 黑板存的是文件指针（超大时间线）：读回来
        from pathlib import Path

        import json

        raw = Path(str(value["path"])).read_text(encoding="utf-8")
        return Timeline(**json.loads(raw))
    if isinstance(value, dict) and value.get("artifact") and not value.get("tracks"):
        # 主 agent 传的是产物引用（S2）：按 artifact 读回真实内容
        artifact_id = str(value["artifact"])
        path = str(value.get("path") or "")
        if not path:
            raise ValueError(f"artifact 引用缺少 path：{artifact_id}")
        from pathlib import Path

        import json

        raw = Path(path).read_text(encoding="utf-8")
        data = json.loads(raw)
        if isinstance(data, dict) and data.get("artifact"):
            raw = Path(str(data["path"])).read_text(encoding="utf-8")
            data = json.loads(raw)
        return Timeline(**data) if isinstance(data, dict) else Timeline()
    if isinstance(value, dict):
        return Timeline(**value)
    raise ValueError("timeline 必须是 Timeline / dict / 文件指针")


__all__ = [
    "KEY_PRODUCER",
    "REQUIRED_ANY_OF",
    "REQUIRED_KEYS",
    "StageInputMissing",
    "assemble",
    "build_context",
    "missing_keys",
    "suggestions_for",
]

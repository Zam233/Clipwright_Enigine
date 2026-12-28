# Clipwright 动画 Agent 全链路重构 Coding Plan

> **日期**：2026-12-23  
> **工作分支**：双仓 `ref/zam_animation_agent_refined`  
> **基线提交**：后端 `J:\Clipwright`（`ref/zam_refined_persona_and_video_type @ b3782b9`）· 前端 `J:\Clipweight-Client`（`ref/zam_refined_persona_and_video_type @ 536b285`）  
> **上位文档**：
> - Plan：[animation-agent-refined-plan-2026-12-23.md](animation-agent-refined-plan-2026-12-23.md)
> - PRD：[animation-agent-refined-prd-2026-12-23.md](animation-agent-refined-prd-2026-12-23.md)

---

## 0. 执行总览与里程碑依赖

```mermaid
flowchart LR
    M0B["M0-BE: 全链路 P0 止血\n(Prompt/LLM/上游/插件/渲染/画质/同步)"] --> M0F["M0-FE: 前端预览止血\n(mgRenderer/mgDomPlan/mgLayout/mgFidelity)"]
    M0B --> M1B["M1-BE: SceneGraph + LayoutSolver +\nMGDef v2 + 常驻 Chromium + PIL 快路径"]
    M0F --> M1F["M1-FE: mgRenderer v2 原语对齐 +\n多图层动画轨预览"]
    M1B --> M1F
    M1B --> M2B["M2-BE: 真视觉闭环 + 视频类型软编排 +\nHarness 自主编排解耦 + Quality 守门"]
    M1F --> M2F["M2-FE: 视频类型软编排可视化编辑 +\n视觉质检状态展示"]
    M2B --> M2F
    M2B --> M3B["M3-BE: 纯动画全片独立成片\n(Style Bible + 多图层画布 + 无底视频直出)"]
    M2B --> M4B["M4-BE: subject_detector 核心插件 +\nCV/VLM 双 Provider + 自主分屏运镜 + 词级节拍"]
    M2F --> M4F["M4-FE: Provider 配置自动呈现 +\n视频轨 Framing 运镜预览"]
    M4B --> M4F
```

### 全局硬红线（每个 Milestone 实施前与提交前必须自检）
1. **Git 单文件原子提交契约（`GEMINI.md` 强制）**：每次新增、修改、重命名或删除任意单个文件后，立即仅为该单文件执行 `git add -- <file>` + `git commit -m "<type>(<scope>): <说明>"`；绝不批量暂存，不擅自 `git push`，绝不误触前端历史未跟踪文件（`docs/Clipwright-项目评估报告-2026-11-21.{docx,md}`、`image-prompt.md`）。
2. **`TIER_MAP == {}` & 语义能力解耦（`AGENTS.md` #11/#12/#19）**：所有新工具自声明 `capability` / `permission_tier` / `dry_run_capable`，Agent 仅通过 `call_tool("<capability>")` 调用；`subject_detector` 与双 Provider 插件严格遵守“引擎仅持接口协议、核心插件仅做编排调度、算法实现归 Provider 插件”。
3. **无硬写死规则（核心架构约束）**：
   - 不写死固定串行子 Agent 编排——视频类型的 `stage_orchestration` 仅作给 Harness LLM 的软参考；
   - 不写死口播分屏/构图逻辑——仅提供主体检测数据与原子构图运镜能力，由 Harness 与 Agent 自主决定如何构图与运动。
4. **渲染与预览边界（`AGENTS.md` #13/#22/#23/#24）**：前端只消费结构化 `mg_def`/`motion_spec`，不执行 `mg_html`；所有展示文本过 `asText()`/`textList()`；提示词收口在 `clipwright/prompts/`；Provider 配置走 `config_schema` 后端驱动。

---

## M0 · 全面止血（根除全部 P0 破坏性 Bug、规则冲突、画质与同步崩坏）

### M0-BE-1：提示词、Schema、类型模板与 LLM 调用层修复（后端 `J:\Clipwright`）

| 序号 | 动作 | 文件路径 | 核心实现要点 |
|---|---|---|---|
| **B0.1** | `[MODIFY]` | `clipwright/animation/prompting.py` & `clipwright/animation/prompt_skills.py` | 1. 在 `compose_mg_system_prompt()` 中注入精简权威的 MG Schema 契约（修复 `ANIMATION_PROMPT_BASE` 导入未用导致 Schema 整块失踪）；<br>2. 从纯 JSON 系统提示词中移除 `MG_BATCH_CONTRACT` 与 `COMMON_TOOL_GUIDE`，消除工具调用幻觉；<br>3. 修复 `prompt_skills.py:28-61` 标签匹配规则（归一化 `title_reveal`→`title`/`text`、`data_impact`→`data`、`kinetic-type`→`text`），使 `text-box`/`multi-line`/`card-labels` 正常生效。 |
| **B0.2** | `[MODIFY]` | `clipwright/animation/brief.py` & `clipwright/animation/mg/knowledge/motion_recipes.yaml` | 1. 清除 `brief.py:36-89` 中不在白名单的 `easing="snap"/"glide"`（改为标准 `ease-out`/`cubic-bezier(...)`），废止硬编码覆写 Persona 的米白底+黑字 `#111111` 调色板；<br>2. 修复 `motion_recipes.yaml` 中 `hero-title-stagger` 节拍自相矛盾、`quote-card-hold` 单字 `"说"` 误触发、拼写错误 `gmvl` 以及 `growth-bars` 缺少 `transform_origin: bottom center` 问题。 |
| **B0.3** | `[MODIFY]` | `clipwright/prompts/engine/animation_prompt.py`、`clipwright/prompts/engine/mg.py`、`clipwright/prompts/engine/text.py`、`clipwright/prompts/engine/templates/types/{bar_chart,comparison,flow_chart,line_chart}.md`、`clipwright/prompts/engine/templates/text/*.md` | 1. 消除跨文件规则打架：对齐 `text_stroke` 支持声明、`line_height` 默认值、移除 1920 硬编码边界与“允许空 keyframes”错误描述；<br>2. 清理 `MG_DESIGNER_SYSTEM` 中 7–8 元素/蓝紫粒子/实心 `arc`/横穿数字线条毒药示例；<br>3. 重写 4 个类型 `.md` 与 6/6 文字 `.md` 中的 JSON 示例为 100% 合法平铺 Schema（移除渲染器不认的 `props`/`position` 与 `shape.content`），移除 21 个 `.md` 中诱导输出 Canvas 2D JS 的描述。 |
| **B0.4** | `[MODIFY]` | `clipwright/animation/mg/validator.py` | 1. 校验元素级字段白名单并自动规范化常见别名（`fill`→`background`、`radius`→`border_radius`、`text.color`→`font_color`）；<br>2. 调整 `repair_mg_json` 顺序：先展平嵌套 `kf.properties`，再做 `x→translate_x` 归一化；<br>3. 校验并自动补齐关键帧 `0 <= t <= duration_sec` 单调递增、首帧 `time == 0`、末帧 `time == duration_sec`；补齐标准 easing 别名表。 |
| **B0.5** | `[MODIFY]` | `clipwright/animation/mg/generator.py` | 1. 结构化分离类型指引与场景正文，解除 `_sanitize_user_data(description, 2000)` 对类型提示词与内容的腰斩；<br>2. 消除 `MG_ORCHESTRATION_CONSTRAINTS` / `MG_STRICT_JSON_OUTPUT` 双重拼接；<br>3. `_call_llm` / `_parse_llm_response`：剥离 `<think>...</think>`、检查 `resp.success`、支持 `response_format` 与 `animation_codegen` 角色路由、栈式配对修补截断 JSON（正确闭合 `]` 与 `}`）、修正 tail 日志切片；<br>4. 解除 critique/repair 4,000 字符截断；`_critique_quality` 改调 `_critique_system_template` + `_parse_critique()`；修复结果过 `repair_mg_json`；<br>5. 补全 `_mg_cache_key`（含 `width/height/fps/allow_opaque_background/category/persona/web_hash`）；消除跨调用共享实例状态污染（每次生成隔离上下文、`self._active_plan` 不残留、`generate_best` 独立实例/绕过同类缓存碰撞）；<br>6. 修正 `_RESIDUAL_PLACEHOLDER_RE` 捕获组与 `_build_llm_params` 颜色键错位；允许 Persona 字体覆盖默认 `system-ui, HF Symbols, sans-serif`；支持显式 `duration_s` 参数；单测环境禁止默认写盘源码 `generations/`。 |
| **B0.6** | `[MODIFY]` | `clipwright/animation/type_specs.py` & `clipwright/animation/mg/type_generation.py` | 1. 修复 `_build_specs()` 导致 `.md` 中 `## Semantic constraints` 永不加载及 `_OVERRIDES` 遮蔽详尽说明的问题，补全未入 `REGISTRY` 的 13 个类型并填充 `prompt_version`；<br>2. 修复 `type_generation.py:146-147` 非 raw string `\t` 转义；<br>3. 彻底重写 `ensure_motion_floor`（严禁复制 `kfs[0]` 的 `opacity:0` 到全帧、严禁无条件覆盖有效动效）并修正 `motion_report`（区分像素位移与 `scale`/`rotate`/`opacity`，`MOTION_EPS` 分属性判定）；<br>4. 修复 `type_generation.py:543-586` 就地修改导致 `mg_def != raw.get("mg_def")` 恒 False 跳过 HTML 重渲染 Bug。 |
| **B0.7** | `[MODIFY]` | `clipwright/animation/text_generation.py`、`clipwright/animation/text_style.py`、`clipwright/animation/text_primitives.py`、`clipwright/animation/text_mg.py`、`clipwright/animation/text_engine.py` | 1. `text_generation.py` 剥离 `<think>`、检查 `resp.success`、盲重试改为携带具体 errors 反馈重试、接收并注入真实 `width`/`height` 与 `category_hint`、修复 `_normalize` 传入空 `text` 与旧时间键未删除问题、先校验后兜底、修正 `_restore_text_easing` 索引错位；<br>2. `text_style.py` 解包 `params[k]["default"]`（杜绝 Python dict 字符串入样式）、支持数字字重 `700/800/900`→`bold`；<br>3. `text_primitives.py` 修正 ASCII `char_width` 系数（`0.95`→`0.58`）；`text_mg.py`/`text_engine.py` 透传 `params` 与真实 `fps`。 |

### M0-BE-2：上游输入、插件劫持、浏览器渲染、FFmpeg 画质/同步与 Agentic 闭环修复（后端 `J:\Clipwright`）

| 序号 | 动作 | 文件路径 | 核心实现要点 |
|---|---|---|---|
| **B0.8** | `[MODIFY]` | `clipwright/agents/structure_agent.py` & `clipwright/animation/catalog.py` & `clipwright/agents/edit_agent.py` | 1. `structure_agent.py`：`_annotate_segments` 保留完整 `system_prompt` 视觉/简报约束、解除“每段必含动画”、不再截断 `anim_guide[:1500]` 与 `seg[:120]`；`_enrich_scene_animations` 传入口播正文；`_ensure_outro_animation` 附带真实文案；调整覆盖度兜底顺序防动画归零；<br>2. `catalog.py`：用 `JSONDecoder().raw_decode` + `re.DOTALL` 重写 `parse_marker_from_description()`（解决多行 JSON、尾随句号、同行多标记吞噬）、支持 `【转场】`、禁止把未命中逻辑动画强制改写为 `text_fade_in`；<br>3. `edit_agent.py`：一幕拆多个 B-roll 时仅在主段或场景窗口挂载动画标记（不再复制到每个短 clip），透传 `title`/`keywords`/`narration` 至 `vid_clip.metadata`；`AnimationAgent._extract_text_with_source` 过滤 `v_\d+_\d+` 内部代号防上屏；正式消费 `payload["data"]` 与 `payload["style"]`。 |
| **B0.9** | `[MODIFY]` | `clipwright/agents/animation_agent.py` & `clipwright/tool/animation_batch.py` | 1. 取消 `animation_agent.py:2688-2700` 对所有 `mg_dynamic` 无条件调用 `ensure_motion_floor`；<br>2. 修复 `_handle_typed_animation` 先写指纹再判时长导致整幕归零；`_handle_llm_mg` 传入真实 `duration_s`；<br>3. 将合并好的 Persona 样式与 56px 下限传入 `apply_text_style_to_clip`；<br>4. 修复 `_prefetch_typed_mg` / `_prefetch_mg_dynamic` 与 `GenerateMGBatchTool`（透传完整上下文、返回 `params` 与 `html`、每项独立 `MGGenerator` 实例防并发污染）；<br>5. 口播锚定时 `_handle_transition_animation` 尊重禁 `xfade` 标记防制造音画漂移。 |
| **B0.10** | `[MODIFY]` | `plugins/custom_style/main.py`、`plugins/lut_presets/main.py`、`clipwright/services/style_interpreter.py`、`plugins/text_motion_core/providers/core.py`、`plugins/logic_animations/main.py`、`plugins/diagram_style/presets.py` | 1. `custom_style` 与 `lut_presets` 仅在显式匹配自定义风格/LUT 时介入，不再默认劫持空 `palette` 覆盖 `StyleInterpreter._llm_interpret`；<br>2. `style_interpreter.py` 统一输出 `font_color` + `text_color` 兼容键、检查 `vision_prompt` 防误走 fallback；<br>3. `text_motion_core/providers/core.py` 修复 `"18%"` 非法位置、`float("center")` 崩溃、保留 LLM 多元素与自定义关键帧（不再暴力模板覆写）；<br>4. `logic_animations` 与 `diagram_style` 钩子合并而非覆盖前序插件的 `context`。 |
| **B0.11** | `[MODIFY]` | `clipwright/animation/mg_renderer.py`、`clipwright/animation/catalog.py`、`clipwright/animation/hf_timeline.py`、`clipwright/animation/motion_interpolation.py`、`clipwright/animation/motion_compiler.py` | 1. `mg_renderer.py`：移除 `STATIC_EXCLUDE_KEYS` 中的 `"text_stroke"` 使描边生效；为 `height`/`border_radius`/`font_size`/`letter_spacing`/`border_width` 统一补 `px`；解包嵌套 `kf.properties`；强制补全 `0%`/`100%` stop + `animation-fill-mode: both`；修复 `line` 居中双重负偏移、变换链顺序（`translate` 在 `scale` 之前）、文本 `white-space: pre-wrap` + `max-width` + CJK 字体栈；本地图片 `unquote` 并打包为相对资产或 `data:image/*` 彻底消灭裂图；<br>2. `catalog.py:486-622` 修复非 MG `@keyframes` 覆盖 `translate(-50%,-50%)`；<br>3. `hf_timeline.py:72-86` 在 `t < start` 或 `t >= start + duration` 时主动隐藏元素，消灭 45s 批图解重影；<br>4. `motion_interpolation.py:86` 修正弹簧方程 `(-stiffness * (x - 1.0) - damping * v) / mass`；`motion_compiler.py:95` 将 0..1 归一化坐标乘画布宽高并修正 `word` 横向排布与 `effects` 时机。 |
| **B0.12** | `[MODIFY]` | `clipwright/animation/mg/layout.py`、`clipwright/services/render.py`、`clipwright/animation/hyperframes_renderer.py`、`clipwright/services/anim_scrim.py`、`clipwright/services/narration_events.py` | 1. `layout.py`：修复 `_center_text_in_cards`（多文本底板禁止合并居中）、废止 `_unify_text_group` 抹平层级、延长时长时延伸末帧保留段；<br>2. `render.py` & `hyperframes_renderer.py`：修复 `transition_shift_ticks` off-by-one + 2 片段校正 + 空洞补黑漂移；全部 6 处重编码补齐 `video_rate_args(encoder, bitrate)`；显式标注 `bt709`；`pad` 加 `format=rgba,pad=...:color=0x00000000`；修复 `int(fps)` 截断；解除 `mg_fastpath` 对 Hyperframes 可用性的门禁连坐；<br>3. `anim_scrim.py`：停用首帧暴闪全屏黑箱（改为受控局部/淡入同步背板）并修复管道短读截断；<br>4. `narration_events.py`：识别 `dubbing=True` 上传配音、修正 `pick_nel_event` 距离排序（取最近而非最远）、增加重叠与越界校验。 |
| **B0.13** | `[MODIFY]` | `clipwright/animation/agentic/ledger.py`、`clipwright/animation/agentic_runtime.py`、`clipwright/animation/agent_tool_impl.py`、`clipwright/animation/agentic/workspace_tools.py`、`clipwright/animation/agentic/frames.py` | 1. `ledger.py` 支持按修复后新 `evidence_sha` / 通过的 `inspect_frames` 消解旧 blocking failure；<br>2. `agent_tool_impl.py`：`revise_mg` 重新渲染并返回 `html`；`generate_mg` 真正透传 `allow_opaque_background`/`background_mode`/`background_value`；`capture_preview_frames` 将 0..1 进度乘以 `duration_sec` 并透传真实 `width`/`height`；<br>3. `workspace_tools.py` 补 `"success": True`，`read_file(mode="image")` 返回主色、9 宫格亮度与尺寸摘要；`frames.py` 动态视口并给 JSON 解析加容错保护。 |
| **B0.14** | `[NEW]` | `tests/clipwright/test_animation_m0_fixes.py` | 全量回归测试覆盖 M0 所有 P0 修复：2026-12-10 样本特征回归（无叠字/无隐身/无蓝块/有 `px` 单位/有 `0%-100%` stop/`text_stroke` 生效/本地图片内联）、弹簧方程、坐标转换、Schema 注入、2000 字不截断、`<think>` 剥离、`catalog` 多行 JSON、`xfade` 漂移公式、`video_rate_args` 传参、`FailureLedger` 消解。 |

### M0-FE：前端编辑器预览失真止血（前端 `J:\Clipweight-Client`）

| 序号 | 动作 | 文件路径 | 核心实现要点 |
|---|---|---|---|
| **F0.1** | `[MODIFY]` | `src/features/preview/mgRenderer.ts` | 1. 修复 `clip_inset` 漏加 `ex/ey`、`mask`/`text_gradient` 在 `text` 真实锚点计算前执行；<br>2. 修复 `shape` 兼容 `color`/`background` 与 `linear-gradient` 解析（Canvas `createLinearGradient`）、圆角描边走路径而非 `strokeRect`、`line` 改画实心矩形条而非斜对角线；<br>3. 修复 `font_weight: "bold"` 解析、`text` 多行换行与 `letter_spacing`、`scale_x`/`scale_y` 与 `box_shadow`；<br>4. 改 `ctx.globalAlpha *= opacity` 不覆盖外层透明度；修复 `resolveElementProps` 跨段继承前序属性防淡出弹回 0；图片 `onload` 触发重绘、`onerror` 记录失败防 60fps 死循环。 |
| **F0.2** | `[MODIFY]` | `src/features/preview/motionSpecOverlay/mgLayout.ts`、`mgDomPlan.ts`、`MotionSpecOverlay.tsx`、`src/features/preview/engine/compositor.ts`、`src/features/preview/mgFidelity.ts` | 1. `mgLayout.ts` 移除 `right`/`bottom` 错误的 `-50%` 平移，消费 `x_offset`/`y_offset`；<br>2. `mgDomPlan.ts` & `MotionSpecOverlay.tsx`：传入并替换 `mg_params`（消灭 `{text}`/`{author}`）、补齐 `bg`/`line`/`circle`/`ring`/`arc` 渲染（消灭 100×100 白方块）、保留原始元素索引防过滤后串位；<br>3. `compositor.ts` 保留外层变换矩阵不暴力 `setTransform` 清零、按 `clip.id` 而非 `asset_id` 上报 fidelity；<br>4. `mgFidelity.ts` 补齐 `unsupportedProps` 与 `approxProps` 标签映射，使「N 处差异」角标真实生效。 |
| **F0.3** | `[MODIFY/NEW]` | `src/features/preview/mgRenderer.motionSpec.test.ts`、`src/features/preview/motionSpecOverlay/mgDomPlan.test.ts`、`src/features/preview/previewFidelity.test.ts` | 覆盖 `line` 矩形条、`shape.color`、梯度、占位符替换、过滤后索引对齐、淡出段属性保持、3D/blur fidelity 角标断言。 |

**M0 验收门禁**：
```powershell
cd J:\Clipwright; pytest tests/clipwright/test_animation_m0_fixes.py -q
cd J:\Clipweight-Client; npm run typecheck; npx vitest run src/features/preview/mgRenderer.motionSpec.test.ts src/features/preview/motionSpecOverlay/mgDomPlan.test.ts src/features/preview/previewFidelity.test.ts
```

---

## M1 · 动效与排版引擎跃升 + 渲染主栈升级（叠加动画 & 高质量动效达标）

### M1-BE（后端 `J:\Clipwright`）

| 序号 | 动作 | 文件路径 | 核心实现要点 |
|---|---|---|---|
| **B1.1** | `[NEW]` | `clipwright/schema/scene_graph.py` | 定义 `AnimationMode`（`overlay`/`full_animation`/`motion_fx`/`talking_head`）、`LayoutRegion`、`AvoidBox`、`BeatTrigger`、`SceneNode`（容器 `vstack`/`hstack`/`grid`/`group` + 语义组件 `kinetic_headline`/`kpi_counter`/`bar_chart`/`progress_ring`/`comparison_cards`/`flow_steps`/`quote_callout`/`bullet_list`/`annotation_pointer`/`media_frame`）、`MotionPreset`、`CameraSpec`、`AnimationSceneGraph`。 |
| **B1.2** | `[NEW]` | `clipwright/animation/layout_solver.py` | 确定性排版求解器：结合画布宽高（16:9 / 9:16）、中英混排真实字宽测算、安全边距与 `avoid_boxes`（字幕带 + 人物框），将 `AnimationSceneGraph` 确定性求解为无重叠、无越界、层级清晰的像素布局，并编译为标准 `MGDef v2`（含物理弹簧采样、容器 `stagger_ms`、完整 `0%/100%` stop）。 |
| **B1.3** | `[MODIFY]` | `clipwright/animation/mg_renderer.py` & `clipwright/animation/mg/validator.py` | 升级支持 `MGDef v2` 新增 5 种高阶原语：`svg_path`（`stroke-dashoffset` 描边生长）、`counter`（WAAPI/timeline 逐帧数值插值）、`clip_wipe`（`clip-path: inset(...)` 擦除揭幕）、`backdrop_card`（局部毛玻璃/柔和投影卡片）、`group`（嵌套父子变换与 `camera` 推拉运镜）。 |
| **B1.4** | `[NEW/MODIFY]` | `clipwright/animation/browser_pool.py` & `clipwright/animation/hyperframes_renderer.py` | 实现常驻 Headless Chromium 实例池（`BrowserRenderPool`）：支持按需动态调整视口、并发多页渲染、崩溃自动拉起与空闲回收；`HyperframesRenderer` 优先复用常驻池，消除每段独立冷启动开销。 |
| **B1.5** | `[MODIFY]` | `clipwright/animation/mg_fastpath.py` | 修复并扩容 PIL 快路径：白名单新增 `id`/`name`/`text_align`/`text_stroke`/`scale_x,y`/`style.background`/CJK 字体栈；修复 `line` 居中锚点、旋转+位移逆矩阵、负坐标裁剪安全合成、直通 Alpha 抗锯齿混合（消除预乘黑边），目标简单动画命中率 ≥ 40%。 |
| **B1.6** | `[MODIFY]` | `clipwright/agents/animation_agent.py` & `clipwright/services/render.py` | 1. 解除 `min(duration, 6.0)` 硬截断，长片段支持多节拍演进；<br>2. 动画轨支持多图层（`bg_anim` / `main_anim` / `accent_anim`），允许合理叠加不再单轨静默丢弃；<br>3. 合并 `RenderService` 连续叠加滤镜链路，将成片总重编码代数压至 ≤ 2 代。 |
| **B1.7** | `[NEW]` | `tests/clipwright/test_scene_graph_and_renderer_v2.py` | 测试 `SceneGraph` 16:9 / 9:16 排版零重叠与 `avoid_boxes` 避让、`MGDef v2` 5 类新原语 HTML 渲染、`BrowserRenderPool` 复用与容错、`mg_fastpath` 命中率与几何一致性。 |

### M1-FE（前端 `J:\Clipweight-Client`）

| 序号 | 动作 | 文件路径 | 核心实现要点 |
|---|---|---|---|
| **F1.1** | `[MODIFY]` | `src/features/preview/mgRenderer.ts` & `src/features/preview/mgFidelity.ts` | 同步支持 `MGDef v2` 原语渲染：`svg_path`（`Path2D` + `setLineDash` 描边进度）、`counter`（实时插值格式化显示）、`clip_wipe`（动态裁切区）、`backdrop_card`（局部半透明圆角阴影卡）、`group`（嵌套 `ctx.save/translate/scale/rotate` 继承变换）；更新 `mgFidelity.ts` 白名单。 |
| **F1.2** | `[MODIFY]` | `src/features/preview/engine/compositor.ts` | 支持多条 `ANIMATION` 图层轨按 `track.index` 严格分层叠加合成，确保 `bg_anim < main_anim < accent_anim < caption` 正确遮挡序。 |
| **F1.3** | `[NEW]` | `src/features/preview/mgRenderer.v2.test.ts` | Vitest 验证 5 种 `MGDef v2` 原语与多图层叠加预览渲染及 fidelity 零误报。 |

---

## M2 · 真视觉闭环 + 视频类型软编排 & Harness 自主编排解耦

### M2-BE（后端 `J:\Clipwright`）

| 序号 | 动作 | 文件路径 | 核心实现要点 |
|---|---|---|---|
| **B2.1** | `[NEW]` | `clipwright/tool/frame_context_tool.py` & `clipwright/tool/__init__.py` | 新增只读工具 `FrameContextSampleTool`（`capability="frame_context_sample"`, `permission_tier="read"`, `dry_run_capable=True`）：对视频指定时间窗抽取首/中/尾关键帧，输出帧路径、9 宫格亮度矩阵、主色与当前 `CAPTION` 轨字幕高度/时间窗；供 `AnimationAgent` 与 Harness 自动调用。 |
| **B2.2** | `[MODIFY]` | `plugins/visual_judge/judge.py` & `clipwright/animation/agentic/frames.py` & `clipwright/animation/agentic_runtime.py` & `clipwright/animation/mg/config.yaml` | 1. `frames.py` 支持将透明动画真实叠合到对应背景帧上以真实分辨率按 `0/25/50/75/100%` 抽帧；<br>2. `visual_judge` 补齐确定性重叠/越界/对比度/静止帧差硬检 + VLM 多模态审片；<br>3. 统一主路径接入视觉审片与按 `failure_id` 定向修复（最多 2 轮），配置支持 `fast_deterministic` / `full_vlm` 档位，默认开启确定性硬检。 |
| **B2.3** | `[MODIFY]` | `clipwright/schema/creative_bundle.py`、`clipwright/schema/category_spec.py`、`clipwright/services/blueprint_resolver.py` | 1. 新增 `StageOrchestrationHint(recommended_order, optional_stages, stage_notes, rationale)` 至 `CreativeBundle` 与 `EffectiveCreativeBlueprint`（附 `provenance` 溯源）；<br>2. `BlueprintResolver` 合并视频类型软编排建议（允许 Persona 或用户覆盖局部 `stage_notes`）。 |
| **B2.4** | `[MODIFY]` | `clipwright/category/builtin_bundles.py`、`plugins/{shortform,gaming,news,tutorial}_category/main.py`、`clipwright/api/type_maker.py` | 为 12 个官方视频类型配置差异化 `stage_orchestration` 软建议（如 `explainer_animation` / `talking_head` 推荐先 `audio` 再 `edit`/`animation` 且 `material` 可选；`knowledge_longform` 推荐 `structure → audio → material → edit → animation → quality`；`kichiku_fastcut` / `lyric_mv` 保留节奏剪辑优先）；`type_maker` API 完整透传与校验该字段。 |
| **B2.5** | `[MODIFY]` | `clipwright/services/stage_closure.py`、`clipwright/services/stage_inputs.py`、`clipwright/services/stage_merge.py`、`clipwright/services/agent_kernel.py`、`clipwright/agents/audio_agent.py`、`clipwright/agents/edit_agent.py` | 1. `stage_closure.py` 分离**硬数据前提**与**软推荐序**，彻底取消 `edit` 对 `material` 的硬依赖及 `audio` 必须在 `animation` 之后的硬依赖；<br>2. `audio_agent.py` 支持仅凭 `script_skeleton` 先行产出 `audio_timeline` + `captions`（含词级时间戳）写回黑板，也兼容在已有 `timeline` 上后置配音；<br>3. `edit_agent.py` 支持消费黑板上已有的 `audio_timeline` / `captions` 构建严格音画锚定的时间线，且无 `candidate_clips` 时允许生成纯动画/口播原片时间线；<br>4. `stage_merge.py` 任一修改时间线的阶段（`edit`/`animation`/`audio`）结束均刷新 `final_timeline` 且保护既有轨不被覆写；<br>5. `agent_kernel.py` 注入视频类型的 `stage_orchestration` 并明确标注“软建议，非强约束，由主 Agent 结合实际需求自主编排”，同时封堵兜底补派跳过 `animation` 的漏洞。 |
| **B2.6** | `[MODIFY]` | `clipwright/agents/quality_agent.py` & `clipwright/agents/animation_agent.py` | 1. `quality_agent.py`：接入 `visual_judge`、修复 `#ffffffff` 8 位 hex 对比度绕过、`text_style` 加入 `redo_agent="animation"` 映射、升级 `mg_html` 缺失与 0 动画覆盖率为可拦截告警/错误；<br>2. 清理/归档未接入主流程的 `two_stage.py` / `renderer.py` / `style_frames.py` 孤岛代码，收口到单一主路径。 |
| **B2.7** | `[NEW]` | `tests/clipwright/test_visual_loop_and_soft_orchestration.py` & `tests/clipwright/golden/test_animation_golden_suite.py` | 测试视觉审片闭环、12 官方类型软编排、Harness 自由顺序（先 audio 后 edit/animation 与先 edit 后 audio 双向通过）以及 12 用例 Golden Benchmark 套件。 |

### M2-FE（前端 `J:\Clipweight-Client`）

| 序号 | 动作 | 文件路径 | 核心实现要点 |
|---|---|---|---|
| **F2.1** | `[MODIFY]` | `src/types/creativeBundle.ts` & `src/features/creative-bundle/SixElementBundleEditor.tsx` & `src/pages/admin/TypeDetailPage.tsx` | 扩展 `CreativeBundle` 增加 `stage_orchestration?: StageOrchestrationHint`；在六元编辑器增加折叠/清晰的「子 Agent 软性编排建议（供主 Agent 自主参考）」区域：支持上下调序、勾选可选跳过阶段、填写阶段说明与依据（所有文本过 `asText()`）。 |
| **F2.2** | `[MODIFY]` | `src/features/creative-bundle/SixElementBundleEditor.test.tsx` | 验证软性编排顺序调整、可选阶段勾选与序列化透传。 |

---

## M3 · 纯动画独立完成一期视频（`full_animation` 模式）

### M3-BE（后端 `J:\Clipwright`）

| 序号 | 动作 | 文件路径 | 核心实现要点 |
|---|---|---|---|
| **B3.1** | `[NEW]` | `clipwright/animation/style_bible.py` | 实现全片导演 **Style Bible** 生成与消费器：根据 `EffectiveCreativeBlueprint`（CSS `VisualStyleTheme` + `AnimationStyleGuide` + Persona）在逐幕生成前锁定唯一全片视觉宪法（主/辅/强调色板、动态底纹类型 `solid`/`gradient`/`grid`/`paper_grain`、字体栈、动效曲线性格、幕间转场语法），保证全片 20–50 幕画风高度统一。 |
| **B3.2** | `[MODIFY]` | `clipwright/agents/structure_agent.py` & `clipwright/agents/edit_agent.py` & `clipwright/agents/animation_agent.py` | 1. `StructureAgent` 在纯动画意图/类型下输出完整动画分镜（视觉隐喻、镜头类型、底纹意图、幕间转场），不再强制依赖实拍素材；<br>2. `EditAgent` 在无 `video`/`image` 素材时，基于音频/配音时长与分镜节拍构建纯动画时间线骨架（保留音频轨、字幕轨与动画场景标记轨）；<br>3. `AnimationAgent` 识别无底视频/纯动画模式：先定 Style Bible，再按三层画布（`bg_anim` 自主动态背景 `allow_opaque_background=True` + `main_anim` 主体图解/可按需调 `image_generate` 插画 + `accent_anim` 幕间遮罩/推拉转场）逐幕生成。 |
| **B3.3** | `[MODIFY]` | `clipwright/services/render.py` | 解除 `_render_inner`（`#L1371-L1555`, `#L2537`, `#L2748`）对 `video_segments` 非空的硬限制：当时间线无实拍视频但含 `animation`/`text` 轨时，按总时长与 Style Bible 底色通过 FFmpeg `color=c=...:s=WxH:r=fps:d=dur` 自动合成底层画布流，正常叠加多图层动画、音频与字幕直出 MP4。 |
| **B3.4** | `[NEW]` | `tests/clipwright/test_full_animation_pipeline.py` | 端到端测试：零实拍素材输入 → Style Bible 一致性 → 三层动画轨生成 → `RenderService` 无底视频直出合法 MP4（含音轨、字幕、非空动画画面）。 |

### M3-FE（前端 `J:\Clipweight-Client`）

| 序号 | 动作 | 文件路径 | 核心实现要点 |
|---|---|---|---|
| **F3.1** | `[MODIFY]` | `src/features/preview/engine/compositor.ts` & `src/features/preview/PreviewPanel.tsx` | 确保时间线无 `video` 轨、仅有 `animation`/`text`/`audio` 轨时，前端预览画布正常按项目底色 + 多层 `MGDef` 60fps 流畅播放与导出预览，不出现“无视频源”空态阻塞。 |

---

## M4 · 分层 `subject_detector` 插件体系 + 口播 Agent 自主构图伴随演示

### M4-BE-1：引擎中立协议 + 核心能力插件 + CV / VLM 双 Provider 插件（后端 `J:\Clipwright`）

| 序号 | 动作 | 文件路径 | 核心实现要点 |
|---|---|---|---|
| **B4.1** | `[NEW]` | `clipwright/providers/subject_base.py` | 引擎中立协议（零 CV/VLM 依赖）：定义 `NormalizedBox`、`SampledFrame`、`FrameSubjectObservation`、`SubjectShotSegment`、`SubjectDetectionResult`、`SubjectDetectorProvider(ABC)`（`provider_id`, `display_name`, `priority`, `is_local`, `config_schema`, `is_available()`, `async detect_frames()`）以及线程安全注册表 `SubjectDetectorRegistry`（支持按优先级/用户首选解析、热插拔与列表元数据导出）。 |
| **B4.2** | `[MODIFY]` | `clipwright/plugins/contribution.py` & `clipwright/plugins/contribution_dispatch.py` & `clipwright/api/providers.py` | 1. 新增 `ContributionKind.SUBJECT_DETECTOR_PROVIDER = "subject_detector_provider"` 并接线至 `SubjectDetectorRegistry`；<br>2. 在 `GET /api/providers/available` 与 `GET /api/providers/schemas` 中下发 `subject_detector` 类 Provider 的 `provider_meta` 与 `config_schema`（遵守不变量 #24，前端零硬编码即可自动配置）。 |
| **B4.3** | `[NEW]` | `plugins/subject_detector/plugin.yaml`、`plugins/subject_detector/main.py`、`plugins/subject_detector/detector.py`、`plugins/subject_detector/smoothing.py` | **核心能力插件（不绑定具体算法）**：<br>1. 贡献只读语义能力工具 `SubjectDetectTool`（`name="frame_subject_detect"`, `capability="frame_subject_detect"`, `permission_tier="read"`, `dry_run_capable=True`, `supported_agents=("master", "animation", "edit", "quality")`）；<br>2. 实现自适应视频抽帧、切镜检测、通过 `SubjectDetectorRegistry` 调度可用 Provider（支持首选 + 失败自动回落）、跨帧中值平滑与人脸安全边距扩张、反算各方向 `safe_zones`、工作区按 `(path, mtime, start, end)` 缓存；<br>3. 无可用 Provider 时返回 `available=False` 与清晰诊断，不抛异常阻塞。 |
| **B4.4** | `[NEW]` | `plugins/subject_provider_cv/plugin.yaml`、`plugins/subject_provider_cv/main.py`、`plugins/subject_provider_cv/provider.py` | **OpenCV / MediaPipe Provider 插件**：<br>1. 贡献 `ContributionKind.SUBJECT_DETECTOR_PROVIDER`（`id="cv_local"`, `priority=100`, `is_local=True`）；<br>2. 暴露 `config_schema`（`backend: auto|mediapipe|opencv`, `min_confidence`, `enable_pose`）；<br>3. 懒加载检测 `mediapipe`（FaceDetection + Pose）与 `cv2`（YuNet / Haar Cascade），毫秒级离线输出 `persons` 与 `faces` 归一化框；未安装依赖时 `is_available()` 返回 `False` 并给出安装提示。 |
| **B4.5** | `[NEW]` | `plugins/subject_provider_vlm/plugin.yaml`、`plugins/subject_provider_vlm/main.py`、`plugins/subject_provider_vlm/provider.py` | **VLM 多模态 Provider 插件**：<br>1. 贡献 `ContributionKind.SUBJECT_DETECTOR_PROVIDER`（`id="vlm_vision"`, `priority=60`, `is_local=False`）；<br>2. 暴露 `config_schema`（`max_grid_frames`, `model_role`, `detect_gestures_and_props`）；<br>3. 将采样帧拼成带 0..1 归一化网格标尺的 Contact Sheet，调用 `LLMService`（`role="vision"`）单次结构化输出每帧的 `persons`/`faces`/`salient_regions` 与构图观察摘要。 |

### M4-BE-2：Agent 自主构图运镜能力与口播词级节拍同步（后端 `J:\Clipwright`）

| 序号 | 动作 | 文件路径 | 核心实现要点 |
|---|---|---|---|
| **B4.6** | `[NEW/MODIFY]` | `clipwright/schema/timeline.py`、`clipwright/tool/clip_framing_tool.py`、`clipwright/tool/__init__.py`、`clipwright/services/render.py` | 1. 在 `Clip` 元数据/结构中标准化 `framing_keyframes`（支持 `time_sec`, `scale`, `translate_x`, `translate_y`, `crop_rect`, `border_radius`, `easing`）；<br>2. 新增工具 `SetClipFramingTool`（`capability="set_clip_framing"`, `permission_tier="write_local"`, `supported_agents=("master", "edit", "animation")`）：**不写死任何分屏条件**，让 Harness 与 Agent 根据 `frame_subject_detect` 结果自主决定是否把人物平滑侧移腾出展示区、或放大景别、或保持固定不动；<br>3. `RenderService` 支持对含 `framing_keyframes` 的 `video` clip 用 FFmpeg 平滑插值渲染缩放/平移/圆角裁切。 |
| **B4.7** | `[NEW/MODIFY]` | `clipwright/animation/speech_beats.py`、`clipwright/agents/animation_agent.py`、`clipwright/prompts/engine/animation_prompt.py` | 1. `speech_beats.py`：读取时间线 `CAPTION` 轨与词/句级时间戳，提取语义触发点（`BeatTrigger`）与动态字幕带真实高度，连同 `frame_subject_detect` 返回的 `safe_zones` / `recommended_avoid_boxes` 注入 `AnimationAgent` 与 Harness 上下文；<br>2. 更新 `AnimationAgent` 与 Harness 提示词：引导 Agent 综合“人物位置 + 口播要点密度 + 视觉风格”**自主决定**是侧栏伴随、视频平滑侧移分屏、肩部轻量浮窗还是短时全屏动画切出，并按口播时间戳驱动要点逐条弹出。 |
| **B4.8** | `[NEW]` | `tests/clipwright/test_subject_detector_and_talking_head.py` | 测试 `SubjectDetectorRegistry` 热插拔、`subject_detector` 抽帧平滑与安全区反算、CV Provider 与 VLM Provider 各自可用/降级切换、`set_clip_framing` 关键帧校验与渲染、口播词级节拍对齐与人脸零遮挡断言。 |

### M4-FE（前端 `J:\Clipweight-Client`）

| 序号 | 动作 | 文件路径 | 核心实现要点 |
|---|---|---|---|
| **F4.1** | `[MODIFY]` | `src/features/preview/engine/compositor.ts` & `src/pages/admin/ProvidersPage.tsx` | 1. `compositor.ts` 消费 `video` clip 的 `framing_keyframes`（平滑插值 `scale`/`translate_x`/`translate_y`/圆角裁剪），使 Agent 自主编排的口播侧移分屏在编辑器实时预览中 1:1 还原；<br>2. 校验 `ProvidersPage.tsx` 自动通过 `/api/providers/schemas` 展示与配置 `subject_detector` 双 Provider（不写任何硬编码厂商分支）。 |
| **F4.2** | `[NEW]` | `src/features/preview/clipFraming.test.ts` | 验证口播视频 `framing_keyframes` 缓动插值、侧移分屏与动画层叠加渲染及复位归零。 |

**全量最终验收门禁**：
```powershell
cd J:\Clipwright; pytest tests/clipwright/test_animation_m0_fixes.py tests/clipwright/test_scene_graph_and_renderer_v2.py tests/clipwright/test_visual_loop_and_soft_orchestration.py tests/clipwright/test_full_animation_pipeline.py tests/clipwright/test_subject_detector_and_talking_head.py tests/clipwright/golden/test_animation_golden_suite.py -q
cd J:\Clipweight-Client; npm run typecheck; npx vitest run src/features/preview/ src/features/creative-bundle/
```

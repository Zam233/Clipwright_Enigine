# Clipwright 动画 Agent 深度根因诊断与全能力重构总纲（Plan）

> **日期**：2026-12-23  
> **分支**：双仓 `ref/zam_animation_agent_refined`（基于 `ref/zam_refined_persona_and_video_type`，后端 `b3782b9` · 前端 `536b285`）  
> **配套文档**：
> - PRD：[animation-agent-refined-prd-2026-12-23.md](animation-agent-refined-prd-2026-12-23.md)
> - Coding Plan：[animation-agent-refined-coding-plan-2026-12-23.md](animation-agent-refined-coding-plan-2026-12-23.md)

---

## 1. 背景与最终目标

当前动画 Agent 存在两个直观顽疾：**LLM 频繁生成错误/残缺动画**，以及**即便生成成功，成片与编辑器预览效果也极差**。

本次重构瞄准四大核心产品目标：
1. **合格的叠加动画（Overlay Animation）**：在实拍/素材视频上叠加透明通道动画，可读性强、不闪烁、不回弹、不叠字、配色与底图自洽、与 Persona 和视频类型美学一致。
2. **纯动画独立完成一期视频（Full-Animation Video）**：无需任何实拍素材，从脚本/配音独立生成全片连贯、风格统一、含自主动态背景层与幕间转场的完整纯动画成片，并由 `RenderService` 直接导出。
3. **合格的动效（Motion Graphics & Kinetic FX）**：摆脱“静态贴图 + 机械平移”，具备真物理弹簧曲线、错峰编排（stagger）、SVG 路径描边、数字滚动、图表生长、遮罩揭幕、逐字/逐词排版动效与镜头运镜。
4. **口播出镜配合人物画面完成动画演示（Talking-Head Companion）**：感知口播画面中的人物/人脸安全区与字幕/词级口播节奏，由 Agent 与 Harness 自主决定如何构图（侧栏伴随、平滑侧移分屏、局部角标或短时全屏动画切出）和动画怎么运动，绝不糊脸、不撞字幕、不与口播脱节。

---

## 2. 两轮全链路根因深度诊断（基于源码与真实样本实证）

调研覆盖后端 `J:\Clipwright` 全链路（`StructureAgent` → `AnimationCatalog` → `EditAgent` → `stage_inputs` → `StyleInterpreter` & 插件 → `AnimationAgent` → `MGGenerator`/`type_specs`/`text_generation`/`prompts`/`agentic` → `AudioAgent`/`narration_events` → `QualityAgent` → `MGRenderer`/`HyperframesRenderer`/`RenderService`）、近期真实样本（`clipwright/animation/mg/generations/gen_20261122_*`、`gen_20261210_*`），以及前端 `J:\Clipweight-Client` 预览引擎。

结论：**当前问题并非单纯模型能力弱，而是 8 条跨层级系统性缺陷链叠加导致“输入被破坏 → 规则自相矛盾 → 后处理毁掉成果 → 渲染与合成二次劣化 → 预览失真”。**

### 2.1 为什么 LLM 总生成错误动画？

1. **默认 `modular=true` 模式下，9,612 字 MG Schema 文档彻底失踪**：
   - `clipwright/animation/prompting.py:16, 226-234` 导入了 `ANIMATION_PROMPT_BASE`（唯一完整定义元素类型、`ANIMATABLE_PROPS`、`VALID_EASINGS`、`keyframes`/`params` 契约的文档）但**从未引用**。`compose_mg_system_prompt()` 只喂了 731 字 `ANIMATION_PROMPT_CORE` + 8 条一句话 skill，反而在无 `tools` 参数的纯 JSON 调用里硬塞 Agent 工具指南（`MG_BATCH_CONTRACT` + `COMMON_TOOL_GUIDE`）并被 `generator.py:1315-1316` 双重拼接。
2. **`description` 在 2,000 字符处被硬截断，直接砍掉正文与输出要求**：
   - `clipwright/animation/mg/type_generation.py:77-154` 拼出的 38 类类型提示词动辄 2,835–4,196 字（`bar_chart` 2835 / `comparison` 2987 / `line_chart` 3508 / `flow_chart` 4196），进 `generator.py:1318` 被 `_sanitize_user_data(description, 2000)` 直接腰斩，末尾的「本段要表达的内容 / 时长 / 同片上下文 / 输出硬性要求」全部消失。
3. **全部 Few-Shot JSON 示例均为“毒药 Schema”，且提示词规则互相打架**：
   - 全部 4 份含 JSON 示例的类型模板（`bar_chart`/`comparison`/`flow_chart`/`line_chart`）与**全部 6/6 文字类型 `.md` 示例**都使用渲染器不认的 `"position":"center"` + `"props":{...}` + `shape/circle` 上写 `"content"`；21 个类型 `.md` 甚至写着“用 Canvas 2D 代码画”；`type_specs.py` 填入 `_GENERIC_CONSTRAINTS` 致全部 38+ 类型 `.md` 的 `## Semantic constraints` 永不加载。
   - `clipwright/animation/brief.py:36-44` 注入不在 `validator.py` 白名单的 `easing="snap"/"glide"` 与强覆盖 Persona 的米白底+纯黑字 `#111111`；`prompts/engine/text.py:17` 声称不支持 `text_stroke` 而 `animation_prompt.py:69` 要求用；`type_generation.py:146-147` 非 raw string 写出 `<TAB>ext_shadow`；`prompt_skills.py:28-61` 精确标签失配导致 `text-box`/`multi-line`/`card-labels` 永远选不中；`motion_recipes.yaml:114` 用单字“说”误命中绝大多数中文描述，且推荐 10–24px 微动被 77px 门禁拒掉。
4. **LLM 调用、解析与修复层漏洞百出**：
   - `generator.py:677-1576` 与 `text_generation.py:56-81`：不剥离 `<think>...</think>` 推理块；不传 `response_format` / 模型角色；不查 `resp.success`；截断 JSON 修补循环永远只追加 `}` 不追加 `]`；critique/repair 把 6k–15k 的 `mg_def` 截断在 4,000 字；critique 误调设计模板 `_design_system_template` 且绕过 `_parse_critique`；修复输出不跑 `repair_mg_json` 即抛弃；文字动画重试为盲重试不回传错误。
5. **上游 `StructureAgent` / `AnimationCatalog` / `EditAgent` 在送入前就把输入破坏**：
   - **长文稿退化**（`structure_agent.py:931-1058`）：≥4 段走 `_annotate_segments` 时丢弃完整 `system_prompt`（`creative_brief`/`persona_prompt`/`vision_prompt` 全丢）、强迫每段必含 1 个动画（40 段变 40 动画）、`anim_guide[:1500]` 拦腰截坏 `mg_dynamic` JSON 格式、`seg[:120]` 截掉口播后半段；`_enrich_scene_animations` 甚至不传口播稿；`_ensure_outro_animation` 注入裸 `【文字动画】text_fade_in`。
   - **标记解析 6 大 Bug**（`catalog.py:259-353`）：多行 JSON 缺 `re.DOTALL` 必断；尾随中文句号 `。` 致 `json.loads` 失败；同行多标记互相吞噬；不认 `【转场】`；未命中逻辑动画被改写成 `{"type":"logic","anim_id":"text_fade_in"}` 在下游连败 3 次；`payload["data"]` 与 `payload["style"]` 被 `AnimationAgent` 静默扔掉。
   - **B-roll 拆片复制与 `v_3_12` 上屏**（`edit_agent.py:625-876`）：一幕拆 N 个短 B-roll 时把同一标记复制到**每个短 clip**；`MGGenerator.generate()` 甚至没有 `duration` 参数，短 clip 烧完费用后命中 `duration < mg_dur` 被丢弃；`_handle_typed_animation` 先写去重指纹再判时长导致整幕 0 动画；未透传 `title`/`keywords`/`narration` 反写 `label="v_3_12"`，致裸文字动画直接把 **`"v_3_12"`** 渲染上屏。
   - **批量预生成洗空上下文 & 并发污染**（`animation_agent.py:2366-2465`、`animation_batch.py:114-195`）：丢弃 `category`/`persona`/`_persona_prompt`/`vision_prompt`/`web_context`/`_image_index`/`_animation_plans`/`fps`/`params`，`_prefetch_mg_dynamic` 甚至不存 `html`；12 并发共用 1 个 `MGGenerator` 实例互相覆盖状态；`_mg_cache_key` 漏掉宽高/背景/类型致横竖屏串缓存。
6. **6 套并行生成路径 + Agentic 视觉闭环 4 个 P0 断裂**：
   - `two_stage.py` / `scene_renderer.py` / `style_frames.py` / `qa_engine.py` / `renderer.py` 均为零生产调用孤岛；`agentic_loop` 默认关闭且存在 `FailureLedger` 只增不销（修完被强行覆写）、`revise_mg` 缺 `html` 被丢弃、`allow_opaque_background` 漏传、`read_file(mode="image")` 看不到像素且缺 `success:True`、`capture_preview_frames` 固定 1920×1080+#111111 且把 0..1 进度误当秒只截前 1 秒；`config.yaml` 质检开关全关、`semantic_layout.py` 已被掏空。

### 2.2 为什么即使生成“成功”，成片与预览效果也极差？

1. **Persona 配色被 `custom_style` 插件默认劫持**：
   - `plugins/custom_style/main.py:40-132`（`priority=100`）默认启用且永远返回硬编码默认蓝红黄色板 + `font_size=28`，直接短路 `StyleInterpreter._llm_interpret`；且 `StyleInterpreter` 输出 `text_color` 而下游读 `font_color`，模板写死 `system-ui, HF Symbols, sans-serif` 跳过 Persona 字体覆盖。
2. **后处理把好动画改坏（全程隐身 + 叠字 + 覆写关键帧）**：
   - `type_generation.py:415-457` `ensure_motion_floor` 把 `kfs[0]`（几乎必然 `opacity: 0`）涂满 5 帧致主元素**全程隐身**并改为机械左右抖 `0→+5%W→0`，而 `animation_agent.py:2688-2700` 对**所有 `mg_dynamic` 无条件调用**！同时 `type_generation.py:543-586` 就地修改致 `mg_def != raw.get("mg_def")` 恒 False，补上的 `text_shadow` 永不重渲染。
   - `layout.py:102-125` `_center_text_in_cards` 把任意 `≥120×80` 底板当单张卡片，把标题、左栏、右栏全部推到同一中心点叠死（`gen_20261210_093246` 实证）。
   - `plugins/text_motion_core/providers/core.py:45-221` 丢弃副标题、覆写 LLM 自定义关键帧、写非法 `"18%"` 致校验失败、对 `x="center"` 调 `float()` 崩溃；`animation_agent.py:1355-1449` 合并好的 Persona 样式和 56px 下限没传给 `apply_text_style_to_clip`。
   - `motion_interpolation.py:80-93` 弹簧方程漏写 `(x - 1.0)` 致所有 `spring` 冻死在 0；`motion_compiler.py:95-96` 0..1 归一化坐标未乘宽高致元素挤在 `(0.5px, 0.4px)`。
3. **浏览器 CSS 渲染连环翻车**：
   - `mg_renderer.py:78, 489-512, 588`：`text_stroke` 在 `STATIC_EXCLUDE_KEYS` 成死代码；`border_radius` 与关键帧 `height`/`font_size`/`letter_spacing`/`border_width` 缺 `px` 被 Chrome 忽略（竖条/柱状图生长全程不动）；未解包 `kf.properties` 输出非法 CSS；幻觉 `fill`/`radius` 退化为默认 `#4f8cff` 蓝块 + `4px` 圆角；缺 `0%`/`100%` stop 致开场闪现、片尾反向闪回（`gen_20261210_093202`/`093002` 实证）。
   - 非 MG `@keyframes` 覆盖 inline `translate(-50%,-50%)`（`catalog.py:486-622`）致居中元素偏移半宽/半高；MG `line` 居中双重负偏移（偏 220px）；居中无宽文本被 CSS `left:50%` 限制在半屏折行且 `\n` 变空格；无 CJK 字体栈；本地 `image` 因未 `unquote` + 临时目录相对路径 + Chrome 拦截 `file:///` **100% 裂图**；多图解 45s 批次无退场且 `hf_timeline.py:72-86` 不隐藏时段外元素导致层层重影叠死。
4. **成片双重音画漂移 + 5–9 代 2 Mbps 画质雪崩**：
   - **硬性阶段倒挂**：`stage_closure.py` 写死 `structure → material → edit → animation → audio → quality`，配音调时长后唯一后置对齐器 `narration_events.py:122-223` 在上传配音下 **100% 失效**，在 TTS 下距离排序**写反**。
   - **`xfade` 漂移 Off-by-one**（`render.py:684-699`）：从第 2 段起全片动画/字幕/音频比画面晚 1 个转场时长，2 片段跳过校正，空洞补黑未计入漂移。
   - **画质糊烂**：`render.py` 与 `hyperframes_renderer.py` 6 处重编码全部漏传 `video_rate_args`，NVENC 默认掉到 **2 Mbps**，叠 5–9 代有损重编糊成马赛克；BT.601 色偏 + `yuva420p` 彩字发虚；`pad` 缺透明色刷黑边；`int(fps)` 截断 `29.97→29` 周期掉帧；`anim_scrim.py` 淡入第 1 帧即满强度暴闪黑箱且短读截断视频；`mg_fastpath` 命中率 0% 且被 Hyperframes 门禁连坐。
5. **前端预览失真 & 质检漏检 & 四大场景断层**：
   - 前端 `mgDomPlan.ts` / `MotionSpecOverlay.tsx` 暂停态显示 `{text}`、把非文本/图片全画成 **100×100 白方块**、过滤后下标错位；`mgRenderer.ts` 把 `line` 画成斜对角线、淡出段属性弹回 0；`mgFidelity.ts` 漏报 3D/blur/mask 差异。
   - `QualityAgent` 视觉质检零调用、`#ffffffff` 绕过纯白字检测、全片 0 动画也能 PASS、`text_style` 缺 `redo_agent`。
   - `RenderService` 在 `video_segments == []` 时直接报错退出（无法做纯动画全片）；全仓**零人物/人脸区域检测能力**；逻辑动画硬截断 6s 且单轨丢弃叠加层。

---

## 3. 已拍板的五大核心架构决策（User Sign-off）

| 决策维度 | 最终架构裁定 |
|---|---|
| **1. 渲染引擎主栈** | 彻底修复并升级现有 **HTML/CSS/SVG + Headless Chromium（复用常驻实例池）+ 修复并扩容后的 PIL 快路径（`mg_fastpath`）**；不引入 Remotion/Manim 新运行时栈，确保与前端 Canvas 预览 1:1 契约对齐。 |
| **2. 口播居中人物与构图分屏权限** | **不在引擎中写死分屏/构图规则**。系统提供客观画面感知数据（人物/人脸安全区、亮度、字幕带）与原子级构图/视频轨运镜能力（`set_clip_framing` 等），由 **Harness（主 Agent）与 AnimationAgent/EditAgent 自主决定**画面如何分屏/缩放/偏移、动画如何运动以及何时全屏切出。 |
| **3. 人物/人脸检测分层插件架构** | 创建核心能力插件 **`plugins/subject_detector`**（仅提供统一语义能力 `frame_subject_detect`、数据结构、多帧平滑与 Provider 调度，不绑定任何具体算法/库）；具体检测算法由独立 **Provider 插件**实现（新增 `ContributionKind.SUBJECT_DETECTOR_PROVIDER`）。本期落地两类 Provider 插件：<br>• **`plugins/subject_provider_cv`**（OpenCV / MediaPipe 本地毫秒级检测 Provider）<br>• **`plugins/subject_provider_vlm`**（多模态 VLM 视觉模型估计 Provider） |
| **4. 编排机制与视频类型升级** | **废除硬性固定串行编排，回归 Harness 自主编排**。升级视频类型系统（`CreativeBundle` / `CategorySpec` / 12 官方类型 + TypeMaker/TypeDetail 前后端），允许视频类型声明**软性 Subagent 推荐编排顺序与说明（`stage_orchestration`）**；该配置作为软性参考注入 Harness，具体调用哪些 Subagent、按何种顺序、是否跳过/并行/重派，完全由 **Harness 的 LLM 结合用户需求与实时上下文自主判断**。同时解耦 `stage_closure` / `stage_inputs` / `stage_merge` 对固定 `edit→animation→audio` 的硬锁，使 `audio` 既可在 `edit`/`animation` 之前也可在其之后无损运行。 |
| **5. 推进节奏** | 按 **M0（全面止血）→ M1（动效与排版引擎跃升 + 渲染主栈升级）→ M2（真视觉闭环 + 视频类型软编排 & Harness 自主编排）→ M3（纯动画全片模式）→ M4（`subject_detector` 双 Provider 插件 + 口播 Agent 自主构图演示）** 稳步交付，M0 完成后即做真实样片对比验收。 |

---

## 4. 里程碑全景路线图

```mermaid
flowchart LR
    M0["M0: 全面止血\n(P0 Bug / Prompt / 渲染单位 / 画质同步 / 前端预览修复)"] --> M1["M1: 动效与排版引擎跃升\n(SceneGraph 编译器 / MGDef v2 动效原语 / 常驻 Chromium + PIL 快路径)"]
    M1 --> M2["M2: 视觉闭环 & Harness 软编排\n(自动背景帧采样 / Visual QA 闭环 / 视频类型软编排建议 + 解耦 stage 依赖)"]
    M2 --> M3["M3: 纯动画独立成片\n(Style Bible / 多图层画布 / RenderService 无底视频直出)"]
    M2 --> M4["M4: 口播伴随演示\n(subject_detector 核心插件 + CV/VLM 双 Provider + Agent 自主分屏/运镜 + 词级节拍同步)"]
```

详细功能规格、领域契约与验收标准见 [animation-agent-refined-prd-2026-12-23.md](animation-agent-refined-prd-2026-12-23.md)，精确到文件的实施任务清单与门禁命令见 [animation-agent-refined-coding-plan-2026-12-23.md](animation-agent-refined-coding-plan-2026-12-23.md)。

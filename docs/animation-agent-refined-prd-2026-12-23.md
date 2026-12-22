# Clipwright 动画 Agent 全链路重构与多场景演进 PRD

> **文档状态**：已确认方向 · 待编码落地（Ready for Implementation）  
> **日期**：2026-12-23  
> **工作分支**：双仓 `ref/zam_animation_agent_refined`（基于 `ref/zam_refined_persona_and_video_type`，后端 `b3782b9` · 前端 `536b285`）  
> **上位文档**：[animation-agent-refined-plan-2026-12-23.md](animation-agent-refined-plan-2026-12-23.md)  
> **配套实施文档**：[animation-agent-refined-coding-plan-2026-12-23.md](animation-agent-refined-coding-plan-2026-12-23.md)

---

## 1. 产品背景与北极星目标

### 1.1 问题摘要
经过对后端动画全链路（`StructureAgent` → `AnimationCatalog` → `EditAgent` → `StyleInterpreter` → `AnimationAgent` → `MGGenerator`/`text_generation` → `AudioAgent` → `QualityAgent` → `RenderService`）、真实生成产物（`2026-11-22` / `2026-12-10`）以及前端预览引擎的深度排查，确认当前动画效果极差并非单一模型问题，而是由以下五类系统性缺陷共同造成：
1. **Schema 失踪 + 输入腰斩 + 毒药示例**：默认 `modular=true` 丢弃了 9,612 字 Schema 文档；`description` 在 2,000 字处截断砍掉内容与要求；所有类型/文字示例使用了渲染器不认的 `props`/`position`/`fill`/`radius`；提示词自相矛盾并注入非法 easing。
2. **后处理与渲染器自毁**：`ensure_motion_floor` 将主元素首帧 `opacity:0` 复制到全部 5 帧导致隐身；`layout.py` 将底板内所有文本叠死在同一点；`mg_renderer.py` 的 `text_stroke` 为死代码、关键帧 `height`/`border_radius` 缺 `px` 导致生长静止、缺 `0%/100%` stop 导致闪烁回弹；本地图片因相对路径与 `file:///` 限制 100% 裂图；`custom_style` 插件默认劫持覆盖 Persona 配色。
3. **音画漂移 + 画质雪崩 + 预览失真**：硬性固定顺序导致动画跑在配音前、且后置对齐失效；`xfade` 漂移计算 off-by-one；6 处重编码漏传码率掉到 NVENC 2 Mbps 经 5–9 代压缩糊烂；`anim_scrim` 首帧暴闪黑箱；前端暂停态把非文本元素画成 100×100 白方块且暴露 `{text}` 占位符。
4. **能力断层**：`RenderService` 在无实拍底视频时直接报错退出（无法独立产出纯动画成片）；全仓零人物/人脸区域检测能力，口播场景必然糊脸撞字幕。
5. **硬性编排束缚**：`stage_closure` 与内核写死了固定串行顺序，限制了 Harness 依据视频类型与用户需求自主编排子 Agent 的能力。

### 1.2 北极星产品目标（四大核心场景）
1. **合格的叠加动画（Overlay Animation）**：在任意实拍/录屏/素材画面上叠加透明通道动画，色彩与背景画幅自洽、可读性过硬（WCAG ≥ 4.5:1）、零叠字/零闪烁/零裂图/零黑边，严格贴合 Persona 与视频类型视觉气质。
2. **纯动画独立完成一期视频（Full-Animation Video）**：零实拍视频素材条件下，独立完成全片视觉导演规划（Style Bible）、自主动态背景层、主体叙事动画层、幕间无缝转场与完整成片直出。
3. **合格的动效（Motion Graphics & Kinetic FX）**：具备专业 MG 表现力——真物理弹簧曲线、容器级错峰（stagger）、SVG 路径描边生长、数字滚动计数器、图表动态生长、遮罩擦除揭幕、逐字/逐词节奏排版与镜头微运镜。
4. **口播出镜配合人物画面完成动画演示（Talking-Head Companion）**：通过分层插件能力感知画面中的人物/人脸安全区与字幕/词级口播节奏，由 **Harness 与 Agent 自主决定**画面如何构图（侧栏伴随 / 画面平滑侧移分屏 / 轻量肩部浮窗 / 短时全屏动画切出）以及动画如何配合口播精准触发，零糊脸、零撞字幕。

---

## 2. 范围界定与硬性不变量守卫

### 2.1 本期范围（In-Scope）
- **M0 全面止血**：根除两轮诊断确认的全部 P0/P1 缺陷（Prompt/Schema/LLM 调用解析/上游标记与拆片/插件劫持/后处理/CSS 与浏览器渲染/FFmpeg 画质与漂移/Agentic 闭环/前端预览）。
- **M1 排版与动效引擎跃升 + 渲染主栈升级**：声明式 `SceneGraph` + 确定性 `LayoutSolver` + `MGDef v2` 高阶动效原语 + 常驻 Headless Chromium 实例池 + 修复扩容后的 PIL 快路径 + 前端 `mgRenderer.ts` 1:1 对齐。
- **M2 真视觉闭环 + 视频类型软编排 & Harness 自主编排**：自动背景帧采样、真实背景叠合抽帧与 `visual_judge` 审片修复闭环、视频类型新增软性 Subagent 推荐编排字段（前后端联动）、解耦硬性阶段依赖使 Harness LLM 全权自主编排、`QualityAgent` 动画守门与 Golden Benchmark。
- **M3 纯动画全片独立成片**：全片 `Style Bible` 导演规划、多图层动画轨、自主动态背景系统、`RenderService` 无底视频画布直出。
- **M4 分层 `subject_detector` 插件体系 + 口播 Agent 自主构图演示**：核心能力插件 `plugins/subject_detector` + 双 Provider 插件（`plugins/subject_provider_cv` OpenCV/MediaPipe 与 `plugins/subject_provider_vlm` VLM 多模态）+ 原子视频轨构图运镜能力 + 口播词/句级节拍同步。

### 2.2 本期明确不做（Out-of-Scope）
- 不引入 Remotion、Manim、After Effects 脚本等新的重型外部渲染运行时栈；坚定沿用并打磨 **HTML/CSS/SVG + 常驻 Headless Chromium + PIL 快路径**主栈。
- 不在引擎或 Agent 中写死“口播居中必须 4:6 分屏”等僵化构图规则；构图与分屏决策权归属 Agent 与 Harness。
- 不在 `subject_detector` 核心插件或引擎中硬编码绑定某单一视觉库或云端厂商 API；所有检测实现必须以 Provider 插件形式解耦。

### 2.3 架构不变量守卫（`AGENTS.md`）
- **#1 主 Agent + 阶段子 Agent 自主编排**：彻底消除硬性串行管线；视频类型的编排配置仅为给 Harness LLM 的**软性建议**。
- **#11 / #12 语义能力名 + 自声明权限档位**：Agent 只通过语义能力名（如 `frame_subject_detect`、`frame_context_sample`、`set_clip_framing`、`visual_judge`）调用工具，`capability_matrix.TIER_MAP` 必须保持为空。
- **#13 前端渲染边界收口**：前端新增的所有编排提示、检测 Provider 元数据、动画状态展示必须过 `asText()` / `textList()`。
- **#19 判断交给模型、能力交给插件**：画面主体检测、背景帧采样、视觉审片、AI 生图均走插件/语义能力，禁止在 Agent 中直连底层服务当后门；能力缺失是一等状态（如实日志并优雅退化）。
- **#22 预览只消费结构化 Spec**：前端预览只消费 `mg_def` / `motion_spec` JSON，禁止执行 `mg_html`，严禁放行外部 HTTP 图片进预览 Canvas。
- **#23 提示词唯一权威源**：所有动画提示词、Schema 规范与模板统一收口在 `clipwright/prompts/`，遵循 `prompts < VideoType < Persona < Skill < Plugin` 覆盖层级。
- **#24 Provider 表单 Schema 驱动**：前端不按厂商/Provider 名称写硬编码分支，全部通过后端下发的 `config_schema` / `provider_meta` 渲染配置与状态。

---

## 3. 核心领域模型与功能规格

### 3.1 声明式场景图（`SceneGraph`）与 `MGDef v2` 契约

#### 设计原则：让 LLM 做“设计决策”，让确定性编译器做“像素与物理”
LLM 极度不擅长在 JSON 中裸算 1920×1080 像素坐标、折行宽度与 CSS 缓动时间点。因此升级动画生成协议为两层：

1. **创作层 `AnimationSceneGraph`（LLM 输出，或由组件配方直接构造）**：
   - `mode`: `"overlay" | "full_animation" | "motion_fx" | "talking_head"`
   - `duration_sec`: 真实时长（彻底取消 `min(dur, 6.0)` 硬截断；支持长镜头多节拍演进）
   - `layer`: `"bg_anim" | "main_anim" | "accent_anim"`（支持多图层动画轨并发叠加）
   - `background`: `{"mode": "transparent" | "solid" | "gradient" | "procedural_grid" | "paper_grain", "value": ..., "reason": ...}`
   - `region`: `"center_hero" | "top_banner" | "lower_third" | "left_panel" | "right_panel" | "split_left" | "split_right" | "upper_left" | "upper_right" | "full_bleed" | {"x": float, "y": float, "w": float, "h": float}`（支持归一化安全区坐标）
   - `avoid_boxes`: `list[{x, y, w, h, label}]`（编译器强制避让的字幕带 + 人物/人脸禁区）
   - `beats`: `list[{id, trigger_sec, hold_sec, exit_sec, role}]`（支持口播词/句级精确时间触发点）
   - `nodes`: 递归容器与语义组件树：
     - 布局容器：`vstack`、`hstack`、`grid`、`group`（支持 `gap`、`padding`、`align`、`stagger_ms`）
     - 语义组件：`kinetic_headline`、`kpi_counter`、`bar_chart`、`progress_ring`、`comparison_cards`、`flow_steps`、`quote_callout`、`bullet_list`、`annotation_pointer`、`media_frame`
     - 动效配方：`enter` / `emphasis` / `exit`（声明曲线类型 `spring` / `ease_out_expo` / `overshoot` / `clip_wipe` / `path_draw` / `type_reveal`）
     - 镜头运镜（可选）：`camera: {zoom_from, zoom_to, pan_x, pan_y, easing}`

2. **编译执行层 `MGDef v2`（`LayoutSolver` + `MotionCompiler` 确定性编译产物，后端渲染与前端预览共享唯一契约）**：
   - **向下兼容 `MGDef v1`**：保留现有 8 种基础元素，扩展 5 种高阶原语：
     - `svg_path`：支持矢量路径与 `stroke_dashoffset` 描边绘制动画；
     - `counter`：支持数值区间 `[from_val, to_val]`、小数位、前缀/后缀与格式化（如 `%`、`万`、`×`）连续跳动渲染；
     - `clip_wipe`：原生 `clip-path: inset(...)` 方向擦除揭幕；
     - `backdrop_card`：局部半透明/毛玻璃/柔和投影卡片背板（按组件局部包裹，彻底取代全屏 `anim_scrim` 黑箱）；
     - `group`：父子层级变换容器（子元素继承组位移/缩放/旋转/透明度，实现整体入退场与 `camera` 运镜）。
   - **编译期强不变量（Validator + Compiler 双向强制）**：
     - 每个动画元素**必含 `time == 0.0` 与 `time == duration_sec` 关键帧**，时间严格单调递增；
     - 所有像素类样式/关键帧属性由渲染器统一规范化带 `px` 单位；彻底修复 `text_stroke` 渲染；
     - 物理弹簧（`spring(stiffness, damping, mass)`）按正确阻尼方程 $a = \frac{-k(x - 1) - c v}{m}$ 在编译层采样为平滑曲线；
     - 本地图片资产在渲染打包阶段统一转换为**同目录相对资产或 `data:image/*` 内联**，彻底杜绝 Chrome `file:///` 拦截与路径裂图；
     - 中英混排真实测宽 + 自动断行（`white-space: pre-wrap` + CJK 字体栈），零越界、零叠字。

---

### 3.2 四大核心场景与 Agent 自主构图（不写死规则）

| 场景模式 | 触发与输入 | 关键能力与产出 |
|---|---|---|
| **1. 叠加动画 (`overlay`)** | 实拍/录屏/混剪视频之上需要信息图解、关键词、数据标注 | 透明通道 Alpha 输出；基于上游自动采样的背景帧 9 宫格亮度与主色自动配高对比配色与局部 `backdrop_card`/`text_stroke`/`text_shadow`；自动避让底部真实字幕带。 |
| **2. 纯动画独立成片 (`full_animation`)** | 零实拍视频（仅有主题/脚本/配音，或用户指定纯动画科普/商业解说/动态排版） | ① 全片导演先定唯一 **Style Bible**（主/辅/强调色板、纸张/渐变/细线网格底纹、字体、动效性格、转场语法），全片视觉高度统一；<br>② 多图层画布：`bg_anim`（自主动态背景，`allow_opaque_background=True`）+ `main_anim`（分步叙事图解/动态插画，可按需联动 `image_generate`）+ `accent_anim`（幕间遮罩/推拉转场）；<br>③ `RenderService` 原生支持 `video_segments == []` 自动构建底层画布直出完整 MP4。 |
| **3. 高质量动效 (`motion_fx`)** | 文字强调动效、片头/章节卡、数据冲屏、镜头转场与氛围点缀 | 真物理弹簧/回弹、容器 `stagger` 错峰、逐字/逐词/逐行动态排版、`svg_path` 描边、`counter` 数字滚动、`clip_wipe` 擦除、`camera` 推拉微摇；彻底解除 6s 截断与单轨互斥；废止 `ensure_motion_floor` 机械抖动与 `text_motion_core` 模板覆写。 |
| **4. 口播伴随演示 (`talking_head`)** | 人物出镜口播视频，需要随讲解动态展示要点、流程图、对比卡或数据 | **决策权完全归 Agent 与 Harness（不写死任何构图分支）**：<br>① 通过语义能力 `frame_subject_detect` 获取人物/人脸安全区、稳定度与切镜点；通过 `CAPTION` 轨获取句/词级时间戳与字幕高度；<br>② 系统提供**原子级视频轨构图运镜能力**（`set_clip_framing`：可对口播 `video` clip 施加平滑 `scale`/`translate_x`/`translate_y`/`crop`/`border_radius` 关键帧并在结束时平滑复位，支持后端 FFmpeg 渲染与前端 Canvas 预览同步）；<br>③ **Harness 与 AnimationAgent/EditAgent 结合当下台词密度、视觉复杂度与人物位置自主裁决**：是放在留白侧栏直接伴随？是让口播画面优雅平滑侧移腾出 50–60% 演示面板？是在肩部上方弹轻量关键词？还是短时切出全屏动画解释原理再无缝切回人物？ |

---

### 3.3 分层人物/主体检测插件体系（核心能力插件 + 双 Provider 插件）

严格遵守“引擎中立协议 → 核心能力插件调度 → Provider 插件实现”的三层解耦架构（对标 `tts_feature` + `tts_qwen`/`tts_cosyvoice` 成熟范式）：

```mermaid
flowchart LR
    Agent["Harness / AnimationAgent / EditAgent"] -- "call_tool('frame_subject_detect')" --> Core["核心能力插件\nplugins/subject_detector\n(抽帧 / 去抖平滑 / 安全区反算 / 缓存 / Provider 路由)"]
    Core -- "SubjectDetectorRegistry.resolve()" --> Reg["Engine 中立协议层\nContributionKind.SUBJECT_DETECTOR_PROVIDER\nSubjectDetectorProvider ABC"]
    Reg --> P1["Provider 插件 1\nplugins/subject_provider_cv\n(OpenCV YuNet/Haar + MediaPipe)"]
    Reg --> P2["Provider 插件 2\nplugins/subject_provider_vlm\n(Clipwright VLM vision 角色)"]
    Reg --> P3["未来任意第三方 Provider\n(YOLO / SAM / 云端人像 API...)"]
```

#### 3.3.1 引擎中立协议（`clipwright/providers/subject_base.py` & `clipwright/plugins/contribution.py`）
- 新增扩展点枚举：`ContributionKind.SUBJECT_DETECTOR_PROVIDER = "subject_detector_provider"`。
- 统一数据契约（全部采用 `[0.0, 1.0]` 归一化坐标，分辨率无关）：
  - `NormalizedBox(x: float, y: float, w: float, h: float, confidence: float = 1.0, label: str = "")`
  - `FrameSubjectObservation(time_sec: float, persons: list[NormalizedBox], faces: list[NormalizedBox], salient_regions: list[NormalizedBox], notes: str = "")`
  - `SubjectDetectionResult`:
    - `provider_id: str`、`model: str`、`clip_id: str`、`width: int`、`height: int`
    - `segments: list[SubjectShotSegment]`（按镜头切点分段，每段含：`start_sec`, `end_sec`, `person_bbox`, `face_bbox`, `subject_anchor: "left"|"center"|"right"|"none"`, `stability_score: float`, `safe_zones: dict[str, NormalizedBox]`（如 `left_sidebar`、`right_sidebar`、`top_strip`、`upper_left`、`upper_right`）, `recommended_avoid_boxes: list[NormalizedBox]`）
- 抽象接口 `SubjectDetectorProvider(ABC)`：
  - 属性：`provider_id: str`、`display_name: str`、`priority: int`、`is_local: bool`、`config_schema: dict`
  - 方法：`is_available() -> bool`、`async detect_frames(frames: list[SampledFrame], hints: dict[str, Any]) -> list[FrameSubjectObservation]`

#### 3.3.2 核心能力插件：`plugins/subject_detector/`
- **职责边界**：仅提供语义能力工具 `frame_subject_detect`（`permission_tier="read"`, `dry_run_capable=True`, `supported_agents=("master", "animation", "edit", "quality")`），**不直接依赖 `cv2` / `mediapipe` 或任何 VLM SDK**。
- **核心编排逻辑**：
  1. 按视频片段时长自适应抽帧（默认 1–1.5s/帧，封顶每段 12 帧，并自动检测镜头切换帧）；
  2. 按用户偏好或 Provider 优先级解析可用 `SubjectDetectorProvider`（支持失败自动回落到下一可用 Provider；无任何可用 Provider 时返回 `status="ok", available=False, reason="no_subject_provider"`，不抛异常阻塞任务）；
  3. 对原始帧检测框做**时序中值平滑 + 外包络安全边距扩张（人脸外扩 6% 宽 / 8% 高防晃动遮脸）+ 切镜分段聚合**；
  4. 计算各方向可用留白区 `safe_zones` 并落工作区缓存（按视频路径 + mtime + 起止时间缓存，避免重复检测）。

#### 3.3.3 Provider 插件 1：`plugins/subject_provider_cv/`（OpenCV / MediaPipe 本地视觉）
- 贡献 `ContributionKind.SUBJECT_DETECTOR_PROVIDER`（`id="cv_local"`, `priority=100`, `is_local=True`）。
- 支持配置后端模式（通过 `config_schema` 暴露，前端自动渲染）：`auto`（优先 MediaPipe FaceDetection + Pose，其次 OpenCV YuNet/Haar 级联）、`mediapipe`、`opencv`。
- `is_available()` 仅探测本地环境是否已安装 `mediapipe` 或 `cv2`；缺失时优雅标记不可用并给出安装指引，绝不影响系统启动。
- 特点：离线、毫秒级、零 API 费用，非常适合高频批量口播片段扫描。

#### 3.3.4 Provider 插件 2：`plugins/subject_provider_vlm/`（多模态 VLM）
- 贡献 `ContributionKind.SUBJECT_DETECTOR_PROVIDER`（`id="vlm_vision"`, `priority=60`, `is_local=False`）。
- 复用 Clipwright 已配置的 `LLMService`（`role="vision"`，支持 Qwen-VL / GPT-4o / Claude Vision / Gemini Vision 等任意多模态模型），将关键帧拼成带坐标系网格标注的接触表（contact sheet）一次批量推理，降低调用次数与延迟。
- 除输出 `persons` / `faces` 归一化框外，还能识别**手势区、桌面展示物、白板/屏幕区**写入 `salient_regions` 与 `notes`，在无本地 CV 库或复杂口播场景下开箱即用。

---

### 3.4 视频类型软性编排建议与 Harness 自主编排升级

#### 3.4.1 核心原则：去硬性管线，回归 Harness 自主决策
- **现状痛点**：`stage_closure.py` 写死 `STAGE_DEPS = {"edit": ("structure", "material"), "animation": ("edit",), "audio": ("animation",)}` 与固定 `EXECUTION_ORDER`，`stage_merge.py` 仅在 `audio` 结束时写入 `final_timeline`，`agent_kernel.py` 把固定顺序写死在提示词里。
- **目标架构**：
  1. **分离「硬数据依赖」与「软编排顺序」**：
     - `stage_closure.py` 仅校验**真正的数据前提**（例如：派 `edit` 需要 `script_skeleton`；派 `animation` 需要 `timeline` 或 `script_skeleton`；派 `audio` 既可仅凭 `script_skeleton` 先行生成 `audio_timeline` + 词级 `captions`，也可在已有 `timeline` 上做后置配音/对齐；派 `quality` 需要 `timeline`）。
     - 彻底解除 `material` 对 `edit` 的硬锁（纯动画或用户已传口播成片时，Harness 可自主跳过 `material`）；彻底解除 `animation` 必须在 `audio` 之前的硬锁（口播/科普/纯动画可先 `audio` 锁定真实时长与词级字幕，再 `edit` + `animation`）。
     - `stage_merge.py` 升级为：任意产出/更新 `timeline` 的阶段（`edit` / `animation` / `audio`）完成后，按最新时间线刷新 `final_timeline`（并保留音轨/字幕/动画轨合并保护，避免后跑阶段误删前序轨）。
  2. **视频类型增加「软性子 Agent 编排建议（`StageOrchestrationHint`）」**：
     - 在 `CreativeBundle`（`clipwright/schema/creative_bundle.py`）与 `EffectiveCreativeBlueprint` 中新增一等可选字段 `stage_orchestration: StageOrchestrationHint`：
       - `recommended_order: list[str]`：推荐的子 Agent 阶段顺序（如 `["structure", "audio", "edit", "animation", "quality"]`），空列表表示不作顺序倾向；
       - `optional_stages: list[str]`：本类型下通常可由 Harness 按需跳过的阶段（如纯动画类型的 `["material"]`）；
       - `stage_notes: dict[str, str]`：按阶段给 Harness 的软性协作提示（如 `animation: "先调 frame_subject_detect 看清人物位置，再由你决定侧栏伴随还是平滑侧移分屏"`）；
       - `rationale: str`：自然语言编排依据说明。
     - **为 12 个官方视频类型补齐差异化软编排建议**（`clipwright/category/builtin_bundles.py` + 4 个插件类型）：
       - `explainer_animation`（纯动画科普）：推荐 `structure → audio → edit → animation → quality`，`optional_stages=["material"]`；
       - `talking_head`（真人出镜口播）：推荐 `structure → audio(STT/口播切分) → edit → animation → quality`，`optional_stages=["material"]`；
       - `knowledge_longform` / `digital_review` / `news_category` / `tutorial_category`：推荐 `structure → audio → material → edit → animation → quality`（先锁配音时长与词级字幕，再精准匹配 B-Roll 与动画节拍）；
       - `kichiku_fastcut` / `lyric_mv` / `cinematic_story` / `gaming_category`：保留音画节奏/实拍剪辑优先（`structure → material → edit → animation → audio → quality` 或先锁 BGM 拍点再剪辑）。
     - **注入 Harness 作为软参考（严禁写死执行）**：`agent_kernel.py` 在构造规划与执行上下文时，将 `EffectiveCreativeBlueprint.stage_orchestration` 以「视频类型推荐编排参考（软建议，非强制规则；请结合用户本轮需求、已有附件/音频/视频素材与执行反馈自主决定调用哪些子 Agent、何种顺序、是否跳过或回环重派）」注入主 Agent。
     - **前后端完整闭环**：`SixElementBundleEditor`、`TypeMakerPage`、`TypeDetailPage`、`TypeForge` 同步支持查看、可视化拖拽/排序与编辑视频类型的软性子 Agent 编排建议。

---

### 3.5 渲染主栈升级（HTML/CSS/SVG + 常驻 Chromium + 扩容 PIL 快路径）与画质守卫

1. **常驻 Headless Chromium 渲染池（`BrowserRenderPool`）**：
   - 替代每段动画独立冷启动一次 Chrome 子进程的低效模式；支持按真实画布 `width × height` 动态调整视口、支持多页面并发帧抓取、支持真透明 PNG/RGBA 管道输出与异常自动拉起恢复，降低单段动画渲染耗时 60%+，使纯动画全片（20–50 幕）导出具备实用速度。
2. **修复并扩容 `mg_fastpath`（PIL 零浏览器快路径）**：
   - 解除 `render.py:2748` 对 `_hyperframes_available_async()` 的强绑定；
   - 扩容白名单（支持 `id`/`name`/`text_align`/`text_stroke`/`scale_x,y`/CJK 字体栈/`style.background`），修复 `line` 锚点偏移、旋转+位移逆矩阵、负坐标 `alpha_composite` 裁切、预乘 alpha 黑边（转为直通 alpha 正确混合）；目标使简单文字/卡片/纯几何动画命中率从 **0% 提升至 ≥ 40%**。
3. **成片画质与音画同步红线**：
   - 修复 `render.py` 与 `hyperframes_renderer.py` 全部 6 处漏传 `video_rate_args(encoder, bitrate)`；
   - 全程显式标注 `bt709` 色彩空间，减少中间重编码代数（目标总重编代数 ≤ 2 代）；
   - 修复 `xfade` 漂移 off-by-one + 2 片段校正 + 空洞补黑漂移；修复 `pad` 透明色 `color=0x00000000`；修复 `int(fps)` 截断非整数帧率；
   - `RenderService` 支持无实拍视频轨时的纯动画画布直出。
4. **前端预览 1:1 对齐**：
   - 彻底修复 `mgRenderer.ts` / `MotionSpecOverlay.tsx` / `mgDomPlan.ts` / `mgLayout.ts` / `compositor.ts` / `mgFidelity.ts`，并同步支持 `MGDef v2` 新增原语与视频轨 `clip_framing` 预览，使编辑器预览与后端成片高度一致。

---

### 3.6 真视觉审片闭环与质量守门

1. **上游自动视觉上下文（`frame_context_sample`）**：对含叠加动画的视频片段自动抽帧计算 9 宫格亮度与主色，连同真实 `CAPTION` 轨字幕高度与时间戳注入动画生成阶段。
2. **真实背景叠合视觉闭环**：`preview_html` → `capture_preview_frames`（真实分辨率、叠合真实背景帧、按 `0% / 25% / 50% / 75% / 100%` 进度抽帧）→ `visual_judge`（确定性几何/对比度/重叠/静止检测 + 可选 VLM 多模态审片）→ 按 `failure_id` 定向 `revise_mg`（修复后消解 `FailureLedger` 并重渲染 `html`）。
3. **`QualityAgent` 守门收口**：接入 `visual_judge`、修复 `#ffffffff` 对比度漏检与 `text_style` 重派映射、拦截 0 动画覆盖率与 `mg_html` 缺失、封堵 Kernel 跳过 `animation` 阶段漏洞。

---

## 4. 验收标准与可量化 KPI

| 验收维度 | 当前基线（实测） | 目标指标（M0–M4 完成后） |
|---|---|---|
| **LLM 一次生成 Schema 合法率** | < 45%（缺 Schema 文档+毒药示例+截断） | **≥ 95%**（单次），经定向修复后 **≥ 99%** |
| **渲染硬伤率（隐身/叠字/蓝块/裂图/闪回/静止）** | 5/5 样本 100% 含致命硬伤 | **0%**（Golden 12 用例硬门禁清零） |
| **Persona 视觉与字体生效度** | 0%（被 `custom_style` 与默认字体栈架空） | **100%**（与 `EffectiveCreativeBlueprint` 一致） |
| **成片音画同步误差** | 随转场与配音累计漂移 0.5–16s | **≤ 0.1s**（零转场漂移，词/句级口播对齐误差 ≤ 0.3s） |
| **成片视频画质** | 5–9 代无码率 2 Mbps 糊片 + BT.601 偏色 | 显式目标码率/CQ、≤ 2 代重编、全程 BT.709、零黑边 |
| **纯动画独立成片能力** | 不可用（`video=0` 直接报错失败） | 端到端稳定导出 60–180s 全片连贯纯动画成片 |
| **口播人脸遮挡率 & 字幕碰撞率** | 极高（无检测、硬编码居中） | 人脸遮挡率 **0%**、字幕碰撞率 **0%**，支持 Agent 自主决定构图/分屏 |
| **Subject Detector 插件解耦度** | 0（能力不存在） | 1 核心插件 + 2 独立 Provider 插件（CV / VLM），可独立启停切换且引擎零依赖 |
| **视频类型软编排灵活度** | 0（固定写死串行序） | 12 官方类型全配置软编排建议 + Harness LLM 自主决策，支持前后端可视化编辑 |

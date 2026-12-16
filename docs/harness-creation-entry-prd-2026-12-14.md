# ClipWright Harness 化创作入口 PRD（含纯口播原片自动剪成片）

- **文档版本**：v1.0
- **编写日期**：2026-12-14
- **状态**：已完成（2026-12-14 收口；见文末「实施进展」）
- **目标分支**：前端 `feat/zam_full_harness_capability`；后端同步分支（当前后端仓库基线 `feat/zam_subtitle_production`，按双仓同步约定推进）
- **上位规划**：
  - 前端 [future-plan-frontend-2026-12-03.md](./future-plan-frontend-2026-12-03.md) §六 #13
  - 后端 `J:\Clipwright\docs\future-plan-backend-2026-12-03.md` §六 #13
- **配套 Coding Plan**：[harness-creation-entry-coding-plan-2026-12-14.md](./harness-creation-entry-coding-plan-2026-12-14.md)
- **已落地底座**：Harness 工作流 #3、Subagent 政策/血缘 #7、字幕插件化 #1、字幕批量编辑 #8、字幕与章节设置 #16（S1–S4 已收口）
- **协同规划项**：#11（视频类型六元组合）、#14（Persona 六元组合 + ChatForge）、#15（新版创作规划书）、#17（多结构 Agent 并行分幕）、#9（全域插槽）、#18（联网与浏览器截图）、#19（就近动态选模）、#20（状态栏实时遥测）

---

## 0. 一页结论（TL;DR）

1. **把「创作入口」重塑为一个真正的 Harness 入口**：用户在同一个主输入框里混合输入画面规划、口播稿、选材约束、禁区规则、制作指令，并上传图片 / 视频 / 音乐 / 口播音频 / **纯口播原片视频**；系统自动识别并以结构化摘要回显；素材库（多选）、TTS 配音（受控 Slot，插件贡献 UI）、视频类型收敛到主输入框正下方，取代分步表单。
2. **纯口播原片自动剪成片由 Harness 主导，而不是写死的链条**：
   - **判断交给模型**：主 Agent 在 agent 循环中结合识别结果（转写稿、词级时间戳、静音/停顿、镜头切点）、用户需求与当前规划，由 LLM 生成 **口播剪辑决策 `SpeechEditPlan`**（逐句/逐段保留或删除：静音、停顿、口误、重说、口水词、重复句、跑题，以及顺序/拆分/合并/可选叠加）；
   - **执行交给插件能力**：主 Agent 通过运行时语义能力解析调用能力（如 `speech_edit_apply` 等，由插件声明 `capability` / `supported_agents`，工具名不在 Agent 中写死），把决策落到 `Timeline`：按保留片段对原视频视频轨与原声音频轨同步源内裁切、删除段形成跳剪（jump cut）、剪切点对齐语句边界、字幕按保留语音时间重映射、音画同步；
   - **编排由主 Agent 自主决定**：**不写死阶段顺序、不写死子 Agent 名单、不写死调用序列**；主 Agent 根据用户需求、任务上下文/黑板与当前可用能力（运行时能力矩阵 `subagent_policy` + 插件 `supported_agents`）自主决定是否派生子 Agent、派发谁/多少、调用哪些能力、并发/串行/重试/收口。插件增删/能力变化时编排自适应。
3. **能力缺失是一等状态**：识别或剪辑能力缺失/插件禁用时如实返回 `503 capability_missing` 或在 Agent 侧跳过、改用其他可用能力并留日志，不崩盘、不伪造结果（不变量 #11/#12/#19）。
4. **端到端验收**：单段带口播语音的原视频（无外部文稿、不依赖 TTS）→ 自动识别回显 → Harness 生成并执行（或确认后执行）口播粗剪 → 原声口播成片时间线 → 预览/渲染成片；通过「替换/禁用某能力后 Agent 按能力矩阵真实降级/改用其他能力」与「派发对象/能力选择来自运行时决策（任务轨迹 + 子 run 血缘可核验）」的用例证明不是硬编码编排/流水线。

---

## 1. 背景、现状与目标

### 1.1 现状基线（2026-12-14 代码核验）

| 领域 | 当前实现（已核验） | 与本需求的差距 |
|---|---|---|
| 创作入口 | `src/pages/CreatePage.tsx` 为分步向导（01 `ScriptStep` → 02 `StyleStep` → 03 `DubStep` → 04 工作区/高级选项），启动时才创建项目与工作区；`HomePage` Quick-Start 仅把选题写入 `creationDraftStore` 并跳 `/create` | 无「主输入框 + 复合内容」；无多模态素材上传与自动识别回显；无主输入框下置配置收敛 |
| 上传 | `CreatePage.pickAudio` 仅接收音频（配音用），走 `assetApi.upload`（旧素材库 `/api/asset/upload`）；工作区上传 `workspaceApi.upload` → `POST /api/workspace/{project_id}/materials`（流式 `.part` 原子写、2 GiB 上限、同名 409、sha256 去重）已支持图/视/音并同步 `scan_and_index` | 入口层没有「口播原片视频 / 图片 / 音乐」材质识别回显；上传应统一走工作区 `materials/`（不变量 #22） |
| 工作区索引 | `services/workspace_index.py` 复用 `MediaIndexer.extract_metadata`、`content_vision.label_shot` 做元数据 + 视觉标签/描述（图像/视频抽帧）；`src/features/workspace/WorkspaceMaterialsPanel.tsx` 展示 `vision.summary/tags` | 无口播原片音轨抽取 + ASR 词级时间戳 + 静音/停顿检测；无「口播原片」这一创作角色与入口回显 |
| 转写/音频 | `services/stt.py` 支持 `word_timestamps=True`；`tool/transcribe.py::WhisperTranscribeTool` 返回 `segments/text/duration`，并经 `services/transcript_pack.py::pack_segments` 产出 `phrases/packed_text/silences`；`plugins/whisper_stt` 提供 `transcribe_and_align` 技能；`plugins/stt_providers` 提供 whisper / faster-whisper 后端；`services/audio_agent.py` 已有 `silencedetect` 用法 | 能力存在但未接入创作入口识别；`transcribe` 能力别名名为 `whisper_transcribe`，未要求对视频原片抽轨识别；无统一结构化识别产物 |
| 剪辑能力 | 内置 `video_trim` / `video_trim_batch`、`apply_edl`（`tool/edl_apply.py`：先 `video_trim_batch` 再按位置新增视频 clip，但**不裁原声音频、不重映射字幕、不保留源内时间映射**）；`intent_apply` 有 PatchPlan/PatchOp；时间线 `Clip` 已有 `source_offset_sec`/`start_sec`/`duration_sec` | 无「源内裁切 + 原声音频同步裁切 + 字幕时间重映射 + EDL 版本化/重放」的口播剪辑执行能力；`apply_edl` 命名与既有标准 EDL（`/api/edl/import|export`）易混淆 |
| 字幕 | `services/subtitle_production.py` 惰性生成/永久留存状态机、`api/project_subtitles.py` 10 条接口、前端 `SubtitleChapterSettingsPanel` / `SubtitleStudioPanel` / `batchOps` 已落地（#16/#8 完成） | 字幕可编辑但缺少「来自口播原片粗剪后的时间重映射」；需与口播剪辑产物对接 |
| Harness 引擎 | 主 Agent + 7 阶段子 Agent、`agent_kernel`/`agent_loop`、`tool/capabilities.py` 语义能力解析（`CAPABILITY_ALIASES` + 插件 `capability`/`capability_priority`，`TIER_MAP` 已清空必须保持空）、`services/subagent_policy.py` 8 角色能力矩阵（插件工具通过 `supported_agents` 动态声明）、`delegate_agent` / `delegate_scene_batch`、`task_blackboard`、SSE 任务事件与 `runs` 血缘、`golden_harness` | 已有 Harness 底座；缺「口播原片 → 识别 → 模型决策 → 能力执行 → 成片」的业务能力与入口接线；提示词/编排不得写死阶段序列 |
| 插件 | Contribution v2（`plugin.yaml` + `main.py` + `CapabilityPlugin`/`ContributionKind`），`subtitle_builtin` 为默认字幕插件范例，第三方可声明更高 `capability_priority` 热接管 | 需新增/扩展识别与口播剪辑语义能力插件，并遵守模型判断/插件执行/能力缺失一等状态 |

### 1.2 痛点

1. **口播创作者最常见的原片形态是「一段带说话声的视频」**，当前系统只能先写文稿再由 TTS 配音、或上传音频做配音，**不能直接吃下这段原片并自动粗剪**。
2. 分步表单把「题材/口播稿/风格/配音/工作区」拆成多屏，复合意图（画面规划 + 口播稿 + 选材约束 + 禁区 + 指令）无处安放。
3. 素材上传后只看到元数据/视觉标签，缺「这段视频说了什么、哪里有停顿/口误、哪里能剪」的结构化识别回显。
4. 若把口播剪辑写成「固定静音阈值 → 固定裁剪 → 固定拼接」的硬编码链路：无法适配不同口播风格、无法利用模型对语义（口误/重说/跑题）的判断、插件替换即失效，违背 Harness 化方向。
5. 没有「模型决策 EDL → 插件执行落 Timeline → 可审阅/可修改/可重放」的闭环与可验收口径。

### 1.3 产品目标（Goals）

| 编号 | 目标 | 度量 |
|---|---|---|
| G1 | 统一创作入口：主输入框复合输入 + 多模态上传 + 自动识别回显 + 下置配置 | 用户 1 屏完成输入；从上传到识别回显有可见进度；无需人工填元数据表 |
| G2 | 纯口播原片自动剪成片（Harness 主导） | 给定一段带口播的原视频（无外部文稿、不依赖 TTS），Agent 可自动识别并产出可预览/可渲染的成片时间线 |
| G3 | 非硬编码编排 | 代码/提示词无固定阶段顺序/固定子 Agent 名单/固定调用序列；能力替换/禁用后行为按运行时能力矩阵自适应 |
| G4 | 质量与正确性 | 删除段（静音/口误/重说）不残留；音画同步；字幕与保留语音时间一致；剪切点在语句边界内；可撤销/可再编辑 |
| G5 | 能力可插拔与可降级 | 识别/剪辑语义能力由插件提供，可热替换/接管；能力缺失有可读引导与优雅降级，不崩盘不伪造 |
| G6 | 可观测 | 主 Agent 决策、能力调用、子 run 血缘、EDL 版本与来源（模型/回退）可在任务轨迹中核验 |

### 1.4 非目标（Non-goals，本期不做）

- #11 视频类型六元组合编辑器、#14 Persona 六元组合与 ChatForge 重构、#15 新版《创作规划书》全量重构（本期只在现有规划书/审阅区以最小侵入接入口播识别与 EDL 摘要，完整规划书改版由 #15 承接）、#17 多结构 Agent 并行分幕、#9 全域插槽扩容、#18 浏览器截图插件、#19 就近动态选模、#20 状态栏遥测、#4 动画专项。
- 不做「全程脱离 Harness 的独立 REST 自动剪辑流水线」；不新增写死的口播剪辑固定链路。
- 不绕过账号/鉴权安全边界，不做任意网页抓取或远程素材下载扩展（由 #18 承接）。
- 不改造既有标准 EDL 文件导入导出（`/api/edl/import|export`）语义；口播剪辑决策在代码中命名为 `SpeechEditPlan` 以示区分。

### 1.5 关键术语

| 术语 | 含义 |
|---|---|
| Harness | DSH / ClipWright 的 Agent 运行时范式：主 Agent 在 agent 循环中规划、判断、调用工具/语义能力、派发子 Agent、验证与收口（非固定串行管线） |
| 主 Agent | 持有规划、工具调用、子 Agent 派发与收口的 Agent（`master`） |
| 语义能力（capability） | 稳定契约名（`tool/capabilities.py` 在调用时刻解析到具体工具；插件可声明 `capability` 接管）。能力名 ≠ 工具名 |
| 子 Agent（Subagent） | 由主 Agent 通过 `delegate_agent` 等按需派发的阶段 Agent（结构/素材/剪辑/动画/音频/质检等）；职责与可用能力按 `subagent_policy` + 插件 `supported_agents` 运行时解析 |
| 黑板（blackboard） | 任务级共享状态（`services/task_blackboard.py`）：场景、素材、时间线、中间产物等 |
| 口播原片 | 用户上传的一段**带口播语音的原视频**（视频自带音轨），无需另交文稿、无需 TTS 配音 |
| 口播音频 | 用户上传的纯音频口播素材（可转写、可用于配音/字幕等） |
| 识别（Recognition） | 对上传素材自动产出的结构化元数据（probe/vision/ASR 转写/词级时间戳/静音/镜头切点/音乐属性等） |
| `SpeechEditPlan`（EDL） | 口播剪辑决策（概念上称 EDL）：保留/删除片段、顺序/拆分/合并、原因与来源的结构化决策；由模型生成、经校验后可被能力重放/重算 |
| `speech_edit_apply` | 提议的新语义能力契约名（示例，非写死）：把 `SpeechEditPlan` 落到 `Timeline` 的插件能力 |

---

## 2. 用户、场景与用户故事

### 2.1 用户画像

- **口播创作者 / 知识区 UP 主**：以出镜口播为主，原片常含停顿、口误、重说、口水词；需要快速剪成干净成片并配字幕。
- **运营 / 内容团队**：批量处理口播素材，希望「丢进一段视频 + 一句话要求」得到可再编辑的成片。
- **进阶剪辑用户**：希望在自动结果上继续精修（保留/删除某句、调顺序、加减 B-roll、改字幕样式）。

### 2.2 核心场景

| 编号 | 场景 | 输入 | 期望输出 |
|---|---|---|---|
| S1（主） | 纯口播原片自动剪成片 | 一段带口播语音的 `.mp4/.mov/.mkv…` + 可选一句要求（如「把停顿和口误剪掉，配字幕」） | 自动识别回显 → 主 Agent 生成 `SpeechEditPlan` 并（确认后/自动）执行 → 原声口播成片时间线 → 预览/渲染成片 |
| S2 | 多模态混合输入 | 图片 + 视频 + 音乐 + 口播音频/口播原片 + 复合文字（画面规划、口播稿、选材约束、禁区、指令） | 各素材识别回显；主 Agent 综合规划；按用户需求制作 |
| S3 | 复合主输入框 | 单输入框混合输入画面规划/口播稿/选材约束/禁区规则/制作指令 | 后端自动解构归档（原文保留），不强迫拆填多个固定字段 |
| S4 | 下置配置 | 素材库（多选）、TTS 配音（受控 Slot，插件贡献 UI）、视频类型 | 紧凑排布于主输入框下方，选型即收起 |
| S5 | 口播精修 | 用户审阅 `SpeechEditPlan`：「把第 3 句重说删掉」「这段重排」「加一句 B-roll」 | 主 Agent 更新决策/调用能力重放；时间线可撤销、字幕重映射 |

### 2.3 用户故事（节选，验收时逐条勾选）

- **US-1**：作为口播创作者，我把一段口播视频拖进主输入框，页面自动显示它的时长/分辨率/口播转写摘要/静音段/镜头切点，我能直接点「开始创作」。
- **US-2**：作为口播创作者，我希望 Agent 自动删掉静音、停顿、口误、重说与口水词，保留原声，并让成片连贯、音画同步、字幕对上，无需我逐句手剪。
- **US-3**：作为创作者，我能看到 Agent 的剪辑决策（哪些片段保留/删除、原因），确认后才落时间线，或在自动模式下直接生成。
- **US-4**：作为创作者，我可以在时间线上撤销整批改动、或对某句说「第 3 句留下，第 5 句重说删掉」让 Agent 重做。
- **US-5**：作为创作者，我在同一输入框里混合写画面规划、口播稿、选材约束和禁区规则，不用在多个表单里重复填写。
- **US-6**：作为创作者，我能从主输入框正下方选择素材库、配音插件 UI、视频类型。
- **US-7**：作为运维/开发者，我能从任务轨迹/子 run 血缘看到主 Agent 为什么派发了某个子 Agent / 调用了某个能力；换掉/禁用一个插件能力后系统会按可用能力自适应，而不是崩掉。

---

## 3. 端到端体验与交互设计（前端 UX）

### 3.1 统一创作入口布局（`/create`）

```
┌──────────────────────────────────────────────────────────────────────┐
│ 创作台（Harness 入口）                                                  │
│                                                                      │
│  ┌────────────────────────────────────────────────────────────────┐  │
│  │  主输入框（复合内容）                                            │  │
│  │  “上传的开场视频剪掉停顿和口误，配中文字幕，风格简洁…”            │  │
│  │  [+ 上传/拖拽 图片 / 视频 / 音乐 / 口播音频 / 口播原片]          │  │
│  └────────────────────────────────────────────────────────────────┘  │
│                                                                      │
│  [识别回显区：素材卡片 / 标签 / 转写摘要 / 静音段 / 镜头切点]          │
│                                                                      │
│  下置配置栏：[素材库（多选）] [TTS 配音（Slot 插件 UI）] [视频类型 ▾]   │
│                                              [ 开始创作 → ]           │
└──────────────────────────────────────────────────────────────────────┘
```

- 默认 `/create` 进入新的 Harness 入口（替代分步向导作为主路径）；旧向导组件保留在 `src/features/creation/` 作为过渡回退（通过显式 legacy 入口/开关访问，验收通过后再评估移除，见 §10 迁移）。
- `HomePage` Quick-Start 只把文本写入输入草稿并跳 `/create`，不再假定 01/02/03 分步。
- 主输入框支持多行文本 + `@素材/素材名` 引用（可选，便于复合内容定位）；提交前不阻断复合内容（不做英文/中文正则拆分，交给后端模型/AI 解析）。

### 3.2 多模态上传与识别回显

| 步骤 | UI 行为 |
|---|---|
| 1. 添加/拖拽 | 接受图片 / 视频 / 音频 / 音乐等常见类型；失败类型给出可读原因；单个文件上限 2 GiB（复用工作区 `workspaceApi.upload` 的流式分段能力） |
| 2. 上传 | 显示进度/上传中状态；同名冲突按后端 409 提示（改名或显式覆盖）；上传通过工作区 `materials/<kind>/` 落盘（不变量 #22） |
| 3. 自动识别 | 后端自动触发识别（异步）；卡片出现「识别中」进度；完成后回显： |
| | **图片**：缩略图、分辨率/比例、VLM 描述标签、OCR 文本 |
| | **视频**：缩略图、时长/分辨率/音视频轨、关键帧摘要、镜头切点；若有语音 → 显示「可转写/口播识别」状态 |
| | **音乐**：时长、BPM/情绪、高潮区间（能力可用时） |
| | **口播音频**：转写摘要、词级时间戳（可用时）、静音段、实测总时长 |
| | **口播原片视频**：在视频识别基础上追加 转写稿摘要、`口播段数/静音段数/镜头切点数/预计可剪时长`；可展开完整转写稿（按时间列出句子与删/留候选标记仅作展示） |
| 4. 失败/重试 | 卡片显示错误原因与「重试识别」按钮；`503 capability_missing` 时显示缺失能力名与「前往插件管理启用」引导 |
| 5. 可移除 | 未开始前可从入口移除素材（已上传的工作区文件遵循删除/治理流程，不静默删文件） |

**识别回显字段（必须过 `asText`/`textList` 渲染边界，不变量 #13）**：
- `kind`、文件名、时长、分辨率、大小、sharpness 类基础元数据（来自 probe）
- `vision.summary` / `vision.tags` / `vision.ocr_text?`（可空，能力缺失时标注未识别）
- `audio.transcript`（摘要预览 ≤ N 字 + 展开全文）
- `audio.segments[]`（起止时间 + 文本 + words[] 可选）
- `audio.silences[]`（起止时间）
- `video.scene_cuts_sec[]`（切点）
- 每项识别结果的 `source`（由哪个能力/工具产生）与 `status`（pending/running/ready/failed/partial）
- `music` 属性（bpm/mood/climax）可选

### 3.3 主输入框下置配置栏

- **素材库（多选）**：展示工作区已上传素材 + 素材库/搜索源清单（多选 chips），可筛选/清空；选中值进入创建上下文。
- **TTS 配音**：宿主提供受控 Slot/协议接口，由配音插件贡献前端 UI（复用/提升现有 `create.dub` 插槽的声明式控件：`UISelect`/`UIFile` 等；宿主负责文件上传与回执；不写死厂商名；动态选项走宿主白名单数据源如 `voices`；`file` 控件值 = `File` 对象，上传执行归宿主）。插件无贡献时给出「未启用配音插件」提示，不崩溃。
- **视频类型**：下拉展示可用类型（来自 `typeMakerApi`/后端类型列表），选型后展示简短摘要（完整六元组合摘要由 #11 承接）。
- 配置栏只在入口展示，不打断主输入框；可折叠为一行小标签。

### 3.4 规划书与确认（最小侵入，配合 #15 后续升级）

- 确认创意简报后，在现有 `ReviewPanel` / 规划书审阅区新增「口播识别与粗剪摘要」分区：
  - 展示已选口播原片识别摘要；
  - 若 Harness/主 Agent 已产出 `SpeechEditPlan`：展示保留/删除片段统计、预计成片时长、决策来源（模型/回退）与「查看/审阅决策」入口；
  - 保留现有字幕/章节设置面板（`SubtitleChapterSettingsPanel`）与视觉方向设置，不重复实现。
- `ProductionPlan`（可选字段）可携带 `source_media[]` 摘要与 `speech_edit_plan` 引用/草稿，供审阅展示；完整分镜表重构由 #15 承接。

### 3.5 任务执行与进度（复用已有任务/SSE 体系）

- 确认实施后走现有任务创建/SSE（`taskStore` 按 taskId 原子切源、单共享流、`task_end` 生命周期等不变量 #15/#17 全部沿用）。
- 任务运行中在 Copilot 轨迹/子 Agent 视图可看到：主 Agent 调用识别/剪辑能力、子 Agent 派发（若主 Agent 自主决定）、`SpeechEditPlan` 版本更新事件。
- 「确认执行口播粗剪」：若主 Agent 在计划模式生成 `SpeechEditPlan` 等待确认，前端提供确认/修改入口；确认动作以用户消息发给主 Agent（由主 Agent 自主调用能力执行，不绕过 Harness 的前端直调写操作）。
- 能力缺失/失败时：在任务事件流与界面展示可读信息与启用引导；主 Agent 根据情况跳过/降级/改用其他能力，不伪造成功。

### 3.6 编辑器结果与精修

- 主 Agent 执行后生成 `Timeline`：
  - 视频轨片段来自原视频的源内裁切（保留段），删除段不进入时间线；音轨为原声同步裁切（或按 Agent 决策保留原声/叠加）；
  - 字幕轨道按保留语音时间重映射（字幕时间与保留语音对齐，必要时重排/重切）；
  - 可选叠加（B-roll、字幕、花字、章节等）经能力落到时间线；
- **一次应用整体写入 `historyStore`，支持一次 `Ctrl+Z` 撤销**；
- 编辑器内提供「口播决策面板」入口（可在 `SubtitleStudioPanel` 或右侧面板挂载）：
  - 展示 `SpeechEditPlan` 保留/删除列表（缩略图/转写文本/原因/源内时间）；
  - 可切换保留/删除、查看原片对应时间；
  - 修改后「让 Agent 重新应用」→ 向主 Agent 发消息；
- 预览与渲染：沿用不变量 #22（单一绝对时钟、解码池 ≤2 路、MG 仅消费结构化 `mg_def`、不执行 `mg_html`）；沿用既有渲染/导出链路。

### 3.7 状态机（入口与识别）

```
输入状态：idle ──(添加文件)──▶ uploading ──▶ uploaded ──▶ recognizing ──▶ recognized
                                                                          │
                            ┌─────────────(失败/503)◀─────────────────────┘
                            ▼
                        recognize_error ──(重试)──▶ recognizing

创作状态：ready ──(开始创作)──▶ planning(brief/plan) ──(确认)──▶ task_running ──▶ done
                                                         │                    └──▶ failed/capped/stopped（沿用任务终态）
                                                         └──(用户停止)──▶ stopped
```

### 3.8 失败/边界态与文案要求

| 场景 | 表现 |
|---|---|
| 不支持的文件类型/空文件/超过上限 | 可读错误（不产生半截素材）；类型以工作区规则为准 |
| 同名冲突 409 | 提示改名或显式覆盖；不静默覆盖 |
| 识别能力缺失/插件禁用 | 卡片显示「未识别（能力缺失：xxx）」+ 启用引导；主 Agent 侧可如实跳过/降级 |
| ASR 结果为空（视频无语音） | 显示「未检测到口播语音」，不强行进入口播粗剪；主 Agent 按用户需求改走其他路径 |
| 长视频识别慢/超长 | 异步任务 + 进度；支持取消（复用任务/请求取消与幂等） |
| 删除后成片过短/空时间线 | 校验并回退/提示；不让空 timeline 覆盖现有时间线 |
| 修改 EDL 版本冲突 | 基于 `version` 乐观锁提示刷新，不覆盖较新决策 |
| 离线/后端不可用 | 沿用现有 demo 回退策略；不发起无效写操作 |

### 3.9 i18n 与渲染边界

- 所有新增 UI 文案同步补齐 `src/locales/zh.json` 与 `src/locales/en.json`，通过 `npm run check:i18n`。
- 所有后端/模型/插件返回的展示字段一律经 `asText`/`textList`（`src/lib/render.ts`），不直接 `{field}`；不拼接 `dangerouslySetInnerHTML`。

---

## 4. 功能需求清单（FR）

> 优先级：P0 本期必须；P1 本期应做（可分期）；所有需求均需有对应测试/验收。

| 编号 | 需求 | 优先级 | 验收要点 |
|---|---|---|---|
| FR-01 | 统一创作入口主输入框：支持混合输入画面规划、口播稿、选材约束、禁区规则、制作指令；原文完整保留并随会话/任务上下文传递 | P0 | 复合文本不被截断；后端（模型驱动）解构出结构化字段并归档；UI/任务轨迹可见原文与解构结果 |
| FR-02 | 多模态上传：图片 / 视频 / 音乐 / 口播音频 / 纯口播原片视频；统一落工作区 `materials/<kind>/`（流式、2 GiB、sha256 去重、同名 409、`.part` 原子写）；返回 asset/sha 引用 | P0 | 上传成功/失败态可读；无半截文件；旧 `assetApi` 不作为新入口主路（不变量 #22） |
| FR-03 | 自动识别回显：上传后自动识别并以结构化标签/摘要回显（图片/视频/音乐/口播音频/口播原片），无需人工填表；识别结果持久化并可刷新/重试 | P0 | 各素材类型回显字段齐全；`asText` 渲染边界；识别状态（pending/running/ready/failed/partial）可见 |
| FR-04 | 纯口播原片识别：视频音轨抽取 → ASR 转写 + 词级时间戳；静音/停顿检测；镜头/场景切点检测；识别结果（转写稿、口播结构、素材信息）结构化回显 | P0 | 一段带口播视频在无外部文稿下产出转写/词级时间戳/静音段/镜头切点；能力可替换/接管；不假设固定工具名 |
| FR-05 | 识别异步与事件：识别可异步执行/进度可见/可重试；能力缺失/失败不阻塞上传，状态与错误结构化 | P0 | SSE 或轮询可见进度；刷新页面后状态恢复；失败原因可读 |
| FR-06 | 主输入框下置配置：素材库多选、TTS 配音（受控 Slot/协议，插件贡献 UI，宿主不写死厂商）、视频类型；取代冗长多步表单 | P0 | 配置栏渲染在输入框下方；插件 UI 通过 Slot 受控渲染并可降级；值正确进入创建上下文 |
| FR-07 | 主 Agent 模型主导 `SpeechEditPlan` 生成：结合识别结果、用户指令与规划，逐句/逐段保留或删除（静音、停顿、口误、重说、口水词、重复句、跑题等），决定顺序/拆分/合并/可选叠加；禁止写死固定阈值规则作为主路径；离线启发式只可作为插件内明确的降级回退并标注来源 | P0 | 决策含原因/来源/版本；删除静音/口误/重说可验证；无写死「静音 > x 秒必删」主路径 |
| FR-08 | Harness 自主编排：主 Agent 根据用户需求、任务上下文/黑板与当前可用能力，自主决定是否派发子 Agent、派发哪些/多少个、调用哪些工具与语义能力、并发/串行/重试/收口顺序；子 Agent 职责与能力按运行时能力矩阵动态解析；不写死阶段顺序、固定子 Agent 名单、固定调用序列；能力变化时自适应 | P0 | 任务轨迹/子 run 血缘证明派发来自运行时决策；替换/禁用能力后 Agent 真实降级/改用其他能力；静态守卫：提示词/代码无写死阶段序列 |
| FR-09 | 能力执行落 `Timeline`：按保留片段对原视频视频轨与原声音频轨同步源内裁切、删除段形成跳剪（剪切点对齐语句边界）、字幕按保留语音时间重映射对齐、音画同步；支持修改决策后重放/重算 | P0 | 时间线片段带源内映射；音画时长一致（容差内）；字幕时间落在保留语音区间；重放不产生重复片段 |
| FR-10 | 决策审阅、确认、修改与撤销：`SpeechEditPlan` 可查看（保留/删除/原因/源内时间/预计时长）、可编辑（保留↔删除）；确认后由主 Agent 执行；编辑器整批写入 `historyStore` 可单步撤销；修改后重放/重算 | P0 | 界面可审阅；用户消息触发主 Agent 应用；Ctrl+Z 撤销整批；版本冲突乐观锁 |
| FR-11 | 能力缺失与降级：识别或剪辑能力缺失/插件禁用时接口返回 `503 capability_missing`（含 `capability`/可读信息），Agent 侧可跳过/改用其他可用能力并留日志；不崩盘不伪造 | P0 | 禁用插件后 UI 有引导、Agent 有降级/替代路径；无未捕获异常 |
| FR-12 | 插件能力契约：语义能力由插件提供，`capability` / `capability_priority` / `permission_tier` / `supported_agents` / `dry_run_capable` 声明；`TIER_MAP` 保持空；不写死工具名与厂商 | P0 | 第三方插件可热接管/替换；`ToolRegistry.list_for_agent` 与 `effective_optional_capabilities` 动态聚合生效 |
| FR-13 | 预览/渲染/导出接入：生成的时间线复用既有预览（#22 不变量）、渲染与导出链路；字幕样式/章节配置（#16）沿用 | P0 | 成片可预览/渲染；导出文件音画/字幕一致 |
| FR-14 | 安全与权限：上传类型/大小/路径安全；工作区路径解析按任务根；插件权限档位/沙箱/凭据隔离；不执行 `mg_html`；不绕过认证/验证码；不引入任意源码注入 | P0 | 路径穿越/非法类型/超限被拒；权限档位生效；安全审查通过 |
| FR-15 | 可观测：任务轨迹/子 run 血缘/能力调用记录可见；`SpeechEditPlan` 版本/来源/应用记录可查；成本/轮次纳入现有预算机制 | P1 | `/api/task/{task_id}/runs` 可追溯；黑板上产物可查；事件流含识别/决策/应用事件 |
| FR-16 | 兼容与迁移：旧工程/旧 timeline 字段向后兼容（新增字段均可选有默认）；旧 CreatePage 过渡回退可用；旧预览/字幕/字幕设置不回归 | P0 | 旧工程加载无报错；旧测试全绿；回退入口可用 |
| FR-17 | i18n 与可访问性：新增文案中英 100% 对齐；键盘可达；错误提示可读 | P0 | `npm run check:i18n` 通过；a11y 检查 |
| FR-18 | 取消/幂等/续跑：停止任务走既有 `POST /api/requirements/{session_id}/stop` 真中止并留痕；proceed 幂等；任务续跑/恢复继承黑板与 `SpeechEditPlan` 进度 | P1 | 停止后阶段/子协程终止；双击不重复扣费；续跑不丢已识别/已确认信息 |
| FR-19 | 性能：上传流式不整块读内存；大文件/长识别异步；前端高频流零额外重绘（60 tok/s 红线）；200 条字幕批量操作 < 100ms（既有 #8 基线不回退） | P1 | 性能测试/内存检查；`useEditorAiBadge.perf.test.tsx` 通过 |
| FR-20 | 文档与计划同步：PRD/Coding Plan 双仓同步；执行期间更新 `future-plan` 状态与执行记录 | P1 | 文档提交记录 |

---

## 5. 数据契约

> 所有新增 Schema 字段均为可选 + 默认值，保证老工程/老会话 100% 兼容。Pydantic v2 模型放 `clipwright/schema/`，TypeScript 类型放 `src/types/`。

### 5.1 素材识别 `AssetRecognition`（新建 `clipwright/schema/harness_entry.py`）

```jsonc
{
  "asset_id": "sha256 或工作区相对路径标识",
  "project_id": "...",
  "rel_path": "materials/video/xxx.mp4",
  "media_kind": "image | video | audio",       // 素材物理类型
  "role": "talking_head_source | material | dubbing | music | unknown",
  "status": "pending | running | ready | failed | partial",
  "error": "",
  "probe": {
    "duration_sec": 185.4, "width": 1920, "height": 1080, "fps": 30.0,
    "has_video": true, "has_audio": true, "audio_codec": "aac", "video_codec": "h264",
    "sample_rate": 48000, "channels": 2
  },
  "vision": {                                  // 图片 / 视频抽帧
    "status": "ready | skipped | failed",
    "summary": "画面描述文本", "tags": ["...", "..."], "ocr_text": "",
    "provider": "clip | llm | transformers | none"
  },
  "audio": {                                   // 图片/无音轨视频可省略
    "has_speech": true,
    "language": "zh",
    "transcript": "完整转写文本",
    "segments": [
      { "start_sec": 0.0, "end_sec": 3.2, "text": "……", "words": [ { "word": "…", "start_sec": 0.0, "end_sec": 0.2 } ] }
    ],
    "silences": [ { "start_sec": 3.2, "end_sec": 4.05 } ],
    "duration_sec": 185.4
  },
  "video": { "scene_cuts_sec": [4.1, 12.8], "keyframe_paths": [] },
  "music": { "bpm": 120.0, "mood": "", "climax_spans": [] },
  "sources": {                                 // 每块结果来源（能力名/工具名，供可观测）
    "probe": "media_probe",
    "audio": "transcribe",
    "vision": "vision_score",
    "video": "scene_detect",
    "music": "bpm_detect"
  },
  "recognition_version": 1,
  "created_at": "…", "updated_at": "…"
}
```

### 5.2 口播剪辑决策 `SpeechEditPlan`（概念 EDL；避免与标准 EDL 文本混淆）

代码命名：`SpeechEditPlan` / `SpeechEditItem`（`schema/harness_entry.py`）。持久化：工作区/任务产物 `reports/speech-edit-plan-<v>.json` 与黑板键 `speech_edit_plan`（最新版本）。

```jsonc
{
  "plan_id": "sep_…",
  "version": 1,
  "source_asset_id": "sha256/rel_path",
  "source_path": "materials/video/xxx.mp4",
  "source_duration_sec": 185.4,
  "fps": 30.0,
  "items": [
    {
      "id": "e1",
      "action": "keep | cut",
      "src_start_sec": 0.0,
      "src_end_sec": 3.2,
      "order": 0,                     // 仅 keep 需要排序语义
      "reason_code": "keep | silence | pause | slip | retake | filler | repeat | off_topic | other",
      "reason": "模型给出的可读原因",
      "text": "对应转写片段（可选）",
      "source": "model | heuristic_fallback"
    }
  ],
  "overlays": [                       // 可选叠加（B-roll/字幕/花字/章节等），由平台能力校验
    { "type": "b_roll", "after_item_id": "e3", "asset_id": "…", "duration_sec": 2.0 }
  ],
  "estimated_duration_sec": 132.4,    // = sum(keep) + 可选叠加时长
  "status": "draft | confirmed | applied | superseded",
  "decided_by": { "agent": "master", "run_id": "…", "prompt_version": "…", "model": "…" },
  "provenance": { "planner": "model", "fallback_used": false, "notes": "" },
  "created_at": "…", "updated_at": "…"
}
```

**校验规则（服务端强校验，前后端/插件共用同一契约，工具参数与 REST 双道校验）**：
1. `source_asset_id` / `source_path` 必须存在于任务可访问的工作区；源时间范围 `0 ≤ src_start_sec < src_end_sec ≤ source_duration_sec`；
2. `keep` 项：`src_start_sec` 单调、不重叠（允许删除段造成间隙）；`cut` 项不得与 `keep` 重叠；
3. `keep` + `overlays` 至少产生 1 个非空片段；预计成片时长 > 0（否则报错并回退，不覆盖现有时间线）；
4. 每条 item 必须有 `action`/`reason_code`；`source` 标明模型或启发式回退（回退必须标注）；
5. 允许同一源视频多次出现（重剪/重排）；`version` 每次修改递增；应用/重放需携带 `plan_id + version`，过期版本报冲突（409 语义）。

### 5.3 `Timeline` / `Clip` 扩展（向后兼容，均可选）

- `Timeline` 新增可选字段：
  - `speech_edit_ref: Optional[dict] = None`（`{plan_id, version, source_asset_id, applied_at}`）
  - （或等价存放于 `Timeline.metadata["speech_edit_ref"]`；建议显式字段，便于查询）
- `Clip` 新增（或规范于既有 `metadata`；推荐在 `Clip` 上显式可选字段，便于渲染层读取）：
  - `source_asset_id: Optional[str]`：源素材标识（原视频/原声路径或 sha）
  - `source_start_sec: Optional[float]`：源内起点（视频/音频/字幕共享映射原点）
  - `source_end_sec: Optional[float]`
  - `speech_edit_item_id: Optional[str]`：来自哪个 EDL item
  - `original_audio: Optional[bool]`：是否原声（用于区分 TTS/外部配音）
- 音频轨片段：与原视频片段相同的 source 区间，保证音画同步（或在 EDL 中明确仅保留/仅替换的决策，由能力校验）。
- 字幕：由转写句子按保留片段映射：`meta.words` 的源内时间 → 目标时间（目标时间 = 保留段累计偏移 + (source_time - item.src_start_sec)）；跨保留段边界时按语句边界切断/重切；字幕的重映射以 `services/subtitle_production.py` 的时间窗工具为准，不另起一套时间基准。

### 5.4 `ProductionPlan` / 需求会话扩展

- `ProductionPlan` 可选新增：`source_media: list[dict]`（asset 引用 + 识别摘要 + `role`）、`speech_edit_plan: Optional[dict]`（草稿/引用；完整产物落文件/黑板）。`InitRequest`/`ProceedRequest`/`ChatRequest` 可带 `source_assets: list[{asset_id|path, role?}]`、`intake_text`。
- 入口复合文本保存：原始文本 `intake.raw` 必须完整保留；模型解构结果存 `intake.parsed`（字段：`topic?`, `script?`, `visual_plan?`, `material_constraints?`, `avoid_rules?`, `instructions?` 等，扩展自由 JSON）；解构失败不丢原文。
- `user_inputs` 兼容既有字段（`topic`/`script`/`audio_path` 等）供旧管线/旧链继续工作。

### 5.5 黑板与产物

- 黑板键（`services/task_blackboard.py`）：`recognition_refs`（asset_id → recognition artifact path/summary）、`speech_edit_plan`（最新版 + 版本史）、`speech_edit_applied`（应用记录：plan version、时间线哈希/产物路径）。
- 产物路径约定（工作区 `reports/` 下）：`reports/recognition/<asset_id>.json`、`reports/speech-edit-plan-<v>.json`。

---

## 6. 能力与插件契约

### 6.1 能力总览（候选语义能力名，最终以 `tool/capabilities.py` 注册为准；Agent 不写死工具名）

| 语义能力（建议名） | 职责 | 现有/新增 | 备注 |
|---|---|---|---|
| `media_probe` | 探测音视频元数据 | 现有（`tool/video.py::MediaProbeTool`） | 已可用 |
| `scene_detect` | 镜头切点检测 | 现有别名（`scene_detect`） | 确认对上传视频可调用 |
| `vision_score` / `vision_score_batch` | 图片/视频帧视觉标签/描述 | 现有别名（`read_image` / `read_image_batch`）与 `content_vision` | 工作区索引已用；回显可复用 |
| `transcribe` | ASR 转写（含词级时间戳） | 现有别名 `transcribe` → `whisper_transcribe`（`tool/transcribe.py`；`stt_providers` 插件提供引擎） | 需确保输出 `words`/`segments`/`language` |
| `audio_extract` | 视频抽音轨为音频文件 | 现有别名（`audio_extract`） | 用于口播原片抽音轨 |
| `speech_activity` | 静音/停顿检测（或复用 `transcript_pack.silence_windows` 产出） | 建议新增/扩展 | 仅提供事实，不直接决定保留/删除（判断交模型） |
| `music_analysis`（或 `bpm_detect` + 扩展） | 音乐时长/BPM/情绪/高潮 | 部分现有（`bpm_detect`） | 可分期 |
| `subtitle_segment` / `subtitle_align` | 字幕断句/词级对齐 | 现有（`plugins/subtitle_builtin`、`subtitle_align`） | 与 #16/#1 已落地能力衔接 |
| `speech_edit_apply` | 把 `SpeechEditPlan` 落到 `Timeline`（源内裁切、原声同步、字幕重映射、可选叠加） | **新增**（建议由新默认插件 `plugins/speech_edit_builtin/` 提供，工具可声明 `dry_run_capable=True`） | 第三方可声明更高 `capability_priority` 接管；`supported_agents` 声明（`("master", ...)` 按实际设计，不写死在 agent） |
| `subtitle_style` / `subtitle_burn` | 字幕样式/烧录 | 现有 | 预览/渲染复用 |

> **禁止事项**：不得在 Agent 代码/提示词里写死能力名序列或工具名；能力选择通过 `BaseAgent.resolve_tool(capability)` / `call_tool` 在调用时刻解析；`capability_matrix.TIER_MAP` 必须保持 `{}`（不变量 #12）。

### 6.2 插件契约（Contribution v2）

- 每个能力插件：`plugins/<id>/plugin.yaml`（`kind: capability`、`api_version: "2"`、`contributions: [{kind: tool, id: ...}]`）+ `main.py`（`CapabilityPlugin` + `BaseTool` 子类）；
- Tool 类声明：`name`、`capability`、`capability_priority`、`permission_tier`（`read | write_local | costly | dangerous`）、`supported_agents`、`dry_run_capable`、`dependencies`；
- 插件可接管/被接管：按 `capability_priority` 与可用性/配置过滤（`tool/capabilities.py` 的 `resolve`/`explain`）；`effective_optional_capabilities(role)` 动态聚合角色可用的插件能力；
- 工具调用返回 `ToolExecResult`（`ToolStatus.NOT_FOUND`/`ERROR`/`SUCCESS`），能力缺失不抛未捕获异常；
- 能力缺失契约（API 层）：`HTTP 503` + `{code: "capability_missing", capability, message, hint}`，前端 `extractApiErrorMessage` 渲染引导与 `/plugins` 跳转；
- 不新增 `TIER_MAP` 硬编码映射；不修改 `AGENTS.md` 不变量。

### 6.3 识别与口播剪辑执行契约（建议接口签名）

- **`speech_edit_apply`（Tool）**：
  - 输入：`task_id`、`plan: SpeechEditPlan`（或 `plan_id + version` 引用）、可选 `dry_run: bool`、可选 `idempotency_key`；
  - 行为：校验 plan（§5.2）→ 收集保留项 → 生成视频/音频/字幕 clips（源内裁切、或调用既有 `video_trim_batch`/`audio_extract` 等能力）→ 原子写入 `Timeline`（走 `intent_apply`/事务，保持 `historyStore` 单步撤销）→ 重映射字幕时间 → 写黑板/产物记录 → 返回 `{plan_id, version, clip_ids, caption_count, duration_sec, warnings}`；
  - `dry_run=True`：只做校验与预览报告，不改时间线；
  - 幂等：同 `idempotency_key` 不重复写入；
  - 失败不回滚已有一致的时间线快照（事务原子）；
  - 能力缺失：`ToolStatus.NOT_FOUND`（Agent 侧可改用其他能力/降级）。
- 若第三方实现需要替换该能力：声明 `capability = "speech_edit_apply"` 且 `capability_priority` 更高即可（不改 Agent 源码）。

---

## 7. API 契约（新增 / 扩展）

> 既有 API 签名与返回兼容保持；以下标注「扩展」的均为**可选字段追加**。错误统一走既有 FastAPI `detail` 结构 + 能力缺失 `503 capability_missing`。

### 7.1 工作区/入口上传与识别

| 方法 & 路径 | 状态 | 说明 |
|---|---|---|
| `POST /api/workspace/{project_id}/materials` | **扩展** | 复用现有流式上传（2 GiB/.part/409/去重）；响应追加 `sha256`、`asset_id`、`recognition: {status, job_id?}`；成功落盘后自动触发异步识别（不阻塞上传响应） |
| `GET /api/workspace/{project_id}/materials` | **扩展** | 列表项追加识别摘要（`recognition_summary`: kind/duration/vision/transcript_preview/status）供入口卡片与素材库使用 |
| `GET /api/workspace/{project_id}/materials/{asset_id}/recognition` | **新增** | 返回 `AssetRecognition`（`asset_id` 可用 sha256 或 `rel_path`，统一解析规则） |
| `POST /api/workspace/{project_id}/materials/{asset_id}/recognize` | **新增** | 触发/重试识别，body `{force?: bool, features?: ["probe","vision","transcribe","silence","scene","music"]}`；返回 `{status, job_id?}`；并发幂等 |
| `GET /api/workspace/{project_id}/events/stream` | **扩展** | SSE 追加识别事件：`recognition_started` / `recognition_updated`（partial）/ `recognition_ready` / `recognition_failed`（带 asset_id、kind、进度） |
| （入口项目/工作区准备） | **复用** | 进入 `/create` 时创建草稿项目（`POST /api/project`）+ 工作区（`POST /api/workspace`）或复用已有草稿；上传一律走 `materials/`，不新建旧 `assets/files` 写入 |

### 7.2 创作会话与规划（入口复合内容 / 口播原片引用）

| 方法 & 路径 | 状态 | 说明 |
|---|---|---|
| `POST /api/requirements/init` | **扩展** | 接受 `intake_text`（复合文本原文）、`source_assets: [{asset_id|path, role?}]`；原文保留于会话；模型解构结果存 `intake.parsed` |
| `POST /api/requirements/chat/stream/{session_id}` | **扩展** | 后续补充指令仍可携带 `source_assets`/引用；模型解构/规划在既有需求 Agent 流中完成 |
| `GET /api/requirements/session/{session_id}` | **扩展** | 返回 `user_inputs.intake`（原文 + 解析）+ `source_media` 识别摘要（供刷新恢复） |
| `GET /api/requirements/plan/{session_id}` | **扩展** | 规划可选包含 `source_media` 摘要与 `speech_edit_plan` 引用/草稿（供审阅展示） |
| `POST /api/requirements/{session_id}/plan/dispatch` / `/proceed` | **扩展** | `ProceedRequest`/派发请求可带 `source_assets`；proceed 幂等键沿用；任务黑板继承识别与决策引用（续跑 `seed_blackboard`） |

### 7.3 任务期 `SpeechEditPlan` 审阅（新增）

| 方法 & 路径 | 状态 | 说明 |
|---|---|---|
| `GET /api/task/{task_id}/speech-edit-plan` | **新增** | 返回任务最近一次 `SpeechEditPlan`（`plan_id/version/status/items/...`，从黑板/产物读取）；无则 404 |
| `PATCH /api/task/{task_id}/speech-edit-plan` | **新增** | 用户在前端修改保留/删除（body 含 `version` 乐观锁、`items` 局部补丁）；服务端校验（§5.2）并持久化为新 `version`（`draft`），同步更新黑板；不直接改时间线 |
| `GET /api/task/{task_id}/events/stream` | **扩展** | 任务 SSE 追加事件类型：`speech_edit_plan_updated`、`speech_edit_plan_applied`（含 `plan_id/version/summary`）；沿用 `task_end` 生命周期不变量 #15/#17 |
| `POST /api/task/{task_id}/runs/{run_id}/message` | **复用** | 用户「确认执行 / 重新应用」等通过既有消息通道发给主 Agent（不新增绕过 Harness 的前端直调写接口） |
| `POST /api/project/{project_id}/subtitles/*` | **复用** | 字幕重映射/样式/导出沿用 #16/#8 已落地接口 |

### 7.4 能力探测（复用/扩展）

- 现有 `/api/plugin/capabilities`（或 `api/plugin.py` 暴露的 `semantic_capabilities`）用于前端/诊断展示可用能力与插件来源；主 Agent 侧经 `BaseAgent.capability_report()`/`ToolRegistry` 实时解析。缺能力时前端按 `capability_missing` 引导。

---

## 8. Harness 自主编排设计（核心）

### 8.1 分层职责

| 层 | 负责 | 不负责 |
|---|---|---|
| Harness 运行时（`agent_kernel`/`agent_loop`） | agent 循环、工具面按权限裁剪、预算/轮次闸、黑板读写、子 Agent 生命周期/级联取消、SSE 事件、收口与终态 | 不写死业务步骤顺序 |
| 主 Agent（模型驱动） | 理解复合需求 + 识别结果 → 判断下一步（问澄清问题 / 调用能力 / 派发子 Agent / 更新计划 / 生成 `SpeechEditPlan` / 请求确认 / 应用 / 收口）；根据运行时能力报告选择能力与子 Agent | 不硬编码工具/能力名、不按固定脚本派阶段 |
| 语义能力解析（`tool/capabilities.py`） | 调用时刻把能力名解析到可用工具（`capability_priority`、可用/配置过滤）；`explain` 给出缺失原因 | 不负责业务决策 |
| 插件 | 提供识别/转写/音频活动/剪辑执行/字幕样式等实现；声明 `capability`/`capability_priority`/`supported_agents`/`permission_tier` | 不写 Agent 流程；不做全案决策 |
| 子 Agent 政策（`subagent_policy.py`） | 角色能力矩阵 + 插件 `supported_agents` 动态聚合；权限档位/硬禁工具/预算切分；父取消级联 | 不预先假定某个业务必走某角色 |

### 8.2 主 Agent 自主编排的约束（必须写入主 Agent 提示词与验收）

1. **自主发现**：主 Agent 从运行时能力报告/工具清单中了解当前可用能力；不得假定某能力一定存在；不得假定某一步骤必然先行。
2. **自主决策**：是否派发子 Agent、派发哪些/多少个、调用哪些能力、并发/串行、重试/收口均由主 Agent 依据**用户需求、任务上下文/黑板与当前可用能力**决定；提示词描述目标与约束，不给出固定阶段序列。
3. **动态能力变化**：插件安装/卸载/禁用/配置变化在下一次调用立即生效；能力缺失时主 Agent 如实说明并尝试其他可用能力或降级/跳过，不伪造结果。
4. **可观测**：每次决策/能力调用/子 Agent 派发进入任务轨迹（`/api/task/{task_id}/runs` 血缘、事件流），可事后核验「为什么这样做」。
5. **安全/预算**：沿用不变量 #12（`TIER_MAP == {}`）、权限档位收口、软着陆/收口、预算 escrow（#21）等；
6. **禁止写法（反模式清单）**：
   - 禁止在 agent/prompt 中写「先识别、再 ASR、再生成 EDL、再剪辑、再字幕、再质检」之类的固定阶段串；
   - 禁止为主 Agent 写死「需要派发 structure/edit/quality 子 Agent」这类名单（#13 口播场景尤其禁止）；
   - 禁止在入口服务/管线中写死 `if silence > 1.5s: cut` 之类主路径规则；
   - 禁止把 `talking_head` 业务做成独立固定 pipeline（除可选「用户显式选择某类工具」外，均由 Agent 自主调用）。
7. **用户确认**：若任务处于需要用户确认的规划/决策节点，主 Agent 产出 `SpeechEditPlan`（draft）并可经用户消息确认后再应用；是否自动执行由主 Agent 按当前模式/用户指令与系统设定判断（不写死）。

### 8.3 提示词与上下文（`clipwright/prompts.py` / `prompts/`）

- 所有提示词仍集中收口在 `clipwright/prompts.py`（及子模块），不在业务文件内联长文案（不变量 #23）；每次改动保持既有常量快照测试；
- 主 Agent 系统/规划提示需说明：可用能力是运行时发现的、可自主选择能力/子 Agent、支持口播原片场景的目标（交付干净的成片时间线 + 字幕 + 可审阅决策），但**不列固定步骤**；
- 需求 Agent/解析提示：从复合输入中提取结构化字段（不丢原文），并在需要时调用识别摘要；不得把工具名/厂商名写死；
- 若需要动态数字（预算/轮次），使用参数化 builder（`prompts.build_budget_note(...)` 等），不内联 f-string 文案；
- 回归：`tests/test_prompts_runtime_capture.py` 与提示词快照测试保持通过；新增负面守卫测试（提示词/agent 源文件中不得出现写死的口播阶段序列关键词）。

### 8.4 自主编排验证设计（反硬编码验收）

- **行为用例 A（能力缺失）**：禁用转写或剪辑能力 → 主 Agent 如实报告/改用其他可用能力或降级，不崩溃、不伪造；
- **行为用例 B（能力替换）**：替换 `speech_edit_apply` 实现（更高 `capability_priority`）→ 无需改 agent 代码即被调用；
- **行为用例 C（编排自适应）**：提供不同能力集合（如只有转写没有剪辑执行 / 有完整能力）→ 观察主 Agent 的调用序列/派发（任务事件与 run 血缘）随能力变化，而不是固定脚本；
- **静态守卫**：扫描 `agents/`、`prompts` 中与 #13 相关的新增内容，断言不含写死的阶段序列/固定子 Agent 名单/固定工具序列；`capability_matrix.TIER_MAP == {}`；
- **可观测断言**：`/api/task/{task_id}/runs` 含 `parent_run_id`/血缘/能力调用轨迹；事件流含决策与计划版本事件。

---

## 9. 非功能性需求（NFR）

| 类别 | 要求 |
|---|---|
| 性能 | 上传流式 1 MiB 分块写 `.part`，不整块读内存（既有 2 GiB 上限保留）；长视频识别异步 + 进度；识别/编辑不阻塞 UI；编辑器 60 tok/s 高频流零额外重绘（既有 `useEditorAiBadge.perf.test.tsx` 基线）；200 条字幕批量操作 `< 100ms`（#8 基线不回退） |
| 可靠性 | 识别/应用可重试幂等；任务停止真中止（`stop_task` + 协程取消 + 留痕）；proceed 幂等键；续跑继承黑板（`seed_blackboard`）；失败事务原子回滚时间线 |
| 安全 | 上传类型/大小/路径校验（`_safe_name` 等既有）；工作区路径限定任务根；插件权限档位/签名/凭据隔离保持；不执行模型生成的 HTML/脚本（`mg_html`）；不绕过认证/验证码；SSE/接口鉴权保持 |
| 兼容性 | 新增 Schema 字段全部可选/有默认；旧工程可读；旧 CreatePage 过渡可用；旧 API 响应只增不删字段 |
| 可观测 | 日志与事件包含 asset_id、plan_id/version、capability、run_id/parent；复用 `/api/task/{task_id}/runs` 与黑地产物 |
| i18n/a11y | zh/en 100% 对齐；`asText`/`textList` 渲染边界；键盘可达与可读错误 |
| 文档 | PRD/Coding Plan 双仓同步；执行记录更新 future plan §六 与相关 docs |

---

## 10. 验收标准与测试矩阵

### 10.1 端到端验收（必须全部通过）

| 编号 | 验收项 | 通过标准 |
|---|---|---|
| AC-1 | 统一入口复合输入 | 主输入框可混合输入画面规划/口播稿/选材约束/禁区/指令；原文完整保留并可回显；模型解构结果可见；缺字段不丢原文 |
| AC-2 | 多模态上传回显 | 图片/视频/音乐/口播音频/口播原片均可上传（走工作区 `materials/`，2 GiB/409/去重/`.part` 生效）；上传后自动识别回显结构化摘要（`asText` 边界）；失败可读可重试 |
| AC-3 | 口播原片识别 | 单段带口播视频（无外部文稿）自动产出转写文本、词级时间戳（可用时）、静音/停顿段、镜头切点；识别状态与来源可见 |
| AC-4 | Harness 决策 | 主 Agent 生成 `SpeechEditPlan`（保留/删除、原因、版本、来源）；删除项覆盖静音/口误/重说等（以测试素材的模型决策为准，不写死阈值）；`source=heuristic_fallback` 时明确标注 |
| AC-5 | 能力执行落时间线 | 生成 `Timeline`：原视频保留段源内裁切 + 原声音频同步裁切、删除段不残留、剪切点在语句边界内；字幕时间映射到保留语音目标时间；音画同步（容差内）；可选叠加不破坏基础结构 |
| AC-6 | 预览/渲染 | 时间线可预览（不变量 #22）、可渲染成片、可导出；音画/字幕一致 |
| AC-7 | 可撤销/可再编辑 | 一次应用整批入 `historyStore` 可单步 `Ctrl+Z`；修改 `SpeechEditPlan` 后重放/重算不产生重复片段；版本冲突提示 |
| AC-8 | 非硬编码编排（行为 + 静态） | 替换/禁用能力后 Agent 按运行时能力矩阵真实降级/改用其他能力；任务轨迹/子 run 血缘显示派发与能力选择来自运行时决策；源文件/提示词无固定阶段序列/固定子 Agent 名单；`TIER_MAP == {}` |
| AC-9 | 能力缺失降级 | 禁用转写/剪辑插件：API 在适用处返回 503 `capability_missing`；前端显示启用引导；Agent 不崩盘不伪造结果 |
| AC-10 | 回归 | 前端 `npm run typecheck` + `npm run check:i18n` + 全量 vitest（含 perf 基线）+ `npm run build`；后端 `pytest` 全量（含既有字幕/agent 测试）+ `ruff`；旧工程可读 |

### 10.2 测试用例规划（明细见 Coding Plan）

- 后端：schema 校验、`SpeechEditPlan` 校验（越界/重叠/空/版本）、时间重映射、原声同步、字幕重映射、识别状态机、能力缺失 503、插件替换/优先级、harness 提示词快照与反硬编码守卫、任务停止/续跑/幂等。
- 前端：入口复合输入、上传/识别卡片状态、下置配置/Slot 降级、`SpeechEditPlan` 审阅/编辑/确认（乐观锁）、`historyStore` 单步撤销、能力缺失引导、i18n、perf 零额外重绘。
- E2E/黄金场景：标准化短口播测试视频（含已知静音/口误/重说）跑通全链路；断言删除段与保留段；断言字幕/音画同步；断言 run 血缘与事件。

### 10.3 迁移与回退

- 旧工程无需迁移（新增字段可选）；旧 `CreatePage` 组件保留为 legacy 入口/开关（验收通过后再决定移除）；旧字幕/规划书能力不回归；
- 回退策略：入口开关关闭回到旧分步向导；口播能力插件禁用时入口给出降级提示而非阻断其他素材创作。

---

## 11. 里程碑（对应 Coding Plan）

| 里程碑 | 内容 | 主要交付 |
|---|---|---|
| S1 | 契约与底座 | `schema/harness_entry.py`、校验、capability 契约、PRD/Coding Plan 已建 |
| S2 | 后端识别与入口上传扩展 | 上传触发识别、识别服务/状态/SSE、插件能力扩展（ASR 词级/静音/场景/视觉/music） |
| S3 | 口播剪辑执行能力 + Harness | `speech_edit_apply` 插件工具 + 时间线事务/字幕重映射 + 主 Agent 提示词/自主编排验证 |
| S4 | 前端入口与识别回显 | 新 Harness 入口 `CreatePage`、上传/回显、下置配置（素材库/TTS Slot/视频类型） |
| S5 | 前端 EDL 审阅/确认/编辑器 | `SpeechEditPlan` 面板、确认经 Agent、撤销/重做、能力缺失引导、规划书/编辑器最小接入 |
| S6 | 端到端验收与收口 | 黄金场景、回归门禁、i18n、文档/future-plan 同步 |

---

## 12. 风险与未决问题

| 风险/问题 | 影响 | 缓解 |
|---|---|---|
| ASR 无词级时间戳/无静音能力 | 字幕重映射与剪切点不准 | 能力缺失时用段落级近似并标注 `source`，UI 提示；插件可替换 |
| LLM 生成的 EDL 区间越界/重叠/空 | 时间线损坏 | 服务端强校验（§5.2）；`dry_run` 预览；失败不覆盖现有时间线 |
| 长视频识别耗时/成本 | 体验差/费用高 | 异步 + 进度 + 取消；分段识别；hook 现有预算/成本记录 |
| 剪切点跳帧/音画偏移 | 成片观感 | 源内裁切对齐帧（fps）与音频采样；容差内校验；预览与渲染一致 |
| 插件替换导致契约漂移 | Agent 行为不可预期 | 工具/能力双道 schema 校验；插件声明契约；`capability_report`/`explain` 可诊断 |
| 编排被写回硬编码 | 违背本需求 | 反硬编码静态守卫 + 行为用例（能力替换/禁用/不同能力集合）+ 评审检查表 |
| 入口替换影响旧流程 | 回归 | legacy 入口可回退；旧测试全绿；渐进启用 |
| 字幕重映射与既有字幕后端状态机冲突 | 双重生成/不一致 | 复用 `services/subtitle_production.py` 时间窗与字幕状态机；`SpeechEditPlan` 应用结果写 `subtitle_feature_state` 正确状态 |
| 设计稿/规划书全量重构未落地（#15） | 入口视觉不完整 | 本期最小接入规划书/审阅区（摘要+审阅入口），完整版由 #15 承接 |

---

## 13. 决策记录（本 PRD 确认的事实）

1. 编排由主 Agent 自主决定，禁止写死阶段顺序、固定子 Agent 名单、固定调用序列；子 Agent 与能力运行时动态解析（用户 2026-12-14 裁定）。
2. 判断交模型（LLM 生成 `SpeechEditPlan`），执行交插件能力（语义能力解析，不写死工具名），能力缺失是一等状态（不变量 #11/#12/#19）。
3. 口播原片自动剪成片纳入 #13 P0 范围；代码类型命名为 `SpeechEditPlan` 以区别既有标准 EDL 文本格式。
4. 上传统一走工作区 `materials/`（不变量 #22），不新增写入旧 `assets/files` 的路径。
5. 提示词集中 `clipwright/prompts.py`（不变量 #23），改动须通过运行时捕获/快照与反硬编码守卫。

---

## 14. 实施进展（2026-12-14 首版）

- **后端（Clipwright_Enigine · 分支 `feat/zam_full_harness_capability`）**
  - `schema/harness_entry.py`、`schema/timeline.py`、`schema/requirements.py`：新增 `AssetRecognition` / `SpeechEditPlan` / 校验与源→目标时间映射纯函数 / Timeline·Clip·ProductionPlan 可选字段扩展；
  - `services/recognition.py` + `api/workspace.py`：上传后自动识别（probe/视觉复用/抽音轨/转写词级时间戳/静音/镜头切点/音乐 bpm）、`GET/POST .../materials/{id}/recognition`、`POST .../recognize`、工作区 SSE 识别事件；
  - `services/requirements_service.py` + `api/requirements.py` + `services/context_loader.py`：`intake_text`/`source_assets` 模型解构（保留原文、失败回退）、任务上下文注入；
  - `services/speech_edit.py` + `plugins/speech_edit_builtin/`：`speech_edit_apply` 语义能力（源内裁切、原声同步、字幕时间重映射、幂等、`dry_run`；overlays 暂只给 warning）；
  - `api/task.py`：`GET/PATCH /api/task/{task_id}/speech-edit-plan`（乐观锁）；
  - `prompts/loop.py` + `prompts/harness_entry.py`：主 Agent 自主能力使用提示（移除固定阶段序列）、复合输入解构提示；
  - 测试：`tests/test_harness_entry_schema.py`（9）、`tests/test_recognition_service.py`（5）、`tests/test_speech_edit.py`（10）、`tests/test_talking_head_e2e.py`（2）全部通过。
- **前端（Clipweight_Client · 分支 `feat/zam_full_harness_capability`）**
  - `/create` 新 Harness 入口（旧向导保留 `/create-legacy`）：主输入框复合内容、多模态上传 + 识别卡片/转写展开/重试、下置配置栏（素材多选/视频类型/TTS `create.dub` Slot 降级）；
  - `services/api/workspace.ts` 识别 API + `speechEdit.ts`；`stores/harnessEntryStore.ts`；`projectStore` intake 字段；`useRequirementsAutoStart`/`EditorPage` 透传与恢复；
  - `features/harness-entry/SpeechEditPlanPanel.tsx` 接入 `CopilotTaskRunTab`：保留/删除切换、乐观锁保存、确认通过 `taskApi.inject` 交回主 Agent；
  - 测试：harness-entry 页面/仓库/面板及 HomePage/EditorPage/autoStart 相关测试通过；`tsc --noEmit`、`check:i18n`、`npm run build` 通过。
- **收口（2026-12-14 第二批）**
  - overlays 实际落时间线：叠加轨（`kind=video, index>0`）按 `after_item_id` 顺延插在保留段之后、`estimated_duration`/源→目标映射同步顺延；缺素材只给 warning 不破坏主时间线；
  - `create.dub` Slot 的 `File` 控件由宿主上传到工作区并回显回执（`harness-dub-receipt`），启动时把 `audioPath`/voice 配置写入 projectStore；
  - `ReviewPanel` 规划书审阅区接入 `HarnessPlanSummary`（口播源素材识别摘要 + 当前任务 `SpeechEditPlanPanel` 入口）；
  - 任务事件契约新增 `speech_edit_plan_updated` / `speech_edit_plan_applied`（前后端 `EVENT_TYPES` 同步 43 类，`artifact` 事件仍保留时间线产物）；
  - `speech_edit_builtin` 经真实 `PluginLoader.discover/load` 验证自动发现、实例化与工具注册；
  - 真实 LLM 黄金场景 `tests/test_talking_head_llm_golden.py`（`CLIPWRIGHT_LIVE_LLM_GOLDEN=1` 且配置 LLM 凭据时运行）已实测通过：真实 LLM 生成 `SpeechEditPlan` → 校验 → `speech_edit_apply` 落时间线；
  - 既有测试漂移修复：`CopilotTaskRunTab` selector 对 mock/缺字段安全降级、前后端事件契约 43 类对齐、`EditorToolbar` 插件槽 mock 补 `onPluginSlotsInvalidated`、`CreatePage` 配音插件化（不变量 #25）用例对齐、`ReviewPanel` mock 补 `getPlanQuote/patchPlan/projectSubtitlesApi`；
  - 门禁：前端全量 vitest **218 文件 / 1598 passed / 5 skipped**；`tsc --noEmit`、`check:i18n`、`npm run build` 通过；后端定向回归 **84 passed**（含 harness/speech/talking-head/workspace/subtitle/prompts/event contract）。

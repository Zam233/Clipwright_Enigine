# ClipWright 后端未来演进规划（Future Plan · Backend）

- **文档日期**：2026-12-03（**最近进度更新：2026-12-10 · R1–R4 全量收口**）
- **所属分支**：`doc/zam_future_plan`（进度跟踪分支：`ref/zam_harness_engine_refined`，前序分支 `ref/zam_mature_agent_workflow_refined` 见后端 PR [#35](https://github.com/Zam233/Clipwright_Enigine/pull/35) / 前端 PR [#30](https://github.com/Zam233/Clipweight_Client/pull/30)）
- **配套前端规划**：[Clipweight_Client · 前端未来演进规划（2026-12-03）](https://github.com/Zam233/Clipweight_Client/blob/doc/zam_future_plan/docs/future-plan-frontend-2026-12-03.md)（合入后长期链接：[`master`](https://github.com/Zam233/Clipweight_Client/blob/master/docs/future-plan-frontend-2026-12-03.md)）
- **规划目标**：围绕 **「视频类型集合化 → Harness 与多 Subagent 团队编排 → 规划书设计令牌化 → 动画两阶段规划生成 → 字幕插拔化 & 动画升级」** 主线，将 12 项未来计划按架构依赖排定优先级，明确后端落点模块、接口契约、不变量守卫与阶段验收标准。

---

## 一、全局优先级与当前进度总览（2026-12-10 更新）

> 排序原则：**先立契约与编排底座（P0）→ 再做核心创作、两阶段动画与插件化主干（P1）→ 最后放大生态开放度与视觉表现上限（P2）**。
> 状态说明：`✅ 已完成` / `🟡 部分落地` / `❌ 未开始`。截至 2026-12-10（M1–M4 + R1–R4 收口轮），**8 项规划项（#7 / #3 / #10 / #2 / #12 / #1 / #6 / #5）已全部收口完成**；当前剩余 **4 项未完成事项（#11 / #8 / #4 / #9）** 统一单列于文末 **§六**。

| 优先级 | 编号 | 计划项 | 当前状态 | 后端职责定位 | 已落地摘要（M1–M4 + R1–R4） | 建议里程碑 |
|---|---|---|---|---|---|---|
| **P0** | **#11** | 视频类型集合化（预置 Skill + Tool + 风格指引，抛弃参数规定类型） | ❌ 未开始 | **后端主导** | 尚未改造（仍是下一阶段 P0 最高优） | Phase 1 |
| **P0** | **#7** | Subagent 工具补齐与主 Agent ↔ Subagent 关系补齐 | ✅ 已完成 | **后端主导** | `subagent_policy.py` 8 角色能力矩阵与配额切分（`TIER_MAP == {}`）、持久复活 `subagent_session`、父中止级联取消子协程、`/runs` 透传 `parent_run_id/team_id/scene_id/quota/needs_list` | Phase 1 |
| **P0** | **#3** | Harness 工作流持续调整与优化 | ✅ 已完成 | **后端主导** | `agent_loop` 三轨错误路由（瞬态退避/schema 自愈/硬阻断 3 轮）、`skip_completed_scenes` 断点续跑跳过已完成幕、`golden_harness.py --compare` A/B 对比报表 | Phase 1 |
| **P0** | **#10** | 规划书细化（动画风格、配色风格、偏好字体、报价） | ✅ 已完成 | **后端主导** | `VisualDirection` / `PlanQuote` / `PATCH /plan`、WCAG 2.1 对比度校验、`fontconfig.resolve_with_fallback` + `GET /api/fonts/check`、6 层 `resolve_visual_direction` 与单场 `style_override` | Phase 1 |
| **P1** | **#2** | 需求 Agent 细化 & 场景级 Subagent 团队（多少场景多少 Subagent） | ✅ 已完成 | **后端主导** | `scene_subagent`、`delegate_scene_batch`、分幕缓存合片、`POST /scenes/{id}/rerun`、需求阶段只读预探测 `run_readonly_preprobe`、黑板跨幕素材去重池 `claim_asset`/`select_deduped_asset` | Phase 2 |
| **P1** | **#6** | 各个 Agent 提示词体系优化 | ✅ 已完成 | **后端主导** | `prompts/_shared.py` 模块化拆段 + 7 个 Agent 旧提示词精简重构（≥20% 降幅、纯文本 AST 守卫）、`prompt_overrides.all_symbols()` 5 层来源链与预览、运行时快照回归 | Phase 2 |
| **P1** | **#12** | **动画 Agent 两阶段生成（先规划出词 → 再生成代码）** | ✅ 已完成 | **后端主导** | `animation_two_stage_enabled=True` 默认切换两阶段、`animation_planner`/`animation_codegen` 双角色绑模（回退 `main`）、`text_motion_llm` 对齐、安全门禁与 Stage B 局部修复 | Phase 2 |
| **P1** | **#1** | 字幕功能可插拔化 | ✅ 已完成 | **后端主导** | 词级时间戳 + `subtitle_align` + 新建 Contribution v2 默认插件 `plugins/subtitle_builtin/`、`services/subtitle.py` 薄门面化、`api/subtitle.py` 503 `capability_missing`、`render.py` 经 `subtitle_style` 能力烧录、`semantic_capabilities` 暴露 | Phase 2 |
| **P1** | **#5** | 前端 Agent Copilot 效果与功能优化 | ✅ 已完成 | 后端配合 | `/team`、`/subagents`、`/scenes/{id}/rerun`、`PATCH /plan`、多图落盘、`QuestionGroup`、`context_refs` `@引用` 透传与 `_context_refs_digest` 注入 | Phase 2 |
| **P1** | **#8** | 编辑器字幕批量编辑样式、文字 | ❌ 未开始 | 后端配合 | 尚未新增批量字幕校验/应用接口 | Phase 2 |
| **P2** | **#4** | 动画效果升级 | ❌ 未开始 | **后端主导** | 尚未升级物理缓动曲线、高阶图表/转场与导出前自动 QA 修复 | Phase 3 |
| **P2** | **#9** | 前端各个位置都允许插件注入 | ❌ 尚未扩容 | 后端配合 | 后端 Slot Payload Schema 扩容与按 `slot/surface` 过滤尚未开展 | Phase 3 |

---

## 二、P0 · 底座契约与编排范式重构（Phase 1）

### P0-1（#11）视频类型集合化：彻底抛弃参数规定视频类型

#### 现状痛点
- 当前 `clipwright/category/base.py`（`BaseCategoryPlugin`）及内置类型（`knowledge_longform.py`、`kichiku_fastcut.py`、`digital_review.py`、`vlog_daily.py`、`lyric_mv.py`）仍以 `translate_persona()` + `get_shot_params()` + `recommended_extra_params()` 这套**硬编码数值参数字典**为核心；
- 新增或微调一种视频类型时，必须写 Python 代码并逐个调参，无法自然组合「这个类型擅长哪些技能、优先用哪些工具、遵循什么叙事与视觉风格指引」。

#### 目标架构（Type Bundle 集合范式）
将「视频类型」重新定义为一个声明式 **Type Bundle（能力与风格集合）**，数据模型收口到 `clipwright/schema/category_spec.py`：
1. **预置 Skill 集合（`skills`）**：声明该类型默认挂载/推荐的 `Skill` 列表及触发优先级（例如知识区挂载 `fact_verify_diagram`、`chapter_pacing`；鬼畜快剪挂载 `beat_sync_cut`、`sfx_punch`）。
2. **预置能力/工具面（`capabilities` / `tool_preferences`）**：遵循「不写死工具名、按语义能力解析」不变量（#11），声明该类型首选语义能力、禁用能力与能力优先级覆盖，而不是写死参数开关。
3. **风格指引包（`style_guide`）**：结构化描述叙事骨架、节奏感指南、默认视觉/配色/字体偏好（直接喂给规划书 #10）、动效克制度与质检红线（替代 `min_shot_ms` 类冰冷参数）。
4. **Persona 适配层过渡**：保留 `BaseCategoryPlugin` 兼容适配层，旧数值参数标为 `deprecated` 并自动翻译为等价的 `style_guide` 约束文本，保证存量工程与测试平滑过渡。

#### 关键落点与验收
- 落点：`clipwright/schema/category_spec.py`、`clipwright/category/base.py`、`clipwright/category/dynamic.py`、`clipwright/category/registry.py`、`clipwright/api/type_maker.py`、`clipwright/api/type_forge.py`。
- 验收：4 个内置类型 + `type_forge` 动态类型全部迁移至 Type Bundle 描述；不靠数值参数字典即可端到端驱动规划、剪辑、动画与质检；兼容旧工程读取无报错。

---

### P0-2（#7）Subagent 工具补齐与主 Agent ↔ Subagent 关系补齐

#### 现状痛点
- 现有 6 个阶段 Subagent（`structure / material / edit / animation / audio / quality`）各自工具面覆盖不均，部分关键能力仅主 Agent 可用或缺少结构化回执；
- 主 Agent 与 Subagent 之间偏向单次 `delegate_agent(stage=...)` 派发，缺少**清晰的父子权限边界、并发协作关系、上下文共享/隔离契约、依赖编排（DAG）与精细化控制（追问/降级/重派/取消联动）**。

#### 细化方案
1. **Subagent 能力矩阵全量盘点与补齐**：
   - 逐阶段补齐只读观测工具（黑板切片读取、工程时间线局部查询、媒体元信息/帧采样检查）与受控写工具（草稿提案提交、局部资产落盘、质检问题定位），严守 `permission_tier` 工具自声明不变量（#12），`capability_matrix.TIER_MAP` 保持为空。
   - 收口 `clipwright/services/subagent_capability.py`：明确每个 Subagent 角色的「必选能力 / 可选能力 / 禁止越权能力（如禁止 Subagent 直接终结主任务或绕过审批执行危险命令）」。
2. **主 ↔ 子 Agent 关系协议补齐（`clipwright/services/subagent.py` / `stage_subagent.py`）**：
   - **归属与血缘**：每个 run 携带 `parent_run_id`、`team_id`、`scene_id`、`attempt`，延续不变量 #16（`run_id` 独立、归属严格校验）。
   - **双向通信**：
     - 上行（子 → 主）：结构化回报 `SubagentReport`（`status` / `artifacts` / `needs[]` 逐字段缺键 / `blocker_code` / `confidence` / `cost_usd`）；
     - 下行（主 → 子）：支持 `inject`（运行中纠偏）、`followup`（基于已有 run 追问修订）、`replay`（显式重跑生成新 `run_id`）、`cancel_subtree`（父中止级联中止所有子协程）。
   - **并发黑板隔离**：多 Subagent 并发写入黑板采用「按 `scene_id` / `stage` 分片写草稿 + 主 Agent 原子合入（commit/merge）」，根除并发覆盖脏写。
   - **预算配额下发**：主 Agent 派发子任务时显式切分 `max_rounds` / `max_calls` / `budget_usd` 子配额，并统一汇总进主任务账单（绝不双计，遵守不变量 #21）。

#### 关键落点与验收
- 落点：`clipwright/services/subagent.py`、`clipwright/services/stage_subagent.py`、`clipwright/services/subagent_capability.py`、`clipwright/schema/run.py`、`clipwright/schema/stage.py`、`clipwright/api/task.py`。
- 验收：并发派发 5+ Subagent 时黑板零脏写、取消主任务 100% 级联终止子协程、每个子 run 的耗时/成本/工具轨迹/父子关系可在 `/api/task/{id}/runs` 完整还原。

---

### P0-3（#3）Harness 工作流调整与优化

#### 现状痛点
- 现有 `agent_kernel.py`、`agent_loop.py`、`golden_harness.py` 已落地软着陆收口、escrow 质量预算托管和基础重试，但在多并发 Subagent 团队、动态重规划、断点续跑和长任务可观测性方面仍有调优空间。

#### 细化方案
1. **调度与状态机精细化（`agent_kernel.py` / `agent_loop.py`）**：
   - 支持 **DAG / Barrier 编排原语**：允许主 Agent 将独立场景/阶段作为一组 `batch_delegate` 并发派发，按策略等待全部完成或快速失败（fail-fast / best-effort）。
   - **智能重试与降级策略**：区分瞬态错误（429 / 网络抖动 / 超时 → 指数退避重试）、模型输出格式错误（自动附 schema 校验反馈纠偏 1 次）与硬阻断错误（缺素材/权限拒签 → 记 blocker 指纹，3 轮同指纹转 `blocked`）。
   - **续跑上下文精简与黑板继承**：优化 `seed_blackboard(prev, new)` 与 `context_loader`，避免长任务续跑时上下文膨胀导致 token 浪费。
2. **收口与质检闭环增强**：
   - 收口报告 `reports/agent-closeout.json` 增加按场景维度的完成度清单（`scene_status[]`），让下一轮续跑只补未完成场景，不重复返工已完成场景。
3. **Golden Harness 自动化回归（`golden_harness.py`）**：
   - 建立分类型（知识/Vlog/评测/鬼畜）+ 分复杂度（单场/多场团队）的确定性回放基线，持续统计：任务完成率、`capped` 占比、平均轮次、平均成本、工具失败率与收口质量分，作为提示词（#6）与编排改动（#2）的硬验收门槛。

#### 关键落点与验收
- 落点：`clipwright/services/agent_kernel.py`、`clipwright/services/agent_loop.py`、`clipwright/services/golden_harness.py`、`clipwright/services/context_loader.py`、`clipwright/services/stage_inputs.py`。
- 验收：Golden Harness 套件可一键离线/半在线跑通并输出对比报表；续跑任务跳过已完成场景，单次任务无效轮次下降 ≥ 25%。

---

### P0-4（#10）规划书细化（动画风格、配色风格、偏好字体与视觉令牌）

#### 现状痛点
- 当前 `ProductionPlan` 主要描述分场文案、时长与粗略素材/剪辑思路，缺乏统一的**视觉与动效设计规范（Design Tokens）**，导致结构/剪辑/动画/字幕各阶段「各画各的」，成片风格割裂。

#### 细化方案
1. **扩展规划书 Schema（`clipwright/schema/requirements.py` / `production_plan`）**：
   在规划书顶层新增强类型 `visual_direction`（视觉与动效总纲），并允许单场 `scene.style_override` 按需覆盖：
   - **`animation_style`**：动效流派（如 `editorial_clean` / `kinetic_bold` / `tech_hud` / `handdrawn_warm` / `minimal_fade`）、节奏强度（`subtle | moderate | energetic`）、转场偏好与物理缓动风格；
   - **`color_palette`**：主色（`primary`）、辅色（`secondary`）、强调色（`accent`）、背景基调（`surface_dark | surface_light | custom`）、字幕主色/描边色/高亮关键词色（全为合法 hex/token，带对比度校验）；
   - **`typography`**：标题字体（`heading_font`）、正文字体（`body_font`）、字幕偏好字体（`caption_font`）、字重/字号比例、是否启用关键词高亮与安全边距；
   - **`audio_direction`**：旁白语气、BGM 情绪、目标响度 LUFS 与默认 EQ 预设（直接衔接已落地的 `eq_preset` 渲染）。
2. **自动继承与用户覆盖链**：
   `Type Bundle 默认风格指引 (#11)` → `Persona 风格偏好` → `需求对话提取的用户显式偏好` → `规划书 visual_direction`（最终权威源，下游动画/字幕/剪辑强制消费）。
3. **Markdown 与结构化双出**：同步生成人类可读的规划书 Markdown 章节（含色板预览与字体/动效摘要）与严格 JSON 结构，兼容 `display_spec` 渲染（不变量 #26）。

#### 关键落点与验收
- 落点：`clipwright/schema/requirements.py`、`clipwright/agents/requirements_agent.py`、`clipwright/services/requirements_service.py`、`clipwright/services/font_service.py`（校验偏好字体本机可用性并给 fallback）。
- 验收：新生成的规划书 100% 包含 `visual_direction`；下游 `animation_agent` 与字幕生成读取同一份配色/字体/动效令牌；老规划书无该字段时自动回退默认值不报错。

---

## 三、P1 · 多 Subagent 团队、提示词优化与字幕插件化（Phase 2）

### P1-1（#2）需求 Agent 细化 + 场景级 Subagent 团队（有多少场景就有多少 Subagent）

#### 核心理念
从「固定 6 个粗粒度阶段串行/单点派发」升级为 **「需求澄清 → 规划书定稿（N 个场景）→ 按场景动态拉起 N 个 Scene Subagent 组成团队并行制作 → 全局统筹质检合片」**。

#### 细化方案
1. **需求 Agent 深度细化（`requirements_agent.py`）**：
   - 将需求收敛拆成清晰子步：选题解构 → 风格与视觉令牌确认（#10）→ 素材盘点与缺口识别 → 分场脚本与每场交付物定义（每场明确 `scene_id`、目标时长、视觉重点、动效需求、字幕/旁白段、依赖前置场）。
   - 支持需求阶段主动调用只读调研/素材探测 Subagent（如联网查证、本地素材库预筛），减少「拍脑袋写规划书、执行时才发现没素材」。
2. **场景级 Subagent 团队编排（`SceneTeamCoordinator`）**：
   - **1 场景 = 1 Scene Subagent**：规划书确认后，主 Agent 按 `len(plan.scenes)` 动态创建 `N` 个场景工作单元（受可配置最大并发度 `max_concurrent_scenes` 保护，如默认 4–6 并发，防止打爆 LLM 速率限制与本机内存/GPU）。
   - **每个 Scene Subagent 的职责闭环**：持有该场的局部剧本、全局 `visual_direction` 令牌、Type Bundle 技能集，自主完成该场的素材匹配、局部剪辑草案、该场动效/MG 规格与字幕对齐，产出一份可独立校验的 `SceneTimelinePatch`。
   - **跨场景一致性与合片**：
     - 共享只读上下文（已使用素材去重池，避免 A 场和 B 场重复用同一段镜头）；
     - 全部场景完成后，主 Agent 调用统一合并器将 `N` 份 `SceneTimelinePatch` 拼装成完整时间线，并由质检/音频全局层处理转场衔接、全局 BGM Ducking 与响度归一。
   - **单场重跑能力**：用户只需说「重做第 3 场」，主 Agent 仅重新派发 `scene_3` 的 Subagent，其余场景零返工。
3. **SSE 团队事件协议扩展**：
   - 新增/规范 `team_plan`、`scene_run_start`、`scene_run_progress`、`scene_run_end`、`team_merge` 事件（复用 `agent_run_*` 结构并带 `scene_id` / `scene_index` / `team_id`），供前端 Copilot（#5）直接绘制场景团队进度矩阵。

#### 关键落点与验收
- 落点：`clipwright/agents/requirements_agent.py`、`clipwright/services/subagent.py`、`clipwright/services/agent_kernel.py`、`clipwright/services/timeline_merge.py`（新增场景合片器）、`clipwright/api/task.py`。
- 验收：8 场景规划书可并发拉起 8 个场景 Subagent（受并发窗控制）并在 1 次任务内完成合片，端到端耗时较纯串行显著下降，且支持单场失败独立重试不影响其余场景。

---

### P1-2（#6）各个 Agent 提示词体系优化

#### 现状与不变量
- 严格遵守不变量 #23：**所有基础提示词唯一源在 `clipwright/prompts.py`**，覆盖优先级为 `prompts.py < Category (Type Bundle) < Persona < Skill < 插件`。

#### 细化方案
1. **模块化 Prompt 架构**：将长而杂的整块系统提示词拆分为结构化段（角色边界 / 输入契约 / 工具与能力使用原则 / 视觉与风格令牌消费规则 / 失败与缺键回报格式 / 禁止事项），杜绝不同 Agent 之间的指令冲突或重复啰嗦。
2. **逐 Agent 针对性优化**：
   - **主 Agent**：强化「先规划团队分工、善用并发派发、不亲自陷入底层碎活、严格基于证据收口」；
   - **需求 Agent**：强化「少问废话、结构化收敛视觉/配色/字体/动效偏好、先查工作区再定规划书」；
   - **Scene Subagent / 各阶段 Agent**：强化「严守单场边界、消费 `visual_direction` 令牌、主动上报单字段 `needs`、禁止虚构素材路径」；
   - **质检 Agent**：强化「基于真实探针/帧采样/字幕溢出检查输出可执行修补项，不空泛点评」。
3. **提示词回归验证体系**：
   - 为每个 Prompt Builder 增加**运行时捕获快照测试**（stub `LLMService.ask` 验证实际发出文本）+ 接入 Golden Harness（#3）做 A/B 指标对比（token 消耗、工具调用准确率、首轮过检率）。

#### 关键落点与验收
- 落点：`clipwright/prompts.py`、各 `clipwright/agents/*.py`、Type Bundle 风格指引注入器、Prompt 回归测试集。
- 验收：所有提示词集中收口在 `prompts.py`（零内联长文案回流），Golden Harness 评测中无效工具调用率下降、风格一致性与 JSON 合规率提升。

---

### P1-3（#12）动画 Agent 两阶段范式：先由 LLM 规划动画并生成提示词，再生成动画代码

#### 现状痛点
- 当前 `clipwright/agents/animation_agent.py` 与 `clipwright/animation/prompting.py` 主要采用**静态规则表（`RULE_CATALOG` / `build_brief`）拼装模板 + 一步到位生成动画结构/代码**；
- 单次 LLM 调用同时承担「创意构思、节奏拍点拆分、视觉构图布局、风格一致性」与「严格合法的动画代码/Spec 编写」，注意力分散导致复杂动画画面千篇一律、元素遮挡或越界频发、代码/JSON 校验失败率高，且中间策划意图无法审计或单独微调。

#### 目标架构：两阶段「规划出词 → 代码生成」流水线（Plan & Prompt → Codegen）
将动画生成明确拆为两个职责隔离、产物可审计的阶段：

1. **Stage A · LLM 动画规划与提示词合成（Animation Planner & Prompt Compiler）**：
   - **输入**：单场脚本/旁白与词级时间节拍（`beats.py`）、规划书 `visual_direction` 令牌（#10：动效流派/配色板/偏好字体）、Type Bundle 风格指引（#11）、经 `web_media` / `fact_need` 等插件获取的真实事实与素材（严守不变量 #19），以及目标渲染器支持的能力清单；
   - **输出 1 — 结构化动画规划（`AnimationBlueprint`）**：明确视觉隐喻、画面分区与安全边界（避开字幕区）、分拍动作时间表（入场 / 主演出 / 重点强调 / 退场）、核心元素层级与预期运动曲线；
   - **输出 2 — 专属动画代码生成提示词（`CompiledAnimationPrompt`）**：由规划 LLM 基于该场真实内容动态生成高密度、无歧义的「施工提示词」（含精确时间点、配色/字体令牌、布局坐标约束、渲染器语法契约与反模式禁用清单）；
   - **产物落盘**：在工作区保存 `artifacts/animation/<clip_id>.plan.json` 与 `<clip_id>.prompt.md`，主 Agent 或用户可直观审阅动画创意并针对提示词定向微调。
2. **Stage B · 专职动画代码生成与定向修复（Animation Codegen & Repair）**：
   - **输入**：仅喂入 Stage A 产出的 `CompiledAnimationPrompt` + `AnimationBlueprint` + 目标渲染后端契约（结构化 `mg_def` / `motion_spec` / `hyperframes` 代码），屏蔽上游冗长对话噪声，让代码模型 100% 专注工程实现；
   - **双角色模型解耦**：支持在 Provider 角色配置中分别为 **动画规划（偏强推理/审美模型）** 与 **动画代码生成（偏强代码/结构化输出模型）** 指定不同模型，提升质量同时降低重试成本；
   - **校验与局部回炉闭环**：代码产物立刻经过 `motion_spec_validator.py` / `mg/validator.py` 与 `qa_engine.py`（语法校验、安全白名单、越界/重叠/对比度检测）；若失败仅携带精准错误报告回炉 **Stage B** 定向修复（受上限保护），**无需重跑 Stage A**；若视觉创意不满意，可修改 Stage A 规划/提示词后重跑 Stage B。

#### 关键落点、不变量守卫与验收
- **落点**：`clipwright/agents/animation_agent.py`（拆瘦为两阶段编排）、`clipwright/animation/planner.py`（新增 Stage A 规划与提示词合成）、`clipwright/animation/codegen.py`（新增 Stage B 代码生成与定向修复）、`clipwright/animation/prompting.py` / `brief.py`（改造为 Planner 上下文装配）、`clipwright/prompts.py`（新增 Planner / Codegen 基础系统提示）、`clipwright/schema/animation.py`（新增 `AnimationBlueprint` / `CompiledAnimationPrompt`）。
- **不变量守卫**：
  - 遵守不变量 #22：生成的动画代码仅在后端受限渲染器（`hyperframes_renderer.py` / 沙箱渲染）出帧，**严禁向前端主文档注入原始 HTML/JS**，前端预览继续仅消费结构化 `mg_def` / `motion_spec` 白名单；
  - 遵守不变量 #23：Stage A / Stage B 的基础系统提示词统一收口于 `clipwright/prompts.py`，不内联长文案；
  - 遵守不变量 #19：联网查证与外部素材获取仍全部走插件能力，不设直连后门。
- **验收**：每个动画片段可完整溯源 `plan.json` → `prompt.md` → 动画代码/spec 三段产物；Stage A/B 支持独立选模与单独重跑；Golden Harness（#3）中复杂逻辑动画的首轮校验通过率显著提升、无效修复轮次明显下降。

---

### P1-4（#1）字幕功能可插拔化

#### 现状痛点
- 当前字幕逻辑分散在核心层：`clipwright/services/subtitle.py`、`clipwright/tool/subtitle.py`、`clipwright/api/subtitle.py` 与 `clipwright/services/render.py` 的 ASS 烧录逻辑，同时插件目录已有 `subtitle_translate`、`whisper_stt`、`stt_providers`、`example_caption_plugin` 等零散插件，尚未统一抽象为标准可插拔能力体系。

#### 细化方案
1. **统一字幕语义能力契约（经 `clipwright/tool/capabilities.py` 解析，不变量 #11/#19）**：
   - `subtitle_transcribe`：语音转带词级时间戳的字幕（默认由 `whisper_stt` / `stt_providers` 插件提供）；
   - `subtitle_segment`：文稿智能断句与时间轴对齐；
   - `subtitle_translate`：多语种/双语字幕翻译（由 `subtitle_translate` 插件提供）；
   - `subtitle_style`：字幕样式/动效模板渲染（标准 ASS、卡拉 OK 逐词高亮、双语排版、花字关键词高亮）；
   - `subtitle_export` / `subtitle_import`：SRT / VTT / ASS / JSON 等格式编解码扩展。
2. **核心层瘦身与默认内置插件化**：
   - 核心引擎 `clipwright/schema/timeline.py` 仅保留**中立的字幕数据契约**（`CaptionClip` 时间、文本、基础样式、扩展 `subtitle_plugin_id` / `subtitle_style_params`）；
   - 将现有内置字幕生成、断句、样式烧录封装为默认内置插件（如 `plugins/subtitle_builtin/`），遵循与其他第三方插件完全一致的贡献注册与启停生命周期；
   - 第三方插件声明更高 `capability_priority` 即可无侵入接管转写、翻译、样式渲染或导出；能力缺失时按不变量 #12/#19 如实返回 `NOT_FOUND` 并给出可安装/启用引导，不抛未捕获异常。
3. **渲染端插件钩子**：`render.py` 烧录字幕前通过 `subtitle_style` 能力生成 ASS/叠加层资源，支持插件提供高级逐词卡拉 OK 或自定义动画字幕。

#### 关键落点与验收
- 落点：`clipwright/services/subtitle.py`（降为薄路由/门面）、`clipwright/api/subtitle.py`、`clipwright/tool/capabilities.py`、`plugins/subtitle_builtin/`（新建）、`clipwright/services/render.py`。
- 验收：卸载/禁用默认字幕插件后核心剪辑链路不崩溃且清晰提示能力缺失；安装第三方字幕插件可热接管转写/样式/导出，无需改核心代码。

---

### P1-5（#5 / #8 后端配套）Copilot 团队接口 & 字幕批量操作后端支持

1. **Copilot 支撑（#5）**：
   - `GET /api/task/{id}/team`（或扩展 `/runs`）：返回按 `scene_id` 分组的 Subagent 团队树、实时状态、成本与产物路径；
   - `POST /api/task/{id}/scenes/{scene_id}/rerun`：支持前端一键单场重跑并携带用户微调意见；
   - `PATCH /api/requirements/{sid}/plan/visual-direction`：支持用户在前端直接微调规划书的配色/字体/动效风格并写回权威规划书。
2. **字幕批量编辑后端支持（#8）**：
   - `POST /api/project/{id}/captions/batch`（可选，或配合现有时间线保存）：支持按条件/片段 ID 列表批量校验并应用字体、配色、位置、查找替换与时间戳平移，确保 `edit_intent` / AI 编辑指令也能复用同一批量字幕操作原子能力。

---

## 四、P2 · 动画引擎升级与全域插件注入支撑（Phase 3）

### P2-1（#4）动画效果升级

#### 现状基础
- `clipwright/animation/` 已具备 `motion_spec.py`、`mg_renderer.py`、`hyperframes_renderer.py`、`diagram_svg.py`、`text_engine.py`、`qa_engine.py` 等扎实骨架，且拥有 `mg_animations` / `text_motion_core` / `kinetic_typography` / `lottie_animations` / `diagram_style` 等插件。

#### 升级方向
1. **统一消费规划书 `visual_direction` 令牌（#10）**：
   - 动画编译器（`motion_compiler.py`、`mg_renderer.py`、`text_engine.py`）统一从规划书读取配色板、偏好字体与动效强度，杜绝模板硬编码颜色/字体导致画面违和。
2. **高阶视觉表现力升级**：
   - **物理动效曲线库**：在 `motion_interpolation.py` 补齐弹性（spring）、过冲（overshoot）、阻尼衰减与交错入场（stagger）原语；
   - **文字与信息图动效升级**：强化 `kinetic_typography` 逐字/逐词弹入、荧光笔划重点、数据图表动态生长（柱状/折线/环形/时间线进度）、分屏对比卡与镜头推拉/景深微动；
   - **转场升级**：扩展 `xfade_map.py` 与自定义着色器/遮罩转场（光效扫过、缩放模糊、方向推拉），并与节奏点/音频节拍（`beats.py`）精准对齐。
3. **成片与前端预览保真对齐**：
   - 扩展结构化 `mg_def` / `motion_spec` Schema，与前端 `mgRenderer.ts` / `mgFidelity.ts` 保持白名单同源，自动标注差异点并降低视觉偏差。
4. **动画质检门禁（`qa_engine.py` / `export_gate.py`）**：
   - 自动检测文字裁切、对比度不足、元素重叠、空帧与超长静止帧，不达标自动触发局部修复。

---

### P2-2（#9 后端配套）全域插件注入的后端契约扩容

1. **SlotRegistry v2 契约扩展（`clipwright/plugins/contribution.py` & `clipwright/api/plugin.py`）**：
   - 与前端同步评审并扩展受控 UI 插槽清单（覆盖监视器叠层、时间轴轨道头/片段徽章/右键菜单、Copilot 顶栏/消息操作/输入栏、首页卡片、创作向导各步骤、导出页等）；
   - 为每类新插槽定义严格的 Pydantic `payload` 校验 schema、`visibleWhen` 上下文白名单与 `permission_tier` 准入，严禁任意可执行脚本穿透到前端主文档；
   - `GET /api/plugin/contributions` 增强按 `slot` / `owner` / `surface` 过滤与短 TTL 失效通知，确保插件启停/配置修改后前端全域插槽即时刷新。

---

## 五、分阶段路线图与硬性不变量守卫

| 阶段 | 包含计划项 | 核心交付里程碑 | 关键风险与缓解 |
|---|---|---|---|
| **Phase 1（P0 · 底座）** | #11, #7, #3, #10 | Type Bundle 契约落地；Subagent 工具与父子协议补齐；Harness DAG/续跑升级；规划书 `visual_direction` 令牌上线 | 旧工程/旧类型兼容性 → 保留兼容转换层 + 全量 schema 回归测试 |
| **Phase 2（P1 · 主干）** | #2, #6, #12, #1, #5(配合), #8(配合) | 场景级 N-Subagent 并发团队跑通；`prompts.py` 全量优化并过 Golden 评测；动画 Agent 完成「先规划出词 → 再生成代码」两阶段重构；字幕能力插件化可热替换 | 并发 Subagent 与两阶段动画调用成本上升 → 并发窗口限流 + 子配额预算 + Stage A/B 解耦选模与局部修复不重跑规划 |
| **Phase 3（P2 · 放量）** | #4, #9(配合) | 新一代物理曲线/信息图/转场动效体系上线；SlotRegistry v2 全域插槽后端契约完备 | 渲染耗时上升 → 强化分段缓存与 `mg_fastpath` + 导出前动画 QA 门禁 |

**全程必须守住的核心不变量（见 `AGENTS.md`）**：
- 不变量 #11/#12：Agent 只调语义能力名，工具自声明权限档位，`TIER_MAP` 恒为空；
- 不变量 #16/#21：每次真实执行独立 `run_id`、`capped` 第三类终态、escrow 不双计；
- 不变量 #19：判断交给模型、能力交给插件，不向核心层回流硬编码后门；
- 不变量 #23：提示词唯一源为 `clipwright/prompts.py`，搬运与改动必须有运行时捕获与 Golden 评测护航。

---

## 六、未完成事项清单（单列汇总 · 2026-12-10 R1–R4 收口后）

> 截至 2026-12-10，此前主干已落地的 **8 项**收口任务（**#7 / #3 / #10 / #2 / #12 / #1 / #6 / #5**）已在分支 `ref/zam_harness_engine_refined` 全部落地并通过回归验收。
> 以下仅保留当前**尚未完成**的 **4 项**后端事项，便于下一阶段直接排期推进。

### 尚未完成的功能模块（按优先级）

1. **【P0 · #11】视频类型集合化（Type Bundle 范式重构，下一阶段 P0 最高优）**
   - 在 `category_spec.py` 定义声明式 Type Bundle（`skills` + `capabilities/tool_preferences` + `style_guide`），迁移 4 个内置类型及 `type_forge` 动态类型；
   - 弃用硬编码数值参数字典（`translate_persona` / `get_shot_params`），保留兼容转换层确保老工程无报错。
2. **【P1 · #8 后端配合】批量字幕编辑校验接口**
   - 新增 `POST /api/project/{id}/captions/batch`（或统一批量原子能力），支持按片段 ID/条件批量校验并应用字体、配色、位置、查找替换与时间戳平移，同时供前端编辑器与 AI `edit_intent` 复用。
3. **【P2 · #4】动画引擎视觉表现力升级**
   - 动画编译器（`motion_compiler` / `mg_renderer` / `text_engine`）全面强制消费 `visual_direction` 令牌；
   - `motion_interpolation` 补齐 spring / overshoot / 阻尼衰减 / stagger 物理缓动曲线；升级逐字动效、动态数据图表与节拍对齐高级转场；
   - 强化 `qa_engine` / `export_gate` 自动检测裁切/对比度/重叠/空帧并自动局部修复。
4. **【P2 · #9 后端配合】SlotRegistry v2 全域插件契约扩容**
   - 配合前端 20+ 新插槽定义 Pydantic `payload` 校验 schema、`visibleWhen` 白名单与 `permission_tier` 准入；
   - 增强 `GET /api/plugin/contributions` 按 `slot` / `owner` / `surface` 过滤与短 TTL 失效通知。

### 归档：R1–R4 已收口完成项（2026-12-10 · 8 项全部完成）

- ✅ **#7（Subagent 策略与父子血缘）**：新增 `services/subagent_policy.py`（8 角色能力矩阵与预算切分，遵守 `TIER_MAP == {}`）、`schema/run.py` 扩展、`agent_run.py`/`subagent_session.py`/`scene_subagent.py` 级联取消协程注册表、`/api/task/{id}/runs` 透传 `parent_run_id/team_id/scene_id/quota/needs_list`。
- ✅ **#3（Harness 三轨重试、续跑与 Golden 对比）**：`agent_loop.py` 瞬态指数退避 / schema 1 次自愈 / 硬阻断 3 轮同指纹、`scene_subagent.py` `skip_completed_scenes` 断点跳过、`golden_harness.py --compare` Markdown A/B 差异报表。
- ✅ **#10（规划书视觉总纲、WCAG 与字体校验）**：`fontconfig.py::resolve_with_fallback` + `GET /api/fonts/check`、`schema/requirements.py` WCAG 2.1 对比度校验 + 6 层 `resolve_visual_direction` 与单场 `style_override`。
- ✅ **#2（需求预探测与跨幕素材去重池）**：`requirements_service.py::run_readonly_preprobe` 只读预筛工作区素材、`task_blackboard.py::claim_asset`/`select_deduped_asset` 跨幕素材去重池。
- ✅ **#12（两阶段动画默认化与双角色选模）**：`config.py::animation_two_stage_enabled=True`、`provider_sources.py`/`api/providers.py` `animation_planner` 与 `animation_codegen` 独立角色（回退 `main`）、`animation_agent.py` 与 `plugins/text_motion_llm/` 对齐。
- ✅ **#1（字幕核心插件化）**：新建 Contribution v2 插件 `plugins/subtitle_builtin/`（`subtitle_import`/`export`/`segment`/`style`）、`services/subtitle.py` 瘦身为薄门面、`api/subtitle.py` 缺失返回 503 `capability_missing`、`render.py::resolve_subtitle_burn_style`、`api/plugin.py` 暴露 `semantic_capabilities`。
- ✅ **#6（提示词模块化重构与 5 层可观测）**：`prompts/_shared.py` + 7 个 Agent 提示词精简重构（≥20% 降幅、AST 纯文本守卫）、`prompt_overrides.py::all_symbols()` 输出 5 层 `layers[]`/`active_layer`/`preview`。
- ✅ **#5（Copilot 上下文引用支撑）**：`api/requirements.py`/`requirements_service.py`/`context_loader.py::_context_refs_digest` 完整接入前端 `@scene/@clip/@track` 上下文引用。

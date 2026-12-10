# ClipWright Harness 引擎与成熟工作流全面收口 PRD（8 项遗留收口闭环）

- **文档日期**：2026-12-10
- **所属分支**：`ref/zam_harness_engine_refined`（基于已合入 PR #35 / PR #30 的 `origin/main` `b1b3953` 与 `origin/master` `6f554ad`）
- **适用仓库**：后端 `Clipwright_Enigine` + 前端 `Clipweight_Client`
- **上位文档**：
  - [后端 Future Plan（2026-12-10 更新）](future-plan-backend-2026-12-03.md)
  - [前端 Future Plan（2026-12-10 更新）](future-plan-frontend-2026-12-03.md)
  - [成熟视频剪辑 Agent 工作流 PRD（2026-12-04）](mature-agent-workflow-gap-and-visual-comment-prd-2026-12-04.md)

---

## 一、背景、目标与范围边界

### 1.1 背景
上一阶段（`ref/zam_mature_agent_workflow_refined`，后端 PR #35 / 前端 PR #30）已完成成熟视频剪辑 Agent 工作流 M1–M4 主干，落地了预览画布框选批注闭环、通用 Subagent 无截断持久化复活、按幕 N 并发团队与分幕缓存合片、执行前报价与可编辑规划书、以及 4 个 Contribution v2 插件（`subtitle_align`、`media_router`、`visual_judge`、`sfx_spotter`）。

对照前后端 Future Plan 盘点后，**有 8 项计划的主干已上线但仍存在关键收口缺口**（编号 `#10`、`#7`、`#3`、`#2`、`#12`、`#5`、`#1`、`#6`）：
- 规划书视觉令牌尚缺 WCAG 对比度检验、本机字体检测回退、单幕局部覆盖与下游 100% 消费；
- Subagent 缺少统一的角色越权白名单矩阵、前端父子血缘树与并发父中止 100% 级联终止压测；
- Harness 调度尚缺瞬态错误 vs Schema 错误 vs 硬阻断的三轨精细分流、前端分幕一键续跑卡、以及多幕 Golden 回归对比报表；
- 需求阶段尚未在定规划书前自动做只读素材探测，并发幕团队尚无跨幕已用素材去重池；
- 两阶段动画虽已建好骨架与默认插件，但尚未切换为 `animation_agent` 默认主路径，也未支持规划/代码双角色独立绑模；
- Copilot 仍缺 `@场景/@片段/@字幕轨` 显式上下文引用、空态快捷指令与亮色/窄栏细节精修；
- 字幕核心层（`services/subtitle.py` 与 `render.py` 烧录）尚未彻底剥离为默认插件，前端字幕入口仍非能力驱动且 `CreatePage` 保留过渡期兜底块；
- 既有 7 个 Agent 旧系统提示词尚未模块化瘦身，也缺全量运行时快照测试与前端四层覆盖链可视化。

### 1.2 核心目标
1. **将 8 项半收口能力全部打通至生产级闭环**，消除「骨架存在但主路径未切入 / 下游未全量消费 / 可观测性不足」的半成品状态。
2. **严守 Engine vs. Plugin 边界与 `AGENTS.md` 全量不变量**（#10/#11/#12/#13/#15/#16/#17/#18/#19/#21/#22/#23/#24/#25/#26）。
3. **以 Golden Harness 量化验收**：无效轮次、首轮动画校验通过率、并发父中止清理率、字幕插件热卸载零崩溃全部有自动化测试门禁。

### 1.3 明确的非目标（Out of Scope）
本 PRD **不包含** Future Plan 中尚未开始的 4 大独立新模块（留待后续专项立项，避免范围蔓延）：
- `#11` 视频类型集合化（Type Bundle 全量重构）；
- `#8` 编辑器字幕批量样式编辑与虚拟滚动表格工作台；
- `#9` SlotRegistry v2 其余 20+ 全域插槽扩容；
- `#4` 动画视觉表现力升级（物理缓动曲线、高阶图表与着色器转场）。

---

## 二、总体架构与 Engine / Plugin 边界矩阵

| 项 | 归属 Engine（内核/宿主） | 归属 Plugin（可热插拔扩展） |
|---|---|---|
| **#10 视觉令牌收口** | `VisualDirection` / `SceneStyleOverride` Schema、WCAG 对比度校验、`FontConfig` 系统字体探测与回退、下游消费契约 | 风格预设包、第三方字体/配色预设贡献 |
| **#7 Subagent 权限与级联取消** | `subagent_capability.py` 角色权限边界、`parent_run_id/team_id` 血缘、子配额切分、父中止级联 cancel | 具体工具的 `permission_tier` / `capability` 自声明（`TIER_MAP` 恒为空） |
| **#3 Harness 重试与 Golden 评测** | `agent_loop` 错误三轨分流、`agent_kernel` 分幕续跑跳过、`golden_harness` 回放与报表引擎、前端 `TaskFinishSummary` 续跑卡 | 无（评测场景录制可由业务贡献） |
| **#2 前置探测与跨幕去重池** | `requirements_agent` 只读前置探测编排、`scene_subagent` 跨幕共享只读 `used_asset_pool` 协调器 | 具体素材源搜索、联网查证与 VLM 路由插件 |
| **#12 两阶段动画默认化与双角色选模** | `two_stage.py` 安全白名单与修复编排、`provider_sources.ROLES` 扩展 `animation_planner`/`animation_codegen`、`animation_agent` 默认路由开关 | `plugins/mg_animations/`、`plugins/text_motion_llm/` 等实现 `animation_plan` / `animation_codegen` |
| **#5 Copilot 交互与视觉精修** | 前端 `@引用` 解析与结构化注入、空态上下文推荐、亮色/窄栏 UI 精修 | 后续经 `copilot.*` 插件槽注入（不在本 PRD 扩容） |
| **#1 字幕彻底可插拔化** | `CaptionClip` 中立契约、`services/subtitle.py` 薄门面、`render.py` 调用 `subtitle_style` 能力、前端 `/api/plugin/capabilities` 能力探测 | 新建默认内置插件 `plugins/subtitle_builtin/`（断句、SRT/VTT/ASS 编解码、样式烧录），支持第三方高优先级热接管 |
| **#6 提示词模块化与可观测性** | `clipwright/prompts/` 模块化拆段与全量运行时快照测试、`/api/plugin/prompt-symbols` 四层覆盖链数据、前端可视化调试面板 | 插件通过 `ContributionKind.PROMPT` 覆写同名提示词符号 |

---

## 三、分项详细需求规格（8 项收口闭环）

---

### 模块 1（#10）：规划书视觉令牌全链路收口

#### 1.1 痛点与目标
当前规划书虽已支持编辑 `visual_direction`，但：① 缺少配色可读性校验，用户选了低对比度配色到出片才发现字幕看不清；② 填写的偏好字体若本机未安装，渲染期静默回退导致预览与成片不一致；③ 无法为个别高潮/转折幕设置局部风格覆盖；④ 下游剪辑、字幕与渲染路径尚未 100% 消费规划书令牌。

#### 1.2 后端规格
1. **字体可用性检测与回退接口（基于既有 `clipwright/services/fontconfig.py`）**：
   - 新增 `FontConfig.resolve_with_fallback(font_name: str) -> dict`：返回 `{requested, available: bool, resolved_name, resolved_path, fallback_used: bool}`；
   - 新增 `GET /api/requirements/fonts/check?names=Noto+Sans+SC,Source+Han+Sans`（或复用 `/api/fonts` 扩展批量检测端点），供规划书生成与前端实时校验。
2. **WCAG 2.1 对比度校验纯函数（`clipwright/schema/requirements.py`）**：
   - 计算 `caption_text` 对 `surface`（以及 `primary` 对 `surface`）的相对亮度比值 `contrast_ratio`；
   - 在 `VisualDirection` 校验/返回元数据中附 `contrast_warnings: list[dict]`（普通字 < 4.5:1 或大字 < 3.0:1 时输出可读告警，**不阻断保存但显式警示**）。
3. **多层视觉令牌继承链与单幕覆盖（`scene.style_override`）**：
   - 打通统一继承解析函数 `resolve_visual_direction(category, persona, brief_prefs, plan, scene_id=None)`，优先级明确为：**内置默认 < Category 默认风格（预留 `#11` Type Bundle 接入口） < Persona 风格偏好 < 需求对话提取偏好 < 规划书 `visual_direction` < 单幕 `scene.style_override`**；
   - `ProductionPlan.scenes[]` 每项支持可选 `style_override: dict[str, Any]`（字段为 `VisualDirection` 的子集，如仅覆盖 `accent` 色或 `motion_intensity`）；
   - `PATCH /api/requirements/{session_id}/plan` 的 `scene_patches` 支持读写 `style_override`，下游统一通过 `resolve_visual_direction()` 取最终有效令牌。
4. **下游全链路强制消费**：
   - `animation_agent.py`（两阶段与单步路径）、`subtitle` 样式装配（#1）与 `render.py` 烧录/背景/标题默认参数均通过 `resolve_visual_direction()` 读取配色、字体、描边与响度目标；老规划书无 `visual_direction` 时保持原默认值完全兼容。

#### 1.3 前端规格
1. **增强 `ReviewPanel.tsx` 的视觉总纲卡片**：
   - 实时计算并展示主色/字幕色对背景色的 **WCAG 对比度徽标**（AA 通过 / 对比度偏低警示）；
   - 标题字体与字幕字体选择器旁显示实时字体样例条，调用字体检测接口，本机缺失时标注「未安装，将回退为 `<fallback>`」；
2. **单幕覆盖徽标与微调**：
   - 在 `PlanReviewPanel.tsx` 分幕列表中，若某幕存在 `style_override`，展示紧凑「风格覆盖」差异角标，支持展开微调该幕强调色/动效强度并随 `PATCH /plan` 保存；
   - 所有后端文本与字体名均过 `asText()`（不变量 #13）。

#### 1.4 验收标准
- 低对比度配色（如 `#222222` 字配 `#0E101A` 底）在接口与前端均明确提示 WCAG 告警；
- 本机缺失字体能准确返回 `fallback_used=true` 并在前端标注回退字体名；
- 设置某幕 `style_override` 后，仅该幕动画/字幕使用覆盖令牌，其余幕沿用全局令牌，老规划书零破坏。

---

### 模块 2（#7）：Subagent 权限矩阵、血缘树与级联取消加固

#### 2.1 痛点与目标
通用 Subagent 复活引擎与按幕并发已上线，但：① 6 个阶段 Subagent 的可用工具仍靠分散配置，缺乏集中权限矩阵与防越权硬拦截；② 子配额（`max_rounds` / `max_calls` / `budget_usd`）尚未从主任务自动切分下发；③ 前端尚未按 `parent_run_id` / `scene_id` 呈现父子血缘树；④ 并发 5+ 子协程在父任务被取消时的 100% 级联终止缺少硬压测门禁。

#### 2.2 后端规格
1. **新建 `clipwright/services/subagent_capability.py`**：
   - 为 `structure / material / edit / animation / audio / quality / research / scene` 8 类角色声明统一能力策略：
     - `required_capabilities`: 必选语义能力（缺则显式上报 `needs` 或降级）；
     - `optional_capabilities`: 可选增强能力；
     - `forbidden_tools`: 硬禁止工具清单（如禁止任何 Subagent 调用终结主任务工具、禁止绕过执行网关直调 `dangerous` 档工具、禁止复活时扩大原 `tools` 白名单）。
   - **严格遵守不变量 #12**：只基于工具自身声明的 `capability` 与 `permission_tier` 校验，`capability_matrix.TIER_MAP` 必须保持为空。
2. **血缘与子配额自动切分（`clipwright/schema/run.py`、`agent_run.py`、`scene_subagent.py`）**：
   - `RunSpec` / `AgentResult` / `SubagentSessionMeta` 补齐 `parent_run_id: str = ""`、`team_id: str = ""`、`quota: dict[str, Any]`（`max_rounds` / `max_calls` / `budget_usd`）；
   - 批量派发 `N` 个子 Agent 时，按主任务剩余可用预算（排除 quality escrow 冻结额，遵守不变量 #21）自动均分/按权重分配子配额，账单仍仅在单点累加，绝不双计。
3. **级联取消注册表（`agent_kernel.py` + `agent_run.py` + `scene_subagent.py`）**：
   - 按 `task_id` 登记全部运行中与复活中的子 `asyncio.Task` 句柄；
   - 当主任务触发 `kernel.cancel()` 或用户点击「停止」（不变量 #20）时，同步向所有活跃子协程发送 `cancel()` 并等待收敛（超时强制标记 `cancelled`），写回 `subagent_session` 状态为 `cancelled` 且广播 `subagent_state_change`。

#### 2.3 前端规格
1. **父子血缘树与配额明细（`src/features/task/TaskRuns.tsx` & `CopilotSubagentTab.tsx`）**：
   - 支持按 `parent_run_id` / `team_id` / `scene_id` 缩进展示父子派发层级；
   - 每行清晰展示该子 Agent 的轮次、工具调用数、费用占比及逐字段 `needs[]` 缺键提示（过 `asText()`）。

#### 2.4 验收标准
- 子 Agent 试图调用 `forbidden_tools` 或复活时提权被硬拒绝并记审计日志；
- 单测模拟并发运行 6 个子协程（含 `stage` + `scene` + 复活任务），触发主任务取消后 100% 子协程在 1s 内终止且状态落盘 `cancelled`，无孤儿任务泄露；
- 主任务账单与各子 Agent 账单汇总严格一致，零双计。

---

### 模块 3（#3）：Harness 三轨错误分流、分幕一键续跑与 Golden 评测报表

#### 3.1 痛点与目标
目前 `agent_loop` 与 `agent_kernel` 已有软着陆与 `scene_status[]` 收口快照，但：① 不同错误类型（429 限流、模型输出 JSON 格式错、缺素材硬阻断）仍缺乏清晰的三轨自动处置；② `reports/agent-closeout.json` 中的 `scene_status[]` 尚未在前端 `TaskFinishSummary` 呈现为可操作的一键续跑入口；③ `golden_harness.py` 仅能对比单时间线基础指标，尚不能统计任务完成率、`capped` 占比、无效轮次与多幕团队回归对比。

#### 3.2 后端规格
1. **错误三轨精细分流（`clipwright/services/agent_loop.py`）**：
   - **轨道 A（瞬态外部错误）**：HTTP 429 / 502 / 503 / 连接超时 → 指数退避重试（默认最多 3 次，带抖动，不计入 `blocker_streak`）；
   - **轨道 B（模型结构化输出/参数 Schema 错误）**：工具入参校验失败或 JSON 解析失败 → 自动附加精简 schema 错因提示做 **最多 1 次就地纠偏**，避免无意义消耗多轮；
   - **轨道 C（硬阻断错误）**：权限拒签、缺失上游必选资产、不可恢复工具错误 → 计算稳定 `blocker_fingerprint`，连续 3 轮同指纹进入 `blocked` 并填 `blocked_reason`（不变量 #21）。
2. **续跑自动跳过已完成幕（`agent_kernel.py` + `scene_subagent.py`）**：
   - 续跑任务初始化时读取上一轮 `reports/agent-closeout.json` 的 `scene_status[]`；
   - `delegate_scene_batch` 新增 `skip_completed_scenes: bool = True`：默认自动跳过上一轮已 `done` 且未收到用户新修改意见/批注的幕，并在事件流明确播报「已继承复用 N 幕，仅重做 M 幕」。
3. **Golden Harness 升级（`clipwright/services/golden_harness.py` & `golden_runs.py`）**：
   - 扩展 `TopicRun` 与 `HarnessReport` 指标集：增加 `terminal_reason`、`is_capped`、`turns`、`invalid_turns`（参数错/空转轮次）、`tool_failure_rate`、`cost_usd`、`first_pass_qa_rate`、`scene_count`；
   - 支持分类型（知识/Vlog/评测/鬼畜）与多幕团队录制回放，新增 `--compare <prev_report.json>` 参数输出 Markdown A/B 对比表（完成率、`capped` 占比、无效轮次变化、首轮过检率变化），绝不自动篡改基线。

#### 3.3 前端规格
1. **分幕收口与一键续跑（`src/features/task/TaskFinishSummary.tsx`）**：
   - 读取任务收口报告或终态详情中的 `scene_status[]`，当任务为 `capped` / `failed` / `cancelled` 且存在未完成幕时，分列「已完成幕（已保留缓存）」与「待续跑幕」胶囊列表；
   - 提供「继续制作剩余 N 幕」按钮，点击后预填/发起续跑对话指令（遵循不变量 #14，新建续跑任务并继承上下文与黑板）。

#### 3.4 验收标准
- 三轨错误分流单测全覆盖：429 自动退避成功不记 blocker、Schema 错自动纠偏 1 次即过、同指纹硬阻断 3 轮精准转 `blocked`；
- 续跑场景下已 `done` 幕 100% 跳过不重复执行；
- `python -m clipwright.services.golden_harness --compare ...` 可离线一键跑通并输出完整 Markdown 对比报表。

---

### 模块 4（#2）：需求前置只读探测与跨幕素材去重共享池

#### 4.1 痛点与目标
需求 Agent 写规划书时容易「闭门造车」，等开工才发现本地工作区缺关键素材；同时 N 个幕 Subagent 并发搜素材时，不同幕可能选中同一段视频/图片，造成成片画面重复。

#### 4.2 后端规格
1. **需求前置只读探测（`clipwright/agents/requirements_agent.py` & `requirements_service.py`）**：
   - 在生成正式 `ProductionPlan` 前，若存在关联工作区或参考主题，允许需求阶段发起一次**受限只读探测**（仅允许 `read` 档工具：扫描工作区 `materials/` 清单 + 可选调用已安装的只读查证/素材检索能力，严禁写文件与外泄凭据）；
   - 将探测到的「已有可用素材清单 + 明显素材缺口」写入规划书上下文与简报摘要，避免空盘规划。
2. **跨幕已用素材去重池（`clipwright/services/scene_subagent.py` + `task_blackboard.py`）**：
   - 在任务黑板维护线程/协程安全的 `used_asset_pool: dict[str, str]`（`asset_id / sha256 -> claimed_by_scene_id`），由单一 `asyncio.Lock` 保护原子认领（`claim_asset(task_id, scene_id, asset_key)`）；
   - 当某幕 Subagent 候选素材命中已被其他幕认领的 `asset_key` 时，自动降权或顺延取次优候选（仅在用户显式指定同图复用或全局无替代素材时允许复用并记 `warning`）。

#### 4.3 验收标准
- 工作区预置本地素材时，规划书生成能准确引用已有素材并列出缺口；
- 8 幕并发执行场景下，候选池充足时不同幕零重复认领同一素材，竞争认领并发锁无竞态脏写。

---

### 模块 5（#12）：两阶段动画默认化、双角色独立选模与多动画插件对齐

#### 5.1 痛点与目标
M4 已交付 `two_stage.py` 编排器与 `plugins/mg_animations/` 默认实现，但：① `animation_agent.py` 主执行路径尚未默认走两阶段；② Provider 角色配置尚未支持为「动画规划（强审美/推理）」和「动画代码生成（强结构化/代码）」分别绑模；③ `plugins/text_motion_llm/` 尚未对齐两阶段语义能力。

#### 5.2 后端规格
1. **Provider 双角色扩展（`clipwright/services/provider_sources.py` & `clipwright/api/providers.py`）**：
   - `ROLES` 与 `role_kinds` 新增 `"animation_planner": "llm"` 与 `"animation_codegen": "llm"`；
   - 解析顺序：若用户绑定了专用角色则使用对应源与模型；未绑定时**自动无缝回退到 `"main"` 角色**，存量用户零配置即可正常使用。
2. **`animation_agent.py` 主路径切换两阶段（保留开关）**：
   - 新增配置开关 `animation_two_stage_enabled: bool = True`（默认开启，可设为 `False` 切回旧单步路径供 Golden Harness A/B 对比）；
   - 主路径对 MG / 逻辑图解镜头统一经 `run_two_stage_animation()` 执行：Stage A 调用 `animation_planner` 角色 + `animation_plan` 能力产出 `plan.json` / `prompt.md`，Stage B 调用 `animation_codegen` 角色 + `animation_codegen` 能力产出结构化 `mg_def`，并强制过安全门禁与 `visual_judge` 局部修复闭环（不重跑 Stage A）。
3. **动画插件生态对齐（`plugins/text_motion_llm/`）**：
   - 在 `plugins/text_motion_llm/` 中声明并实现面向文字动效的 `animation_plan` / `animation_codegen` 语义能力包装（保留原有文字动效贡献不破坏；注：`plugins/pv_engine/` 当前为空目录，待其实际实现后再按同一契约接入）。

#### 5.3 前端规格
1. **Provider 角色绑定零硬编码自动呈现（`ProvidersPage.tsx`）**：
   - 依托 `GET /api/providers/available` 下发的 `role_kinds`，在 LLM 角色分配区自动展示「动画规划（`animation_planner`）」与「动画代码生成（`animation_codegen`）」两个可选绑定槽（未绑定时提示「默认跟随主模型」），补齐对应 i18n 键（遵循不变量 #24）。

#### 5.4 验收标准
- `ProvidersPage` 可独立为 `animation_planner` 与 `animation_codegen` 绑定不同模型并持久化；未绑定时自动回落 `main`；
- `animation_agent` 默认执行两阶段并产出 `plan.json` + `prompt.md` + 安全校验通过的 `mg_def`；关闭开关可切回单步路径做 A/B 对比；
- `PluginLoader` 正常加载 `plugins/text_motion_llm` 新增能力贡献。

---

### 模块 6（#5）：Copilot `@引用`、快捷指令模板与 UI 视觉精修

#### 6.1 痛点与目标
用户在对话输入栏想指代某一幕、某个片段或整条字幕轨时，仍需靠纯文字描述（容易产生歧义）；空态缺乏开箱即用的高频剪辑指令引导；同时历史巡检遗留了亮色主题按钮对比度与窄栏切换条折行问题。

#### 6.2 前端规格
1. **输入栏 `@` 显式上下文引用（`src/features/agent/ComposerBar.tsx` & `selectionSnapshot.ts`）**：
   - 在输入栏键入 `@` 时，通过 `AnchoredPortal` 弹出紧凑候选项菜单，聚合当前时间线的三大类实体：
     - `@幕`（来自 `timeline.scenes[]`，如 `@A04 牢大冰红茶`）；
     - `@片段`（当前选中或可见轨道关键片段）；
     - `@轨道`（如 `@字幕轨`、`@人声轨`、`@BGM轨`）。
   - 支持键盘 `↑ / ↓ / Enter / Esc` 选择；选中后在上下文胶囊行新增可删除引用芯片，发送时将结构化 `context_refs[]`（`{kind, id, label}`）随对话/编辑请求透传至后端 `context_loader`。
2. **上下文感知快捷指令模板**：
   - 在对话空态及输入栏折叠快捷菜单中，依据当前会话与时间线状态动态展示 3–4 条一键建议（如：无时间线时→「帮我规划 3 分钟科普脚本」；有字幕轨时→「检查并统一全片字幕样式」；有幕结构时→「优化开场前 5 秒留存」）。
3. **视觉与窄栏精修**：
   - 修复亮色主题下主操作按钮（`primary`）与危险按钮（`error`）文字/背景对比度（满足 WCAG AA ≥ 4.5:1）；
   - `CopilotTaskRunTab.tsx` 窄栏视图切换条统一加 `whitespace-nowrap shrink-0`，防止 320px 窄栏下文字竖排折行；
   - 折叠态下的审批/提问卡片增加精准数字角标，点击直接滚动聚焦对应待处理卡片。
4. **性能红线守卫**：
   - `@引用` 候选仅在 `@` 弹层打开时懒计算，绝不破坏 `useEditorAiBadge.perf.test.tsx` 的 0 额外重绘基线。

#### 6.3 后端配合
- `ChatRequest` / `chat_stream` 增加可选 `context_refs: list[dict[str, Any]]`（兼容已有字段），`context_loader.py` 将用户显式 `@引用` 的幕/片段/轨道解析为高优先级上下文区块。

#### 6.4 验收标准
- 输入 `@` 可搜索并选中幕/片段/轨道，发送后后端 `context_loader` 准确收到对应 `scene_id`/`clip_id`/`track_id`；
- 320px 窄栏与暗/亮双主题下无折行、无低对比度按钮；`useEditorAiBadge.perf.test.tsx` 保持全绿。

---

### 模块 7（#1）：字幕核心彻底插件化与前端能力驱动入口

#### 7.1 痛点与目标
M3 已完成词级时间戳与 `plugins/subtitle_align/`，但现有的 SRT/VTT/ASS 编解码、断句与渲染烧录仍硬编码在核心层（`services/subtitle.py`、`render.py`）；前端字幕按钮也仍为硬编码入口，且 `CreatePage` 03 步骤仍保留过渡期内置配音/字幕兜底块。

#### 7.2 后端规格
1. **新建默认内置插件 `plugins/subtitle_builtin/`（Contribution v2）**：
   - 将现有 `services/subtitle.py` 中的核心实现封装为标准能力工具贡献：
     - `subtitle_import` / `subtitle_export`（SRT / VTT / ASS / JSON 编解码）；
     - `subtitle_segment`（文稿标点断句与基础对齐）；
     - `subtitle_style`（标准 ASS 样式与烧录滤镜生成，消费规划书 `visual_direction` 配色/字体）。
   - `clipwright/services/subtitle.py` 保留薄门面与中立数据契约（`DEFAULT_CAPTION_STYLE` / `SubtitleSegment` / 兼容函数签名），内部优先经 `capabilities.resolve(...)` 委派给当前最高优先级插件，保证第三方字幕插件（如卡拉 OK 逐词动效、双语排版）只需声明更高 `capability_priority` 即可无侵入热接管。
   - **缺失优雅降级（不变量 #12/#19）**：禁用/卸载 `subtitle_builtin` 后，核心剪辑与无字幕导出链路不崩溃；调用字幕能力返回 `ToolStatus.NOT_FOUND` 与可读安装/启用引导，不抛未捕获异常。
2. **`render.py` 字幕烧录插件钩子**：
   - 渲染器在烧录字幕前调用 `subtitle_style` 能力生成 ASS 文本或叠层滤镜；能力缺失时记录降级条目并跳过字幕烧录（继续输出干净视频轨）。

#### 7.3 前端规格
1. **能力驱动的字幕入口（`EditorToolbar.tsx`、`SubtitleToolsPage.tsx`、`CreatePage.tsx`）**：
   - 复用后端既有 `GET /api/plugin/capabilities`，封装轻量 hook `useSubtitleCapabilities()`（带缓存并监听插件启停失效广播）；
   - 转写（`subtitle_transcribe`）、纠错对轴（`subtitle_align`）、翻译（`subtitle_translate`）、导入导出（`subtitle_import/export`）、样式烧录（`subtitle_style`）均按能力动态呈现；能力缺失时按钮展示禁用态与「前往插件管理启用」引导，杜绝死按钮 404/500。
2. **字幕操作区插件插槽接入（不变量 #25）**：
   - 在 `TextStyleSection.tsx`（复用既有 `props.section` 按 `clipKind === 'caption'` 过滤）与 `EditorToolbar.tsx`（`FileMediaMenu` 字幕分区复用 `editor.toolbar` 字幕分组）开放声明式插件动作渲染，允许第三方字幕插件挂载「一键双语翻译」「花字模板」等受控动作（宿主统一执行时间线写回与撤销栈记录）；
   - 注：`SubtitleBatchPanel` 专属插槽随未开始的 `#8` 字幕批量工作台一并落地，不在此重复造空壳。
3. **收口 `CreatePage` / `DubStep` 过渡期兜底块（不变量 #25）**：
   - 当 `create.dub` 槽位已有插件贡献时完全由插件承载；无插件贡献时展示清晰的「配音与字幕插件未启用 → 前往插件管理」引导卡，清理原硬编码过渡期配音表单（保留测试验证门禁）。

#### 7.4 验收标准
- 禁用 `subtitle_builtin` 后运行端到端剪辑/导出测试无未捕获异常，前端准确提示能力未启用且无 404/500 死按钮；
- 注册更高优先级的 Mock 第三方 `subtitle_style` 插件可热接管 `render.py` 字幕样式输出，无需修改 Engine 源码；
- 全部现有字幕单测保持通过。

---

### 模块 8（#6）：既有 7 个 Agent 提示词模块化瘦身与四层来源可视化

#### 8.1 痛点与目标
`clipwright/prompts/` 已集中存放 26+ 常量，但既有 7 个 Agent 的历史提示词存在跨文件规则重复、指令冗长甚至局部表述冲突问题；同时缺少全量 Prompt Builder 的运行时捕获快照测试，前端也尚未将 `/api/plugin/prompt-symbols` 升级为清晰的四层覆盖来源链可视化面板。

#### 8.2 后端规格
1. **既有 7 个 Agent 提示词模块化重构（`clipwright/prompts/agents.py`、`loop.py`、`material.py`、`mg.py`）**：
   - 抽取共享规范段（输入契约、语义能力调用原则、单字段 `needs` 回报格式、`visual_direction` 令牌消费规范、禁止事项），消除 7 个 Agent 间重复冗长段落，在保持所有导出符号名与占位符兼容的前提下，系统提示总字符数精简 ≥ 20% 且消除指令冲突；
   - **严格遵守不变量 #23**：仅放文本与纯函数 builder，不读配置、不做 I/O；覆盖顺序恒为 `prompts` < Category < Persona < Skill < 插件。
2. **增强 `GET /api/plugin/prompt-symbols` 响应元数据（`clipwright/api/plugin.py` & `prompt_overrides.py`）**：
   - 为每个符号补充 `layers: [{layer: "builtin"|"category"|"persona"|"skill"|"plugin", source_id, active: bool, chars: int}]` 与 `wired: bool` 生效标志，便于前后端核查「当前到底哪一层生效」。
3. **全量运行时捕获快照测试 + Golden A/B 门禁**：
   - 新增 `tests/test_prompts_runtime_capture.py`：stub `LLMService.ask` / `structured_output`，验证每个 Agent / Builder 实际发出的 prompt 具备所有必需段、占位符零残留、且插件覆盖同名符号时实时生效；
   - 接入模块 3 的 `golden_harness --compare` 验证重构后无效工具调用率与 JSON 失败率不劣化且有改善。

#### 8.3 前端规格
1. **升级提示词来源调试面板（`src/features/settings/PluginsPanel.tsx`）**：
   - 消费增强后的 `/api/plugin/prompt-symbols`，以表格 + 展开抽屉展示每个提示词符号的四层覆盖链徽标（默认 / 类型 / 人格 / 插件）、当前生效层、`wired` 状态与只读文本预览（全部经 `asText()`，同步 i18n）。

#### 8.4 验收标准
- 零内联长提示词回流到 `agents/*.py` 业务逻辑中；
- 全量运行时捕获快照测试 100% 通过，Golden Harness 回归对比无劣化；
- 前端插件管理页可直观排查任意提示词符号的四层覆盖来源与 `wired` 生效状态。

---

## 四、分阶段实施里程碑（R1–R4）

| 里程碑 | 包含模块 | 核心交付 | 前置依赖 | 验收门禁 |
|---|---|---|---|---|
| **R1 · 内核与编排加固（P0）** | **#7** Subagent 权限矩阵与级联取消<br>**#3** Harness 三轨分流 + 分幕续跑 + Golden 报表 | `subagent_capability.py`、级联取消压测、三轨重试分流、`golden_harness --compare`、`TaskRuns` 血缘树、`TaskFinishSummary` 分幕一键续跑 | 无 | 并发 6 子协程取消 100% 终止单测 + Golden 离线报表跑通 + 前端 `vitest` |
| **R2 · 规划令牌与团队质量闭环（P0/P1）** | **#10** WCAG/字体探测/`style_override`/全链路消费<br>**#2** 需求前置只读探测 + 跨幕素材去重池 | `FontConfig` 回退校验、WCAG 告警、单幕覆盖编辑、只读前置探测、`used_asset_pool` 并发去重 | R1 | 字体回退/WCAG/单幕覆盖单测 + 8 幕并发零重复认领单测 |
| **R3 · 两阶段动画默认化与字幕插件化（P1）** | **#12** 两阶段切默认 + 双角色绑模 + `text_motion_llm` 对齐<br>**#1** `plugins/subtitle_builtin/` + 渲染钩子 + 前端能力驱动入口 | `animation_planner`/`animation_codegen` 角色、`animation_agent` 默认两阶段、`subtitle_builtin` 插件、前端 `useSubtitleCapabilities` 与 `CreatePage` 收口 | R2 | 双角色回落单测 + 卸载 `subtitle_builtin` 零崩溃单测 + `PluginLoader` 全量加载测试 |
| **R4 · 提示词精修与 Copilot 体验收官（P1）** | **#6** 7 个 Agent 提示词瘦身 + 运行时快照 + 四层来源面板<br>**#5** `@引用` + 快捷指令 + 亮色/窄栏精修 | 模块化提示词 + `test_prompts_runtime_capture.py` + `PluginsPanel` 覆盖链视图 + `ComposerBar` `@引用` + UI 精修 | R1–R3 | Golden A/B 无劣化 + `useEditorAiBadge.perf.test.tsx` 0 额外重绘 + 全量 `typecheck`/`check:i18n`/`build`/`pytest`/`ruff` |

---

## 五、全量不变量与质量门禁清单

1. **后端门禁（`Clipwright_Enigine`）**：
   - `pytest`（新增 R1–R4 全套单测 + 既有 M1–M4 25 条用例全绿）；
   - `ruff check --select E9,F63,F7,F82 clipwright plugins/<touched> tests/` 0 errors；
   - `capability_matrix.TIER_MAP` 必须保持为空（不变量 #12）；
   - 卸载任意可选插件（`subtitle_builtin` / `subtitle_align` / `visual_judge` / `sfx_spotter` / `bgm_library`）主流程不崩溃且清晰降级（不变量 #19）。
2. **前端门禁（`Clipweight_Client`）**：
   - `npm run typecheck`（`tsc --noEmit`）0 errors；
   - `npm run check:i18n` 中英文 100% 对齐；
   - `npx vitest run`（含 `useEditorAiBadge.perf.test.tsx` 性能红线与 `slots.test.ts` 契约单测）全绿；
   - `npm run build`（`tsc -b && vite build`）通过；
   - 所有后端/模型/插件渲染字段严格经 `asText()` / `textList()`（不变量 #13），严禁原始 HTML/脚本注入主文档（不变量 #22）。

# ClipWright Harness 引擎与成熟工作流全面收口 Coding Plan（R1–R4）

- **文档日期**：2026-12-10
- **所属分支**：`ref/zam_harness_engine_refined`（基于 `origin/main` `b1b3953` 与 `origin/master` `6f554ad`）
- **上位 PRD**：[harness-engine-closeout-prd-2026-12-10.md](harness-engine-closeout-prd-2026-12-10.md)
- **适用仓库**：后端 `Clipwright_Enigine`（Python 3.12 + FastAPI + Pydantic v2 + FFmpeg）+ 前端 `Clipweight_Client`（React 19 + TS + Zustand + Vitest）
- **覆盖范围**：Future Plan §六 B「主干已落地，仍需收口的剩余项（8 项）」全量闭环（`#7`、`#3`、`#10`、`#2`、`#12`、`#1`、`#6`、`#5`）
- **编码原则**：**契约先行 → 严守 Engine/Plugin 边界 → 单测与性能红线先行 → 逐里程碑门禁放行**。

---

## 一、总体依赖拓扑与执行策略

```mermaid
flowchart LR
    subgraph R1["R1 (P0 · 内核与编排加固：#7 + #3)"]
        R1BE1["R1-BE-1\nsubagent_capability.py\n血缘/配额切分 & 级联取消"]
        R1BE2["R1-BE-2\nagent_loop 三轨分流\n分幕跳过 & Golden --compare"]
        R1FE1["R1-FE-1\nTaskRuns 血缘树\nTaskFinishSummary 一键续跑"]
        R1BE1 --> R1BE2
        R1BE1 --> R1FE1
        R1BE2 --> R1FE1
    end

    subgraph R2["R2 (P0/P1 · 规划令牌与团队质量：#10 + #2)"]
        R2BE1["R2-BE-1\nFontConfig 回退 & WCAG\n6层视觉继承 & style_override"]
        R2BE2["R2-BE-2\n需求前置只读探测\n黑板跨幕 used_asset_pool"]
        R2FE1["R2-FE-1\nReviewPanel WCAG/字体校验\nPlanReviewPanel 单幕覆盖"]
        R2BE1 --> R2FE1
    end

    subgraph R3["R3 (P1 · 两阶段动画默认化与字幕插件化：#12 + #1)"]
        R3BE1["R3-BE-1\n双角色绑模 & 两阶段切默认\ntext_motion_llm 对齐"]
        R3BE2["R3-BE-2\nplugins/subtitle_builtin\nrender.py 钩子 & 优雅降级"]
        R3FE1["R3-FE-1\nProvidersPage 双角色槽\nuseSubtitleCapabilities & 插槽\n清理 DubStep 兜底"]
        R3BE1 --> R3FE1
        R3BE2 --> R3FE1
    end

    subgraph R4["R4 (P1 · 提示词精修与 Copilot 体验收官：#6 + #5)"]
        R4BE1["R4-BE-1\n7 Agent 提示词瘦身\n四层来源元数据 & 快照测试\nChatRequest context_refs"]
        R4FE1["R4-FE-1\nPluginsPanel 四层覆盖视图\nComposerBar @引用/快捷模板\n亮色对比度与窄栏精修"]
        R4BE1 --> R4FE1
    end

    R1 --> R2 --> R3 --> R4
```

### 分支与合入策略
- 当前前后端均在 `ref/zam_harness_engine_refined` 上按里程碑递进提交（`R1` → `R2` → `R3` → `R4`）；
- 每个里程碑完成后立即执行当期后端 `pytest` + `ruff` 与前端 `typecheck` + `check:i18n` + `vitest` + `build` 门禁，全部全绿后再进入下一里程碑；
- 最终按完整增量提单 PR（后端 `ref/zam_harness_engine_refined` → `main`，前端 `ref/zam_harness_engine_refined` → `master`）。

---

## 二、R1 Coding Plan（P0 · Subagent 权限矩阵/级联取消 `#7` + Harness 三轨分流/Golden `#3`）

> **R1 目标**：筑牢多 Agent 编排与运行态稳定性底座——杜绝子 Agent 越权与父中止孤儿协程泄露，建立三轨错误自动恢复、分幕一键续跑与离线 Golden 回归对比能力。

### R1-BE-1：Subagent 能力矩阵、父子血缘/配额切分与级联取消注册表（`#7`）
- **新建 / 修改文件（后端 `Clipwright_Enigine`）**：
  - `[新建] clipwright/services/subagent_capability.py`：
    - 定义 `RoleCapabilityPolicy(role, required_capabilities, optional_capabilities, forbidden_tools, max_permission_tier)` 与集中策略表 `ROLE_POLICIES`，覆盖全部 8 类角色：`structure`、`material`、`edit`、`animation`、`audio`、`quality`、`research`、`scene`；
    - 实现 `resolve_allowed_tools(role, tool_registry, requested_tools=None) -> ToolFilterResult`：仅基于工具自声明的 `capability` / `permission_tier` 校验，**严守不变量 #12（`capability_matrix.TIER_MAP` 必须保持为空）**；
    - 实现 `assert_tool_permitted(role, tool_name, initial_whitelist=None)`：硬拦截 `forbidden_tools`（如 `finish_task`、绕过网关的 `dangerous` 工具）及复活期企图扩大原 `tools` 白名单的提权行为，记录审计事件并返回可读拒绝原因。
  - `[修改] clipwright/schema/run.py`：
    - `RunSpec`、`AgentResult` 与 `SubagentSessionMeta` 补齐：`parent_run_id: str = ""`、`team_id: str = ""`、`quota: dict[str, Any] = Field(default_factory=dict)`（键：`max_rounds`、`max_calls`、`budget_usd`），老数据反序列化零破坏。
  - `[修改] clipwright/services/agent_run.py` & `clipwright/services/scene_subagent.py`：
    - 派发单个或批量 `N` 个子 Agent 时调用 `allocate_child_quotas(parent_remaining_budget, escrow_reserved, count, weights=None)`：从主任务剩余预算中**扣除 quality escrow 冻结额（不变量 #21）**后均分/加权分配子 `quota`，计费仍只在 `_on_tool_call` 单点累加（绝不双计）；
    - 在执行与 `send_message` 复活入口接入 `subagent_capability.assert_tool_permitted(...)`，确保复活子会话仅能使用创建时锁定的工具子集；
    - 维护模块级协程注册表 `_ACTIVE_CHILD_TASKS: dict[str, set[asyncio.Task]]`（按 `task_id` 索引，受锁保护），子协程起跑登记、结束 `finally` 移除，支持 `cancel_children(task_id, timeout_sec=1.0) -> list[str]`：同步调用 `task.cancel()`、等待收敛、将对应 `subagent_session` 状态落盘为 `cancelled` 并广播 `subagent_state_change` SSE 事件。
  - `[修改] clipwright/services/agent_kernel.py`：
    - 在 `kernel.cancel()` 与 `RequirementsService.stop_task()`（不变量 #20）触发路径中调用 `cancel_children(task_id)`，保证父任务终止时全部在跑 stage/scene/复活子协程同步级联终止。
- **单测**：`tests/test_r1_subagent_capability_and_cancel.py`
  - 校验 8 类角色策略矩阵与 `TIER_MAP == {}`；
  - 校验 `forbidden_tools` 与复活提权被硬拦截；
  - 模拟 6 个并发子协程（2 stage + 3 scene + 1 复活会话），触发 `kernel.cancel()` 后 100% 在 1s 内终止、无孤儿任务、状态全部落盘 `cancelled`；
  - 校验子配额切分排除 quality escrow 且总费用零双计。

### R1-BE-2：Harness 三轨错误分流、分幕续跑自动跳过与 Golden Harness 对比报表（`#3`）
- **修改文件（后端 `Clipwright_Enigine`）**：
  - `[修改] clipwright/services/agent_loop.py`：
    - 新增错误分类器 `_classify_loop_error(exc_or_result) -> Literal["transient", "schema", "hard_blocker"]` 与稳定指纹函数 `_blocker_fingerprint(err)`：
      - **轨道 A（`transient`）**：HTTP 429 / 502 / 503 / 连接超时 / 上游限流 → 指数退避重试（默认 `max_retries=3`，带抖动，**不递增 `blocker_streak`**）；
      - **轨道 B（`schema`）**：JSON 解析失败 / Pydantic `ValidationError` / 工具入参校验失败 → 附加精简错误字段提示做**最多 1 次就地纠偏**，纠偏通过直接继续，不白白消耗多轮；
      - **轨道 C（`hard_blocker`）**：权限拒签 / 必选上游资产缺失 / 不可恢复失败 → 计算稳定 `blocker_fingerprint`，同指纹连续 3 轮精准转 `blocked` 并写 `blocked_reason`（不变量 #21）；
    - 在统计指标中累计 `invalid_turns`（参数错/空转轮次）与 `tool_failure_rate` 供收口报告与 Golden 评测读取。
  - `[修改] clipwright/services/agent_kernel.py` & `clipwright/services/scene_subagent.py`：
    - 续跑初始化（`seed_blackboard(prev, new)` 后）读取上一轮 `reports/agent-closeout.json` 的 `scene_status[]`；
    - `delegate_scene_batch` 新增参数 `skip_completed_scenes: bool = True`：若某幕上一轮状态为 `done` 且本轮无针对该幕的新增用户修改意见/批注，则直接复用已有分幕缓存产物并跳过派发，通过事件流播报「已继承复用 N 幕，仅重做 M 幕」。
  - `[修改] clipwright/services/golden_harness.py` & `clipwright/services/golden_runs.py`：
    - 扩展 `TopicRun` / `HarnessReport` 字段：`terminal_reason`、`is_capped`、`turns`、`invalid_turns`、`tool_failure_rate`、`cost_usd`、`first_pass_qa_rate`、`scene_count`、`category`；
    - 新增 `compare_reports(prev_report, curr_report) -> str`（输出 Markdown A/B 对比表：完成率、`capped` 占比、平均轮次、无效轮次、首轮过检率、费用变化），CLI 支持 `--compare <prev_report.json>`（只读比较，绝不自动覆盖基线文件）。
- **单测**：`tests/test_r1_harness_retry_and_golden.py`
  - 模拟 429 两次后成功 → 重试通过且 `blocker_streak == 0`；
  - 模拟工具参数 Schema 错 → 就地纠偏 1 次即过；
  - 模拟同指纹硬阻断 3 轮 → 精准进入 `blocked` 且 `blocked_reason` 非空；
  - 模拟 4 幕任务 2 幕已 `done` 后续跑 → 自动跳过已完成 2 幕、仅执行剩余 2 幕；
  - 离线跑通 `golden_harness --compare` 并断言 Markdown 对比表包含全部关键指标列。

### R1-FE-1：前端父子血缘树、配额明细与分幕一键续跑卡（`#7` + `#3`）
- **修改文件（前端 `Clipweight_Client`）**：
  - `[修改] src/types/task.ts`：
    - 为 `AgentRunItem` / `SubagentSessionItem` 增加 `parent_run_id?: string`、`team_id?: string`、`quota?: { max_rounds?: number; max_calls?: number; budget_usd?: number }`；
    - 为 `TaskFinish` / `CloseoutReport` 增加 `scene_status?: Array<{ scene_id: string; title?: string; status: string; cached?: boolean; reason?: string }>`。
  - `[修改] src/features/task/TaskRuns.tsx` & `src/features/copilot/CopilotSubagentTab.tsx`：
    - 构建纯函数 `buildRunLineageTree(runs)`，按 `parent_run_id` / `team_id` / `scene_id` 缩进展示父子派发层级；
    - 每行显示轮次、工具调用数、费用与配额占比条，以及逐字段 `needs[]` 缺键标签（全部字段经 `asText()` / `textList()`，严守不变量 #13）。
  - `[修改] src/features/task/TaskFinishSummary.tsx`：
    - 读取 `finish.scene_status`（或终态收口摘要），当任务处于 `capped` / `failed` / `cancelled` 且存在未完成幕时，分列「已完成幕（已保留缓存）」与「待续跑幕」胶囊组；
    - 渲染「继续制作剩余 N 幕」一键续跑按钮，通过回调 `onResumeRemainingScenes(pendingSceneIds)` 向对话流发起标准续跑指令（不变量 #14）。
  - `[修改] src/locales/zh.json` & `src/locales/en.json`：补齐血缘树、配额、已完成/待续跑幕与一键续跑按钮文案。
- **单测**：`src/features/task/TaskRuns.lineage.test.tsx` & `src/features/task/TaskFinishSummary.resume.test.tsx`。

---

## 三、R2 Coding Plan（P0/P1 · 规划视觉令牌收口 `#10` + 前置只读探测/跨幕素材去重 `#2`）

> **R2 目标**：打通视觉风格「规划 → 校验 → 单幕覆盖 → 动画/字幕/渲染 100% 消费」全链路，同时消除「闭门造车规划」与「多幕并发素材撞车」。

### R2-BE-1：字体回退检测、WCAG 对比度、6 层视觉令牌继承链与下游强制消费（`#10`）
- **修改文件（后端 `Clipwright_Enigine`）**：
  - `[修改] clipwright/services/fontconfig.py`：
    - 新增 `FontConfig.resolve_with_fallback(font_name: str) -> dict`：返回 `{requested, available: bool, resolved_name, resolved_path, fallback_used: bool}`（基于本机字体索引缓存，命中返回 `fallback_used=False`，缺失安全回退到默认中文字体并标明 `resolved_name`）。
  - `[修改] clipwright/api/font.py`：
    - 扩展 `GET /api/fonts/check?names=Noto+Sans+SC,Source+Han+Sans` 批量检测端点（单次最多 20 个字体名，返回 `{results: [...]}`），同时兼容既有 `/api/fonts/resolve`。
  - `[修改] clipwright/schema/requirements.py`：
    - 新增纯函数 `relative_luminance(hex_color)`、`contrast_ratio(fg_hex, bg_hex) -> float`、`evaluate_visual_contrast(vd: VisualDirection) -> list[dict]`：检验 `caption_text` 对 `surface`（普通字 ≥ 4.5:1）与 `primary` 对 `surface`（大字 ≥ 3.0:1），低对比度生成结构化 `contrast_warnings`（**警示但不阻断保存**）；
    - 为 `ProductionPlan.scenes[]` 模型补齐可选字段 `style_override: dict[str, Any] = Field(default_factory=dict)`（仅接受 `VisualDirection` 合法子集字段，未知键忽略并告警）；
    - 新增统一多层继承解析函数 `resolve_visual_direction(category=None, persona=None, brief_prefs=None, plan=None, scene_id=None) -> ResolvedVisualDirection`：严格按 **内置默认 < Category 默认风格（预留 `#11` 接入口） < Persona 风格偏好 < 需求对话提取偏好 < 规划书 `visual_direction` < 单幕 `scene.style_override`** 逐层深合并，并附带 `contrast_warnings` 与已解析字体回退信息；
    - 扩展 `PATCH /api/requirements/{session_id}/plan`（`clipwright/api/requirements.py` & `requirements_service.py`）的 `scene_patches` 支持读写 `style_override` 并返回最新 `contrast_warnings`。
  - `[修改] clipwright/agents/animation_agent.py`、`clipwright/services/subtitle.py`、`clipwright/services/render.py`：
    - 统一改为通过 `resolve_visual_direction(..., scene_id=...)` 读取配色、字体、字幕描边与响度目标；老规划书缺 `visual_direction` 时与历史默认值逐项一致。
- **单测**：`tests/test_r2_visual_direction_and_fonts.py`（覆盖 WCAG 数学精度、本机缺失字体 `fallback_used=True`、6 层继承优先级、仅单幕覆盖不影响他幕、老规划书向后兼容）。

### R2-BE-2：需求前置只读探测与黑板原子跨幕素材去重池（`#2`）
- **修改文件（后端 `Clipwright_Enigine`）**：
  - `[修改] clipwright/agents/requirements_agent.py` & `clipwright/services/requirements_service.py`：
    - 在正式生成 `ProductionPlan` 前新增受限只读探测步骤 `_run_readonly_preprobe(workspace_root, topic, tool_registry)`：
      - 严格限定只调用 `permission_tier == "read"` 的能力（扫描 `materials/` 目录与时长/分辨率清单 + 可选调用已启用的只读查证/素材搜索能力，严禁写盘与凭据外泄）；
      - 将探测结果 `preprobe_summary`（已有可用素材清单、明显缺口提示）注入需求规划上下文与简报摘要。
  - `[修改] clipwright/services/task_blackboard.py`：
    - 在现有 `_LOCK = threading.RLock()` 保护下新增跨幕素材认领原子原语：
      - `claim_asset(task_id: str, scene_id: str, asset_key: str, allow_reuse: bool = False) -> tuple[bool, str]`：若 `asset_key` 尚未被认领则登记 `used_asset_pool[asset_key] = scene_id` 返回 `(True, scene_id)`；若已被其他幕认领则返回 `(False, existing_scene_id)`（仅 `allow_reuse=True` 时放行并记 `warning`）；
      - `list_claimed_assets(task_id: str) -> dict[str, str]`；
      - `seed_blackboard(prev, new)` 同步保留已生效的 `used_asset_pool`。
  - `[修改] clipwright/services/scene_subagent.py`：
    - 各幕 Subagent 在素材候选排序落地前统一走 `blackboard.claim_asset(task_id, scene_id, asset_key)`，命中已被他幕占用的素材自动顺延选次优候选；若候选池耗尽仅剩唯一匹配则带 `allow_reuse=True` 回退并写 `warning` 进分幕交付摘要。
- **单测**：`tests/test_r2_preprobe_and_asset_dedupe.py`（验证前置探测禁止调用 `write_local`/`dangerous` 工具、工作区预置素材能反映到规划书、8 幕并发 `asyncio.gather` 竞争认领零竞态零重复）。

### R2-FE-1：前端 WCAG 对比度徽标、本机字体检测与单幕 `style_override` 编辑（`#10`）
- **修改文件（前端 `Clipweight_Client`）**：
  - `[修改] src/services/api/font.ts`：新增 `fontApi.checkBatch(names: string[])` 调用 `GET /api/fonts/check`。
  - `[新建] src/lib/colorContrast.ts`：纯函数前端 WCAG 2.1 对比度计算（与后端同公式，输入色值变更即时反馈无需等待 RTT）。
  - `[修改] src/features/agent/ReviewPanel.tsx`：
    - 在视觉总纲卡片中为「字幕字色 / 背景底色」与「主色 / 背景底色」展示实时 WCAG 对比度徽标（`AA ✓ 7.2:1` / `对比度偏低 2.1:1`）；
    - 标题字体与字幕字体控件旁增加实时字体预览条，防抖调用 `fontApi.checkBatch()`，缺失时醒目标注「本机未安装，将回退为 `<fallback>`」（经 `asText()`）。
  - `[修改] src/features/plan/PlanReviewPanel.tsx`：
    - 分幕列表中若某幕存在 `style_override`，渲染紧凑「风格覆盖」差异徽标；
    - 支持展开内联覆写面板微调该幕 `accent`、`caption_text` 或 `motion_intensity`，通过既有 `PATCH /api/requirements/{session_id}/plan` 持久化。
  - `[修改] src/locales/zh.json` & `src/locales/en.json`：补齐对比度警告、字体回退提示与单幕风格覆盖文案。
- **单测**：`src/lib/colorContrast.test.ts` & `src/features/agent/ReviewPanel.visualDirection.test.tsx`。

---

## 四、R3 Coding Plan（P1 · 两阶段动画默认化 `#12` + 字幕核心彻底插件化 `#1`）

> **R3 目标**：将两阶段动画扶正为默认生产主路径并支持规划/代码双角色独立选模；将字幕编解码、断句与渲染烧录彻底拆分为默认可热插拔插件 `plugins/subtitle_builtin/`，前端全面切为能力驱动并收口 `CreatePage` 过渡期代码。

### R3-BE-1：双角色模型绑定、两阶段动画切默认主路径与 `text_motion_llm` 对齐（`#12`）
- **修改文件（后端 `Clipwright_Enigine`）**：
  - `[修改] clipwright/services/provider_sources.py` & `clipwright/api/providers.py`：
    - `ROLES` 追加 `"animation_planner"`、`"animation_codegen"`；`api/providers.py` 的 `out["role_kinds"]` 增加 `"animation_planner": "llm"`、`"animation_codegen": "llm"`；
    - `resolve_role(role)` 当请求 `"animation_planner"` 或 `"animation_codegen"` 且用户未显式绑定时，**自动无缝回退到 `"main"` 角色**，保证存量零配置用户零感知升级。
  - `[修改] clipwright/config.py`（或 settings 配置项）& `clipwright/agents/animation_agent.py`：
    - 新增配置开关 `animation_two_stage_enabled: bool = True`（环境变量 `CLIPWRIGHT_ANIMATION_TWO_STAGE=1`）；
    - `animation_agent.py` 主执行路径当开关开启时默认经 `run_two_stage_animation()` 调度：Stage A 绑定 `animation_planner` 角色调用 `animation_plan` 产出 `plan.json` / `prompt.md`，Stage B 绑定 `animation_codegen` 角色调用 `animation_codegen` 产出结构化 `mg_def` 并经 `mg/validator.py` 安全门禁 + `visual_judge` 局部修复闭环（只重跑 Stage B）；开关关闭时保留单步旧路径供 Golden A/B 对比。
  - `[修改] plugins/text_motion_llm/plugin.yaml`、`plugins/text_motion_llm/main.py`、`plugins/text_motion_llm/author.py`：
    - 保持原有 `text_motion:llm_motion` 贡献不变，新增 `tool:text_motion_animation_plan`（`capability="animation_plan"`）与 `tool:text_motion_animation_codegen`（`capability="animation_codegen"`），对齐两阶段语义契约。（注：`plugins/pv_engine/` 当前为空目录，待后续实现后再按同一契约接入，不在本轮伪造空壳。）
- **单测**：`tests/test_r3_twostage_default_and_roles.py`（校验双角色绑定持久化与未绑定回落 `main`、开关 True/False 两条路径产出结构、`PluginLoader` 正确加载 `plugins/text_motion_llm` 新增工具）。

### R3-BE-2：新建 `plugins/subtitle_builtin/`、薄门面改造与 `render.py` 字幕插件钩子（`#1`）
- **新建 / 修改文件（后端 `Clipwright_Enigine`）**：
  - `[新建] plugins/subtitle_builtin/plugin.yaml`、`plugins/subtitle_builtin/main.py`、`plugins/subtitle_builtin/codec.py`、`plugins/subtitle_builtin/segmenter.py`、`plugins/subtitle_builtin/ass_style.py`：
    - 采用 Contribution v2 声明 4 个标准能力工具（`capability_priority = 10`，方便第三方高优先级插件无侵入热接管）：
      - `subtitle_import`（SRT / VTT / ASS / JSON 解析 → `list[SubtitleSegment]`）；
      - `subtitle_export`（`list[SubtitleSegment]` → SRT / VTT / ASS）；
      - `subtitle_segment`（文稿标点断句与基础时间切分）；
      - `subtitle_style`（消费 `resolve_visual_direction()` 的配色/字体/描边，生成 ASS 样式头与 FFmpeg 烧录滤镜参数）。
  - `[修改] clipwright/services/subtitle.py` & `clipwright/api/subtitle.py`：
    - 保留中立数据契约（`DEFAULT_CAPTION_STYLE`、`SubtitleSegment`、`SubtitleService` 兼容方法签名），内部逻辑改为经 `capabilities.resolve("subtitle_import" | "subtitle_export" | "subtitle_segment" | "subtitle_style")` 委派给当前最高优先级插件；
    - 当 `subtitle_builtin` 被禁用/卸载且无第三方替代插件时，严格遵守不变量 #12/#19：返回 `ToolStatus.NOT_FOUND`（API 层映射为结构化 `503` + `code="capability_missing"` + `capability` 名与可读安装/启用引导），**严禁抛未捕获异常或绕过能力层偷调旧硬编码函数**。
  - `[修改] clipwright/services/render.py`：
    - 字幕烧录阶段通过 `capabilities.resolve("subtitle_style")` 生成 ASS 文件与滤镜参数；当能力缺失时写入渲染降级日志 `degradations.append({"capability": "subtitle_style", "action": "skipped_burn_in"})` 并继续完成无字幕视频导出。
- **单测**：`tests/test_r3_subtitle_builtin_plugin.py`
  - 正常加载 `plugins/subtitle_builtin`：SRT/VTT/ASS 往返保真、断句与 ASS 烧录参数消费 `visual_direction`；
  - 模拟禁用/卸载 `subtitle_builtin`：调用字幕 API 返回结构化 `capability_missing`、核心无字幕导出 0 异常完成；
  - 注册 `capability_priority=50` 的 Mock 第三方 `subtitle_style` 插件：验证 `render.py` 热接管样式输出且无需改 Engine 代码。

### R3-FE-1：双角色 UI、能力驱动字幕入口、字幕插件插槽与清理 `DubStep` 过渡兜底（`#12` + `#1`）
- **修改 / 新建文件（前端 `Clipweight_Client`）**：
  - `[修改] src/services/api/providers.ts` & `src/pages/admin/ProvidersPage.tsx`：
    - `ProviderRole` 追加 `'animation_planner' | 'animation_codegen'`；
    - `KIND_ROLES.llm` 结合后端下发的 `available?.role_kinds` 动态呈现 LLM 角色槽，并在 `ROLE_LABELS` 中补充「动画规划」「动画代码生成」国际化文案；未绑定时展示「默认跟随主模型」提示（遵循不变量 #24，零厂商硬编码）。
  - `[新建] src/features/plugins/useSubtitleCapabilities.ts`：
    - 调用既有 `GET /api/plugin/capabilities`（30s TTL 缓存 + 订阅 `onPluginSlotsInvalidated` 插件启停广播自动刷新），导出 `{ loaded, has, capabilities }` 供所有字幕入口消费（检查 `subtitle_import`、`subtitle_export`、`subtitle_transcribe`、`subtitle_align`、`subtitle_translate`、`subtitle_style`）。
  - `[修改] src/features/timeline/components/EditorToolbar.tsx`、`src/pages/admin/SubtitleToolsPage.tsx`、`src/pages/CreatePage.tsx`：
    - 全部字幕导入/导出/转写/纠错对轴/烧录按钮按 `useSubtitleCapabilities()` 动态启用；能力缺失时禁用按钮并展示指向 `/settings?tab=plugins` 的「启用字幕插件」引导提示，杜绝 404/500 死按钮；
    - 在 `EditorToolbar.tsx` 的 `FileMediaMenu` 字幕分区挂接既有 `editor.toolbar`（`group === 'subtitle'`）插件动作贡献；
    - 在 `src/features/properties/sections/TextStyleSection.tsx` 挂接既有 `props.section`（按 `clipKind === 'caption'` 过滤）声明式插件动作渲染（不新增未评审 slot 名，严守 `slots.ts` 名单冻结）。
  - `[修改] src/features/creation/DubStep.tsx`：
    - 收口不变量 #25 过渡期硬编码内置配音表单（移除 `!hasDubPluginSlot` 下的内置音色/自动配音兜底块），改为当 `create.dub` 槽位无贡献时展示「配音与字幕插件未启用 → 前往插件管理」引导卡；保留宿主侧 `UIFile` 上传回执与 `optionSources={{ voices }}` 供给。
  - `[修改] src/locales/zh.json` & `src/locales/en.json`：同步双角色、字幕能力缺失引导与 `DubStep` 插件引导文案。
- **单测**：
  - `src/features/plugins/useSubtitleCapabilities.test.tsx`（含失效广播刷新）；
  - `src/features/creation/DubStep.pluginOnly.test.tsx`（有插件渲染槽位、无插件渲染引导卡而非死表单）；
  - `src/services/api/providers.test.ts`（补充 `animation_planner`/`animation_codegen` 角色解析测试）。

---

## 五、R4 Coding Plan（P1 · 提示词瘦身与四层来源可视化 `#6` + Copilot `@引用`与 UI 精修 `#5`）

> **R4 目标**：瘦身并彻底加固提示词资产可维护性，交付前端四层提示词覆盖链调试视图；落地 Copilot `@场景/@片段/@轨道` 显式引用、上下文快捷指令与亮色/窄栏精修，同时守住 0 额外重绘性能红线。

### R4-BE-1：7 个 Agent 提示词模块化瘦身、四层来源元数据与 `context_refs` 注入（`#6` + `#5` 后端配合）
- **修改 / 新建文件（后端 `Clipwright_Enigine`）**：
  - `[新建] clipwright/prompts/_shared.py` & `[修改] clipwright/prompts/agents.py`、`loop.py`、`material.py`、`mg.py`：
    - 抽取跨 7 个 Agent 复用的共享规范块（语义能力调用纪律、单字段 `needs[]` 回报格式、`visual_direction` 消费约束、禁止伪造未验证完成声明）；
    - 重构既有 7 个 Agent 系统提示词，**保留全部导出符号名与占位符签名 100% 兼容**，总字符数精简 ≥ 20% 且消除相互冲突指令；
    - **严守不变量 #23**：`clipwright/prompts/` 内只保留纯文本常量与纯函数 builder，严禁读取 `settings` 或做 I/O。
  - `[修改] clipwright/plugins/prompt_overrides.py` & `clipwright/api/plugin.py`：
    - 增强 `all_symbols()` 与 `GET /api/plugin/prompt-symbols` 返回结构，为每个符号补充：
      - `layers: list[{layer: "builtin"|"category"|"persona"|"skill"|"plugin", source_id: str, active: bool, chars: int}]`；
      - `active_layer: str`、`wired: bool`、`preview: str`（截断至 4000 字符的只读当前生效预览）。
  - `[修改] clipwright/api/requirements.py` & `clipwright/services/context_loader.py`：
    - `ChatRequest` 新增可选字段 `context_refs: list[dict[str, Any]] = Field(default_factory=list)`（元素：`{kind: "scene"|"clip"|"track", id: str, label?: str}`）；
    - `context_loader.py` 将 `context_refs` 解析为高优先级 `## Explicit User Mentions (@Refs)` 上下文块，直接附带对应幕剧本/片段属性/轨道摘要，避免模型猜目标。
- **单测与门禁**：
  - `[新建] tests/test_prompts_runtime_capture.py`：stub `LLMService.ask` / `structured_output`，对全部 7 个 Agent 及核心 Builder 运行一次真实组装路径，断言：① 关键规范段齐全、② 无残留未替换 `{placeholder}`、③ 插件注册 `ContributionKind.PROMPT` 覆盖同名符号时实时生效且 `layers` 反映 `active_layer == "plugin"`、④ 字符数对比重构前下降 ≥ 20%；
  - `[新建] tests/test_r4_context_refs_and_prompt_symbols.py`：校验 `context_refs` 注入与 `/api/plugin/prompt-symbols` 四层元数据契约；
  - 执行 `python -m clipwright.services.golden_harness --compare <r1_baseline.json>` 确认重构后无效工具调用率与 JSON 失败率不劣化。

### R4-FE-1：四层提示词覆盖视图、Copilot `@引用`/快捷指令与亮色/窄栏精修（`#6` + `#5`）
- **修改 / 新建文件（前端 `Clipweight_Client`）**：
  - `[修改] src/services/api/project.ts` & `src/features/settings/PluginsPanel.tsx`：
    - 扩展 `PluginPromptSymbolsResponse` 类型定义以匹配 `layers[]`、`active_layer`、`wired`、`preview`；
    - 升级 `PluginsPanel.tsx` 的提示词符号列表区域：每行以紧凑徽标链呈现四层覆盖来源（默认 → 类型 → 人格 → 技能 → 插件，高亮当前 `active` 层），显示 `wired` 状态徽标，点击展开只读预览抽屉查看生效文本（全部走 `asText()`）。
  - `[新建] src/features/agent/MentionPopover.tsx` & `[修改] src/features/agent/ComposerBar.tsx`、`src/services/api/requirements.ts`：
    - 在 `ComposerBar.tsx` 监听输入框 `@` 触发词，仅在弹层打开时**懒计算**当前时间线实体候选（`@幕` 来自 `timeline.scenes[]`、`@片段` 来自选中/可见片段、`@轨道` 来自各轨），通过 `AnchoredPortal` 定位，支持键盘 `↑ / ↓ / Enter / Esc` 选择；
    - 选中后在输入栏上方上下文胶囊区添加可删除的 `@引用` 芯片，提交时透传 `context_refs[]` 给 `requirementsApi.chatStream`；
    - 新增上下文感知空态与快捷菜单模板（按「无时间线 / 有幕结构 / 有字幕轨」动态推荐 3–4 条一键指令）。
  - `[修改] src/features/copilot/CopilotTaskRunTab.tsx` & 主题样式变量（`src/index.css` / 按钮 token）：
    - 修复亮色主题下 `primary` 与 `error` 按钮前景色/背景色对比度（全部满足 WCAG AA ≥ 4.5:1）；
    - 窄栏视图切换条统一添加 `whitespace-nowrap shrink-0` 防止 320px 下文字竖排折行；
    - 折叠态下的待审批/待提问卡片增加精确数字角标，点击平滑滚动并高亮聚焦对应卡片。
  - `[修改] src/locales/zh.json` & `src/locales/en.json`：补齐四层覆盖来源、@引用类型标签与快捷指令模板文案。
- **单测与性能门禁**：
  - `src/features/agent/ComposerBar.mention.test.tsx`（`@` 弹层键盘选择、胶囊删改、透传 `context_refs[]`）；
  - `src/features/settings/PluginsPanel.promptLayers.test.tsx`（四层覆盖徽标与预览抽屉）；
  - **强制运行 `npx vitest run src/features/copilot/useEditorAiBadge.perf.test.tsx`**，确保 0 额外重绘基线零退化。

---

## 六、全量验收门禁、风险与不变量核对清单

### 6.1 自动化门禁命令

```powershell
# 后端（Clipwright_Enigine）
pytest tests/test_r1_subagent_capability_and_cancel.py `
       tests/test_r1_harness_retry_and_golden.py `
       tests/test_r2_visual_direction_and_fonts.py `
       tests/test_r2_preprobe_and_asset_dedupe.py `
       tests/test_r3_twostage_default_and_roles.py `
       tests/test_r3_subtitle_builtin_plugin.py `
       tests/test_prompts_runtime_capture.py `
       tests/test_r4_context_refs_and_prompt_symbols.py
ruff check --select E9,F63,F7,F82 clipwright plugins/subtitle_builtin plugins/text_motion_llm tests/

# 前端（Clipweight_Client）
npm run typecheck
npm run check:i18n
npx vitest run
npm run build
```

### 6.2 关键风险与缓解措施

| 风险点 | 潜在影响 | 缓解策略 |
|---|---|---|
| `subtitle_builtin` 拆出后遗漏老调用点 | 现有字幕 API 或渲染测试回归失败 | `services/subtitle.py` 保留全部既有公开函数签名作薄门面；跑全量历史字幕单测 + 卸载降级单测双验证 |
| `animation_agent` 默认切两阶段导致老 mock 测试失败 | 历史单测期望单步调用次数或返回值 | 保留 `animation_two_stage_enabled` 开关，兼容测试显式传参或按两阶段 mock 对齐，同时以 Golden Harness 做 A/B 对比 |
| `DubStep.tsx` 清理兜底块影响无插件测试环境 | 前端已有 `HomePage` / `CreatePage` 单测断言旧控件 | 同步更新对应测试用例验证「有插件槽渲染 / 无插件引导卡」两种态 |
| `ComposerBar` `@引用` 订阅时间线引发高频重绘 | 击穿 `useEditorAiBadge.perf.test.tsx` 性能红线 | 候选列表仅在 `@` 弹层打开瞬间经 `timelineStore.getState()` 懒读取，绝不把整条 `timeline` 订阅进输入栏高频 state |
| 7 Agent 提示词瘦身误删关键输出字段要求 | 模型输出结构化解析失败率上升 | 先建 `test_prompts_runtime_capture.py` 锁定所有必需段与字段名，再用 `golden_harness --compare` 量化验收 |

### 6.3 `AGENTS.md` 不变量逐条核对
- **#11 / #12 / #19**：`subagent_capability.py` 与 `services/subtitle.py` 全走语义能力解析；`capability_matrix.TIER_MAP` 恒为空；禁用 `subtitle_builtin` 返回 `ToolStatus.NOT_FOUND` 不崩。
- **#13**：前端新增的血缘树、字体回退名、WCAG 提示、四层提示词预览与 `@引用` 标签全部经 `asText()` / `textList()` 渲染。
- **#14 / #15 / #17**：分幕一键续跑创建新任务并走既有 `load(taskId)` 与单流 SSE 生命周期；不跨任务比较 `seq`。
- **#16 / #20 / #21**：子 Agent 派发与复活保持独立 `run_id` 与递增 `attempt`；子配额扣除 quality escrow、费用单点累加绝不双计；停止按钮级联终止全部活跃子协程。
- **#22**：两阶段动画产物仅输出白名单结构化 `mg_def`，前端预览零 `mg_html` 注入。
- **#23**：提示词瘦身全部收敛在 `clipwright/prompts/`，零业务逻辑/配置读取，零长提示回流到 `agents/*.py`。
- **#24 / #25 / #26**：`ProvidersPage` 双角色槽由后端 `role_kinds` 驱动；`DubStep` 彻底收口为插件槽驱动；字幕扩展复用既有 `props.section` / `editor.toolbar` 不破坏冻结槽位名单。

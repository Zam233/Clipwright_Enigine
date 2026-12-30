# Clipwright 前端任意位置扩展 & CLI 接管插件 PRD

- **日期**：2026-12-30
- **分支**：`feat/zam_cli_frontend_expended`
- **对应 Plan**：[cli-and-frontend-extension-plan-2026-12-30.md](./cli-and-frontend-extension-plan-2026-12-30.md)
- **前置基线**：后端 `J:\Clipwright` @ `7228866b`（Plan 更新 `64f6b5c6`）；前端 `J:\Clipweight-Client` @ `88f07d1`
- **已确认裁定**：
  1. CLI 命令名：`clipwright-cli`（短别名 `cw`，兼容 `python -m clipwright.cli`）；
  2. CLI 按钮默认位置：全站最上方顶部栏 `shell.topbar-actions`（主工作台顶栏与沉浸式编辑器顶栏共享）；
  3. 前端安全分级：开放命名空间 `<PluginMount>` / `data-cw-mount` Portal + 声明式 `UILayout` & `presentation`，高级自定义走 CSP 沙箱 iframe + 受限代理，不开放未沙箱化任意宿主 JS；
  4. 令牌策略：小面板复制提示词允许直接内联当前 `CLIPWRIGHT_API_TOKEN`（未配令牌时自动省略），开箱即用。

---

## 1. 背景与问题陈述

### 1.1 前端扩展：从「17 个固定插槽」升级为「全站任意位置可注入」
当前前端插件系统（[`slots.ts`](https://github.com/Zam233/Clipweight_Client/blob/88f07d1/src/features/plugins/slots.ts)、[`Slot.tsx`](https://github.com/Zam233/Clipweight_Client/blob/88f07d1/src/features/plugins/Slot.tsx)、[`PluginLayoutRenderer.tsx`](https://github.com/Zam233/Clipweight_Client/blob/88f07d1/src/features/plugins/PluginLayoutRenderer.tsx)）仅支持 17 个写死的 `SlotName` 与静态卡片式面板渲染：
- 插件想在顶部栏、工作区浮动角、页面页头操作区或组件内特定位置放一个轻量按钮并展开小面板时，**必须改写前端宿主页面代码**；
- 缺少 `copyable`（代码/提示词一键复制）、`tabs`（多方案切换）、`badge`、以及带短文字徽标（如 **`CLI`**）的高辨识度图标原语；
- 后端 [`api/plugin.py`](../clipwright/api/plugin.py) 的 `_PLUGIN_PROXY_ALLOWED` 硬编码了具体插件名，新插件即使只想调用自己注册的只读工具，也要改 Engine 源码加白名单。

### 1.2 CLI 扩展：让任何外部 AI Agent 接管并自由编排 Clipwright
越来越多用户使用外部 Agent 工具（Claude Code、Codex、OpenClaw、Cursor、Gemini CLI 等）作为主控大脑。当前 Clipwright 虽然已有 48 个后端路由模块、45+ 原子工具与 7 个阶段子 Agent，但：
- 缺少统一的、面向 Agent 设计的命令行工具（结构化 `--json`、SSE 转 `--stream` NDJSON、清晰退出码）；
- 缺少**直接按阶段自由调度子 Agent** 的受控接口（外部 Agent 既应能托管整片 `MasterAgent` 任务，更应能亲自当导演，自由调度 `structure / material / edit / animation / audio / quality` 任意阶段并读写同一任务黑板）；
- 缺少一份标准的 **`SKILL.md`**，导致外部 AI 不知道 Clipwright 的命令面、阶段契约与工作流；
- 缺少界面上的**快捷入口**：用户希望在界面最上方顶部栏点一下带 **`CLI`** 字样的图标按钮，展开小面板一键复制提示词即可交给自己的 Agent 使用，且这个按钮本身也应由 CLI 插件动态注入（卸载/禁用插件即消失）。

---

## 2. 产品目标与分层红线

### 2.1 三层职责边界（强制不变量）

1. **Engine 层（不可插件化内核）**：
   - 仅提供通用基础设施与治理边界：统一贡献门面 `ContributionRegistry`（新增 `CLI_EXTENSION` + 开放命名空间 `UI_SLOT`）、通用插件自有工具代理（不再硬编码单个插件名）、受控单阶段子 Agent 执行接口（`POST /api/task/{task_id}/stages/{stage}/run` + `GET /api/task/stages` + `GET /api/task/{task_id}/blackboard`）、极薄 CLI 分发壳 `clipwright/cli.py`，以及前端通用 `<PluginMount>` / `<PluginPortalHost>` / 交互形态与控件渲染器。
   - **禁止**在 Engine 层或前端宿主源码中硬编码 `cli_bridge` 业务命令、提示词内容或专属 CLI 弹窗组件。
2. **能力层（Tool / Skill / Agent / Provider）**：
   - 保持原子工具自声明 `capability` 与 `permission_tier`（`capability_matrix.TIER_MAP` 恒为空）；所有 CLI 工具/技能/阶段调用一律走能力层与治理层，不绕过权限档位与审计。
3. **插件层（`plugins/cli_bridge/`）**：
   - 以标准 `api_version: "2"` 插件实现全部 CLI 业务命令树、只读信息工具 `cli_bridge_info`、前端顶部栏 **`[CLI]`** 图标按钮与提示词小面板的 `UI_SLOT` 声明，以及面向外部 AI 的 `SKILL.md`。启用即生效，禁用/卸载即全量回收。

### 2.2 明确非目标（Out of Scope）
- 不开放未沙箱化的第三方任意 JS 直接操作宿主 DOM / `window` / Zustand Store；
- 不允许 CLI 绕过执行网关直接执行 `dangerous` 档工具（如无授权 `run_shell` / `run_python`）；
- 不重写既有 17 个核心 Slot 的消费代码（保持 100% 向后兼容）。

---

## 3. 核心用户故事

### 故事 1：在前端顶部栏一键复制提示词，让外部 Agent 立即接管 Clipwright
1. 用户打开 Clipwright 任意页面（首页、创作页、项目列表、设置页或沉浸式视频编辑器），最上方顶部栏右侧可见一个带 **`CLI`** 字样的终端图标按钮。
2. 用户点击该 **`[CLI]`** 按钮，原地向下展开一个精致小面板（Popover），顶部显示后端地址、在线状态与就绪阶段 Agent 数量；下方提供标签页（「通用 Agent 接管」「Claude Code / Codex」「单阶段自由调度」）。
3. 提示词中已自动填入当前后端地址、当前 `CLIPWRIGHT_API_TOKEN`（若有）、`clipwright-cli` / `cw` 命令与 `SKILL.md` 路径。用户点一下「复制提示词」，直接粘贴到自己的 Claude Code / Codex / OpenClaw 对话框。
4. 若用户在「设置 → 插件」中禁用 `cli_bridge` 插件，顶部栏的 **`[CLI]`** 按钮立刻消失；重新启用后立即恢复。

### 故事 2：外部 Agent 自由接管编排，灵活调用任意子 Agent 与原子能力
1. 外部 Agent 读完 `SKILL.md` 后，先跑 `cw doctor --json` 确认后端健康与可用插件。
2. 外部 Agent 创建项目并上传用户本地长素材：`cw project create ... --json` → `cw workspace upload ... --json`。
3. 外部 Agent 想先看清长素材全局走势，直接调用原子工具：`cw tool run video_timeline_grid --params '{"video_path":"materials/video/raw.mp4"}' --json`，看清网格与时间戳。
4. 外部 Agent 决定**自己充当总编导**，不走黑盒整片，而是创建任务容器后自由调度单阶段子 Agent：
   - `cw agent run structure --task <id> --brief "..." --json`
   - `cw agent run material --task <id> --brief "..." --json`
   - 检查 `cw agent blackboard --task <id> --json`，对不满意的素材重跑或人工改参数，再依次调度 `cw agent run edit`、`cw agent run animation`、`cw agent run audio`、`cw agent run quality`。
5. 确认时间线无误后触发渲染并流式等待交付：`cw render start ... --json` → `cw render wait <render_id> --stream` → `cw render download ...`。

### 故事 3：第三方插件在前端任意位置注入独立交互功能
1. 第三方开发者编写一个新插件，在 `plugin.yaml` 声明一个 `ui_slot` 贡献，指定 `slot: "editor.header-actions"`（或 `"shell.floating.bottom-right"`、或页面中标注了 `data-cw-mount="custom.banner"` 的任意锚点），设置 `presentation: "button-drawer"` 并给出声明式 `layout`（含输入、下拉、执行自身工具按钮与 `copyable` 结果框）。
2. 安装并启用该插件后，无需修改前端任何一行代码，该位置自动渲染按钮，点击弹出抽屉并安全执行插件自有工具，禁用即消失。

---

## 4. 详细功能需求

### 4.1 模块一：前端任意位置插件注入体系（`FE-01` – `FE-06`）

#### `FE-01` [P0] 开放式命名空间挂载点与全站锚点铺设
- **需求描述**：
  - 保留 [`slots.ts`](https://github.com/Zam233/Clipweight_Client/blob/88f07d1/src/features/plugins/slots.ts) 既有全部 17 个 `SlotName`，同时放开任意符合 `^[a-z][a-z0-9_-]*(\.[a-z0-9_-]+)+$`（长度 `<= 80`）的命名空间挂载点 ID（`MountId`）；非合规字符串一律 fail-closed 丢弃。
  - 后端 [`api/plugin.py`](../clipwright/api/plugin.py) `/api/plugin/contributions` 同步透传新元字段：`presentation`、`trigger`、`panel`、`routePattern`、`onOpenAction`。
  - 新增通用组件 `<PluginMount id="..." context={...} className="..." />`，并在前端全站关键区域铺设标准化锚点：
    - **最上方全局顶部栏**：`shell.topbar-actions`（在 `AppShellLayout` 顶部与 `EditorLayout` 顶部工具栏均挂载，桌面/窄屏均可见）；
    - **全局外壳与浮窗位**：`shell.sidebar-header`、`shell.sidebar-footer`、`shell.floating.bottom-right`、`shell.floating.top-right`；
    - **核心业务页**：`home.header-actions`、`create.header-actions`、`projects.toolbar`、`editor.header-actions`、`editor.canvas-overlay`、`export.header-actions`、`settings.header-actions`。
  - 新增全局 `<PluginPortalHost />`（挂载于 `App.tsx`）：支持将插件贡献投递至：
    1. 全局浮动停靠位（`shell.floating.*`）；
    2. DOM 中任意标注了 `data-cw-mount="<mountId>"` 的节点（通过 MutationObserver / 注册回调经 React `createPortal` 投递），真正实现「任意位置声明锚点即被插件注入」。
- **验收标准**：
  - 既有 17 个 Slot 测试全量通过零回归；
  - 向新命名空间锚点（如 `shell.topbar-actions`、`shell.floating.bottom-right` 及动态 `data-cw-mount="demo.custom"`）注入贡献均可正确渲染，非法挂载名（含空格/大写/路径穿越）被静默丢弃。

#### `FE-02` [P0] 声明式多交互展示形态（`presentation`）
- **需求描述**：
  - `SlotContribution` 支持可选字段 `presentation`，默认 `"inline"`，新增支持：
    - `"button-popover"`：渲染触发按钮，点击展开轻量 Popover 小面板（支持 `panel.width`、`panel.side`、`panel.align`、关闭按钮、ESC/点击外部自动关闭）；
    - `"button-drawer"`：点击滑出右侧抽屉面板；
    - `"button-modal"`：点击弹出居中模态框；
    - `"floating-dock"`：全局角落悬浮胶囊按钮 + 展开面板；
    - `"bundle-iframe"`：兼容现有 `payload.bundle === true` 的沙箱 iframe 渲染。
  - 所有弹出层打开时自动接入 `useModalKeybindingGuard(open)`，避免编辑器内单键快捷键误触发。
- **验收标准**：
  - 同一份声明式 `UILayout` 可分别在 `button-popover`、`button-drawer`、`button-modal` 形态下正常展开/收起，且键盘 ESC 可正常关闭。

#### `FE-03` [P0] 安全声明式控件集扩展与带 `CLI` 字样图标原语
- **需求描述**：
  - 扩展 [`types.ts`](https://github.com/Zam233/Clipweight_Client/blob/88f07d1/src/features/plugins/types.ts) 与 [`PluginLayoutRenderer.tsx`](https://github.com/Zam233/Clipweight_Client/blob/88f07d1/src/features/plugins/PluginLayoutRenderer.tsx)：
    - `copyable`：等宽只读文本/提示词/代码块展示区 + 一键复制按钮（调用 `navigator.clipboard.writeText` + 降级 `execCommand('copy')` + 2 秒「已复制」反馈），支持静态 `content` 或动态绑定 `contentField`；
    - `tabs`：声明式标签页容器（`items: [{ id, label, children: UIWidget[] }]`），零任意脚本即可在同一小面板切换多套内容；
    - `badge`：状态徽标（`text` / `textField` + `tone: "ok" | "warn" | "error" | "neutral"`）；
    - `divider`：轻量视觉分割线。
  - 支持 `onOpenAction`（仅允许 `GET` 探针或受限代理中插件自有的 `read` 档工具）：当 Popover/Drawer/Modal 首次打开时自动拉取最新动态状态填入 `UIRenderState`（支持手动刷新按钮，不弹破坏性确认框）。
  - 扩展 [`SlotIcon.tsx`](https://github.com/Zam233/Clipweight_Client/blob/88f07d1/src/features/plugins/SlotIcon.tsx) 与白名单：新增内置受控复合图标 **`CliBadge`**（清晰精致的圆角方框/终端外形内直接嵌入等宽 **`CLI`** 字样），并支持触发器配置 `trigger.badgeText`（最多 4 字符纯字母数字，经 `asText` 收口，禁止任意 SVG/HTML）。
- **验收标准**：
  - 点击 `copyable` 的复制按钮可将动态/静态提示词写入剪贴板并呈现已复制反馈；
  - `SlotIcon name="CliBadge"` 渲染出带 `CLI` 字样的图标；所有新增控件字段经 `sanitizeLayout` 防对象子节点崩溃。

#### `FE-04` [P0] 路由匹配与上下文可见性控制
- **需求描述**：
  - 贡献支持可选 `routePattern`（支持 `"*"`、精确路径 `"/editor"` 或前缀通配 `"/editor/*"`，纯字符串匹配，禁止正则）；
  - `<PluginMount>` 自动向 `SlotVisibilityContext` 合并当前 `pathname`、`projectId`、`taskId`、`isDesktop`，供 `visibleWhen` 受限表达式读取。
- **验收标准**：
  - 声明 `routePattern: "/editor/*"` 的插件仅在编辑器路由显示，切换到首页或设置页自动隐藏；`routePattern: "*"`（默认）在全站显示。

#### `FE-05` [P0] 零信任安全边界与通用插件自有工具代理
- **需求描述**：
  - 后端 [`api/plugin.py`](../clipwright/api/plugin.py) 升级受限代理 `POST /api/plugin/proxy/{plugin_id}/{method}`：
    - 取消对 `POST:tool` 按插件 ID 硬编码白名单的做法——任何**已加载且已启用**的插件，只要通过 `ContributionRegistry` 注册了自己的 `TOOL` 贡献且工具 `permission_tier != "dangerous"`，其自有 `UI_SLOT` 均可经受限代理执行该工具（仍严格执行 `_plugin_owns_tool` + `_contribution_owned_by` + `tier != "dangerous"` 三重校验）；
    - 对于 `permission_tier == "read"` 的插件自有只读工具，前端面板打开时或点击刷新可直接调用而不强制弹 `window.confirm`（写/付费工具仍须二次确认）。
  - `PluginBundleFrame` 沙箱 iframe 新增 `type: "copy"` 安全消息类型，经宿主写入剪贴板并回传结果，CSP 保持 `connect-src 'none'` 不降级。
- **验收标准**：
  - 任意新插件注册自有 `read` 档工具后，无需修改 `api/plugin.py` 即可在前端小面板调用；尝试跨插件调用他人工具或调用 `dangerous` 档工具一律返回 `403`。

#### `FE-06` [P1] 插件启停热同步与零残留回收
- **需求描述**：
  - 所有 `<PluginMount>` 与 `<PluginPortalHost>` 均共享 `usePluginSlots` 单例缓存与 `onPluginSlotsInvalidated` 订阅；插件在管理页启用/禁用后 1 秒内全站顶栏、浮窗与页面挂载点同步更新，无需刷新页面。
- **验收标准**：
  - 单元测试与集成测试证实：调用 `invalidatePluginSlots()` 后，被禁用插件在 `shell.topbar-actions` 与 `shell.floating.bottom-right` 渲染的元素即时卸载。

---

### 4.2 模块二：外部 Agent 接管用 CLI 插件（`CLI-01` – `CLI-07`）

#### `CLI-01` [P0] 三层解耦与 CLI 扩展贡献契约
- **需求描述**：
  - Engine 层在 [`clipwright/plugins/contribution.py`](../clipwright/plugins/contribution.py) 新增 `ContributionKind.CLI_EXTENSION = "cli_extension"`（由 `contribution_dispatch.py` 登记到轻量 `CliExtensionRegistry`）；
  - Engine 层在 [`pyproject.toml`](../pyproject.toml) 注册命令行入口 `clipwright-cli = "clipwright.cli:main"` 与短别名 `cw = "clipwright.cli:main"`，并新增极薄引导模块 `clipwright/cli.py`（只负责读取全局参数、加载已启用的 `CLI_EXTENSION` 插件并路由命令；若无启用插件或 `cli_bridge` 被禁用，给出清晰中文/JSON 提示并以非零码退出）；
  - CLI 业务实现全部位于插件层 `plugins/cli_bridge/`（`api_version: "2"`，`plugin.yaml` 完整声明 `cli_extension`、`tool`、`ui_slot` 贡献）。
- **验收标准**：
  - `clipwright/cli.py` 不包含任何具体业务命令（如 `project`/`render`/`agent`）的硬编码实现；
  - 禁用 `cli_bridge` 插件后，贡献门面同步回收其 `cli_extension`、`tool` 与 `ui_slot` 全部贡献。

#### `CLI-02` [P0] 单阶段子 Agent 自由调度后端 API 原语
- **需求描述**：
  - 在 [`clipwright/api/task.py`](../clipwright/api/task.py) 补齐外部编排所需的 3 个受控接口（复复用既有鉴权、`_enforce_task_owner`、`stage_subagent.run_stage` 与黑板机制）：
    1. `GET /api/task/stages`：列出全部可调度阶段（`requirements / structure / material / edit / animation / audio / quality`）的说明、标准输入键、产出键与是否写时间线；
    2. `POST /api/task/{task_id}/stages/{stage}/run`：对指定任务独立执行单个阶段子 Agent（请求体：`brief`, `inputs`, `input_refs`, `expect`, `timeout_sec`, `refresh`），分配独立 `run_id` 与递增 `attempt`（遵循不变量 #16），写回黑板与事件流，并返回完整 `AgentResult`；
    3. `GET /api/task/{task_id}/blackboard`：返回当前任务黑板各键的类型、摘要预览与落盘 artifact 路径，便于外部 Agent 检查上游产物再决定下一步调度。
- **验收标准**：
  - 集成测试证实：外部 HTTP 调用可创建空任务容器后，单独调用 `POST /api/task/{id}/stages/structure/run` → 读黑板 → 单独调用 `material` / `edit` 阶段，各次调用均具备独立 `run_id`、`attempt` 并受任务归属校验保护。

#### `CLI-03` [P0] 外部 Agent 接管全功能命令面（`plugins/cli_bridge`）
- **需求描述**：
  - `plugins/cli_bridge` 提供 11 大核心命令域，覆盖 Clipwright 绝大多数能力：
    1. `status` / `health` / `doctor`：连通性、鉴权校验、组件就绪度（FFmpeg/浏览器/Mongo/插件/Provider）综合诊断；
    2. `task`：`create / list / get / events [--since-seq] [--stream] / wait [--stream] / pause / resume / cancel / inject / questions / answer / result / to-project`；
    3. `agent`：`list`、`run <stage> --task <id> [--brief ...] [--inputs @file|json] [--input-refs ...] [--refresh]`、`blackboard --task <id>`、`runs --task <id>`、`inspect --task <id> --run <run_id>`、`message --task <id> --run <run_id> --text ...`、`replay --task <id> --run <run_id>`、`subagents`；
    4. `tool`：`list [--tier read|write_local|costly] [--available-only]`、`schema [--name ...]`、`run <capability_or_name> [--params @file|json]`、`jobs`；
    5. `skill`：`list`、`run <skill_name> [--params @file|json]`；
    6. `project`：`list / get / create / update / delete / memory / timeline`；
    7. `workspace`：`tree / media-tree / upload <file> [--kind video|audio|image] / index / artifacts / read-artifact`；
    8. `edit`：`proposals list|create|apply|undo`、`speech-plan get|patch`、`edl apply`、`subtitle ...`；
    9. `render`：`presets / backends / start / queue / status / wait [--stream] / download`；
    10. `catalog` / 创作资源：`persona list|get`、`voice list|tts`、`type list|get`、`material search`；
    11. `plugin` & `provider`：`plugin list|health|contributions|enable|disable`、`provider list|schemas`；
    12. `skill-doc` & `prompt`：`skill-doc path|print|install [--target <dir>]`、`prompt [--agent generic|claude|codex|openclaw]`。
- **验收标准**：
  - 全部命令域提供 `--help` 文档、`--json` 输出与单元测试覆盖；`@file.json` 与标准输入 `-` 均可传入复杂 JSON 参数，避免 Windows PowerShell 引号转义痛点。

#### `CLI-04` [P0] Agent 优先协议（JSON / NDJSON / 退出码 / 配置发现）
- **需求描述**：
  - **连接配置优先级**：命令行参数 `--url` / `--token` > 环境变量 `CLIPWRIGHT_API_URL` / `CLIPWRIGHT_API_TOKEN` > 本地配置文件 `~/.clipwright/cli.json` > 默认 `http://localhost:8080`。
  - **输出协议**：
    - `--json` 模式下 `stdout` 仅输出合法单一 JSON（进度与告警全部走 `stderr`），返回统一信封 `{"ok": true, "data": ...}` 或 `{"ok": false, "error": {"code": "...", "message": "...", "status": 4xx}}`；
    - `--stream` 模式下消费后端 SSE（`/api/task/{id}/events/stream`、`/api/render/queue/stream/{id}`），逐行输出紧凑 NDJSON 供外部 Agent 实时监控。
  - **标准退出码**：`0` 成功、`2` 参数/用法错误、`3` 鉴权失败（401/403）、`4` 后端不可达/网络超时、`5` 任务失败/等待人工确认（`waiting_user`）/插件被禁用。
- **验收标准**：
  - 所有失败分支在 `--json` 下均产出合法 JSON 且返回约定退出码，绝不打印未捕获 Python Traceback 污染 stdout。

#### `CLI-05` [P0] 能力层权限与安全治理对齐
- **需求描述**：
  - `cw tool run` 支持传入**语义能力名**（如 `video_timeline_grid`、`video_trim`）或工具名，服务端经能力解析与 `ToolRegistry` 执行；
  - `permission_tier == "dangerous"` 的工具默认禁止通过 `cw tool run` 直接执行（返回退出码 `3` 与清晰说明），保持 F6 治理红线；`capability_matrix.TIER_MAP` 恒为空；
  - 透传 `local_only` / `project_only` 隐私策略与 `proof` 实证边界。
- **验收标准**：
  - 尝试经 CLI 直调 `dangerous` 工具被明确拒绝；调用 `video_timeline_grid` 等只读能力返回精确 JSON 清单。

#### `CLI-06` [P0] 前端顶部栏 `[CLI]` 图标按钮与一键复制提示词小面板
- **需求描述**：
  - `plugins/cli_bridge` 通过 `Contribution(ContributionKind.UI_SLOT, "cli_bridge_launcher", ...)` 注入至 **`shell.topbar-actions`**（最上方顶部栏右侧动作区）：
    - 图标使用受控 **`CliBadge`**（带清晰 **`CLI`** 字样）；
    - `presentation: "button-popover"`，面板宽度 ~440px，打开时通过 `onOpenAction` 自动调用插件自有只读工具 `cli_bridge_info` 获取最新信息（离线/失败时平滑回退到静态默认模板 + 前端当前 `settingsStore.apiBaseUrl` / `authToken`）。
  - 小面板内容（纯声明式 `UILayout`，零前端宿主定制代码）：
    - 顶部状态行：后端连接地址 + 状态徽标 + 就绪阶段 Agent 概览；
    - 3 个 `tabs`：
      1. **通用 Agent 接管**：开箱即用的一整段系统/任务引导提示词，自动内联当前后端 URL、当前 `CLIPWRIGHT_API_TOKEN`（按用户裁定直接内联；未设令牌时省略）、`cw` / `clipwright-cli` 命令与 `SKILL.md` 绝对路径，配一键复制按钮；
      2. **Claude / Codex / OpenClaw**：含一键安装 Skill 命令（`cw skill-doc install`）+ 启动指令，配一键复制按钮；
      3. **单阶段自由调度速查**：含创建任务、用 `video_timeline_grid` 看片、单独运行 `structure/material/edit/animation/audio/quality` 与渲染的常用命令模板，配一键复制按钮。
- **验收标准**：
  - 打开前端首页、项目页、设置页及编辑器页，最上方顶部栏均可见带 `CLI` 字样的图标按钮；
  - 点击展开小面板，切换标签并点击「复制」即可将含当前 URL 与 `CLIPWRIGHT_API_TOKEN` 的完整提示词复制到剪贴板；
  - 禁用 `cli_bridge` 插件后顶部栏 `[CLI]` 按钮立即消失。

#### `CLI-07` [P1] 技能安装与快速提示词生成命令
- **需求描述**：
  - `cw skill-doc path` 输出 `plugins/cli_bridge/SKILL.md` 本地路径；
  - `cw skill-doc print` 打印完整 `SKILL.md` 内容；
  - `cw skill-doc install [--target <dir>]` 将 `SKILL.md` 安全复制安装到目标目录（默认 `~/.agents/skills/clipwright-cli/SKILL.md`），不覆盖已有文件除非显式传 `--force`；
  - `cw prompt [--agent generic|claude|codex|openclaw]` 在终端直接输出与前端小面板同源的接管提示词。
- **验收标准**：
  - 单元测试验证 `skill-doc install` 到临时目录成功落地完整 `SKILL.md`，未传 `--force` 遇到同名文件不静默覆盖。

---

### 4.3 模块三：面向外部 AI 的 `SKILL.md`（`SKILL-01` – `SKILL-02`）

#### `SKILL-01` [P0] 标准 Agent Skill 文档（`plugins/cli_bridge/SKILL.md`）
- **需求描述**：
  - 严格遵循 Agent Skills 规范（YAML frontmatter `name: clipwright-cli` + 高召回 `description` + 渐进式披露）：
    - 1 分钟快速启动（`cw doctor --json`、环境变量与 `--url`/`--token`）；
    - **双模式作战手册**：
      - 模式 A（托管整片）：`cw task create` → `cw task wait --stream` → `cw task questions` / `answer` → `cw task result` → `cw render start`；
      - 模式 B（外部 Agent 自由接管调度各子 Agent）：`cw project create` + `cw workspace upload` → `cw tool run video_timeline_grid` 看片 → `cw agent list` → 按需自由组合 `cw agent run structure|material|edit|animation|audio|quality` + `cw agent blackboard` + `cw agent message/replay` → `cw render start/wait/download`；
    - 常用原子工具速查表（`video_timeline_grid`、`media_probe`、`content_query`、`video_trim`、`generate_mg_batch`、`timeline_view`、`frame_context_sample`）；
    - 常见状态码、降级处置与安全隐私边界说明（`local_only`、`project_only`、`proof` 实证边界、非 `dangerous` 限制）。
- **验收标准**：
  - Frontmatter 合法且精炼；任意外部 AI Agent 仅凭该文件即可完成「健康检查 → 创建任务 → 自由调度单阶段 Agent → 调用工具 → 渲染查询」全链路命令拼接。

#### `SKILL-02` [P1] 文档与 CLI 命令面一致性自动检验
- **需求描述**：
  - 新增自动化测试校验 `plugins/cli_bridge/SKILL.md` 中引用的顶级子命令（`doctor`、`task`、`agent`、`tool`、`skill`、`project`、`workspace`、`edit`、`render`、`persona`、`voice`、`type`、`material`、`plugin`、`provider`、`skill-doc`、`prompt`）全部真实注册在 `cli_bridge` 的命令解析器中，防止后续迭代导致 Skill 过期失效。
- **验收标准**：
  - 自动化测试 `test_cli_skill_doc_matches_commands` 持续通过。

---

## 5. 发布门禁（Release Gates）

| Gate | 名称 | 验证内容与通过门槛 |
|------|------|-------------------|
| **G1** | **前端任意位置扩展与热回收** | 开放式命名空间 `<PluginMount>`、`data-cw-mount` Portal、`button-popover/drawer/modal/floating-dock`、`copyable/tabs/badge` 与 `CliBadge` 全部通过 Vitest 覆盖；既有 17 个 Slot 零回归；禁用插件后顶栏/浮窗 UI 即时卸载。 |
| **G2** | **三层边界与权限红线** | Engine 层（`clipwright/cli.py` 与 `api/plugin.py`）零硬编码 `cli_bridge` 业务命令或插件名白名单；`capability_matrix.TIER_MAP == {}`；插件跨 owner 调工具或调 `dangerous` 工具 100% 返回 `403`；前端所有插件文案经 `asText`/`sanitizeLayout` 收口。 |
| **G3** | **单阶段自由调度与 CLI 端到端闭环** | 通过 FastAPI TestClient/httpx 跑通 `cw doctor --json`、`cw agent list`、`cw agent run <stage>`、`cw agent blackboard`、`cw task create/wait`、`cw tool run video_timeline_grid`、`cw skill-doc install` 全链路，`--json` 输出 100% 合法 JSON，退出码符合 `0/2/3/4/5` 约定。 |
| **G4** | **顶部栏 `[CLI]` 按钮与提示词复制体验** | `cli_bridge` 启用时，主工作台顶栏与编辑器顶栏均呈现带 `CLI` 字样的图标按钮，点击展开小面板、自动填充当前 URL 与 `CLIPWRIGHT_API_TOKEN` 并可一键复制；`SKILL.md` 与 CLI 命令面 100% 对齐。 |
| **G5** | **双仓回归与构建全绿** | 后端相关 `pytest` 套件全通过；前端 `npm run typecheck`、`npx vitest run`、`npm run build` 全绿；所有提交严格遵守单文件原子提交契约。 |

# Clipwright 前端任意位置扩展 & CLI 接管插件总体规划（Plan）

- **日期**：2026-12-30
- **分支**：`feat/zam_cli_frontend_expended`（后端 `J:\Clipwright` @ `7228866b`；前端 `J:\Clipweight-Client` @ `88f07d1`）
- **状态**：Plan 草案（待评审确认后，再进入 PRD / Coding Plan 与代码实施）
- **约束基线**：遵循 [AGENTS.md](../AGENTS.md) 核心架构不变量（#1 柔性主/阶段子 Agent 派发、#11/#12 语义能力解析与工具自声明权限档位且 `TIER_MAP` 恒空、#13 前端渲染经 `asText`/`sanitizeLayout` 收口、#16 run 身份归属隔离、#17 SSE-only、#19 能力归插件），以及单文件原子提交契约。

---

## 1. 目标与核心场景

本次扩展打通两件事，并以 **CLI 插件作为前端任意位置扩展体系的首个生产级标杆插件** 形成闭环：

1. **前端任意位置插件注入体系（Universal Frontend Extension）**：
   - 打破现有 17 个固定 `SlotName` + 页面写死消费逻辑的局限，允许插件在前端**任意命名区域或浮动/页面锚点**声明式（及受控沙箱）注入 UI，并自带完整交互形态（内联、图标按钮触发 Popover 小面板、抽屉、模态框、全局浮窗、沙箱 iframe），禁用/卸载插件后所有注入元素即时干净回收。
2. **外部 Agent 自由接管 Clipwright 的 CLI 插件（`plugins/cli_bridge`）**：
   - 以标准插件形式提供面向任意外部 AI Agent 工具（Claude Code、Codex、OpenClaw、Cursor、Gemini CLI、Shell Agent 等）的 CLI 工具（`clipwright-cli` / `cw`），可自由调度 Clipwright 的**单个阶段子 Agent**（`structure / material / edit / animation / audio / quality`）、**整片托管任务**（`MasterAgent`）、**45+ 原子能力工具**（含 `video_timeline_grid`）、**技能、工作区素材、剪辑提案、渲染队列与插件/供应商管理**。
   - 该插件自身通过前端任意位置扩展体系，在全站持久可见区域注入一个**带 `CLI` 字样图标的按钮**；用户点击后原地展开一个小面板，可切换场景并**一键复制提示词**直接交给自己的外部 Agent 接管 Clipwright。
   - 配套交付标准 **`SKILL.md`**，教会外部 AI Agent 如何正确发现、调度、流式观察、处理人工确认/降级与遵守安全边界。

---

## 2. 现状盘点与痛点分析

### 2.1 前端插件现状（`J:\Clipweight-Client`）

- 已有基础扎实：[`slots.ts`](https://github.com/Zam233/Clipweight_Client/blob/88f07d1/src/features/plugins/slots.ts)（17 个内置 slot + 38 个白名单 lucide 图标 + `evalVisibleWhen`）、[`Slot.tsx`](https://github.com/Zam233/Clipweight_Client/blob/88f07d1/src/features/plugins/Slot.tsx)、[`PluginLayoutRenderer.tsx`](https://github.com/Zam233/Clipweight_Client/blob/88f07d1/src/features/plugins/PluginLayoutRenderer.tsx)（14 种声明式控件 + `sanitizeLayout`）、[`PluginBundleFrame.tsx`](https://github.com/Zam233/Clipweight_Client/blob/88f07d1/src/features/plugins/PluginBundleFrame.tsx)（CSP 沙箱 iframe）、[`AppOverlayHost.tsx`](https://github.com/Zam233/Clipweight_Client/blob/88f07d1/src/features/plugins/AppOverlayHost.tsx)、[`pluginApiGuard.ts`](https://github.com/Zam233/Clipweight_Client/blob/88f07d1/src/features/plugins/pluginApiGuard.ts)（受限后端代理）。
- **4 个关键局限**：
  1. **挂载位置写死**：`isSlotName()` 硬拒绝不在 17 个枚举中的 slot 名；非面板类扩展点（导航、工具栏、浮层等）各自在页面手写消费代码，新位置必须改宿主源码。
  2. **缺少通用触发器形态**：当前 `<Slot>` 只能原地渲染一整块面板卡片或 iframe，无法通过纯声明式贡献渲染「一个图标按钮 → 点击展开小面板（Popover / Drawer / Modal）」的轻交互入口。
  3. **缺少提示词/代码复制原语**：`UIWidget` 仅有表单与文本，缺少只读代码块 + 一键复制（`copyable`）、多标签切换（`tabs`）、状态徽标（`badge`）以及带短文字徽标（如 `CLI`）的复合图标。
  4. **无跨页面任意锚点机制**：缺少基于全站语义挂载点 + DOM 锚点 Portal 的统一渲染宿主（`<PluginMount>` + `<PluginPortalHost>`），插件无法灵活落位到侧栏底栏、顶栏动作区、页面页头、浮动停靠角或组件内任意预留/动态锚点。

### 2.2 后端插件与外部调度现状（`J:\Clipwright`）

- 已有基础扎实：[`contribution.py`](../clipwright/plugins/contribution.py)（统一贡献门面 + 声明即授权）、[`api/plugin.py`](../clipwright/api/plugin.py)（`/api/plugin/contributions` 与受限代理 `/api/plugin/proxy/{plugin_id}/{method}`）、48 个 API 路由模块覆盖项目/工作区/任务/工具/技能/渲染/人格/音色/字幕/插件等绝大多数能力。
- **3 个关键缺口**：
  1. **无 CLI 入口与 CLI 插件扩展点**：[`pyproject.toml`](../pyproject.toml) 尚无 `[project.scripts]` 命令行入口；`ContributionKind` 尚无 CLI 扩展贡献类型。
  2. **缺少单阶段子 Agent 直接调度 API**：[`api/task.py`](../clipwright/api/task.py) 支持整片 `AgentKernel` 任务生命周期（建单/事件/SSE/追问/重放），但外部 Agent 若想**自己当总导演、按需单独调用某一个阶段子 Agent**（例如只跑 `material` 或只跑 `edit` / `animation` / `quality` 并读写同一任务黑板与产物），目前缺少直接暴露 [`stage_subagent.py`](../clipwright/services/stage_subagent.py) `run_stage` 的受控 HTTP 端点。
  3. **受限代理动作面过窄**：[`api/plugin.py`](../clipwright/api/plugin.py) 的 `_PLUGIN_PROXY_ALLOWED` 目前只服务 `tool` 与 `headless_chrome` 的 `probe/install`，需让插件可安全暴露自己声明的只读查询工具（如动态生成 CLI 提示词与连接状态），而不放宽宿主写接口。

---

## 3. 核心架构设计：严格区分「Engine 层」「能力层」「插件层」

```mermaid
flowchart TB
    subgraph EXT["外部 Agent 生态（Claude Code / Codex / OpenClaw / Cursor / 任意 Shell Agent）"]
        EXT_AGENT["外部 AI Agent（阅读 SKILL.md）"]
    end

    subgraph FE["前端宿主 J:\\Clipweight-Client"]
        MOUNT["通用挂载体系：<PluginMount> + <PluginPortalHost>（保留 17 核心 Slot + 开放命名空间锚点）"]
        PRES["通用展示形态：inline / button-popover / button-drawer / button-modal / floating-dock / bundle-iframe"]
        CLI_BTN["插件注入的 [CLI] 图标按钮 → 点击展开提示词小面板（一键复制）"]
        MOUNT --> PRES --> CLI_BTN
    end

    subgraph PLUGIN["插件层 plugins/cli_bridge/（可热插拔，禁用即全回收）"]
        CLI_MAIN["CliBridgePlugin (api_version=2, 声明即授权)"]
        CLI_CMDS["CLI 命令套件（11 大命令域，HTTP+SSE，--json / --stream）"]
        CLI_UI["声明式 UI_SLOT 贡献（CLI 按钮 + 提示词小面板）"]
        CLI_SKILL["SKILL.md（标准外部 Agent 使用技能文档）"]
        CLI_MAIN --> CLI_CMDS & CLI_UI & CLI_SKILL
    end

    subgraph CAP["能力层 clipwright/tool · skill · agents · providers"]
        CAP_RES["capabilities.py 语义能力解析（TIER_MAP 恒空）"]
        TOOLS["45+ 原子 Tool（含 video_timeline_grid）+ 4+ Skill"]
        AGENTS["7 个阶段子 Agent（structure/material/edit/animation/audio/quality/requirements）"]
        CAP_RES --> TOOLS & AGENTS
    end

    subgraph ENGINE["Engine 层 clipwright/services · api · plugins · schema（不可插件化内核）"]
        KERNEL["AgentKernel + stage_subagent + task_blackboard + SSE + Workspace"]
        CONTRIB["ContributionRegistry（唯一扩展门面）+ 极薄 CLI 壳 clipwright-cli"]
        AUTH["鉴权 CLIPWRIGHT_API_TOKEN + 权限档位治理 + 受限代理"]
        KERNEL & CONTRIB & AUTH
    end

    EXT_AGENT -->|"执行 clipwright-cli"| CONTRIB
    CONTRIB -->|"加载已启用 CLI 插件贡献"| CLI_CMDS
    CLI_CMDS -->|"HTTP + SSE (Bearer Token)"| AUTH
    AUTH --> KERNEL
    KERNEL --> CAP_RES
    CLI_UI -.->|"/api/plugin/contributions"| MOUNT
```

### 3.1 三层职责红线（禁止越界）

| 层级 | 所属位置 | 只做什么（职责边界） | 绝对不做什么（红线） |
|------|---------|---------------------|---------------------|
| **Engine 层（内核）** | `clipwright/plugins/`、`clipwright/services/`、`clipwright/api/`、`clipwright/cli.py`（极薄壳）、`src/features/plugins/`（前端通用挂载宿主） | 1. 统一扩展契约（`ContributionRegistry` + `CLI_EXTENSION` / 开放式 `UI_SLOT` 校验）；<br>2. 任务状态机、黑板、阶段子 Agent 运行时（新增受控阶段直调端点 `POST /api/task/{task_id}/stages/{stage}/run`）；<br>3. 极薄 CLI 引导壳（发现并分发插件注册的命令组）；<br>4. 鉴权、隐私策略、受限代理与 SSE 传输；<br>5. 前端 `<PluginMount>` / `<PluginPortalHost>` / 通用控件与形态渲染器。 | **不**在 Engine 或前端宿主里写死任何 CLI 业务子命令、提示词文案或「CLI 按钮」专属组件；**不**在 `capability_matrix.TIER_MAP` 写硬编码映射；**不**允许插件绕过鉴权或直调 `dangerous` 工具。 |
| **能力层** | `clipwright/tool/`、`clipwright/skill/`、`clipwright/agents/`、`clipwright/providers/` | 持有全部原子能力工具（自声明 `capability` 与 `permission_tier`）、可组合技能与阶段子 Agent，对外通过语义能力名与结构化 Schema 提供能力。 | **不**耦合 CLI 参数解析、终端格式化或前端弹窗展示；不感知调用方是内置 MasterAgent 还是外部 CLI Agent。 |
| **插件层** | `plugins/cli_bridge/` | 1. 完整实现外部 Agent 接管 CLI 命令树、输出格式化（JSON / NDJSON / 人类可读表）、退出码与重试；<br>2. 声明式贡献前端 `CLI` 图标按钮 + 小面板 UI（通过受限只读工具拉取当前环境信息与组装提示词）；<br>3. 维护并分发 `SKILL.md`（供外部 Agent 阅读或一键安装）；<br>4. 在 `plugin.yaml` 完整声明所有贡献 id，禁用后前端按钮与 CLI 桥接能力同步下线。 | **不**直接 `import` 并篡改内部全局状态或绕过 HTTP/能力层契约；**不**向前端或提示词输出明文 `CLIPWRIGHT_API_TOKEN`；**不**在前端注入未沙箱化的任意 JS。 |

---

## 4. 模块一设计：前端任意位置插件注入体系

### 4.1 开放式挂载点（Universal Mount System）

1. **兼容既有 17 个 Slot，放开合法点分命名空间**：
   - `SlotName` 保留现有 17 个内置常量作为核心提示；新增 `MountId` 校验规则：`isValidMountId(id)` 允许既有 17 个 Slot **或** 符合 `^[a-z][a-z0-9_-]*(\.[a-z0-9_-]+)+$`（总长 ≤ 80，禁保留字与特殊字符）的任意扩展挂载点。
   - 后端 `/api/plugin/contributions` 同步放行合法命名空间 `slot`（仍拦截非法字符串与未授权 `admin_only`）。
2. **全站标准化挂载锚点铺设 + 任意 DOM Portal 注入**：
   - 新增通用组件 `<PluginMount id="..." context={...} className="..." />`：一行代码即可把任意区域变成插件可注入位置；同时支持在页面组件上标注 `data-cw-mount="<id>"`，由全局 `<PluginPortalHost />` 监听并经 React Portal 投递插件渲染结果（真正实现「全站任意声明锚点均可被插件挂载，无需修改宿主业务渲染器」）。
   - 首期在全站关键区域预埋通用 `<PluginMount>` 锚点：
     - **全局外壳**：`shell.sidebar-header`、`shell.sidebar-footer`（CLI 图标按钮默认挂载点，全站常驻、侧栏折叠/展开态自适应）、`shell.topbar-actions`、`shell.floating.bottom-right`、`shell.floating.top-right`
     - **各核心页面**：`home.header-actions`、`create.header-actions`、`projects.toolbar`、`editor.header-actions`、`editor.canvas-overlay`、`export.header-actions`、`settings.header-actions`
   - **路由与上下文过滤**：扩展 `SlotContribution` 可选字段 `routePattern`（如 `"/editor/*"` 或 `"*"`，纯前缀/通配匹配，禁止正则 ReDoS），并将当前 `pathname`、`projectId`、`taskId` 注入 `SlotVisibilityContext`，让插件精确控制出现在「全站」还是「特定页面/状态」。

### 4.2 通用展示形态与安全控件扩展

1. **`presentation` 展示形态（纯声明式，零宿主业务耦合）**：
   - `inline`（默认，兼容既有 `<Slot>`）
   - `button-popover`：渲染紧凑触发按钮（支持白名单 `icon` + 可选 `iconBadge` 短文字，如终端框内显示 **`CLI`**，支持侧栏折叠/展开自适应）→ 点击原地弹出 Radix `Popover` 小面板（支持自定义宽度 `width`、标题与关闭按钮，内部渲染声明式 `UILayout` 或受控 `PluginBundleFrame`）。
   - `button-drawer` / `button-modal`：按钮触发侧边抽屉或居中弹窗（自动接入 `useModalKeybindingGuard` 防止触发编辑器单键快捷键）。
   - `floating-dock`：全局角落悬浮胶囊按钮 + 展开面板。
2. **`PluginLayoutRenderer` 新增安全声明式控件**：
   - `copyable`（只读代码/提示词框 + 一键复制按钮 + 2 秒「已复制」反馈，支持 `content` 静态值或 `contentField` 绑定动态拉取结果，支持最大高度滚动）
   - `tabs`（声明式多标签切换容器，每个 tab 内嵌标准 `UIWidget[]`）
   - `badge`（语义状态徽标：`ok | warn | error | neutral`）与 `divider`（分割线）
   - 支持面板打开时自动执行只读 `onOpenAction`（仅允许受限代理的 `GET` / `read` 档只读工具，如加载最新连接状态与动态提示词，绝不触发写操作或弹窗确认疲劳）。
3. **带 `CLI` 字样的图标原语（`SlotIcon` 扩展）**：
   - 在 `SlotIcon.tsx` 新增受控复合图标支持（例如内置白名单图标 `CliBadge` 或通用 `badgeText` 属性：在统一设计的圆角终端框 SVG 内精确排版等宽 **`CLI`** 字样），既满足本次 CLI 按钮高辨识度要求，又保持图标体系 100% 白名单可控、无任意 SVG XSS 风险。

---

## 5. 模块二设计：外部 Agent 接管用 CLI 插件（`plugins/cli_bridge`）

### 5.1 Engine 层最小必要补齐

1. **单阶段子 Agent 直接调度 API（`clipwright/api/task.py`）**：
   - `GET /api/task/stages`：返回全部可调度阶段（`requirements / structure / material / edit / animation / audio / quality`）的说明、期望输入键、产物产出键与是否支持时间线写入。
   - `POST /api/task/{task_id}/stages/{stage}/run`：允许外部 Agent 在指定任务工作区与黑板上下文下，独立运行某一个阶段子 Agent（支持 `brief`、`inputs`、`input_refs`、`timeout_sec`、`refresh`），直接走既有 `stage_subagent.run_stage`，返回完整 `AgentResult`（`run_id`、`attempt`、`status`、`summary`、`outputs`、`writes`、`needs`、`degradations`、`report_path`），并实时写入 `task_events` 与黑板（严格复用不变量 #16 run 归属与独立 `run_id/attempt`）。
   - `GET /api/task/{task_id}/blackboard`：只读查看当前任务黑板摘要与已产出 artifact 索引，便于外部 Agent 决定下一步调度哪个阶段或传什么 `input_refs`。
2. **CLI 插件贡献点与极薄引导壳**：
   - 在 `ContributionKind` 新增 `CLI_EXTENSION = "cli_extension"`（或将 CLI 命令树与插件自身生命周期绑定：启用 `cli_bridge` 插件即提供完整命令；未启用/禁用时 `clipwright-cli` 明确提示插件已禁用并退出）。
   - 在 `pyproject.toml` 注册 `[project.scripts]` 入口：`clipwright-cli = "clipwright.cli:main"`（别名 `cw = "clipwright.cli:main"`），`clipwright/cli.py` 仅做配置解析与向已启用 `CLI_EXTENSION` 插件委托分发（纯引导壳，约 80 行）。
3. **受限只读能力供前端面板使用**：
   - `plugins/cli_bridge` 注册一个 `permission_tier="read"` 的只读工具 `cli_bridge_info`（在 `plugin.yaml` 声明，经现有 `/api/plugin/proxy/cli_bridge/post` `action=tool` 即可调用，无需为只读查询单独开放新写代理），返回：CLI 安装状态、当前后端服务 URL、已启用阶段 Agent 列表、`SKILL.md` 路径与按模板生成的安全提示词文本（含 `$CLIPWRIGHT_API_TOKEN` 占位符，绝不含明文密钥）。

### 5.2 CLI 命令面设计（覆盖 Clipwright 绝大多数能力）

所有命令统一支持全局参数：`--url`（默认 `CLIPWRIGHT_API_URL` 或 `http://localhost:8080`）、`--token`（默认 `CLIPWRIGHT_API_TOKEN`，绝不打印进日志）、`--json`（纯 JSON 输出，面向 Agent 解析）、`--quiet`、`--timeout`。

| 命令域 | 核心子命令 | 能力说明 |
|-------|-----------|---------|
| **系统诊断** | `status` / `health` / `doctor` | 检查后端连通性、鉴权有效性、FFmpeg/浏览器/Mongo/已启用插件与可用 Provider |
| **任务托管（Master）** | `task create / list / get / events [--stream] / wait / pause / resume / cancel / inject / questions / answer / result / to-project` | 启动或接管整片 MasterAgent 创作任务，支持 NDJSON 流式监听 SSE、人工问答交互与转存项目 |
| **阶段 Agent 自由调度** | `agent list` / `agent run <stage> --task <id> [--brief ...] [--inputs ...] [--input-refs ...]` / `agent runs` / `agent inspect` / `agent message` / `agent replay` / `agent blackboard` | **核心接管能力**：外部 Agent 充当总编导，按任意顺序自由调用 `structure / material / edit / animation / audio / quality` 任一阶段，查黑板、追问、重放与接力 |
| **原子能力工具** | `tool list [--tier ...]` / `tool schema` / `tool run <capability_or_name> [--params ...]` / `tool jobs` | 直接调用 45+ 原子能力（如 `video_timeline_grid` 切时间轴网格看片、`media_probe`、`content_query`、`video_trim`、`generate_mg_batch`、`frame_context_sample` 等）；`dangerous` 档默认拒绝直调 |
| **可组合技能** | `skill list` / `skill run <skill_name> [--params ...]` | 调用 `generate_captions`、`dub_script`、`analyze_video_structure`、`analyze_audio_rhythm` 等高级技能 |
| **项目与工作区** | `project list / get / create / delete / memory / timeline`；`workspace tree / upload / media-tree / index / artifacts / read-artifact` | 全生命周期管理项目、上传素材、触发内容索引、查看工作区与读写产物 |
| **智能剪辑与字幕** | `edit proposals list\|create\|apply\|undo`、`edit speech-plan`、`edit edl-apply`、`subtitle ...` | 局部剪辑提案预览/应用/撤销、口播语义剪辑、EDL 应用与字幕管线 |
| **渲染与导出** | `render presets / backends / start / queue / status / wait [--stream] / download` | 启动成片渲染、流式跟踪进度并下载成片 |
| **创作资产目录** | `persona list\|get`、`voice list\|tts`、`type list\|get`、`material search` | 查询人格、音色、视频类型规范与素材源搜索 |
| **插件与模型** | `plugin list / health / contributions / enable / disable`、`provider list / schemas` | 查看/启停插件、检查模型/TTS/视觉供应商状态 |
| **Agent 技能分发** | `skill-doc path / print / install [--target <dir>]`、`prompt [--agent generic\|claude\|codex\|openclaw]` | 输出或一键安装 `SKILL.md`，或生成即拿即用的接管提示词 |

### 5.3 前端注入的 CLI 按钮与小面板体验

- **挂载位置**：`plugins/cli_bridge` 通过 `Contribution(ContributionKind.UI_SLOT, "cli_bridge_launcher", ...)` 注入至 `shell.sidebar-footer`（全站每个页面左侧栏底部常驻，位于健康状态/设置上方；侧栏展开时显示 **`[CLI]` 图标 +「Agent CLI」**，折叠时显示紧凑 **`[CLI]` 图标 + Tooltip**）。
- **点击展开小面板（`presentation: "button-popover"`）**：
  - 顶部状态条：后端地址 + 在线状态徽标 + 已就绪阶段 Agent 数；
  - 多标签提示词切换（`tabs`）：
    1. **快速接管（通用 Agent）**：含 CLI 路径/命令、当前后端地址、环境变量说明与 `SKILL.md` 引导，一键复制即可粘贴给任意外部 Agent；
    2. **Claude Code / Codex / OpenClaw**：给出安装 `SKILL.md` 的一行命令 + 启动接管指令；
    3. **单阶段自由调度示例**：演示如何让外部 Agent 单独调用 `video_timeline_grid` 看片、`agent run material`、`agent run edit`、`render start`；
  - 每个标签页内置 `copyable` 代码框与一键复制按钮（零明文密钥泄露）。
- **生命周期验证**：在管理页禁用 `cli_bridge` 插件 → `invalidatePluginSlots()` 广播 → 侧栏 **`[CLI]`** 按钮立即消失，无需刷新页面；重新启用 → 按钮即刻恢复。

### 5.4 `SKILL.md` 规范设计

- 存放路径：`plugins/cli_bridge/SKILL.md`（同步可通过 `clipwright-cli skill-doc install` 安装到用户的 `~/.agents/skills/clipwright-cli/SKILL.md` 或项目 `.agents/skills/`）。
- 结构遵循 Agent Skills 最佳实践（渐进式披露）：
  1. YAML frontmatter：`name: clipwright-cli` + 精准触发 `description`（涵盖视频剪辑/编排、多阶段 Agent 调度、素材检索、动画制作、字幕渲染、接管 Clipwright 等中英文触发场景）；
  2. 快速上手与鉴权（`CLIPWRIGHT_API_URL` / `CLIPWRIGHT_API_TOKEN`、`clipwright-cli doctor --json`）；
  3. **两种核心工作模式**：
     - 模式 A（托管整片）：`task create` → `task wait --stream` → 处理 `waiting_user` 问答 → `render start`；
     - 模式 B（外部 Agent 充当总导演，自由调度各子 Agent）：上传素材 → 用 `tool run video_timeline_grid` 看片 → 按需串联/重跑 `agent run structure / material / edit / animation / audio / quality` → 读黑板/产物复核 → `render start`；
  4. 命令速查表、标准 JSON 返回结构、退出码约定（0/2/3/4/5）与错误处理；
  5. 安全与隐私红线（不硬编码密钥、遵守 `local_only` / `project_only`、尊重 `proof` 实证边界、不绕过 `dangerous` 档位）。

---

## 6. 分阶段推进路线图（Milestones）

| 阶段 | 核心内容 | 涉及仓库 | 验收标志 |
|------|---------|---------|---------|
| **Phase 1：前端任意位置扩展底座** | 开放式 `MountId` 校验、`<PluginMount>` + `<PluginPortalHost>`、全站锚点铺设、`button-popover` / `drawer` / `modal` / `floating-dock` 形态、`copyable` / `tabs` / `badge` 控件、`CLI` 字样图标原语 | `J:\Clipweight-Client` + `J:\Clipwright`（`/contributions` 透传） | 既有 17 个 Slot 零回归；任意合法命名空间挂载点可渲染按钮+弹窗并安全收口，禁用插件即时消失 |
| **Phase 2：Engine 层最小支撑（单阶段直调 & CLI 引导壳）** | `GET /api/task/stages`、`POST /api/task/{task_id}/stages/{stage}/run`、`GET /api/task/{task_id}/blackboard`、`ContributionKind.CLI_EXTENSION`、`clipwright/cli.py` 极薄壳与 `pyproject.toml` 脚本入口 | `J:\Clipwright` | HTTP 可独立运行任意阶段子 Agent 并落盘 `run_id` 与黑板；`clipwright-cli` 能发现并分发插件命令 |
| **Phase 3：CLI 扩展插件（`plugins/cli_bridge`）** | 实现 `CliBridgePlugin`（声明即授权）、11 大命令域（`--json` / `--stream` / 退出码）、只读 `cli_bridge_info` 工具、前端 `shell.sidebar-footer` **`[CLI]`** 图标按钮 + 提示词复制小面板 | `J:\Clipwright` | 外部进程通过 `clipwright-cli` 跑通建项目→传素材→网格看片→自由调度子 Agent→渲染全流程；前端点击 `[CLI]` 展开小面板可一键复制提示词；禁用插件按钮即刻消失 |
| **Phase 4：`SKILL.md` 与端到端联调验收** | 编写 `plugins/cli_bridge/SKILL.md`、实现 `skill-doc print/install`、补齐前后端单元/集成/浏览器联调测试与全量门禁 | 双仓 | 前后端测试/构建全绿；真实模拟外部 Agent 依据 `SKILL.md` 调通 CLI；`TIER_MAP == {}` 且单文件提交 100% 合规 |

---

## 7. 待你确认的 4 个设计拍板点（进入 PRD & Coding Plan 前）

1. **CLI 可执行命令名**：建议主命令 `clipwright-cli`，短别名 `cw`（也可同时支持 `python -m clipwright.cli`），方便各种 Agent 终端调用，你是否偏好其他名字（如 `clipwright`）？
2. **CLI 按钮默认位置**：建议默认注入在全站持久左侧栏底部 `shell.sidebar-footer`（展开态「`[CLI]` Agent CLI」，折叠态紧凑 `[CLI]` 图标，全站所有页面可见且不挤压画布），同时前端扩展体系本身支持任意其他锚点（顶栏/浮窗/编辑器等）。这个默认位置是否符合预期？
3. **前端任意位置注入的自由度 vs 安全边界**：
   - 默认档：**开放式命名空间 `<PluginMount>` + 声明式 `UILayout` / `presentation`（Popover/Drawer/Modal/Floating）+ `data-cw-mount` Portal**（零任意 JS、防 XSS、全自动 `asText` 收口）；
   - 高级档：保留并增强 **沙箱 iframe（`PluginBundleFrame`）**，供确需自定义交互画面的插件使用（仍走 CSP + 受限后端代理）。
   - 不开放「未沙箱化的第三方任意 JS 直接注入宿主 window/React 树」以保护主应用稳定性与凭据安全。你是否认可这个安全分级？
4. **前端提示词里是否包含 Token**：默认**不包含明文 `CLIPWRIGHT_API_TOKEN`**（用 `$CLIPWRIGHT_API_TOKEN` 环境变量占位符 + 配置说明），防止用户误把含密钥的提示词粘贴到公共聊天/日志里；仅自动填充当前后端 URL 与本地命令路径。是否认可？

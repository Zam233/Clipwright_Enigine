# Clipwright 前端任意位置扩展 & CLI 接管插件 Coding Plan

- **日期**：2026-12-30
- **分支**：`feat/zam_cli_frontend_expended`
- **对应文档**：
  - Plan：[cli-and-frontend-extension-plan-2026-12-30.md](./cli-and-frontend-extension-plan-2026-12-30.md)
  - PRD：[cli-and-frontend-extension-prd-2026-12-30.md](./cli-and-frontend-extension-prd-2026-12-30.md)
- **前置基线**：
  - 后端 `J:\Clipwright`：`7228866b`（PRD 提交：`a1516c5c`）
  - 前端 `J:\Clipweight-Client`：`88f07d1`
- **提交纪律**：双仓均严格遵守单文件原子提交契约（每改动 1 个文件立即 `git add -- <file> && git commit --only -m "<type>(<scope>): <说明>" -- <file>`，不自动 `git push`）。

---

## 1. 三层架构与文件分布蓝图

| 层级 | 仓库与目录 | 新增/修改文件 | 核心职责 |
|------|-----------|--------------|---------|
| **Engine 层（后端内核）** | `J:\Clipwright` | `clipwright/plugins/contribution.py`、`contribution_dispatch.py`、`api/plugin.py`、`api/task.py`、`[新建] clipwright/cli.py`、`pyproject.toml` | 统一贡献门面（新增 `CLI_EXTENSION`）、通用插件自有工具代理、单阶段子 Agent 直接调度 API、极薄 CLI 引导壳（零硬编码业务命令） |
| **Engine 层（前端扩展宿主）** | `J:\Clipweight-Client` | `src/features/plugins/{slots,types,SlotIcon,PluginLayoutRenderer,PluginBundleFrame,Slot,usePluginSlots,executePluginAction,pluginApiGuard}.ts(x)`、`[新建] PluginMount.tsx`、`[新建] PluginPortalHost.tsx`、`src/layouts/{AppShellLayout,AppSidebar,EditorLayout}.tsx`、`src/features/timeline/components/EditorToolbar.tsx`、`src/App.tsx` | 开放命名空间挂载点、`data-cw-mount` Portal、`button-popover/drawer/modal/floating-dock` 形态、`copyable/tabs/badge/divider` 控件、`CliBadge` 图标、最上方顶部栏 `shell.topbar-actions` 挂载（零硬编码 CLI 业务） |
| **能力层** | `J:\Clipwright` | 复用现有 `clipwright/tool/`、`clipwright/skill/`、`clipwright/agents/`、`clipwright/tool/capabilities.py` | 45+ 原子工具（含 `video_timeline_grid`）、4+ Skill、7 个阶段子 Agent；`TIER_MAP` 恒为空 |
| **插件层（CLI 插件）** | `J:\Clipwright/plugins/cli_bridge/` | `[新建] plugin.yaml`、`main.py`、`client.py`、`prompt_builder.py`、`commands/*.py`、`SKILL.md` | 完整实现 `clipwright-cli`/`cw` 11 大命令域、只读工具 `cli_bridge_info`、向 `shell.topbar-actions` 声明式注入 `[CLI]` 按钮 + 一键复制提示词小面板、维护并分发 `SKILL.md` |

---

## 2. 里程碑规划与依赖关系

| 里程碑 | 目标 | 核心交付物 | 前置依赖 | 覆盖 PRD / Gate |
|--------|------|------------|----------|-----------------|
| **M0** | Engine 层插件契约、通用代理与 CLI 极薄壳 | `ContributionKind.CLI_EXTENSION` + `CliExtensionRegistry`、`/contributions` 透传新字段、`api/plugin.py` 通用自有非危险工具代理、`clipwright/cli.py` + `pyproject.toml` 入口 | 无 | `FE-05`, `CLI-01`, `CLI-05`, `G2` |
| **M1** | 单阶段子 Agent 自由调度后端 API | `GET /api/task/stages`、`POST /api/task/{task_id}/stages/{stage}/run`、`GET /api/task/{task_id}/blackboard` + 集成测试 | 无（可与 M0 并行） | `CLI-02`, `G3` |
| **M2** | 前端任意位置插件扩展体系 & 最上方顶部栏锚点 | 开放 `MountId` & `routePattern`、`CliBadge` 图标、`copyable/tabs/badge/divider` & `onOpenAction`、`PluginMount` & `PluginPortalHost`、`AppShellLayout` & `EditorToolbar` 顶部栏 `shell.topbar-actions` + Vitest 测试 | M0（`/contributions` 透传契约） | `FE-01`–`FE-06`, `G1`, `G4`, `G5` |
| **M3** | CLI 扩展插件 `plugins/cli_bridge` 完整实现 | `plugin.yaml`、`main.py`、`client.py`（HTTP+SSE/NDJSON/退出码）、11 大命令域、`cli_bridge_info` 只读工具、顶部栏 `[CLI]` 图标按钮与三标签复制小面板 + 单测/集成测试 | M0, M1, M2 | `CLI-01`, `CLI-03`–`CLI-07`, `G2`–`G4` |
| **M4** | `SKILL.md`、一致性测试与双仓全量门禁验收 | `plugins/cli_bridge/SKILL.md`、命令一致性检验测试、双仓 `pytest` + `typecheck / vitest / build` + 单文件提交审计 | M3 | `SKILL-01`, `SKILL-02`, `G1`–`G5` |

---

## 3. 核心契约与接口规格

### 3.1 前端扩展贡献 Schema（`SlotContribution` 扩展）

保持向后兼容，在 [`slots.ts`](https://github.com/Zam233/Clipweight_Client/blob/88f07d1/src/features/plugins/slots.ts) 与后端 [`api/plugin.py`](../clipwright/api/plugin.py) `/api/plugin/contributions` 透传下列可选字段：

```ts
export type MountPresentation =
  | 'inline'
  | 'button-popover'
  | 'button-drawer'
  | 'button-modal'
  | 'floating-dock'
  | 'bundle-iframe';

export interface SlotTriggerSpec {
  label?: string;          // 按钮文案（如 "CLI" 或 "Agent CLI"）
  tooltip?: string;        // 悬浮提示
  icon?: string;           // 白名单图标名（含新增 "CliBadge"）
  badgeText?: string;      // 可选短文字徽标（<=4 字符纯字母数字，如 "CLI"）
  variant?: 'ghost' | 'outline' | 'primary';
  compact?: boolean;       // 紧凑尺寸（顶栏/工具栏适用）
}

export interface SlotPanelSpec {
  title?: string;
  subtitle?: string;
  width?: number;          // px，宿主夹紧在 [280, 680]
  side?: 'top' | 'right' | 'bottom' | 'left';
  align?: 'start' | 'center' | 'end';
  refreshable?: boolean;   // 面板头部是否显示只读刷新按钮
}

export interface SlotContribution {
  slot: string;            // 既有 17 个 SlotName 或合法点分 MountId
  id: string;
  title: string;
  kind?: string;
  owner?: string;
  order?: number;
  icon?: string;
  visibleWhen?: string;
  routePattern?: string;   // "*" | "/editor/*" | "/projects"（纯前缀/通配，禁正则）
  presentation?: MountPresentation;
  trigger?: SlotTriggerSpec;
  panel?: SlotPanelSpec;
  onOpenAction?: UIAction; // 仅允许 GET/read 档插件自有只读工具，面板打开时自动执行
  layout?: SlotLayout;
  payload?: Record<string, unknown>;
}
```

开放式 `MountId` 校验规则：
```ts
const DYNAMIC_MOUNT_RE = /^[a-z][a-z0-9_-]*(\.[a-z0-9_-]+)+$/;
export function isValidMountId(value: unknown): value is string {
  if (typeof value !== 'string') return false;
  const s = value.trim();
  if (!s || s.length > 80) return false;
  return (SLOT_NAMES as readonly string[]).includes(s) || DYNAMIC_MOUNT_RE.test(s);
}
```

### 3.2 `UIWidget` 新增安全声明式控件（[`types.ts`](https://github.com/Zam233/Clipweight_Client/blob/88f07d1/src/features/plugins/types.ts)）

```ts
export interface UICopyable extends UIWidgetBase {
  type: 'copyable';
  label?: string;
  content?: string;          // 静态内容
  contentField?: string;     // 绑定 UIRenderState[contentField]（动态拉取）
  copyLabel?: string;        // 默认 "复制"
  copiedLabel?: string;      // 默认 "已复制"
  maxHeight?: number;        // px，默认 220，超出可滚动
  monospace?: boolean;       // 默认 true
}

export interface UITabItem {
  id: string;
  label: string;
  children: UIWidget[];
}

export interface UITabs extends UIWidgetBase {
  type: 'tabs';
  defaultTab?: string;
  items: UITabItem[];
}

export interface UIBadge extends UIWidgetBase {
  type: 'badge';
  text?: string;
  textField?: string;
  tone?: 'ok' | 'warn' | 'error' | 'neutral';
}

export interface UIDivider extends UIWidgetBase {
  type: 'divider';
}
```

### 3.3 单阶段子 Agent 直接调度 API（[`clipwright/api/task.py`](../clipwright/api/task.py)）

1. **`GET /api/task/stages`**
   - 返回：`{"stages": [{"stage": "structure", "description": "...", "typical_inputs": [...], "writes": [...], "timeline_writer": false}, ...]}`
2. **`POST /api/task/{task_id}/stages/{stage}/run`**
   - 请求体 `StageRunBody`：
     ```python
     class StageRunBody(BaseModel):
         brief: str = ""
         inputs: dict[str, Any] = Field(default_factory=dict)
         input_refs: list[str] = Field(default_factory=list)
         expect: dict[str, Any] = Field(default_factory=dict)
         timeout_sec: float = 0.0
         refresh: bool = False
     ```
   - 执行路径：校验 `stage in STAGE_NAMES` → `_enforce_task_owner(request, task_id)` → 组装 `StageSpec(run_id=..., attempt=next_attempt, ...)` → 调用 `stage_subagent.run_stage(task_id, spec)` → 返回 `AgentResult.model_dump(mode="json")`。
3. **`GET /api/task/{task_id}/blackboard`**
   - 校验 `_enforce_task_owner(request, task_id)` → 返回当前任务黑板所有键的摘要、类型与 artifact 路径索引（大值自动截断预览，避免爆响应）。

### 3.4 通用插件自有非 `dangerous` 工具代理（[`clipwright/api/plugin.py`](../clipwright/api/plugin.py)）

- 在 `plugin_proxy` 中保留既有 `_PLUGIN_PROXY_ALLOWED`（兼容 `headless_chrome` 的 `probe/install`），同时对 `method == "post"` 且 `action == "tool"` 放宽为通用策略：
  - 只要 `plugin_id` 已加载且启用、`_contribution_owned_by(plugin_id, body.contribution_id)` 为真、`_plugin_owns_tool(plugin_id, name)` 为真、且 `tool.permission_tier != "dangerous"`，即放行执行该插件**自有**工具；
  - 任何试图调用其他插件工具、内置工具或 `dangerous` 档工具的请求仍一律返回 `403`。
- 前端 `executePluginAction` 区分确认规则：若前端贡献显式声明 `onOpenAction` 或只读加载动作（`readOnlyAction: true`），经后端执行时服务端校验 `tier == "read"` 才允许无交互只读执行；写/付费按钮仍要求用户确认。

### 3.5 CLI 插件扩展契约与标准返回信封

1. **Engine 贡献点**：`ContributionKind.CLI_EXTENSION = "cli_extension"`，由 `CliExtensionRegistry` 管理 `owner -> CliExtensionSpec(name, version, build_parser, dispatch, commands_meta)`。
2. **极薄引导壳（`[新建] clipwright/cli.py`）**：
   - `main(argv=None) -> int`：初始化轻量插件发现/加载（仅加载声明了 `cli_extension` 且处于启用状态的插件，避免冷启动拉起整个 FastAPI/Chroma/SentenceTransformer 重型依赖，确保 CLI 冷启动 `< 400ms`！）→ 委托给已注册 `CLI_EXTENSION` 的 `dispatch(argv)` → 返回整数退出码。
3. **CLI 统一 JSON 信封与退出码**：
   - 成功：`{"ok": true, "command": "agent.run", "data": {...}}` → exit `0`
   - 参数错：`{"ok": false, "error": {"code": "invalid_args", "message": "..."}}` → exit `2`
   - 鉴权/权限拒绝：`{"ok": false, "error": {"code": "auth_denied", "message": "...", "status": 403}}` → exit `3`
   - 网络/后端不可达：`{"ok": false, "error": {"code": "connection_error", "message": "..."}}` → exit `4`
   - 业务失败 / `waiting_user` / 插件禁用：`{"ok": false, "error": {"code": "task_failed", "message": "...", "detail": {...}}}` → exit `5`

### 3.6 `cli_bridge_info` 只读工具与前端顶部栏提示词（按裁定 4 直出 Token）

- 工具名：`cli_bridge_info`（`permission_tier = "read"`，注册在 `plugins/cli_bridge`）
- 返回字段：
  - `status_badge`: `"CLI 就绪"`
  - `api_url`: 当前后端连接 URL（前端传 `client_api_url` 优先，否则回退 `http://localhost:{settings.port}`）
  - `api_token`: 当前 `settings.api_token`（按用户裁定允许直接暴露；若为空则不附带 `--token`）
  - `stages_summary`: `"7 个阶段 Agent 可自由调度"`
  - `skill_path`: `plugins/cli_bridge/SKILL.md` 绝对路径
  - `prompt_generic`: 通用 Agent 开箱接管提示词（内联 `api_url`、`api_token`、`cw` 命令与 `SKILL.md` 路径）
  - `prompt_agents`: Claude Code / Codex / OpenClaw 一键安装 Skill + 接管指令
  - `prompt_stage_dispatch`: 单阶段自由调度 + `video_timeline_grid` 网格看片速查指令

---

## 4. 编号实施任务清单（M0 – M4）

### M0：Engine 层插件契约、通用代理与 CLI 极薄引导壳（后端 `J:\Clipwright`）

- [ ] **M0-01** `[修改]` [`clipwright/plugins/contribution.py`](../clipwright/plugins/contribution.py)：新增 `ContributionKind.CLI_EXTENSION = "cli_extension"`。
- [ ] **M0-02** `[新建]` `clipwright/plugins/cli_registry.py`：实现轻量 `CliExtensionRegistry`（`register / unregister / list / primary / clear`，按 owner 管理，支持热卸载回收）。
- [ ] **M0-03** `[修改]` [`clipwright/plugins/contribution_dispatch.py`](../clipwright/plugins/contribution_dispatch.py)：将 `ContributionKind.CLI_EXTENSION` 接入 `_WIRED_KINDS`，转调 `CliExtensionRegistry.register / unregister`。
- [ ] **M0-04** `[修改]` [`clipwright/api/plugin.py`](../clipwright/api/plugin.py)：
  - `/api/plugin/contributions` 对 `UI_SLOT` 额外透传 `presentation`、`trigger`、`panel`、`routePattern`、`onOpenAction`；
  - `plugin_proxy` 升级 `POST:tool` 支持任意已启用插件调用**自身声明的非 `dangerous` 工具**（`_plugin_owns_tool` + `_contribution_owned_by` + `tier != "dangerous"`），并在 `read_only_only=true` 时额外强校验 `tier == "read"`，不硬编码 `cli_bridge`。
- [ ] **M0-05** `[新建]` `clipwright/cli.py`：实现极薄 CLI 引导壳（快速扫描已启用的 `cli_extension` 插件、委托执行、插件被禁用时返回 exit `5` 与 JSON/中文说明，严禁包含业务子命令）。
- [ ] **M0-06** `[修改]` [`pyproject.toml`](../pyproject.toml)：新增 `[project.scripts]` 注册 `clipwright-cli = "clipwright.cli:main"` 与 `cw = "clipwright.cli:main"`。

### M1：单阶段子 Agent 自由调度后端 API（后端 `J:\Clipwright`）

- [ ] **M1-01** `[修改]` [`clipwright/api/task.py`](../clipwright/api/task.py)：新增 `GET /api/task/stages`、`POST /api/task/{task_id}/stages/{stage}/run`、`GET /api/task/{task_id}/blackboard`，复用 `_enforce_task_owner`、`stage_subagent.run_stage`、`task_blackboard` 与独立 `run_id/attempt`。
- [ ] **M1-02** `[新建]` `tests/test_cli_engine_bridge.py`：测试 `CLI_EXTENSION` 注册与禁用回收、通用插件自有工具代理（含跨 owner 403 与 `dangerous` 403）、`/api/plugin/contributions` 新字段透传，以及 `GET /api/task/stages` / `POST /api/task/{id}/stages/{stage}/run` / `GET /api/task/{id}/blackboard` 集成测试。

### M2：前端任意位置插件扩展体系 & 最上方顶部栏锚点（前端 `J:\Clipweight-Client`）

- [ ] **M2-01** `[修改]` [`src/features/plugins/slots.ts`](https://github.com/Zam233/Clipweight_Client/blob/88f07d1/src/features/plugins/slots.ts)：保留既有 17 个 `SlotName`，新增 `isValidMountId()`、`matchesRoutePattern()`、`MountPresentation`、`SlotTriggerSpec`、`SlotPanelSpec`，`usableContributions` 增加 `routePattern` 与 `pathname` 过滤，将 `CliBadge` 加入 `SLOT_ICON_WHITELIST`。
- [ ] **M2-02** `[修改]` [`src/features/plugins/usePluginSlots.ts`](https://github.com/Zam233/Clipweight_Client/blob/88f07d1/src/features/plugins/usePluginSlots.ts)：`parseContributions` 改用 `isValidMountId` 放行合法点分命名空间锚点，新增 `useAllPluginUiSlots()` 供 `PluginPortalHost` 消费。
- [ ] **M2-03** `[修改]` [`src/features/plugins/types.ts`](https://github.com/Zam233/Clipweight_Client/blob/88f07d1/src/features/plugins/types.ts)：新增 `UICopyable`、`UITabs`、`UIBadge`、`UIDivider` 与 `UIAction.readOnly`。
- [ ] **M2-04** `[修改]` [`src/features/plugins/SlotIcon.tsx`](https://github.com/Zam233/Clipweight_Client/blob/88f07d1/src/features/plugins/SlotIcon.tsx)：新增受控带 **`CLI`** 字样的终端方框图标组件 `CliBadge`，并支持安全 `badgeText`（<=4 字母数字）渲染。
- [ ] **M2-05** `[修改]` [`src/features/plugins/pluginApiGuard.ts`](https://github.com/Zam233/Clipweight_Client/blob/88f07d1/src/features/plugins/pluginApiGuard.ts) 与 [`src/features/plugins/executePluginAction.ts`](https://github.com/Zam233/Clipweight_Client/blob/88f07d1/src/features/plugins/executePluginAction.ts)：支持 `readOnly: true` 的插件自有只读工具调用（携带 `read_only: true` 交给服务端强校验 `tier == "read"`，避免只读小面板打开时弹无意义的 `window.confirm`），写/付费工具继续强制二次确认。
- [ ] **M2-06** `[修改]` [`src/features/plugins/PluginLayoutRenderer.tsx`](https://github.com/Zam233/Clipweight_Client/blob/88f07d1/src/features/plugins/PluginLayoutRenderer.tsx)：实现 `copyable`（剪贴板写入 + 降级 + 2s 已复制反馈）、`tabs`、`badge`、`divider` 控件，全字段走 `sanitizeLayout` + `asText` 收口，并支持传入外部初始 `initialState`（如 `client_api_url` / `client_api_token`）供 `onOpenAction` 插值。
- [ ] **M2-07** `[修改]` [`src/features/plugins/PluginBundleFrame.tsx`](https://github.com/Zam233/Clipweight_Client/blob/88f07d1/src/features/plugins/PluginBundleFrame.tsx)：增强沙箱消息支持 `type: "copy"` 剪贴板回执（不放宽 CSP）。
- [ ] **M2-08** `[新建]` `src/features/plugins/PluginMount.tsx`：通用任意位置挂载器，支持 `inline` / `button-popover` / `button-drawer` / `button-modal` / `floating-dock` / `bundle-iframe`，自动合并当前路由/项目/任务上下文，弹出层接入 `useModalKeybindingGuard` 与 `onOpenAction` 只读自动加载。
- [ ] **M2-09** `[新建]` `src/features/plugins/PluginPortalHost.tsx`：全局 Portal 渲染宿主，承载 `shell.floating.*` 浮窗停靠位以及 DOM 中任意 `data-cw-mount="<mountId>"` 动态锚点。
- [ ] **M2-10** `[修改]` [`src/layouts/AppShellLayout.tsx`](https://github.com/Zam233/Clipweight_Client/blob/88f07d1/src/layouts/AppShellLayout.tsx)、[`src/features/timeline/components/EditorToolbar.tsx`](https://github.com/Zam233/Clipweight_Client/blob/88f07d1/src/features/timeline/components/EditorToolbar.tsx)、[`src/layouts/AppSidebar.tsx`](https://github.com/Zam233/Clipweight_Client/blob/88f07d1/src/layouts/AppSidebar.tsx) 与 [`src/App.tsx`](https://github.com/Zam233/Clipweight_Client/blob/88f07d1/src/App.tsx)：
  - 在 `AppShellLayout` 最上方顶部栏与窄屏顶栏右侧挂载 `<PluginMount id="shell.topbar-actions" />`（无贡献时桌面端不占冗余高度，有贡献时优雅展示顶栏扩展条）；
  - 在沉浸式编辑器最上方 `EditorToolbar` 右侧同样挂载 `<PluginMount id="shell.topbar-actions" />` 与 `<PluginMount id="editor.header-actions" />`；
  - 在 `AppSidebar` 挂载 `shell.sidebar-header` / `shell.sidebar-footer`；
  - 在 `App.tsx` 挂载 `<PluginPortalHost />`。
- [ ] **M2-11** `[新建]` `src/features/plugins/PluginMount.test.tsx`：覆盖开放式命名空间挂载、`routePattern` 过滤、`CliBadge` 带 `CLI` 字样渲染、`button-popover` 展开与 `copyable` 一键复制、`tabs` 切换、`data-cw-mount` Portal 渲染、`onOpenAction` 只读拉取与 `invalidatePluginSlots` 禁用即消失。

### M3：CLI 接管插件 `plugins/cli_bridge` 完整实现（后端 `J:\Clipwright`）

- [ ] **M3-01** `[新建]` `plugins/cli_bridge/plugin.yaml`：标准 `api_version: "2"` 清单，声明全部 3 个贡献（`cli_extension:cli_bridge`、`tool:cli_bridge_info`、`ui_slot:cli_bridge_launcher`）。
- [ ] **M3-02** `[新建]` `plugins/cli_bridge/client.py`：纯 HTTP + SSE 传输客户端（支持 `--url`/`--token`、环境变量、`~/.clipwright/cli.json` 优先级解析、JSON 信封与退出码映射 `0/2/3/4/5`、SSE 转 NDJSON 流式读取、`@file.json` / `-` 参数读取）。
- [ ] **M3-03** `[新建]` `plugins/cli_bridge/prompt_builder.py`：集中生成三套外部 Agent 接管提示词（通用 Agent / Claude Code·Codex·OpenClaw / 单阶段自由调度速查），支持按裁定直接内联当前 `api_url` 与 `CLIPWRIGHT_API_TOKEN`（为空则自然省略）以及 `SKILL.md` 本地绝对路径。
- [ ] **M3-04** `[新建]` `plugins/cli_bridge/commands.py`：实现完整 11+1 大命令域（`status/health/doctor`、`task`、`agent`、`tool`、`skill`、`project`、`workspace`、`edit`、`render`、`persona/voice/subtitle/type/material`、`plugin/provider`、`skill-doc/prompt`），并在客户端与服务端双重拦阻 `dangerous` 档直调。
- [ ] **M3-05** `[新建]` `plugins/cli_bridge/main.py`：实现 `CliBridgePlugin(CapabilityPlugin)`：
  - 贡献 `CLI_EXTENSION` (`cli_bridge`)；
  - 贡献只读 `TOOL` (`cli_bridge_info`, `permission_tier="read"`)；
  - 贡献 `UI_SLOT` (`cli_bridge_launcher`, `slot="shell.topbar-actions"`, `presentation="button-popover"`, `trigger={icon:"CliBadge", label:"CLI", tooltip:"外部 Agent CLI 接入提示词"}`, `onOpenAction` 调 `cli_bridge_info`, 三标签 `tabs` + `copyable` 一键复制)。
- [ ] **M3-06** `[新建]` `tests/test_cli_bridge_plugin.py`：基于 `httpx.MockTransport` 与 FastAPI `TestClient` 测试全部 11 大命令域、`--json` 信封、SSE `--stream` NDJSON、退出码 `0/2/3/4/5`、`dangerous` 档拒绝、`cli_bridge_info` 提示词含当前 URL 与 Token（及空 Token 省略）、`skill-doc install`、以及插件禁用后全贡献回收。

### M4：`SKILL.md` 编写与双仓全量门禁 G1–G5 验收

- [ ] **M4-01** `[新建]` `plugins/cli_bridge/SKILL.md`：按标准 Agent Skills 规范编写高质量外部 AI 操作手册（YAML frontmatter、触发词、双模式作战流程、阶段子 Agent 自由调度与 `video_timeline_grid` 配合范式、命令速查表、JSON 信封与退出码、安全/隐私红线）。
- [ ] **M4-02** `[新建]` `tests/test_cli_skill_doc.py`：自动校验 `SKILL.md` frontmatter 合法性、引用的所有顶级子命令均真实存在于 `cli_bridge` 解析器中，且不存在过期或虚构命令。
- [ ] **M4-03** `[验收]` 双仓全量门禁回归：后端 `pytest` + `TIER_MAP == {}` + 单文件提交审计；前端 `npm run typecheck && npx vitest run && npm run build`。

---

## 5. 需求与门禁可追溯矩阵（100% 覆盖核对）

| PRD 需求 / Gate | 对应实施任务 | 核心文件 | 自动化验证 |
|-----------------|-------------|---------|-----------|
| **FE-01** 开放命名空间挂载与全站锚点 | `M0-04`, `M2-01`, `M2-02`, `M2-08`, `M2-09`, `M2-10` | `slots.ts`, `usePluginSlots.ts`, `PluginMount.tsx`, `PluginPortalHost.tsx`, `AppShellLayout.tsx`, `EditorToolbar.tsx`, `App.tsx` | `PluginMount.test.tsx` + `slots.test.ts` + `AppShellLayout.test.tsx` |
| **FE-02** 声明式多交互展示形态 | `M0-04`, `M2-01`, `M2-08` | `slots.ts`, `PluginMount.tsx` | `PluginMount.test.tsx`（popover/drawer/modal/floating-dock + ESC） |
| **FE-03** 安全控件扩展与 `CliBadge` 图标 | `M2-03`, `M2-04`, `M2-06` | `types.ts`, `SlotIcon.tsx`, `PluginLayoutRenderer.tsx` | `PluginMount.test.tsx` + `PluginLayoutRenderer.test.tsx` |
| **FE-04** 路由匹配与上下文可见性 | `M2-01`, `M2-08` | `slots.ts`, `PluginMount.tsx` | `PluginMount.test.tsx`（`routePattern` 精确/通配匹配） |
| **FE-05** 零信任安全与通用插件自有工具代理 | `M0-04`, `M2-05`, `M2-07` | `api/plugin.py`, `pluginApiGuard.ts`, `executePluginAction.ts`, `PluginBundleFrame.tsx` | `test_cli_engine_bridge.py` + `pluginApiGuard.test.ts` + `PluginBundleFrame.test.tsx` |
| **FE-06** 插件启停热同步与零残留 | `M2-02`, `M2-08`, `M2-09`, `M2-11` | `usePluginSlots.ts`, `PluginMount.tsx`, `PluginPortalHost.tsx` | `PluginMount.test.tsx`（`invalidatePluginSlots` 卸载断言） |
| **CLI-01** 三层解耦与 `CLI_EXTENSION` 极薄壳 | `M0-01`–`M0-03`, `M0-05`, `M0-06`, `M3-01`, `M3-05` | `contribution.py`, `cli_registry.py`, `contribution_dispatch.py`, `clipwright/cli.py`, `pyproject.toml`, `plugins/cli_bridge/` | `test_cli_engine_bridge.py`（Engine 零业务命令 + 禁用回收） |
| **CLI-02** 单阶段子 Agent 自由调度后端 API | `M1-01`, `M1-02` | `clipwright/api/task.py` | `test_cli_engine_bridge.py`（stages/run/blackboard + owner 校验） |
| **CLI-03** 11 大命令域全功能覆盖 | `M3-02`, `M3-04`, `M3-05`, `M3-06` | `plugins/cli_bridge/{client,commands,main}.py` | `test_cli_bridge_plugin.py` |
| **CLI-04** Agent 优先协议（JSON/NDJSON/退出码） | `M3-02`, `M3-04`, `M3-06` | `plugins/cli_bridge/{client,commands}.py` | `test_cli_bridge_plugin.py`（退出码 `0/2/3/4/5` + SSE NDJSON） |
| **CLI-05** 能力层权限与安全治理 | `M0-04`, `M3-04`, `M3-06` | `api/plugin.py`, `plugins/cli_bridge/commands.py` | `test_cli_bridge_plugin.py`（`dangerous` 拒绝 + `TIER_MAP == {}`） |
| **CLI-06** 顶部栏 `[CLI]` 按钮与一键复制小面板 | `M2-04`, `M2-08`, `M2-10`, `M3-03`, `M3-05` | `AppShellLayout.tsx`, `EditorToolbar.tsx`, `plugins/cli_bridge/{prompt_builder,main}.py` | `PluginMount.test.tsx` + `test_cli_bridge_plugin.py` |
| **CLI-07** 技能安装与快速提示词命令 | `M3-03`, `M3-04`, `M3-06` | `plugins/cli_bridge/{prompt_builder,commands}.py` | `test_cli_bridge_plugin.py`（`skill-doc install` + `prompt`） |
| **SKILL-01** 标准 `SKILL.md` 编写 | `M4-01` | `plugins/cli_bridge/SKILL.md` | `test_cli_skill_doc.py` |
| **SKILL-02** `SKILL.md` 与 CLI 命令面自动一致性 | `M4-02` | `tests/test_cli_skill_doc.py` | `test_cli_skill_doc.py` |
| **Gate G1** 前端任意挂载与热回收 | `M2-01`–`M2-11` | `src/features/plugins/*` | `npx vitest run src/features/plugins/` |
| **Gate G2** 三层边界与权限红线 | `M0-01`–`M0-05`, `M1-02`, `M3-06` | `clipwright/cli.py`, `api/plugin.py` | `test_cli_engine_bridge.py` + `TIER_MAP == {}` |
| **Gate G3** 单阶段自由调度与 CLI 端到端闭环 | `M1-01`, `M3-02`–`M3-06` | `api/task.py`, `plugins/cli_bridge/*` | `test_cli_engine_bridge.py` + `test_cli_bridge_plugin.py` |
| **Gate G4** 顶部栏 `[CLI]` 按钮与提示词复制 | `M2-10`, `M2-11`, `M3-03`, `M3-05`, `M4-01`–`M4-02` | `AppShellLayout.tsx`, `EditorToolbar.tsx`, `plugins/cli_bridge/*` | `PluginMount.test.tsx` + `test_cli_skill_doc.py` |
| **Gate G5** 双仓回归与构建全绿 | `M4-03` | 双仓全量 | 后端 `pytest` + 前端 `typecheck / vitest / build` + 单文件提交审计 |

---

## 6. 验证命令与回滚方案

### 6.1 分仓库验证命令

```powershell
# 后端验证（J:\Clipwright）
Set-Location J:\Clipwright
python -m pytest tests/test_cli_engine_bridge.py tests/test_cli_bridge_plugin.py tests/test_cli_skill_doc.py tests/test_timeline_grid_tool.py -q
python -m clipwright.cli --help

# 前端验证（J:\Clipweight-Client）
Set-Location J:\Clipweight-Client
npm run typecheck
npx vitest run src/features/plugins/ src/layouts/AppShellLayout.test.tsx
npm run build
```

### 6.2 零侵入回滚方式
- **即时下线 CLI 插件**：在前端「设置 → 插件」或调用 `POST /api/plugin/cli_bridge/disable` 禁用 `cli_bridge` 插件即可——顶部栏 **`[CLI]`** 按钮、只读工具与全部 CLI 命令会通过 `ContributionRegistry` 即刻回收，无需改代码或重启主服务。
- **前端兼容性保障**：既有 17 个 `SlotName`、`Slot.tsx`、`AppOverlayHost.tsx`、`PluginBundleFrame.tsx` 保持原有接口 100% 向后兼容，未升级插件零影响。

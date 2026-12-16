# Clipwright 主 Agent 驱动多模态识别与口播决策 PRD

> **文档状态**：需求已对齐，待确认开工选项  
> **日期**：2026-12-16  
> **配套实施计划**：[agent-driven-harness-recognition-coding-plan-2026-12-16.md](agent-driven-harness-recognition-coding-plan-2026-12-16.md)  
> **前端镜像**：`J:\Clipweight-Client\docs\agent-driven-harness-recognition-prd-2026-12-16.md`  
> **适用仓库**：双仓协同 — 后端 `J:\Clipwright`（FastAPI / AgentKernel / ToolRegistry）+ 前端 `J:\Clipweight-Client`（React / Vite / Zustand）  
> **关联规范**：`AGENTS.md` 不变量 #11 / #12 / #13 / #14 / #15 / #18 / #19 / #20 / #23 / #25

---

## 1. 需求定位与架构纠偏

### 1.1 原始需求（已确认）

1. **严格守住「真 Harness」启动边界**
   - 在 `/create` 创作台点击 `+`（或拖入/粘贴）添加本地素材时，**仅做浏览器本地暂存与轻量预览**，严禁提前创建项目、上传文件、触发识别或在前端预先做完口播判断。
   - **只有在用户点击「发送」之后，Harness 才真正启动**；后续所有多模态素材识别、内容理解与业务决策全部交由**主 Agent** 自主驱动完成。
2. **多模态识别与「口播免配音」归属主 Agent**
   - 创作台保留现有的旗舰布局：居中 Slogan、一体化多模态输入框、素材库多选、TTS 配音选择、4×3 视频类型封面卡片。
   - 对齐原图批注：**「选择 TTS 配音（如果上传的资源中有口播就不需要，Harness 开动后自动识别资源中是否有口播）」**——点击发送唤醒主 Agent 后，由主 Agent 自己调用识别能力判断上传资源是否含口播原声、画面是什么，并据此自主决定是否免除 TTS 配音（同时允许用户按需覆盖）。

### 1.2 现状代码 5 处核心偏差（双仓审计结论）

| 编号 | 偏差归类 | 现状代码位置 | 违背点与后果 |
|---|---|---|---|
| **D1** | **发前即建项目并上传** | `J:\Clipweight-Client\src\features\harness-entry\HarnessEntryPage.tsx` (`handleFiles` L372–399、`uploadDubFile` L430–459) | 点 `+` / 拖放素材 / 选配音音频立刻调用 `ensureDraftWorkspace()` + `workspaceApi.upload()`，未点发送即在磁盘生成草稿项目并建立 SSE/轮询。 |
| **D2** | **后端上传钩子强跑识别** | `clipwright/api/workspace.py` (`upload_material` L442–455) | `POST /api/workspace/{project_id}/materials` 写盘后无条件执行 `scan_and_index` + `rec_mod.submit_recognition`，将识别写死在 HTTP 上传通道，而非主 Agent 编排。 |
| **D3** | **前端硬编码「口播→免配音」** | `J:\Clipweight-Client\src\features\harness-entry\HarnessEntryPage.tsx` (L202–208, L530–540) | 在 `/create` 组件内直接用 `a.recognition?.audio?.has_speech === true` 关闭 `voiceId` 与 `autoDub`，违背不变量 #19（判断交给模型、能力交给插件）。 |
| **D4** | **主 Agent 工具面缺少识别能力** | `clipwright/services/recognition.py`、`clipwright/tool/` | `recognition.py` 仅由 API 路由调用，**未封装为 `BaseTool` / 语义能力挂上主 Agent 工具面（`surface.py`）**，主 Agent 无法主动触发识别、选择模态或读取结构化识别详情。 |
| **D5** | **发后首轮绕过主 Agent + 2 个真实 Bug** | `src/features/agent/useRequirementsAutoStart.ts` (L41)、`clipwright/services/requirements_service.py` (L1357, L4124) | ① `useRequirementsAutoStart` L41 判 `if (!topicNow && !intakeNow) return;`，**纯上传口播视频（0 字输入）点发送后静默不启动**；<br>② 首轮走无工具的 `_handle_gathering()` 聊天而非主 Agent `AgentKernel`；<br>③ `dispatch_plan_task()` L4124 用 `workspace_name` 而非 `project_id` 定位工作区，且未透传 `source_assets` / `intake` / `tts_preference`。 |

---

## 2. 产品原则与不变量约束

1. **发前零副作用**：`/create` 上选文件、拖放、粘贴、选配音文件 **0 次** 后端项目/工作区/上传/识别/SSE 请求。
2. **识别由主 Agent 自主调度（不变量 #11 / #12 / #19）**：多模态识别通过自声明权限档位与语义能力名（`asset_recognize`、`asset_recognition_read`）的工具暴露给主 Agent；`capability_matrix.TIER_MAP` 保持为空；内部各项子能力（`media_probe` / `vision_score` / `audio_extract` / `transcribe` / `speech_activity` / `scene_detect` / `bpm_detect`）仍经 `capabilities.resolve()` 解析，可被插件接管。
3. **口播免配音由主 Agent 裁决（不变量 #19）**：`/create` 只采集用户配音偏好（`tts_preference`）；主 Agent 识别完素材后结合真实 `has_speech` 事实与用户偏好，调用 `set_audio_strategy` 落账并向用户透明汇报，用户可一键覆盖。
4. **可随时中止且不重复烧钱（不变量 #18 / #20 / #21）**：首轮识别与规划作为真实 `AgentKernel` 任务运行，编辑器「停止」按钮可真中止协程；后续「确认实施（`proceed`）」通过 `seed_blackboard` 与工作区 `reports/recognition/*.json` / `reports/audio-strategy.json` 复用已有成果，绝不二次识别或误配音。
5. **提示词与插件槽位守恒（不变量 #23 / #25）**：新增主 Agent 提示词统一收口在 `clipwright/prompts/`；`/create` 配音入口继续保持 `<Slot name="create.dub" optionSources={dubOptionSources} />`，宿主负责把选中的本地配音 `File` 延后至「发送」时上传。

---

## 3. 端到端业务流程

```mermaid
sequenceDiagram
    actor User as 创作者
    participant Create as /create 创作台<br/>(纯本地暂存)
    participant API as Project & Workspace API
    participant Editor as /editor/$projectId<br/>(Copilot + 工作区素材面板)
    participant Agent as 主 Agent Harness<br/>(AgentKernel)
    participant Tools as 语义能力工具层<br/>(asset_recognize / audio_strategy_set)

    Note over User,Create: 阶段 1 · 纯本地暂存（零后端请求）
    User->>Create: 输入想法 + [+]/拖放/粘贴素材 + 选素材库/TTS偏好/视频类型
    Create-->>User: 即时渲染本地缩略图附件条 + 「发送后由主 Agent 自动识别」提示

    Note over User,API: 阶段 2 · 点击「发送」（原子初始化 + 原始文件落盘）
    User->>Create: 点击「↑ 发送」（支持纯文字 / 纯素材 / 混合）
    Create->>API: POST /api/projects + POST /api/workspace (auto_index=false, vision=false)
    Create->>API: 并发上传素材与暂存配音文件<br/>POST /api/workspace/{pid}/materials?auto_index=false&auto_recognize=false
    API-->>Create: 返回原始资产清单 (asset_id, rel_path, kind, status="unrecognized")
    Create->>Editor: 携带 intake_text + source_assets + tts_preference 跳转 /editor/$projectId

    Note over Editor,Tools: 阶段 3 · 点击发送后主 Agent Harness 自主识别
    Editor->>API: POST /api/requirements/harness-start
    API->>Agent: 建会话 + 派发主 Agent 任务 (plan_only=true, harness_intake=true) + 绑定 session_projection
    Agent-->>Editor: 流式说明：「已收到 N 个素材，开始自主探测画面与口播音轨…」
    Agent->>Tools: 自主调用 asset_recognize(asset_refs=[...], features=[...])
    Tools->>Tools: 经 capabilities.resolve() 调用 media_probe / vision / transcribe / speech_activity / scene_detect
    Tools-->>Editor: 工作区 SSE 推送 recognition_started / recognition_ready（素材面板同步刷新）
    Tools-->>Agent: 返回紧凑结构化识别摘要（含 has_speech / transcript_preview / silences / vision_summary）

    Note over Agent,Editor: 阶段 4 · 主 Agent 裁决口播免配音 + 产出规划
    Agent->>Agent: 基于真实识别事实 (has_speech) + tts_preference 决策配音策略
    Agent->>Tools: 调用 set_audio_strategy(mode, skip_tts, speech_asset_ids, reason)
    Agent-->>Editor: Copilot 呈现「配音策略决策卡」+ 识别发现汇报 + 可审阅规划书 (plan_ready)
    User->>Editor: 确认规划（或一键覆盖配音策略）→ 「确认实施」出片（复用识别与策略，零重复识别）
```

---

## 4. 数据与接口契约摘要

- **新增 Schema（`clipwright/schema/harness_entry.py`）**：`RecognitionStatus.UNRECOGNIZED`、`TtsPreference`（`mode: auto | force_tts | uploaded_dub`）、`AudioStrategyDecision`（`mode`, `skip_tts`, `speech_asset_ids`, `reason`, `decided_by`）。
- **上传解耦（`POST /api/workspace/{project_id}/materials`）**：新增 `auto_index: bool = True`、`auto_recognize: bool = False`（默认不再触发识别），流式写盘同步计算 `sha256`。
- **主 Agent 工具面（`clipwright/tool/asset_recognition.py`）**：
  - `asset_recognize`（`capability="asset_recognize"`, `permission_tier="costly"`）
  - `read_asset_recognition`（`capability="asset_recognition_read"`, `permission_tier="read"`）
  - `set_audio_strategy`（`capability="audio_strategy_set"`, `permission_tier="write_local"`）
- **Harness 首轮启动端点（`POST /api/requirements/harness-start`）**：建会话 → 写用户首条消息（支持 0 字纯素材）→ 启动绑定 `session_projection` 的主 Agent `AgentKernel` 任务 → 终态自动回填简报/规划书/配音策略；`proceed` 通过 `seed_blackboard` 与 `reports/audio-strategy.json` 复用，不重复识别。

---

## 5. 验收标准与待确认项

1. **验收标准**：发前 `/create` 0 请求；发送（含 0 字纯视频）即唤醒主 Agent；主 Agent 自主调用 `asset_recognize` + `set_audio_strategy`；编辑器 Copilot 展示决策卡、素材面板 SSE 实时刷新；「停止」真中止；`proceed` 不重复识别；双仓测试与门禁全绿。
2. **待确认项**：
   - 分支：直接在 `feat/zam_full_harness_capability` 更新 PR #38 / #33（推荐），还是切新分支？
   - 首轮收口粒度：选项 A（推荐，完成识别与口播裁决后停在 `plan_ready` 等用户确认再出片）还是选项 B（直接一竿子出片）？

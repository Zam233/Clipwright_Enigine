# Clipwright 主 Agent 驱动多模态识别与口播决策 Coding Plan

> **日期**：2026-12-16  
> **对应 PRD**：[agent-driven-harness-recognition-prd-2026-12-16.md](agent-driven-harness-recognition-prd-2026-12-16.md)  
> **前端镜像**：`J:\Clipweight-Client\docs\agent-driven-harness-recognition-coding-plan-2026-12-16.md`  
> **实施顺序**：后端 B1 → B2 → B3（含单测）→ 前端 F1 → F2 → F3（含单测与构建）→ 双仓联调验收

---

## 1. 后端实施清单（`J:\Clipwright`）

### Stage B1：Schema 扩展与上传无副作用解耦
- **`clipwright/schema/harness_entry.py`**：`RecognitionStatus` 增加 `UNRECOGNIZED = "unrecognized"`；新增 `TtsPreferenceMode`、`TtsPreference`、`AudioStrategyMode`、`AudioStrategyDecision`。
- **`clipwright/api/workspace.py`**：`POST /{project_id}/materials` 新增 `auto_index: bool = Query(default=True)`、`auto_recognize: bool = Query(default=False)`；流式写盘同时计算 `sha256`；`auto_index=False` 跳过 `scan_and_index`；`auto_recognize=False` 不调 `submit_recognition`，返回 `recognition: {"status": "unrecognized", "summary": {}}`。
- **`clipwright/services/recognition.py`**：`recognition_summary(None)` 返回 `status="unrecognized"`；`run_recognition()` 在 `wants("vision")` 且缺少预索引 vision 时按需抽帧并经语义能力/视觉服务执行理解；新增 `save_audio_strategy` / `load_audio_strategy`（落盘 `reports/audio-strategy.json`）。

### Stage B2：主 Agent 语义识别与配音裁决工具
- **新建 `clipwright/tool/asset_recognition.py`**（自声明 `capability` / `permission_tier`，严守 `TIER_MAP` 为空）：
  - `RecognizeAssetTool`（`capability="asset_recognize"`, `permission_tier="costly"`）：受限并发（3 路）调用 `run_recognition_inline`，推工作区 SSE，返回紧凑摘要与 `speech_asset_ids`。
  - `ReadAssetRecognitionTool`（`capability="asset_recognition_read"`, `permission_tier="read"`）：分页/按节读取转写、词级时间戳、静音段、镜头切点。
  - `SetAudioStrategyTool`（`capability="audio_strategy_set"`, `permission_tier="write_local"`）：持久化 `reports/audio-strategy.json`、写黑板 `audio_strategy`、同步 `session.user_inputs`（`auto_dub`/`voice_id`）并发出 `audio_strategy_decided` 事件。
- **`clipwright/tool/__init__.py` & `clipwright/tool/capabilities.py`**：注册上述 3 个工具并补充 `CAPABILITY_ALIASES`。
- **`clipwright/tool/surface.py`**：自动向这 3 个工具注入当前任务的 `project_id` / `workspace_root` / `session_id` / `task_id`。

### Stage B3：主 Agent 首轮 Harness 唤醒 + 提示词与上下文接线
- **`clipwright/prompts/harness_entry.py` & `clipwright/prompts/loop.py`**：新增 `HARNESS_INTAKE_AGENT_GUIDE` 常量并追加至 `LOOP_PLAN_ONLY_SYSTEM` 与 `LOOP_NORMAL_SYSTEM`（不变量 #23）。
- **`clipwright/services/context_loader.py`**：升级 `_harness_intake_digest()` 注入原始 `source_assets`（标注 `status=unrecognized`）、`tts_preference` 与 `audio_strategy`。
- **`clipwright/api/requirements.py` & `clipwright/services/requirements_service.py`**：
  - 新增 `HarnessStartRequest` 与 `POST /api/requirements/harness-start` → `start_harness_session()` + `_watch_harness_intake_task()`（建会话、写首条用户消息、派发绑定 `session_projection` 的 `AgentKernel(plan_only=True)` 任务、终态回填简报/规划书/配音策略）；
  - 修复 `dispatch_plan_task()` L4124 使用 `project_id` 定位工作区并透传 `source_assets`/`intake`/`tts_preference`；
  - `proceed` 透传 `audio_strategy` 并用 `seed_blackboard` 继承首轮任务黑板（不变量 #18）。
- **`clipwright/agents/audio_agent.py`**：确认 `audio_strategy.skip_tts == True` 时跳过 TTS 合成，保留原声或外挂配音。

---

## 2. 前端实施清单（`J:\Clipweight-Client`）

### Stage F1：`/create` 纯本地暂存与点击发送原子上传
- **`src/types/harnessEntry.ts` & `src/stores/harnessEntryStore.ts`**：移除 `draftProjectId`/`workspaceReady`/`assets`，改为 `stagedFiles: StagedHarnessFile[]`、`ttsMode: 'auto' | 'force_tts'`、`stagedDubFile: File | null`。
- **`src/services/api/`**：`workspaceApi.upload` 支持 `autoIndex` / `autoRecognize` 参数；新增 `requirementsApi.harnessStart`。
- **新建 `src/features/harness-entry/StagedAttachmentStrip.tsx`**：轻量本地缩略图附件条 + 「发送后由主 Agent 自动识别」提示。
- **`src/features/harness-entry/HarnessComposer.tsx` & `HarnessEntryPage.tsx`**：移除发前建库、上传、SSE、轮询、`RecognitionCard` 列表与前端 `detectedSpeechNames` 假免配音；保留 `<Slot name="create.dub" />`（选中的配音 `File` 本地暂存）；点击「发送」时原子创建项目/工作区 → `autoRecognize: false` 并发上传 → 写 `projectStore` → 跳转 `/editor/$projectId`。

### Stage F2：编辑器唤醒主 Agent 与实时回显
- **`src/stores/projectStore.ts` & `src/pages/EditorPage.tsx`**：新增并透传 `requirementsTtsPreference` 与 `requirementsHarnessEntry`。
- **`src/features/agent/useRequirementsAutoStart.ts`**：修复 0 字纯素材启动守卫；`requirementsHarnessEntry === true` 时走 `requirementsApi.harnessStart` 并调用 `taskStore.load(task_id)`（不变量 #15）；老向导 `/create-legacy` 零回归。
- **新建 `src/features/agent/AudioStrategyCard.tsx`**：在 Copilot 渲染 `audio_strategy_decided` 决策卡与一键覆盖按钮。
- **`src/features/workspace/WorkspaceMaterialsPanel.tsx`**：常驻订阅工作区 `recognition_*` SSE（带代际号与卸载关闭），实时刷新素材识别状态、支持展开详情与单条重新识别。

### Stage F3：国际化、自动化测试与实机验收
- **后端单测**：新建 `tests/test_agent_driven_recognition.py`（默认不识别、工具自声明与 `TIER_MAP == {}`、`harness-start` 0 字纯素材闭环、Mock LLM 调 `asset_recognize` → `set_audio_strategy` → `proceed` 继承不重复识别）。
- **前端单测**：更新 `HarnessEntryPage.test.tsx`（选文件 0 后端请求 + 点击发送原子上传）、`useRequirementsAutoStart.audit.test.tsx`、`WorkspaceMaterialsPanel.test.tsx`；更新中英双语 i18n。
- **门禁**：后端 `pytest` 全绿；前端 `npm run check:i18n && npm run typecheck && npx vitest run && npm run build` 全绿；实机验证 `/create` 0 请求 + 编辑器主 Agent 识别与口播裁决截图。

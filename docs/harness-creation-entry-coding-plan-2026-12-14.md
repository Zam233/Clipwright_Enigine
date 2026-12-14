# ClipWright Harness 化创作入口（含纯口播原片自动剪成片）Coding Plan

- **对应 PRD**：[harness-creation-entry-prd-2026-12-14.md](./harness-creation-entry-prd-2026-12-14.md)
- **日期**：2026-12-14
- **分支**：前端 `feat/zam_full_harness_capability`；后端 `feat/zam_full_harness_capability`（同步提交）
- **任务来源**：Future Plan #13（前端 `docs/future-plan-frontend-2026-12-03.md` §六 #13；后端 `J:\Clipwright\docs\future-plan-backend-2026-12-03.md` §六 #13）
- **状态**：实施中（S1–S5 首版已落地；S6 e2e 与定向门禁已跑，见 PRD §14）

## 实施原则（硬约束）

1. **判断交给模型、能力交给插件、编排交给主 Agent 自主决策**：
   - 口播剪辑决策（`SpeechEditPlan`）由 **LLM（主 Agent）** 生成，不得在入口/管线里写死固定阈值规则（如「静音 > x 秒必删」）作为主路径；
   - 离线启发式只能作为**插件内明确标注**的降级回退（`source=heuristic_fallback`）；
   - 识别/剪辑执行能力由插件声明 `capability` / `capability_priority` / `supported_agents` / `permission_tier` / `dry_run_capable`，`TIER_MAP` 必须保持 `{}`；
   - 主 Agent 根据**用户需求、任务上下文/黑板与当前可用能力**自主决定是否派发子 Agent、派发哪些/多少、调用哪些工具与语义能力、并发/串行/重试/收口顺序；**禁止写死阶段顺序、固定子 Agent 名单、固定调用序列**（用户 2026-12-14 裁定）。
2. **能力缺失是一等状态**：缺失/未配置时 `call_tool` 返回 `ToolStatus.NOT_FOUND`、API 返回 `503 capability_missing`，Agent 侧如实跳过/改用其他可用能力/降级并留日志，不崩盘不伪造（不变量 #11/#12/#19）。
3. **Engine 与 Plugin 边界**：Engine 持有中立 Schema、校验/纯函数、时间线事务、黑板/事件、主 Agent 工具与提示词；Plugin 持有识别（ASR/音频活动等）与口播剪辑执行（`speech_edit_apply`）等具体实现；`BaseTool.supported_agents` 声明可用角色。
4. **提示词一处**：所有提示词集中 `clipwright/prompts.py` 及子模块，`prompts/_shared.py` 等既有快照/运行时捕获测试必须通过（不变量 #23）。
5. **安全与不变量**：`tool/capabilities.py` 解析、`capability_matrix.TIER_MAP == {}`、上传落工作区 `materials/`（不变量 #22）、`asText` 渲染边界、SSE 单共享流/按 taskId 原子切源（#15/#17）、`mg_def` 安全预览（#22）等全部保持。
6. **门禁**：后端 `pytest + ruff + import clipwright.main`；前端 `tsc --noEmit + check:i18n + vitest + build`。

---

## 阶段总览与依赖关系

```mermaid
flowchart LR
    S1["S1 契约与底座\nSchema + 校验 + 能力契约\n+ 提示词骨架"] --> S2["S2 后端识别与入口 API\n上传触发识别 + 识别服务\n+ 插件能力扩展 + 入口解析"]
    S2 --> S3["S3 口播剪辑执行能力 + Harness\nspeech_edit_apply 插件能力\n+ 时间线事务 + 字幕重映射\n+ 自主编排验证"]
    S1 --> S3
    S2 --> S4["S4 前端统一创作入口\n主输入框 + 上传识别回显\n+ 下置配置栏 + Slot"]
    S3 --> S5["S5 前端口播决策审阅与确认\nSpeechEditPlan 面板 + 乐观锁\n+ 编辑器撤销回写 + 规划书接入"]
    S4 --> S5
    S5 --> S6["S6 端到端验收与收口\n黄金场景 + 回归门禁\n+ i18n/文档/future-plan 同步"]
```

---

## 前置核查（实施第 0 步，先验证既有行为，避免返工）

| 编号 | 核查项 | 结论用途 |
|---|---|---|
| P0-1 | `Timeline`/`Clip` 渲染链是否已能正确按 `source_offset_sec` + `duration_sec` 裁切视频轨；音频轨能否引用视频素材或需要抽出的音频文件 | 决定 `speech_edit_apply` 是直接生成源引用 clip（推荐）还是用 `video_trim_batch`/`audio_extract` 产出裁剪文件 |
| P0-2 | `WhisperTranscribeTool` 是否在 master Agent 工具面内、输出是否含 `words[]`、`supported_agents` 是否覆盖需要的角色 | 决定 S2 需补的声明/输出字段 |
| P0-3 | `plugins` 贡献的工具是否自动进入 master 的 `tool_surface` 与 `build_surface`（`clipwright/tool/surface.py` / `tool_surface.py` / `capabilities.py`） | 决定「新增 `speech_edit_apply` 插件工具如何被主 Agent 看到」是否要补动态聚合（**不得用写死名单解决**） |
| P0-4 | 任务黑板 `services/task_blackboard.py` 的产物路径约定、续跑 `seed_blackboard` 的继承字段；`/api/task/{task_id}/events/stream` 的事件类型扩展点 | 用于 `recognition_refs` / `speech_edit_plan` 持久化与任务事件扩展 |
| P0-5 | `services/workspace_index.py` 在上传后是否同步等待（`scan_and_index`）及 SSE 事件扩展点；`workspaceApi.upload` 返回体 | 决定识别触发是否在响应后排队（不阻塞上传会话） |
| P0-6 | `services/intent_apply.py`（PatchPlan/PatchOp）与 `helpers` 的事务语义、`historyStore` 单步撤销实现 | 决定 `speech_edit_apply` 原子写入时间线的实现方式 |
| P0-7 | 现有 `/api/edl/import|export` 与 `tool/edl_apply.py::apply_edl` 的语义 | 新代码使用 `SpeechEditPlan` 命名，避免与标准 EDL 混淆；`apply_edl` 不复用/不破坏 |

---

## S1 · 契约与底座（Schema / 校验 / 能力契约 / 提示词骨架）

### S1-BE-1 · 新建 `clipwright/schema/harness_entry.py`

新增 Pydantic v2 模型（全部字段有默认/可选，保证旧工程兼容）：

- `MediaProbe`（duration/width/height/fps/has_video/has_audio/codecs/sample_rate/channels…）
- `WordTiming`（`word/start_sec/end_sec`）、`TranscriptSegment`（`start_sec/end_sec/text/words`）、`SilenceSpan`（`start_sec/end_sec`）
- `AssetRecognition`：`asset_id/project_id/rel_path/media_kind/role/status/error/probe/vision/audio/video/music/sources/recognition_version/created_at/updated_at`（结构见 PRD §5.1）
- `SpeechEditItem`：`id/action(keep|cut)/src_start_sec/src_end_sec/order/reason_code/reason/text/source`
- `SpeechEditOverlay`：`type/after_item_id/asset_id/duration_sec`
- `SpeechEditPlan`：`plan_id/version/source_asset_id/source_path/source_duration_sec/fps/items/overlays/estimated_duration_sec/status/decided_by/provenance/created_at/updated_at`
- 常量/枚举：`ReasonCode`、`SpeechEditAction`、`SpeechEditStatus`；`SPEECH_EDIT_PLAN_VERSION = 1`。
- **纯校验函数**（可单测、前后端共享同一规则）：
  - `validate_speech_edit_plan(plan: SpeechEditPlan, *, source_duration_sec: float) -> list[str]`：
    1. 源范围 `0 ≤ src_start < src_end ≤ source_duration_sec`（越界报错）；
    2. `keep` 项按 `src_start_sec` 单调且不重叠；`cut` 不得与任何 `keep` 重叠；
    3. 至少 1 个 `keep` 或 overlay 可成片段；`estimated_duration_sec` 必须与实际计算一致（服务端可重算/纠正，不超过源时长 + 叠加）；
    4. 每条 item 必须有 `action`、`reason_code`、`id` 唯一；`source ∈ {model, heuristic_fallback}`；
    5. `order` 对 `keep` 唯一（若缺省由源序推导并写回）；
    6. `version` 单调（PATCH 时校验乐观锁）。
  - `target_time_for_source_time(plan, source_time_sec) -> float | None` 纯函数映射（保留片段累计偏移 + `(source_time - item.src_start_sec)`；落在删除段返回 `None`）；
  - `remap_words_to_target(plan, words: list[WordTiming]) -> list[dict]`（供字幕重映射复用）。
- `SpeechEditPlanStore` 辅助（可选）：读写 `reports/speech-edit-plan-<v>.json`，版本递增与 `status` 迁移（`draft → confirmed → applied → superseded`）。

**测试**：`tests/test_harness_entry_schema.py`（范围/重叠/空/版本/映射/标注来源）。

### S1-BE-2 · 扩展现有 Schema（向后兼容）

- `clipwright/schema/timeline.py`：
  - `Clip` 新增可选字段：`source_asset_id: Optional[str] = None`、`source_start_sec: Optional[float] = None`、`source_end_sec: Optional[float] = None`、`speech_edit_item_id: Optional[str] = None`、`original_audio: Optional[bool] = None`（若担心模型过大，也可只放 `metadata`；推荐显式字段便于渲染/查询）；
  - `Timeline` 新增可选字段：`speech_edit_ref: Optional[dict] = None`（`plan_id/version/source_asset_id/applied_at`）。
- `clipwright/schema/requirements.py`：
  - `ProductionPlan` 新增可选字段：`source_media: list[dict] = []`、`speech_edit_plan: Optional[dict] = None`；
  - `InitRequest` / `ChatRequest` / `ProceedRequest` 扩展可选 `intake_text: str = ""`、`source_assets: list[dict] = []`（`{asset_id?, path?, role?}`）。
- `clipwright/schema/session`/`user_inputs` 结构兼容：`intake = {raw: str, parsed: dict, source_assets: [...]}`；旧字段（`topic/script/audio_path` 等）保留。

**测试**：旧工程 JSON 反序列化回归（默认值不缺失）；新增字段序列化/反序列化。

### S1-BE-3 · 能力契约对齐（不硬编码编排）

- `clipwright/tool/capabilities.py`：确认/补充语义能力别名（以实际注册为准）：
  - 既有：`transcribe`、`audio_extract`、`scene_detect`、`vision_score`、`vision_score_batch`、`media_probe`、`bpm_detect`、`subtitle_segment`/`subtitle_align`、`subtitle_style`；
  - 新增建议：`speech_activity`（静音/停顿检测能力，插件或内置工具声明 `capability="speech_activity"`）；`speech_edit_apply`（口播剪辑执行能力，插件声明，如 S3 的 `plugins/speech_edit_builtin/`）。
- `clipwright/tool/transcribe.py`（+ `plugins/stt_providers` 若需要）：梳理 `WhisperTranscribeTool`：声明/确认 `capability="transcribe"`（或保持既有别名 `transcribe → whisper_transcribe`）、`supported_agents`（按实际需要覆盖 master 等）、`permission_tier="costly"`；确保输出包含 `segments` 及其 `words`（词级时间戳）、`language`、`duration_sec`、`silences`（由 `transcript_pack.pack_segments` 已产出）。不改变既有字段语义。
- `speech_activity`：实现静音/停顿检测（优先复用 `services/transcript_pack.py::silence_windows` 与 `transcribe` 输出；作为能力可被插件接管）；只提供事实片段，不决定剪辑动作。
- **禁止**：把能力名/工具名写进 Agent 流程；`capability_matrix.TIER_MAP` 保持 `{}`；不在 `prompts` 中写死能力序列。

**测试**：`tests/test_capability_contract_talking_head.py`（能力解析、优先级接管、缺失返回 NOT_FOUND、`TIER_MAP == {}`）。

### S1-BE-4 · 提示词骨架（只描述目标与自主原则）

- 修改 `clipwright/prompts.py`（或新增 `clipwright/prompts/harness_entry.py` 并从 `prompts.py` 暴露同名别名，遵循不变量 #23）：
  - 主 Agent 系统/规划提示追加一段**自主能力使用**说明：
    - 能力/工具在运行时可用性由平台给定，调用前先了解当前可用能力；
    - 用户可能只给一段口播原视频（无文稿、无 TTS），要求把它剪成成片：理解需求与识别结果后自行决定如何推进；
    - 是否派发子 Agent、派发哪些/多少、调用哪些能力、顺序/并发/重试/收口，均自主判断；
    - 不可伪造执行结果；能力缺失时如实报告并适配；
  - **负面守卫**：提示词中不得出现固定阶段序列（如「先识别→转写→生成决策→剪辑→字幕→质检」的指令式串）或固定子 Agent 名单（structure/edit/quality 必派）；
  - 需要动态数字（轮次/预算）用参数化 builder（`build_budget_note` 风格），不在业务文件内联长文案；
  - 需求 Agent 的复合输入解析提示（进入 S2 落地：模型驱动解构 `intake_text` + 识别摘要 → 结构化字段，保留原文）。

**测试**：`tests/test_prompts_runtime_capture.py` 及快照测试；新增反硬编码守卫测试（S3 一并收）。

---

## S2 · 后端识别管线、入口上传扩展与复合输入解构

### S2-BE-1 · 扩展工作区上传与识别 API（`clipwright/api/workspace.py` + 新文件）

- **`POST /api/workspace/{project_id}/materials`**（扩展）：
  - 保持现有流式 `.part` 写盘、2 GiB 上限、同名 409、`scan_and_index`（不变量 #22）；
  - 响应追加：`sha256`、`asset_id`（以 sha256 或稳定相对路径为准，统一解析函数）、`recognition: {status, job_id, media_kind}`；
  - 落盘并索引后，异步提交识别任务（`recognition.submit(project_id, asset)`），**识别失败/能力缺失不使上传失败**（识别状态记录错误）。
- **新增识别 API**（可新建 `clipwright/api/recognition.py` 或并入 workspace 路由；在 `clipwright/main.py` 注册）：
  - `GET /api/workspace/{project_id}/materials/{asset_id}/recognition` → `AssetRecognition`（404 若不存在；无记录返回 `status=pending/unknown` 语义）；
  - `POST /api/workspace/{project_id}/materials/{asset_id}/recognize` body `{force?: bool, features?: string[]}` → 触发/重试识别，返回 `{status, job_id}`；同 asset 并发合并（幂等锁）；
  - `GET /api/workspace/{project_id}/materials` 列表项追加识别摘要（`recognition_summary`）；
  - `GET /api/workspace/{project_id}/events/stream` 追加 SSE 事件：`recognition_started` / `recognition_updated` / `recognition_ready` / `recognition_failed`（带 `asset_id`、`media_kind`、进度/摘要）。
- 错误契约：识别能力缺失时识别结果状态 `failed`/`partial` 且 `error` 含能力名；若提供独立 ensure 类接口按 `503 capability_missing` 返回（`code/capability/message/hint`）。

### S2-BE-2 · 新建 `clipwright/services/recognition.py`

- 纯/异步服务职责：
  - `submit_recognition(project_id, asset, *, force=False, features=None)`：创建/复用任务（按 `(project_id, asset_id)` 加 `asyncio.Lock` 或任务表去重），写 `pending/running` 状态，后台执行；
  - `run_recognition(ws, asset, features)`：
    - 读取/探测：调用 `media_probe` 能力（内建 `MediaProbeTool` / ffprobe 等）；
    - 图片/视频视觉：调用 `vision_score`/`vision_score_batch`（复用 `workspace_index._vision_for`/`content_vision.label_shot` 的经验，但不把生成逻辑写死进识别服务，走能力调用）；
    - 音频处理：
      - 视频且 `has_audio` → 调用 `audio_extract`（或等效能力）抽音轨到工作区 `cache/`（临时产物不进入用户素材区）；
      - 调用 `transcribe`（`WhisperTranscribeTool`，优先 `word_timestamps=True`）得到 `text/segments/words/language`；
      - 调用 `speech_activity` 或使用转写 `silences`（若能力缺失则返回 `partial` 并在 `sources` 标注缺失；标注能力名）；
    - 视频：调用 `scene_detect`（能力缺失 → `partial`/跳过，不阻断）；
    - 音乐：调用 `bpm_detect`（+ 需要时扩展情绪/高潮；缺失 → 标注能力缺失）
    - 素材角色推断（`role`）：由调用上下文（入口上传来源/用户选择/后端摘要）决定；`talking_head_source` 当视频含语音且被入口标为口播原片/由需求 Agent 解析；不写死阈值判定。
    - 持久化：`reports/recognition/<asset_id>.json`（或 `asset_id` 规范文件名，防路径穿越），更新内存/持久化状态，发事件；
  - `get_recognition(project_id, asset_id)`：读产物/状态；
  - 失败处理：分项 `try/except` 各自记录；能力缺失/未配置 → `sources` 标出，状态 `partial` 或 `failed`，`error` 可读；
  - 幂等/取消：同一 asset 识别任务不重复并发（可复用取消）；`force=True` 才重算。
- 关联：工作区 `scan_and_index` 已做的视觉标签可以复用/合并，避免重复花钱；识别元数据写入工作区素材条目或独立 recognition 文件（以 PRD §5.1 为准）。

**测试**：`tests/test_recognition_service.py`（状态机、能力缺失、持久化、幂等、partial 语义、视频抽音轨）、`tests/test_workspace_recognition_api.py`（上传触发/查询/重试/SSE）。

### S2-BE-3 · 入口复合输入与源素材引用的会话/规划接线

- `clipwright/api/requirements.py`：
  - `InitRequest` / `ChatRequest` / `ProceedRequest` 接收 `intake_text` + `source_assets`（S1 已扩 schema）；`/init` 保存 `intake.raw` 原文；`/chat/stream` 在需求 Agent 循环里由模型解构（§S2-BE-4）并归档；
  - `GET /session/{session_id}` 返回 `user_inputs.intake`（raw/parsed）+ `source_media` 摘要（从 recognition 读取；刷新恢复）；
  - `GET /plan/{session_id}` 返回可选 `source_media`、`speech_edit_plan` 引用；
  - `POST /{session_id}/plan/dispatch` / `/proceed`：把 `source_assets`、识别摘要、`speech_edit_plan` 引用注入任务初始上下文/黑板（`seed_blackboard` 相关路径一起补齐：续跑时继承）；不改变幂等与预算/超时逻辑。
- `clipwright/services/requirements_service.py`：
  - 会话持久化新增 `intake`（raw 完整保留，parsed 结构字段 + `parse_status`）；
  - 解析逻辑交给 LLM（需求 Agent/结构化输出提示），失败时原文可用 + `parsed={}`，不丢原文；不靠正则作为主路径；
  - 旧字段（`topic/script/audio_path` 等）继续可用（旧流程兼容）；当 `source_assets` 为纯口播原片时，规划/任务上下文带 `recognition_refs` 与 `source_media`，需求 Agent 在规划时提示主 Agent 可使用口播粗剪能力，但**不写死步骤**。
- `clipwright/services/subagent_policy.py`：
  - 确认新插件工具声明 `supported_agents` 后动态进入角色可选能力（已有机制）；如需要可在角色基线 `optional_capabilities` 中补充**能力类别**（如 `speech_edit_apply` 属于哪个角色）——**不要**在 agent 中写死派发对象；
  - 不改 `TIER_MAP`（`{}`）。

**测试**：`tests/test_requirements_intake.py`（原文保留、模型解构失败不丢原文、source_assets 透传、proceed 幂等、续跑继承）。

### S2-BE-4 · 需求 Agent 复合输入解构提示（`clipwright/prompts.py`）

- 新增/扩展需求解析提示：把 `intake_text`（可含画面规划、口播稿、选材约束、禁区规则、指令）+ 已识别 `source_media` 摘要，用结构化输出提取字段（`topic/script/visual_plan/material_constraints/avoid_rules/instructions/source_roles` 等，允许扩展 JSON）；保留原文（原文永不改写）。
- 模型驱动为主；无 LLM 时可如实回退为把文本放入 `topic/script` 原文，不伪造结构化字段。
- 提示词保持集中管理；快照/运行时捕获测试更新。

---

## S3 · 口播剪辑执行能力与 Harness 编排（核心）

### S3-BE-1 · 新建 `clipwright/services/speech_edit.py`（纯逻辑 + 事务）

- **纯校验/映射**（可复用 S1 `schema/harness_entry.py` 函数，或 service 包装）：
  - `validate_plan`（源范围、keep 单调不重叠、cut 不与 keep 重叠、至少一个有效片段、版本等）；
  - `compute_estimated_duration(plan)`（= sum(keep durations) + 叠加时长）；
  - `map_time(plan, source_time)` / `remap_sequence(plan, words/segments)`（删除段返回 None；字幕按保留语音重映射；跨段边界按语句切断/重排）；
- **`apply_speech_edit_plan(timeline, plan, *, task_id, dry_run=False, idempotency_key="") -> SpeechEditApplyResult`**：
  - 收集 keep 项（按 `order` 或源序）→ 生成新视频 clips（`source_asset_id/source_start_sec/source_end_sec/start_sec/duration_sec` 映射到目标时间；按 P0-1 结论选择源引用或裁剪产物）；
  - 生成/同步原声音频 clips（同一源区间、目标时间一致、`original_audio=True`；保证音画同步）；
  - 现有字幕轨（captions）：读取 `metadata.words`/clip 文本；对每个保留语音段用 `map_time` 重映射入出点（跨段切分）；无字幕时按需让能力生成（复用 `subtitle_production.ensure_subtitle_feature` 的 `subtitles` 路径，或由 Agent 决策后调用 `subtitle_segment`/`transcribe`）；
  - 可选叠加：overlays（B-roll 等）通过对应能力/既有工具落盘，不直接执行任意 HTML；
  - 写入 `Timeline`：通过 `services/intent_apply.py` 的 `PatchPlan/PatchOp` 或等价事务一次性替换/写入，单次 `historyStore` 入栈（前端整批撤销）；写 `Timeline.speech_edit_ref`；更新 `subtitle_feature_state` 以免与字幕惰性状态机冲突；
  - 产物：`reports/speech-edit-plan-<v>.json`、黑板键 `speech_edit_plan` / `speech_edit_applied`；
  - `dry_run=True`：只返回校验报告/预览摘要（不写时间线）；
  - 幂等：同 `idempotency_key` 返回上次结果，不重复写；
  - 空时间线/无 keep/校验失败 → 返回错误，保持已有 timeline 不变（事务）；
  - 字幕重映射时间基准统一用源内时间→目标时间，不与渲染层自算漂移。

**测试**：`tests/test_speech_edit_apply.py`（校验、映射、音画同步时长、删除段无残留、字幕重映射、dry_run、幂等、事务失败不变、版本）。

### S3-BE-2 · 新建插件 `plugins/speech_edit_builtin/`

- `plugin.yaml`（`kind: capability`、`api_version: "2"`、`entry_point: speech_edit_builtin.main`、`contributions: [{kind: tool, id: speech_edit_apply}]`）；
- `main.py`：
  - `SpeechEditApplyTool(BaseTool)`：
    - `name = "speech_edit_apply"`、`capability = "speech_edit_apply"`、`capability_priority = 10`（可被第三方更高优先级接管）；
    - `permission_tier = "write_local"`、`dry_run_capable = True`、`dependencies = ["ffmpeg"]`（如用到）；
    - `supported_agents = ("master", "edit", ...)` —— 只声明语义上可用的角色（按实际设计评审；**不写死某业务必须派某角色**）；
    - 参数 schema：`task_id`（必填）、`plan`（SpeechEditPlan 或 `{plan_id, version}` 引用）、`dry_run`、`idempotency_key`；
    - `execute()`：读取当前 timeline（黑板/文件）→ 调用 `services/speech_edit.apply_speech_edit_plan` → 返回 `ToolExecResult`（失败给可读 error；能力内部缺失按 `NOT_FOUND`/`ERROR` 语义）；
  - 若需要「生成/更新口播剪辑决策」也是能力：由主 Agent 自己生成 plan（模型判断），本插件只做校验+执行（不替模型决策）；可选提供 `speech_edit_plan_validate` 只读校验能力。
- 第三方可热接管/替换：不改 Agent 源码；`tool/capabilities.py` 在调用时刻解析。

**测试**：`tests/test_speech_edit_plugin_contract.py`（插件加载、能力解析、优先级接管、dry_run、缺失降级、`TIER_MAP == {}`）。

### S3-BE-3 · Harness 编排接线（自主，不硬编码）

- **主 Agent 工具面可见性**：确认插件工具通过 `supported_agents` 动态进入主 Agent 工具清单/surface（P0-3 结论；若 `tool/surface.py` 未自动聚合插件工具，按既有动态原则补齐——**不要**写死工具名白名单）；
- **提示词**（`clipwright/prompts.py`）：主 Agent 知道它能：识别素材、生成口播剪辑决策（依据用户需求与识别结果自学判断）、通过可用能力落到时间线、在不确定时向用户澄清/请求确认、能力缺失时降级；**不列固定步骤序列**；
- **黑板/产物**：`recognition_refs`、`speech_edit_plan`（最新+历史版本）、`speech_edit_applied`；任务续跑/恢复继承（`seed_blackboard` 对齐）；
- **任务 API / 事件**：
  - 新增 `GET /api/task/{task_id}/speech-edit-plan`（读黑板/产物；404 无）；
  - 新增 `PATCH /api/task/{task_id}/speech-edit-plan`（校验 `version` 乐观锁；更新 `items` 保留/删除为新的 `version`，状态 `draft`，写黑版并推事件；不直接写时间线）；
  - `GET /api/task/{task_id}/events/stream` 追加事件类型：`speech_edit_plan_updated`、`speech_edit_plan_applied`（事件 detail 带 `plan_id/version/summary`，沿用既有 SSE 生命周期）；
  - 用户「确认/修改后重新应用」通过既有消息通道（`/api/task/{task_id}/runs/{run_id}/message` 或需求会话聊天）发给主 Agent，由主 Agent 自己决定调用 `speech_edit_apply`（**前端不直调写时间线**）；
- **停止/幂等/续跑**：`stop_task` 取消识别/应用协程并留痕；`proceed` 幂等保持；任务重放/续跑不重复应用（同 plan version+幂等键幂等）。

**测试**：`tests/test_speech_edit_plan_api.py`（GET/PATCH 乐观锁/事件）、`tests/test_speech_edit_resume.py`（续跑继承/幂等/停止取消）。

### S3-BE-4 · 反硬编码/自主编排回归测试（新增 `tests/test_harness_autonomy.py`）

- **静态守卫**：
  - 扫描 `clipwright/agents/`、`clipwright/prompts*.py`、`clipwright/prompts/` 中与 #13 相关的新增文本，断言不包含固定阶段序列（如连续函数名/阶段名列表）或「必须派发 structure/edit/quality」类名单；
  - 断言 `capability_matrix.TIER_MAP == {}`。
- **行为测试（stub LLM/工具，稳定可复现）**：
  - C1 能力替换：注册两个 `speech_edit_apply` 工具（不同 priority）→ Agent 调用高优先级者，不改 agent 源码；
  - C2 能力缺失：移除转写/剪辑能力 → Agent 收到 `NOT_FOUND` 后不崩、如实降级/改用其他能力，任务记录原因；
  - C3 编排自适应：在不同能力集合下（仅有识别 / 有识别+执行）断言主 Agent 的调用/派发路径不同（从事件/run 血缘核验）；提示词不变；
  - C4 提示词快照：`tests/test_prompts_runtime_capture.py` 更新通过；新增主 Agent prompt 不变量断言（自主能力/不硬编码）；
  - C5 `workflow` 无固定 talking-head pipeline：检查无新增写死「口播自动剪辑」串行 orchestrator（若需要，唯一入口是 agent 工具/能力）。

---

## S4 · 前端统一创作入口（主输入框 / 上传识别回显 / 下置配置）

### S4-FE-1 · 类型/API/Store 契约

- 新建 `src/types/harnessEntry.ts`（与后端 schema 对齐：`AssetRecognition`、`SpeechEditPlan` 等；字段用 `unknown`/递归清洗 + `asText` 渲染）；
- 扩展 `src/services/api/workspace.ts`：
  - `upload()` 返回类型追加 `sha256/asset_id/recognition`（兼容旧字段）；
  - 新增 `recognition(projectId, assetId)`（GET）、`recognize(projectId, assetId, body)`（POST）、识别 SSE 订阅/轮询工具（复用现有 SSE 客户端/`workspaceApi.events`）；
  - 素材列表项类型追加 `recognition_summary`；
- 扩展/新建 `src/stores/harnessEntryStore.ts`（zustand，sessionStorage/localStorage 适度持久化草稿）：
  - `intakeText`、`assets: {assetId, kind, fileName, status, summary, recognition}`、`selectedMaterialIds`、`videoTypeId`、`personaId`、`pluginId`、`voicePick/autoDub`（沿用现有偏好读取）、`draftProjectId`、`workspaceReady`；动作 `setText/addAsset/updateRecognition/removeAsset/setSelectedMaterials/setVideoType/reset` 等；
  - 兼容迁移：若旧 `creationDraftStore` 有值，仅为初始默认（不破坏旧向导）。
- 扩展 `src/stores/projectStore.ts`：`setRequirements...`、`setMaterialSourceIds` 等既有字段继续用于创建/启动；新增输入映射（`sourceAssets`/`intakeText`）或由创建调用时组装进 `requirementsApi.init` / `proceed` 请求。

### S4-FE-2 · 新统一入口页面与组件（`src/features/harness-entry/`）

- `src/pages/CreatePage.tsx`（或新增 `src/pages/HarnessCreatePage.tsx` 并调整路由）：
  - 默认 `/create` 渲染新的 Harness 入口（旧分步向导组件保留，作为明确 legacy 入口/开关回退；路由与 HomePage 兼容不破坏旧测试）；
  - 进入时确保草稿项目 + 工作区（复用 `projectApi.create` / `workspaceApi.create`，失败不阻断输入但禁止上传并给出提示）；上传后走 `workspaceApi.upload`；
- 新组件：
  1. `HarnessEntryComposer`：主输入框（多行文本）+ 拖拽/粘贴/选择文件上传（图/视/音/口播原片）+ 发送/开始按钮 + 上传进度 + 文件错误提示；提交前不强制分步；
  2. `RecognitionSummaryCard` / `RecognitionList`：逐素材卡片：图标、文件名、kind 标签、时长/分辨率、状态（识别中/已识别/失败/部分）、`vision.summary/tags`、`transcript` 摘要（展开全文）、静音段数、镜头切点数、来源能力、重试按钮、移除按钮；全部经 `asText`/`textList`；
  3. `RecognitionTranscriptSheet`（展开转写稿：按时间列出句子；可折叠）；
  4. `UnderInputConfigBar`：素材库多选（来自工作区素材列表/搜索源）、视频类型下拉、TTS Slot；
     - 复用现有 `<Slot name="create.dub" />`（宿主 + 插件贡献 UI）；宿主负责 `file` 上传与回执（复用 `CreatePage.pickAudio` 逻辑）；插件无贡献时显示可读提示/回退；
     - 不新增写死的厂商 UI；
  5. `CapabilityMissingBanner`：解析 `503 capability_missing`（`extractApiErrorMessage`）显示能力名 + 跳转 `/plugins` 引导；
  6. `HarnessStartButton`：构造创建请求（`intake_text` + `source_assets` + 选定素材/视频类型/配音/人设），调用既有需求会话初始化/启动链路（复用 `requirementsApi`；若沿用 `CreatePage` 的 `launch` 流程，则把 `intake_text`/`source_assets` 一并带入会话/任务；不要把识别结果当密钥/忽略）。
- `src/pages/HomePage.tsx`：Quick-Start 改为写入 `harnessEntryStore.intakeText` 并跳 `/create`（或兼容旧 store 同步）；不再要求分步。
- 路由：保持 `/create` 为入口；旧向导保留显式 legacy 访问（如 query `?legacy=1` 或设置开关，具体以评审为准；确保现有 `CreatePage.test.tsx` 更新/保留旧路径测试）。

### S4-FE-3 · 识别状态同步/轮询/SSE 与 i18n

- 上传成功后：
  - 读取后端返回 `recognition` 初始状态；若 `pending/running` → 订阅 `workspaceApi` 识别事件 SSE（或退化为轮询 `GET recognition` 直到终态）；
  - `ready/partial/failed` 更新卡片；失败/部分显示原因与重试；
  - 页面刷新/重进 `/create`：用草稿项目+工作区恢复 `assets`（从 `GET materials` 列表或草稿恢复）；识别状态从后端重新获取。
- 文案：所有新增 UI 文本同时写 `src/locales/zh.json` 与 `src/locales/en.json`，`npm run check:i18n` 100%。
- 性能：识别更新按素材粒度局部 state/store 更新，不触发编辑器主树/60 tok/s 高频流重绘；不把大段转写一次性渲染（折叠 + 摘要）。

**测试**：
- `src/features/harness-entry/*.test.tsx`：主输入框复合文本、上传流程（mock workspace api）、识别卡片状态（pending/ready/failed/partial）、转写展开、下置配置（多选素材/视频类型/Slot 降级）、能力缺失引导、`asText` 边界（对象字段不崩）；
- `src/stores/harnessEntryStore.test.ts`；`src/pages/CreatePage.test.tsx` 更新；`HomePage` 测试；
- `npm run check:i18n`。

---

## S5 · 前端口播剪辑决策审阅、确认与编辑器回写

### S5-FE-1 · API/类型

- 新建 `src/services/api/speechEdit.ts`（或并入 `task.ts`）：
  - `getSpeechEditPlan(taskId)` → `SpeechEditPlan`；
  - `patchSpeechEditPlan(taskId, {version, items...})` → 新版本；
  - 复用既有任务消息通道发送确认/重新应用指令（`taskApi` 现有 `/message` 方法/SSE 订阅）；
  - 处理 404/409（版本冲突）/503 显示可读信息。
- 类型与渲染：`src/types/harnessEntry.ts` 中 `SpeechEditPlan/Item`；展示时文本/原因经 `asText`，列表经 `textList`。

### S5-FE-2 · `SpeechEditPlanPanel`（审阅/编辑/确认）

- 新建 `src/features/harness-entry/SpeechEditPlanPanel.tsx`（或在 `src/features/copilot/`）：
  - 卡片头：`plan_id/version`、状态徽标（draft/confirmed/applied）、`estimated_duration_sec`（对比源时长）、来源（模型/回退）与决策者（agent/run_id 可选展示）；
  - 列表：每条 item：保留/删除切换（本地草稿态）或只读展示、源内时间 `mm:ss–mm:ss`、对应转写文本、`reason` 可读原因、`source` 徽标（`heuristic_fallback` 高亮提示）；
  - 交互：切换后「保存修改」调用 PATCH（携带 `version` 乐观锁；冲突提示刷新）；「让 Agent 重新应用」/「确认执行」→ 通过任务消息/需求聊天发给主 Agent（不前端直调写时间线）；「查看原片此处」（可选 seek 到源时间，若编辑器预览可定位）；
  - 订阅任务 SSE 的 `speech_edit_plan_updated` / `speech_edit_plan_applied`（复用 `taskStore`/`sessionTimelineStore` 现有事件流，不另建并行流，不变量 #17）；
  - 能力缺失/错误态引导。
- 接入点（最小侵入）：
  - `ReviewPanel.tsx`（规划书审阅区）新增「口播识别与粗剪摘要」卡片：有口播源素材/`speech_edit_plan` 时展示摘要与查看入口；
  - `CopilotTaskRunTab.tsx` / `AgentPanel.tsx` 任务运行/收口区域展示 `SpeechEditPlanPanel`（任务态均可打开）；
  - `SubtitleStudioPanel.tsx` 或右侧属性面板加「口播决策」入口（可选挂载，便于精修时查看）。
- 无决策/无口播素材时不渲染该区块（不打扰）；所有文本 i18n。

### S5-FE-3 · 编辑器时间线与撤销

- 后端应用结果通过既有 `timelineStore` 刷新（任务事件/产物拉取）；`historyStore` 确保整批 `speech_edit_apply` 作为**单次历史提交**（`Ctrl+Z` 一步回滚）；确认前端已有的批量更新/加载路径不会拆成多步（在 `timelineStore` 层验证）。
- 字幕重映射后的 caption clips 在时间线与预览可见；样式/章节设置沿用 #16；`subtitle_feature_state` 状态正常刷新（来源 #16 API）。
- 预览播放遵守不变量 #22（绝对时钟/解码池/不执行 `mg_html`）。

**测试**：
- `SpeechEditPlanPanel.test.tsx`（展示/编辑/乐观锁冲突/确认走消息/无渲染边界）；
- `Synced` 任务事件处理测试（`taskStore`/SSE 事件类型处理不破坏既有单测）；
- `timelineStore` 整批撤销测试；
- `i18n`/`tsc`。

---

## S6 · 端到端验收、回归门禁与收口

### S6-1 · 端到端与黄金场景

- 后端集成/黄金用例（`tests/test_talking_head_e2e.py` 或 `golden_harness` 场景）：
  - 测试夹具：用 ffmpeg 合成一段短口播视频（带可辨识的「语句 A / 静音 / 语句 B / 重说 / 语句 C」，已知静音区间与镜头切点；或使用仓库/CI 的小样本，注明路径与生成脚本）；
  - 上传 → 识别（probe/转写/静音/镜头切点）→ stub 或真实 LLM 生成 `SpeechEditPlan`（CI 用可复现 stub；人工验收用真实模型跑 golden）→ `speech_edit_apply` → 断言：
    - 删除段不进入时间线；保留段源区间正确、单调不重叠；
    - 原声音频与视频片段时长/范围一致；
    - 字幕时间落在保留语音目标时间（重映射正确）；
    - `Timeline` 可渲染/无校验错误；`undo` 语义（整批）可验证；
    - 能力缺失变体：禁用转写/剪辑插件 → 收集错误/降级结果，不崩不伪；
    - 能力替换变体：高优先级插件接管 `speech_edit_apply` → 调用记录显示新实现；
    - 主 Agent run 血缘/事件存在，且不同能力集合下行为可区分（见 S3-BE-4）。
- 前端 E2E/手工验收清单（可按仓库现有测试方式实现）：
  - 打开 `/create` 主输入框输入复合内容 → 上传口播原片 → 识别回显 → 下置配置 → 开始创作 → 规划书摘要 → 任务运行 → `SpeechEditPlan` 面板 → 确认 → 编辑器时间线/预览 → 撤销。

### S6-2 · 文档与 future-plan 同步

- 两份 future plan（前端 `docs/future-plan-frontend-2026-12-03.md`、后端 `J:\Clipwright\docs\future-plan-backend-2026-12-03.md`）§六 #13 追加本次 PRD/Coding Plan 链接；实施中按里程碑更新状态与执行记录；
- 本 PRD/Coding Plan 复制同步到后端仓库 `docs/`（双仓文档同步惯例）；
- 如新增/修改 API，更新 `docs/api_reference.md`、`docs/frontend-backend-parity.md`（仓库文档维护规则）；
- 更新 `AGENTS.md` 不变量如需新增（仅在确认为长期不变量时；本次尽量复用现有 #11/#12/#19/#22/#23）。

### S6-3 · 门禁命令

- **后端（`J:\Clipwright`）**：
  - 定向：`python -m pytest tests/test_harness_entry_schema.py tests/test_recognition_service.py tests/test_workspace_recognition_api.py tests/test_requirements_intake.py tests/test_speech_edit_apply.py tests/test_speech_edit_plugin_contract.py tests/test_speech_edit_plan_api.py tests/test_speech_edit_resume.py tests/test_harness_autonomy.py tests/test_talking_head_e2e.py -q`
  - 既有回归：`python -m pytest tests/test_subtitle_production_s1_s2.py tests/test_prompts_runtime_capture.py tests/test_event_contract.py tests/test_task_api.py -q`（以及 Agent/Kernel/Loop/Stage 相关文件；全量基线参见 AGENTS.md 说明）
  - 静态：`python -m ruff check --select E9,F63,F7,F82 clipwright/ plugins/speech_edit_builtin/ tests/test_*.py`
  - 导入：`python -c "import clipwright.main"`
- **前端（`J:\Clipweight-Client`）**：
  - `npx tsc --noEmit`（或 `npm run typecheck`）
  - `npm run check:i18n`
  - 定向：`npx vitest run src/features/harness-entry/ src/stores/harnessEntryStore.test.ts src/pages/CreatePage.test.tsx src/features/agent/ComposerBar.mention.test.tsx src/pages/editor/useEditorAiBadge.perf.test.tsx`
  - 全量：`npm run test`（基线 1125 passed / 5 skipped，新增用例计入）
  - 构建：`npm run build`

### S6-4 · 里程碑完成定义（DoD）

- S1：Schema/校验单测通过；旧工程反序列化无回归；能力契约与别名测试通过；提示词骨架合入并有快照测试。
- S2：上传触发识别、查询/重试/SSE 全通；识别状态机/部分缺失/幂等测试通过；`intake_text`+`source_assets` 透传与解构单测通过。
- S3：`speech_edit_apply` 插件能力可被能力解析命中；时间线事务/字幕重映射/撤销语义测试通过；自主编排守卫与行为测试通过；任务事件/API 全通。
- S4：新入口 `/create` 可用；上传识别回显/下置配置（含 Slot 降级）/能力缺失引导的组件测试通过；i18n 100%。
- S5：`SpeechEditPlanPanel` 展示/编辑/乐观锁/确认走消息通过；整批撤销通过；规划书/任务面板接入；无回归。
- S6：黄金场景端到端通过；全量前后端门禁通过；文档/future-plan 双仓同步完成。

---

## 任务清单速查

| 编号 | 交付 | 仓库 | 依赖 |
|---|---|---|---|
| S1-BE-1 | `schema/harness_entry.py` + 校验/映射纯函数 | 后端 | — |
| S1-BE-2 | `timeline.py` / `requirements.py` 可选字段扩展 | 后端 | S1-BE-1 |
| S1-BE-3 | 能力别名/`transcribe`/`speech_activity` 契约对齐 | 后端 | — |
| S1-BE-4 | 提示词骨架（主 Agent 自主能力 / 需求解析提示） | 后端 | — |
| S2-BE-1 | 上传/识别 API 扩展与新增 + SSE | 后端 | S1-BE-1/2 |
| S2-BE-2 | `services/recognition.py` 识别服务/状态机 | 后端 | S2-BE-1、S1-BE-3 |
| S2-BE-3 | requirements 会话/规划 `intake_text` + `source_assets` 接线 | 后端 | S1-BE-2、S2-BE-1 |
| S2-BE-4 | 需求 Agent 复合输入解构提示 | 后端 | S1-BE-4 |
| S3-BE-1 | `services/speech_edit.py` 校验/映射/事务 | 后端 | S1-BE-1 |
| S3-BE-2 | `plugins/speech_edit_builtin/` 插件工具 | 后端 | S3-BE-1、S1-BE-3 |
| S3-BE-3 | 主 Agent 可见性/黑板/事件/任务 API/停止续跑 | 后端 | S2-BE-3、S3-BE-2 |
| S3-BE-4 | 自主编排守卫/行为测试 | 后端 | S3-BE-3 |
| S4-FE-1 | 类型/API/store 契约 | 前端 | S2-BE-1（契约） |
| S4-FE-2 | Harness 入口页面/组件/下置配置/Slot | 前端 | S4-FE-1 |
| S4-FE-3 | 识别状态同步/轮询/SSE/i18n | 前端 | S4-FE-2 |
| S5-FE-1 | `speechEdit` API/类型 | 前端 | S3-BE-3 |
| S5-FE-2 | `SpeechEditPlanPanel` + 接入 | 前端 | S5-FE-1、S4-FE-2 |
| S5-FE-3 | 编辑器整批撤销/时间线刷新/预览 | 前端 | S5-FE-2 |
| S6 | E2E/黄金/门禁/文档/双仓同步 | 双仓 | 全部 |

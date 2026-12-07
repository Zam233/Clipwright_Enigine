# 成熟视频剪辑 Agent 工作流升级 Coding Plan（M1–M4）

- **文档日期**：2026-12-04
- **所属分支**：`ref/zam_mature_agent_workflow_refined`
- **上位 PRD**：[mature-agent-workflow-gap-and-visual-comment-prd-2026-12-04.md](mature-agent-workflow-gap-and-visual-comment-prd-2026-12-04.md)
- **适用范围**：后端 `Clipwright_Enigine`（Python 3.12 + FastAPI + Pydantic v2 + FFmpeg）+ 前端 `Clipweight_Client`（React 19 + TS + Zustand + Canvas 2D）
- **编码原则**：**契约先冻结 → 后端/前端按 WP 并行开发 → 单测先行守住性能与不变量 → 端到端联调验收**。

---

## 一、总体依赖拓扑与建议分支拆分

```mermaid
flowchart LR
    subgraph M1["M1 (P0 · 幕归属 + 预览框选批注)"]
        M1BE1["M1-BE-1\nTimeline scene_id\n& VisualComment Schema"]
        M1BE2["M1-BE-2\n批注帧落盘 & CRUD API"]
        M1BE3["M1-BE-3\ncontext_loader 多模态注入\n& 定向修订闭环"]
        M1FE1["M1-FE-1\nvisualCommentStore\n& Timeline scene_id 类型"]
        M1FE2["M1-FE-2\nPreviewPanel 批注模式\nBBox框选 + 双帧捕获"]
        M1FE3["M1-FE-3\nComposer 批注胶囊\n标尺图钉 + Shift+C"]
        M1BE1 --> M1BE2 --> M1BE3
        M1BE1 --> M1FE1 --> M1FE2 --> M1FE3
    end

    subgraph M2["M2 (P0 · 通用Subagent复活 + N并发幕团队 + 分幕合片)"]
        M2BE1["M2-BE-1\n通用 Subagent 持久会话\n无截断全量输出 & send_message"]
        M2BE2["M2-BE-2\nagent_loop 并发派发\n& SceneSubagent + SSE协议"]
        M2BE3["M2-BE-3\n分幕缓存渲染 + Assemble\n二遍LUFS + 全量闪避"]
        M2FE1["M2-FE-1\ntaskStore rAF 幕/子会话索引\n& SceneTeamBoard + 复活追问"]
        M2FE2["M2-FE-2\nSessionTimeline 工具折叠\n& 幕色带/Diff分组"]
        M2BE1 --> M2BE2 --> M2BE3
        M2BE2 --> M2FE1 --> M2FE2
    end

    subgraph M3["M3 (P1 · 报价/规划编辑 + 插件化强对轴 + 插件化多图路由)"]
        M3BE1["M3-BE-1\n多题ask_user + 报价聚合框架\n+ PATCH /plan"]
        M3BE2["M3-BE-2\nplugins/stt_providers 词级\n+ plugins/subtitle_align"]
        M3BE3["M3-BE-3\nmaterials/batch 存盘\n+ plugins/media_router"]
        M3FE1["M3-FE-1\n解锁ReviewPanel编辑\n多题表单 + Quote/Budget"]
        M3FE2["M3-FE-2\nComposer多图拖拽贴图\n+ DeliverySummaryCard"]
        M3BE1 --> M3FE1
        M3BE3 --> M3FE2
    end

    subgraph M4["M4 (P1 · 插件化VLM体检 + 动画两阶段 + 音效插件 + 提示词)"]
        M4BE1["M4-BE-1\nplugins/visual_judge\n通用VLM看图体检"]
        M4BE2["M4-BE-2\nEngine two_stage 骨架\n+ animation_plan/codegen 插件"]
        M4BE3["M4-BE-3\nplugins/sfx_spotter\n& prompts.py 回归门禁"]
        M4FE1["M4-FE-1\nVLM体检/动画双阶段\n产物溯源与降级展示"]
        M4BE1 --> M4BE2 --> M4FE1
        M4BE3 --> M4FE1
    end

    M1 --> M2 --> M3 --> M4
```

**建议实际开发分支命名（遵循 `AGENTS.md`）**：
- M1：`feat/zam_m1_visual_comments`（前后端同名分支协同）
- M2：`feat/zam_m2_scene_subagent_team`
- M3：`feat/zam_m3_plan_align_multimage`
- M4：`feat/zam_m4_visual_judge_twostage_anim`

---

## 二、M1 Coding Plan（P0 · 幕归属模型 + 预览画布框选批注闭环）

> **M1 目标**：打通「选中场景/素材 → 点击监视器顶栏批注按钮（`Shift+C`）→ 画布拖拽 BBox 框选 + 写批注（支持多条累积）→ 双帧图落盘 → LLM 读取帧图/坐标/场景/素材定向修改并回执」端到端闭环。

### M1-BE-1：Timeline 幕归属扩展 & `VisualComment` 契约落盘
- **修改 / 新建文件（后端 `Clipwright_Enigine`）**：
  - `[修改] clipwright/schema/timeline.py`：
    - `Clip` 新增可选字段 `scene_id: str | None = None`、`shot_id: str | None = None`；
    - 新增 `TimelineSceneSpan(BaseModel)`（`scene_id`, `act_index`, `title`, `chapter_id`, `start_sec`, `end_sec`, `shot_count`, `status`, `render_hash`, `segment_path`）；
    - `Timeline` 新增 `scenes: list[TimelineSceneSpan] = Field(default_factory=list)`，老工程反序列化零破坏。
  - `[新建] clipwright/schema/visual_comment.py`：
    - 定义 `NormalizedBBox(x, y, w, h)`（校验 `0 <= x,y <= 1`, `0 < w,h <= 1`, `x+w <= 1.001`）、`CanvasSize(width, height)`、`VisualCommentStatus`（`draft | submitted | resolving | resolved | needs_user_input`）、`VisualComment`、`VisualCommentBatchRequest`、`VisualCommentPatchRequest`、`VisualCommentResolution`。
  - `[修改] clipwright/services/timeline_finalize.py`（及 `edit_agent.py`）：
    - 在写入/归整时间线时，若上游 `plan.scenes` 存在且 clip 未填 `scene_id`，按时间中点自动补齐 `clip.scene_id` 并同步构建 `timeline.scenes[]`。
- **单测**：`tests/test_visual_comment_schema.py`（校验 BBox 越界拦截、老 Timeline 兼容反序列化、时间中点自动归幕）。

### M1-BE-2：批注双帧落盘 & 批注 CRUD / 提交流水线 API
- **修改 / 新建文件（后端 `Clipwright_Enigine`）**：
  - `[修改] clipwright/api/workspace.py`：
    - 新增 `POST /api/workspace/{project_id}/annotations/frame`：接收 `annotated_frame`（必填）与 `crop_frame`（可选）两份 `UploadFile`（单张 ≤ 10MB，MIME 白名单 `image/jpeg|image/png|image/webp`），使用既有 `.part` 原子写盘到 `materials/annotations/<comment_id>_full.jpg` 与 `_crop.jpg`（**禁止 `os.unlink` 删掉**），返回工作区相对路径。
  - `[新建] clipwright/services/visual_comment_service.py`：
    - 持久化读写 `workspace/annotations/comments.json`（按 `session_id` 索引，支持并发写锁与原子替换）；提供 `list_comments`、`upsert_batch`、`update_status`、`delete_comment`、`resolve_clip_context(timeline, comment)`（根据 `time_sec` + `target_clip_ids` + `scene_id` 抽取出完整 Clip JSON、素材元数据与所属幕脚本文本）。
  - `[修改] clipwright/api/requirements.py`：
    - `ChatRequest` 新增可选字段 `visual_comments: list[VisualComment] = Field(default_factory=list)`；
    - 新增 `GET /api/requirements/{session_id}/comments`、`POST /api/requirements/{session_id}/comments`、`PATCH /api/requirements/{session_id}/comments/{comment_id}`、`DELETE /api/requirements/{session_id}/comments/{comment_id}`。
- **单测**：`tests/test_visual_comment_api.py`（双帧原子落盘、路径穿越拦截、CRUD、附带 `visual_comments` 发起流式对话）。

### M1-BE-3：`context_loader` 多模态批注注入 & 主 Agent 定向修改回执
- **修改文件（后端 `Clipwright_Enigine`）**：
  - `[修改] clipwright/services/context_loader.py`：
    - 当本轮续跑/编辑携带 `visual_comments` 时，生成结构化 `## Visual Comments (Preview Region Annotations)` 区块，列出每条批注的 `comment_id` / `timecode` / `scene_id` / `bbox` / 命中 Clip 完整属性（`text`、`mg_def`、`asset_id`、`style`）及用户批注文本；
    - 同时收集 `annotated_frame_path`、`crop_frame_path`、`attached_material_paths` 作为多模态图片附件列表透传给主 Agent / 编辑执行器（遵循不变量 #18 相对路径按任务工作区根解析）。
  - `[修改] clipwright/services/requirements_service.py` & `clipwright/services/task_events.py`：
    - 批注提交进入处理时发出 `visual_comment_status(status="resolving")` SSE 事件；
    - 修改完成后更新对应批注为 `resolved` / `needs_user_input` 并写回 `resolution_note`，随 SSE 与响应返回，且续跑严格执行 `seed_blackboard(prev, new)`。
- **单测**：`tests/test_visual_comment_context.py`（验证多模态上下文注入、相对路径解析、`seed_blackboard` 继承、状态流转事件）。

### M1-FE-1：前端类型、API 客户端与独立 `visualCommentStore`
- **修改 / 新建文件（前端 `Clipweight_Client`）**：
  - `[修改] src/types/timeline.ts`：为 `Clip` 增加 `scene_id?: string`、`shot_id?: string`；新增 `TimelineSceneSpan` 并挂到 `Timeline.scenes?`。
  - `[新建] src/types/visualComment.ts`：与后端 Pydantic 严格对齐的 `NormalizedBBox`、`VisualComment`、`VisualCommentDraft`、`VisualCommentStatus`。
  - `[新建] src/stores/visualCommentStore.ts`：
    - State：`projectId`, `sessionId`, `mode: 'select' | 'comment'`, `drafts: VisualCommentDraft[]`, `comments: VisualComment[]`, `activeRect: NormalizedBBox | null`, `editingDraftId: string | null`, `submitting: boolean`；
    - Actions：`setMode`, `startDraft`, `commitDraft`, `removeDraft`, `updateDraft`, `hydrate(projectId, sessionId)`, `resetForProject(projectId)`, `applyServerStatus(commentId, status, note)`；
    - 严禁触碰 `timelineStore` / `historyStore`。
  - `[修改] src/services/api/workspace.ts` & `src/services/api/requirements.ts`：
    - `workspaceApi.uploadAnnotationFrames(projectId, commentId, fullBlob, cropBlob)`；
    - `requirementsApi.listComments` / `submitComments` / `patchComment` / `deleteComment`，并扩展 `chatStream` 支持传 `visual_comments`。
  - `[修改] src/features/agent/selectionSnapshot.ts`：`buildSelectionSnapshot` 透传 `scene_id` / `shot_id`。
- **单测**：`src/stores/visualCommentStore.test.ts`（切项目原子清空、草稿增删改、不触发 `historyStore`）。

### M1-FE-2：监视器顶栏批注按钮、画布 BBox 框选层与双帧离屏捕获
- **修改 / 新建文件（前端 `Clipweight_Client`）**：
  - `[修改] src/features/preview/canvasClickAction.ts`：增加 `mode: 'select' | 'comment'` 分支；`'comment'` 模式下屏蔽变换、擦洗、选片段与双击编辑。
  - `[新建] src/features/preview/commentCapture.ts`（纯逻辑 + 离屏合成）：
    - `clientPointToNormalizedBBox(startPt, endPt, contentRect)`（扣除 letterbox 黑边与 `zoomLevel`）；
    - `hitTestClipsInBBox(timeline, timeSec, bbox)`（返回与框选区相交的可见 Clip 列表，按 z-order 排序，自动推断 `scene_id`）；
    - `captureCommentFrames(canvasEl, contentRect, bbox, indexLabel)`：生成带编号红框的 `annotated_frame`（长边 ≤1280px）与外扩 10% padding 的 `crop_frame` Blob（含 Canvas tainted 兜底）。
  - `[新建] src/features/preview/components/PreviewCommentOverlay.tsx`：
    - 负责 `'comment'` 模式下的十字准星、虚线拖拽矩形、当前时刻 ±0.5s 内已有批注的编号框回显；
    - 松手后通过 `AnchoredPortal` 弹出 `CommentPopover`（挂载 `useModalKeybindingGuard` 键盘锁），展示时间码/幕号/命中素材勾选、批注文本框、快捷芯片（「换素材」「改文字」「调位置」「改动画」「删除」）、可选附带 1–3 张替换图、`Enter` 加入草稿 / `Ctrl+Enter` 立即发送 / `Esc` 关闭。
  - `[修改] src/features/preview/PreviewPanel.tsx`：
    - 在 Preview Header 右侧缩放控件左侧（Line 607 处）新增「批注 / Comment」切换按钮（带激活高亮与草稿数量徽标），并预留 `<Slot name="preview.toolbar" />`；
    - 进入批注模式自动暂停播放；暴露 `contentRect` 给 `PreviewCommentOverlay`。
- **单测**：`src/features/preview/commentCapture.test.ts`（letterbox/zoom 坐标往返精度 ≤1px、交集命中、Canvas 异常降级）、`src/features/preview/canvasClickAction.test.ts`（comment 模式手势互斥）。

### M1-FE-3：Composer 批注胶囊、时间轴标尺图钉、`Shift+C` 快捷键与 i18n
- **修改 / 新建文件（前端 `Clipweight_Client`）**：
  - `[修改] src/features/agent/ComposerBar.tsx` & `src/features/agent/useRequirementsActions.ts`：
    - 在输入栏顶部紧凑上下文行新增「`N 条批注`」胶囊（点击经 `AnchoredPortal` 向上展开清单：缩略图 + 时间码 + 幕号 + 摘要 + 跳帧/删除）；
    - 发送时先并发调用 `uploadAnnotationFrames` 落盘，再把完整 `VisualComment[]` 随消息提交，并清空草稿。
  - `[修改] src/features/sessionTimeline/SessionTimeline.tsx`：新增批注提交卡与逐条回执卡渲染（支持点击回执一键 `seek` 到对应帧核验，所有后端文本过 `asText()`）。
  - `[修改] src/features/timeline/engine/TimelineEngine.ts` & `renderers.ts`：标尺上绘制批注气泡图钉，点击跳帧并高亮画布 BBox。
  - `[修改] src/features/keyboard/defaultBindings.ts` & `useGlobalKeybindings.ts`：新增 `binding('preview-comment', 'shift+c', ...)`（零冲突，57 → 58 项）。
  - `[修改] src/locales/zh.json` & `src/locales/en.json`：补齐全部新增 i18n 键。
- **M1 验收门禁**：
  - 后端：`pytest tests/test_visual_comment_*.py` + `ruff check`
  - 前端：`npm run typecheck` + `npm run check:i18n` + `npx vitest run src/stores/visualCommentStore.test.ts src/features/preview/ src/features/keyboard/` + `npm run build`

---

## 三、M2 Coding Plan（P0 · 通用 Subagent 复活机制 + 按幕 N 并发团队 + 分幕合片）

> **M2 目标**：建立面向所有子 Agent 的 **「持久会话 `subagent_id` + 取消输出截断全量读取 + 通用 `send_message` 复活」** 底座，并在其上落地按幕 N 并发团队、分幕缓存渲染、母带级混音合片与前端窄栏幕矩阵/工具折叠，同步完成 Future Plan **#2 / #3 / #5 / #7**。

### M2-BE-1：通用 Subagent 持久会话、无截断全量信息与 `send_message` 复活引擎
- **修改 / 新建文件（后端 `Clipwright_Enigine`）**：
  - `[修改] clipwright/schema/run.py`：
    - `RunKind` 扩展为 `Literal["stage", "research", "scene"]`；
    - `RunSpec` 与 `AgentResult` 新增一等字段：`subagent_id: str = ""`、`prev_run_id: str = ""`、`output_full_path: str = ""`、`output_bytes: int = 0`、`output_sha256: str = ""`；新增 `SubagentSessionMeta`（`subagent_id`, `task_id`, `kind`, `role`, `stage`, `scene_id`, `aliases[]`, `tools`, `provider`, `model`, `state: running|idle|failed|cancelled`, `latest_run_id`, `total_attempts`, `total_cost_usd`）。
  - `[新建] clipwright/services/subagent_session.py`：
    - 统一管理 `workspace/subagents/<subagent_id>/{session.json, messages.jsonl, output_full.md, result_latest.json, state.json}`（原子落盘、按 `task_id` 强隔离、支持 `subagent_id` 与唯一别名如 `scene:A08` 双向索引）；
    - **`revive_and_send(task_id, target_id, message, attachments?, budget_delta?)`**：
      1. 校验 `session.task_id === task_id`（跨任务越权拒绝）；
      2. 按 `subagent_id` 加单会话 `asyncio.Lock`（运行中排队串行，严防并发写花 `messages.jsonl`）；
      3. 读取 `messages.jsonl` + `state.json`，继承原 `kind / role / tools / provider / model`（严格复用原权限边界，禁止复活提权）；超上下文阈值时仅对送入模型的副本做尾部保真压缩（磁盘 `messages.jsonl` 永不截断）；
      4. 追加新 `user` 提示词与多模态 `attachments` → 分配新 `run_id`（`attempt += 1`, `prev_run_id`）→ 恢复执行 → 写回新对话与完整未截断输出 → 切回 `idle` 休眠态并累计账单（不双计）。
    - **`get_subagent_full(task_id, target_id, include_messages=False, message_offset=0, message_limit=100)`**：返回完整 `session`、全部历史 `run_id` 摘要、**完整未截断 `output_full.md` 正文**、全部 `tool_calls` / `outputs` / `writes` / `degradations` 以及分页 `messages.jsonl`。
  - `[修改] clipwright/supervisor/spawn.py`：
    - **取消 `text[:2000]` 截断**（原 Line 305）：改为写入 `output_full.md` 并在返回结果中提供完整 `output`（超单次内联阈值如 32KB 时同时附 `output_full_path` + `output_bytes` + `output_sha256` 供全文读取），UI 列表预览与主 Agent 全量数据彻底分离；
    - 接入 `subagent_session`：在 `_run_worker` 中捕获并落盘完整多轮 `messages[]`（不再用完即丢），支持从已有 `messages` 续跑。
  - `[修改] clipwright/services/agent_run.py` & `clipwright/tool/surface.py`：
    - 在主 Agent 工具面新增通用工具 **`send_message`**（`permission_tier="costly"`）、**`get_subagent`**（`read`）、**`list_subagents`**（`read`），严守 `TIER_MAP` 恒为空；
    - 兼容保留 `get_agent_run` / `list_agent_runs` 并在返回值中强制附带 `subagent_id` 与无截断全文路径；废弃 `add_pending_note` 的被动便条逻辑，收口至通用复活通道。
- **单测**：`tests/test_subagent_revival.py`（分别测试 `research` / `stage` / `scene` 三类子 Agent 结束后通过 `send_message(subagent_id)` 带完整历史复活、超 10,000 字调研输出 0 截断完整读回、同一 `subagent_id` 并发 `send_message` 互斥不花文件、跨任务归属校验拒绝、复活禁止提权）。

### M2-BE-2：主循环并发派发、`SceneSubagent` 幕团队 & SSE 协议
- **修改 / 新建文件（后端 `Clipwright_Enigine`）**：
  - `[修改] clipwright/services/agent_loop.py`：
    - 改造 `drive()`（原 901–908 行严格串行循环）：对同轮只读工具、批量派发工具 `delegate_scene_batch` 以及**同一轮针对多个不同 `subagent_id` 的并行 `send_message` 调用**，采用 `asyncio.gather` + `asyncio.Semaphore(settings.max_concurrent_scenes)`（默认 6，可配 1–16）真正并发执行，保持事件 `seq` 单调原子分配；
    - 支持 `fail_fast` / `best_effort` Barrier 策略，单幕失败不拖垮其余已完成幕。
  - `[新建] clipwright/services/scene_subagent.py` & `clipwright/schema/scene_team.py`：
    - 定义 `SceneSubagent`（复用 `subagent_session` 持久底座，自动绑定别名 `scene:<scene_id>`，支持 `mode="plan_scene" | "produce_scene"`）、`SceneTimelinePatch`、`SceneReport`（含 `status`, `artifacts`, `needs[]` 逐字段缺键, `blocker_code`, `cost_usd`, `render_hash`）；
    - 按 `workspace/scenes/<scene_id>/` 隔离黑板分片与产物，由主 Agent 原子合入总黑板，根除并发脏写；派发时切分子配额并统一记账（不双计）。
  - `[修改] clipwright/tool/surface.py`：注册 `delegate_scene_batch`、`assemble_video`（跨幕修订与补图直接复用通用 `send_message`，不再造特化 `send_scene_message`）。
  - `[修改] clipwright/api/task.py` & `clipwright/services/task_events.py` & `agent_kernel.py`：
    - 新增 `GET /api/task/{task_id}/subagents`、`GET /api/task/{task_id}/subagents/{subagent_id}`（支持 `include_messages=true`）、`POST /api/task/{task_id}/subagents/{subagent_id}/message`（直接复活，兼容旧 `/runs/{run_id}/message`）、`GET /api/task/{task_id}/team`、`POST /api/task/{task_id}/scenes/{scene_id}/rerun`；
    - 新增 SSE 事件 `subagent_state_change`、`scene_team_init`、`scene_status_update`、`scene_team_merge`；收口报告 `reports/agent-closeout.json` 新增 `scene_status[]`，续跑自动跳过已 `done` 幕。
- **单测**：`tests/test_scene_subagent_parallel.py`（8 幕并发零脏写、1 次并发 `send_message ×5` 并行复活 5 幕、取消主任务 100% 级联终止所有运行/复活子协程、`capped` 续跑跳过已完成幕）。

### M2-BE-3：分幕缓存渲染 & `assemble_video` 专业母带混音（Engine 骨架 + BGM 插件能力）
- **新建 / 修改文件（后端 `Clipwright_Enigine`）**：
  - `[新建 · Engine] clipwright/services/scene_assembler.py`：
    - 计算每幕 `render_hash`（本幕 clips + 素材 mtime/sha256 + `visual_direction`）；命中 `renders/scenes/<scene_id>_<hash>.mp4` 直接复用，仅重渲脏幕；
    - 调用 FFmpeg concat / 转场拼接生成总视频轨，大幅缩短多轮迭代时间。
  - `[修改 · Engine] clipwright/services/render.py` & `clipwright/agents/audio_agent.py`：
    - **修复 `_mix_audio` 两大既有缺陷**：
      1. 先将所有人声/旁白 clip 混为统一 `voice_bus`，再作为侧链触发源；
      2. 移除 `bgm_bases[:3]` 硬截断，对全部章节 BGM 轨执行侧链闪避与章节交叉淡变；
    - **升级二遍精确 LUFS**：Pass-1 `loudnorm=print_format=json` 测量 → Pass-2 `linear=true:I={target}:LRA=11:TP=-1.5` 精确渲染，并记录实际测量响度到交付回执；
    - `audio_agent.py` 章节情绪选曲统一经语义能力 `call_tool("bgm_match")` 解析，不再在引擎内硬编码曲库逻辑。
  - `[修改 · Plugin] plugins/bgm_library/`：扩展章节情绪/BPM 匹配并暴露标准 `bgm_match` 语义能力（卸载插件时 `audio_agent` 优雅跳过配乐并记降级）。
- **单测**：`tests/test_scene_assembler_and_mix.py`（改 1 幕其余 N-1 幕缓存命中、多 clip 人声总线 + >3 段章节 BGM 全量闪避 FFmpeg 命令断言、二遍 LUFS 过滤器参数校验、无 `bgm_match` 插件时优雅降级）。

### M2-FE-1：`taskStore` rAF 子会话/幕状态索引 & 窄栏 `SceneTeamBoard` + 通用复活追问
- **修改 / 新建文件（前端 `Clipweight_Client`）**：
  - `[修改] src/stores/taskStore.ts` & `src/services/api/task.ts`：
    - 接入 `subagent_state_change` / `scene_team_init` / `scene_status_update` / `scene_team_merge` 至既有帧级 rAF 合批队列，维护 O(1) `subagentsById`、`sceneStatusById` 与 `sceneSummary`（`done/total/running/failed`）；
    - 新增 `taskApi.listSubagents`、`taskApi.getSubagent`、`taskApi.sendSubagentMessage`、`taskApi.team`、`taskApi.rerunScene`。
  - `[新建] src/features/copilot/SceneTeamBoard.tsx` & `[修改] src/features/copilot/CopilotSubagentTab.tsx` / `TaskRuns.tsx`：
    - 严守 D2 窄栏（320–420px）：顶部单行进度条（`10/16 幕`）+ 4 列微胶囊网格（`A01 ✓` / `A02 ⟳`）；
    - 点击任意幕或阶段/调研子 Agent，在 `CopilotSubagentTab` 按 `subagent_id` 展示多轮复活历史、**完整未截断输出（支持展开/搜索）** 与工具调用详情，并将原「待消费便条」输入框升级为直接调用 `taskApi.sendSubagentMessage` 复活该子 Agent 继续工作。
- **单测**：`src/stores/taskStore.sceneTeam.test.ts` + 复跑 `useEditorAiBadge.perf.test.tsx` 验证 0 额外重绘。

### M2-FE-2：对话流连续工具折叠摘要、时间轴幕色带 & Diff 按幕分组
- **修改 / 新建文件（前端 `Clipweight_Client`）**：
  - `[新建] src/features/sessionTimeline/groupToolItems.ts`（纯函数 + 单测）& `[修改] SessionTimeline.tsx`：
    - 视图层 memoized 分组器：连续 `tool / skill / subagent` 折叠为单行摘要组（运行中组默认展开最新状态；遇 `error / degradation / question / comment_receipt / delivery_summary` 强制断组显露）。
  - `[修改] src/features/timeline/engine/TimelineEngine.ts` & `renderers.ts`：
    - 标尺下方渲染 18px 幕/章节色带（Scene Band），支持 hover 高亮整幕、单击选幕、右键菜单「批注该幕 / 单幕重跑」。
  - `[修改] src/features/agent/TimelineDiffView.tsx`：多幕变更时支持按 `scene_id` 分组折叠与按幕批量合并。
- **M2 验收门禁**：
  - 后端：`pytest tests/test_scene_*.py tests/test_render_audio_mix.py` + `ruff check`
  - 前端：`npm run typecheck` + `npm run check:i18n` + `vitest`（含 `useEditorAiBadge.perf.test.tsx`）+ `npm run build`

---

## 四、M3 Coding Plan（P1 · 规划书可编辑/报价 + 原声强对轴 + 多图识图路由）

> **M3 目标**：补齐「开局多题澄清 → 预估报价 + 视觉令牌可编辑规划书 → 长片原声精准词级对轴与原稿纠错 → 对话流多图直传 VLM 归幕重录」，同步完成 Future Plan **#10** 及 **#8/#11** 主干。

### M3-BE-1：批量多题澄清、插件驱动报价框架（Quote）与 `PATCH /plan`
- **修改 / 新建文件（后端 `Clipwright_Enigine`）**：
  - `[修改 · Engine] clipwright/services/ask_user.py` & `clipwright/api/requirements.py`：向后兼容扩展 `QuestionGroup`（1–4 题一次下发，支持 `multi_select: bool` 与批量作答 `answers: dict[str, AnswerPayload]`）。
  - `[新建 · Engine] clipwright/services/cost_estimator.py`：作为**纯聚合框架**，读取各 Provider / Tool 插件在 manifest/meta 中自声明的单价与速率元数据（**严禁在 Engine 写死任何厂商定价表**；未声明单价的插件显式标记 `unknown_cost` 区间），基于 `ProductionPlan` 幕数/镜数/时长输出结构化 `PlanQuote`（`estimated_duration_sec`, `estimated_cost_usd_range`, `unknown_cost_items[]`, `breakdown[]`）。
  - `[修改 · Engine] clipwright/schema/requirements.py` & `clipwright/services/requirements_service.py`：
    - `ProductionPlan` 新增中立 `visual_direction`（`animation_style`, `color_palette`, `typography`, `audio_direction`）与 `quote: PlanQuote | None`；具体风格预设由 `plugins/custom_style/`、`plugins/*_category/` 贡献；
    - 新增 `PATCH /api/requirements/{session_id}/plan`：支持字段级局部修改 `visual_direction`、BGM、单幕字幕文本与素材诉求，免整份 JSON 重写。
- **单测**：`tests/test_plan_patch_and_quote.py`、`tests/test_ask_user_batch.py`。

### M3-BE-2：词级时间戳 + 插件化原稿纠错与声学强对轴（Engine 门禁 + `plugins/subtitle_align/`）
- **修改 / 新建文件（后端 `Clipwright_Enigine`）**：
  - `[修改 · Plugin] plugins/stt_providers/backends.py` & `plugins/whisper_stt/`：保留并返回 `words: list[WordTiming]`（停止丢弃 `word_timestamps=True` 产出）。
  - `[修改 · Engine] clipwright/tool/transcribe.py`：修复 `WhisperTranscribeTool.execute` 对 `STTResult` 的属性访问 bug。
  - `[修改 · Engine] clipwright/schema/timeline.py` & `clipwright/services/stt.py`：
    - Engine 仅定义中立 `WordTiming` / `AlignedCaption` 数据契约、薄路由 `STTService`（经 `capabilities.resolve("subtitle_align")` / `"subtitle_proofread"` 解析，严禁把对轴算法沉进 `services/`）与跨幕时间轴硬校验门禁（单调递增 + 无重叠 + 幕尾误差 ≤150ms）；
    - 缺 `subtitle_align` 插件时返回 `ToolStatus.NOT_FOUND` 并显式记入 `degradation_ledger`。
  - `[新建 · Plugin] plugins/subtitle_align/`（含 `plugin.json`、`align.py`、`proofread.py`）：
    - 提供语义能力 `subtitle_proofread`（ASR 与用户原稿序列对齐纠错，输出 `corrections[]`）与 `subtitle_align`（优先消费词级声学时间戳/强对轴后端，支持 WhisperX/CTC/MFA 热替换）。
- **单测**：`tests/test_word_forced_alignment.py`（模拟错字纠错、15 分钟多幕拼接误差验证、卸载插件时 `NOT_FOUND` 透明降级留痕）。

### M3-BE-3：工作区多图批量落盘（Engine）+ VLM 识图归幕插件（`plugins/media_router/`）
- **修改 / 新建文件（后端 `Clipwright_Enigine`）**：
  - `[修改 · Engine] clipwright/api/workspace.py`：新增 `POST /api/workspace/{project_id}/materials/batch`（批量流式原子写入 `materials/user_uploads/` 并建索引，供多插件共享，严禁临时删除）。
  - `[修改 · Engine] clipwright/api/requirements.py`：`ChatRequest` 新增 `attached_material_paths: list[str] = Field(default_factory=list)` 传参契约。
  - `[新建 · Plugin] plugins/media_router/`（或扩展 `plugins/local_material/`，不落 `clipwright/services/`）：
    - 声明语义能力 `media_vision_route`（`permission_tier="costly"`，遵守不变量 #19）：批量调视觉模型识别 N 张图的画面主体/文字/语义，输出「图片 → `scene_id` + 替换说明」与「未采用图片 + 原因」；主 Agent 收到建议后调用通用 `send_message` 并行复活受影响幕重录，并产出结构化 `DeliverySummary`。
- **单测**：`tests/test_multimage_scene_routing.py`（含插件禁用时主 Agent 收到 `NOT_FOUND` 不崩溃验证）。

### M3-FE-1：解锁全屏规划书编辑、多题表单与报价/预算 UI
- **修改 / 新建文件（前端 `Clipweight_Client`）**：
  - `[修改] src/features/agent/ReviewPanel.tsx` & `src/features/plan/PlanReviewPanel.tsx`：
    - 移除 `ReviewPanel.tsx:238-243` 的 `readOnly + hideConfirm` 死锁；
    - 新增 `VisualDirectionCard`（配色板色块 + WCAG 对比度 + 偏好字体预览 + 动效风格切换）与 `QuoteBanner`（耗时/费用区间）；
    - 保存时先调 `requirementsApi.patchPlan(sid, draft)` 再触发 `confirmPlanAction`。
  - `[修改] src/features/task/TaskQuestionCard.tsx` & `SessionTimeline.tsx`：支持多题表单与 `multi_select` 复选框批量提交。
  - `[修改] src/features/supervisor/BudgetBar.tsx` & `src/features/copilot/CopilotDock.tsx`：轻量化挂载 `BudgetBar` 至 Copilot 顶栏（仅在配置上限或余额 <20% 时显露）。

### M3-FE-2：`ComposerBar` 多图上传队列 & 聊天流 `DeliverySummaryCard`
- **修改 / 新建文件（前端 `Clipweight_Client`）**：
  - `[修改] src/features/agent/ComposerBar.tsx`：启用 `multiple` 文件选择、拖拽放图与 `Ctrl+V` 贴图；将「选中片段 / 选区 / 多图队列 / 批注胶囊」统一收进单行紧凑胶囊栏 + `AnchoredPortal` 展开浮层；发送前调 `workspaceApi.uploadMaterialsBatch` 持久化。
  - `[新建] src/features/copilot/DeliverySummaryCard.tsx`：在 `SessionTimeline` 聊天流中直接展示「幕号 × 变更说明」紧凑对照表（点击幕号跳帧）、素材到位率与未采用说明，所有字段过 `asText()`。
- **M3 验收门禁**：前后端全套单测 + `check:i18n` + `vite build` + `ruff`。

---

## 五、M4 Coding Plan（P1 · 通用 VLM 看图体检 + 动画两阶段生成 + 提示词收口）

> **M4 目标**：补齐通用 VLM 质量闭环、落地后端 Future Plan **#12（动画 Agent 两阶段）** 与 **#6（提示词唯一源治理）**，完成批量音效布点。

### M4-BE-1：通用 VLM 看图体检插件（`plugins/visual_judge/`）
- **新建 / 修改文件（后端 `Clipwright_Enigine`）**：
  - `[新建] plugins/visual_judge/`（含 `plugin.json`、`tool.py`、`schemas.py`）：
    - 声明语义能力 `visual_judge`（`permission_tier="costly"`，遵守不变量 #11/#12/#19）；
    - 支持批量评估搜图/生图/MG 帧/实拍抽帧的 5 项维度（语义相关、主体一致、清晰度/水印、构图防遮挡、风格契合），输出 `JudgeVerdict(verdict, score, reason, suggested_action)`；
  - `[修改] clipwright/agents/material_agent.py` & `quality_agent.py`：通过 `call_tool("visual_judge")` 接入体检（缺能力时优雅跳过并记日志），汇总「到位率（如 `208/212`）与降级替换表」。
- **单测**：`tests/test_visual_judge_plugin.py`。

### M4-BE-2：动画 Agent 两阶段范式（Engine 编排骨架 + 动画插件能力，落地 #12）
- **新建 / 修改文件（后端 `Clipwright_Enigine`）**：
  - `[修改 · Engine] clipwright/schema/animation.py`：新增中立协议 `AnimationBlueprint`（构图分区、安全区、节拍动作表）与 `CompiledAnimationPrompt`（专属施工提示词 + 渲染器契约）。
  - `[新建 · Engine] clipwright/animation/two_stage.py`（两阶段编排骨架）：
    - Stage A 通过语义能力 `call_tool("animation_plan")` 产出 `AnimationBlueprint` + `CompiledAnimationPrompt` 并落盘 `artifacts/animation/<clip_id>.plan.json` 与 `.prompt.md`；
    - Stage B 通过语义能力 `call_tool("animation_codegen")`（与 `animation_render`）仅消费 Stage A 产物生成结构化 `mg_def` / `motion_spec` / 受限后端代码；支持 Provider 双角色路由（`animation_planner` vs `animation_codegen`）；
    - Engine 负责安全白名单校验（`motion_spec_validator` / `mg/validator`，守住不变量 #22 严禁向前端主文档注入原始 HTML）+ `visual_judge` 失败时仅回炉 Stage B 定向修补（不重跑 Stage A）。
  - `[修改 · Plugin] plugins/mg_animations/` & `plugins/text_motion_llm/`（及 `plugins/pv_engine/`）：实现默认的 `animation_plan` / `animation_codegen` / `animation_render` 能力；第三方插件（如未来 Remotion/Manim 插件）只需声明更高 `capability_priority` 即可无侵入接管。
  - `[修改 · Engine] clipwright/agents/animation_agent.py`：瘦身改为编排 `two_stage` 骨架，保留旧单步路径开关便于 Golden Harness A/B 对比。
- **单测**：`tests/test_animation_two_stage.py`（产物三件套落盘、双角色模型解耦、Stage B 局部修复不重跑 Stage A、插件替换接管验证、严禁前端注入原始 HTML）。

### M4-BE-3：批量音效布点（`sfx_spotter`）& `prompts.py` 唯一源收口（落地 #6）
- **新建 / 修改文件（后端 `Clipwright_Enigine`）**：
  - `[新建] plugins/sfx_spotter/`（或扩展音频插件）：声明 `sfx_spotter` 语义能力，按时间线章节卡/大字/动效入场/转场自动匹配并输出音效点清单供 `assemble_video` 混入；
  - `[修改] clipwright/prompts.py`：将 M1–M4 新增的全部系统提示词（幕 Subagent、Visual Judge、两阶段动画 Planner/Codegen、Visual Comment 修复）统一收口，配**运行时捕获快照测试** + Golden Harness 回归（对比完成率、`capped` 占比、首轮过检率与无效轮次）。
- **单测**：`tests/test_prompts_runtime_capture.py`、`tests/test_golden_harness_regression.py`。

### M4-FE-1：前端 VLM 体检与动画两阶段产物溯源展示
- **修改文件（前端 `Clipweight_Client`）**：
  - `[修改] src/features/copilot/DeliverySummaryCard.tsx` & `CopilotArtifactTab.tsx`：展示素材到位率、VLM 体检拦截/降级原因与一键换图入口；动画片段详情支持查看 `plan.json` 与 `prompt.md` 只读预览（全部过 `asText()`），并可在 Provider 设置页为「动画规划 / 动画代码」分别绑定模型（走既有 Schema 驱动表单，不写死厂商字段）。

---

## 六、全阶段必过门禁与风险缓解

### 1. 必过验证命令清单
```powershell
# 后端（Clipwright_Enigine）
pytest
ruff check clipwright tests
# 提示词严格检查（按仓库 CI 门禁命令执行）

# 前端（Clipweight_Client）
npm run typecheck
npm run check:i18n
npx vitest run
npm run build
```

### 2. 关键技术风险与兜底方案
| 风险项 | 触发场景 | 缓解措施 |
|---|---|---|
| **BBox 框选与监视器原有手势打架** | 缩放/黑边/文字双击/变换手柄并存 | `canvasClickAction.ts` 统一 `'select' \| 'comment'` 状态机；所有坐标基于 `CanvasRenderer.contentRect` 归一化；新增单元测试覆盖 4:3 / 16:9 / 9:16 + 0.5x–2x 缩放 |
| **16 幕并发打爆模型限流或内存** | 长片全幕同时派发规划/渲染 | `asyncio.Semaphore(max_concurrent_scenes)` 限流（默认 6）+ 指数退避重试 + 子配额预算上限 + 单幕失败隔离不重跑已成功幕 |
| **高并发 SSE 导致前端 60fps 卡顿** | 16 个幕 Subagent 同时推流 | 严格复用 `taskStore` / `sessionTimelineStore` 帧级 rAF 合批与 O(1) 徽标索引，每次 PR 必跑 `useEditorAiBadge.perf.test.tsx` |
| **模型生成动画 HTML 注入前端主文档** | 两阶段动画 Stage B 输出代码 | 前端预览层严守不变量 #22，只渲染结构化 `mg_def`/`motion_spec` 白名单；代码类动画仅在后端受限渲染器出帧，前端仅展示渲染帧或安全近似预览 |
| **新快捷键与既有 57 项冲突** | 批注快捷键绑定 | 已核对 `defaultBindings.ts`，批注快捷键定为 `shift+c`（避开 `c` 剃刀工具），冷启动冲突检测自动兜底 |

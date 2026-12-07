# 成熟视频剪辑 Agent 工作流对标审计与产品需求文档（PRD）

- **文档日期**：2026-12-04
- **所属分支**：`ref/zam_mature_agent_workflow_refined`（前端基线 `origin/master` `9c4ccff` · 后端基线 `origin/main` `310f41e`）
- **适用范围**：ClipWright 全栈（后端 `Clipwright_Enigine` + 前端 `Clipweight_Client`）
- **关联规划文档**：
  - 后端未来演进规划：[future-plan-backend-2026-12-03.md](future-plan-backend-2026-12-03.md)
  - 前端未来演进规划：[Clipweight_Client · future-plan-frontend-2026-12-03.md](https://github.com/Zam233/Clipweight_Client/blob/master/docs/future-plan-frontend-2026-12-03.md)
- **文档目标**：
  1. 拆解行业成熟多 Agent 视频剪辑工作流（以对标案例 4 张实录截图为准）的端到端核心机制；
  2. 基于当前前后端代码实测，给出精确到模块与代码的 **全量差距清单（Gap Analysis）**；
  3. 明确 **Future Plan（前端 11 项 / 后端 12 项）中哪些功能可在本工作流中直接完成或顺势落地**；
  4. 给出可直接进入开发排期的完整产品与技术需求规范，重点细化 **「预览画布框选批注（Visual Region Comment）→ LLM 精准定向修改」** 闭环。

---

## 一、对标工作流全景拆解（成熟视频剪辑 Agent 的 5 个闭环）

通过对标案例的完整生产实录（长片 17 分 34 秒 / 16 幕 / 211 镜 / 多轮迭代），成熟视频剪辑 Agent 的真正护城河不是单次大模型生成，而是 **「按幕分治的持久多 Agent 团队 + 证据化质检 + 局部增量重录重混 + 视觉批注直达修改」** 五段闭环：

```mermaid
flowchart TD
    S1["1. 结构化快速澄清\n多题表单确认原声/画幅/风格\n+ 原声ASR与原稿差异纠错"] --> S2
    S2["2. 全局定调 + N幕并行分镜规划\n风格库选型 + 预估成本(Quote)\n+ 子Agent×N并行分镜 + 跨幕防冲突修补\n+ 可交互/可编辑《制作规划书》卡"] --> S3
    S3["3. 字级强对轴 + 素材体检 + N幕并行制作\n逐字对齐不漂移 + VLM看图体检(Judge)\n+ 子Agent×N并行渲染 + 全局混音合片(Assemble)\n+ 降级替换透明清单"] --> S4
    S4["4. 成片审阅 + 多图直传语义路由\n用户一次发N张图 → VLM识图登记\n→ 自动分配至受影响M幕 → SendMessage×M\n→ 仅重录M幕 + 重混 + 变更对照表"] --> S5
    S5["5. 预览画布框选批注(Comment)精修\n选中场景/素材 → 点击顶部批注按钮\n→ 预览框拖拽BBox框选 + 批注(支持多条)\n→ LLM读帧图/坐标/场景/素材 → 定向改幕重混"]
    S5 -.->|"满意后导出 / 继续标新批注"| S5
```

### 对标工作流提炼出的 12 项关键特征
1. **结构化批量澄清**：开局一次抛出 2–3 个直击要害的选择题（原声 vs AI 配音、横竖屏画幅等），减少多轮文字拉扯。
2. **原声 ASR 自动对照原稿纠错 + 严格字级强对轴**：自动修正 ASR 错字与糊词，按字级声学边界对准每一幕起止时间，杜绝长片越往后越漂移。
3. **风格库预选 + 执行前成本预估（Quote）**：在真正重执行前选定视觉/剪辑风格与 BGM，并给出预估时长与费用账单。
4. **按幕（Act/Scene）并发拉起 N 个规划 Subagent + 跨幕防冲突巡检**：16 幕同时规划，主 Agent 实时汇报 `x/16` 进度，并在齐活后跨幕检查重复/漏字，通过 `SendMessage` 定向指挥对应幕修订。
5. **可全屏、可内联微调的《制作规划书》交互卡**：在对话流内嵌总览卡（总幕数、总镜数、总时长、每幕镜数），支持用户确认前直接微调风格/配色/字体/BGM/字幕错字与素材诉求。
6. **通用 VLM 看图体检（Visual Judge）**：批量搜图/生图后，用视觉模型自动逐张检查语义相关性、人物一致性、清晰度与文字溢出，统计到位率（如 `208/212`）并诚实汇报缺口与降级替换。
7. **按幕并行渲染 + 全局 `Assemble` 混音合片**：每幕独立产出可复用片段，全局合片统一做精确响度标定（如 `-14.6 LUFS`、峰值 `-1.5 dB`）、多章节情绪切歌 BGM 闪避、批量音效点（如 45 个音效点）自动布点。
8. **对话流批量多图直传 + VLM 识图归类 + 定向 `SendMessage×M` 增量重录**：用户一次丢进十几张图，Agent 逐张看图识别语义、登记进项目素材库、只派发受影响的几幕并行重录，其余幕零返工。
9. **结构化变更对照表 + 诚实说明未采用项**：每次改完给出「幕号 × 具体改动」表格，明确说明哪些用户素材未采用及原因。
10. **预览画布「框选批注（Comment）」精确精修闭环**：选中场景/素材后点击顶部批注按钮，在预览画面上框选区域写批注，支持累积多条批注胶囊一次提交，LLM 直接读到当前帧/框选区/场景/素材并定向修补对应幕。
11. **高信噪比对话流折叠**：连续多次工具/命令/文件操作自动折叠为紧凑摘要组（如「运行 41 条命令、派发 15 个子 Agent…」），主时间线保持清爽进度播报，细节可按需展开。
12. **预算余额主动提醒**：任务交付后提示剩余预算与后续大改建议，避免用户意外撞限。

---

## 二、前后端全量差距审计（Gap Analysis）

以下差距全部基于当前仓库代码实测（前端 `Clipweight_Client` @ `9c4ccff`，后端 `Clipwright_Enigine` @ `310f41e`）：

| # | 能力域 | 前端现状（已具备） | 后端现状（已具备） | 核心缺失（Gap） | 优先级 |
|---|---|---|---|---|---|
| **G1** | **预览画布框选批注（Comment）** | `PreviewPanel.tsx` 仅支持暂停拖拽变换、拖动擦洗、单击选片段、双击改字、下载单帧 PNG（`onSnapshot`）；无任何 ROI 框选与批注浮层 | 完全空白（无批注 Schema、无接口、`context_loader.py` 不支持注入帧图与 BBox） | **前后端完全缺失**：缺顶部 Comment 按钮、画布 BBox 拖拽框选、多条批注暂存与画布图钉、帧图+裁剪图落盘、结构化 `VisualComment` 注入主 Agent 与回执状态 | **P0** |
| **G2** | **时间线 ↔ 幕/场景一等归属（`scene_id / act_id`）** | `src/types/timeline.ts` 的 `Clip` / `Timeline` / `TimelineMarker` **零 `scene_id` / `act_id` 字段**；仅靠 `start_sec` 与无类型 `metadata` | `ProductionPlan` 有 `scenes`，但合入扁平 `Timeline` 后未强制打标 `scene_id`，也没有按幕组织的局部时间线模型 | 预览批注、单幕重录、场景团队进度矩阵全部需要 `Clip ↔ Scene/Act` 强映射；当前无法从选中片段/时间点稳定反查所属幕 | **P0** |
| **G3** | **通用 Subagent 复活机制（`subagent_id` + `send_message`）+ 按幕 N 并发 + 全量无截断回传** | `TaskRuns.tsx` 仅支持按阶段看 run、留单条被动便条（`runMessage`）与整阶段重跑；无法按 `subagent_id` 查看完整对话/输出或主动复活已结束子 Agent | `agent_loop.py:drive` 工具调用**严格串行**；`delegate_agent` 写死 6 阶段；子 Agent 用完即毁且不存 `messages[]`；**`spawn.py:305` 把调研输出硬截断为 `text[:2000]`**；主 Agent 工具面无 `send_message` 工具，`add_pending_note` 仅是不会唤醒子 Agent 的内存便条 | 缺通用 Subagent 持久会话与复活机制（无法给已结束的调研/阶段/幕子 Agent 发消息继续干活）；调研与子 Agent 全量信息丢失/截断；无法 N 并发派发与按幕增量重录 | **P0** |
| **G4** | **按幕局部渲染 + 全局 `Assemble` 混音合片** | 仅支持整片渲染与全轨时间线 Diff | `render.py` 渲染扁平单条时间线（改 1 幕视频即全片缓存失效）；`loudnorm` 仅单遍且无后验审计；`render.py:_mix_audio` 侧链闪避只绑**第一个**人声且 BGM 硬截断 `bgm_bases[:3]`；`audio_agent.py` 忽略章节切歌、无自动音效布点 | 缺分幕子成片渲染 + `assemble_video` 拼接缓存；缺二遍精确 LUFS + 多章节 BGM 切换全量闪避 + 批量音效点自动布点 | **P0** |
| **G5** | **多图直传对话流 + VLM 识图归类 + 场景路由** | `ComposerBar.tsx` 文件选择无 `multiple`（只读 `files[0]`）、无缩略图队列、无粘贴/拖拽传图 | `api/requirements.py:/upload/{session_id}` 单文件临时看图描述后 **立即 `os.unlink` 删除文件**，不入工作区 `materials/`；`ChatRequest` 仅接受纯文本 | 用户无法在对话中一次发多张素材图让 Agent 识图登记、自动归幕并定向触发受影响幕重录 | **P1** |
| **G6** | **原声 ASR 词级时间戳 + 原稿差异纠错 + 严格强对轴** | 支持音频上传与基础字幕展示 | `plugins/stt_providers/backends.py` 开 `word_timestamps=True` 却**丢弃了 `words` 数组**；`STTService.align` 竟是**按字数比例平分时长**（无声学对轴）；无 ASR 与原稿 diff 纠错；`WhisperTranscribeTool` 有字段访问 bug | 长片口播原声字幕容易错字、跨幕时间漂移，缺少严格字级对齐校验门禁 | **P1** |
| **G7** | **结构化多题澄清 + 预估成本 Quote + 可编辑规划书卡** | `TaskQuestionCard` / `QuestionActions` 仅支持单题单选；`PlanReviewPanel` 有编辑逻辑却在 `ReviewPanel.tsx:238-243` 被**锁死 `readOnly + hideConfirm`**；无前置报价卡与剩余预算条 | `ask_user.py` 仅单题单选；无执行前费用/耗时 Quote；规划书修改靠整份 JSON 重写，无 `PATCH` 字段级微调；无视觉风格目录选型 | 规划前用户看不到成本预估、无法一次答完多个澄清问题、无法在规划卡内直接改视觉风格/BGM/字幕错字 | **P1** |
| **G8** | **通用 VLM 看图体检（Visual Judge）+ 交付对照与降级汇总** | `DegradationRows` 仅在 Trace Tab 展示最后 6 条自由文本；`TaskFinishSummary` 不在聊天流中露出；无结构化「改动对照表 / 未采用素材说明」 | `QualityAgent._check_frame_matches` 默认关闭且上限 3 片段+词重叠启发式；仅 MG 有 VLM 帧检（`animation/agentic/frames.py`），缺针对搜图/生图/实拍的通用 VLM 体检 | 搜图/生图容易出现无关画面、低清图、人物不符或文字遮挡而无人拦截；交付后缺少透明的变更对照与素材取舍说明 | **P1** |
| **G9** | **对话流连续工具折叠摘要 + `@引用` + 预算提醒** | `SessionTimeline.tsx` 每条 `tool/skill/subagent` 独立占一行（长任务刷屏）；无 `@场景/@片段` 补全；`BudgetBar.tsx` 处于未挂载孤岛状态 | SSE 事件已完备，但缺「幕进度聚合事件」与任务结束后面向用户的预算余额提示字段 | 16 幕并发跑起来后对话流信息噪音过高，缺少像对标案例一样「折叠工具组 + 清晰进度播报」的阅读体验 | **P1** |

---

## 三、Future Plan 映射矩阵：哪些可在「本工作流」中顺势完成？

将已立项的 **Future Plan（前端 11 项 + 后端 12 项，共 12 个编号）** 逐一映射到本工作流，明确「直接闭环」「部分完成」「正交并行」边界，避免重复立项与架构打架：

| 归类 | Future Plan 编号与名称 | 在本工作流中的完成度 | 具体承接方式与剩余尾巴 |
|---|---|---|---|
| **A · 本工作流直接闭环（7 项）** | **#2 需求 Agent 细化 & 场景级 Subagent 团队** | **100% 完成** | 本工作流的「按幕 N 并发分镜规划 + N 并发渲染 + 增量重录」就是 #2 的完全体实现。 |
| | **#7 Subagent 工具补齐 & 主↔子关系补齐** | **100% 完成** | 引入持久/可续接子会话 `SendMessage`、父子血缘（`parent_run_id` / `scene_id`）、分片黑板写回、级联取消与子配额预算，直接补齐 #7 全部目标。 |
| | **#3 Harness 工作流调整与优化** | **100% 完成** | 主循环支持 `asyncio.gather` 并发工具派发（`batch_delegate`）、按幕断点续跑（已完成幕零返工）、分幕收口报告与 Golden Harness 回归。 |
| | **#10 规划书细化（动画风格/配色/字体）** | **100% 完成** | 图 1 规划阶段「风格库选型 + `visual_direction` 令牌 + 可全屏可微调《制作规划书》卡」完整落地 #10 前后端需求。 |
| | **#5 前端 Agent Copilot 效果与功能优化** | **100% 完成** | 工具调用连续折叠摘要、按幕并发进度矩阵（`x/N 幕`）、多图直传缩略图队列、`@幕/@片段` 引用、**预览框选批注胶囊**、交付对照表与预算提示直接实现 #5 跃迁。 |
| | **#6 各个 Agent 提示词体系优化** | **90–100% 完成** | 在重构主 Agent、需求澄清、幕 Subagent、Visual Judge 与两阶段动画 Agent 提示词时，统一收口到 `clipwright/prompts.py` 并配运行时快照测试。 |
| | **#12 动画 Agent 两阶段（LLM 规划出词 → 生成代码）** | **100% 完成** | 图 1「幕分镜规划（产出动画设计意图与专属提示词）」→ 图 2「幕制作 Subagent 生成动画代码/spec 并走 VLM 质检修复」天然就是 #12 的两阶段流水线！ |
| **B · 本工作流完成核心主干（3 项）** | **#11 视频类型集合化（Skill+Tool+风格指引）** | **~70% 完成** | 本工作流的「风格目录 + Type Bundle 注入规划书/幕 Subagent」完成消费侧与核心 Schema；剩余 30% 为管理端 `TypeSpecEditor` / `type_forge` 全量迁移与旧内置类型去参数化。 |
| | **#4 动画效果升级** | **~50% 完成** | 本工作流先打通「两阶段规划出词 + 统一消费 `visual_direction` 令牌 + VLM 帧检自修复」的质量闭环；剩余 50% 为物理缓动曲线库、高阶信息图模板与着色器转场素材库扩充。 |
| | **#8 编辑器字幕批量编辑样式、文字** | **~40% 完成** | 本工作流通过「原声 ASR 原稿纠错 + 字级强对轴 + 规划书内联改字幕错字 + 批注改字幕」大幅降低人工返工；编辑器内独立的**虚拟化字幕批量表格面板（`SubtitleBatchPanel`）与属性栏批量样式编辑**仍需单独补齐。 |
| **C · 正交轨道，预留接口不阻塞（2 项）** | **#1 字幕功能可插拔化** | **预留能力契约** | 本工作流的 ASR 转写、字级强对轴、字幕样式全部通过语义能力名（`subtitle_transcribe` / `subtitle_align` / `subtitle_style`）调用，不向核心层写死，#1 独立拆插件时无缝切换。 |
| | **#9 前端各个位置允许插件注入（SlotRegistry v2）** | **先行落地关键槽位** | 本工作流新增的预览区顶部按钮（`preview.toolbar`）、Copilot 输入栏动作（`copilot.composer-action`）、幕进度区预留为标准 `<Slot />` 接入点，其余全域插槽按 Phase 3 推进。 |

> **关键结论**：把这套成熟工作流做成 ClipWright 的新一版主干，**可以直接吃掉 Future Plan 中 7 个核心大项（#2/#3/#5/#6/#7/#10/#12）+ 3 个大项的半壁江山（#4/#8/#11）**，架构收敛度极高，且完全符合 `AGENTS.md` 既定不变量。

---

## 四、核心功能详细 PRD 规格

### 4.1 【重点专题】预览画布框选批注（Visual Region Comment）与 LLM 定向修改闭环

> 对应用户重点需求及对标图 4：*「选中一个场景/素材，点击顶部的 Button 后可以在预览框中框选，LLM 会读到当前的场景及素材，以及你的批注，并根据你的批注进行修改。」*

#### 4.1.1 用户交互流程（端到端 UX）
1. **进入批注模式**：
   - 用户在时间轴或监视器中选中任意场景/片段（或将播放头停在需要修改的画面），点击**监视器顶部工具栏**（`PreviewPanel.tsx` Header 右侧、缩放按钮左侧）新增的 **「批注 / Comment」** 按钮（默认快捷键 **`Shift+C`**，避开已绑定 `tool-razor` 剃刀工具的 `C` 键，并注册进 `defaultBindings.ts` 接入冷启动快捷键冲突检测）。
   - 进入批注模式后：
     - 若当前正在播放，**自动暂停**以锁定当前帧；
     - 监视器光标切换为十字准星（`crosshair`），原有变换手柄与拖拽擦洗暂时让位给框选层（避免手势冲突）；
     - 顶部提示条显示当前上下文锚点（例如：`A08 · 08:51.20 · 已选片段：巴赫金引文卡`；未选中片段时自动按当前播放头命中顶层可见 Clip 与所属幕）。
2. **画布拖拽框选（ROI Marquee）**：
   - 用户在预览画布上按下左键拖拽，绘制高对比度虚线矩形框（支持拖拽后微调四角或点击单点自动生成默认点状聚焦框）；
   - 坐标统一转换为**相对视频画布有效渲染区的归一化坐标** `bbox: { x, y, w, h }`（范围 `0.0 ~ 1.0`，不受窗口缩放、DPR 与黑边 letterbox 影响）。
3. **就地填写批注弹窗（AnchoredPopover）**：
   - 松开鼠标后，在框选区域旁弹出轻量批注气泡（使用既有 `AnchoredPortal` 键盘锁，输入时不误触空格播放等编辑器快捷键）：
     - **自动带入只读/可切上下文标签**：时间码（`08:51.2`）、所属幕（`A08`）、框选区域内命中的素材/片段列表（按 z-order 命中交集计算，用户可勾选/切换重点目标片段）；
     - **批注输入框**：多行文本（支持快捷模板芯片：「换素材」「改文字/错字」「调整位置/大小」「改动画效果」「删除该元素」）；
     - **可选局部附件**：支持直接在当前批注里附带 1–3 张替换参考图（对应图 4「给我一张本地图直接替进那一格」）；
     - **操作按钮**：`加入待发批注（Enter）` / `立即发送给 AI（Ctrl+Enter）` / `取消（Esc）`。
4. **多条批注累积与预览回显**：
   - 用户可以继续切到 `10:01`、`16:06` 再标第 2 条、第 3 条批注；
   - **画布回显**：在对应时间点（±0.5s 容差内）显示编号角标与半透明框选框；时间轴标尺上显示小气泡标记，点击即可跳回对应帧查看批注；
   - **Copilot 输入栏胶囊（对齐图 4 右上角）**：`ComposerBar` 顶部出现可展开的 **「`N 条批注`」胶囊**（含缩略图、时间码、幕号、摘录与单条删除/跳转编辑），用户可附带补充总指令后点击发送。
5. **发送后的执行与逐条回执**：
   - 点击发送后，前端先将每条批注的**两张帧图**上传落盘，再以结构化消息提交给后端；
   - 对话流中以紧凑批注卡片展示用户提交的 `N 条批注`（点击可展开每条的裁剪图与批注全文）；
   - 后端主 Agent 识别涉及的幕集合（如 `A08 / A09 / A15`），并发派发对应幕 Subagent 修订 → 实时汇报各幕完成进度 → 全局重混更新编辑器时间线与预览；
   - 完成后返回**结构化逐条批注回执**（每条批注状态变为 `已解决` / `需补充素材`，附修改说明与「定位查看」按钮）。

#### 4.1.2 帧图捕获与数据结构契约（前后端共享）
- **双图捕获（前端离屏画布，复用 `PreviewPanel.tsx` 合成管线）**：
  1. `annotated_frame`：当前时刻完整合成帧（缩放至长边 ≤ 1280px JPEG/WebP），在画面上绘制高亮红框 + 编号，让 VLM 看清**全局构图与上下文**；
  2. `crop_frame`：按 `bbox` 外扩 10% padding 裁剪出的高清局部图，让 VLM 看清**小字错别字（如 `\n`）、水印或人脸细节**。
- **核心 Schema（`clipwright/schema/visual_comment.py` & `src/types/visualComment.ts`）**：
```json
{
  "comment_id": "vc_01J...",
  "project_id": "proj_xxx",
  "session_id": "sess_xxx",
  "time_sec": 531.2,
  "timecode": "08:51.20",
  "scene_id": "A08",
  "target_clip_ids": ["clip_mg_081"],
  "target_asset_ids": ["asset_quote_08"],
  "bbox": { "x": 0.14, "y": 0.28, "w": 0.62, "h": 0.34 },
  "canvas_size": { "width": 1920, "height": 1080 },
  "comment": "这里引文卡多了 \\n 和多余字符，拆成正常两行，高亮词挪到「拽到地面上」",
  "annotated_frame_path": "materials/annotations/vc_01J_full.jpg",
  "crop_frame_path": "materials/annotations/vc_01J_crop.jpg",
  "attached_material_paths": [],
  "status": "draft | submitted | resolving | resolved | needs_user_input",
  "resolution_note": ""
}
```
- **后端 API 契约**：
  - `POST /api/workspace/{project_id}/annotations/frame`：接收帧图与裁剪图落盘至 `materials/annotations/`（禁止 `os.unlink` 临时删除！），返回工作区相对路径；
  - `POST /api/requirements/{session_id}/comments`：创建/批量提交 `VisualComment[]`，持久化并自动触发主 Agent 续跑（或附挂到 `POST /api/requirements/chat/stream` 的 `visual_comments: VisualComment[]` 字段）；
  - `GET /api/requirements/{session_id}/comments` & `PATCH /api/requirements/{session_id}/comments/{comment_id}`：查询批注列表、手动标记已解决或删除草稿。
- **后端上下文注入（`context_loader.py`）**：
  - 自动解析每条 `VisualComment` 的 `scene_id`、`target_clip_ids` 对应的**完整 Clip JSON（含 `text` / `mg_def` / `motion_spec` / `asset_id` / `metadata`）**、该幕脚本段落、以及 `annotated_frame_path` + `crop_frame_path` 作为多模态图片附件喂给主 Agent 和目标幕 Subagent；
  - **严格不变量守卫**：前端预览画布展示任何模型回执文本一律过 `asText()`（不变量 #13）；批注图走工作区受控路径（不变量 #18/#22）。

---

### 4.2 底座重构：时间线 ↔ 幕归属 + 通用 Subagent 复活机制 + 按幕 N 并发团队 + 增量合片

#### 4.2.1 一等 `scene_id` / `act_id` 归属模型（解决 G2）
- 后端 `clipwright/schema/timeline.py` 与前端 `src/types/timeline.ts`：
  - `Clip` 新增可选一等字段 `scene_id?: string`、`shot_id?: string`；
  - `Timeline` 新增 `scenes?: TimelineSceneSpan[]`（`{ scene_id, act_index, title, start_sec, end_sec, status, shot_count, render_hash, segment_path }`）；
  - 时间轴标尺增加**章节/幕分区色带**，支持点击幕标题一键选中整幕或发起单幕批注/重跑。

#### 4.2.2 通用 Subagent 复活机制与全量信息获取（解决 G3，直接落地 #7 / #3）
面向**所有类型子 Agent**（阶段子 Agent `stage`、只读调研员 `research`、按幕子 Agent `scene`）建立统一的持久会话与复活抽象，不再把 `send_message` 绑死在某一特定业务类型上：

1. **双层身份契约：`subagent_id`（长生命周期会话）vs `run_id`（单次执行）**：
   - 任意子 Agent 首次被派发时，分配唯一持久化 **`subagent_id`**（如 `sa_01J...`，同时支持绑定可读唯一别名如 `scene:A08`、`stage:edit`、`research:fact_01`）；
   - 单次执行完成后，子 Agent **不销毁上下文**，而是落盘转入 **`idle`（休眠态，零协程/内存常驻开销）**，持久化至 `workspace/subagents/<subagent_id>/`：
     - `session.json`：会话元数据（`subagent_id`, `task_id`, `kind`, `role`, `stage`, `scene_id`, `aliases[]`, `tools`, `provider`, `model`, `state: running|idle|failed|cancelled`, `latest_run_id`, `total_attempts`, `total_cost_usd`）；
     - `messages.jsonl`：**完整多轮 LLM 对话轨迹**（append-only 记录 `system` / `user` / `assistant` / `tool_call` / `tool_result`）；
     - `output_full.md` & `result_latest.json`：完整无截断正文输出与结构化产物清单；
     - `state.json`：局部结构化状态与黑板分片引用（如幕子 Agent 的 `plan.json` / `patch.json`）。
   - 初次派发与每一次 `send_message` 复活执行，均产生独立 **`run_id`**、递增 `attempt` 并记录 `subagent_id` 与 `prev_run_id`，严格遵守 `AGENTS.md` 不变量 #16（归属校验强制验证 `subagent.task_id === task_id`）。
2. **取消调研/子 Agent 输出截断 & 主 Agent 获取全部信息**：
   - **彻底移除截断**：删除 `clipwright/supervisor/spawn.py:305` 的 `text[:2000]` 截断（UI 列表预览仍可按需展示截断摘要，但**存储层与返回给主 Agent 的正文严禁截断**）；
   - **全量返回与按需深读**：
     - 每次子 Agent 执行/复活结束，返回给主 Agent 的 `AgentResult` 必携带 `subagent_id`、`run_id`、`attempt`、**完整未截断输出正文**（超单条内联上下文阈值如 32KB 时，同步返回 `output_full_path` + `output_bytes` + `output_sha256` 供全文读取，绝不悄悄丢字）、完整 `outputs`、`writes`、`tool_calls`、`degradations`、`needs`、`report_path` 与 `cost_usd`；
     - 主 Agent 工具面提供 **`get_subagent(subagent_id, include_messages=false, message_offset=0)`** 与 **`list_subagents()`**：主 Agent 可随时读取任意子 Agent 的**全部信息**（完整输出、全部历史 run、全部工具调用明细、产物路径及分页读取完整 `messages.jsonl` 对话上下文），不再盲猜子 Agent 干了什么。
3. **通用复活工具：`send_message(subagent_id, message, attachments?, budget_delta?)`**：
   - 注册到主 Agent 工具面（`tool/surface.py`，`permission_tier="costly"`），支持传入 `subagent_id` 或唯一别名（如 `scene:A08`）；
   - **确定性复活流水线（`services/subagent_session.py`）**：
     1. 校验任务归属（`subagent.task_id === current_task_id`），跨任务直接拒绝；
     2. 单会话互斥锁（`Lock(subagent_id)`）：同一子 Agent 运行中收到新消息时按队列串行等待，严防并发写花 `messages.jsonl`；
     3. 加载 `session.json` + `messages.jsonl` + `state.json`，原样继承 `kind / role / tools / provider / model`（严格复用原权限策略，**禁止复活时越权提权**）；若历史 `messages.jsonl` 逼近上下文窗口上限，自动做保真摘要压缩（保留 `system`、全部产物引用与最近 N 轮原文，磁盘 `messages.jsonl` 仍保留全量）；
     4. 追加新的 `user` 提示词与多模态 `attachments`（如预览批注帧图或用户补传素材）→ 创建新 `run_id`（`attempt += 1`）→ 唤醒继续工作 → 落盘新轮对话与完整输出后重新进入 `idle` 休眠态；
     5. 成本累计进主任务账单，绝不双计（遵守不变量 #21）；取消主任务时 100% 级联终止所有正在运行的复活协程。
   - **替代被动便条**：`POST /api/task/{task_id}/subagents/{subagent_id}/message`（兼容旧 `/runs/{run_id}/message`）直接触发通用复活流程，取代原 `add_pending_note` 的被动内存便条模式。

#### 4.2.3 主循环并发派发 + 按幕 N 并发 Subagent 团队（基于通用复活底座，直接落地 #2）
- **解除主循环串行瓶颈**：`services/agent_loop.py:drive` 改造为支持同轮只读工具、`delegate_scene_batch` 以及**同一轮针对多个不同 `subagent_id` 的并行 `send_message` 调用**，全部通过 `asyncio.gather` + `asyncio.Semaphore(max_concurrent_scenes)`（默认 4–8，可配至 16）真正并发执行（例如图 3 一次 `send_message ×9` 并行复活 9 个幕 Subagent）。
- **`SceneSubagent` 作为通用持久 Subagent 的特化角色**：
  - 每幕对应一个持久 `subagent_id`（绑定别名 `scene:<scene_id>`），支持 `plan_scene`（输出本幕分镜、动画规划与提示词、素材清单）与 `produce_scene`（素材落实、动效代码生成、字幕对轴、局部质检，输出 `SceneTimelinePatch` + `scene_N.mp4`）；
  - 当主 Agent 跨幕巡检发现冲突、用户发来多张新图、或收到某几幕的 `VisualComment` 时，主 Agent 直接调用通用 `send_message(subagent_id="scene:A08", ...)` 并行复活受影响的几幕，**带着完整历史记忆增量修改**，其余未受影响的幕 100% 跳过。
- **SSE 幕进度与复活状态事件协议**：
  - 新增 `scene_team_init`、`scene_status_update`、`scene_team_merge` 及 `subagent_state_change(subagent_id, state: running|idle|failed, run_id, attempt)` 事件，携带 `completed_count / total_count / pending_scene_ids[]`，前端据此渲染紧凑进度条、幕矩阵与子 Agent 休眠/复活徽标，且守住 `useEditorAiBadge` 60 tok/s 0 额外重绘性能红线。

#### 4.2.4 分幕渲染缓存 + 全局 `Assemble` 专业混音（解决 G4）
- **分幕渲染 + 增量拼接（`services/scene_assembler.py` + `render.py`）**：
  - 每幕基于「本幕时间线切片 + 素材哈希 + 视觉令牌哈希」计算 `render_hash`，独立渲染缓存 `renders/scenes/<scene_id>_<hash>.mp4`；
  - 用户通过批注或补图只改了 3 幕时，**仅重渲染这 3 幕**，其余 13 幕直接流拷贝拼接（`-c copy` 或无缝转场拼接），大幅压缩迭代等待时间。
- **全局音频母带级混音（修复 `render.py:_mix_audio` 现存缺陷）**：
  - **两遍精确响度标定**：实现 FFmpeg `loudnorm` Pass-1 测量 + Pass-2 `linear=true` 精确逼近目标值（默认 `-14.5 LUFS`、真峰值 `-1.5 dBTP`）+ 后验响度报告；
  - **全量人声总线侧链闪避**：先将所有旁白/原声轨混为统一 `voice_bus`，再对**全部**章节 BGM 轨执行侧链闪避（根除当前只绑第一个人声与 `bgm_bases[:3]` 硬截断缺陷）；
  - **多章节情绪 BGM 切换 + 批量音效布点**：按 `scenes[].chapter_id` / 情绪标签选曲并加平滑淡入淡出交叉过渡；新增 `sfx_spotter` 能力自动识别章节卡、大字弹入、关键转场并对齐放置音效。

---

### 4.3 需求澄清、原声强对轴、多图路由与视觉体检闭环

#### 4.3.1 结构化多题澄清 + 执行前报价单 + 可编辑规划书（解决 G7，落地 #10）
- **批量多题澄清（扩展 `ask_user.py` & `TaskQuestionCard`）**：
  - 支持一次下发 1–4 题表单（含 `single_select` / `multi_select` / `free_text`），用户一次提交（如「原声 vs AI 配音」+「16:9 vs 9:16」+「视觉风格倾向」），减少回合数。
- **执行前预估报价（`Quote`）**：
  - 在生成《制作规划书》同时调用 `services/cost_estimator.py`，基于总幕数、总镜数、预计调用 LLM/VLM/TTS/生图/渲染次数，产出可读的**预估耗时 + 预估 Token/费用区间**，展示在规划书卡片头部；
  - 复用并挂载 `BudgetBar` 至 Copilot 顶栏/底栏，当剩余预算 < 20% 时主动发出温和提醒。
- **解锁可编辑《制作规划书》卡片（修复 `ReviewPanel.tsx:238-243` 锁死问题）**：
  - 对话流内嵌紧凑 `PlanSummaryCard`（总幕数、总镜数、总时长、风格标签、前 6 幕预览、`全屏展开` 与 `确认保存`）；
  - 全屏 `ReviewPanel` **解除 `readOnly` 锁定**，接入 `PATCH /api/requirements/{sid}/plan`：支持直接编辑视觉方向（配色板、偏好字体、动效流派）、BGM 选曲、每幕字幕错字与素材诉求，保存后立即写回权威规划书。

#### 4.3.2 原声导入 + ASR 词级时间戳 + 原稿差异纠错 + 严格强对轴（解决 G6）
- **保留词级时间戳**：修复 `plugins/stt_providers/backends.py`，完整透出 `words: [{word, start, end, prob}]`；同步修复 `tool/transcribe.py:WhisperTranscribeTool` 对 `STTResult` 的属性访问 bug。
- **原稿差异纠错（`subtitle_proofread` 能力）**：
  - 当用户同时提供了口播原声与原始文稿时，自动对 ASR 文本与原稿执行序列对齐（Needleman-Wunsch / diff-match），用原稿修正同音错字与专有名词，同时保留口播实际删改或口癖差异并汇报修正清单。
- **声学词级强对轴（`subtitle_align` 能力）**：
  - 替换 `STTService.align` 的纯字数比例切分，优先采用 Whisper 词级时间戳 / 强对轴后端（缺失时才显式降级并记入 `degradation_ledger`），并在跨幕拼接前做「单调递增 + 无重叠 + 幕尾误差 ≤ 150ms」硬校验。

#### 4.3.3 多图直传对话流 + VLM 识图归类 + 定向重录（解决 G5）
- **前端 `ComposerBar.tsx` 升级**：
  - 文件选择器启用 `multiple`，新增**拖拽上传、剪贴板 `Ctrl+V` 贴图、待发缩略图队列（支持批量预览与单张移除）**；
  - 先并行上传至 `POST /api/workspace/{project_id}/materials` 持久化到 `materials/user_uploads/`（不再走临时删除接口！），拿到 `material_paths[]` 随消息体一并发送。
- **后端多图识图与路由**：
  - 主 Agent 批量调用视觉识图能力识别每张图的画面主体、人物、文字与风格语义，输出「图片 → 目标幕 `scene_id` + 用途」映射表；
  - 仅对命中的 M 个幕并行发 `SendMessage`，重录完成后输出 Markdown **「幕号 × 替换/新增素材」对照表**，并对未采用的图片如实说明原因。

#### 4.3.4 通用 VLM 看图体检（`visual_judge`）+ 对话流折叠降噪（解决 G8 / G9）
- **通用 `visual_judge` 能力（遵循不变量 #11/#19，归插件提供）**：
  - 面向网络搜图、AI 生图、MG 渲染帧与实拍抽帧，统一评估 5 个维度：语义匹配度、主体/人物一致性、清晰度与水印检测、构图安全区与文字防遮挡、与 `visual_direction` 风格契合度；
  - 输出结构化 `JudgeVerdict`（`pass | warn | reject` + `reason` + `suggested_action`），低分素材自动换源重找或显式标为降级占位并在交付汇报中透明列出（附总到位率如 `208/212`）。
- **动画 Agent 两阶段落地（同步完成后端 Future Plan #12）**：
  - 在 `produce_scene` 中将复杂动画拆为 **Stage A（LLM 规划动画蓝图 + 生成专属代码提示词）→ Stage B（代码生成 + `visual_judge` 帧检局部回炉修复）**，天然融入分幕工作流。
- **前端对话流连续工具折叠摘要（解决 G9）**：
  - `SessionTimeline.tsx` 引入分组折叠渲染器：连续的 `tool` / `skill` / `subagent` 事件自动折叠为一行可展开摘要（例：`运行 12 次工具、派发 9 个幕 Subagent ▾`），保留默认展开的关键里程碑文本、批注卡、规划卡、变更对照表与提问卡，大幅提升长对话可读性。

---

### 4.4 前端专项适配规格（对齐现有 D1–D5 / M0–M5 架构与红线）

为防止仅停留在功能描述、落地时与现有前端重构成果（D1 监视器唯一传输条、D2 右侧单栏双 Tab、D3 底部非遮挡 Diff 抽屉、60 tok/s 性能基线、57 项快捷键、全站动态 i18n）发生冲突，补充以下 **6 大模块文件级前端适配契约**：

#### 1. Store 边界与状态隔离（不污染撤销栈）
- **新增 `src/stores/visualCommentStore.ts`**：独立管理 `mode: 'select' | 'comment'`、`draftComments`、`submittedComments`、`activeRect`、`editingCommentId`；按 `projectId + sessionId` 隔离，切换项目时原子清空并水合 `GET /api/requirements/{sid}/comments`。**严禁**将批注草稿写入 `timelineStore` 或 `historyStore`，避免 `Ctrl+Z` 误撤批注或把批注混入剪辑撤销栈。
- **扩展 `src/stores/taskStore.ts` & `src/stores/sessionTimelineStore.ts`**：新增对 `scene_team_init`、`scene_status_update`、`scene_team_merge`、`subagent_state_change`、`visual_comment_status` 五类 SSE 事件的消费，全部走既有 **帧级 rAF 合批 + O(1) 增量索引**（按 `subagent_id` 聚合多轮复活 `attempt` 与 `running/idle` 状态），确保 `useEditorAiBadge.perf.test.tsx` 连续 100 帧 `chunk/thinking` 仍保持 **0 额外重绘**。
- **扩展 `src/types/timeline.ts` & `src/features/agent/selectionSnapshot.ts`**：为 `Clip` 增加 `scene_id?: string`、`shot_id?: string`，为 `Timeline` 增加 `scenes?: TimelineSceneSpan[]`；`buildSelectionSnapshot()` 透传 `scene_id` 与所属幕起止时间。

#### 2. 监视器画布手势互斥、坐标系换算与双图合成（`src/features/preview/`）
- **手势状态机统一收口（`canvasClickAction.ts` + `PreviewPanel.tsx`）**：
  - 引入交互模式 `'select' | 'comment'`；进入 `'comment'` 模式时自动暂停播放、隐藏变换控制框、屏蔽拖拽擦洗/单击选片段/双击改字，所有指针事件交由 `PreviewCommentOverlay` 处理；
  - 批注弹窗开启时挂载既有 `useModalKeybindingGuard`（键盘锁），确保输入中文/空格/退格/方向键不误触播放或删片段；按 `Esc` 优先关闭弹窗，再按 `Esc` 退出批注模式回 `'select'`（不误清空时间轴选中状态）。
- **有效渲染区归一化坐标**：BBox 必须以 `CanvasRenderer` 实际绘制的视频画面矩形 `contentRect`（扣除 letterbox/pillarbox 黑边并计入 `zoomLevel`）为基准做 `[0, 1]` 归一化与反算，窗口缩放或切换工作区预设时框选框位置零漂移。
- **离屏双图合成一致性**：复用 `PreviewPanel.tsx:669-712` 的离屏合成逻辑，依次绘制视频/图片底图、MG 矢量层（`mgRenderer`）、文字/字幕层与 `MotionSpecOverlay` 近似层，再叠加编号红框导出 `annotated_frame`（长边 ≤1280px）与外扩 10% padding 的 `crop_frame`；无视频帧或跨域资源异常时提供可读降级提示，不崩溃。
- **入口挂载点**：批注按钮（含激活高亮态与待发数量徽标）挂载在 `PreviewPanel.tsx` 顶栏右侧缩放控件左侧，同时预留 `<Slot name="preview.toolbar" />` 供插件扩展，不破坏 D1 底部 `PreviewControls` 的传输条极简布局。

#### 3. 编辑器时间轴 Canvas 2D 适配（`src/features/timeline/engine/`）
- **幕/章节色带（Scene Band）**：在 `TimelineEngine.ts` 与 `renderers.ts` 标尺下方增加紧凑幕分区条（高度 18–20px），渲染 `A01..A16` 标题与状态点；支持 hover 高亮该幕所有片段、单击选幕、右键菜单触发「批注该幕 / 单幕重跑」。
- **标尺批注图钉**：在时间轴标尺上绘制 `VisualComment` 小气泡标记（区分草稿/处理中/已解决三色），点击图钉自动 `seek` 到 `time_sec` 并在预览画布高亮对应 BBox。
- **非遮挡 Diff 抽屉按幕分组（D3 升级）**：`TimelineDiffView.tsx` 在多幕修改场景下支持按 `scene_id` 分组折叠展示变更片段，支持按幕批量勾选合并。

#### 4. 右侧单栏双 Tab 窄栏布局适配（严守 D2：桌面端 320–420px，中心区 ≥480px）
- **`ComposerBar.tsx` 四类上下文防挤压**：同时可能存在「选中片段」「In/Out 选区」「多图上传队列」「`N 条批注` 胶囊」，窄栏下必须收纳为**单行横向紧凑胶囊条**，点击对应胶囊通过 `AnchoredPortal` 向上弹出明细浮层（支持缩略图预览、删除、跳帧），绝不把输入框挤出视口；同时接入 `multiple` 选图、拖拽放图与 `Ctrl+V` 剪贴板贴图。
- **`SceneTeamBoard` & 通用 Subagent 复活详情**：在 Copilot 顶栏/轨迹区采用「总进度条（`10/16 幕`）+ 4 列紧凑幕胶囊网格（`A01 ✓` / `A02 ⟳`）」，点击任意幕或任意阶段/调研子 Agent 进入既有 `CopilotSubagentTab`（按 `subagent_id` 聚合展示全部历史轮次、完整未截断输出正文与工具轨迹），并内嵌通用 **`send_message` 复活追问框**（取代旧被动便条）与「单幕重跑」按钮。
- **连续工具调用折叠摘要（`SessionTimeline.tsx`）**：仅在视图层用 memoized selector 将连续同类 `tool / skill / subagent` 行归并成 1 行可展开摘要（运行中组默认露最新一条状态；遇到 `error / degradation / question / comment_receipt / delivery_summary` 强制断组显露），不改动底层事件数组、不破坏 `EventFeed` 250 条窗口化。
- **聊天流交付卡片（`DeliverySummaryCard`）**：将原本藏在 Trace Tab 的完成/降级信息以紧凑卡片引入聊天流，支持双列变更表（点击幕号直接跳转预览播放头）、素材到位率（如 `208/212`）与未采用素材说明，所有文本字段强制过 `asText()`（不变量 #13）。

#### 5. 规划书交互解锁、多题表单与预算提醒
- **解锁 `ReviewPanel.tsx`**：移除 `ReviewPanel.tsx:238-243` 对 `PlanReviewPanel` 的 `readOnly + hideConfirm` 强制锁定，接入 `VisualDirectionCard`（配色板/字体/动效流派切换）、`QuoteBanner`（执行前耗时与费用预估）、每幕镜头数与字幕错字行内编辑；点击「保存并确认」时先 `PATCH /api/requirements/{sid}/plan` 写回，再触发 `confirmPlanAction`。
- **多题澄清升级**：`TaskQuestionCard.tsx` 与 `SessionTimeline.tsx (QuestionActions)` 兼容单题单选老格式与新 `questions[]` 批量表单（支持 `multi_select` 复选框 + 底部统一提交）。
- **挂载孤岛 `BudgetBar`**：将当前未挂载的 `src/features/supervisor/BudgetBar.tsx` 轻量化后接入 Copilot 顶栏/底栏状态条（仅在配置了预算上限或余额低于 20% 时显露提醒）。

#### 6. 快捷键、API 客户端、i18n 与主题适配清单
- **快捷键（`src/features/keyboard/defaultBindings.ts`）**：新增 `preview-comment`（默认 `shift+c`，零冲突，绝不占用 `c` 剃刀工具），自动纳入设置页冷启动冲突检测与快捷键速查表（57 → 58 项）。
- **API 客户端（`src/services/api/`）**：
  - `workspace.ts`：`uploadAnnotationFrames(projectId, fullBlob, cropBlob)`、`uploadMaterialsBatch(projectId, files[])`；
  - `requirements.ts`：`submitComments(sid, comments[])`、`listComments(sid)`、`updateComment(sid, cid, patch)`、`patchPlan(sid, patch)`、`getPlanQuote(sid)`；
  - `task.ts`：`listSubagents(taskId)`、`getSubagent(taskId, subagentId, opts)`、`sendSubagentMessage(taskId, subagentId, text, attachments)`、`team(taskId)`、`rerunScene(taskId, sceneId, instruction)`。
- **全站动态 i18n & 双主题**：所有新增按钮、提示条、胶囊、弹窗、批注状态、幕进度与错误文案必须同步补齐 `src/locales/zh.json` 与 `src/locales/en.json`（过 `npm run check:i18n`），并在暗/亮双主题下校验 BBox 框选框、批注编号与按钮对比度（不低于 WCAG AA）。

---

### 4.5 插件化架构边界：Engine（内核）vs Plugin（插件）

严格遵循 ClipWright 插件化总纲（`docs/pluginization-plan-2026-09-10.md` §1.3）与 `AGENTS.md` 不变量 #11/#12/#19/#24/#26：
> **判据**：被两个以上插件共同读写的数据契约、运行时调度、权限/安全门、持久化存储与计费底线归 **Engine**；一切可替换的领域判断、算法、外部服务、曲库/音效/风格包与特定业务入口归 **Plugin**；**禁用插件即能力消失（返回 `ToolStatus.NOT_FOUND` + 透明降级），严禁在 Engine 中留硬编码后门**。

| 模块 / 能力 | 归属 | Engine 职责（内核接口 / 协议 / 骨架） | Plugin 职责（可插拔实现 / 语义能力） |
|---|---|---|---|
| **1. 通用 Subagent 复活与并发团队（M2）** | **Engine 为主，角色可插件化** | `subagent_id` vs `run_id` 双层契约、持久会话落盘（`messages.jsonl` / 无截断 `output_full.md`）、`send_message` / `get_subagent` / `list_subagents`、单会话互斥锁、归属与防提权校验、`agent_loop` 并发派发、级联取消、账单与 SSE 事件 | 特定领域子 Agent 角色定义、领域 Skill 与 Prompt 覆盖（经统一 Contribution 契约注册） |
| **2. 幕归属 & 预览框选批注（M1）** | **Engine（预留 Slot）** | `Clip.scene_id` / `Timeline.scenes[]` 中立 Schema、`VisualComment` 契约、双帧原子落盘、`context_loader` 多模态注入；前端 `visualCommentStore`、`PreviewPanel` 框选层、`TimelineEngine` 幕色带/图钉、`ComposerBar` 胶囊 | 通过 `<Slot name="preview.toolbar" />` / `copilot.composer-action` 扩展自定义检视或批注快捷动作（写盘与撤销栈归宿主） |
| **3. 分幕缓存渲染 & 母带混音（M2）** | **Engine 骨架 + Plugin 音乐/音效** | 分幕 `render_hash` 缓存与 `assemble_video` FFmpeg 拼接；底层混音原语（`voice_bus` 全量人声侧链闪避、二遍精确 `loudnorm`、轨道交叉淡变） | 章节情绪选曲与曲库：`plugins/bgm_library/`、`plugins/ai_music_gen/`（能力 `bgm_match`）；批量音效布点与音效库：`plugins/sfx_spotter/`（能力 `sfx_spotter`） |
| **4. 澄清、规划书与执行前报价（M3）** | **Engine 协议 + Plugin 风格/定价** | `ask_user` 多题表单协议、`ProductionPlan` / `visual_direction` / `TypeBundle` 中立 Schema、`PATCH /plan` 持久化；报价聚合框架 `cost_estimator`（只做调用量 × 插件自报单价聚合，**不写死任何厂商定价**） | 各 Provider / Tool 插件自声明单价与速率元数据；具体视觉风格与视频类型集合：`plugins/custom_style/`、`plugins/*_category/` |
| **5. 原声词级转写、原稿纠错与强对轴（M3）** | **Engine 薄门面 + Plugin 全量实现** | `WordTiming` / `CaptionClip` 中立契约、`STTService` 薄路由、跨幕时间戳单调递增/无重叠硬校验门禁与 `degradation_ledger` | 词级转写：`plugins/stt_providers/`、`plugins/whisper_stt/`（`subtitle_transcribe`）；原稿纠错与声学强对轴：`plugins/subtitle_align/`（`subtitle_proofread`、`subtitle_align`，支持 WhisperX/CTC/MFA 热替换） |
| **6. 多图上传 + VLM 识图归幕路由（M3）** | **Engine 存盘 + Plugin 识图路由** | `POST /api/workspace/{id}/materials/batch` 持久化落盘与索引、`ChatRequest.attached_material_paths` 传参 | VLM 批量识图与幕语义归类：`plugins/media_router/`（或扩展 `plugins/local_material/`，提供 `media_vision_route` 能力，不沉入 `services/`） |
| **7. 通用 VLM 看图体检（M4）** | **Engine 契约 + Plugin 实现** | `JudgeVerdict` 标准化回执结构、质检降级收据门禁；前端 `DeliverySummaryCard` 通用渲染 | 通用视觉体检：`plugins/visual_judge/`（能力 `visual_judge`，覆盖搜图/生图/MG/实拍帧 5 维体检，禁用即优雅跳过） |
| **8. 动画两阶段：规划出词 → 生成代码（M4）** | **Engine 编排骨架 + Plugin 流派/引擎** | `AnimationBlueprint` / `CompiledAnimationPrompt` 协议、`artifacts/animation/` 落盘、两阶段编排与局部修复骨架、Provider 双角色路由协议、`mg_def`/`motion_spec` 前端安全白名单校验（不变量 #22） | 具体动效流派规划、代码生成与渲染后端：`plugins/mg_animations/`、`plugins/text_motion_llm/`、`plugins/kinetic_typography/`、`plugins/lottie_animations/`、`plugins/pv_engine/` 等（经 `animation_plan` / `animation_codegen` / `animation_render` 能力解析） |

---

## 五、分阶段实施路线图（M1–M4）

| 阶段 | 里程碑主题 | 核心交付范围（前 + 后） | 顺带完成的 Future Plan | 验收标准（Exit Criteria） |
|---|---|---|---|---|
| **M1（P0 · 约 2 周）** | **幕归属模型 + 预览画布框选批注闭环** | 1. `Clip.scene_id` & `Timeline.scenes[]` 前后端一等落盘；<br>2. 前端预览区顶部「批注」按钮 + BBox 框选 + 多条批注胶囊 + 双帧图捕获落盘；<br>3. 后端 `VisualComment` Schema / API / `context_loader` 多模态注入 + 定向局部修改回执 | #5（核心交互）、#7（上下文精准定位） | 选中任意片段/画面框选 3 处批注一次发送，LLM 能准确读出帧图/坐标/文字内容并定向改完对应片段，回执可一键定位核验；前端 `typecheck + check:i18n + vitest` 全绿 |
| **M2（P0 · 约 3 周）** | **通用 Subagent 复活机制 + 按幕 N 并发团队 + 分幕增量合片** | 1. 通用 Subagent 持久会话（`subagent_id` + `messages.jsonl` + 取消调研 2000 字截断 + `get_subagent` 全量读取 + 通用 `send_message` 复活工具）；<br>2. 解除 `agent_loop.py` 串行限制，支持 `delegate_scene_batch` 与多路 `send_message` 真并发；<br>3. 分幕渲染缓存 + `assemble_video`（二遍 LUFS + 全量人声侧链闪避 + 多章节 BGM）；<br>4. 前端幕并发进度矩阵、通用子 Agent 复活追问与连续工具折叠摘要 | **#2、#3、#7、#5（完成）** | 任意已结束的调研/阶段/幕子 Agent 均可通过 `send_message(subagent_id)` 带完整历史复活继续工作；主 Agent 可拿到 100% 无截断输出与轨迹；8+ 幕并行且批注修改 2 幕时其余幕 100% 缓存命中；60 tok/s 0 额外重绘 |
| **M3（P1 · 约 2–3 周）** | **规划书可编辑化 + 报价单 + 原声强对轴 + 多图识图路由** | 1. 多题澄清表单 + 执行前 `Quote` 报价卡 + 挂载 `BudgetBar`；<br>2. 解锁 `PlanReviewPanel` 内联编辑 `visual_direction` / BGM / 字幕错字并 `PATCH` 写回；<br>3. 修复 Whisper 词级时间戳 + 原稿差异纠错 + 声学强对轴；<br>4. `ComposerBar` 多图直传/粘贴/拖拽持久化 + VLM 识图归幕重录 + 变更对照表 | **#10（完成）**、#8（部分）、#11（主干） | 确认规划前可直接微调配色/字体/动效并看到报价；15 分钟原声自动修错字且幕尾对轴误差 ≤150ms；对话一次发 10 张图自动归类进对应幕并只重录受影响幕 |
| **M4（P1 · 约 2 周）** | **通用 VLM 看图体检 + 动画两阶段生成 + 提示词收口与音效布点** | 1. 插件化 `visual_judge` 能力（搜图/生图/MG 帧体检 + 到位率与降级对照）；<br>2. 动画 Agent 落地「Stage A 规划出词 → Stage B 代码生成与局部修复」；<br>3. 批量音效布点 `sfx_spotter`；<br>4. 全量提示词收口 `prompts.py` + Golden Harness 回归门禁 | **#6、#12（完成）**、#4（主干） | 动画首轮过检率较基线显著提升；低清/错图自动拦截并透明回报；所有提示词 100% 在 `prompts.py` 过快照回归；不变量全绿 |

---

## 六、架构不变量与工程护栏（全阶段必守）

1. **能力走插件、引擎不写死后门（不变量 #11/#12/#19）**：`visual_judge`、`subtitle_transcribe`、`subtitle_align`、`subtitle_proofread`、`media_vision_route`、`bgm_match`、`sfx_spotter`、`animation_plan`、`animation_codegen`、`animation_render` 均作为语义能力由插件注册，`capability_matrix.TIER_MAP` 保持为空；Engine 不写死厂商单价、不沉入领域判断，能力缺失返回 `ToolStatus.NOT_FOUND` 并走透明降级。
2. **渲染边界与预览安全（不变量 #13/#22）**：前端所有模型/批注回执文本统一过 `asText()`；预览区批注截帧复用绝对时钟合成画布（解码池 ≤2 路）；动画两阶段生成的代码仅在后端受限渲染器出帧，**严禁将任何模型生成的 HTML/JS 注入前端主文档**。
3. **运行身份与 SSE 生命周期（不变量 #15/#16/#17/#21）**：每个幕 Subagent 的每次重录生成独立 `run_id` 与递增 `attempt`；批注触发的续跑严格继承黑板（`seed_blackboard`）且遵守 `capped` 收口与 escrow 质量预算不双计规则；单任务单共享 SSE 流，不额外建连。
4. **提示词唯一源（不变量 #23）**：所有新增的幕 Subagent、Visual Judge、两阶段动画 Planner/Codegen 系统提示词统一收口在 `clipwright/prompts.py`，配运行时捕获快照测试。
5. **前后端质量门禁**：前端每次改动必过 `npm run typecheck` + `npm run check:i18n`（中英文双语 100% 同步）+ `vitest` + `vite build`；后端必过 `pytest` + `ruff` + prompt lint。

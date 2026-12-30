# Clipwright · 素材检索与全片剪辑 Coding Plan

2026-12-28 · v0.1 待实施 · `feat/zam_edit_material_refined` · [PRD](edit-material-agent-refined-prd-2026-12-28.md) · [优化总纲](edit-material-agent-refined-plan-2026-12-28.md)

对照基线为后端 `728d9592`、客户端 `53e1e1e`。下文复用已有入口，新增字段、接口、预算初值和测试名均为提案。勾选任务时附上提交、运行命令、结果及可复核的样例。效果指标在 M0 建基线，M4 决定能否启用。

## 1. 开工顺序

**第一条端到端用例**　在空项目上传一段只有第 42 至 46 秒才出现目标动作的实拍。指定其中 42.5 至 45.5 秒，走真实 Material、黑板、Edit、预览和导出。在原片直读、预裁成功、批量失败转单条三条路径中，逐帧比对这个片段。随后让另一项目以相同关键词搜索，验证隔离。

| 里程碑 | 依赖与可并行工作 | 交付给下一步的条件 |
|---|---|---|
| M0 基线 | 先冻结输入。测试工程与人工标注并行 | 五组断点逐层可复现或列为未证实，能从输出反查输入 |
| M1 选段正确性 | 先定时间与身份契约，再并行建索引、接入候选、改裁剪 | 上述用例通过，场景合拆、旧工程、锁定与失败恢复有回归保护 |
| M2 检索 | 依赖 M1，可独立使用固定需求及媒体库 | 多路召回与时序复验可单开，给出真实可用备选或缺口 |
| M3 全片剪辑 | 依赖 M1，与 M2 并行，先用冻结候选 | 全片分配与声画意图可单开，音频与动画接受局部更新 |
| M4 联调与交付 | 接口模拟可提前，最终验收依赖 M2 和 M3 | 用户可审阅、局部更换、撤销。实际输出通过 G1–G6 后再放量 |

这是开发依赖。运行时仍由主 Agent 按需派发阶段，允许音频先行、已有时间线、缺少实拍及局部续跑。阶段之间只交换类型化数据，禁止互相递归派单。

## 2. M0 · 留下能复现的失败

- [ ] **M0-01 固定输入与评测环境**　复用[真实素材基准](../scripts/benchmark_real_material.py)的切分和检索入口，保留[历史指标脚本](../scripts/verify_all_metrics.py)作为回归参考。另建端到端执行器，记录双仓提交、硬件、编解码器、模型与插件版本、配置、随机种子、各源结果快照和费用上限。划分调试集与独立验收集。原始私有素材仅驻留授权工作区。
- [ ] **M0-02 补五组最小复现**　先跑原版，保存每组第一处偏差与实际成片。对尚未证实的风险保留样例，不能靠直接给 Edit 灌入正确结果判定已修复。
- [ ] **M0-03 建立逐项对账**　对每个 `need_id` 记录召回窗口、复核结果、综合名次、规划选择、裁剪参数、时间线片段、解码实测和人工标注。允许多个正确窗口。缺证据时区分没执行、执行失败、无可用素材及没能验证。全程用项目内相对引用，日志不收集明文转写或私有帧。

| 组 | 控制变量 | 首要断言 |
|---|---|---|
| A 片尾动作 | 同一原片两处相似镜头，仅后者有完整动作 | 预览与成片都取指定子窗口，预裁不重复加偏移 |
| B 名次交接 | 首名综合分高但原始分低，另跑首选损坏 | 预取与单条同选首名，失败按允许的次序改选并留痕 |
| C 场景继承 | 两句短场景合并，随后拆分，另加独立长场景 | 每句原话、字幕和素材绑定能回到原 ID，没有遗漏与错挂 |
| D 来源与备选 | 交换来源返回顺序，加入超时源，最后禁用外部源 | 相同可用集合结果稳定，项目图片和本地镜头仍能进入候选 |
| E 全片声画 | 唯一结论镜头、跨镜对白、非零首拍 | 结论保留证据，口播只出现一次，剪点按真实首拍和句界计算 |

## 3. M1 · 让选中的区间到达成片

### 3.1 先固定数据契约

扩展[阶段模型](../clipwright/schema/agent.py)、[内容模型](../clipwright/schema/content.py)和[时间线模型](../clipwright/schema/timeline.py)。沿用现有 `candidate_clips[].suggested_assets[]` 和 `Clip`，按 `schema_version` 读取。下表是新增或复用的逻辑字段，实际序列化统一出自模型。

| 数据与写入方 | 最少信息 | 消费约束 |
|---|---|---|
| `MaterialNeed` · Structure / Material | `need_id, scene_ids, phrase_ids, role, must_show, exclusions, min_duration_ticks, required, scope` | 角色区分实证、演示、反应、氛围。保留原始场景顺序与指定窗口 |
| `SourceWindow` · 索引 | `project_id, asset_id, content_digest, index_version, shot_ref, in_ticks, out_ticks, handles` | `window_id` 由项目、资产、完整摘要、索引版本及起止点确定。短引用只供查找，余量分别记录前后可用长度 |
| `Candidate` · Material | `need_id, window_id, placement, evidence[], verification, rights, availability, score_parts, final_score, rank` | `placement` 绑定原句和目标位置。证据有类型、时间、置信度和来源。未知分为 null。名次从 1 开始，排除项另存 |
| `MaterialGap` · Material / Edit | `need_id, scene_ids, target_range, missing_action, min_duration_ticks, reason, tried_ids, next_actions, fingerprint` | 待分析可等候或重试，实证缺失不允许用近似图补成成功。按产生阶段分开写入 |
| `CutDecision` · Edit | `decision_id, scene_ids, phrase_ids, planned_ref, actual_window_id, source_range, timeline_range, speed, media_mode, override_reason, locks` | 已确定的决定不可原地改写。重选生成后继决定，保留前一个 ID。用户硬指定无法满足时禁止自动替换 |
| `SoundIntent` · Edit，执行回执归 Audio | `decision_id, strategy, voice_source, source_range, timeline_range, anchor_id, offset_ticks, mute_embedded, transition` | 显式标出入点或出点锚。偏移 = 对应音频边界减画面边界。音轨、字幕和实测锚由 Audio 返回 |
| `EditProposal` · 项目服务 | `proposal_id, task_id, run_id, project_id, base_revision, board_revision, policy_digest, dependency_digest, touched_ids, diff, status` | 绑定项目版本、任务代际和素材依赖。客户端只提交意图与提案 ID，不能提交任意文件路径或替代执行计划 |

**时间口径**　沿用[时间基座](../clipwright/utils/timebase.py)的每秒 120000 tick，区间均为左闭右开。源 PTS、时间线和可播放文件位置独立。可变帧率按实际 PTS 查帧，输出按有理帧率吸附，音频按采样率换算。变速时以实际消耗的源长度检验余量。秒只在现有 API、界面和媒体处理边界转换。

| 示例，1 倍速 | 源区间 ticks | 成片区间 ticks | 写入原片溯源字段 | 播放文件的 `source_offset_sec` |
|---|---|---|---|---|
| 直读原片 | `[5100000,5460000)` | `[1200000,1560000)` | 原资产、42.5 至 45.5 秒 | 42.5 |
| 已精确预裁为 3 秒 | 同上 | 同上 | 同上 | 0 |

若预裁带前置余量，按预裁文件真实起点求文件内偏移。不得把预裁路径当作原片身份。旧工程缺窗口时保留原播放字段，按文件级候选展示，历史依据标为未知。旧工程只读打开时不改写数据。

### 3.2 按真实链路逐项接通

- [ ] **M1-01 校验身份与时间**　在[场景定位](../clipwright/services/scene_grounding.py)与[结构阶段](../clipwright/agents/structure_agent.py)沿用 `asset:…#sN`。在允许的项目集合中解析短摘要，校验完整内容、索引代际、区间、权限与唯一性。短码冲突、越界、已删除、文件变化分别返回失败原因。先写时间换算、重复前缀和旧数据往返测试。
- [ ] **M1-02 接通上传与索引**　在[工作区 API](../clipwright/api/workspace.py)、[工作区登记](../clipwright/services/workspace_index.py)和[识别服务](../clipwright/services/recognition.py)合并单传、批传、扫描、首次取用的任务入口。文件原子落盘后异步调用[现有索引构建](../clipwright/services/content_index.py)，按项目、摘要、分析配置与版本去重。先提供探测和切镜，再按权限补转写与视觉。状态为 `pending / analyzing / partial / ready / failed / removed`。替换、删除先使旧代际不可查询，迟到结果不能重新登记。失败分片可单独重试。
- [ ] **M1-03 在调用前求权限交集**　在[索引查询](../clipwright/services/content_query.py)、[素材源注册表](../clipwright/material/registry.py)及模型、识别、下载、缓存读取入口统一使用有效策略。`project_only` 约束来源，`local_only` 阻断外发，覆盖查询改写、模型规划、视觉验证及影子运行。明确区分未配置来源和空允许集合。无本地能力时返回部分结果。缓存键包含项目、来源及版本、策略、需求、筛选条件、返回数与索引代际，命中后重新鉴权。
- [ ] **M1-04 固化排名和按句落位**　在[素材阶段](../clipwright/agents/material_agent.py)保存综合名次和分项，去掉无外部源时跳过项目图片的提前退出。将[按句落位](../clipwright/services/mv_material.py)的结果显式写入候选。用全新反序列化对象接入 Edit，证明无需共享可变场景对象。对旧候选保留兼容排序，标明依据缺失。
- [ ] **M1-05 完成阶段读写与恢复**　按下表同步修改装配、合并和检查点。用真实阶段执行一次从 Material 到 Edit 的往返，另测大结果、黑板冲突与恢复。取消、预算、锁定检查在本步起生效。
- [ ] **M1-06 一份决定驱动全部裁剪**　在[剪辑阶段](../clipwright/agents/edit_agent.py)让 `_prefer_material_refs` 比较具体窗口，`_prefetch_first_trims` 与 `_process_scene_units` 消费同一决定。移除交接后的原始分重排。覆盖画中画、[批量裁剪](../clipwright/tool/video_batch.py)、[单条重试](../clipwright/tool/video.py)及[对话替换](../clipwright/services/requirements_service.py)。批量结果按决定 ID 匹配，部分失败只重试失败项。复核取用文件、时长和可解码性，实际执行成功后写回溯源。不足一秒的余段必须补齐、合法并入邻段或报缺口。
- [ ] **M1-07 保护合拆前的原始绑定**　合并时拼接有序场景、句子、候选和证据。拆分按交集生成子区间并保留父 ID。用独立片段 ID 表示新位置，禁止用重排后的数组下标找原素材。跨边界原句允许拆成多个显示区间，原声与字幕不得重复。同步校验轨道锁、资产锁、源区间锁、成片区间锁，无法满足时保留原稿。

| 链路 | 必改入口与验证 |
|---|---|
| 读取 | [阶段装配](../clipwright/services/stage_inputs.py)先 `resolve_refs` 再校验模型。[素材查询工具](../clipwright/tool/material_query.py)同样能读列表和产物引用。缺必填键逐项报告，保持 Edit 的候选可选 |
| 写入 | [黑板权限](../clipwright/services/task_blackboard.py)和[阶段合并](../clipwright/services/stage_merge.py)同步登记输出。Material 写候选与缺口，Edit 写决定摘要、声画意图和视频/图片轨，Audio 写音轨/字幕，Animation 写动画/文字。公共时间线按轨道所有权合并并保留用户轨 |
| 一致性 | 单值接近 2 MiB 时将证据存入任务工作区，黑板只存摘要与带版本的引用。提交前校验整批归属、大小与结构，再持锁比较修订号并一次替换。模拟最后一项非法，前面项目也不能生效。旧 run 的迟到结果不得覆盖最新状态 |
| 恢复 | 扩展[阶段摘要](../clipwright/services/stage_subagent.py)与[检查点](../clipwright/services/checkpoints.py)。[主 Agent](../clipwright/services/agent_kernel.py)续跑先继承黑板，再验证项目、锁、来源政策、需求、文件和模型版本。维护需求到资产的依赖，局部失效。真实重跑创建新 `run_id` 并递增 `attempt`，复用键不充当运行身份 |

## 4. M2 · 让 Material 找到动作和可用备选

- [ ] **M2-01 从全片提取需求**　将上下场、简报、禁用项和已确认事实压成结构化 `MaterialNeed`。模型拆出“关闭开关 → 经过路标 → 展示差别”三个可观察状态。用[集中提示词](../clipwright/prompts/material.py)及[公共导出](../clipwright/prompts/__init__.py)管理文案。模型不可用时保留明确引用与现有文本查询，未经判断的角色标未知。
- [ ] **M2-02 多路检索与公平复核**　先查指定内容、[项目镜头](../clipwright/tool/content_query.py)、[项目图片](../clipwright/services/workspace_materials.py)和获准的[本地来源](../plugins/local_material/local_folder.py)。并行汇总转写、结构化条件、视觉标签与可用向量。仅剩缺口且允许时补外部来源。每路独立超时，保留失败明细。先按各路名次倒数融合，按内容摘要、时间重叠与近似画面折叠副本，保留不同动作及授权出处。同分以稳定 ID 决胜。
- [ ] **M2-03 验证动作过程**　先筛越权、缺帧、过短和主体不符项，再给不同镜头分配复核机会。比较前中后帧，对变化点追加短序列。分别保存 `visual / transcript / audio_event / inferred` 证据与对应时间。仅有[声音能量峰](../clipwright/services/content_audio.py)不能推定具体声源。验证缺失与实测 0.5 分分开。实证必须满足所需状态和顺序，旁白或文件标题不能替代画面。
- [ ] **M2-04 生成可执行名次**　按证据充分性、可用长度、画幅、景别及风格计算可解释的综合名次。评分版本和权重随评测冻结，跨来源原始分不直接混排。通过[语义能力解析](../clipwright/tool/capabilities.py)取用文件，复核下载件与预览一致、授权有效、能解码。失败沿候选表继续，用户锁定则暂停该项。每个改选保留原因与排除记录。
- [ ] **M2-05 控制补搜与费用**　缺口原因至少区分分析未完成、无匹配、太短、内容相反、未核实、源不可用、授权未确认。按需求、约束、可用内容版本生成指纹，同一缺口最多一次补搜、一次主 Agent 重派，跨续跑复用计数。新文件只重开相关缺口。未满足的实证回报主 Agent，允许主讲或标明用途的示意画面继续。

**首轮实验预算**　建议每需求每路至多 8 项，去重后至多 6 个窗口进入视觉复核，首轮每窗 3 帧，最多 2 路同时下载。全任务另设总抽帧、调用、下载字节和墙钟限制，由 M0 设备与预算样本校准后冻结。翻译、补搜、复验共用上限。任务剩余预算、用户设置与能力权限优先。付费前预占额度，沿用既有工具结算与质量预留，不另记第二笔。停止后取消待发调用，丢弃迟到写入，保留已发生的真实费用。

## 5. M3 · 让 Edit 安排全片与声音

- [ ] **M3-01 形成全片约束**　从现有剪辑档案扩展为章节目标、必讲点、先后依赖、可调时长、唯一证据和声音锚点。模型经[阶段提示词](../clipwright/prompts/agents.py)给出段落备选与理由，只能选已解析 ID。结构校验拒绝未知引用、越界时间和改写原话。缺模型时按原结构与有效候选生成保守剪法，列出未验证项。
- [ ] **M3-02 全局分配镜头**　先预留硬指定和唯一实证，检测约束冲突。逐章维护已用源区间、主体位置、视线方向、动作状态和未兑现事实。初始每段最多 3 种方案，每章保留 4 个可行前缀。淘汰硬冲突后依次比较事实覆盖、动作连续、重复时长、可读性和节奏。同分回到候选名次与稳定 ID。章末复查接缝及后续可行性，搜索耗尽时报告未解项。记录有意回看及改选理由。
- [ ] **M3-03 把意图落实成剪点**　用[口播边界](../clipwright/services/speech_edit.py)、动作准备与结果、呼吸、声音起落、[最短可读时长](../clipwright/services/shot_floor.py)和[节拍网格](../clipwright/services/mv_cues.py)生成可选点。先保护锁、事实和句义，再选动作与节奏。示例为 120 BPM、首拍 0.23 秒，候选含 0.73、1.23 秒。禁用零起点重算。可变速度使用实测拍点，低置信回退。剪点调整后重算相邻边界，检查总长、间隙、重叠及转场余量。
- [ ] **M3-04 分开画面切点与声音边界**　读取[主 Agent 已选策略](../clipwright/tool/asset_recognition.py)及 `skip_tts`，不得擅自改成配音。口播连续时补画面默认静音。[Audio](../clipwright/agents/audio_agent.py)落实意图并检查同一原声只播一次。画面在 10 秒切换，J-cut 可让下一段在 9.7 秒进入，L-cut 可让上一段到 10.4 秒结束。分别测 −0.3 和 +0.4 秒。可见口型必须同步。缺少声音余量时保留连续主声或改为同步切并记录原因。
- [ ] **M3-05 双向对齐与局部重排**　先有声音则按[实测短语](../clipwright/services/speech_alignment.py)组织画面。后配音则比较暂定与实际锚点，仅在最近固定边界间重分配可伸缩镜头。超出可调范围时返回所缺时长。按决策版本通知 Audio 重排字幕、[Animation](../clipwright/agents/animation_agent.py)更新动画窗口与主体安全区。[时间线收尾](../clipwright/services/timeline_finalize.py)复验跨轨版本，拒绝使用过期锚点交付。
- [ ] **M3-06 验证 P2 回退**　多机位依据共同时钟或多点音频对齐结果检查偏移和漂移。证据不足时保留主机位与连续主声。无口播项目仅在用户提供或授权的音乐上读取可信段落与拍点，否则按动作和现场声剪。两类均保留失败理由，并参加完整盲评。

**全局分配回归**　开头可用 A、B，A 分更高。结论只有 A 能证明，禁止复用。断言开头使用 B、结论使用 A，且能解释保留原因。再锁定开头必须用 A，预期给出冲突与补料建议，不能偷换开头或把 B 冒充结论。

## 6. M4 · 让用户核对、替换和撤销

### 6.1 接口提案与并发规则

使用现有[项目 API](../clipwright/api/project.py)与[任务 API](../clipwright/api/task.py)的权限检查。以下接口建议使用 `schema_version=1`，新增字段可选，旧项目按原路径读取。提案及证据读取均验证项目、任务和 run 的实际归属。

| 请求 | 输入与结果 |
|---|---|
| `GET /api/workspace/{project_id}/analysis` | 按资产分页返回状态、已完成维度、缺失项、版本和可重试原因。文件存在性沿用工作区目录树 |
| `GET /api/task/{task_id}/edit-decisions/{decision_id}` | 返回计划与实际窗口、时间码、证据摘要、授权、入选理由、最多两个首屏备选及后续游标。预览只使用经授权的媒体引用 |
| `POST /api/project/{project_id}/edit-proposals` | 传任务、run、基础版本、选区、替换目标和允许变化的属性。返回提案、受影响轨道与相邻转场、总长差、冲突及可预览引用。此时项目内容不变 |
| `POST /api/project/{project_id}/edit-proposals/{id}/apply` | 传基础版本及幂等键。成功返回新修订号、应用回执和改动前的稳定 `version_id`。冲突返回 409 及过期原因，重新生成差异 |
| `POST /api/project/{project_id}/edit-proposals/{id}/cancel` | 幂等关闭待应用提案，不写时间线。与应用竞争时仅一次状态转换成功 |
| `POST /api/project/{project_id}/edit-proposals/{id}/undo` | 传当前版本、应用回执及幂等键。无后续改动时恢复到应用前内容并生成新修订。已发生手改则返回冲突，保留新稿 |

- [ ] **M4-01 建立项目并发保护**　在[项目存储](../clipwright/services/project_manager.py)统一手动保存、[任务自动同步](../clipwright/services/task_project_sync.py)、最终同步及版本恢复的条件写入。引入单调项目修订号，不能用轨道签名或最后写入者替代。黑板版本只约束阶段结果。应用前检查任务归属、活动代际、最新锁、素材摘要、来源政策和关联决定。修改锁或删除素材同样使旧提案失效。旧客户端缺少并发条件时不得绕过保护覆盖新稿。
- [ ] **M4-02 持久化应用与恢复**　扩展[版本管理](../clipwright/services/versioning.py)和[版本 API](../clipwright/api/versions.py)，按稳定版本 ID 恢复。先准备快照，项目修订、提案状态及幂等回执在同一原子提交点生效，再更新黑板投影。崩溃后按回执补投影，禁止重复应用。相同键同参数重放原回执，同键异参数拒绝。测试提交前中断、提交后断线、两次应用竞争、取消竞争、撤销时版本列表已变化。
- [ ] **M4-03 接入审阅操作**　扩展[素材面板](https://github.com/Zam233/Clipweight_Client/blob/53e1e1e755b46e2f9be4b386029c204155c726f5/src/features/workspace/WorkspaceMaterialsPanel.tsx)、[片段时间属性](https://github.com/Zam233/Clipweight_Client/blob/53e1e1e755b46e2f9be4b386029c204155c726f5/src/features/properties/sections/TimingSection.tsx)、[差异计算](https://github.com/Zam233/Clipweight_Client/blob/53e1e1e755b46e2f9be4b386029c204155c726f5/src/features/agent/timelineDiff.ts)与[差异视图](https://github.com/Zam233/Clipweight_Client/blob/53e1e1e755b46e2f9be4b386029c204155c726f5/src/features/agent/TimelineDiffView.tsx)。支持来源与处理限制分开设置、状态重试、定位到原片、带前后文试听、三类片段锁与轨道锁。仅换画面默认保留声音、字幕及总长。已有未保存编辑先沿用保存流程并刷新基础版本，保存失败时保留本地稿。切任务立即清空旧预览与提案入口。
- [ ] **M4-04 更新类型和事件**　在[时间线类型](https://github.com/Zam233/Clipweight_Client/blob/53e1e1e755b46e2f9be4b386029c204155c726f5/src/types/timeline.ts)、[时间线状态](https://github.com/Zam233/Clipweight_Client/blob/53e1e1e755b46e2f9be4b386029c204155c726f5/src/stores/timelineStore.ts)、[项目请求](https://github.com/Zam233/Clipweight_Client/blob/53e1e1e755b46e2f9be4b386029c204155c726f5/src/services/api/project.ts)、[工作区请求](https://github.com/Zam233/Clipweight_Client/blob/53e1e1e755b46e2f9be4b386029c204155c726f5/src/services/api/workspace.ts)及[任务请求](https://github.com/Zam233/Clipweight_Client/blob/53e1e1e755b46e2f9be4b386029c204155c726f5/src/services/api/task.ts)接入上述数据。任务运行时复用[现有事件结构](https://github.com/Zam233/Clipweight_Client/blob/53e1e1e755b46e2f9be4b386029c204155c726f5/src/features/task/eventSchema.ts)与[共享流](https://github.com/Zam233/Clipweight_Client/blob/53e1e1e755b46e2f9be4b386029c204155c726f5/src/features/task/useTaskEvents.ts)，新增 `detail` 摘要含阶段、状态、决定或缺口 ID、修订号。大证据按需取。无任务的上传分析走工作区状态查询。按[任务与代际](https://github.com/Zam233/Clipweight_Client/blob/53e1e1e755b46e2f9be4b386029c204155c726f5/src/stores/taskStore.ts)丢弃迟到响应。所有动态文本经[安全渲染](https://github.com/Zam233/Clipweight_Client/blob/53e1e1e755b46e2f9be4b386029c204155c726f5/src/lib/render.ts)转换。
- [ ] **M4-05 核对实际成片**　向[预览画面](https://github.com/Zam233/Clipweight_Client/blob/53e1e1e755b46e2f9be4b386029c204155c726f5/src/features/preview/engine/compositor.ts)、[预览声音](https://github.com/Zam233/Clipweight_Client/blob/53e1e1e755b46e2f9be4b386029c204155c726f5/src/features/preview/engine/audioEngine.ts)与[后端渲染](../clipwright/services/render.py)提供相同映射。保持预览单时钟和解码上限。用[导出入口](../clipwright/api/render.py)生成文件后，由[导出复核](../clipwright/services/render_qa.py)解码切点邻域、首尾与高风险区，逐项检查画面、声音、字幕和动画。合成源用可读帧标与脉冲，真实片用画面匹配和人工抽验。比对结果交[质量阶段](../clipwright/agents/quality_agent.py)，带实际时间码、预期、实测、严重度和建议。区分主动留黑、静帧、静音、计划偏移与故障。失败保留上一可用输出。
- [ ] **M4-06 完成组合验证与回退演练**　按第 8 节逐档启用。每档复测受限来源、插件缺失、用户停止、预算耗尽、恢复、任务切换与版本冲突。交付质量状态独立于任务终态。无法核验的项目保留“未验证”。

## 7. 需求与测试对照

下列用例名是新增测试建议，最后一列给出已有测试或应新增的验证层。每一项均要检查外部可观察结果。

| PRD | 任务 | 用例与关键断言 | 回归起点 | 门槛 |
|---|---|---|---|---|
| MAT-01 | M1-02、M4-03 | `fresh_upload_tail` 空项目、扫描并发、重传只分析一次，替换后旧结果消失 | [工作区](../tests/test_workspace.py)与[内容索引](../tests/clipwright/test_content_index.py) | G2、G6 |
| MAT-02 | M1-03、M4-06 | `scope_matrix` 两个项目同词，交叉组合两个开关，记录外部调用次数并断言仅本地为零 | [内容查询](../tests/clipwright/test_content_query.py) | G1、G6 |
| MAT-03 | M2-01、M2-03 | `spoken_not_shown` 同名错物、只说未做、动作只在片尾 | [视觉缓存](../tests/clipwright/test_material_vision_cache.py)与真实片段 | G2 |
| MAT-04 | M1-04、M2-02 | `permuted_sources` 交换来源，副本折叠，同源不同动作保留 | [素材阶段](../tests/clipwright/test_material_agent.py) | G2、G6 |
| MAT-05 | M1-01、M1-06、M2-04 | `same_window_all_paths` 直读、预裁、单条、画中画与用户指定命中同一子窗 | [批裁](../tests/contracts/test_edit_trim_batch.py)与[引用优先](../tests/clipwright/test_edit_prefer_refs.py) | G1、G2 |
| MAT-06 | M2-05 | `missing_control_group` 缺对照组不误填，补料只重查依赖项 | [检索降级](../tests/contracts/test_material_search_degrade.py) | G1、G2 |
| EDT-01 | M3-01、M3-02 | `reserve_only_proof` 放弃开头局部最优，结论有证据，硬冲突可解释 | [剪辑规划](../tests/clipwright/test_edit_agent_llm.py)与跨章样例 | G2、G5 |
| EDT-02 | M3-02、M3-03 | `action_across_chapters` 动作顺序完整，回看与无意重复分开统计 | [镜头节奏](../tests/clipwright/test_edit_agent_shot_rhythm.py) | G3、G5 |
| EDT-03 | M3-04 | `one_voice_over_broll` 保留否定、数字及单位，解码后只有一份原声 | [口播](../tests/test_speech_edit.py)与[混音](../tests/clipwright/test_render_audio_mix.py) | G1、G3 |
| EDT-04 | M3-04、M4-05 | `signed_audio_boundary` 正负偏移均符合计划，余量不足不截词 | [声音标记](../tests/clipwright/test_render_audio_marker.py) | G3 |
| EDT-05 | M1-07、M3-05 | `merge_split_late_dub` 合拆后逐句可追踪，后补配音只改锁之间的区间 | [场景拆分](../tests/clipwright/test_edit_agent_split.py)与[配音同步](../tests/test_edit_narration_sync.py) | G1、G3、G4 |
| EDT-06 | M3-03 | `offset_beat_vfr` 非零首拍、变帧率、变速、短尾与保护句界 | [整数时间](../tests/clipwright/test_timebase.py)与导出解码 | G3、G5 |
| EDT-07 | M3-06 | `uncertain_sync` 有同步点、时钟漂移和无依据三组均完整参评 | 新增多机位与无口播对照 | G3、G5 |
| REV-01 | M4-03、M4-04 | `inspect_actual_take` 当前项、备选、无历史依据和异常响应可安全显示 | [素材面板测试](https://github.com/Zam233/Clipweight_Client/blob/53e1e1e755b46e2f9be4b386029c204155c726f5/src/features/workspace/WorkspaceMaterialsPanel.test.tsx) | G4、G5 |
| REV-02 | M1-07、M4-02、M4-03 | `replace_picture_only` 锁定与选区外内容不变，取消无写入，撤销可恢复 | [差异测试](https://github.com/Zam233/Clipweight_Client/blob/53e1e1e755b46e2f9be4b386029c204155c726f5/src/features/agent/timelineDiff.test.ts)与[版本接口](../tests/clipwright/test_versions_api.py) | G1、G4 |
| REV-03 | M4-01、M4-02、M4-04 | `stale_apply` 手改、删素材、改锁、切任务后拒绝旧方案，重放只提交一次 | [项目同步](../tests/clipwright/test_task_project_sync.py)与[任务事件](https://github.com/Zam233/Clipweight_Client/blob/53e1e1e755b46e2f9be4b386029c204155c726f5/src/stores/taskStore.events.test.ts) | G1、G6 |
| REV-04 | M4-05 | `decoded_export_matches` 比对预览与实际解码，注入错源、缺声、字幕偏移和异常冻帧 | [语义质检](../tests/clipwright/test_quality_semantic_qa.py)与真实导出 | G1、G3、G5 |
| REV-05 | M1-05、M2-05、M4-06 | `cancel_resume_budget` 停止无新付费，迟到写入被拒，续跑只重做失效项 | [素材恢复](../tests/contracts/test_material_resume.py)与[黑板并发](../tests/contracts/test_blackboard_cas.py) | G1、G6 |

### 开发时的回归入口

以下命令供实施时在各仓库根目录执行，覆盖现有回归。每个阶段另跑新增用例。M1 和 M4 必须使用真实解码器与实际阶段调度，测试替身仅用于注入超时、权限失败和不稳定响应。

```powershell
# 后端
python -m pytest -q tests/test_workspace.py tests/test_recognition_service.py tests/clipwright/test_content_index.py tests/clipwright/test_content_query.py
python -m pytest -q tests/test_stage_subagent.py tests/contracts/test_stage_input_images.py tests/contracts/test_blackboard_cas.py tests/contracts/test_material_checkpoint.py tests/contracts/test_material_resume.py
python -m pytest -q tests/clipwright/test_material_agent.py tests/contracts/test_material_search_degrade.py tests/contracts/test_edit_trim_batch.py tests/clipwright/test_edit_prefer_refs.py tests/test_edit_pip_alt_source.py
python -m pytest -q tests/clipwright/test_edit_agent_split.py tests/clipwright/test_edit_agent_shot_rhythm.py tests/test_speech_edit.py tests/test_edit_narration_sync.py tests/clipwright/test_timebase.py
python -m pytest -q tests/clipwright/test_render_audio_marker.py tests/clipwright/test_render_audio_mix.py tests/clipwright/test_quality_semantic_qa.py tests/clipwright/test_task_project_sync.py tests/clipwright/test_versions_api.py
```

```powershell
# 客户端
npm run typecheck
npm test -- src/features/workspace/WorkspaceMaterialsPanel.test.tsx src/features/agent/timelineDiff.test.ts src/features/agent/TimelineDiffView.test.tsx
npm test -- src/stores/taskStore.events.test.ts src/stores/timelineStore.test.ts src/features/preview/PreviewPanel.speed.test.ts src/features/preview/PreviewPanel.transition.test.ts
npm run build
```

## 8. 放量、证据与回退

1. **冻结评测。** 口播、评测、Vlog、多机位、无口播各准备正常、混淆、缺素材三个独立项目。共 15 个，包含 20 分钟以上素材、竖屏、不同帧率和先后配音。人工标注可接受区间、必须出现的信息、禁止错配、必留原话与刻意重复。调参项目不得进入验收。在线源可用性另测。
2. **逐档运行。** 提议 `material_retrieval_mode` 与 `edit_planning_mode` 各支持 `off / shadow / on`。先双关取对照，再影子记录新方案，然后分别只开检索、只开全片剪辑，最后双开。影子模式无项目写入，额外成本须在已有授权内。比较剪法时冻结候选，比较检索时固定剪法，完整体验比较新旧两条链路。
3. **逐项判定。** 依据下表与 PRD 统一口径。按项目保留输入版本、候选与排除原因、缺口、剪点映射、完整新旧成片、关键切点短片及原声、解码抽检、费用明细、修正记录、盲评票与失败时间码。缺证据标为待验收。
4. **执行回退。** G1 任一违规立即停止相关新能力写入，撤回未应用提案，保留已确认版本。按对照组定位检索或规划回归，独立关停对应开关。来源政策、锁、幂等、句义保护与预算限制始终有效。旧路径无法满足时暂停并说明，不覆盖用户项目。

| 门槛 | 执行口径与退出条件 |
|---|---|
| G1 | 逐项目检查外发、越权、误改锁、伪造实证、越界、重复偏移、覆盖手改。违规为 0。可执行的硬指定全部命中，无法执行的均报告 |
| G2 | 有解需求分别算前三候选和实际成片命中率。来源与语义一致且与任一标注区间的时间交并比 ≥ 0.5。两项各提升至少 10 个百分点，各自基线超过 90% 时不下降。无解实证误填为 0。静态图单列 |
| G3 | 硬切、闪光、脉冲的实测偏移扣除计划偏移后绝对误差 ≤ 1 个输出帧。必留句截断和未声明重复原声为 0。非意图重复秒数下降至少 25%。另报动作偏差 P95 |
| G4 | 配对统计达到同一交付清单所需的人工改刀，同一问题反复拖动只计一次。总次数下降至少 25%。G3、G4 基线为零时保持零 |
| G5 | 每项目至少 3 人独立看完整片，随机新旧顺序，多数票判胜，同票算平。新版胜至少 10/15，三个首版类型分别至少胜 2/3。P2 回退、缺素材和失败均保留，无法观看不计胜 |
| G6 | 固定素材、设备、模型和预算，分别报冷启动、热缓存与局部修改耗时、每分钟费用、调用、抽帧和缓存命中。不得超支、重复应用或对未变的有效分析重复计费。异常增长须定位后再放量 |

**完成定义**　M0 至 M4 各任务附可重放证据，所有 P0 与 P1 条件通过，P2 有明确能力边界和实测回退。没有完整盲评或缺少真实成片时只能记录工程进展，不能宣称剪辑效果已达标。按仓库约定每改一个文件立即单独提交，两个仓库分别记录验收所用提交。

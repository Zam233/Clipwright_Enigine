# Web 素材库全片统筹适配 & 视频时间轴网格工具 PRD

- **日期**：2026-12-29
- **分支**：`feat/zam_edit_material_refined`
- **状态**：待评审（文档先行，未进入代码实现）
- **前置基线**：
  - 后端 `J:\Clipwright`：`8c384caa`（已完成 [edit-material-agent-refined-prd-2026-12-28.md](./edit-material-agent-refined-prd-2026-12-28.md) 与 [edit-material-agent-refined-coding-plan-2026-12-28.md](./edit-material-agent-refined-coding-plan-2026-12-28.md) 全部 M0–M4 及运行时接线）
  - 前端 `J:\Clipweight-Client`：`2069238`
- **关联架构规范**：遵循 [AGENTS.md](../AGENTS.md) 核心不变量 #1（1 主 Agent + 7 阶段子 Agent 柔性派发）、#11/#12（语义能力名解析 + 工具自声明 `permission_tier`，`TIER_MAP` 保持为空）、#18（工作区相对路径与 artifact 引用）、#19（判断交模型、能力交插件）、#23（提示词集中收口于 `clipwright/prompts/`）。

---

## 1. 背景与问题陈述

在上一轮 `edit-material-agent-refined` 改造后，本地工作区素材已具备“离线全库预分析（内容索引 + 镜头边界 + 语音转写）→ 全局需求提取 → 镜头窗口解析 → 全片剪辑规划”的闭环。但在两类高频实战场景下，Agent 仍缺少“全局视角”：

### 1.1 问题一：Web 素材库无法离线通览全库，当前按场景孤立检索缺乏全片统筹

以 `pexels_material`、`pixabay_material`、`unsplash_material` 等外部开放图库为代表，Web 素材库有百万级在线资产、且受 API 限流（例如 Pexels 免费版 200 次/小时、Unsplash Demo 50 次/小时）约束，**不可能也无必要像本地工作区一样预先全库索引**。当前实现对外部图库的适配存在 5 个核心短板：

1. **检索孤岛，无法跨场景统筹**：常规模式下 [`material_agent.py`](../clipwright/agents/material_agent.py) 按场景各自调用 `MaterialRegistry.search`，场景 A 搜到的高质量视频无法被场景 B 复议或共享；邻近场景缺乏全局去重与调性统一，容易出现“同一素材重复出现”或“色调/画幅忽横忽竖”。
2. **源能力与筛选参数丢失**：[`registry.py`](../clipwright/material/registry.py) 只透传 `query / top_k / media_type`，未透传 `orientation / min_duration / max_duration / page`；例如 [`plugins/unsplash_material/main.py`](../plugins/unsplash_material/main.py) 写死 `orientation="landscape"`（竖屏成片全搜出横图），[`plugins/pexels_material/main.py`](../plugins/pexels_material/main.py) 写死 `size="medium"` 且所有命中恒返回 `score=0.8`，未提取 Pexels 原生返回的 `video_pictures[]` 多帧预览图与低码率预览流。
3. **先下载后看片成本高，且下载前看不到时间走势**：当前每场仅凭标题/单张封面图选出 Top-1 即拉取高清 MP4（单条可达 10–20 MB），既浪费带宽与时间，也无法在下载前发现“前 3 秒黑屏 / 后半段转场跑题 / 画面含水印文字”。
4. **实证边界不够显式**：开放图库适合氛围空镜（`ambient`）、说明配图（`illustration`）或通用演示（非实证 `demo`），但**绝不能冒充实证实拍（`proof`）**。目前缺少对 `source_origin="web_stock"` 的统一降级与禁用规则，存在“用网图冒充实测画面”的潜在风险。
5. **配额、限流与熔断缺少任务级治理**：单个长脚本（20+ 场景 × 3–5 关键词）极易直接打穿 Pexels 200 req/h 或 Unsplash 50 req/h 限额；目前只有局部单次 `sleep(2.0)`，缺少对 `Retry-After` / `X-Ratelimit-Remaining` 的读取、源级短时熔断与查询预算分配。

### 1.2 问题二：LLM 缺乏低成本、带精确时间锚点的“整片视觉总览”工具

无论来源是用户上传的 5–20 分钟本地长素材、下载后的 Web 长视频，还是粗剪导出的预览片，当前工具层只有：
- 单帧抽图（`video_thumbnail`）、
- 无时间戳标注的 3 帧采样（[`frame_extractor.py`](../clipwright/tool/frame_extractor.py)）、
- 面向动画背景亮度的 3 帧上下文采样（[`frame_context_tool.py`](../clipwright/tool/frame_context_tool.py)）。

这导致 LLM（MasterAgent / MaterialAgent / EditAgent / QualityAgent）在需要**整体把握一条视频的内容结构、事件演进、机位切换、节奏起伏与可用区间**时面临两难：
- 抽 3 帧太稀疏，看不出中间发生了什么，也看不到准确起止秒数；
- 抽 30–60 张独立单图分别送 VLM，Token 与请求延迟暴涨，且缺乏连续网格上下文对比。

行业已验证的高效做法是：**按时间轴间隔把视频切成带清晰时间点与格号标注的接触表网格（Timeline Contact-Sheet Grid）**，配合结构化单元格时间清单（Manifest），让 LLM 在 **1–2 张网格图**内先看清全片大局，再对感兴趣的时间区间做**二次放大（Zoom-In）精查**。

---

## 2. 产品目标与非目标

### 2.1 核心目标

1. **Web 素材库“全片检索规划 + 任务级共享候选池”**：把开放图库从“逐场盲搜”升级为“全片统筹检索 → 共享候选池跨场景复用与去重 → 预览图/故事板先行初筛 → 按需下载与实文件校验 → 版权/署名链完整落盘”。
2. **明确本地实证与外部图库的证据边界**：`proof` 需求严格禁止开放图库兜底；`project_only` / `local_only` 模式下外部图库与云端视觉零外发。
3. **新增原子能力 `video_timeline_grid`**：提供一个纯本地、确定性、可缓存的通用工具，把任意视频（或指定时间区间 `[start_sec, end_sec)`）按固定间隔或自适应间隔切成多宫格接触表图片，并在每格直接压印高对比度时间戳与格号，同时输出精确到整数 `tick`（`120000 tick/s`）的单元格清单。
4. **打通“网格总览 → 局部放大精查”两阶段视觉理解**：让 MasterAgent、MaterialAgent、EditAgent、QualityAgent 都能通过语义能力 `video_timeline_grid`（可选联动 VLM 网格解读）低成本把握整条视频，同时支持将 Web 候选视频的 `video_pictures[]` 故事板帧直接拼成预览网格，**免下载看清整段候选素材走势**。

### 2.2 明确非目标（Out of Scope）

- **不做外部图库全量镜像/爬虫**：不离线抓取或持久化 Pexels/Pixabay/Unsplash 全库索引，仅做任务级/策略作用域缓存。
- **不新增商业付费图库结算/采购流程**：仅适配现有免费/API-Key 开放图库插件契约与通用 `MaterialSource` 扩展接口。
- **不做端到端视频多模态直传大文件**：不把整条原生 MP4 直接上传给外部视频大模型 API，始终通过本地生成的有界网格图与按需精查帧控制成本与隐私。
- **不破坏单轨/多轨时间线现有 Schema 与旧调用兼容**：新字段全部可选且保持向后兼容。

---

## 3. 典型用户故事与端到端流程

### 故事 A：纯外部图库（Pexels + Pixabay）驱动的 B-roll 全片配片

1. 用户提供一份 12 场科技/生活解说脚本（竖屏 9:16），未上传本地视频，允许使用 Pexels/Pixabay。
2. `MaterialAgent` 先做**全片检索规划**：合并语义相近的场景主题（把 12 场聚合成 6–8 个主题簇），按片幅 `portrait`（9:16）、场景最短时长与统一视觉调性（例如冷色调科技感）制定查询预算（总请求数控制在预算上限内）。
3. 并发查询已启用的 Web 素材源，所有命中汇聚到**任务级共享 Web 候选池**（含分辨率、方向、时长、版权作者、`video_pictures[]` 多帧预览图与低清预览 URL）。
4. 对高分候选免下载拼出**故事板预览网格**（`video_timeline_grid` 的预览帧模式），由视觉模型一次性看清候选画面的前中后变化，筛掉跑题、水印、前黑后晃的素材，并在全片维度给 12 个场景分配不重复、色调画幅一致的候选（同时记录每个场景的备选池）。
5. 仅下载最终入围素材落盘至 `materials/web/videos/`，下载后自动用 `ffprobe` 核验真实分辨率/时长，必要时对较长素材生成局部时间轴网格定位最佳入出点 `[in_ticks, out_ticks)`，并完整写入作者/来源页/许可协议元数据。
6. 若某场脚本明确标注为 `role="proof"`（如“展示本机实测跑分”），系统**绝不用 Pexels 素材充数**，而是保留诚实缺口并提示用户补充实拍或改用动画图解。

### 故事 B：长视频素材 / 粗剪成片的“两阶段时间轴网格”全局把握

1. 用户导入一段 12 分钟的户外实拍长视频（或刚下载的一段 45 秒 Web 复合镜头素材），要求剪出 90 秒精华故事片。
2. `MaterialAgent` 或 `EditAgent`（或 `MasterAgent` 审片时）先调用能力 `video_timeline_grid`：
   - 对 12 分钟视频，采用自适应间隔（例如自动计算 `interval_sec=15.0` 或固定 15s，4×4 每页 16 格，共 3 页，每页覆写清晰时间窗如 `00:00.0 – 03:45.0`）。
   - 每张网格图分辨率受控（如单页 `1600×900`），每格角落压印黑底白字高对比度标签 `#05 01:00.0`，不遮挡主体中心。
3. LLM/VLM 读取 3 页总览网格 + 对应 JSON 单元格清单，立即把握全片叙事弧线：
   - `00:00–02:15` 室内开箱讲解；
   - `02:30–06:00` 户外实测路段（其中 `#16–#21` 出现目标测试动作）；
   - `09:30–11:45` 结尾总结与夕阳空镜。
4. 针对目标区间 `[150.0, 225.0)`（75 秒），Agent 二次调用 `video_timeline_grid(start_sec=150, end_sec=225, interval_sec=3.0, cols=5, rows=5)` 拿到精细 1 页 25 格网格，精准锁定可用窗口 `168.0s–183.5s` 与精确切点，再交由 `EditAgent` 编排时间线。

---

## 4. 详细功能需求

需求编号规则：`WEB-XX` 表示 Web 素材库全片适配需求；`GRID-XX` 表示视频时间轴网格工具需求。优先级：`P0`（必须达成，合入阻断）、`P1`（核心增强，同迭代完成）、`P2`（可选/后续演进）。

### 4.1 模块一：Web 素材库全片统筹适配（`WEB-01` – `WEB-06`）

#### `WEB-01` [P0] 统一 Web 素材源能力声明与标准化元数据契约
- **需求描述**：
  - `MaterialSource` 基类扩展可选能力声明 `source_capabilities`（默认值保证第三方插件零改动向后兼容）：
    - `is_local: bool`（本地/工作区源为 `True`，开放图库为 `False`）
    - `source_origin: Literal["workspace", "local_library", "web_stock", "web_page", "generated"]`
    - `supports_video: bool` / `supports_photo: bool`
    - `supports_orientation: bool` / `supports_duration_filter: bool` / `supports_pagination: bool`
    - `supports_preview_storyboard: bool`（是否提供多帧预览图如 Pexels `video_pictures`）
    - `rate_limit_per_hour: int | None`（参考限额提示）
  - `MaterialRegistry.search_detailed()` 支持透传标准可选过滤参数：`orientation`（`landscape` / `portrait` / `square` / `""`）、`min_duration_sec`、`max_duration_sec`、`page`（1-indexed）。不支持某参数的源可安全忽略。
  - `MaterialAsset`（通过向后兼容可选字段或标准化 `metadata` 约定）补齐：
    - `preview_frames: list[str]`（多帧预览图 URL 列表，如 Pexels `video_pictures[].picture`）
    - `preview_video_url: str | None`（低码率 SD/tiny 预览视频 URL，供需要时低带宽探测）
    - `width: int | None` / `height: int | None` / `aspect_ratio: float | None` / `orientation: str`
    - `source_origin: str`（明确标记 `web_stock`）
    - 完整版权链：`author`、`source_url`、`license`、`license_url`、`attribution_required: bool`（Unsplash 等须标注署名需求）。
  - 内置三大插件同步升级：
    - [`plugins/pexels_material/main.py`](../plugins/pexels_material/main.py)：支持 `orientation`、`page`、`size` 择优策略（按成片画幅匹配最接近目标分辨率的文件而非盲取最大码率）、提取 `video_pictures[]` 与 SD `preview_video_url`、取消全员写死 `0.8` 改用排序位次+分辨率/方向贴合度的基础初分、读取 `X-Ratelimit-Remaining` / `Retry-After` 响应头。
    - [`plugins/pixabay_material/main.py`](../plugins/pixabay_material/main.py)：支持 `orientation`（图片 `horizontal/vertical`）与 `page`、提取 `tiny/small` 作为 `preview_video_url`、补充真实排序基础分与 429 响应处理。
    - [`plugins/unsplash_material/main.py`](../plugins/unsplash_material/main.py)：移除写死的 `orientation="landscape"`，按调用参数动态传递 `landscape / portrait / squarish`；支持 `page`；标明 `attribution_required=True`。
- **验收标准**：
  - 竖屏 9:16 任务检索 Unsplash/Pexels 时，请求参数包含 `portrait`，返回资产带标准化 `orientation`、`width/height`、`source_origin="web_stock"` 及版权链字段。
  - Pexels 视频资产包含 `preview_frames`（当 API 返回 `video_pictures` 时非空）与 `preview_video_url`。
  - 旧插件未覆写新字段时 `MaterialRegistry` 正常工作，无破坏性报错。

#### `WEB-02` [P0] 全片检索规划与任务级共享 Web 候选池（Cross-Scene Pool）
- **需求描述**：
  - `MaterialAgent` 在允许访问外部源（`policy.allow_external_sources == True`）且存在非本地/非实证需求场景时，不再各自孤立盲搜，而是执行**全片检索规划（Web Search Plan）**：
    1. 读取全片 `MaterialNeed[]` 与脚本摘要，将视觉主题高度相似的多个场景合并为**查询簇（Query Clusters）**，合并重复英文检索词，按总请求预算分配每簇与每源的查询配额与翻页上限。
    2. 结合成片目标画幅（`orientation_from_brief`）与场景最短时长下发批量并发检索。
  - 所有检索命中写入**任务级共享 Web 候选池**（`WebCandidatePool`，落盘至任务工作区 `artifacts/web_candidate_pool.json` 并挂黑板摘要）：
    - 按 `(source_id, asset_id)` + 规范化 URL 去重，记录 `matched_queries[]`、`discovered_by_clusters[]`、元数据与预览地址。
    - 支持**跨场景复议与重排**：即便某条素材是由场景 2 的查询词召回的，只要语义/标签/视觉匹配分高于场景 7 自身召回，即可进入场景 7 的候选与备选池。
    - 支持**全片去重分配（Global Allocation）**：默认一条 Web 素材在全片仅分配给最匹配的主场景（除非用户显式要求重复或候选极度匮乏并记录 `reused_across_scenes=true` 诊断）。
    - 支持**补检翻页（Refinement Pass）**：若首次建池后仍有场景缺高分候选，允许在剩余查询预算内对缺口场景发起最多 1 轮改写词或 `page=2` 补检。
- **验收标准**：
  - 12 场景脚本含 4 组重复主题时，实际发往外部源的请求数显著低于 `场景数 × 每场词数`（共享去重生效），且候选池快照可追溯每个素材的召回查询与最终归属场景。
  - 跨场景复议测试中，场景 B 可成功命中仅由场景 A 查询召回的高相关候选，且同一素材不会被无意重复分配到两个相邻场景。

#### `WEB-03` [P1] 全片视觉一致性约束（画幅、色调、风格与节奏）
- **需求描述**：
  - 共享池向全片分配 Web 候选时，除单场语义匹配外，引入全片一致性软评分项：
    - **画幅一致性**：与成片目标方向（横/竖/方）一致加权；反向画幅降权并在元数据标注 `orientation_mismatch=true`（供 `EditAgent` 决定裁切或替换）。
    - **时长适配性**：视频素材时长需覆盖场景目标时长（或可自然切段），极短循环风险素材降权。
    - **色调/氛围连贯性**：利用源返回的 `avg_color` / `color`（Pexels/Unsplash 原生提供）及预览帧主色/亮度统计，结合 Persona / 创作简报视觉调性，惩罚与全片基调严重冲突的突兀片段。
    - **媒体类型策略**：视频场景优先动态视频，静态图片仅作为无合适视频时的有序降级并显式标注（由 `EditAgent` 自动施加 Ken Burns 缓动）。
- **验收标准**：
  - 在目标为 9:16 竖屏、暗调科技风的离线回放测试中，跨场景全局分配的竖屏一致率与调性评分高于逐场独立贪心基线。

#### `WEB-04` [P0] 严格的实证边界与来源透明度（Epistemic Boundary）
- **需求描述**：
  - 明确区分 `source_origin="workspace"`（项目本地实拍/资产）与 `source_origin="web_stock"`（外部图库）。
  - **硬性规则**：
    - `MaterialNeed.role == "proof"`（必须实证实拍）**严禁**使用 `web_stock` 素材作为 `verified` 交付；若本地项目资产无匹配，必须诚实输出 `MaterialGap(reason="no_match" | "unverified")` 并给出明确提示（如“该处需真实实测画面，已跳过外部图库兜底，请补充本地素材或改用图表动画”）。
    - `role` 为 `ambient`、`illustration` 或非实证 `demo` 时，若 `policy.allow_external_sources` 为真，允许从共享 Web 候选池匹配，且产出的 `SourceWindow` / `suggested_asset` 必须保留 `source_origin="web_stock"` 与完整版权署名字段。
    - `policy.project_only == True` 或 `policy.local_only == True` 时，**完全跳过** Web 检索计划、共享池远端查询、预览图下载与素材下载，实现零外部网络出站。
- **验收标准**：
  - 自动化测试证实：`role="proof"` 场景即使 Pexels 返回 1.0 高分候选，也不会被选为实证素材，而是进入 `gaps[]`。
  - `local_only=True` 与 `project_only=True` 下，mock HTTP 客户端断言收到 0 次请求。

#### `WEB-05` [P0] 预览先行低成本视觉初筛 + 下载后实文件校验
- **需求描述**：
  - **下载前预览初筛（Preview-First）**：
    - 对共享池中进入 Top-K 的 Web 候选，在下载高清 MP4 之前，优先使用其 `preview_frames`（如 Pexels `video_pictures[]`）或 `thumbnail_url` 拼合低成本预览网格（复用 `GRID-05` 预览帧网格模式）。
    - 当 `policy.allow_cloud_processing == True` 且视觉服务可用时，对预览网格执行批量视觉评审，快速剔除跑题、明显水印文字、极端过曝/黑场、与 `exclusions` 冲突的候选。
  - **按需下载与实文件核验（Post-Download Verify）**：
    - 仅对最终分配入围（及必要 Top-1 备选）的 Web 素材调用 [`web_assets.py`](../clipwright/services/web_assets.py) 下载落盘至 `materials/web/videos|images/`，复用既有 SSRF 校验、域名白/黑名单、20MB/可配置上限与 SHA256 去重缓存。
    - 下载完成后自动执行本地 `ffprobe` 核验（真实编码、宽高、FPS、时长、是否损坏）与首/尾黑帧检查；若文件损坏或时长不足目标要求，自动回退到共享池中的下一个备选素材。
    - 下载后的 Web 长视频（如 `duration_sec >= 15s` 或多场景复用）支持本地生成 `video_timeline_grid`，为 `EditAgent` 挑选最佳子区间 `[in_ticks, out_ticks)`，而非生硬从 `0.0s` 截断。
  - **版权与署名清单**：所有最终落盘入片的 Web 素材汇总进任务级版权归属记录（`license_manifest`），保留 `author / source_url / license / license_url / attribution_required`，不得伪造未知域名的许可名。
- **验收标准**：
  - 下载前筛选可淘汰明显不符合 `exclusions` 的候选，不触发高清视频下载。
  - 模拟下载文件损坏（0 字节或非法 MP4）时，自动无缝回退至次优备选并记录诊断日志，不导致整场空缺或崩溃。

#### `WEB-06` [P1] 限流、熔断、预算与策略作用域缓存治理
- **需求描述**：
  - **查询预算治理**：每个任务维护 `WebSearchBudget`（默认可配置，如总 API 请求上限 `max_requests_per_task=40`、单源单任务上限 `max_requests_per_source=20`、单场最大补检轮次 `1`），预算耗尽时立即停止外部查询，改用当前共享池已有候选完成分配并记录 `budget_exhausted` 诊断（软着陆，不报错崩溃）。
  - **限流与短时熔断**：按 `source_id` 维护轻量级健康状态（支持解析 `429` + `Retry-After` / `X-Ratelimit-Remaining`）：
    - 遇到 `429` 按 `Retry-After`（上限截断如 5s）退避重试最多 1 次；若连续触发限流或 5xx 达到阈值（如 2 次），对该源开启短时熔断（如 120s 冷却），同一任务剩余查询自动绕开该源改由其他健康源承接。
  - **策略作用域缓存**：查询缓存键必须包含 `(policy.digest(), source_ids, query, media_type, orientation, duration_bucket, page)`，防止不同项目/策略或不同横竖屏任务互相串缓存。
- **验收标准**：
  - 模拟 Pexels 连续返回 `429` 时，触发源级熔断后不再继续冲击 Pexels，任务平滑切换至 Pixabay（或池内已有候选）完成交付，并在审计报告中如实记录降级原因。

---

### 4.2 模块二：视频时间轴网格工具（`GRID-01` – `GRID-06`）

#### `GRID-01` [P0] 时间轴切片与自适应/固定间隔网格生成
- **需求描述**：
  - 新增内置原子工具 `VideoTimelineGridTool`，注册语义能力名 `video_timeline_grid`（支持插件按 `capability` + `capability_priority` 接管）。
  - **输入参数**：
    - `video_path`（必填，工作区相对路径或允许的本地绝对路径；亦可传入 `asset_id` 由工作区解析；支持 `frames_mode` 传入有序帧列表用于 Web 故事板拼图）
    - `start_sec`（默认 `0.0`）与 `end_sec`（默认视频总时长；左闭右开语义 `[start_sec, end_sec)`）
    - `interval_sec`（可选，固定时间轴采样间隔，如 `5.0` 秒；不传时启用**自适应间隔**）
    - `target_frames`（自适应模式目标帧数，默认 `16`，上限 `64`）
    - `cols`（默认 `4`，范围 `2..6`）与 `rows`（默认 `4`，范围 `1..6`）
    - `max_pages`（默认 `4`，范围 `1..8`；防止超长视频一次产出几十张图撑爆上下文）
    - `page`（可选，指定仅渲染某一页或从某页起分页获取，默认输出 `1..min(total_pages, max_pages)`）
    - `cell_width`（默认 `320`，范围 `160..640`；自动按源视频比例等比缩放并保持完整画面，不拉伸变形，可选黑边 letterbox 统一格高）
    - `image_format`（`jpeg` 默认质量 85，或 `png`）
    - `show_timestamps`（默认 `True`）、`show_cell_index`（默认 `True`）、`show_header`（默认 `True`，页眉标明文件名、总时长、本页覆盖区间与页码）
    - `dry_run`（默认 `False`：仅探测视频元信息并计算分页/采样时间点计划，不抽帧不落盘）
  - **自适应间隔算法（当 `interval_sec` 未指定）**：
    - 给定区间长度 `span = end_sec - start_sec` 与目标容量 `cap = min(target_frames, cols * rows * max_pages)`：
    - 计算均匀采样步长并吸附到易读时间刻度（例如 `0.5s / 1s / 2s / 3s / 5s / 10s / 15s / 30s / 60s`），确保首帧贴近 `start_sec`（避开极端 EOF 解码失败，尾帧钳位至 `<= duration_sec - 0.05`）。
  - **多页自动分页**：当总采样帧数超过单页 `cols * rows` 时自动分页，并在输出中返回 `total_pages`、`returned_pages`、`truncated` 与 `next_page`，支持 Agent 按需翻页查看更长视频。
- **验收标准**：
  - 对 10s、90s、600s 视频分别调用固定间隔与自适应模式，均稳定输出可读网格图，无变形拉伸、无越界崩溃。
  - `dry_run=True` 仅调用 `ffprobe` 并在 `< 1s` 内返回精确采样计划（页数、每格时间戳与总格数），不写图片文件。

#### `GRID-02` [P0] 高可读时间戳与格号压印 + 精确结构化单元格清单（Manifest）
- **需求描述**：
  - **视觉压印规范（面向 VLM / 人类直读）**：
    - 每格左上角压印格号胶囊 `#01`、`#02`…（1-indexed 全局序号，跨页连续），右上角或左下角压印时间码胶囊 `MM:SS.d`（超 1 小时自动切换 `HH:MM:SS`）。
    - 标签必须采用**高对比度半透明深底 + 亮白字（或带描边）**，确保在纯白雪景或纯黑夜景上都清晰可读；标签高度不超过单格高度的 18%，不遮挡画面中央核心主体。
    - 网格页顶部绘制统一页眉条（Header Bar），包含：资产标题/文件名、分辨率与总时长、采样间隔 `interval`、本页时间覆盖范围 `[t_start – t_end]`、页码 `Page 1/3`。
    - 格与格之间保留清晰深灰分割线（2px），避免相邻镜头融在一起导致 VLM 误判。
  - **结构化 Manifest（JSON 输出 + 旁车文件）**：
    - 每次生成同步输出标准化 `TimelineGridManifest`（`schema_version=1`），并在返回体中直接给出有界 JSON：
      - 视频元信息：`source_path`、`asset_id`、`content_digest`、`duration_sec`、`duration_ticks`、`width`、`height`、`fps`
      - 采样配置：`start_sec`、`end_sec`、`interval_sec`、`cols`、`rows`、`total_cells`、`total_pages`、`truncated`、`next_page`
      - 每页信息 `pages[]`：`page_index`、`image_path`、`image_width`、`image_height`、`start_sec`、`end_sec`、`cell_start`、`cell_end`
      - 每格信息 `cells[]`：`cell_index`（1-indexed）、`page_index`、`row`、`col`、`timestamp_sec`、`timestamp_ticks`（`120000 tick/s` 整数）、`timecode`（`MM:SS.d`）、`bbox_norm`（`[x, y, w, h]` 在该页图中的归一化坐标）、`luma_mean`（可选亮度均值，便于快速识别黑场/过曝格）、`is_black_frame`（bool 标记）。
- **验收标准**：
  - 人工与自动化视觉检查确认：在纯白与纯黑合成测试视频上，格号与时间戳均清晰可辨（对比度达标），且 Manifest 中每个 `cell.timestamp_ticks` 与实际抽帧时间点一致（误差 `<= max(0.2s, 1/fps)`）。
  - Manifest 字段严格通过 Pydantic v2 校验，所有时间单位同步提供秒与 `120000 tick/s` 整数 `ticks`。

#### `GRID-03` [P0] 两阶段“粗览全片 → 局部放大精查”工作流集成
- **需求描述**：
  - 建立面向 LLM 的标准两阶段视觉把握范式：
    1. **阶段一（全片粗览 Macro Overview）**：对整条视频（或 Web 候选故事板）调用 `video_timeline_grid` 生成 1–3 页粗粒度网格（如每页 4×4 = 16 格），配对结构化 Manifest 送给 LLM/VLM 阅读，输出结构化的**全片宏观视觉地图**（`GridOverviewSummary`：分段章节 `segments[]`、关键事件与对应格号/时间区间、主要人物/主体变化、视觉氛围与色彩、推荐放大的关键区间 `recommended_zoom_ranges[]`）。
    2. **阶段二（局部放大 Zoom-In）**：对需要精确切点或实证复验的区间 `[t0, t1)`，再次调用 `video_timeline_grid(start_sec=t0, end_sec=t1, interval_sec=1.0~2.0)` 获取高密度细粒度网格（或进一步调用 `frame_context_sample` / 单帧复验），精确落位 `SourceWindow` 的 `[in_ticks, out_ticks)`。
  - **VLM 网格读取能力**：
    - 在 [`services/vision.py`](../clipwright/services/vision.py) 新增面向时间轴网格的专用分析方法 `analyze_timeline_grid(grid_manifest, question/focus, policy)`，提示词集中存放在 [`clipwright/prompts/`](../clipwright/prompts/)（符合不变量 #23）。
    - 强制约束 LLM 输出的每一个时间区间结论**必须绑定具体格号（如 `#06–#09`）**，后端按 Manifest 反查并校验该时间区间真实存在于视频时长范围内，杜绝时间戳幻觉。
    - 严格受 `MaterialScopePolicy.allow_cloud_processing` 控制：`local_only=True` 时，本地仍可正常生成网格图与确定性像素指标（亮度/黑场/切镜提示），但禁止向云端 VLM 发送任何网格图像。
- **验收标准**：
  - 对一条包含 3 个明显视觉分段（例如红/绿/蓝或不同场景画面）的合成测试视频，粗览 + 放大链路可准确定位目标事件的时间窗，校验误差在单格间隔以内。
  - `local_only=True` 时，`video_timeline_grid` 正常成功产出本地网格图，但调用云端 VLM 解读时被显式阻断并返回清晰的策略提示（不外发图片）。

#### `GRID-04` [P0] 纯本地确定性生成、VFR 安全与内容寻址缓存
- **需求描述**：
  - **纯本地确定性**：底层使用本地 `ffmpeg` + `Pillow` 生成，无外部网络依赖，同一视频与同一参数两次运行产生完全一致的时间点列表与单元格布局。
  - **VFR 与性能保障**：
    - 优先采用快速精确跳转策略（对少量固定间隔用单条 FFmpeg `fps` / `select` + `scale` 滤镜或受控并发 `-ss` 快速寻址，针对长视频按页批量抽帧），避免长视频全片逐帧顺序软解导致超时。
    - 兼容可变帧率（VFR）、带旋转元数据（竖屏手机视频 `rotate=90/270` 自动正确转正，不能倒着拼图）、无音频轨视频。
  - **内容寻址磁盘缓存**：
    - 网格图与 `manifest.json` 缓存在任务/项目工作区的隔离缓存目录（`cache/timeline_grids/<cache_key>/`），`cache_key` 由 `(file_sha256_or_mtime_size, start_ticks, end_ticks, interval_sec, cols, rows, cell_width, image_format, style_version)` 确定性计算。
    - 命中缓存直接返回，耗时 `< 50ms`；源文件修改后自动失效重建；支持缓存体积软上限与 LRU 清理，防止工作区膨胀。
- **验收标准**：
  - 含旋转元数据（90°）的测试视频生成的网格图方向正确（竖屏正立）。
  - 同参数二次调用命中缓存（`cached=true`），不重复启动 FFmpeg；修改源视频后缓存自动失效并重新生成。

#### `GRID-05` [P1] 通用工具契约注册、多 Agent 接入与 Web 故事板联动
- **需求描述**：
  - **严格遵循工具自声明契约（不变量 #11/#12）**：
    - `VideoTimelineGridTool` 自声明：`name="video_timeline_grid"`、`capability="video_timeline_grid"`、`capability_priority=10`、`permission_tier="read"`（只写受控只读缓存目录，不修改项目源素材与时间线，因此收口期与常规期均可安全使用）、`agent_callable=True`、`dry_run_capable=True`。
    - 在 [`clipwright/tool/capabilities.py`](../clipwright/tool/capabilities.py) 的 `CAPABILITY_ALIASES` 注册 `"video_timeline_grid": ("video_timeline_grid",)`，并在 [`clipwright/tool/__init__.py`](../clipwright/tool/__init__.py) `register_builtin_tools()` 注册。`capability_matrix.TIER_MAP` 保持绝对为空。
    - 路径解析严格支持工作区相对路径 + `workspace_root` / `project_id`（不变量 #18），复用 `workspace_guard` 防止路径穿越。
  - **多 Agent 协作入口**：
    - **MasterAgent**：可在审片、诊断长素材结构或复查粗剪成片时直接调用 `video_timeline_grid` 与（允许时）VLM 网格阅读。
    - **MaterialAgent**：(1) 支持 `frames_mode` 把 Web 候选（如 Pexels `video_pictures[]` 或多条候选封面）直接合成带编号预览网格用于免下载初筛；(2) 对较长本地/已下载素材先看网格再定切段窗口。
    - **EditAgent**：在需要把握长素材内部起承转合、动作高潮或复核粗剪成片节奏时，可按需调用 `video_timeline_grid` 辅助选段与复验。
    - **QualityAgent**：可将最终/粗剪成片切成总览网格进行宏观视觉连贯性、黑屏/穿帮/字幕遮挡宏观巡检。
- **验收标准**：
  - `ToolRegistry` 与 `surface.build_surface()` 中可正常发现 `video_timeline_grid`，`permission_tier=="read"`，`TIER_MAP` 仍为空。
  - `frames_mode` 输入 4–16 张候选预览图（本地或策略允许下载的预览图），可输出带候选编号（如 `C01 #01`）的对比网格与结构化映射清单。

#### `GRID-06` [P2] 可观测性与前端最小检视透出
- **需求描述**：
  - 每次生成网格或完成 Web 候选池建池后，向任务事件流写出轻量级结构化摘要（`grid_generated`：`asset_id / page_count / interval_sec / cached / manifest_path`；`web_pool_built`：`sources / total_candidates / queries_used / budget_remaining / circuit_open_sources`）。
  - 如前端需展示网格预览或 Web 来源版权归属，所有动态展示字段严格过 `src/lib/render.ts` 的 `asText` / `textList`（不变量 #13），图片仅经现有工作区安全文件路由访问。
- **验收标准**：
  - 事件流与任务报告可完整回溯每次网格生成参数与 Web 候选池命中/限流统计，前端无未收口对象渲染风险。

---

## 5. 关键产品与技术决策

| 编号 | 决策主题 | 选定方案 | 理由与取舍 |
|------|----------|----------|------------|
| D1 | Web 候选池作用域 | **任务级共享池 + 策略作用域查询缓存** | 既能实现单任务内全片跨场景复议与去重，又不越界共享不同项目/隐私策略的数据。 |
| D2 | `video_timeline_grid` 权限档位 | **`permission_tier="read"`** | 与 `frame_context_sample` 一致，仅在工作区只读缓存目录产出派生预览图，不修改任何业务资产或时间线，收口复盘期也可用。 |
| D3 | 网格生成与 VLM 解读解耦 | **原子工具只做本地确定性切图 + Manifest；VLM 解读放在独立方法/可选能力** | 保证 `local_only` 下工具本身 100% 可用，且支持任意 VLM 或纯像素分析复用同一份网格产物。 |
| D4 | 默认网格版式与长视频保护 | **默认 `4×4`（16 格/页）、`cell_width=320`、`max_pages=4`** | 16 格单页约 `1280×720`–`1600×900`，兼顾主流 VLM 视觉分辨率清晰度与单次 Token 成本；`max_pages` 兜底防止 2 小时视频一次撑爆上下文。 |
| D5 | 外部图库与 `proof` 关系 | **`web_stock` 永远不能成为 `verified proof`** | 严守真实性底线：外部免费图库仅服务氛围、说明与非实证演示，避免用网图伪造产品实测结果。 |
| D6 | 提示词存放位置 | **全部集中进 `clipwright/prompts/`** | 严格遵守不变量 #23（新增网格总览/放大解读、全片 Web 检索规划提示词常量均落入 `prompts/material.py` 等域模块并经 `prompts/__init__.py` 导出）。 |

---

## 6. 指标与发布门槛（Release Gates）

> 注：下列数值阈值为 M0 基线采集前的目标值，M0 基准测试完成后可根据实测硬件与模型表现做校准锁定。

| Gate | 名称 | 验证内容与目标门槛 |
|------|------|-------------------|
| **G1** | **Web 检索效率与全片共享率** | 在 10–15 场景标准测试脚本上，启用全片检索规划 + 共享池后，外部 API 请求数较逐场独立检索下降 **≥ 35%**；同任务相邻场景 Web 素材无意重复率 **= 0%**。 |
| **G2** | **隐私与实证边界零违约** | `local_only=True` 或 `project_only=True` 时外部网络请求 **= 0**；`role="proof"` 场景被 `web_stock` 充数率 **= 0%**；所有入片 Web 资产版权链字段完整率 **= 100%**。 |
| **G3** | **时间轴网格准确性与性能** | 对 60s / 600s 标准 MP4（含 90° 旋转竖屏与 VFR 样本），网格生成成功率 **= 100%**；Manifest 时间戳与真实抽帧误差 **≤ max(0.2s, 1/fps)**；60s 视频冷生成 **≤ 4s**、600s 视频（4 页 64 格）冷生成 **≤ 12s**、缓存命中 **≤ 0.1s**。 |
| **G4** | **两阶段网格定位精度** | 在 3 组合成多段事件基准视频（已知真值时间区间）上，经“粗览网格 → 局部放大网格”定位目标事件区间的 IoU **≥ 0.80**，且 100% 输出结论绑定有效格号（零越界/幻觉时间戳）。 |
| **G5** | **限流降级与回归零破坏** | 模拟单源持续 `429` / 超时 / 下载损坏 MP4 时，系统 100% 触发熔断或次优回退并顺利完结；现有后端 `pytest` 与前端 `typecheck / vitest / build` 全量零回归，`TIER_MAP` 保持为空。 |

---

## 7. 风险与缓解

1. **VLM 在高密度网格（如 6×6）上读错小字时间戳**
   - 缓解：默认锁在 `4×4`（16 格）与 `cell_width=320`，强制高对比度深底白字胶囊与 2px 分割线；同时在 prompt 中附带精简版 Manifest 格号→时间码对照表，让 LLM 优先引用 `#NN` 格号，由后端确定性映射回精确 `timestamp_ticks`。
2. **不同 Web 图库 API 响应结构演进或免费额度突降**
   - 缓解：所有源特定字段解析隔离在对应插件（`plugins/*_material/`）内部，缺失 `video_pictures` 时平滑回退到单张 `thumbnail_url`；预算与熔断策略由引擎层统一兜底，单源故障不影响其他源。
3. **预览图 URL 下载绕过隐私或触发 SSRF**
   - 缓解：预览帧拼图下载同样强制过 `MaterialScopePolicy.allow_external_sources` 与 `web_assets` 的 SSRF/域名治理函数，并限制并发与单图字节数。
4. **长视频多次生成网格占用磁盘**
   - 缓解：内容寻址缓存目录实行可配置总大小上限（默认如 `256 MB`）与按 `atime/mtime` LRU 淘汰，默认使用 JPEG q=85（单页仅 ~150–300 KB）。

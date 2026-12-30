# Web 素材库全片统筹适配 & 视频时间轴网格工具 Coding Plan

- **日期**：2026-12-29
- **分支**：`feat/zam_edit_material_refined`
- **对应 PRD**：[web-material-and-timeline-grid-prd-2026-12-29.md](./web-material-and-timeline-grid-prd-2026-12-29.md)
- **前置基线**：
  - 后端 `J:\Clipwright`：`8c384caa`（PRD 提交：`f7b02a2b`）
  - 前端 `J:\Clipweight-Client`：`2069238`
- **提交规范**：严格遵守单文件原子提交契约（每改动 1 个文件立即 `git add -- <file> && git commit --only -m "<type>(<scope>): <说明>" -- <file>`，禁止多文件合并提交，不自动 `git push`）。

---

## 1. 总体架构与模块协同图

```mermaid
flowchart TD
    MA["MaterialAgent / EditAgent / MasterAgent / QualityAgent"]
    MA -->|"语义能力调用 video_timeline_grid"| GRID_TOOL["VideoTimelineGridTool (read)"]
    GRID_TOOL --> GRID_SVC["services/timeline_grid.py (FFmpeg + Pillow + LRU缓存)"]
    GRID_SVC --> MANIFEST["TimelineGridManifest + 多页接触表 JPEG/PNG"]
    MANIFEST -->|"allow_cloud_processing=True"| VISION["services/vision.py: analyze_timeline_grid()"]
    VISION -->|"粗览宏观图 → 推荐放大区间"| MA

    MA -->|"allow_external_sources=True"| PLAN["WebSearchPlan (全片主题聚类 + 查询预算)"]
    PLAN --> RL["services/web_rate_limit.py (429退避 + 源级短时熔断)"]
    RL --> REG["MaterialRegistry.search_detailed(orientation, duration, page)"]
    REG --> P1["plugins/pexels_material (含 video_pictures[])"]
    REG --> P2["plugins/pixabay_material (含 tiny/small 预览)"]
    REG --> P3["plugins/unsplash_material (动态 orientation)"]
    P1 & P2 & P3 --> POOL["services/web_material_pool.py (任务级共享候选池)"]
    POOL -->|"frames_mode 免下载拼预览网格"| GRID_SVC
    POOL -->|"非 proof 需求全片去重分配"| DL["services/web_assets.py (SSRF/下载/SHA256) + ffprobe核验"]
    DL -->|"长素材定位最佳子窗口"| GRID_SVC
```

核心架构不变量自检：
1. **工具自声明契约**：`VideoTimelineGridTool` 自声明 `capability="video_timeline_grid"`、`permission_tier="read"`、`agent_callable=True`、`dry_run_capable=True`，`capability_matrix.TIER_MAP` **严禁添加条目**。
2. **语义能力解析**：Agent 通过 `capabilities.resolve("video_timeline_grid")` 或工具面调用，不写死插件/厂商分支。
3. **提示词集中收口**：所有新增系统提示词统一落入 [`clipwright/prompts/material.py`](../clipwright/prompts/material.py) 与 [`clipwright/prompts/agents.py`](../clipwright/prompts/agents.py)，经 [`clipwright/prompts/__init__.py`](../clipwright/prompts/__init__.py) 导出，不在业务模块内联长提示词。
4. **严格隐私交集**：`MaterialScopePolicy.project_only` / `local_only` 一律走 `allow_external_sources` 与 `allow_cloud_processing` 门控；本地网格生成 100% 离线可用，外发图片给 VLM 与访问外部图库分别独立门控。
5. **时间精度**：对外保留秒级 `float` 方便阅读，内部/清单同步提供整数 `timestamp_ticks`（[`clipwright/utils/timebase.py`](../clipwright/utils/timebase.py)，`120000 tick/s`，左闭右开 `[start_ticks, end_ticks)`）。

---

## 2. 里程碑规划与依赖关系

| 里程碑 | 目标 | 核心交付物 | 前置依赖 | 覆盖 PRD / Gate |
|--------|------|------------|----------|-----------------|
| **M0** | 契约建模与基线夹具 | `schema/timeline_grid.py`、`schema/material.py` 扩展、`material/base.py` 能力契约、合成测试视频与 Mock Web 源夹具 | 无 | `WEB-01`, `GRID-02` |
| **M1** | 视频时间轴网格工具落地 | `services/timeline_grid.py`（FFmpeg+Pillow+旋转/VFR+LRU缓存+`frames_mode`）、`tool/timeline_grid.py`、注册表/别名接线、单元测试 | M0 | `GRID-01`, `GRID-02`, `GRID-04`, `GRID-05`, `G3` |
| **M2** | 两阶段网格 VLM 解读与 Agent 接入 | `prompts/` 网格解读提示词、`services/vision.py: analyze_timeline_grid()`（带格号校验与 `local_only` 门控）、Master/Material/Edit/Quality 接入 | M1 | `GRID-03`, `GRID-05`, `G4` |
| **M3** | Web 素材源升级与限流治理 | `MaterialRegistry` 过滤透传、Pexels/Pixabay/Unsplash 插件升级（方向/翻页/多帧预览/真实初分/限流头）、`services/web_rate_limit.py` | M0 | `WEB-01`, `WEB-06`, `G5` |
| **M4** | 全片 Web 共享候选池、预览初筛与收口验收 | `services/web_material_pool.py`（全片聚类/预算/跨场景重排/全片去重/色调画幅一致性）、`MaterialAgent` 接线、`proof` 隔离、下载后校验回退、事件与可选前端检视、全量门禁 | M1, M2, M3 | `WEB-02`–`WEB-06`, `GRID-06`, `G1`–`G5` |

---

## 3. 核心数据契约与接口设计

### 3.1 视频时间轴网格 Schema（`[新建] clipwright/schema/timeline_grid.py`）

```python
SCHEMA_VERSION = 1

class GridCell(BaseModel):
    cell_index: int                    # 全局 1-indexed 格号 (#01..#NN)
    page_index: int                    # 1-indexed 页码
    row: int                           # 0-indexed 行
    col: int                           # 0-indexed 列
    timestamp_sec: float               # 实际采样时间点（秒）
    timestamp_ticks: int               # 120000 tick/s 整数时间戳
    timecode: str                      # "MM:SS.d" 或 "HH:MM:SS"
    bbox_norm: list[float]             # [x, y, w, h] 归一化坐标 (0..1)
    luma_mean: Optional[float] = None  # 0..1 亮度均值（便于黑场/过曝诊断）
    is_black_frame: bool = False       # luma_mean < 0.04 等确定性判定
    label: str = ""                    # frames_mode 下可标记候选编号，如 "C03 #02"
    source_ref: str = ""               # frames_mode 下对应的 asset_id 或帧路径

class GridPage(BaseModel):
    page_index: int
    image_path: str                    # 相对工作区路径或缓存绝对路径
    image_width: int
    image_height: int
    start_sec: float
    end_sec: float
    cell_start: int                    # 本页起始 cell_index
    cell_end: int                      # 本页结束 cell_index

class TimelineGridManifest(BaseModel):
    schema_version: int = SCHEMA_VERSION
    mode: Literal["video", "frames"] = "video"
    source_path: str = ""
    asset_id: str = ""
    content_digest: str = ""           # 文件摘要或 mtime+size 指纹
    duration_sec: float = 0.0
    duration_ticks: int = 0
    width: int = 0
    height: int = 0
    fps: float = 0.0
    rotation_deg: int = 0
    start_sec: float = 0.0
    end_sec: float = 0.0
    interval_sec: float = 0.0
    cols: int = 4
    rows: int = 4
    cell_width: int = 320
    cell_height: int = 180
    total_cells: int = 0
    total_pages: int = 0
    returned_pages: list[int] = Field(default_factory=list)
    truncated: bool = False
    next_page: Optional[int] = None
    cached: bool = False
    cache_key: str = ""
    manifest_path: str = ""
    pages: list[GridPage] = Field(default_factory=list)
    cells: list[GridCell] = Field(default_factory=list)
    diagnostics: list[str] = Field(default_factory=list)

class GridSegmentFinding(BaseModel):
    label: str                         # 分段主题，如 "户外实测路段"
    cell_start: int
    cell_end: int
    start_sec: float                   # 由后端按 cell_start 反查 Manifest 填充/校验
    end_sec: float                     # 由后端按 cell_end 反查 Manifest 填充/校验
    start_ticks: int
    end_ticks: int
    summary: str
    subjects: list[str] = Field(default_factory=list)
    visual_mood: str = ""
    usable_for_roles: list[str] = Field(default_factory=list)

class GridOverviewSummary(BaseModel):
    schema_version: int = SCHEMA_VERSION
    source_path: str = ""
    asset_id: str = ""
    overall_arc: str = ""
    visual_style: str = ""
    segments: list[GridSegmentFinding] = Field(default_factory=list)
    recommended_zoom_ranges: list[dict[str, Any]] = Field(default_factory=list)
    black_or_unusable_cells: list[int] = Field(default_factory=list)
    grounding_warnings: list[str] = Field(default_factory=list)  # 非法格号纠偏留痕
```

### 3.2 Web 素材源能力与任务级共享池 Schema

在 [`clipwright/schema/material.py`](../clipwright/schema/material.py) 与 [`clipwright/schema/edit_material.py`](../clipwright/schema/edit_material.py) 做向后兼容扩展：

1. **`MaterialAsset` 新增可选字段**（全部带默认值，不破坏旧 JSON 反序列化）：
   - `source_origin: str = ""`（`"workspace" | "local_library" | "web_stock" | "web_page" | "generated"`）
   - `preview_frames: list[str] = Field(default_factory=list)`（多帧预览图 URL，如 Pexels `video_pictures`）
   - `preview_video_url: Optional[str] = None`（低码率预览视频 URL）
   - `width: Optional[int] = None` / `height: Optional[int] = None`
   - `orientation: str = ""`（`"landscape" | "portrait" | "square"`）
   - `avg_color: str = ""`（如 `#1c2b3a`）
   - `attribution_required: bool = False`
2. **`WebSourceCapabilities`**（声明在 [`clipwright/material/base.py`](../clipwright/material/base.py)）：
   - `is_local: bool = False`
   - `source_origin: str = "web_stock"`
   - `supports_video: bool = True`
   - `supports_photo: bool = True`
   - `supports_orientation: bool = False`
   - `supports_duration_filter: bool = False`
   - `supports_pagination: bool = False`
   - `supports_preview_storyboard: bool = False`
   - `rate_limit_per_hour: Optional[int] = None`
3. **`WebSearchBudget` & `WebCandidatePoolSnapshot`**（`[新建] clipwright/services/web_material_pool.py`）：
   - `WebSearchBudget`：`max_requests_per_task: int = 40`、`max_requests_per_source: int = 20`、`max_refinement_rounds: int = 1`、`used_total: int`、`used_by_source: dict[str, int]`、`exhausted: bool`。
   - `WebPoolEntry`：`pool_key`、`asset: MaterialAsset`、`source_id`、`base_score: float`、`matched_queries: list[str]`、`matched_clusters: list[str]`、`preview_grid_score: Optional[float]`、`preview_rejection_reason: str`、`assigned_scene_indices: list[int]`、`downloaded_path: str`、`verified_probe: dict[str, Any]`。
   - `WebCandidatePoolSnapshot`：持久化至任务工作区 `artifacts/web_candidate_pool.json`，包含 `policy_digest`、`target_orientation`、`budget`、`circuit_open_sources`、`clusters`、`entries`、`license_manifest`。

---

## 4. 关键算法与工程设计细则

### 4.1 `services/timeline_grid.py`（FFmpeg + Pillow 接触表管线）

1. **视频探测与方向规范化**：
   - 使用 `resolve_ffprobe()` 读取 `duration`、`width`、`height`、`avg_frame_rate`、`streams[0].side_data_list` / `tags.rotate`。
   - 若旋转角度为 `90` 或 `270`（`-90`），交换显示宽高 `display_w, display_h = height, width`，保证网格单元格纵横比按用户实际观感计算；FFmpeg 默认 `-autorotate`（不加 `-noautorotate`）自动输出正立帧。
2. **自适应步长算法**：
   - 区间 `span = max(0.0, end_sec - start_sec)`，单页格数 `per_page = cols * rows`，本次容量 `cap = min(target_frames, per_page * max_pages)`。
   - 预设可读刻度表 `_NICE_STEPS = (0.25, 0.5, 1.0, 2.0, 3.0, 5.0, 10.0, 15.0, 20.0, 30.0, 45.0, 60.0, 120.0, 300.0)`：
     - 当 `interval_sec` 显式传入时直接采用（夹紧在 `[0.1, max(span, 0.1)]`）；
     - 未传入时按 `raw = span / max(1, cap - 1)` 向上取最接近的 `_NICE_STEPS`，若仍超过 `cap` 则按精确等分步长兜底。
   - 采样时间列表：`t_i = min(start_sec + i * step, max(0.0, duration_sec - 0.05))`，去重保序，并记录整数 `timestamp_ticks = seconds_to_ticks(t_i)`。
3. **高效抽帧策略**：
   - 仅抽取本次需要返回的页（`returned_pages`）对应的帧，不浪费算力抽未请求页。
   - 优先使用受控并发（`asyncio.Semaphore(4)`）的快速输入定位 `ffmpeg -y -ss <t> -i <video> -frames:v 1 -vf "scale=<cell_w>:<cell_h>:force_original_aspect_ratio=decrease,pad=<cell_w>:<cell_h>:(ow-iw)/2:(oh-ih)/2:color=0x141418" -f image2pipe -vcodec png pipe:1`（经 `asyncio.create_subprocess_exec` 在内存中直接交给 Pillow 拼图，无需落盘几十张零散临时 JPEG）；单帧超时 15s，失败则降级重试一次 `-ss` 置于 `-i` 后（精确慢寻址），仍失败则绘制带 `DECODE ERR` 标识的占位格并在 `diagnostics` 留痕，不中断整页生成。
   - 同时计算每格缩放后像素的灰度均值 `luma_mean`（`image.convert("L")`）与 `is_black_frame = (luma_mean < 0.04)`。
4. **高对比度标注绘制（Pillow）**：
   - 画布底色 `#141418`，格间距 `gutter=2px`，顶部 `header_h=34px`（绘制文件名/总时长/区间/步长/页码）。
   - 每格左上角绘制半透明深色圆角/矩形底条 `rgba(12, 12, 16, 215)` + 亮白等宽字体 `#FFFFFF` 标注 `#01`，左下角（或右上角）同样式标注 `00:42.5`（超 1h 用 `01:02:03`）；字体加载按平台候选列表（Windows `consola.ttf`/`arial.ttf`、Linux `DejaVuSansMono.ttf`）回退至 `ImageFont.load_default()`。
   - 精确计算并写入每格 `bbox_norm = [round(x / canvas_w, 4), round(y / canvas_h, 4), round(cell_w / canvas_w, 4), round(cell_h / canvas_h, 4)]`。
5. **`frames_mode`（Web 故事板 / 多候选拼图）**：
   - 接受有序输入项 `frames: list[{path_or_url, label, timestamp_sec?, source_ref?}]`。
   - 若包含远程 URL：仅在传入 `policy.allow_external_sources == True` 时允许下载，且强制通过 [`services/web_assets.py`](../clipwright/services/web_assets.py) 的 SSRF + `host_allowed` 检查、单图 `<= 5 MB` 限制与并发上限 4；若 `local_only=True` 传入远程 URL 则立即报错拒绝，零外发。
6. **磁盘 LRU 缓存**：
   - 缓存根路径：`<workspace_root>/cache/timeline_grids/<cache_key>/`（无工作区时回退 `tempfile.gettempdir()/clipwright_timeline_grids/<cache_key>/`）。
   - 每次写入前检查缓存目录总大小，超过配置 `timeline_grid_cache_max_mb`（默认 `256` MB）时按目录最旧 `mtime` 淘汰，保证磁盘有界。

### 4.2 `services/vision.py: analyze_timeline_grid()`（两阶段网格解读）

1. **隐私门控**：检查 `MaterialScopePolicy.allow_cloud_processing`；若为 `False` 且视觉提供方为云端 LLM，立即返回结构化拒止结果（不发任何图片，只返回确定性 `luma_mean` / `is_black_frame` 摘要）。
2. **多模态 Prompt 构造**：
   - 系统提示词从 [`clipwright/prompts/material.py`](../clipwright/prompts/material.py) 导入 `VIDEO_TIMELINE_GRID_OVERVIEW_SYSTEM` / `VIDEO_TIMELINE_GRID_ZOOM_SYSTEM`。
   - 用户消息附带：网格图（1–4 页 JPEG base64）+ 精简格号对照表（`#01=00:00.0, #02=00:15.0, ...`）+ 任务焦点（`focus` / 脚本主题）。
3. **格号反查防幻觉**：
   - 解析模型 JSON 后，对每条 `segment` 的 `cell_start` / `cell_end` 在 `manifest.cells` 中做严格校验与夹紧；所有 `start_sec / end_sec / start_ticks / end_ticks` **以 Manifest 真实时间为准**（如模型输出越界格号则记录进 `grounding_warnings` 并修正/丢弃），彻底消除大模型时间戳漂移。

### 4.3 `services/web_rate_limit.py`（源级限流与短时熔断）

- 单例/进程级轻状态表（带 `reset_for_tests()`）：按 `source_id` 记录：
  - `remaining: int | None`（来自响应头 `X-Ratelimit-Remaining`）
  - `reset_at: float`（来自 `Retry-After` / `X-Ratelimit-Reset`）
  - `consecutive_failures: int`
  - `circuit_open_until: float`（连续 2 次 429 或 3 次 5xx/timeout 时熔断 120s）
- 提供 `can_query(source_id) -> tuple[bool, str]`、`record_success(source_id, headers)`、`record_failure(source_id, status_code, retry_after_sec)`。
- 熔断开启时 `MaterialRegistry.search_detailed()` 直接跳过该源并在 `failures[]` 中记录 `{"source_id": sid, "reason": "circuit_open"}`，零无效等待。

### 4.4 `services/web_material_pool.py`（全片检索规划 + 共享候选池）

1. **主题聚类与预算分配（`build_web_search_plan`）**：
   - 过滤掉 `role == "proof"` 的需求与已由本地高分 `verified` 素材满足的场景。
   - 将剩余场景按视觉关键词 Jaccard 相似度（或全片批量 LLM 规划，单次请求覆盖全片）聚类成 `K <= max_clusters` 个主题簇，合并重复英文查询词。
   - 按 `WebSearchBudget` 给每个簇与源分配请求额度，确保不会在前半段场景耗尽全部配额。
2. **共享池构建与跨场景评分（`populate_and_allocate`）**：
   - 并发执行查询计划，全部命中按 `(source_id, asset_id)` 去重汇入 `WebCandidatePool`。
   - 对池内全部候选 × 全部非实证场景计算二维匹配矩阵 `score(entry, scene)`：
     - 语义/关键词匹配分（权重 0.45）
     - 画幅方向一致性（目标 `orientation` 一致 +0.20，反向 -0.25 并标 `orientation_mismatch=True`）
     - 时长适配分（`duration_sec >= scene_target_sec` 加权，过短降权）
     - 视觉/调性一致性（`avg_color` 与 Persona 调性 + 预览网格视觉初筛分 `preview_grid_score`）
     - 媒体类型偏好（视频场景优先 `video`，静态图降权 0.15 并标记需 Ken Burns）
   - **预览先行初筛**：对每个场景 Top-3 未视觉验证候选，优先取其 `preview_frames`（Pexels `video_pictures`）或 `thumbnail_url` 通过 `timeline_grid` `frames_mode` 拼合低成本预览网格（单次最多 16 格），在允许云端处理时调用一次视觉评审批量打分并过滤命中 `exclusions` 的候选。
   - **全局去重分配**：采用贪心最大边权二部图匹配（按最高分优先分配，已分配素材对其他场景施加高额重复惩罚，优先启用次优候选；仅当池内无可替代素材时才允许复用并写 `reused_across_scenes=True`）。
   - **缺口补检**：首次分配后若有场景无合格候选且 `budget` 仍有余量，触发最多 1 轮 `page=2` 或同义改写补检。
3. **下载后核验与自动回退**：
   - 下载入围素材后调用 `ffprobe` 校验真实时长、宽高、可解码帧；若损坏或黑屏率过高，自动从该场景在共享池里的备选队列顺延下载下一条，并更新 `license_manifest`。

---

## 5. 里程碑分步实施清单（编号任务，逐项勾选）

### M0：数据契约与测试基线（依赖：无）

- [ ] **M0-01** `[新建]` `clipwright/schema/timeline_grid.py`：定义 `GridCell`、`GridPage`、`TimelineGridManifest`、`GridSegmentFinding`、`GridOverviewSummary`（Pydantic v2，`schema_version=1`，整数 tick + 归一化 bbox）。
- [ ] **M0-02** `[修改]` [`clipwright/schema/material.py`](../clipwright/schema/material.py)：为 `MaterialAsset` 增加向后兼容可选字段 `source_origin`、`preview_frames`、`preview_video_url`、`width`、`height`、`orientation`、`avg_color`、`attribution_required`。
- [ ] **M0-03** `[修改]` [`clipwright/material/base.py`](../clipwright/material/base.py)：定义 `WebSourceCapabilities` 数据类并在 `MaterialSource` 上提供默认 `capabilities` 属性（零破坏兼容所有现有与第三方插件）。
- [ ] **M0-04** `[修改]` [`clipwright/config.py`](../clipwright/config.py)：新增配置项与特性开关（默认值向后兼容）：
  - `timeline_grid_cache_max_mb: int = 256`
  - `timeline_grid_default_cols: int = 4` / `timeline_grid_default_rows: int = 4`
  - `web_pool_enabled: bool = True`
  - `web_search_max_requests_per_task: int = 40`
  - `web_search_max_requests_per_source: int = 20`
  - `web_preview_grid_enabled: bool = True`

### M1：视频时间轴网格服务与原子工具落地（依赖：M0）

- [ ] **M1-01** `[新建]` `clipwright/services/timeline_grid.py`：实现核心时间轴网格引擎：
  - `probe_video_meta()`（含 VFR 与 `rotate=90/270` 旋转校正）
  - `compute_sample_plan()`（固定间隔 / 自适应吸附步长 / 分页切片 / `dry_run` 复用）
  - `generate_video_timeline_grid()`（FFmpeg 并发管道抽帧 + Pillow 格线/页眉/高对比度 `#NN` 与 `MM:SS.d` 胶囊压印 + `luma_mean`/`is_black_frame` + 内容寻址磁盘 LRU 缓存）
  - `generate_frames_contact_sheet()`（`frames_mode` 支持本地图片与受 SSRF/Policy 门控的远端预览帧列表）
- [ ] **M1-02** `[新建]` `clipwright/tool/timeline_grid.py`：实现 `VideoTimelineGridTool(BaseTool)`：
  - 自声明 `name="video_timeline_grid"`、`capability="video_timeline_grid"`、`capability_priority=10`、`permission_tier="read"`、`agent_callable=True`、`dry_run_capable=True`、`supported_agents=("master_agent", "material_agent", "edit_agent", "quality_agent")`
  - 路径解析兼容 `workspace_root` / `project_id` / `asset_id` 并过 [`clipwright/services/workspace_guard.py`](../clipwright/services/workspace_guard.py)
  - 严格执行 `MaterialScopePolicy`（`frames_mode` 含远程 URL 且 `local_only=True` 时直接拒止）
- [ ] **M1-03** `[修改]` [`clipwright/tool/capabilities.py`](../clipwright/tool/capabilities.py)：在 `CAPABILITY_ALIASES` 注册 `"video_timeline_grid": ("video_timeline_grid",)`。
- [ ] **M1-04** `[修改]` [`clipwright/tool/__init__.py`](../clipwright/tool/__init__.py)：在 `register_builtin_tools()` 注册 `VideoTimelineGridTool()`，确保 `surface.build_surface()` 与各阶段子 Agent 自动可见。
- [ ] **M1-05** `[新建]` `tests/test_timeline_grid_tool.py`：使用真实 FFmpeg 动态生成 12s 横屏、90° 旋转竖屏、纯白/纯黑分段合成视频，验证固定/自适应间隔、多页分页、`dry_run`、时间戳精度、黑帧标记、缓存命中与失效、`frames_mode`、`local_only` 门控与 `TIER_MAP == {}` 不变量。

### M2：两阶段视觉理解（VLM 网格解读）与 Agent 接入（依赖：M1）

- [ ] **M2-01** `[修改]` [`clipwright/prompts/material.py`](../clipwright/prompts/material.py) 与 [`clipwright/prompts/__init__.py`](../clipwright/prompts/__init__.py)：集中新增 `VIDEO_TIMELINE_GRID_OVERVIEW_SYSTEM`、`VIDEO_TIMELINE_GRID_ZOOM_SYSTEM`、`WEB_POOL_SEARCH_PLAN_SYSTEM`、`WEB_PREVIEW_GRID_TRIAGE_SYSTEM` 常量并导出。
- [ ] **M2-02** `[修改]` [`clipwright/services/vision.py`](../clipwright/services/vision.py)：新增 `analyze_timeline_grid(manifest, focus, policy, mode="overview"|"zoom")`：
  - `policy.allow_cloud_processing == False` 时零外发并返回确定性像素摘要 + 策略说明
  - 多页网格图 + 格号对照表打包送 VLM，输出 `GridOverviewSummary`
  - 后端强制按 `manifest.cells` 校验并反查 `start_ticks / end_ticks`，非法格号写入 `grounding_warnings`
- [ ] **M2-03** `[修改]` [`clipwright/prompts/agents.py`](../clipwright/prompts/agents.py)：在 MasterAgent / EditAgent / QualityAgent 系统提示词中补充“对长视频先调用 `video_timeline_grid` 做全片粗览，再对目标区间调用小间隔网格做局部放大精查”的简洁工作流指引（保持原有提示词语义稳定）。
- [ ] **M2-04** `[修改]` [`clipwright/agents/edit_agent.py`](../clipwright/agents/edit_agent.py)：对无内容索引的长素材（例如刚下载的 `duration_sec >= 15s` Web 复合镜头或未索引本地视频）支持按需调用 `video_timeline_grid` 获取网格清单/亮度黑场避让区间，避免从黑屏开场或生硬从 `0.0s` 截断。
- [ ] **M2-05** `[新建]` `tests/test_timeline_grid_vision.py`：Mock 多模态响应与真实合成三段色块视频测试：验证“粗览 → 放大”两阶段定位 IoU ≥ 0.80、非法格号纠偏、`local_only=True` 零云端调用。

### M3：Web 素材源标准化升级与限流熔断（依赖：M0）

- [ ] **M3-01** `[新建]` `clipwright/services/web_rate_limit.py`：实现源级限流与短时熔断器（`429` + `Retry-After` / `X-Ratelimit-Remaining` 解析、连续失败熔断冷却、健康快照与 `reset_for_tests()`）。
- [ ] **M3-02** `[修改]` [`clipwright/material/registry.py`](../clipwright/material/registry.py)：
  - `search_detailed()` 与 `search()` 新增可选透传参数 `orientation=""`, `min_duration_sec=None`, `max_duration_sec=None`, `page=1`
  - 集成 `web_rate_limit` 检查：熔断中源直接跳过并写入 `failures[]`
  - 新增 `list_capabilities() -> list[dict]` 供规划器按源能力分配预算
- [ ] **M3-03** `[修改]` [`plugins/pexels_material/main.py`](../plugins/pexels_material/main.py)：
  - 声明 `capabilities`（`supports_video/photo/orientation/pagination/preview_storyboard=True`，`rate_limit_per_hour=200`）
  - 透传 `orientation` 与 `page`；提取 `video_pictures[]` → `preview_frames` 与低清 SD 流 → `preview_video_url`；提取 `width/height/orientation/avg_color` 与 `source_origin="web_stock"`
  - 按目标画幅与位次计算真实初分替代固定 `0.8`；接入 `web_rate_limit` 读取 `X-Ratelimit-Remaining` 与 `Retry-After`
- [ ] **M3-04** `[修改]` [`plugins/pixabay_material/main.py`](../plugins/pixabay_material/main.py)：
  - 声明 `capabilities`；支持图片 `orientation`（`horizontal`/`vertical`）与 `page` 透传；提取 `tiny/small` 作为 `preview_video_url`；补齐 `width/height/orientation/source_origin="web_stock"`、排序初分与 429 限流上报
- [ ] **M3-05** `[修改]` [`plugins/unsplash_material/main.py`](../plugins/unsplash_material/main.py)：
  - 声明 `capabilities`（`supports_video=False, supports_photo=True, supports_orientation=True, supports_pagination=True, rate_limit_per_hour=50`）
  - 移除硬编码 `orientation="landscape"`，按请求动态映射到 `landscape`/`portrait`/`squarish`；标记 `attribution_required=True`、`avg_color`、`source_origin="web_stock"` 并接入限流上报
- [ ] **M3-06** `[新建]` `tests/test_web_material_sources.py`：基于 `httpx.MockTransport` 测试三大插件的方向参数透传、翻页、`video_pictures` 提取、版权链完整性、429 退避与源级熔断绕行，以及旧未升级插件向后兼容。

### M4：全片 Web 共享候选池、预览初筛、证据边界与端到端收口（依赖：M1, M2, M3）

- [ ] **M4-01** `[新建]` `clipwright/services/web_material_pool.py`：实现任务级 Web 共享候选池引擎：
  - `build_web_search_plan()`：排除 `proof` 与已满足本地场景 → 全片主题聚类与英文词去重 → 按 `WebSearchBudget` 分配各源查询额度
  - `populate_pool()`：带策略作用域缓存键 `(policy.digest(), source_ids, query, media_type, orientation, duration_bucket, page)` 并发建池与去重
  - `triage_pool_with_preview_grid()`：利用 `preview_frames` / `thumbnail_url` 经 `timeline_grid` `frames_mode` 拼合预览网格做免下载批量视觉初筛（严格受 `policy.allow_cloud_processing` 控制）
  - `allocate_globally()`：跨场景二维打分（语义 + 画幅一致性 + 时长适配 + 色调/风格连贯 + 预览分）+ 全局防相邻重复分配 + 缺口补检（最多 1 轮）+ 生成 `license_manifest` 与落盘 `artifacts/web_candidate_pool.json`
- [ ] **M4-02** `[修改]` [`clipwright/agents/material_agent.py`](../clipwright/agents/material_agent.py)：
  - 接入 `web_material_pool`（由 `settings.web_pool_enabled` 控制，保留单场退路与既有单测签名兼容）
  - 强约束 `role == "proof"` 绝不接受 `source_origin == "web_stock"` 候选，本地无命中时诚实写入 `gaps[]`
  - 下载阶段增强实文件校验（`ffprobe` 时长/编码/损坏检测），失败时自动顺延至共享池备选素材
  - 写出 `web_pool_built` / `grid_generated` 结构化任务事件与版权清单摘要
- [ ] **M4-03** `[新建]` `tests/test_web_material_pool.py` & `tests/test_web_material_e2e.py`：覆盖全片聚类降请求数 ≥ 35%、跨场景复议命中、全片防相邻重复、9:16 画幅与色调一致性、`proof` 零越界、`local_only`/`project_only` 零外发、损坏 MP4 自动回退备选、源熔断平滑切换。
- [ ] **M4-04** `[可选 P2 / 视需求]` 客户端最小检视透出（`J:\Clipweight-Client`）：若在素材/任务面板展示 `license_manifest` 或网格预览摘要，确保所有动态字段经 [render.ts](https://github.com/Zam233/Clipweight_Client/blob/2069238/src/lib/render.ts) 的 `asText` / `textList` 收口，并跑通 `npm run typecheck && npx vitest run && npm run build`。

---

## 6. 需求与门禁可追溯矩阵（100% 覆盖核对）

| PRD 需求 / Gate | 对应实施任务 | 核心代码文件 | 自动化验证文件与断言 |
|-----------------|-------------|--------------|---------------------|
| **WEB-01** 源能力与标准化元数据 | `M0-02`, `M0-03`, `M3-02`–`M3-05` | `schema/material.py`, `material/base.py`, `material/registry.py`, `plugins/{pexels,pixabay,unsplash}_material/main.py` | `tests/test_web_material_sources.py`（方向/翻页/preview_frames/版权链/旧插件兼容） |
| **WEB-02** 全片检索规划与共享候选池 | `M4-01`, `M4-02` | `services/web_material_pool.py`, `agents/material_agent.py` | `tests/test_web_material_pool.py`（请求缩减、跨场景复议、全局防重、补检翻页） |
| **WEB-03** 全片视觉一致性约束 | `M4-01`, `M4-02` | `services/web_material_pool.py` | `tests/test_web_material_pool.py`（9:16 画幅一致率、色调/时长加权对比基线） |
| **WEB-04** 实证边界与零外发门控 | `M4-01`, `M4-02` | `services/web_material_pool.py`, `agents/material_agent.py`, `material/registry.py` | `tests/test_web_material_e2e.py`（`proof` 拒绝 `web_stock`；`local_only`/`project_only` 0 HTTP 请求） |
| **WEB-05** 预览先行初筛与下载后核验 | `M1-01`, `M4-01`, `M4-02` | `services/timeline_grid.py`, `services/web_material_pool.py`, `agents/material_agent.py`, `services/web_assets.py` | `tests/test_web_material_e2e.py`（免下载预览淘汰 + 损坏 MP4 自动回退次优 + `license_manifest`） |
| **WEB-06** 限流熔断、预算与作用域缓存 | `M0-04`, `M3-01`, `M3-02`, `M4-01` | `services/web_rate_limit.py`, `material/registry.py`, `services/web_material_pool.py` | `tests/test_web_material_sources.py` & `tests/test_web_material_pool.py`（429 熔断、预算软着陆、缓存键隔离） |
| **GRID-01** 时间轴切片与分页网格生成 | `M0-01`, `M1-01`, `M1-02` | `schema/timeline_grid.py`, `services/timeline_grid.py`, `tool/timeline_grid.py` | `tests/test_timeline_grid_tool.py`（固定/自适应间隔、多页截断与翻页、`dry_run`） |
| **GRID-02** 高可读压印与结构化 Manifest | `M0-01`, `M1-01` | `schema/timeline_grid.py`, `services/timeline_grid.py` | `tests/test_timeline_grid_tool.py`（纯白/纯黑对比度、整数 ticks、bbox_norm、Schema 校验） |
| **GRID-03** 两阶段粗览→放大与 VLM 校验 | `M2-01`–`M2-04` | `prompts/material.py`, `services/vision.py`, `prompts/agents.py`, `agents/edit_agent.py` | `tests/test_timeline_grid_vision.py`（两阶段定位 IoU、格号反查防幻觉、`local_only` 门控） |
| **GRID-04** 本地确定性、VFR/旋转与缓存 | `M0-04`, `M1-01` | `services/timeline_grid.py`, `config.py` | `tests/test_timeline_grid_tool.py`（90° 旋转竖屏正立、重复调用缓存命中、改文件失效、LRU 上限） |
| **GRID-05** 工具契约注册与 `frames_mode` | `M1-02`–`M1-04`, `M2-03`, `M2-04` | `tool/timeline_grid.py`, `tool/capabilities.py`, `tool/__init__.py` | `tests/test_timeline_grid_tool.py`（ToolRegistry/surface 发现、`read` 档位、`TIER_MAP` 空、`frames_mode`） |
| **GRID-06** 可观测性与最小前端检视 | `M4-02`, `M4-04` | `agents/material_agent.py`, `tool/timeline_grid.py` | `tests/test_web_material_e2e.py`（事件留痕完整性）；前端 `vitest` / `typecheck`（如实施 M4-04） |
| **Gate G1** 检索效率与全片共享率 | `M4-01`, `M4-03` | `services/web_material_pool.py` | `tests/test_web_material_pool.py::test_gate_g1_query_reduction_and_no_adjacent_dup` |
| **Gate G2** 隐私与实证边界零违约 | `M4-01`–`M4-03` | `services/web_material_pool.py`, `agents/material_agent.py` | `tests/test_web_material_e2e.py::test_gate_g2_privacy_proof_and_license` |
| **Gate G3** 网格准确性与性能 | `M1-01`, `M1-05` | `services/timeline_grid.py` | `tests/test_timeline_grid_tool.py::test_gate_g3_accuracy_rotation_and_perf` |
| **Gate G4** 两阶段定位精度 | `M2-02`, `M2-05` | `services/vision.py` | `tests/test_timeline_grid_vision.py::test_gate_g4_two_stage_localization_iou` |
| **Gate G5** 限流回退与零回归 | `M3-01`, `M3-06`, `M4-03` | `services/web_rate_limit.py`, 全量套件 | 后端全量 `pytest` + `TIER_MAP` 空断言 + 前端既有套件零回归 |

---

## 7. 验证命令与发布回滚方案

### 7.1 分阶段验证命令

```powershell
# M1：时间轴网格工具（真实 FFmpeg + Pillow 端到端）
Set-Location J:\Clipwright
pytest tests/test_timeline_grid_tool.py -q

# M2：两阶段网格 VLM 解读与防幻觉校验
pytest tests/test_timeline_grid_vision.py -q

# M3：三大 Web 素材源插件与限流熔断
pytest tests/test_web_material_sources.py -q

# M4：Web 共享候选池、实证隔离与端到端回归
pytest tests/test_web_material_pool.py tests/test_web_material_e2e.py tests/test_material_agent*.py tests/test_edit_agent*.py tests/test_stage_subagent.py -q
```

### 7.2 灰度开关与快速回滚

- **Web 共享候选池回滚**：将 `CLIPWRIGHT_WEB_POOL_ENABLED=false`（`settings.web_pool_enabled = False`），`MaterialAgent` 立即回落到既有逐场检索逻辑（但保留 `WEB-01` 元数据与 `WEB-04` 实证隔离）。
- **预览网格初筛独立开关**：`CLIPWRIGHT_WEB_PREVIEW_GRID_ENABLED=false` 可单独关闭下载前视觉预览网格，仅保留零成本元数据跨场景重排。
- **网格工具零侵入**：`video_timeline_grid` 是独立新增只读原子能力，不影响任何现有剪辑/素材/动画工具契约；插件可通过声明更高 `capability_priority` 的 `capability="video_timeline_grid"` 无缝替换实现。

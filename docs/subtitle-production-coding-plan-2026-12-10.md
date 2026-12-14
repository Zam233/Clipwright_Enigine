# ClipWright 全链路字幕与章节生产系统 Coding Plan

- **对应 PRD**：[subtitle-production-prd-2026-12-10.md](./subtitle-production-prd-2026-12-10.md)
- **分支**：`feat/zam_subtitle_production`（双仓同步，基于 `ref/zam_harness_engine_refined`）
- **日期**：2026-12-10
- **实施原则**：
  1. **引擎与插件边界清晰**：Engine 持有中立 Schema、惰性生成/永久留存状态机、主 Agent 工具与渲染钩子；插件持有转写/对齐/校对/断句/翻译/关键词标注/ASS 样式/编解码，全部在插件侧通过 `BaseTool.supported_agents` 反向声明适用角色（Engine Agent 不写死插件名，`TIER_MAP == {}`）。
  2. **非破坏性 & 零二次生成**：规划书关闭→0 次生成；编辑器开启→实时按需调用 LLM/插件生成并永久留存；关闭再开→0 次二次生成（仅脏条目增量补齐）。
  3. **前后端单仓门禁**：后端 `pytest + ruff` 全绿；前端 `typecheck + check:i18n + vitest + npm run build` 全绿，守住 `useEditorAiBadge.perf.test.tsx` 0 额外重绘基线。

---

## 阶段总览与依赖关系

```mermaid
flowchart LR
    S1["S1 后端契约与烧录\nSchema + 惰性状态机\n+ ASS/章节渲染"] --> S2["S2 插件能力 + API + 主Agent工具\n关键词/翻译/校对/重切\n+ 10条REST + 4个主Agent工具"]
    S2 --> S3["S3 前端共用配置面板与画布预览\n规划书&编辑器面板\n+ 惰性生成UI + Canvas预览"]
    S3 --> S4["S4 编辑器批量工作台与退场\nSubtitleStudioPanel 6大能力\n+ BatchEdit + 收起调试页"]
```

---

## S1 · 后端数据契约、惰性生成状态机与烧录渲染（`Clipwright_Enigine`）

### S1-BE-1 · 字幕与章节统一数据模型
- **新建** `clipwright/schema/subtitle.py`
  - `SubtitleProductionConfig(BaseModel)`：
    - `enabled: bool = True`
    - `font_family: str = "Noto Sans SC"`、`font_weight: int = 700`（`400..900`）、`font_size: int = 60`（`20..120`）、`max_chars_per_line: int = 18`（`8..36`）
    - `font_color: str = "#FFFFFF"`、`stroke_color: str = "rgba(14, 20, 16, 0.9)"`、`stroke_width: float = 2.0`
    - `position: Literal["bottom", "high", "top"] = "bottom"`、`offset_y_px: int = 0`（`-300..300`）
    - `bilingual_lang: Literal["off", "en", "ja", "ko", "es"] = "off"`、`bilingual_font_scale: float = 0.72`
    - `keyword_highlight: bool = False`、`keyword_color: str = "#FACC15"`、`keyword_scale: float = 1.15`
    - `word_highlight: bool = False`、`word_highlight_color: str = "#4ADE80"`、`word_dim_opacity: float = 0.55`
  - `ChapterItem(BaseModel)`：`id`, `scene_id`, `index`, `title`, `start_sec`, `end_sec`, `card_duration_sec = 2.2`
  - `ChapterProductionConfig(BaseModel)`：`chapter_tag_enabled = False`, `chapter_card_enabled = True`, `chapter_tag_position: Literal["top_left", "top_right"] = "top_left"`, `chapters: list[ChapterItem] = []`
  - `SubtitleFeatureRecord(BaseModel)` & `SubtitleFeatureState(BaseModel)`：记录 `subtitles`、`bilingual: dict[str, SubtitleFeatureRecord]`、`keyword_highlight`、`word_highlight`、`chapters` 的 `status: Literal["not_generated", "generating", "ready", "error"]`、`generated_at`、`count`、`source`。
  - 辅助纯函数：`caption_text_hash(text: str) -> str`（SHA-256 前 12 位，供增量脏检测）。
- **修改** `clipwright/schema/timeline.py`
  - `Timeline` 新增可选字段（默认值保证老工程 100% 兼容）：
    - `subtitle_config: SubtitleProductionConfig = Field(default_factory=SubtitleProductionConfig)`
    - `chapter_config: ChapterProductionConfig = Field(default_factory=ChapterProductionConfig)`
    - `subtitle_feature_state: SubtitleFeatureState = Field(default_factory=SubtitleFeatureState)`
- **修改** `clipwright/schema/requirements.py`
  - `ProductionPlan` 新增可选字段：`subtitle_config: Optional[SubtitleProductionConfig] = None`、`chapter_config: Optional[ChapterProductionConfig] = None`。

### S1-BE-2 · 惰性按需生成与永久留存状态机服务
- **新建** `clipwright/services/subtitle_production.py`
  - **并发防重入锁**：`_ENSURE_LOCKS: dict[tuple[str, str, str], asyncio.Lock]` 按 `(project_id, feature, lang)` 串行化并发请求，避免重复点击烧双倍 token。
  - **核心状态机函数**：
    - `ensure_subtitle_feature(timeline: Timeline, *, project_id: str, feature: str, lang: str = "", force: bool = False, script_text: str = "", audio_path: str = "", plan: dict | None = None) -> EnsureFeatureResult`：
      - **`subtitles`**：若字幕轨已有片段且 `not force` → 返回 `cached`；否则按 `audio_path`（`subtitle_transcribe` + `subtitle_align`）或 `script_text`（`subtitle_segment`）生成 caption 片段写入字幕轨并标 `ready`。
      - **`bilingual`（需 `lang in ("en","ja","ko","es")`）**：扫描所有 caption 片段，仅筛出 `force=True` 或 `metadata.bilingual.get(lang)` 缺失或 `metadata.bilingual_hashes.get(lang) != caption_text_hash(clip.text)` 的脏片段；若脏列表为空 → **0 次 LLM 调用**返回 `cached`；否则仅对脏片段批量调用能力 `subtitle_translate`，写回 `metadata.bilingual[lang]` + `bilingual_hashes[lang]`，绝不覆写其他语种！
      - **`keyword_highlight`**：筛出 `force=True` 或 `metadata.keywords` 缺失或 `metadata.keywords_hash != caption_text_hash(clip.text)` 的脏片段；全命中 → **0 次 LLM 调用**返回 `cached`；否则经能力 `subtitle_keyword_highlight` 批量标注写回 `metadata.keywords` + `keywords_hash`。
      - **`word_highlight`**：筛出缺少 `metadata.words` 的片段；全命中 → `cached`；否则优先经 `subtitle_align` 获取词级时间戳，无音频时按字符权重均匀估算并标记 `source="estimated"`。
      - **`chapters`**：已有 `chapter_config.chapters` 且 `not force` → `cached`；否则从 `plan.scenes` 或时间线 `scene_id` / 片段分段推导 `ChapterItem[]` 并写入 `chapter_config.chapters`。
    - `apply_subtitle_and_chapter_config(timeline: Timeline, *, project_id: str, subtitle_patch: dict | None = None, chapter_patch: dict | None = None, auto_ensure: bool = True, ...) -> ConfigApplyResult`：
      - 仅当字段切换为开启态（`enabled=True` / `bilingual_lang != "off"` / `keyword_highlight=True` / `word_highlight=True` / `chapter_tag_enabled=True` / `chapter_card_enabled=True`）且 `auto_ensure=True` 时，串联调用 `ensure_subtitle_feature`；
      - 切换为关闭态时**严禁删除任何 `caption`、`bilingual`、`keywords`、`words` 或 `chapters` 数据**。
    - `batch_edit_captions(timeline: Timeline, *, scope: dict, find_replace: dict | None = None, style_patch: dict | None = None, shift_ms: int = 0, merge_ids: list[str] | None = None, edits: list[dict] | None = None, dry_run: bool = False) -> BatchEditResult`：
      - 纯事务化处理批量改样式、普通/正则查找替换（支持 `include_bilingual`）、整体时间平移、合并相邻短句、逐条编辑；自动刷新被改文案片段的 `source_text_hash`（保留既有译文/关键词直到下次显式同步或打开开关触发增量补齐）。

### S1-BE-3 · 字幕 ASS 样式引擎与渲染管线升级
- **修改** `plugins/subtitle_builtin/ass_style.py`
  - 新增 `_rgba_to_ass_abgr(color: str)` 支持 `#RRGGBB`、`#RRGGBBAA` 与 `rgba(r,g,b,a)` 解析为 ASS `&HAABBGGRR`；
  - 升级 `resolve_ass_style_params(..., subtitle_config=None, chapter_config=None)` 消费完整 `SubtitleProductionConfig`：
    - `enabled`、`font_family`、`font_weight`（`>=600 → Bold=-1`）、`font_size`、`max_chars_per_line`、`font_color`、`stroke_color`、`stroke_width`、`position`（`bottom=2/MarginV=48`、`high=2/MarginV=200`、`top=8/MarginV=64`）+ `offset_y_px`、`bilingual_*`、`keyword_*`、`word_*`；
  - 升级 `build_ass_document(...)`：
    - `enabled=False` 且 `not chapter_tag_enabled` → 返回空字符串（不烧录）；
    - 自动折行（超过 `max_chars_per_line` 按标点/空格插 `\N`）；
    - 关键词高亮：按 `metadata.keywords` 切片注入 `{\c<kw_bgr>&\fscx<pct>\fscy<pct>}词{\r}`；
    - 逐字高亮：按 `metadata.words` 注入标准卡拉 OK 标签 `{\kf<cs>}字`，设置 `SecondaryColour` 带 `word_dim_opacity` alpha、`PrimaryColour` 为 `word_highlight_color`；
    - 双语样式：定义 `Style: Bilingual`（字号乘 `bilingual_font_scale`，自动错开 `MarginV`），对有 `metadata.bilingual[lang]` 的条目同步输出第二轨 `Dialogue`；
    - 章节标签：定义 `Style: ChapterTag`（`Alignment=7` 左上或 `9` 右上），按 `chapter_config.chapters` 时间段输出持续角标 `Dialogue`。
- **修改** `clipwright/services/render.py`
  - 升级 `resolve_subtitle_burn_style` 与字幕烧录路径：传入 `timeline.subtitle_config` 与 `timeline.chapter_config`；
  - 当 `subtitle_config.enabled == False` 时跳过字幕烧录（即使轨道上保留了 caption 片段）；
  - 当 `chapter_config.chapter_card_enabled == True` 且存在 `chapters` 时，在对应章节起始点叠加章节卡渲染（`chapter_card_enabled == False` 时跳过但不删除章节数据）。
- **修改** `clipwright/agents/audio_agent.py` / `clipwright/services/stage_subagent.py`（规划书开关门控）
  - 初始生产管线执行字幕生成/双语/关键词标注前，严格检查 `plan.subtitle_config`：关闭的项直接跳过并写入 `subtitle_feature_state[feat].status = "not_generated"`，**零 LLM 费用**。
- **S1 单测**：新建 `tests/test_subtitle_production_s1.py`（覆盖 5 条状态机硬规则 + 脏条目增量 diff + 多语种缓存隔离 + ASS 全特性输出）。

---

## S2 · 插件能力增强、REST API 与主 Agent 字幕工具（`Clipwright_Enigine`）

### S2-BE-1 · 插件语义能力补齐（全部在插件侧声明 `supported_agents`）
- **新增工具** `plugins/subtitle_builtin/keyword_highlight.py`（注册于 `plugins/subtitle_builtin/main.py`）
  - `SubtitleKeywordHighlightTool(BaseTool)`：
    - `name = "subtitle_keyword_highlight"`、`capability = "subtitle_keyword_highlight"`、`permission_tier = "costly"`、`supported_agents = ("master", "edit", "audio", "scene")`；
    - 批量调用主/快速 LLM 为字幕数组标注重点词（每条 0–2 个，返回 `[{id, keywords: [{text, start, end}]}]`），无 LLM 配置时自动退化为本地启发式（数字/百分比/专有名词/引号词）兜底不报错。
- **增强** `plugins/subtitle_translate/main.py`
  - `SubtitleTranslateTool` 扩展支持批量 `items: list[{id, text}]` 输入（单次分块 LLM 翻译保持上下文术语一致），向下兼容单条 `text` 参数；保留 `supported_agents = ("master", "edit", "audio", "scene")`。
- **增强** `plugins/subtitle_align/align.py`
  - `SubtitleProofreadTool` 补齐逐条差异高亮字段 `diffs: [{type: "equal"|"delete"|"insert", text}]` 与可勾选 ID；
  - `SubtitleAlignTool` 补齐词级时间戳 `words[]` 透传与最大漂移统计 `max_drift_sec` / `fixed_count`。
- **增强** `plugins/subtitle_builtin/segmenter.py` & `codec.py` & `main.py`
  - `segment_script_text` 支持 `split_mode: "punctuation" | "sentence"` 与基于已有时间区间/词级时间戳的重映射；
  - `export_subtitles` 支持 `include_bilingual`（双行 SRT/VTT/ASS）与 `styled=True`（委托 `build_ass_document`）。

### S2-BE-2 · 项目级字幕与规划书 REST API
- **修改** `clipwright/api/requirements.py`
  - 新增 `PATCH /api/requirements/{session_id}/plan/subtitle-chapter`：校验并持久化 `plan.subtitle_config` 与 `plan.chapter_config`（不触发生产期生成）。
- **新建 / 扩展** `clipwright/api/project_subtitles.py`（并在 `clipwright/main.py` 注册路由）
  - `GET /api/project/{project_id}/subtitles/config`
  - `PATCH /api/project/{project_id}/subtitles/config`（支持 `auto_ensure: bool = True`）
  - `POST /api/project/{project_id}/subtitles/ensure-feature`
  - `POST /api/project/{project_id}/subtitles/batch`（支持 `dry_run=true` 预览命中与 `dry_run=false` 事务落盘）
  - `POST /api/project/{project_id}/subtitles/proofread`（`apply=false` 预览 Diff，`apply=true` 应用）
  - `POST /api/project/{project_id}/subtitles/resegment`（`apply=false` 预览，`apply=true` 写回）
  - `POST /api/project/{project_id}/subtitles/realign`
  - `POST /api/project/{project_id}/subtitles/import`（`replace | append`）
  - `POST /api/project/{project_id}/subtitles/export`（`srt | vtt | ass | json`，支持 `include_bilingual` / `styled`）
  - 所有插件能力缺失统一返回 `HTTP 503` + `{code: "capability_missing", capability, message}`。

### S2-BE-3 · 主 Agent 引擎级字幕编辑工具（4 个内置工具）
- **新建** `clipwright/tool/subtitle_agent_tools.py`（在 `clipwright/tool/__init__.py::register_builtin_tools()` 注册）：
  1. `SubtitleConfigUpdateTool`（`name="subtitle_config_update"`, `permission_tier="write_local"`, `agent_callable=True`, `supported_agents=("master", "edit", "audio", "scene")`）：更新全局字幕与章节配置，自动串联惰性生成与持久留存，推送时间线刷新事件。
  2. `SubtitleBatchEditTool`（`name="subtitle_batch_edit"`, `permission_tier="write_local"`, `agent_callable=True`, `supported_agents=("master", "edit", "scene")`）：支持按范围查找替换（含正则）、批量改样式、时间平移、合并短句、逐条编辑文本/译文/关键词。
  3. `SubtitlePipelineActionTool`（`name="subtitle_pipeline_action"`, `permission_tier="costly"`, `agent_callable=True`, `supported_agents=("master", "edit", "audio")`）：触发 `proofread` / `realign` / `resegment` / `import` / `export`（内部经 `capabilities.resolve` 调度插件，缺失返回 `NOT_FOUND` 不崩）。
  4. `ChapterManageTool`（`name="chapter_manage"`, `permission_tier="write_local"`, `agent_callable=True`, `supported_agents=("master", "edit")`）：列出/自动生成/增删改章节与切换章节标签/章节卡。
- **S2 单测**：新建 `tests/test_subtitle_production_s2.py`（覆盖全部 10 条 REST API、503 降级、4 个主 Agent 工具调用、插件 `supported_agents` 契约与 `TIER_MAP == {}` 守卫）。

---

## S3 · 前端共用配置面板、惰性生成交互与 Canvas 实时预览（`Clipweight_Client`）

### S3-FE-1 · TypeScript 契约、API 客户端与 Store 扩展
- **修改** `src/types/timeline.ts`
  - 补齐 `SubtitleProductionConfig`、`ChapterItem`、`ChapterProductionConfig`、`SubtitleFeatureState`、`CaptionWordTiming`、`CaptionKeywordSpan`；
  - `Timeline` 新增可选 `subtitle_config`、`chapter_config`、`subtitle_feature_state`。
- **新建** `src/services/api/projectSubtitles.ts`（并从 `src/services/api/index.ts` 导出）
  - 封装 S2 全部 10 个项目级字幕接口 + `requirementsApi.patchPlanSubtitleChapter(sessionId, body)`；
  - 统一接入 `extractApiErrorMessage` 处理 `503 capability_missing`。
- **修改** `src/stores/timelineStore.ts`
  - 新增动作：`setSubtitleConfig(patch)`、`setChapterConfig(patch)`、`setSubtitleFeatureState(state)`、`replaceCaptionClips(clips, { pushHistory: true })`、`batchUpdateClips(updatesById, { pushHistory: true })`（**整批变更单次入 `historyStore`，确保一次 `Ctrl+Z` 完整撤销**）。

### S3-FE-2 · 共用组件 `<SubtitleChapterSettingsPanel />`（规划书 + 编辑器复用）
- **新建** `src/features/subtitles/SubtitleChapterSettingsPanel.tsx`（含纯函数辅助 `src/features/subtitles/configHelpers.ts`）
  - Props：`mode: 'plan' | 'editor'`、`projectId?: string`、`subtitleConfig`、`chapterConfig`、`featureState`、`onChangeSubtitle`、`onChangeChapter`、`onEnsureFeature`、`visualStyleBg?`；
  - **规划书模式（`mode="plan"`）**：左右双栏布局（严格对齐参考图三）：
    - 左侧 `SubtitleLivePreviewCard`（16:9 实时预览画布：渲染当前配色背景、样例主字幕、双语第二行、关键词换色放大、逐字高亮动画模拟、章节标签角标，支持点击全屏放大）；
    - 右侧「字幕设置」卡 + 「章节设置」卡（总开关、字体下拉 + `/api/fonts/check` 缺失提示、字重、字号滑块 + 每行字数、字色/描边 10 组预设色块 + 自定义色值、位置预设胶囊 `贴底/偏高/最高` + Y 偏移滑块、双语胶囊 `关/英/日/韩/西`、关键词高亮开关/颜色/倍率、逐字高亮开关/颜色、章节标签开/关、章节卡开/关）。
  - **编辑器模式（`mode="editor"`）**：
    - 紧凑单栏面板，嵌入编辑器右侧/抽屉「字幕设置」视图，修改直接同步 `timelineStore` 并在主监视器实时可见；
    - 每个可惰性生成项旁展示状态胶囊：`已就绪（切换零消耗）` / `未生成（打开将实时生成）` / `生成中…`；
    - 首次开启未生成项时调用 `projectSubtitlesApi.ensureFeature` 并锁定该开关防重入；完成后更新 `timelineStore` 并提示「已生成并永久保存，后续开关无需重算」；提供「重新生成」二次确认入口。
- **修改** `src/features/agent/ReviewPanel.tsx`
  - 在规划书审阅视图接入「字幕与章节设置」分区（渲染 `<SubtitleChapterSettingsPanel mode="plan" />`），保存时调用 `PATCH /api/requirements/{sid}/plan/subtitle-chapter`。

### S3-FE-3 · 编辑器 Canvas 实时预览引擎升级
- **修改** `src/features/preview/captionLayout.ts` & `src/features/preview/PreviewPanel.tsx`（或对应合成函数）
  - 尊重 `timeline.subtitle_config.enabled === false`：立即隐藏字幕绘制；
  - 渲染扩展：
    - `position`（`bottom / high / top`）+ `offset_y_px` 精确坐标计算（与 ASS `Alignment/MarginV` 对齐）；
    - `font_weight` + `stroke_color`（含 rgba）+ `stroke_width` + 按 `max_chars_per_line` 自动折行；
    - **双语第二行**：读取 `clip.metadata.bilingual[bilingual_lang]`，以 `font_size * bilingual_font_scale` 紧贴主行下方/上方居中绘制；
    - **关键词高亮**：分段测量文本宽度，命中的 `metadata.keywords` 区间按 `keyword_color` 与 `keyword_scale` 局部放大变色绘制；
    - **逐字高亮**：根据当前播放头 `currentTime - clip.start_sec` 与 `metadata.words`，已念到的字用 `word_highlight_color`、未念到的字用 `word_dim_opacity` 渲染；
    - **章节标签 & 章节卡**：播放头落入 `chapter_config.chapters` 时在左上/右上绘制章节角标；落入章节起始 `card_duration_sec` 且 `chapter_card_enabled=true` 时绘制章节卡叠层；
  - 严守不变量 #22（纯 Canvas 安全渲染，零 `mg_html` / 外部脚本执行）与 60Hz 预览性能。

---

## S4 · 编辑器字幕批量精修工作台与孤立调试页退场（`Clipweight_Client`）

### S4-FE-1 · 纯函数批量引擎与样式剪贴板
- **新建** `src/features/subtitles/batchOps.ts`（纯函数 + 100% 单测覆盖）
  - `findReplaceCaptions(clips, { find, replace, regex, caseSensitive, includeBilingual, scopeIds })` → `{ matches, updatedClips, hitCount }`（200 条字幕耗时 `< 10ms`）；
  - `computeMixedCaptionStyle(clips)` → 逐属性计算共同值或 `'MIXED'`；
  - `mergeAdjacentCaptions(clips, ids)`、`shiftCaptionsTime(clips, ids, deltaMs)`；
- **修改** `src/features/properties/clipAttributeClipboard.ts` & `src/features/properties/sections/BatchEditSection.tsx`
  - 剪贴板补齐 `font / font_weight / font_size / font_color / stroke_width / stroke_color / shadow_* / text_align` 复制与批量粘贴；
  - `BatchEditSection` 多选 `caption/text` 时呈现完整批量字幕样式区（支持 `Mixed` 占位、「应用到整条字幕轨」、「恢复跟随全局设置」，单步入撤销栈）。

### S4-FE-2 · 编辑器「字幕工作台」（`SubtitleStudioPanel`）
- **新建** `src/features/subtitles/SubtitleStudioPanel.tsx`（拆分子组件保持单文件精炼）：
  - **顶栏工具条**（均走 `useSubtitleCapabilities()` 能力门禁 + `<Slot name="subtitle.toolbar" />`）：
    1. **导入 / 导出**：本地上传 `.srt/.vtt/.ass/.json`（替换/追加）与导出弹窗（SRT/VTT/ASS/JSON + 双语/带样式选项）；
    2. **错字校对**：调用 `/subtitles/proofread` 展示红绿 Diff 勾选弹窗，一键应用并入撤销栈；
    3. **批量改样式**：快捷打开批量样式条或一键「选中全轨字幕」；
    4. **查找与替换**：内置展开式查找替换条（普通/正则、大小写、含双语、命中数预览、单步替换/全部替换）；
    5. **重新对齐**：调用 `/subtitles/realign`，展示对齐漂移修复提示；
    6. **按标点重切**：弹窗设 `max_chars_per_line` 与标点模式，预览句数变化后写回；
    7. **合并短句 / 整体时间平移（`±ms`）**；
    8. **切换「全局字幕与章节设置」抽屉/分栏**（直达 `<SubtitleChapterSettingsPanel mode="editor" />`）。
  - **主体表格**：使用 `@tanstack/react-virtual` 虚拟滚动渲染（序号、入出点、时长、字数、主字幕行内编辑、双语行内编辑、关键词微标），点击行自动 seek 播放头并同步选中时间轴片段，`Tab / Enter` 连续校对。
- **修改** `src/layouts/EditorLayout.tsx`（& 底部/侧边工作台入口）
  - 在编辑器顶栏/底栏新增一键唤起「字幕工作台」按钮（同时在属性面板选中字幕轨时提供「打开字幕设置与批量精修」快捷入口）。

### S4-FE-3 · 孤立调试页退场与 i18n 全量对齐
- **修改** `src/layouts/SettingsLayout.tsx`
  - 默认隐藏 `字幕与转写工具`（`/settings/subtitle-tools`）导航入口，仅在开启「开发者模式」时显示。
- **修改** `src/pages/admin/SubtitleToolsPage.tsx`
  - 顶部新增迁移引导横幅，说明字幕能力已全面融入创作规划书与编辑器字幕工作台，并提供返回项目/编辑器快捷入口。
- **修改** `src/locales/zh.json` & `src/locales/en.json`
  - 同步补齐全部新增 UI 文案，确保 `npm run check:i18n` 100% 零缺漏。
- **S3 + S4 前端单测**：
  - `src/features/subtitles/batchOps.test.ts`（含 200 条字幕 `< 100ms` 性能基准 + 正则替换 + `Mixed` 计算 + 撤销回滚）
  - `src/features/subtitles/SubtitleChapterSettingsPanel.test.tsx`（惰性生成状态显示、开关缓存复用、二次确认重生成）
  - `src/features/subtitles/SubtitleStudioPanel.test.tsx`（导入/导出、错字校对、查找替换、重新对齐、按标点重切与能力缺失 503 引导）
  - `src/features/preview/captionLayout.test.ts`（扩展覆盖 `position=bottom/high/top` + `offset_y_px` + 双语行高 + 关键词/逐字高亮计算）

---

## 全局验收门禁命令

- **后端（`J:\Clipwright`）**：
  - `python -m pytest tests/test_subtitle_production_s1.py tests/test_subtitle_production_s2.py tests/test_agent_image_generate_access.py tests/test_m3_removals.py -q`
  - `python -m ruff check --select E9,F63,F7,F82 clipwright/ plugins/subtitle_builtin/ plugins/subtitle_align/ plugins/subtitle_translate/ tests/test_subtitle_production_*.py`
- **前端（`J:\Clipweight-Client`）**：
  - `npm run typecheck`
  - `npm run check:i18n`
  - `npx vitest run src/features/subtitles/ src/features/preview/captionLayout.test.ts src/pages/editor/useEditorAiBadge.perf.test.tsx`
  - `npm run build`

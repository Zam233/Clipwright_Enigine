# ClipWright 全链路字幕与章节生产系统 PRD

- **文档版本**：v1.0
- **编写日期**：2026-12-10
- **目标分支**：`feat/zam_subtitle_production`（后端 `Clipwright_Enigine` & 前端 `Clipweight_Client` 双仓同步，切出自 `ref/zam_harness_engine_refined`）
- **关联规划项**：Future Plan `#1`（字幕插件化深化）、`#8`（编辑器字幕批量编辑样式与文字）、`#16`（规划书字幕与章节可视化设置）
- **参考原型**：《创作规划书 · 字幕与章节设置》设计参考图（左侧实时预览画布 + 右侧字幕/双语/关键词/逐字高亮/章节控制区）

---

## 1. 背景、痛点与产品定位

### 1.1 现状问题（为什么必须重构）
1. **入口错位**：当前 `/settings/subtitle-tools`（`SubtitleToolsPage.tsx`）是早期前后端联调留下的**裸 API 控制台**，要求用户手动填写服务器音频路径或粘贴 clips JSON，完全游离于视频生产工作流之外。
2. **引擎能力缺失**：当前后端 `Timeline` / `ProductionPlan` 与 `plugins/subtitle_builtin/ass_style.py` 仅支持基础字体、字号、字色、描边与简单底距，**不支持**：
   - 字幕总开关（非破坏性开/关）
   - 字重（`font_weight`）、每行最大字数（`max_chars_per_line`）、位置预设（贴底 / 偏高 / 最高）与精确 Y 偏移（`offset_y_px`）
   - 双语字幕（多语种切换与按语种缓存）
   - 关键词高亮（LLM 语义标词 + 换色 + 放大）
   - 逐字高亮（基于词级时间戳的卡拉 OK 逐字点亮）
   - 章节标签（角标）与章节卡（章节起始卡）
3. **编辑器前端生产力缺失**：当前编辑器仅支持单条字幕逐一修改文本和基础样式，**不支持**：
   - 编辑器内实时调整全局字幕与章节设置（含按需惰性调用 LLM 生成并永久留存）
   - 字幕导入/导出（绑定当前项目上下文）、错字校对、批量改样式、查找替换、重新对齐、按标点重切
4. **主 Agent 缺少字幕精修抓手**：主 Agent 尚无统一的高表达力字幕编辑工具，用户无法通过自然语言让副驾驶直接调整字幕开关、样式、双语、关键词高亮、纠错、断句或章节设置。

### 1.2 核心产品定位（唯一主线）
> **字幕与转写必须无感融入「视频生产闭环」，绝不作为脱离项目的独立工具页存在。**

```mermaid
flowchart LR
    A["1. 创作入口\n上传口播/视频自动转写对齐"] --> B["2. 创作规划书\n所见即所得定字幕与章节总纲\n(关则零成本不生成)"]
    B --> C["3. 编辑器生产与精修\n全局设置(惰性LLM生成+永久留存)\n+ 批量字幕工作台 + 主Agent工具"]
    C --> D["4. 成片渲染与导出\nASS/双语/关键词/逐字/章节\n预览与成片一致"]
```

- **清理孤立调试页**：`/settings/subtitle-tools` 从创作者主设置导航移出（仅开发者模式可见，保留直链并在顶部引导前往编辑器字幕工作台）。
- **严守插件化边界（不变量 #11/#12/#19 + `supported_agents` 反向声明）**：
  - **Engine 层**负责：中立数据模型（`SubtitleProductionConfig` / `ChapterProductionConfig` / `Caption` 扩展元数据）、惰性生成与永久留存状态机、主 Agent 字幕编辑工具、时间线事务与渲染钩子；
  - **Plugin 层**负责：具体转写（`subtitle_transcribe`）、对轴与错字校对（`subtitle_align` / `subtitle_proofread`）、断句（`subtitle_segment`）、多语种翻译（`subtitle_translate`）、关键词语义标注（`subtitle_keyword_highlight`）、样式与 ASS 烧录（`subtitle_style`）、格式编解码（`subtitle_import` / `subtitle_export`），所有插件工具在插件侧通过 `BaseTool.supported_agents` 声明适用 Agent。

---

## 2. 统一数据契约（Engine Schema 补齐）

### 2.1 全局字幕配置：`SubtitleProductionConfig`
挂载于 `ProductionPlan.subtitle_config`（规划书阶段）与 `Timeline.subtitle_config`（编辑器与渲染权威源，老工程缺失时按向后兼容默认值补齐）：

| 字段 | 类型 | 默认值 | 说明 |
|---|---|---|---|
| `enabled` | `bool` | `True` | 字幕总开关；关闭时隐藏预览且成片不烧录，**保留全部已生成字幕与样式设置** |
| `font_family` | `str` | `"Noto Sans SC"` | 字体名（联动 `/api/fonts/check` 本机检测与回退提示） |
| `font_weight` | `int` | `700` | 字重（`400` / `500` / `600` / `700` / `800`，缺失多字重字体时自动回退可用字重） |
| `font_size` | `int` | `60` | 基准字号（1080p 下 px，范围 `20–120`；竖屏按短边比例自适应） |
| `max_chars_per_line` | `int` | `18` | 每行最大字数上限（`8–36`，用于自动折行与按标点重切） |
| `font_color` | `str` | `"#FFFFFF"` | 主字色（hex） |
| `stroke_color` | `str` | `"rgba(14, 20, 16, 0.9)"` | 描边色（支持 hex 与 `rgba(...)`） |
| `stroke_width` | `float` | `2.0` | 描边宽度 px（`0–10`） |
| `position` | `"bottom" \| "high" \| "top"` | `"bottom"` | 位置预设：`bottom`（贴底 / 版式默认）、`high`（偏高）、`top`（最高） |
| `offset_y_px` | `int` | `0` | 垂直精细偏移（`-300..+300` px，正值向下、负值向上） |
| `bilingual_lang` | `"off" \| "en" \| "ja" \| "ko" \| "es"` | `"off"` | 双语字幕目标语种；`"off"` 表示中文单语 |
| `bilingual_font_scale` | `float` | `0.72` | 双语副字幕相对主字号的缩放比（`0.5–1.0`） |
| `keyword_highlight` | `bool` | `False` | 关键词高亮总开关（开启后由 LLM 语义标出关键词换色/放大） |
| `keyword_color` | `str` | `"#FACC15"` | 关键词高亮色（hex） |
| `keyword_scale` | `float` | `1.15` | 关键词放大倍率（`1.0–1.5`） |
| `word_highlight` | `bool` | `False` | 逐字高亮开关（未念到的字偏淡，念到的字实时点亮） |
| `word_highlight_color` | `str` | `"#4ADE80"` | 逐字高亮已读颜色（hex） |
| `word_dim_opacity` | `float` | `0.55` | 逐字高亮未读透明度（`0.2–0.9`） |

### 2.2 章节配置：`ChapterProductionConfig`
挂载于 `ProductionPlan.chapter_config` 与 `Timeline.chapter_config`：

| 字段 | 类型 | 默认值 | 说明 |
|---|---|---|---|
| `chapter_tag_enabled` | `bool` | `False` | 章节标签开关（画面左上/右上角标持续展示当前章节名，实时反映在预览与成片） |
| `chapter_card_enabled` | `bool` | `True` | 章节卡开关（每个新章节第一幕开头展示一张章节过渡卡） |
| `chapter_tag_position` | `"top_left" \| "top_right"` | `"top_left"` | 章节标签位置 |
| `chapters` | `list[ChapterItem]` | `[]` | 章节列表：`{id, scene_id, index, title, start_sec, end_sec, card_duration_sec}` |

### 2.3 字幕片段扩展元数据（`Clip.kind == "caption"`）
在现有 `Clip.metadata` 内规范化以下持久字段（严格向后兼容，不破坏旧工程读取）：

```json
{
  "source_text_hash": "sha256前12位（用于增量脏检测）",
  "words": [
    { "word": "很多", "start_sec": 0.0, "end_sec": 0.36 },
    { "word": "人", "start_sec": 0.36, "end_sec": 0.52 }
  ],
  "bilingual": {
    "en": "Many people first encountered Minecraft through PCL.",
    "ja": "多くの人が最初にMinecraftに触れたのはPCLからでした。"
  },
  "bilingual_hashes": {
    "en": "sha256前12位",
    "ja": "sha256前12位"
  },
  "keywords": [
    { "text": "Minecraft", "start": 7, "end": 16 }
  ],
  "keywords_hash": "sha256前12位",
  "style_overrides": {}
}
```

### 2.4 生成状态账本：`Timeline.subtitle_feature_state`
在 `Timeline` 顶层（或项目元数据）持久化各惰性特性的生成状态，供前后端与主 Agent 准确判断「未生成 / 生成中 / 已留存」：

```json
{
  "subtitles": { "status": "ready", "generated_at": "...", "count": 48 },
  "bilingual": {
    "en": { "status": "ready", "generated_at": "...", "count": 48 },
    "ja": { "status": "not_generated" }
  },
  "keyword_highlight": { "status": "ready", "generated_at": "...", "count": 48 },
  "word_highlight": { "status": "ready", "generated_at": "...", "source": "stt_words" },
  "chapters": { "status": "ready", "generated_at": "...", "count": 5 }
}
```

---

## 3. 核心业务规则：惰性按需生成与永久留存状态机

本节为**不可妥协的核心产品不变量**，适用于 `enabled（字幕）`、`bilingual_lang（双语）`、`keyword_highlight（关键词高亮）`、`word_highlight（逐字高亮）`、`chapter_tag / chapter_card（章节）` 全部特性：

```mermaid
stateDiagram-v2
    [*] --> PlanOff: 规划书关闭该项
    [*] --> PlanOn: 规划书开启该项

    PlanOff --> NotGenerated: 生产阶段跳过\n(0 LLM/插件开销)
    PlanOn --> ReadyVisible: 生产阶段生成并永久落盘

    NotGenerated --> Generating: 编辑器内首次开启开关\n(实时调用 LLM/插件)
    Generating --> ReadyVisible: 生成完成并永久留存\n(预览与导出立即生效)
    Generating --> NotGenerated: 生成失败/能力缺失\n(回滚开关并提示原因)

    ReadyVisible --> ReadyHidden: 编辑器关闭开关\n(数据永久留存, 绝不删除)
    ReadyHidden --> ReadyVisible: 编辑器再次开启\n(命中缓存秒开, 0 次二次生成)
    ReadyVisible --> IncrementalSync: 仅用户修改了部分原文\n(仅对脏条目增量补齐)
    IncrementalSync --> ReadyVisible: 更新脏条目并落盘
```

### 五条硬规则
1. **规划书关闭 = 生产零生成**：如果在规划书阶段关闭了字幕、双语或关键词高亮，执行生产管线时**严禁**触发对应的转写/断句/翻译/关键词标注调用，不花冤枉钱、不拖慢出片速度。
2. **编辑器开启未生成项 = 实时按需生成 + 永久留存**：
   - 在编辑器打开「字幕」且当前无字幕片段时 → 自动基于项目配音/文稿调用转写对齐或断句生成字幕轨并持久化；
   - 在编辑器开启「双语（某语种）」且该语种未生成时 → 实时调用 `subtitle_translate`（LLM/插件）批量生成该语种译文，写入每条字幕的 `metadata.bilingual[lang]` 并持久化；
   - 在编辑器开启「关键词高亮」且未标注时 → 实时调用 `subtitle_keyword_highlight`（LLM）批量标注重点词区间，写入 `metadata.keywords` 并持久化；
   - 在编辑器开启「逐字高亮」且缺少 `metadata.words` 时 → 实时调用 `subtitle_align` 获取词级时间戳（无音频时按字符权重平滑估算兜底并标注来源），写入 `metadata.words` 并持久化；
   - 在编辑器开启「章节标签/章节卡」且尚未生成章节结构时 → 基于规划书/场景/字幕结构生成 `chapters[]`（及章节卡）并持久化。
3. **已生成项关闭 = 仅隐藏，绝不销毁**：无论数据是在规划书阶段还是在编辑器阶段生成，关闭开关仅修改配置位（`enabled=False` / `bilingual_lang="off"` / `keyword_highlight=False` / `word_highlight=False`），**所有字幕片段、各语种译文、关键词标注、词级时间戳与章节数据永久保留在项目文件中**。
4. **关闭后再打开 = 零二次生成**：再次打开开关时，检查 `source_text_hash` 与目标特征缓存 hash：
   - 全部匹配 → **0 次 LLM 调用**，毫秒级恢复显示；
   - 若关闭期间用户改过其中 K 条字幕正文 → **仅对那 K 条脏条目做增量 LLM 补齐**，其余未改条目直接复用；
   - 仅当用户主动点击「重新生成」按钮（`force=True`）时，才允许全轨重新生成覆盖。
5. **多语种独立留存**：双语按语种分桶存储（`bilingual["en"]`、`bilingual["ja"]` …）。切换 `en → off → en` 零生成；切换 `en → ja` 实时生成 `ja` 并同时保留 `en`，切回 `en` 同样零生成。

---

## 4. 后端能力与渲染管线补齐（Engine + Plugins）

### 4.1 字幕烧录与样式引擎升级（`plugins/subtitle_builtin/ass_style.py` + `services/render.py`）
- **总开关尊重**：`subtitle_config.enabled == False` 时，`render.py` 完全跳过字幕滤镜与 ASS 烧录。
- **完整 ASS 样式映射**：
  - `font_family` + `font_weight >= 600` → ASS `Bold=-1`（并经 `fontconfig` 校验字重回退）；
  - `font_size` + `max_chars_per_line` → 超宽行按中英文标点/空格智能折行（`\N`）；
  - `font_color` + `stroke_color`（含 alpha 解析到 ASS `&HAABBGGRR`）+ `stroke_width`；
  - `position` + `offset_y_px`：`bottom`（Alignment=2, 基准 MarginV=48）、`high`（Alignment=2, 基准 MarginV=200）、`top`（Alignment=8, 基准 MarginV=64），再叠加 `offset_y_px` 并钳位至画面安全区内。
- **双语烧录**：`bilingual_lang != "off"` 时生成 `Style: Bilingual`（字号 = `round(font_size * bilingual_font_scale)`），按主字幕位置自动错开垂直间距同步输出双语 Dialogue。
- **关键词高亮烧录**：`keyword_highlight == True` 时，将 `metadata.keywords` 命中片段转为 ASS 内联样式覆写 `{\c<kw_bgr>&\fscx<pct>\fscy<pct>}词{\r}`。
- **逐字高亮烧录**：`word_highlight == True` 时，基于 `metadata.words` 生成标准卡拉 OK 渐进标签 `{\kf<cs>}字`，未读字采用 `SecondaryColour`（按 `word_dim_opacity` 设 alpha），已读字切至 `word_highlight_color`。
- **章节标签 & 章节卡渲染**：
  - `chapter_tag_enabled == True`：在 ASS 中输出 `Style: ChapterTag`（Alignment=7 或 9，圆角底色/清晰描边，按章节 `[start_sec, end_sec]` 持续展示当前章节名）；
  - `chapter_card_enabled == True`：在章节首幕起始处渲染章节过渡卡（复用当前项目视觉风格配色与字体，关闭开关时跳过渲染但不删除章节元数据）。

### 4.2 插件能力补齐（严格在插件侧声明 `supported_agents`）
| 语义能力 | 提供插件 | 补齐内容 | `supported_agents` |
|---|---|---|---|
| `subtitle_keyword_highlight` | `plugins/subtitle_builtin/`（或独立插件） | **新增**：批量调用 LLM 为字幕列表提取语义重点词（每条 0–2 个，返回字符起止索引 `[start, end]`，支持无 LLM 时的启发式兜底） | `("master", "edit", "audio", "scene")` |
| `subtitle_translate` | `plugins/subtitle_translate/` | **升级**：支持批量字幕数组翻译（单次/分块 LLM 调用保持上下文一致，支持 `en/ja/ko/es`），返回逐条译文映射 | `("master", "edit", "audio", "scene")` |
| `subtitle_proofread` | `plugins/subtitle_align/` | **增强**：对照原始口播文稿识别同音错字/专有名词错误，返回逐条 Diff 建议（原文本、建议文本、差异片段）供前端勾选或一键应用 | `("master", "audio", "edit", "scene")` |
| `subtitle_align` | `plugins/subtitle_align/` | **增强**：补齐词级时间戳 `words[]` 生成、单调无重叠强对轴与漂移诊断报告 | `("master", "audio", "edit", "scene")` |
| `subtitle_segment` | `plugins/subtitle_builtin/` | **增强**：支持自定义标点切分规则（强标点/全标点）与 `max_chars_per_line`，支持基于原音频/词级时间戳重算新分句的精确入出点 | `("master", "edit", "audio", "scene")` |
| `subtitle_style` | `plugins/subtitle_builtin/` | **升级**：消费完整 `SubtitleProductionConfig` + `ChapterProductionConfig` 输出完整 ASS（含双语/关键词/逐字/章节标签） | `("master", "edit", "animation", "scene")` |
| `subtitle_import` / `subtitle_export` | `plugins/subtitle_builtin/` | **增强**：支持 SRT / VTT / ASS / JSON；导出支持模式：`primary_only` / `bilingual` / `styled_ass` | `("master", "edit", "audio", "scene")` |

### 4.3 惰性生成编排服务（Engine Service）
新建 `clipwright/services/subtitle_production.py`，统一封装：
- `ensure_subtitle_feature(project_id, timeline, *, feature, lang="", force=False, script_text="", audio_path="")`：实现 §3 全部状态机逻辑、脏条目增量 diff 计算、并发锁防重入（同一项目同一 feature 并发请求合并等待，不重复烧 token）与持久化写回；
- `batch_edit_captions(timeline, operations)`：事务化执行批量改样式、查找替换（普通/正则）、时间偏移、合并短句、增删片段，确保全操作原子校验并可一次撤销；
- `apply_subtitle_config(timeline, patch)`：合并配置补丁、若开启未生成项自动串联 `ensure_subtitle_feature`。

---

## 5. 主 Agent 字幕编辑工具集（Engine Tools）

新增 4 个 **Engine 层内置工具**（`agent_callable = True`，注册进主 Agent 工具面，支持自然语言全维度调整字幕）：

1. **`subtitle_config_update`**（`permission_tier = "write_local"`，若触发 LLM 补生成则自动记入任务成本与预算闸）
   - 参数：可部分传入 `SubtitleProductionConfig` 与 `ChapterProductionConfig` 的任意字段（如 `enabled`、`font_family`、`font_weight`、`font_size`、`max_chars_per_line`、`font_color`、`stroke_color`、`stroke_width`、`position`、`offset_y_px`、`bilingual_lang`、`keyword_highlight`、`keyword_color`、`keyword_scale`、`word_highlight`、`word_highlight_color`、`chapter_tag_enabled`、`chapter_card_enabled`、`force_regenerate`）；
   - 行为：更新当前任务/项目时间线配置；若开启了尚未生成的特性，自动走 §3 惰性生成与永久留存状态机；若关闭已有特性，仅隐藏不删数据；推送时间线变更事件让编辑器实时刷新。
2. **`subtitle_batch_edit`**（`permission_tier = "write_local"`）
   - 参数：`scope`（`"all"` | `clip_ids[]` | `scene_ids[]` | `{start_sec, end_sec}`）+ 操作集合：
     - `find_replace`: `{find, replace, regex?, include_bilingual?}`
     - `style_patch`: 批量局部样式覆盖或清除覆盖
     - `shift_ms`: 整体时间戳平移（毫秒）
     - `merge_ids`: 合并指定相邻字幕片段
     - `edits`: `[{clip_id, text?, bilingual?, keywords?, start_sec?, duration_sec?, enabled?}]`
   - 行为：单次原子提交到时间线并写入历史点（前端支持一步 `Ctrl+Z` 撤销 Agent 的字幕改动）。
3. **`subtitle_pipeline_action`**（`permission_tier = "costly"`）
   - 参数：`action` ∈ `{"proofread", "realign", "resegment", "import", "export"}` + 对应参数（如 `reference_script`、`max_chars_per_line`、`split_mode`、`format`、`content`）；
   - 行为：经 `call_tool` 调度对应字幕插件语义能力执行，并把结果原子写回项目时间线或工作区文件。
4. **`chapter_manage`**（`permission_tier = "write_local"`）
   - 参数：`action` ∈ `{"list", "auto_generate", "upsert", "delete", "toggle"}`、`chapters[]`、`chapter_tag_enabled?`、`chapter_card_enabled?`；
   - 行为：管理章节划分、章节标签与章节卡。

> **对话场景示例**（全部应一次打通）：
> - “把字幕关掉，但别删掉我刚才改好的字幕” → `subtitle_config_update(enabled=False)`
> - “打开英文双语和关键词高亮，关键词用亮黄色放大 1.2 倍” → `subtitle_config_update(bilingual_lang="en", keyword_highlight=True, keyword_color="#FACC15", keyword_scale=1.2)`（首次实时生成并永久留存）
> - “把全片里所有的‘麦块’替换成‘Minecraft’，再按标点每行不超过 16 字重切一下” → `subtitle_batch_edit(find_replace=...)` + `subtitle_pipeline_action(action="resegment", max_chars_per_line=16)`
> - “帮我对照原稿把字幕里的错别字全校对一遍，然后重新对齐一下时间轴” → `subtitle_pipeline_action(action="proofread")` + `subtitle_pipeline_action(action="realign")`

---

## 6. REST API 契约

| 方法与路径 | 用途 | 关键请求 / 响应 |
|---|---|---|
| `PATCH /api/requirements/{session_id}/plan/subtitle-chapter` | 规划书阶段保存字幕与章节设置 | Body: `{subtitle_config?, chapter_config?}` → 返回更新后的权威配置（此时若关闭项不触发生成） |
| `GET /api/project/{project_id}/subtitles/config` | 读取编辑器当前字幕与章节配置 + 各特性生成状态账本 | 返回 `{subtitle_config, chapter_config, feature_state}` |
| `PATCH /api/project/{project_id}/subtitles/config` | 编辑器更新全局字幕/章节设置（样式实时落盘；开启未生成项时按 `auto_ensure=true` 触发惰性生成） | 返回 `{subtitle_config, chapter_config, feature_state, ensured_actions[], timeline?}` |
| `POST /api/project/{project_id}/subtitles/ensure-feature` | 显式触发单个惰性特性生成/增量同步/强制重生成 | Body: `{feature, lang?, force?: false}` → 返回 `{status: "cached"\|"generated"\|"incremental_updated", updated_count, total_count, feature_state, clips?}` |
| `POST /api/project/{project_id}/subtitles/batch` | 批量字幕操作（改样式 / 查找替换预览与应用 / 合并 / 时间偏移 / 批量编辑） | Body: `{dry_run?: bool, scope, ...}` → `dry_run=true` 返回命中预览，`false` 原子写回并返回更新后片段 |
| `POST /api/project/{project_id}/subtitles/proofread` | 对照项目文稿执行错字校对 | Body: `{reference_script?, apply?: false}` → 返回 `{corrections[], applied_count}` |
| `POST /api/project/{project_id}/subtitles/resegment` | 按标点与最大字数重切字幕 | Body: `{max_chars_per_line, split_mode: "punctuation"\|"sentence", apply?: false}` → 返回预览或应用结果 |
| `POST /api/project/{project_id}/subtitles/realign` | 词级时间戳重新对齐 | Body: `{audio_path?, max_scene_drift_sec?}` → 返回对齐后片段与漂移报告 |
| `POST /api/project/{project_id}/subtitles/import` | 导入 SRT/VTT/ASS/JSON 到当前项目字幕轨 | Body: `{content, format?: "auto", mode: "replace"\|"append"}` → 返回写入片段列表 |
| `POST /api/project/{project_id}/subtitles/export` | 从当前项目字幕轨导出 SRT/VTT/ASS/JSON | Body: `{format, include_bilingual?: bool, styled?: bool}` → 返回文件内容与建议文件名 |

> 能力缺失契约：当底层插件被禁用/卸载导致对应能力不存在时，接口统一返回 `HTTP 503` + `{code: "capability_missing", capability, hint}`，前端使用 `extractApiErrorMessage` 渲染可读引导与 `/plugins` 跳转。

---

## 7. 前端完整交互设计（规划书 + 编辑器双端闭环）

### 7.1 共用组件：`<SubtitleChapterSettingsPanel />`（对齐参考图三）
规划书审阅页与编辑器「字幕与章节」面板共用同一核心配置组件（通过 `mode: 'plan' | 'editor'` 区分左侧是否自带样张预览以及开启未生成项时是否触发实时 LLM 生成）：

1. **规划书模式（`mode="plan"`，嵌入 `ReviewPanel`）**：
   - **左栏（实时效果预览画布）**：16:9 实时预览画布叠加当前视觉风格背景，动态渲染样例字幕（含主文、双语副文、关键词换色放大、逐字高亮模拟进度、章节标签角标），点击支持大图预览；
   - **右栏上卡（字幕设置）**：
     - 顶部总开关：「开启 / 关闭字幕」+ 清晰说明「已关闭：成片里不出字幕，下方设置保留，打开即用」；
     - **字体区**：字体下拉（自动检测本机可用性，缺字标回退提示）、字重选择（单字重字体友好提示「这个字体只有一种字重」）、字号滑块（实时显示 `60px · 每行 ≤18 字`）；
     - **颜色区**：字色与描边色各提供 8–10 个快捷预设色块 + 自定义颜色选择器与 hex/rgba 输入框（含 WCAG 对比度检查）；
     - **位置与双语区**：位置胶囊（`贴底（版式默认）` / `偏高` / `最高`）+ Y 偏移滑块（`-300px..+300px`）；双语胶囊（`关（中文单语）` / `英文` / `日文` / `韩文` / `西班牙文`）；
     - **关键词高亮区**：总开关（「关键词换色/放大，开了之后成片会出高亮，由 Agent 进行语义标词」）+ 关键词高亮色 + 放大倍率；
     - **逐字高亮区**：总开关（「没念到的字偏淡，念到亮起」）+ 逐字高亮色；
   - **右栏下卡（章节设置）**：
     - `章节标签`（`关 / 开`）：开启后实时在预览画布角落展示章节标签；
     - `章节卡`（`关 / 开`）：每个新章节第一幕开头插入章节过渡卡。
2. **编辑器模式（`mode="editor"`，嵌入编辑器专属「字幕」Tab / 面板）**：
   - 控件与规划书 1:1 完全对齐，修改即刻反映在编辑器主监视器画布；
   - **惰性生成反馈态**：
     - 每个可惰性生成的开关旁显示状态微标：`已就绪（点击即切，0 消耗）` / `未生成（打开将调用 AI 实时生成）` / `生成中…`；
     - 开启未生成项时弹出紧凑进度条，生成完成写入 `timelineStore`（并永久落盘），随后反复开关均秒级生效；
     - 针对已生成项提供次要「重新生成」图标按钮（带二次确认，避免误触发重复费用）。

### 7.2 编辑器实时预览画布升级（`captionLayout.ts` + 预览合成器）
- 严守不变量 #22（纯 Canvas 安全合成、绝对播放头时钟、不执行原始 HTML）；
- 当 `subtitle_config.enabled === false` 时隐藏所有字幕渲染；
- 完整渲染：字重、描边（支持 rgba）、位置预设 + `offset_y_px`、自动折行、双语第二行（缩小字号且防与主行重叠）、关键词内联变色与微放大、逐字高亮随播放头 `currentTime` 实时点亮已读字；
- 章节标签（`chapter_tag_enabled`）随播放头落入章节区间动态切换角落标签文字；章节卡（`chapter_card_enabled`）在章节起始处呈现过渡卡预览。

### 7.3 编辑器「字幕批量精修工作台」（`SubtitleStudioPanel`）
作为编辑器底部/侧栏可展开的专业字幕工作台（与时间轴双向联动选中 + 点击行跳转播放头），一次补齐前端全部 6 项缺失能力：

1. **导入 / 导出（Import / Export）**：
   - 顶栏「导入字幕」（本地选择 `.srt / .vtt / .ass / .json` 文件，选择「替换当前字幕轨」或「追加到末尾」）与「导出字幕」（弹窗选格式 `SRT / VTT / ASS / JSON` 及「含双语 / 带样式 ASS」一键下载）。
2. **错字校对（Proofread）**：
   - 点击「错字校对」→ 自动拉取项目原稿（或允许用户临时粘贴参考稿）调用 `/subtitles/proofread` → 弹出对照审阅列表（标红错字 → 标绿建议修正），支持逐条勾选或「一键全部应用」（单步入 `historyStore`，可 `Ctrl+Z` 整体撤销）。
3. **批量改样式（Batch Style）**：
   - 升级 `BatchEditSection.tsx` + 工作台批量工具条：多选 `caption` 片段或点击「选中全轨字幕」时支持批量修改字体/字重/字号/字色/描边/阴影/位置（不同值显示 `Mixed` 占位）；
   - 提供「应用到整条字幕轨」、「恢复跟随全局字幕设置」、以及 `clipAttributeClipboard.ts` 的「复制字幕样式 → 批量粘贴样式」；单次写入撤销栈。
4. **查找与批量替换（Find & Replace）**：
   - 工作台内置查找替换栏：支持普通文本 / 正则表达式（`.*`）、大小写敏感、作用域（全轨 / 选中范围 / 含双语译文）；实时高亮命中条数与上下文，支持「替换下一处」与「全部替换」（单步 `Ctrl+Z` 回滚）。
5. **重新对齐（Re-align）**：
   - 一键调用 `/subtitles/realign` 基于项目配音执行词级强对轴，完成后高亮展示修正条数与最大漂移改善值，并刷新时间轴字幕入出点与 `words[]`。
6. **按标点重切（Re-segment）**：
   - 点击「按标点重切」弹窗配置每行最大字数（默认联动全局 `max_chars_per_line`）与切分模式（全标点 / 句末标点），预览重切前后句数变化，确认后写回时间轴（单步撤销）。
7. **高性能表格与快捷整理**：
   - 基于 `@tanstack/react-virtual` 虚拟滚动展示全部字幕（序号、入点/出点、时长、字数、主字幕行内编辑、双语副文行内编辑、关键词微标），支持 `Tab / Enter` 连续校对、合并相邻短句、全体时间整体平移（`±ms`）。
   - 工具栏预留 `<Slot name="subtitle.toolbar" />`，允许第三方字幕插件按能力注入扩展动作。

### 7.4 孤立调试页退场
- `SettingsLayout` 导航栏隐藏 `字幕与转写工具`（`/settings/subtitle-tools`），仅当设置中开启「开发者调试模式」时展示；
- 直接访问 `/settings/subtitle-tools` 时在页顶显示醒目提示条，引导创作者使用「规划书字幕设置」与「编辑器字幕工作台」。

---

## 8. 分阶段实施路线与验收标准

| 阶段 | 核心交付 | 必过验收标准 |
|---|---|---|
| **S1 · 后端契约、状态机与烧录渲染** | `SubtitleProductionConfig` / `ChapterProductionConfig` Schema；`subtitle_production.py` 惰性生成与永久留存状态机；`subtitle_builtin` ASS 升级（双语/关键词/逐字/位置偏移/章节标签）与 `render.py` 联动 | 单测覆盖：规划书关闭→0 次生成；编辑器开启→实时生成落盘；关再开→0 次二次生成；改 1 条原文→仅增量重算 1 条；多语种切换互不覆盖；ASS 导出含 `\kf` / 关键词覆写 / `Style: Bilingual` / `Style: ChapterTag` |
| **S2 · 插件能力、REST API 与主 Agent 工具** | `subtitle_keyword_highlight` 插件能力、`subtitle_translate` / `subtitle_align` / `subtitle_builtin` 增强；10 条项目级字幕 REST API；主 Agent 4 个引擎工具（`subtitle_config_update` / `subtitle_batch_edit` / `subtitle_pipeline_action` / `chapter_manage`） | `pytest` 全绿；`ruff` 0 错；禁用字幕插件时接口返回 503 `capability_missing` 不崩盘；主 Agent 单测可完整执行开关/样式/双语/替换/校对/重切/章节操作 |
| **S3 · 前端共用配置面板与画布实时预览** | `<SubtitleChapterSettingsPanel />` 接入规划书 `ReviewPanel` 与编辑器「字幕」面板；惰性生成进度反馈与缓存命中态；Canvas 预览器支持双语/关键词/逐字/位置偏移/章节标签与章节卡 | `typecheck` 0 错；`check:i18n` 100% 中英对齐；规划书与编辑器切换开关实测遵守「关则不生、开则生成并留存、再开秒切」 |
| **S4 · 编辑器字幕批量精修工作台与调试页收口** | `SubtitleStudioPanel`（导入/导出、错字校对 Diff、批量改样式 + `Mixed` + 剪贴板、正则查找替换、重新对齐、按标点重切、虚拟滚动）；收起 `/settings/subtitle-tools` | 200 条字幕下批量改样式与正则替换响应 `< 100ms` 且支持单次 `Ctrl+Z` 完整回滚；`useEditorAiBadge.perf.test.tsx` 保持 0 额外重绘；`npm run build` 全绿 |

# Clipwright 类型系统 × Persona 系统六元化重构 Coding Plan

> **日期**：2026-12-21  
> **工作分支**：双仓 `ref/zam_refined_persona_and_video_type`  
> **基线提交**：后端 `J:\Clipwright` (`origin/main @ 2deefe5`) · 前端 `J:\Clipweight-Client` (`origin/master @ d682084`)  
> **上位文档**：
> - Plan：[type-and-persona-paradigm-redesign-plan-2026-12-21.md](type-and-persona-paradigm-redesign-plan-2026-12-21.md)
> - PRD：[type-and-persona-redesign-prd-2026-12-21.md](type-and-persona-redesign-prd-2026-12-21.md)

---

## 0. 执行总览与里程碑依赖

```mermaid
flowchart LR
    M1B["M1-BE: 六元 Schema + Skill/Theme 仓库 + BlueprintResolver + 只读工具 + 迁移器"] --> M1F["M1-FE: creativeBundle 类型 + API + SixElementBundleEditor"]
    M1B --> M2B["M2-BE: 12 官方类型六元升级 + type_maker(含 fork) + runtime"]
    M1F --> M2F["M2-FE: TypesPage / TypeCatalog / TypeMaker / TypeDetail 重构"]
    M2B --> M2F
    M1B --> M3B["M3-BE: PersonaManifest v2 + api/persona + BlueprintResolver 运行时全链路注入"]
    M1F --> M3F["M3-FE: PersonaPage / ManualCreate / Detail(含叠加预览) + /create 轻选芯片"]
    M2B --> M3B
    M3B --> M3F
    M2B --> M4B["M4-BE: 共享 creative_bundle_forge + TypeForge & ChatForge 统一产出六元与 SKILL.md"]
    M3B --> M4B
    M2F --> M4F["M4-FE: TypeForgePage & PersonaForgePage 双栏协同工坊 + i18n + 双主题 E2E"]
    M3F --> M4F
    M4B --> M4F
```

### 全局硬红线（每个 Milestone 提交前必须自检）
1. **`TIER_MAP == {}`**（不变量 #11/#12）：新增工具自声明 `capability` / `permission_tier="read"` / `dry_run_capable=True`，严禁往 `capability_matrix.TIER_MAP` 填任何条目；`CreativeBundle.capabilities` 只写语义能力名，绝不写工具类名。
2. **渲染安全边界**（不变量 #13）：前端所有展示的 Skill / Theme / Type / Persona / API 字段一律经 `asText()` / `textList()` 渲染。
3. **CSS 主题安全边界**（不变量 #22）：后端 `visual_theme_store` 对 `css_scoped` 强制静态白名单拦截（禁 `@import`、`javascript:`、`expression(`、`url(http`、`url(https`、`<script`）；前端预览只绑定受控 CSS 自定义属性 `--cw-*`，禁止 `dangerouslySetInnerHTML`。
4. **Prompt 唯一权威源**（不变量 #23）：基础提示词统一放 `clipwright/prompts/`，分层顺序 `prompts.py < VideoType < Persona < Skill < 插件`。
5. **非破坏性兼容**：旧 `shot_params` / `ParameterLayer` 在内存反序列化与废弃兼容壳里自动迁移，存量 5000+ 测试不得大面积回归；`/create` 保持发送前零后端请求与 `<Slot name="create.dub" />` 契约不动。
6. **工作区隔离**：绝不暂存或删除前端仓中已有的 3 个历史未跟踪文件（`docs/Clipwright-项目评估报告-2026-11-21.{docx,md}`、`image-prompt.md`）。

---

## M1 · 统一六元组合底座（CreativeSkill + VisualStyleTheme + CreativeBundle + BlueprintResolver）

### M1-BE（后端：`J:\Clipwright`）

| 序号 | 动作 | 文件路径 | 核心实现要点 |
|---|---|---|---|
| **B1.1** | `[NEW]` | `clipwright/schema/creative_skill.py` | 定义 `CreativeSkill`（`id / name / summary / tags / scope / trigger_when / required_capabilities / playbook_md / anti_patterns / examples / source / references`）、`CreativeSkillSummary`、`CreativeSkillCreateRequest`、`CreativeSkillUpdateRequest`；`id` 正则校验 `^[a-z0-9][a-z0-9_-]{1,63}$`。 |
| **B1.2** | `[NEW]` | `clipwright/schema/visual_theme.py` | 定义 `VisualStyleTheme`（`id / name / description / aspect_defaults / tokens / css_scoped / preview_swatches / source`）、`VisualThemeCreateRequest`；内置 `validate_visual_theme_css(css_scoped, tokens)` 静态安全校验器（拦截 `@import`、`expression(`、`javascript:`、外链 `url(http/https)`、`<script`、非法 token 键名）。 |
| **B1.3** | `[NEW]` | `clipwright/schema/creative_bundle.py` | 定义核心六元模型：`CapabilityPrefs(preferred, required, disabled)`、`AnimationStyleGuide(genre, visual_metaphors, motion_temperament, forbidden_effects)`、`CreativeBundle(capabilities, skills, media_sources, visual_theme_id, animation_style, prompts: PromptBundle)`、`BlueprintProvenance`、`EffectiveCreativeBlueprint`；提供 `migrate_legacy_type_to_bundle(raw: dict) -> CreativeBundle` 与 `migrate_legacy_persona_to_bundle(legacy_param: dict, legacy_prompt: dict) -> tuple[CreativeBundle, dict]` 无损迁移器。 |
| **B1.4** | `[NEW]` | `clipwright/creative_skills/<skill_id>/SKILL.md`（8 套内置） | 按标准 `YAML Frontmatter + Markdown 正文` 落地首期 8 个高含金量专家 Skill：<br>1. `knowledge_abroll_pacing/SKILL.md`<br>2. `data_storytelling_mg/SKILL.md`<br>3. `talking_head_tight_cut/SKILL.md`<br>4. `vibe_code_motion/SKILL.md`<br>5. `handdrawn_explainer_flow/SKILL.md`<br>6. `cinematic_chapter_framing/SKILL.md`<br>7. `review_spec_comparison/SKILL.md`<br>8. `rhythm_beat_montage/SKILL.md` |
| **B1.5** | `[NEW]` | `clipwright/services/creative_skill_store.py` | 三层查找与管理仓库：`用户自建 (data/user_skills/) > 插件贡献 > 引擎内置 (clipwright/creative_skills/)`；解析 `SKILL.md` Frontmatter + 正文 + 可选 `references/`；实现 `list_skills(scope, q)`、`get_skill(skill_id)`、`create_skill(req)`、`update_skill(skill_id, req)`（内置返回 403）、`delete_skill(skill_id)`、`ensure_forged_skills(forged_list)`（供 M4 ChatForge 原子落盘）。 |
| **B1.6** | `[NEW]` | `clipwright/services/visual_theme_store.py` | 内置 6 套 CSS 主题（`editorial_dark_gold`、`vibe_obsidian_wire`、`warm_paper_handdrawn`、`clean_studio_pop`、`cinema_amber_noir`、`tech_slate_cyan`）+ 用户自建持久化（`data/user_visual_themes/<id>.yaml`）；实现 `list_themes()`、`get_theme(theme_id)`、`create_or_update_theme(req)`（强制执行 `validate_visual_theme_css`）。 |
| **B1.7** | `[NEW]` | `clipwright/services/blueprint_resolver.py` | 实现 `BlueprintResolver.resolve(type_id, persona_id=None, user_overrides=None) -> EffectiveCreativeBlueprint`：严格执行 PRD §3.5 六元确定性合并规则与逐字段 `provenance` 溯源（`disabled` 优先于 `preferred`；`skills` Persona 在前；`media_sources` 用户 > Persona > Type；`visual_theme` 回退默认 `editorial_dark_gold`；`prompts` 按 `Type < Persona < Skill` 拼接；装配 `voice_id` / `exemplars` / `knowledge_summary`）。 |
| **B1.8** | `[NEW]` | `clipwright/tool/creative_skill_tools.py` | 新增 2 个只读 Agent 工具（继承 `BaseTool`，`permission_tier="read"`，`dry_run_capable=True`）：<br>- `ListCreativeSkillsTool`（`name="list_creative_skills"`, `capability="creative_skill_list"`）<br>- `ReadCreativeSkillTool`（`name="read_creative_skill"`, `capability="creative_skill_read"`，渐进式披露读取完整 `SKILL.md` + `references`）。 |
| **B1.9** | `[MODIFY]` | `clipwright/tool/__init__.py` | 在 `register_builtin_tools()` 注册 `ListCreativeSkillsTool()` 与 `ReadCreativeSkillTool()`。 |
| **B1.10** | `[NEW]` | `clipwright/api/creative_assets.py` | 新增路由组：<br>- `GET /api/creative-skills`、`GET /api/creative-skills/{skill_id}`、`POST /api/creative-skills`、`PUT /api/creative-skills/{skill_id}`、`DELETE /api/creative-skills/{skill_id}`<br>- `GET /api/visual-themes`、`POST /api/visual-themes`<br>- `GET /api/blueprint/preview?type_id=...&persona_id=...` |
| **B1.11** | `[MODIFY]` | `clipwright/main.py` | 引入并 `app.include_router(creative_assets_api.router)`。 |
| **B1.12** | `[NEW]` | `tests/clipwright/test_creative_bundle_foundation.py` | 覆盖：8 内置 Skill 解析 & CRUD & 内置 403；6 内置 CSS 主题 & 恶意 CSS 注入拦截；`BlueprintResolver` 全六元合并 + disabled 优先 + provenance；老 Type/Persona 无损迁移；`list_creative_skills` / `read_creative_skill` 执行与 `TIER_MAP == {}` 断言；API 路由集成测试。 |

### M1-FE（前端：`J:\Clipweight-Client`）

| 序号 | 动作 | 文件路径 | 核心实现要点 |
|---|---|---|---|
| **F1.1** | `[NEW]` | `src/types/creativeBundle.ts` | 定义前端 TS 契约：`CapabilityPrefs`、`AnimationStyleGuide`、`PromptBundleDraft`、`CreativeBundle`、`CreativeSkillSummary`、`CreativeSkillDetail`、`VisualStyleTheme`、`EffectiveCreativeBlueprint`、`ForgedSkillDraft`，提供 `EMPTY_CREATIVE_BUNDLE` 与 `normalizeCreativeBundle()` 容错归一函数。 |
| **F1.2** | `[NEW]` | `src/services/api/creativeAssets.ts` | 封装 `/api/creative-skills/*`、`/api/visual-themes`、`/api/blueprint/preview`，并复用 `GET /api/plugin/capabilities`（能力清单）与 `GET /api/material/sources`（素材库清单，对齐后端 `clipwright/api/material.py:15`）。 |
| **F1.3** | `[NEW]` | `src/features/creative-bundle/VisualThemePicker.tsx` | CSS 视觉主题卡片网格选择器：展示每个主题的 4 色块（`preview_swatches`）+ 受控 CSS 变量微缩样张预览卡 + 字体/气质说明 + 选中高亮态；零 `dangerouslySetInnerHTML`。 |
| **F1.4** | `[NEW]` | `src/features/creative-bundle/SkillPickerDrawer.tsx` | 右侧抽屉组件：支持按 `scope` 与关键词浏览、Markdown 阅读 `playbook_md`、一键勾选挂载到 `bundle.skills`，以及用户新建/编辑自定义 `SKILL.md`。 |
| **F1.5** | `[NEW]` | `src/features/creative-bundle/BundleSummaryBadges.tsx` | 紧凑摘要徽标条（供目录卡片、Persona 画廊与 `/create` 卡片复用）：展示视觉主题色点/名称 + 挂载 Skill 数 + 能力数，全部文本过 `asText()`。 |
| **F1.6** | `[NEW]` | `src/features/creative-bundle/SixElementBundleEditor.tsx` | 核心统一六元编辑器（`mode: 'type' | 'persona'`，`readOnly?: boolean`），6 个清晰分组卡片（零滑块、零裸 JSON）：<br>1. 语义能力芯片组（点击循环 `默认 → 优先 → 禁用`，缺失插件标灰提示去 `/plugins`）<br>2. Creative Skill 多选卡 + 抽屉查看/新建<br>3. 素材库多选 + 优先级排序<br>4. `VisualThemePicker` CSS 视觉主题<br>5. 动画流派单选 + 视觉隐喻标签 + 动效气质 + 禁用特效<br>6. 分组导演提示词（定位总纲 / 叙事骨架 / 反模式禁区 / 词汇口吻 / 折叠高级区）。 |
| **F1.7** | `[NEW]` | `src/features/creative-bundle/SixElementBundleEditor.test.tsx` | Vitest 单测：验证 `mode="type"` 与 `mode="persona"` 提示差异、能力三态切换、Skill 勾选、CSS 主题选中、零 `<input type="range">` 断言。 |

**M1 验收门禁**：
```powershell
cd J:\Clipwright; pytest tests/clipwright/test_creative_bundle_foundation.py -q
cd J:\Clipweight-Client; npm run typecheck; npx vitest run src/features/creative-bundle/SixElementBundleEditor.test.tsx
```

---

## M2 · 视频类型系统全链路升级（P0 #11，覆盖 12 官方类型 + 手动创建 + Fork + 详情编辑）

### M2-BE（后端：`J:\Clipwright`）

| 序号 | 动作 | 文件路径 | 核心实现要点 |
|---|---|---|---|
| **B2.1** | `[MODIFY]` | `clipwright/schema/category_spec.py` | 升级 `CategorySpec`（即 `VideoTypeSpec` 底层模型）：新增一等字段 `bundle: CreativeBundle`、`forked_from: str = ""`、`legacy_compat: dict[str, Any] = {}`；在 `model_validator(mode="before")` 中自动把老格式 `shot_params` / `persona_mapping` / `param_rules` / 顶层 `prompts` 经 `migrate_legacy_type_to_bundle()` 注入 `bundle`（同时保留老属性只读兼容访问，防历史测试断裂）。 |
| **B2.2** | `[MODIFY]` | `clipwright/category/base.py` & `clipwright/category/dynamic.py` | `BaseCategoryPlugin` 新增 `get_creative_bundle() -> CreativeBundle` 默认方法；`translate_persona()` 与 `get_shot_params()` 标记 `@deprecated` 并保留兼容兜底；`DynamicCategoryPlugin` 原生暴露 `spec.bundle`。 |
| **B2.3** | `[MODIFY]` | 8 个内置类型文件：<br>`clipwright/category/{knowledge_longform,talking_head,cinematic_story,explainer_animation,lyric_mv,digital_review,kichiku_fastcut,vlog_daily}.py` | 为每个内置类型定义专属且差异化的默认 `CreativeBundle`（各自绑定对应内置 `skills`、`visual_theme_id`、`animation_style`、`capabilities` 与导演提示词），彻底告别只有数值差异的模板。 |
| **B2.4** | `[MODIFY]` | 4 个插件类型与适配器：<br>`clipwright/plugins/category_adapter.py`<br>`plugins/{shortform,gaming,news,tutorial}_category/plugin.yaml` 及 `main.py` | `RemoteCategoryPlugin` 透传 `bundle` 字段；为 4 个官方插件类型在各自的 `plugin.yaml` / `main.py` 补齐专属 `bundle`（如 `shortform_category` 绑 `talking_head_tight_cut` + `clean_studio_pop`、`tutorial_category` 绑 `tech_slate_cyan`、`gaming_category` 绑 `rhythm_beat_montage`、`news_category` 绑 `data_storytelling_mg` + `editorial_dark_gold`）。 |
| **B2.5** | `[MODIFY]` | `clipwright/api/type_maker.py` & `clipwright/services/type_switch.py` | - `GET /api/type-maker/list`：每项增补 `visual_theme_id`、`preview_swatches`、`skill_ids`、`capability_count`、`is_builtin`、`forked_from`；<br>- `GET /api/type-maker/{type_id}`：内置与自定义类型均统一返回完整六元 `bundle`；<br>- `POST /api/type-maker/create` & `PUT /api/type-maker/{type_id}` & `POST /api/type-maker/validate`：以 `bundle` 为主契约，校验引用 Skill/Theme 存在性与 Prompt 安全，落盘 YAML 不再写冗余 `shot_params`；<br>- **`POST /api/type-maker/{type_id}/fork` *(新增)***：校验 `new_id` 合法不重名，深拷贝完整六元 `bundle` + 元数据 + 复制封面文件（若存在），写入 `forked_from=type_id` 并落盘为可编辑用户类型，返回新类型详情；<br>- `POST /api/type-maker/{type_id}/genre-check`：升级为基于六元 `bundle`（技能、反模式、视觉主题与能力契约）的合规检查并保留旧响应结构；<br>- `services/type_switch.py`：运行时切换类型时同步调用 `BlueprintResolver.resolve(new_type_id, persona_id)` 刷新会话与黑板中的 `creative_blueprint`。 |
| **B2.6** | `[MODIFY]` | `clipwright/services/type_prompts.py`、`clipwright/services/type_spec_runtime.py`、`clipwright/tool/type_spec_tool.py`、`clipwright/animation/type_specs.py`、`clipwright/services/prompt_authority.py`、`clipwright/services/trait_collector.py` | 优先从 `bundle.prompts` / `bundle.animation_style` / `bundle.visual_theme_id` 读取类型约束，`GetTypeSpecTool` 返回结构化六元工艺摘要；`prompt_authority.py` 与 `trait_collector.py` 中基于 `avg_shot_ms`/`base_shot_ms`/`param_rules` 的强制数值钳制标记 `@deprecated` 仅用于无 `creative_blueprint` 的老任务，新蓝图模式改为输出六元来源与反模式合规诊断。 |
| **B2.7** | `[NEW/MODIFY]` | `tests/clipwright/test_type_bundle_and_fork.py` + 回归 `test_type_system.py`, `test_category_spec.py`, `test_builtin_type_specs.py`, `test_type_spec_runtime.py`, `test_type_spec_tool.py`, `test_type_switch.py` | 验证 12 个官方类型均具备非空差异化 `bundle`；验证 `POST /api/type-maker/{id}/fork`、`genre-check`、`type_switch` 刷新蓝图；验证老 YAML 兼容加载与新建零 `shot_params`。 |

### M2-FE（前端：`J:\Clipweight-Client`）

| 序号 | 动作 | 文件路径 | 核心实现要点 |
|---|---|---|---|
| **F2.1** | `[MODIFY]` | `src/services/api/typeMaker.ts` & `src/features/settings/useTypeCatalog.ts` | 扩展 `TypeListItem`（增补 `visual_theme_id / preview_swatches / skill_ids / capability_count / forked_from`）与 `TypeDefinition`（核心为 `bundle: CreativeBundle`）；新增 `typeMakerApi.fork(typeId, { new_id, new_name })`。 |
| **F2.2** | `[MODIFY]` | `src/pages/TypesPage.tsx`、`src/features/settings/TypeCatalogPanel.tsx`、`src/pages/admin/TypeCatalogPage.tsx`（仅瘦身为薄兼容壳） | 规范路由 `/types`（`TypesPage` + `TypeCatalogPanel`）：卡片移除 `shot_duration / transition / animation_density` 展示，改为渲染封面 + 名称 + 简介 + 标签 + `BundleSummaryBadges`；顶部提供「✨ AI 对话创建类型」（`/settings/type-maker/forge`）与「+ 手动创建类型」（`/settings/type-maker`）；内置类型卡片增加「复制并改造（Fork）」按钮。注：`/settings/types` 已重定向 `/types`，`TypeCatalogPage.tsx` 仅保留薄兼容壳或清理死代码。 |
| **F2.3** | `[MODIFY]` | `src/pages/admin/TypeMakerPage.tsx`（路由 `/settings/type-maker`） | 重构手动创建视频类型页：顶部/表单区为「基础信息（ID / 名称 / 简介 / 标签 / 封面上传）」+ 下方完整 `SixElementBundleEditor(mode="type")`；提交前调用 `typeMakerApi.validate()` 展示精确错误，成功后跳 `/settings/type-maker/$typeId`；彻底移除毫秒与数值滑块表单。 |
| **F2.4** | `[MODIFY]` | `src/pages/admin/TypeDetailPage.tsx`（路由 `/settings/type-maker/$typeId`）& `src/features/settings/TypeSpecEditor.tsx` | 重构为 3 个清晰 Tab：① `六元工艺蓝图`（`SixElementBundleEditor`）；② `封面与基础信息`；③ `原始声明（只读 JSON）`（老迁移类型附带折叠只读「旧版参数迁移记录」）；内置类型顶部醒目展示「复制为我的类型（Fork）」弹窗（输入新 ID/名称 → 调 `fork` → 跳转 `/settings/type-maker/$newId` 可编辑页）。 |
| **F2.5** | `[MODIFY]` | `src/features/pipeline/TypeConformancePanel.tsx`（挂于 `PipelineAdminPage.tsx`） | 升级合规诊断面板：优先渲染新版 `creative_blueprint` 来源/技能/反模式合规事件，并向后兼容老 `L4_persona` / `param_rules` 事件展示（所有文本字段过 `asText()`）。 |
| **F2.6** | `[MODIFY]` | `src/pages/admin/TypeMakerPage.test.tsx`、`src/pages/admin/TypeDetailPage.test.tsx`、`src/features/settings/TypeCatalogPanel.test.tsx`、`src/features/settings/TypeSpecEditor.test.tsx`、`src/features/pipeline/TypeConformancePanel.test.tsx`、`src/services/api/typeMaker.test.ts` | 更新单测适配六元蓝图、Fork 交互、合规面板双兼容及零数值滑块断言。 |

**M2 验收门禁**：
```powershell
cd J:\Clipwright; pytest tests/clipwright/test_type_bundle_and_fork.py tests/clipwright/test_type_system.py tests/clipwright/test_category_spec.py tests/clipwright/test_builtin_type_specs.py tests/clipwright/test_type_spec_runtime.py tests/clipwright/test_type_spec_tool.py tests/clipwright/test_type_switch.py -q
cd J:\Clipweight-Client; npm run typecheck; npx vitest run src/pages/admin/TypeMakerPage.test.tsx src/pages/admin/TypeDetailPage.test.tsx src/features/settings/TypeCatalogPanel.test.tsx src/features/settings/TypeSpecEditor.test.tsx src/features/pipeline/TypeConformancePanel.test.tsx src/services/api/typeMaker.test.ts
```

---

## M3 · Persona 系统全链路升级与运行时蓝图接入（P0 #14 Part 1）

### M3-BE（后端：`J:\Clipwright`）

| 序号 | 动作 | 文件路径 | 核心实现要点 |
|---|---|---|---|
| **B3.1** | `[MODIFY]` | `clipwright/schema/persona.py` | 升级 `PersonaManifest`（`schema_version: int = 2`）：<br>- 新增一等字段：`avatar_url`、`bio`、`positioning`、`audience`、`knowledge_domains`、`voice_id`、`brand_assets: dict[str, str]`、**`bundle: CreativeBundle`**、`exemplars: list[PersonaExemplar]`（移除 `cut_count` / `avg_shot_ms`，保留 `id / title / kind / content_text / media_ref / takeaway`）、`legacy_migrated_from: Optional[dict]`；<br>- 保留 `ParameterLayer` 为 `@deprecated` 兼容字段（若外部仍传入旧 `parameter` / `prompt` 结构，在 validator 中自动调用 `migrate_legacy_persona_to_bundle()` 填充 `bundle` 与 `voice_id`，确保零数据丢失与旧测试通过）。 |
| **B3.2** | `[MODIFY]` | `clipwright/persona/loader.py`、`clipwright/persona/repository.py`、`clipwright/persona/validator.py` | 适配现网磁盘目录 **`personas/<id>/persona.yaml` + `parameter.yaml`**（含 `knowledge/index.yaml`、`vision_prompt.md`、`chat_transcript.json`）：读取存量 9 个旧人格目录时无损内存迁移为 v2 `PersonaManifest`（绝不破坏原文件），新建/更新写回 v2 `persona.yaml`（含 `schema_version: 2`、`bundle`、`exemplars`），并保持 `clipwright/api/rag.py` 依赖的 `load_manifest()` 与 `manifest.knowledge` 完全兼容；`validator.py` 校验 `bundle` 引用的 Skill / VisualTheme / Prompt 安全与 `exemplars` 合法性。 |
| **B3.3** | `[MODIFY]` | `clipwright/api/persona.py`、`clipwright/services/persona_learner.py`、`clipwright/services/style_analyzer.py`、`clipwright/services/style_interpreter.py` | - `GET /api/persona/list` 返回 `persona_id / persona_name / bio / positioning / voice_id / bundle_summary（skill_ids, media_sources, visual_theme_id, preview_swatches）/ knowledge_count / exemplar_count`；<br>- `POST /api/persona/create` & `PUT /api/persona/{id}` 原生支持六元 `bundle`、`voice_id`、`exemplars` CRUD（兼容旧 `parameter` 入参）；<br>- `POST /api/persona/{id}/reference-style`（`style_analyzer.py`）：改为分析参考视频的定性视觉/剪辑语言写入 `bundle.animation_style`、`bundle.prompts.visual` 与 `exemplars`（不再把 `ParameterLayer.embedding` 当主存储）；<br>- `GET/PUT /api/persona/{id}/vision-prompt`：统一收口至 `bundle.prompts.visual`（读时优先 `bundle.prompts.visual` 缺省回退旧 `vision_prompt.md`，写时同步落盘 `bundle.prompts.visual`）；<br>- `POST /api/persona/derive` & `POST /api/persona/{id}/learn` 改为操作六元 `bundle`、反模式与 `exemplars`；`style_interpreter.py` 优先消费 `effective_blueprint.visual_theme` + `animation_style` + `bundle.prompts.visual`。 |
| **B3.4** | `[MODIFY]` | `clipwright/api/requirements.py`、`clipwright/services/requirements_service.py`、`clipwright/services/context_loader.py`、`clipwright/services/stage_inputs.py`、`clipwright/services/visual_context.py`、`clipwright/services/stage_merge.py`、`clipwright/services/agent_kernel.py`、`clipwright/schema/agent.py`、`clipwright/prompts/agents.py` | - `harness-start`（新增可选 `persona_id: str = ""` 字段）、`init`、`proceed` 均调用 `BlueprintResolver.resolve(category_plugin_id, persona_id, user_overrides)`，把序列化后的 `effective_blueprint` 写入 `task.request.extra["creative_blueprint"]` 与黑板；<br>- `context_loader.py` 新增 `_creative_blueprint_digest(task)`（在 `load()` 中装配）：注入生效 Type/Persona 名称、**渐进式 Skill 目录**（仅 ID + summary + `trigger_when`，指示 Agent 按需调用 `read_creative_skill`）、优先/禁用语义能力、绑定素材库、CSS 视觉主题与动画语言、分层导演提示词及 Persona 真实范例；<br>- `schema/agent.py` 为阶段 Input 增加 `creative_blueprint: Optional[dict[str, Any]] = None`；`stage_inputs.py` 优先透传 `creative_blueprint`（仅在无蓝图的老任务回退填充 `shot_params`/`cut_density_tier`）；`visual_context.py` 优先从 `creative_blueprint.visual_theme` + `animation_style` + `bundle.prompts.visual` 解析视觉上下文；`stage_merge.py` / `agent_kernel.py` / `prompts/agents.py` 清理旧参数表述并透传蓝图。 |
| **B3.5** | `[MODIFY]` | `clipwright/agents/structure_agent.py`、`clipwright/agents/edit_agent.py`、`clipwright/agents/animation_agent.py`、`clipwright/animation/two_stage.py`、`clipwright/animation/prompting.py`、`clipwright/animation/brief.py` | - `structure_agent.py`：优先消费 `creative_blueprint.prompts` / `skills` / `exemplars`，不再用 `academic_density` 浮点驱动文案；<br>- `edit_agent.py`：存在 `creative_blueprint` 时按导演方法论 Skill 与节奏指导剪辑，不再按 `base_shot_ms`/`min_shot_ms`/`max_shot_ms` 强制钳制镜头均值（无蓝图时保留兼容兜底）；<br>- `animation_agent.py` 与 `animation/{two_stage,prompting,brief}.py`：直接消费 `effective_blueprint.visual_theme`（tokens + 气质）、`animation_style`（genre / visual_metaphors / motion_temperament / forbidden_effects）与 `bundle.prompts.visual`，替代 `cat.get_shot_params({})`。 |
| **B3.6** | `[NEW/MODIFY]` | `tests/clipwright/test_persona_v2_and_runtime_blueprint.py` + 回归 `test_persona.py`, `test_persona_lifecycle.py`, `test_persona_inheritance.py`, `test_persona_knowledge.py`, `test_persona_vision_prompt.py`, `test_pipeline_persona_flow.py`, `test_structure_persona_identity.py`, `test_animation_agent_persona.py` | 验证 Persona v2 CRUD、现网 `personas/Zam` 等真实旧 `persona.yaml`+`parameter.yaml` 无损加载、`api/rag.py` 知识库索引兼容、`reference-style` / `vision-prompt` 迁移、`/api/blueprint/preview`、`/api/requirements/harness-start` 带 `persona_id` 注入黑板与 `context_loader._creative_blueprint_digest()` 生成渐进式 Skill 目录，以及 3 个阶段子 Agent 消费 `creative_blueprint` 回归。 |

### M3-FE（前端：`J:\Clipweight-Client`）

| 序号 | 动作 | 文件路径 | 核心实现要点 |
|---|---|---|---|
| **F3.1** | `[MODIFY]` | `src/types/persona.ts`、`src/types/api.ts`、`src/types/pipeline.ts`、`src/types/task.ts`、`src/stores/agentStore.ts`、`src/services/api/persona.ts` | 新增 `PersonaExemplar`、`PersonaManifestV2`（含 `bundle: CreativeBundle`、`voice_id`、`positioning`、`audience`、`knowledge_domains`、`exemplars`）；同步更新 `src/types/api.ts` 中分散的 `PersonaForge*Request` 与 `Persona` 重导出以及 `pipeline.ts`/`task.ts`/`agentStore.ts`；保留兼容读取逻辑。 |
| **F3.2** | `[MODIFY]` | `src/router.tsx`、`src/pages/PersonaPage.tsx`、`src/features/settings/PersonaGalleryPanel.tsx` | - **`src/router.tsx` 新增独立路由 `/persona/new` → `PersonaManualCreatePage`**（确保顶部按钮直达手动创建页，同时保留 `PersonaDetailPage` 对不存在 ID 的回退渲染）；<br>- `PersonaPage` / `PersonaGalleryPanel` 卡片移除「学术密度 / 切镜密度」标签，改为展示名称、频道定位、默认绑定音色、`BundleSummaryBadges`（`+N Skill / +N 素材库 / 主题色块`）与知识库篇数；顶部保留「✨ AI 对话捏人格」（`/persona/forge`）与「+ 手动创建人格」（`/persona/new`）。 |
| **F3.3** | `[MODIFY]` | `src/pages/PersonaManualCreatePage.tsx`（路由 `/persona/new`） | **彻底移除** `academic / slang / maxSentence / shotMs / cutProfile / minDuration / maxDuration / loudness` 全部数值输入框；重构为三段式表单：① 频道身份与默认音色（来自 `voiceApi.list()`）；② `SixElementBundleEditor(mode="persona")`；③ 初始代表作范例（可增删 1–2 条）。提交后跳转 `/persona/$personaId`。 |
| **F3.4** | `[MODIFY]` | `src/pages/PersonaDetailPage.tsx`（路由 `/persona/$personaId`） | 重构为 4 个清晰 Tab：<br>1. `频道身份与六元叠加`（身份 + 音色 + `SixElementBundleEditor(mode="persona")`，彻底清除滑块）；<br>2. `范例与知识库 RAG`（真实表达范例 CRUD + 知识库文档管理）；<br>3. `叠加效果预览`（任选视频类型 → 调 `GET /api/blueprint/preview?type_id=...&persona_id=...` 实时展示合并后的六元结果与每项 `provenance` 来源标签）；<br>4. `派生与导入导出`。 |
| **F3.5** | `[MODIFY]` | `src/types/harnessEntry.ts`、`src/stores/harnessEntryStore.ts`、`src/features/harness-entry/HarnessComposer.tsx`、`src/features/harness-entry/HarnessEntryPage.tsx`、`src/features/harness-entry/HarnessTypeGrid.tsx`、`src/services/api/requirements.ts` | - `harnessEntryStore` 新增 `personaId: string | null`（纯本地状态，发前零网络请求）；<br>- `HarnessComposer` 工具栏在配音按钮旁新增紧凑可选按钮 `[👤 创作人格]` 及下拉选择菜单（含前往 `/persona` 快捷链接）；<br>- 点击发送时透传 `persona_id` 给 `POST /api/requirements/harness-start`；<br>- `HarnessTypeGrid` 卡片轻量展示视觉主题色点与核心 Skill 胶囊（保持 4×3 呼吸感）。 |
| **F3.6** | `[MODIFY]` | `src/pages/CreatePage.tsx`、`src/features/creation/StyleStep.tsx`、`src/stores/creationDraftStore.ts`、`src/pages/EditorPage.tsx`、`src/pages/flushPayload.ts`、`src/features/agent/BriefCard.tsx`、`src/features/agent/ReviewPanel.tsx` | 消除新旧入口割裂：旧向导 `CreatePage`/`StyleStep` 适配新版 `typeMakerApi.list()` & `personaApi.list()`（展示 `BundleSummaryBadges` 与定位简介）；`EditorPage`/`flushPayload` 保持 `persona_id`/`plugin_id` 透传无损；`BriefCard`/`ReviewPanel` 平滑消费 v2 `CreativeBrief` 与风格字段（全字段过 `asText()`）。 |
| **F3.7** | `[MODIFY]` | `src/types/persona.test.ts`、`src/pages/PersonaPage.test.tsx`、`src/pages/PersonaManualCreatePage.test.tsx`、`src/pages/PersonaDetailPage.test.tsx`、`src/stores/harnessEntryStore.test.ts`、`src/features/harness-entry/HarnessEntryPage.test.tsx`、`src/pages/CreatePage.test.tsx` | 验证零滑块渲染、`/persona/new` 路由可达、叠加预览调用、`/create` 选 Persona 后发前零请求 & 发送时透传 `persona_id`，以及旧 `CreatePage` 回归绿灯。 |

**M3 验收门禁**：
```powershell
cd J:\Clipwright; pytest tests/clipwright/test_persona_v2_and_runtime_blueprint.py tests/clipwright/test_persona.py tests/clipwright/test_persona_lifecycle.py tests/clipwright/test_persona_inheritance.py tests/clipwright/test_persona_knowledge.py tests/clipwright/test_persona_vision_prompt.py tests/clipwright/test_structure_persona_identity.py tests/clipwright/test_animation_agent_persona.py -q
cd J:\Clipweight-Client; npm run typecheck; npx vitest run src/types/persona.test.ts src/pages/PersonaPage.test.tsx src/pages/PersonaManualCreatePage.test.tsx src/pages/PersonaDetailPage.test.tsx src/stores/harnessEntryStore.test.ts src/features/harness-entry/HarnessEntryPage.test.tsx src/pages/CreatePage.test.tsx
```

---

## M4 · 统一 ChatForge 双工坊（TypeForge + PersonaForge）与全链路 E2E 验收（P0 #14 Part 2）

### M4-BE（后端：`J:\Clipwright`）

| 序号 | 动作 | 文件路径 | 核心实现要点 |
|---|---|---|---|
| **B4.1** | `[NEW]` | `clipwright/services/creative_bundle_forge.py` | 抽离 TypeForge 与 PersonaForge 共享的六元工坊核心引擎：<br>- 组装实时可选上下文目录（当前可用的语义能力清单、已有 Creative Skills 摘要、已有素材库源、内置 CSS 视觉主题清单），让 LLM 精准勾选既有资产，**不编造不存在的 ID**；<br>- 解析用户上传的参考文档（MD/TXT/PDF）、口播逐字稿、拉片笔记与参考图摘要；<br>- 输出结构化 `bundle_draft: CreativeBundle` + `forged_skills: list[CreativeSkillCreateRequest]`（AI 提炼的新方法论 `SKILL.md` 草案）+ `exemplar_extracts`（Persona 模式）；<br>- 实现 `merge_user_draft_patch(session_draft, patch)` 支持前端右侧人工勾选实时回写会话上下文。 |
| **B4.2** | `[MODIFY]` | `clipwright/prompts/type_forge.py` & `clipwright/prompts/chat.py` | 按不变量 #23 收口 TypeForge 与 PersonaForge 的六元提炼系统提示词（严禁让模型输出浮点滑块或毫秒数，指导模型输出结构化六元蓝图与高含金量 `SKILL.md`）。 |
| **B4.3** | `[MODIFY]` | `clipwright/services/type_forge.py` & `clipwright/api/type_forge.py` | - 接入 `creative_bundle_forge` 产出 `draft.bundle` + `draft.forged_skills`；<br>- 新增 **`PATCH /api/type-forge/chat/sessions/{session_id}/draft`** 同步前端右侧六元编辑；<br>- `POST /api/type-forge/chat/commit` 原子落盘：先经 `creative_skill_store.ensure_forged_skills()` 写入新 `SKILL.md`，再写入六元 `VideoTypeSpec`。 |
| **B4.4** | `[MODIFY]` | `clipwright/services/chat_forge.py`、`clipwright/services/persona_forge.py`、`clipwright/api/chat_forge.py`、`clipwright/api/persona_forge.py` | - `/api/persona/forge/{from-prompt,from-script,refine,dialogue/build}` 全部切换产出新版六元 `PersonaManifest` + `forged_skills`；<br>- `/api/persona/forge/chat/*` 保留 `scope="mv_prompt"` 与 `/commit-prompt` 兼容不动；Persona 模式下升级为六元 `draft.bundle` + `draft.forged_skills` + `draft.exemplars`，`PATCH /sessions/{id}/draft` 支持右侧实时同步，`commit` 原子落盘新 `SKILL.md` 与 `PersonaManifest`。 |
| **B4.5** | `[NEW/MODIFY]` | `tests/clipwright/test_unified_chat_forge.py` + 回归 `test_type_forge.py`, `test_persona_forge.py`, `test_chat_forge.py`, `test_chat_forge_stream.py`, `test_persona_chatforge_e2e.py` | 验证 TypeForge & PersonaForge 在对话 + 文档投喂下生成六元蓝图与新 `SKILL.md`，验证 `PATCH /draft` 同步与 `commit` 原子落盘，验证 `mv_prompt` 零回归。 |

### M4-FE（前端：`J:\Clipweight-Client`）

| 序号 | 动作 | 文件路径 | 核心实现要点 |
|---|---|---|---|
| **F4.1** | `[NEW]` | `src/features/creative-bundle/ForgedSkillDraftCard.tsx` | 供双工坊右侧共用的「AI 生成的新 Skill 草案」可编辑卡片（勾选是否一并保存 + 编辑名称 / `trigger_when` / `playbook_md` Markdown 预览）。 |
| **F4.2** | `[MODIFY]` | `src/services/api/typeForge.ts` & `src/services/api/persona.ts` | `typeForgeApi` 新增 `patchDraft(sessionId, draft)`，更新 `commit` 携带 `bundle` + `forged_skills`；`personaApi` 同步更新 forge / chatForge 接口类型与 `patchDraft`。 |
| **F4.3** | `[MODIFY]` | `src/pages/admin/TypeForgePage.tsx` | 重构为双栏协同工坊：<br>- **左栏**：多轮流式对话 + 参考文档/逐字稿/参考图上传附件区；<br>- **右栏**：实时回填的 `SixElementBundleEditor(mode="type")`（用户人工勾选自动防抖 `PATCH /draft` 同步）+ `ForgedSkillDraftCard` 列表 + 「保存视频类型」按钮（保存后跳详情页）。 |
| **F4.4** | `[MODIFY]` | `src/pages/PersonaForgePage.tsx` | 彻底废弃旧版 6 维进度条与数值预览；保留入口模式（对话 / 提示词 / 粘贴稿件 / 引导问答），全部收敛到与 `TypeForgePage` 同源的双栏工作台：左栏对话/投喂/知识库 + 右栏频道身份卡片 + `SixElementBundleEditor(mode="persona")` + `ForgedSkillDraftCard` + 范例摘录 + 一键保存。 |
| **F4.5** | `[MODIFY]` | `src/i18n/locales/zh.json` & `src/i18n/locales/en.json` | 补全六元编辑器、Skill 抽屉、CSS 视觉主题、Fork 弹窗、叠加预览、双工坊与 `/create` Persona 选择器的中英文 key，保证 `npm run check:i18n` 零缺失零冗余。 |
| **F4.6** | `[MODIFY]` | `src/pages/admin/TypeForgePage.test.tsx` & `src/pages/PersonaForgePage.chatforge.test.tsx` | 验证双栏联动、右侧六元勾选触发 `patchDraft`、AI 新建 Skill 草案展示与原子保存跳转。 |

---

## 全量最终验收清单（收尾门禁）

### 1. 自动化测试与静态检查
```powershell
# 后端全量相关测试 + 红线守卫
cd J:\Clipwright
pytest tests/clipwright/test_creative_bundle_foundation.py tests/clipwright/test_type_bundle_and_fork.py tests/clipwright/test_persona_v2_and_runtime_blueprint.py tests/clipwright/test_unified_chat_forge.py tests/clipwright/test_type_system.py tests/clipwright/test_persona.py tests/clipwright/test_type_forge.py tests/clipwright/test_chat_forge.py -q
python -c "from clipwright.capability_matrix import TIER_MAP; assert TIER_MAP == {}, f'TIER_MAP not empty: {TIER_MAP}'; print('TIER_MAP OK')"

# 前端全量校验
cd J:\Clipweight-Client
npm run check:i18n
npm run typecheck
npm run test:run
npm run build
```

### 2. 实机浏览器端到端验证（暗色 + 亮色双主题截图）
启动真实后端（`8080`）与前端（`5173`），用 `browser` 子 Agent 逐项实测并留存截图证据：
1. `/types`（视频类型目录）：卡片展示 `BundleSummaryBadges`，无毫秒数值；点击内置「知识区长片」进入 `/settings/type-maker/knowledge_longform` → 点击「Fork」成功克隆并编辑保存；
2. `/settings/type-maker`（手动创建类型）：六元可视化编辑器零滑块创建自定义类型成功；
3. `/settings/type-maker/forge`（AI 对话创建类型）：左侧对话 + 右侧实时六元编辑器与 `SKILL.md` 草案；
4. `/persona` → `/persona/new` → `/persona/$personaId`（Persona 列表 / 独立手动创建路由 / 详情与「叠加效果预览」Tab）：全程零滑块，叠加预览清晰显示合并来源；
5. `/persona/forge`（AI 捏人格）：双栏协同工作台；
6. `/create`（主创作台）：暗/亮双主题下选类型 + 工具栏叠加 Persona → 点击发送成功唤醒主 Agent，且发送前 Network 面板零预分析请求。

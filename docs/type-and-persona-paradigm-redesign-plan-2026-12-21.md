# Clipwright 类型系统 × Persona 系统全链路范式重塑 Plan（v2 · 含创建与管理前后端全同步）

> **日期**：2026-12-21（v2 修订：补全 Persona & 类型「浏览 / 手动创建 / AI 对话创建 / 详情编辑 / 复制派生 / 运行时消费」全量前后端同步矩阵）  
> **开发分支**（基于远端最新代码）：
> - 后端 `J:\Clipwright`：`ref/zam_refined_persona_and_video_type`（基线 `origin/main @ 2deefe5`）
> - 前端 `J:\Clipweight-Client`：`ref/zam_refined_persona_and_video_type`（基线 `origin/master @ d682084`）  
> **对齐未来规划**：**P0 #11**（视频类型六元组合化）、**P0 #14**（Persona 六元组合化 + ChatForge 重构）、**P0 #15**（CSS 视觉主题包契约前置）

---

## 一、核心诊断与北极星诉求（「我想要什么」）

1. **彻底铲除前后端全链路的伪量化参数**：在模型、存储、**手动创建**（`PersonaManualCreatePage` / `TypeMakerPage`）、**AI 对话创建**（`PersonaForgePage` / `TypeForgePage`）、**详情编辑**（`PersonaDetailPage` / `TypeDetailPage`）与运行时全面淘汰 `academic_density`、`slang_ratio`、`max_sentence_len`、`min_shot_ms`、`max_shot_ms`、`cut_interval_ms`、`transition_weights` 与 `EmbeddingLayer` 僵尸统计。
2. **为什么不能靠量化数值糊弄**：均值镜头时长抹杀知识区节奏张力；色号不等于成套视觉审美；`academic_density/slang_ratio` 无法区分不同 UP 主的思维模型与表达灵魂；不同视频品类本质是截然不同的制作工艺（对标花生Pro 的垂类专家 Skill/Flow 范式）。
3. **同源「六元组合蓝图（`CreativeBundle`）」**：`语义能力工具 + 声明式 Creative Skill (SKILL.md) + 专属素材库 + CSS 视频视觉主题 + 动画风格语言 + 导演提示词与范例/RAG`。
4. **「视频类型 × Persona」正交叠加**：
   - **视频类型（`VideoTypeBundle`）= 导演工艺包（「拍什么片子」）**，自带完整默认六元工艺；
   - **Persona（`PersonaBundle`）= 频道基因叠加包（「是谁在拍」）**，承载个人音色、私域素材库、真实范例/RAG、品牌视觉覆写与专属 Skill，以 Overlay 叠加在任意视频类型之上，经 `BlueprintResolver` 合并为唯一权威 `EffectiveCreativeBlueprint`。
5. **创建体验全面升级**：手动创建用可视化 `SixElementBundleEditor` 零数值组合；ChatForge 支持对话 + 文档/逐字稿自动提炼 `SKILL.md` 并联动右侧六元多选面板；内置 12 个官方类型支持一键复制二创（Fork）。

---

## 二、全量前后端文件级改造清单

### 后端（`J:\Clipwright`）
- **底座（新建）**：`clipwright/schema/{creative_skill,creative_bundle,visual_theme}.py`、`clipwright/services/{creative_skill_store,visual_theme_store,blueprint_resolver,creative_bundle_forge}.py`、`clipwright/tool/creative_skill_tools.py`（`list_creative_skills` / `read_creative_skill`，`permission_tier="read"`，`TIER_MAP == {}`）、`clipwright/api/creative_assets.py`、8–10 个内置 `skills/<id>/SKILL.md` + 6–8 套内置 CSS 视觉主题。
- **视频类型（改造）**：`schema/category_spec.py`、`category/{base,dynamic,registry,*}.py`（8 内置 + 4 类型插件）、`plugins/category_adapter.py`、`api/type_maker.py`（六元 CRUD + 校验 + `POST /{id}/fork`）、`api/type_forge.py`、`services/type_forge.py`、`prompts/type_forge.py`、`services/{type_prompts,type_spec_runtime}.py`、`tool/type_spec_tool.py`、`animation/type_specs.py`。
- **Persona（改造）**：`schema/persona.py`（六元 Overlay + 无损迁移旧 YAML）、`persona/{loader,repository,validator}.py`、`api/persona.py`（创建/更新/派生/范例/知识库）、`api/persona_forge.py`、`services/persona_forge.py`（对话/提示词/口播稿/问答全模式切六元 + 生成 `SKILL.md`）、`services/persona_learner.py`。
- **运行时（改造）**：`services/context_loader.py`、`services/requirements_service.py`、`api/requirements.py`、`animation/planner.py`、`prompts/loop.py`（全链路消费 `BlueprintResolver` 合并蓝图）。

### 前端（`J:\Clipweight-Client`）
- **共享组件（新建）**：`src/types/creativeBundle.ts`、`src/services/api/creativeAssets.ts`、`src/features/creative-bundle/{SixElementBundleEditor,VisualThemePicker,SkillPickerDrawer,BundleSummaryBadges}.tsx`。
- **视频类型全路径（改造）**：`src/services/api/{typeMaker,typeForge}.ts`、`src/pages/TypesPage.tsx`、`src/pages/admin/{TypeCatalogPage,TypeMakerPage,TypeDetailPage,TypeForgePage}.tsx`、`src/features/settings/{TypeCatalogPanel,TypeSpecEditor,useTypeCatalog}.tsx`（彻底清除数值表单与裸 JSON，手动创建与 AI 创建全切六元 + 内置类型一键 Fork）。
- **Persona 全路径（改造）**：`src/types/persona.ts`、`src/services/api/persona.ts`、`src/pages/{PersonaPage,PersonaManualCreatePage,PersonaDetailPage,PersonaForgePage}.tsx`、`src/features/settings/PersonaGalleryPanel.tsx`（彻底铲除所有滑块，手动创建与 AI 创建全切六元 Overlay + 实时叠加预览）。
- **创作台与 i18n（改造）**：`src/features/harness-entry/{HarnessEntryPage,HarnessComposer,HarnessTypeGrid}.tsx`、`src/stores/harnessEntryStore.ts`（增加轻量可选 Persona 叠加选择器）、`src/locales/{zh,en}.json`。

---

## 三、分阶段里程碑（M1 → M4）

- **M1**：统一六元契约 + `Creative Skill`（`SKILL.md`）+ CSS 视觉主题注册表 + `BlueprintResolver` + 旧数据无损迁移 + 前端通用 `SixElementBundleEditor`。
- **M2**：视频类型全链路六元化（12 官方类型 + `TypeMakerPage` 手动创建 + `TypeDetailPage` 编辑/Fork + 目录页）。
- **M3**：Persona 全链路六元化（`PersonaManualCreatePage` 手动创建 + `PersonaDetailPage` 编辑/派生/叠加预览 + `/create` 可选 Persona 联动 + 运行时全链路接入 `BlueprintResolver`）。
- **M4**：新一代 `TypeForgePage` & `PersonaForgePage` 双工坊同步重构（对话 + 文档自动生成 `SKILL.md` + 右侧六元实时勾选）+ 全量 i18n、双仓测试与实机截图验收。

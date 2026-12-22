# Clipwright 类型系统 × Persona 系统全链路六元化重构 PRD

> **文档状态**：待评审确认（Ready for Sign-off）  
> **日期**：2026-12-21  
> **分支**：`ref/zam_refined_persona_and_video_type`（后端基线 `origin/main @ 2deefe5` · 前端基线 `origin/master @ d682084`）  
> **前序 Plan**：[type-and-persona-paradigm-redesign-plan-2026-12-21.md](type-and-persona-paradigm-redesign-plan-2026-12-21.md)  
> **对齐未来规划**：**P0 #11**（视频类型六元组合化）、**P0 #14**（Persona 六元组合化 + ChatForge 重构）、**P0 #15**（CSS 视觉主题包前置契约）

---

## 1. 背景、核心痛点与产品目标

### 1.1 问题定义（为什么必须重构）
Clipwright 的执行引擎已完成多 Agent 导演团队、两阶段动画代码生成、字幕插件化与真 Harness 创作入口升级，但上游定义「拍什么片子（视频类型）」与「是谁在拍（Persona）」的系统仍停留在**伪量化参数表单时代**：

1. **量化参数无法表达真实视频与创作者灵魂**：
   - `base_shot_ms = 7000` / `hard_cut = 0.8` 的均值陷阱抹平了知识区视频「钩子急切 → 拆解因果定格生长 → 反转留白静音」的认知与情绪节奏；
   - `#primary + #accent + "elegant"` 永远生成不出「Vibe 知识风」「手绘知识动画」「昆汀章节片头」这类成套美学语言；
   - `academic_density = 0.65` / `slang_ratio = 0.2` / `max_sentence_len = 28` 无法区分罗翔、小约翰可汗、半佛仙人、回形针与何同学。
2. **前后端全路径仍在围着滑块与裸 JSON 运转**：
   - 后端：`schema/persona.py` 充斥 `ParameterLayer` 浮点滑块与 `EmbeddingLayer` 僵尸统计；`category/base.py` 强制实现 `translate_persona` / `get_shot_params`；`skill/base.py` 仅 4 个硬编码 Python 函数，缺少声明式方法论 Skill；
   - 前端：`PersonaManualCreatePage`、`PersonaDetailPage`、`TypeMakerPage`、`TypeDetailPage` 首屏全是滑块、毫秒输入框与裸 JSON 框；`PersonaForgePage` 与 `TypeForgePage` 只是在「用对话填死表」；内置类型全部只读禁用，无法一键 Fork 二创。
3. **类型与 Persona 职责重叠、互相覆盖**：两者都写 `rhythm` / `visual` / `animation_style` / `prompt`，缺乏清晰正交边界。

### 1.2 产品北极星目标（「我想要什么」）
对标 **花生Pro（`huasheng-labs`）**「垂类专家 Skill/Flow + 0 参数负担 + 拉片复刻」的成熟体验，并以 Clipwright 独有的「类型 × Persona 正交叠加 + 可审阅规划书 + 真多轨 NLE + 开放插件语义能力」实现超越：

1. **彻底铲除量化参数**：在模型、手动创建、AI 对话创建、详情编辑与运行时全链路淘汰一切无意义数值滑块与毫秒参数字典；
2. **统一「六元组合蓝图（`CreativeBundle`）」**：用 **「工具能力 + 声明式 Skill (`SKILL.md`) + 素材库 + CSS 视频视觉主题 + 动画风格语言 + 导演提示词与范例/RAG」** 统一描述视频类型与 Persona；
3. **确立「视频类型 × Persona」正交分工**：
   - **视频类型（`VideoTypeSpec`）= 导演工艺包（「拍什么片子」）**，自带完整六元默认基线；
   - **Persona（`PersonaManifest`）= 频道基因叠加包（「是谁在拍」）**，承载专属音色、私域素材库、真实范例/RAG、品牌视觉与个人 Skill，以 **Overlay** 叠加于任意类型之上，经 `BlueprintResolver` 合成唯一权威 `EffectiveCreativeBlueprint`；
4. **全面同步重构创建与管理前后端**：手动创建走可视化 `SixElementBundleEditor`，AI 创建（`TypeForge` / `PersonaForge`）支持对话 + 上传文稿/文档/参考图自动生成 `SKILL.md` 并联动右侧六元多选面板，内置类型支持一键 Fork 二创；
5. **老数据零崩盘**：旧 Persona 与旧自定义类型 YAML 在读取时无损自动迁移，绝不破坏存量工程。

---

## 2. 范围界定与不变量守卫

### 2.1 本期范围（In-Scope）
- **底座新建**：声明式 `CreativeSkill`（`SKILL.md` 文件夹标准 + 8–10 内置专家 Skill + 只读 Agent 工具）、`VisualStyleTheme`（6–8 套内置 CSS 视觉主题）、`CreativeBundle` 六元契约、`BlueprintResolver` 合并器、旧 `persona.yaml`/`parameter.yaml` 与旧类型 YAML 无损迁移器；
- **视频类型全链路**：12 个官方类型（8 内置 + 4 插件 `plugins/*_category/{plugin.yaml,main.py}`）升级六元、`api/type_maker.py`（含新增 `fork` 与 `genre-check` 适配）、`api/type_forge.py`、`services/type_forge.py`、`services/type_switch.py`、运行时注入及前端全部目录/列表/手动创建/AI 创建/详情编辑页面（规范路由 `/types`、`/settings/type-maker`、`/settings/type-maker/forge`、`/settings/type-maker/$typeId`）；
- **Persona 全链路**：`schema/persona.py` & `loader/repository/validator`（兼容存量 `personas/<id>/persona.yaml` + `parameter.yaml`）、`api/persona.py`（含 `create/update/derive/learn/reference-style/vision-prompt`）、`api/rag.py` 回归兼容、`api/persona_forge.py`、`api/chat_forge.py`、`services/{persona_forge,persona_learner,style_analyzer,style_interpreter}.py` 及前端全部画廊/列表/手动创建（新增独立路由 `/persona/new`）/AI 创建/详情编辑页面；
- **全链路下游消费与旧入口平滑适配**：`/create` 轻量可选 Persona 选择器、旧 `CreatePage`/`StyleStep`/`EditorPage`/`BriefCard`/`ReviewPanel`/`TypeConformancePanel` 平滑兼容；后端 `harness-start` / `init` / `proceed` / `context_loader` / `stage_inputs` / `visual_context` / `structure_agent` / `edit_agent` / `animation_agent` / `animation/{two_stage,prompting,brief,type_specs}` / `prompt_authority` / `trait_collector` 统一优先消费 `EffectiveCreativeBlueprint`（保留旧参数兜底防存量测试回归）。

### 2.2 本期明确不做（Out-of-Scope）
- P0 #15 完整新版《创作规划书》页面 UI（2×2 HTML 样张大屏与可编辑分镜表）留待下一独立 PRD 落地，但本期把 **CSS `VisualStyleTheme` 数据契约与内置主题包** 一次性做对，确保 #15 直接复用零返工；
- 不做远程云端技能市场 / 账号体系（严格遵守 2026-11-08 剥离账号系统后的本地优先原则）；
- 不改变已上线的 `/create`「发前纯本地暂存、点击发送后才唤醒主 Agent」红线。

### 2.3 硬性不变量守卫（`AGENTS.md`）
- **#11 / #12**：`CreativeBundle.capabilities` 只写**语义能力名**，绝不写死工具名；新增只读工具 `list_creative_skills` / `read_creative_skill` 自声明 `permission_tier="read"`，`capability_matrix.TIER_MAP` 必须保持为空；
- **#13**：前端所有展示的 Skill / 主题 / 类型 / Persona 字段一律经 `asText()` / `textList()`；
- **#19**：Skill 与蓝图是给主/子 Agent 消费的**导演方法论与工具推荐**，严禁借 Skill 之名在引擎里写死固定串行管线；
- **#22**：CSS 视觉主题仅通过安全 CSS 变量/白名单类作用域注入受控预览卡片与后端沙箱渲染，严禁注入未净化脚本或原始 HTML；
- **#23**：引擎基础系统提示词仍唯一收口在 `clipwright/prompts/`，分层优先级固定为 `prompts.py < VideoType < Persona < Skill < 插件`；
- **#25**：`/create` 的 `create.dub` 插件槽位契约保持不变。

---

## 3. 核心领域模型与数据契约

### 3.1 声明式创作技能：`CreativeSkill`（标准 `SKILL.md` 文件夹）

#### 磁盘存储结构（三层查找：用户自建 > 插件贡献 > 引擎内置）
```text
skills/                                 # 引擎内置（clipwright/creative_skills/）
├── knowledge_abroll_pacing/            # 或用户目录 user_skills/<skill_id>/
│   ├── SKILL.md                        # YAML Frontmatter + Markdown 导演/剪辑/视觉方法论正文
│   └── references/                     # 可选：拉片范例、版式示意说明
```

#### `CreativeSkill` Schema（`clipwright/schema/creative_skill.py`）
| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `id` | `str` | 是 | 全局唯一 slug（`^[a-z0-9][a-z0-9_-]{1,63}$`） |
| `name` | `str` | 是 | 中文展示名（如「知识百大 AB-Roll 与图解节奏法」） |
| `summary` | `str` | 是 | 一句话职责说明（≤120 字，进主 Agent 目录列表） |
| `tags` | `list[str]` | 否 | 检索与分组标签（如 `["知识", "口播", "节奏"]`） |
| `scope` | `list[str]` | 是 | 生效角色：`master \| structure \| material \| edit \| animation \| audio \| quality` |
| `trigger_when` | `str` | 是 | 触发条件描述（告诉 Agent「遇到什么场景该读这份 Skill」） |
| `required_capabilities` | `list[str]` | 否 | 依赖的语义能力名（如 `["web_search", "generate_mg_batch"]`） |
| `playbook_md` | `str` | 是 | 完整方法论正文（结构/节奏/构图/转场/视觉隐喻/反模式） |
| `anti_patterns` | `list[str]` | 否 | 本工艺明确禁止的翻车写法 |
| `examples` | `list[str]` | 否 | 精炼拉片正反例 |
| `source` | `str` | 是 | `builtin \| plugin \| user_forged`（只读标识） |

#### 首期内置 8 个高含金量专家 Skill（标杆覆盖）
1. `knowledge_abroll_pacing`（知识百大 AB-Roll 与信息节奏法：钩子冲击 → 论点稳态图解 → 案例实拍 → 反转停顿）
2. `data_storytelling_mg`（数据对比与因果图谱可视化法：数据跳动、柱状/时间轴/因果链动态生长、安全区留白）
3. `talking_head_tight_cut`（口播气口精剪与重点弹字法：原声保留、去气口/口误、景别微推与前景大字强调）
4. `vibe_code_motion`（Vibe 知识风代码动画法：暗底细线、几何结构生长、零图库强设计感）
5. `handdrawn_explainer_flow`（手绘知识动画叙事法：纸面质感、分步白板推演、亲和隐喻）
6. `cinematic_chapter_framing`（电影感叙事与章节镜头语法：景别呼吸、情绪留白、章节标题卡）
7. `review_spec_comparison`（数码评测参数对比与客观拆解法：实拍特写 + 规格卡 + 优缺点并列对比）
8. `rhythm_beat_montage`（高能踩点与快剪混剪法：BPM 节拍落点、视听错位梗图、高潮加速）

---

### 3.2 视频视觉主题包：`VisualStyleTheme`（CSS 视觉风格，前置承接 P0 #15）

#### `VisualStyleTheme` Schema（`clipwright/schema/visual_theme.py`）
| 字段 | 类型 | 说明 |
|---|---|---|
| `id` | `str` | 主题 ID（如 `editorial_dark_gold` / `vibe_obsidian_wire` / `warm_paper_handdrawn`） |
| `name` | `str` | 展示名称（如「黑金学术杂志」「墨黑骨白 Vibe」「暖纸手绘白板」） |
| `description` | `str` | 气质一句话描述 |
| `aspect_defaults` | `list[str]` | 适配画幅（`["16:9", "9:16"]`） |
| `tokens` | `dict[str, str]` | 安全 CSS 变量字典（`--cw-bg`、`--cw-surface`、`--cw-primary`、`--cw-accent`、`--cw-text`、`--cw-muted`、`--cw-border`、`--cw-font-heading`、`--cw-font-body`、`--cw-font-caption`、`--cw-radius`、`--cw-texture`） |
| `css_scoped` | `str` | 受限作用域样式规则（仅允许 `.cw-theme-root` 内安全视觉属性，保存前过 CSS 安全校验器，禁 `url(http...)` / `expression` / `@import`） |
| `preview_swatches` | `list[str]` | 前端卡片预览色块数组（4 个 hex） |
| `source` | `str` | `builtin \| plugin \| user` |

#### 首期内置 6 套标志性视觉主题
1. `editorial_dark_gold`（黑金学术杂志 · 适配知识区长片）
2. `vibe_obsidian_wire`（墨黑骨白细线 · 适配 Vibe 知识动画）
3. `warm_paper_handdrawn`（暖白纸面手绘 · 适配知识动画/科普讲解）
4. `clean_studio_pop`（清透口播工作室 · 适配口播包装/Vlog/竖屏短片）
5. `cinema_amber_noir`（胶片琥珀暗调 · 适配电影感叙事/MV）
6. `tech_slate_cyan`（极客冷灰青光 · 适配数码评测/教程录屏/游戏高光）

---

### 3.3 同源六元组合蓝图：`CreativeBundle`（零量化参数）

```python
class CapabilityPrefs(BaseModel):
    preferred: list[str] = Field(default_factory=list)   # 优先选用语义能力名
    required: list[str] = Field(default_factory=list)    # 强烈依赖能力（缺失时前端提示去 /plugins 启用）
    disabled: list[str] = Field(default_factory=list)    # 本风格明确不使用的能力

class AnimationStyleGuide(BaseModel):
    genre: str = ""                                      # 如 editorial_clean / kinetic_bold / vibe_wire / handdrawn / cinematic_card
    visual_metaphors: list[str] = Field(default_factory=list)   # 偏好视觉隐喻（因果图/时间轴/对比卡/大字击穿）
    motion_temperament: str = ""                         # 自然语言动效气质（如「克制稳重、入场干脆、稳态零晃动」）
    forbidden_effects: list[str] = Field(default_factory=list)  # 禁用特效（如「故障闪烁」「廉价霓虹发光」）

class CreativeBundle(BaseModel):
    """视频类型与 Persona 共享的六元组合核心契约（彻底零量化数值）。"""
    capabilities: CapabilityPrefs = Field(default_factory=CapabilityPrefs)   # 1. 工具与语义能力
    skills: list[str] = Field(default_factory=list)                          # 2. Creative Skill IDs
    media_sources: list[str] = Field(default_factory=list)                   # 3. 绑定素材库 ID
    visual_theme_id: str = ""                                                # 4. CSS 视频视觉主题 ID
    animation_style: AnimationStyleGuide = Field(default_factory=AnimationStyleGuide)  # 5. 动画语言
    prompts: PromptBundle = Field(default_factory=PromptBundle)              # 6. 导演提示词与红线（不设死 4000 字短截，支持结构化身份/叙事/反模式/质检）
```

---

### 3.4 `VideoTypeSpec`（导演工艺包）与 `PersonaManifest`（频道基因叠加包）

1. **`VideoTypeSpec`（`clipwright/schema/category_spec.py`）**：
   - 元数据：`id`、`name`、`description`、`tags`、`cover_url`、`cover_image`、`sort_order`、`is_builtin`、`forked_from`（记录二创来源）；
   - 核心字段：**`bundle: CreativeBundle`**（完整默认六元工艺）；
   - 可选：`plan_schema: PlanSchema`、`legacy_compat: dict`（仅反序列化历史 YAML 时自动留痕只读展示，**新创建与保存不再写入 `shot_params` / `persona_mapping` / `param_rules`**）。
2. **`PersonaManifest`（`clipwright/schema/persona.py`）**：
   - 频道身份：`persona_id`、`persona_name`、`version`、`avatar_url`、`bio`、`positioning`（创作者定位）、`audience`（目标受众）、`knowledge_domains`（擅长领域）；
   - 专属声画资产：`voice_id`（默认绑定音色）、`brand_assets`（片头/片尾/水印/吉祥物参考图路径）；
   - 核心字段：**`bundle: CreativeBundle`**（以 **Overlay 增量叠加层** 语义存在：空字段表示继承所选视频类型，非空字段表示追加或覆写！）；
   - 真实范例与知识库：`exemplars: list[PersonaExemplar]`（仅保留 `id / title / kind(script|clip|hook|ending) / content_text / media_ref / takeaway`，**彻底移除 `cut_count` / `avg_shot_ms`**）、`knowledge: list[KnowledgeDoc]`（RAG 文档库）；
   - 兼容层：`schema_version: int = 2` + `legacy_migrated_from: Optional[dict]`（加载旧 `parameter.yaml` 时由 `migrate_legacy_persona()` 无损转译为 `positioning / voice_id / bundle.prompts / bundle.animation_style`，不丢老数据）。

---

### 3.5 `BlueprintResolver` 确定性合并规则（`EffectiveCreativeBlueprint`）

输入 `(type_id, persona_id=None, user_overrides=None)` → 输出 `EffectiveCreativeBlueprint`（附带 `provenance` 逐字段溯源，标明来自 `type` / `persona` / `override`）：

| 要素 | 合并规则 |
|---|---|
| **1. `capabilities`** | `preferred = dedupe(persona.preferred + type.preferred)`；`required = dedupe(type.required + persona.required)`；`disabled = dedupe(type.disabled + persona.disabled)`（显式禁用优先级最高，从 `preferred` 剔除） |
| **2. `skills`** | `dedupe(persona.skills + type.skills)`（Persona 专属 Skill 排在前列；运行时将合并后的 Skill 摘要目录注入主/子 Agent 上下文） |
| **3. `media_sources`** | `dedupe(user_selected + persona.media_sources + type.media_sources)`（用户本轮勾选 > Persona 私域库 > Type 推荐库） |
| **4. `visual_theme`** | `user_override_theme or persona.visual_theme_id or type.visual_theme_id or "editorial_dark_gold"`（加载完整 `VisualStyleTheme` 对象） |
| **5. `animation_style`** | 以 Type 为基线，Persona 非空字段覆盖 `genre` / `motion_temperament`，`visual_metaphors` 与 `forbidden_effects` 做并集去重 |
| **6. `prompts` & 范例** | 严格遵循不变量 #23 分层拼接（`prompts.py < Type.prompts < Persona.prompts < Skill`）；Persona 的 `voice_id`（用户本轮未覆盖时生效）、`exemplars` 与 RAG 知识库一并装配进上下文 |

---

## 4. 全量前端交互与页面需求（`J:\Clipweight-Client`）

### 4.1 通用核心组件：`src/features/creative-bundle/`

1. **`SixElementBundleEditor.tsx`**（供「手动创建类型 / 编辑类型 / AI 创建类型右侧 / 手动创建 Persona / 编辑 Persona / AI 创建 Persona 右侧」**6 大场景完全复用**）：
   - 支持 `mode: 'type' | 'persona'` 与 `readOnly?: boolean`：
     - `mode='type'`：展示「本类型的完整六元工艺配置」；
     - `mode='persona'`：每区头部显示轻量提示「留空则沿用所选视频类型；填写即覆盖/叠加」。
   - **6 个手风琴/分组卡片（零滑块、零裸 JSON）**：
     1. **语义能力与工具**：从 `/api/plugin/capabilities` 读取全量实时能力，按领域（识别/检索/剪辑/动画/音频/字幕/生图）分组展示芯片，点击循环切换「默认 / 优先 / 禁用」，未安装插件的能力显示灰色徽章与「前往插件」链接；
     2. **方法论 Skill**：多选已有 `CreativeSkill` 卡片（显示名称、适用阶段标签、一句话摘要），点击「查看/编辑」滑出 `SkillPickerDrawer`（支持 Markdown 阅读与用户新建/编辑自定义 `SKILL.md`）；
     3. **专属素材库**：从 `assetApi.listSources()` 读取真实素材库源，支持多选并展示检索优先级序号；
     4. **视频视觉风格（CSS 主题）**：渲染 `VisualThemePicker`——横向/网格展示每个主题的 **4 色块 + 字体名 + 微缩版式预览卡**，选中即高亮；
     5. **动画风格与动效语言**：动效流派胶囊单选 + 偏好视觉隐喻标签多选/自定义 + 动效气质文本 + 禁用特效标签；
     6. **导演提示词与红线**：分组文本框——「核心定位与工艺总纲（`genre`）」「叙事与结构骨架（`structure`）」「反模式禁区（`anti_patterns`）」「表达词汇与口吻（`lexicon`）」「剪辑/视觉/质检补充（可折叠展开）」。

---

### 4.2 视频类型前端全路径改造

| 页面 / 组件 | 改造后的用户体验与功能要求 |
|---|---|
| **目录与列表页**<br>`TypesPage.tsx`（`/types`）<br>`TypeCatalogPanel.tsx`<br>*(注：`TypeCatalogPage.tsx` 已被 `/settings/types → /types` 重定向，仅留轻量兼容壳)* | - 卡片展示：封面图 + 名称 + 简介 + 标签 + **`BundleSummaryBadges`（视觉主题色条 + 核心 Skill 数量/胶囊 + 绑定能力数）**；<br>- 彻底删除 `shot_duration`、`transition`、`animation_density`、`cut_interval_ms` 展示；<br>- 顶部两大主操作：**「✨ AI 对话创建类型」**（跳 `/settings/type-maker/forge`）与 **「+ 手动创建类型」**（跳 `/settings/type-maker`）；<br>- 每张官方内置卡片均提供 **「查看工艺」**（跳 `/settings/type-maker/$typeId`）与 **「复制并改造（Fork）」** 按钮。 |
| **手动创建类型页**<br>`TypeMakerPage.tsx`（`/settings/type-maker`） | - 顶部/抽屉式清晰「手动创建视频类型」表单：基础信息（ID、名称、简介、标签、封面图上传）+ **`SixElementBundleEditor(mode="type")`**；<br>- 提交前自动调用 `POST /api/type-maker/validate` 做六元引用校验（例如检测引用的 Skill 或主题是否存在、提示词防注入检查），校验通过后调用 `POST /api/type-maker/create` 并跳转至 `/settings/type-maker/$typeId`。 |
| **类型详情与编辑页**<br>`TypeDetailPage.tsx`（`/settings/type-maker/$typeId`）<br>`TypeSpecEditor.tsx` | - Tab 重构为 **3 个清晰视图**：① `六元工艺蓝图`（`SixElementBundleEditor`）；② `封面与基础信息`；③ `原始声明（只读 JSON）`（若为旧版迁移类型，附带折叠只读「旧版参数迁移记录」）；<br>- 内置类型默认只读，顶部醒目按钮 **「复制为我的类型（Fork）」**，点击调用 `POST /api/type-maker/{id}/fork` 生成可编辑副本并立即进入编辑态；<br>- 自定义类型支持编辑、校验、保存、更换封面与删除。 |
| **AI 对话创建类型页**<br>`TypeForgePage.tsx`（`/settings/type-maker/forge`） | - **双栏协同工作台**：<br>  - **左栏（对话 + 资料投喂）**：多轮流式对话 + 支持上传参考文档（Markdown/TXT/PDF）、口播逐字稿、拉片笔记或参考风格截图；<br>  - **右栏（实时六元蓝图草案 + 生成出的 `SKILL.md`）**：每轮对话结束实时回填右侧 **`SixElementBundleEditor(mode="type")`**，用户可直接人工勾选增删工具/Skill/素材库/CSS 主题/动画风格；若 AI 提炼出了新的专属方法论 Skill，右侧呈现可编辑的 **「AI 生成的新 Skill 草案」** 卡片；<br>  - 点击「保存视频类型」原子落盘新 Skill + 新类型并自动跳转到类型详情页。 |

---

### 4.3 Persona 前端全路径改造

| 页面 / 组件 | 改造后的用户体验与功能要求 |
|---|---|
| **列表与画廊页**<br>`PersonaPage.tsx`（`/persona`）<br>`PersonaGalleryPanel.tsx` | - 卡片展示：名称、频道定位简介、默认绑定音色、已叠加的个人要素徽标（`+N Skill` / `+N 私域库` / 视觉主题覆写色块 / `N 篇知识库`）；<br>- 彻底移除「学术密度 / 切镜密度」标签；<br>- 顶部两大主操作：**「✨ AI 对话捏人格」**（跳 `/persona/forge`）与 **「+ 手动创建人格」**（跳新增独立路由 **`/persona/new`**）。 |
| **手动创建 Persona 页**<br>`PersonaManualCreatePage.tsx`（新增独立路由 `/persona/new`，同时保留 `PersonaDetailPage` 缺省回退） | - **彻底删除** `academic`、`slang`、`maxSentence`、`shotMs`、`cutProfile`、`minDuration`、`maxDuration`、`loudness` 全部数值输入框；<br>- 重构为三段式清晰表单：<br>  1. **频道身份与声音**：Persona ID、名称、创作者定位、目标受众、擅长领域、默认音色下拉（来自 `voiceApi.list()`）；<br>  2. **六元叠加配置**：嵌入 `SixElementBundleEditor(mode="persona")`（所有项均可选，空项继承视频类型）；<br>  3. **初始代表作范例（可选）**：粘贴 1–2 段最能代表本人风格的真实口播开场或文案片段；<br>- 提交调用 `POST /api/persona/create` 并跳转 `/persona/$personaId`。 |
| **Persona 详情与编辑页**<br>`PersonaDetailPage.tsx`（`/persona/$personaId`） | - Tab 重构为 **4 个业务视图**：<br>  1. `频道身份与六元叠加`（身份 + 音色 + `SixElementBundleEditor(mode="persona")`——**彻底删除原滑块表单**）；<br>  2. `范例与知识库 RAG`（真实表达范例 CRUD + 知识库文档上传/重命名/删除 + RAG 索引控制）；<br>  3. `叠加效果预览`（任选一个视频类型，调用 `GET /api/blueprint/preview?type_id=...&persona_id=...`，逐项高亮展示最终合并生效的工具、Skill、素材库、CSS 视觉主题与提示词来源，直观验证无冲突）；<br>  4. `派生与导入导出`（基于六元蓝图的增量派生、复制与 JSON 导入导出）。 |
| **AI 对话创建 Persona 页**<br>`PersonaForgePage.tsx`（`/persona/forge`） | - 保留多入口模式（对话 / 一句话提示词 / 粘贴真实口播稿 / 引导问答），全部升级对接新版六元后端；<br>- **彻底废弃旧版 6 维进度条与数值草稿预览**，重构为与 `TypeForgePage` 同源的 **双栏工作台**：<br>  - 左栏：对话 + 上传参考稿件/文档/风格截图 + 知识库管理；<br>  - 右栏：频道身份卡片 + 实时联动的 `SixElementBundleEditor(mode="persona")`（勾选素材库、CSS 主题、动画风格、工具、Skill）+ AI 自动提炼的「个人专属 `SKILL.md` 草案」与「真实范例摘录」；支持实时勾选修改并通过 `PATCH /sessions/{id}/draft` 同步给 AI，一键保存落盘。 |

---

### 4.4 主创作台 `/create` 与全站关联组件平滑适配

- **主创作台 `/create`**：保持极简旗舰布局与「发前 0 副作用」红线不变；在 `HarnessComposer` 底部工具栏（`[+]` · `[素材库]` · `[智能配音]` 旁）新增紧凑可选按钮 **`[👤 创作人格]`**（选中仅存入 `harnessEntryStore.personaId`，点击发送时透传 `persona_id` 给 `POST /api/requirements/harness-start`）；`HarnessTypeGrid` 卡片轻量展示该类型绑定的 CSS 主题色点与核心 Skill 标签。
- **全站关联页面/面板兼容升级**（消除新旧双轨割裂）：
  - 旧向导入口 `CreatePage.tsx` + `src/features/creation/StyleStep.tsx` + `creationDraftStore.ts`、编辑器 `EditorPage.tsx` / `flushPayload.ts`：适配新版 `typeMakerApi.list()` / `personaApi.list()`，以 `BundleSummaryBadges` 与频道定位替代旧数值标签；
  - 简报卡与审阅面板 `BriefCard.tsx`、`ReviewPanel.tsx`：消费 v2 `PersonaManifest` / `CreativeBrief` 字段，不再依赖已淘汰滑块；
  - 管线合规面板 `TypeConformancePanel.tsx`（挂于 `PipelineAdminPage.tsx`）：兼容展示新版 `creative_blueprint` 来源/合规诊断事件与历史 `L4_persona` 轨迹事件（全字段过 `asText()`）；
  - 共享类型文件 `src/types/{api,pipeline,task}.ts` 与 `src/stores/agentStore.ts` 同步对齐新版 `PersonaManifestV2` 与六元 Forge 请求/响应契约。

---

## 5. 后端 API、工具与运行时契约（`J:\Clipwright`）

### 5.1 新增统一资产与蓝图 API（`clipwright/api/creative_assets.py`）
| 方法 & 路径 | 职责 |
|---|---|
| `GET /api/creative-skills` | 列出全部可用 Creative Skills（内置 + 插件 + 用户自建），支持 `?scope=` 与 `?q=` 过滤 |
| `GET /api/creative-skills/{skill_id}` | 读取单个 Skill 完整定义（含 `playbook_md` 与 `references`） |
| `POST /api/creative-skills` | 创建用户自定义 Skill（落盘 `user_skills/<id>/SKILL.md` + `meta.yaml`） |
| `PUT /api/creative-skills/{skill_id}` | 更新用户自定义 Skill（内置只读返回 403，提示 fork） |
| `DELETE /api/creative-skills/{skill_id}` | 删除用户自定义 Skill |
| `GET /api/visual-themes` | 列出全部 CSS 视觉主题（含 `tokens`、`preview_swatches`、`css_scoped`） |
| `POST /api/visual-themes` | 创建/保存用户自建 CSS 主题（严格过 CSS 安全白名单校验） |
| `GET /api/blueprint/preview` | 参数 `?type_id=...&persona_id=...` → 调用 `BlueprintResolver` 返回完整 `EffectiveCreativeBlueprint` 与逐项 `provenance` 溯源 |

### 5.2 视频类型 API 升级（`api/type_maker.py` & `api/type_forge.py`）
- `GET /api/type-maker/list`：每项增补 `visual_theme_id`、`preview_swatches`、`skill_ids`、`capability_count`、`forked_from`（供目录页与 `/create` 轻展示）；
- `GET /api/type-maker/{type_id}`：统一返回六元 `VideoTypeSpec`（含 `bundle`；内置类型及 `plugins/*_category/plugin.yaml` 插件类型同样完整返回其六元定义，不再藏在 Python 代码里）；
- `POST /api/type-maker/create` & `PUT /api/type-maker/{type_id}` & `POST /api/type-maker/validate`：以六元 `bundle` 为主契约（若收到老格式 `shot_params` 自动经 `migrate_legacy_type_to_bundle()` 兼容迁移）；校验引用 Skill/主题存在性及 Prompt 防注入；
- **`POST /api/type-maker/{type_id}/fork` *(新增)***：入参 `{ new_id, new_name? }`，将任意内置或自定义类型完整克隆为可编辑的用户六元类型（含复制封面图与标记 `forked_from`）；
- `POST /api/type-maker/{type_id}/genre-check` & `POST /api/type-maker/switch`（`services/type_switch.py`）：`genre-check` 升级为基于六元 `bundle`（技能、反模式、视觉主题与能力契约）的定性检查并保留旧响应壳；运行时切换类型时重新调用 `BlueprintResolver` 刷新会话与黑板的 `creative_blueprint`；
- `POST /api/type-forge/chat/message` / `/message/stream` & `PATCH /api/type-forge/chat/sessions/{id}/draft` *(新增)* & `POST /api/type-forge/chat/commit`：对话与附件解析产出六元 `draft.bundle` + `forged_skills[]`，支持前端右侧勾选同步，commit 原子写入新 Skill 与新类型。

### 5.3 Persona API 升级（`api/persona.py` & `api/persona_forge.py` & `api/chat_forge.py` & `api/rag.py`）
- **存量磁盘兼容**：后端 `personas/<id>/` 现网目录采用 **`persona.yaml` + `parameter.yaml`**（含 `knowledge/index.yaml`、`vision_prompt.md`、`chat_transcript.json`）；加载器读取时自动内存无损升级为 v2 `PersonaManifest`（绝不破坏 9 个存量人格目录），新保存统一写回 `persona.yaml`（`schema_version: 2`，含 `bundle` 与 `exemplars`），并保持 `api/rag.py` 的 `load_manifest()` 兼容；
- `GET /api/persona/list` & `GET /api/persona/{persona_id}`：返回新版 `PersonaManifest`（含 `bundle`、`voice_id`、`exemplars`、`knowledge_count`）；
- `POST /api/persona/create` & `PUT /api/persona/{persona_id}`：支持直接保存六元 `bundle` 与无数值 `exemplars`（同时兼容旧前端/旧测试传入 `parameter` 时自动迁移）；
- `POST /api/persona/{persona_id}/reference-style`（`services/style_analyzer.py`）：由写旧 `ParameterLayer.embedding` 数值统计，升级为提炼参考视频的定性视觉/剪辑语言写入 `bundle.animation_style`、`bundle.prompts.visual` 与 `exemplars`；
- `GET/PUT /api/persona/{persona_id}/vision-prompt`：统一收口到 **`bundle.prompts.visual`**（读时优先返回 `bundle.prompts.visual`、缺省回退旧 `vision_prompt.md`；写时同步落盘 `bundle.prompts.visual`，`visual_theme_id` 作为基础主题、`bundle.prompts.visual` 作为创作者补充视觉指令）；
- `POST /api/persona/derive` & `POST /api/persona/{persona_id}/learn`：升级为基于六元蓝图与 Skill/范例的派生与学习；
- `/api/persona/forge/{from-prompt,from-script,refine,dialogue/build}` 与 `/api/persona/forge/chat/*`：全部切换为产出新版六元 `PersonaManifest` + 可选 `forged_skills[]`（保留 `scope="mv_prompt"` 与 `/commit-prompt` 兼容不动），`PATCH /api/persona/forge/chat/sessions/{id}/draft` 支持前端右侧六元勾选实时同步，`commit` 原子落盘新 Skill 与 Persona。

### 5.4 主 Agent 只读工具与全链路运行时消费
1. **新建 `clipwright/tool/creative_skill_tools.py`**（自声明 `permission_tier="read"`, `dry_run_capable=True`, `TIER_MAP == {}`）：
   - `list_creative_skills`（`capability="creative_skill_list"`）：列出当前蓝图已挂载及工作区可用的全部 Skill 摘要；
   - `read_creative_skill`（`capability="creative_skill_read"`）：按 `skill_id` 读取完整 `SKILL.md` 方法论与范例（渐进式披露，绝不一次性把 10 份长 Markdown 硬塞进 system prompt 撑爆上下文！）。
2. **全链路接入 `BlueprintResolver` 与下游阶段子 Agent 迁移**：
   - `POST /api/requirements/harness-start`（新增可选 `persona_id`）、`POST /api/requirements/init`、`POST /api/requirements/proceed` 与 `services/type_switch.py`：调用 `BlueprintResolver.resolve(category_plugin_id, persona_id, user_overrides)`，把 `effective_blueprint` 存入 `task.request.extra["creative_blueprint"]` 与黑板；
   - `context_loader.py`：新增 `_creative_blueprint_digest(task)`，向主 Agent 注入：生效类型与人格名称、已挂载 Skill 清单（标注 `trigger_when` 并提示按需调 `read_creative_skill`）、优先/禁用语义能力、绑定素材库、CSS 视觉主题与动画语言、分层导演提示词与 Persona 范例；
   - `schema/agent.py`、`services/stage_inputs.py`、`services/visual_context.py`、`services/stage_merge.py`、`services/agent_kernel.py`、`prompts/agents.py`：将 `creative_blueprint` 作为一等字段装配给各阶段子 Agent；`visual_context.py` 与 `style_interpreter.py` 优先消费 `effective_blueprint.visual_theme` + `animation_style` + `bundle.prompts.visual`（仅在无蓝图时回退旧 `vision_prompt` / `cut_density_tier`）；
   - **3 个阶段子 Agent 同步去数值化**（保留无蓝图时的旧回退以护航历史测试）：
     - `agents/structure_agent.py`：优先消费 `effective_blueprint.prompts` / `skills` / `exemplars`，不再以 `academic_density` 浮点值决定文本风格；
     - `agents/edit_agent.py`：当 `creative_blueprint` 存在时按导演方法论 Skill 与节奏指导剪辑，不再用 `base_shot_ms`/`min_shot_ms`/`max_shot_ms` 强制钳制镜头均值；
     - `agents/animation_agent.py` & `animation/{two_stage,prompting,brief,type_specs}.py`：直接消费 `effective_blueprint.visual_theme`、`animation_style` 与 `bundle.prompts.visual`，替代 `cat.get_shot_params({})`；
   - **旧合规服务收口**：`services/prompt_authority.py` 与 `services/trait_collector.py` 的 `avg_shot_ms` / `base_shot_ms` / `param_rules` 强制校验降级为 `@deprecated` 仅旧数据兼容路径，新版蓝图运行时改输出六元来源与反模式合规诊断。

---

## 6. 分阶段验收标准（Definition of Done）

| 里程碑 | 必须通过的端到端验收标准 |
|---|---|
| **M1 · 底座** | 1. 8 个内置 `SKILL.md` 与 6 套内置 CSS 主题可经 API 正常读取；CSS 注入恶意 `url(http...)`/`<script>` 被校验拒绝；<br>2. `BlueprintResolver` 单测覆盖 Type 基线、Persona Overlay 覆写、disabled 优先及逐字段 `provenance`；<br>3. `TIER_MAP == {}` 红线测试与旧 Persona/旧类型 YAML 无损迁移测试全绿；<br>4. 前端 `SixElementBundleEditor` 单测通过。 |
| **M2 · 类型全链路** | 1. 12 个官方类型全部具备独立六元 `CreativeBundle`（各有专属 Skill / 视觉主题 / 动画语言 / 能力偏好）；<br>2. 在 `TypeMakerPage` 手动创建一个六元新类型全程 0 毫秒数值输入框；在 `TypeDetailPage` 对「知识区长片」一键 Fork 成功并可编辑保存；<br>3. 后端 `pytest` + 前端 `typecheck / check:i18n / vitest / build` 全绿。 |
| **M3 · Persona 全链路** | 1. `PersonaManualCreatePage` 与 `PersonaDetailPage` 全程 0 滑块（`academic_density`/`slang_ratio`/`cut_density_tier` 彻底退场）；<br>2. 在 `PersonaDetailPage`「叠加效果预览」切换不同类型，合并结果与来源标签精确无冲突；<br>3. 在 `/create` 选「知识区长片」+ 叠加个人 Persona → 点发送唤醒主 Agent → 任务上下文包含合并蓝图且主 Agent 可真实调用 `read_creative_skill`。 |
| **M4 · ChatForge 双工坊 & 实机验收** | 1. 在 `TypeForgePage` 与 `PersonaForgePage` 均可通过对话 + 上传参考稿件生成六元蓝图与新 `SKILL.md`，在右侧实时勾选调整后一键保存；<br>2. 新生成的类型与 Persona 立即出现在 `/create` 并可端到端启动；<br>3. 双仓全量自动化测试绿灯 + 暗/亮双主题实机浏览器截图确认。 |

---

## 7. 风险与降级策略

1. **老工程 / 老测试兼容性**：
   - `BaseCategoryPlugin.translate_persona()` 与 `ParameterLayer` 保留为 `@deprecated` 兼容壳（内部调用迁移适配器），确保存量 5000+ 历史后端测试零破坏；待全仓下游阶段切换完后再单独清理废弃壳。
2. **上下文窗口膨胀防线**：
   - 蓝图注入 `context_loader` 时**只注入 Skill 名称 + 一句话 `summary` + `trigger_when`**（渐进式披露），主/子 Agent 仅在需要时调用 `read_creative_skill(skill_id)` 读正文，避免把长 `SKILL.md` 全量硬塞进每轮 Prompt。
3. **CSS 视觉主题安全防线（不变量 #22）**：
   - 后端 `visual_theme_store` 强制对 `css_scoped` 执行静态安全检查（禁止 `@import`、`javascript:`、`expression(`、外链 `url(http/https)` 与任意 `<script>`），前端只允许通过安全 CSS 自定义属性 `style={{ '--cw-bg': ... }}` 渲染预览。

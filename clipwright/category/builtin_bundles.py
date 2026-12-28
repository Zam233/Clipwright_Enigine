"""12 个官方视频类型（8 内置 + 4 插件）的专属六元组合蓝图（CreativeBundle）。

每个类型都具备独立差异化的：
- 语义能力偏好（capabilities）
- 声明式方法论技能（skills）
- 推荐素材库（media_sources）
- CSS 视频视觉主题（visual_theme_id）
- 动画风格与视觉隐喻（animation_style）
- 导演提示词基线（与插件自身 get_prompt_bundle() 自动融合）
"""

from __future__ import annotations

from typing import Any

from clipwright.schema.category_spec import PromptBundle, PromptSlot
from clipwright.schema.creative_bundle import (
    AnimationStyleGuide,
    CapabilityPrefs,
    CreativeBundle,
    StageOrchestrationHint,
)


def _bundle(
    *,
    preferred: list[str],
    required: list[str] | None = None,
    disabled: list[str] | None = None,
    skills: list[str],
    media_sources: list[str],
    visual_theme_id: str,
    anim_genre: str,
    metaphors: list[str],
    temperament: str,
    forbidden_fx: list[str],
    genre_prompt: str,
    anti_patterns: str,
    stage_orchestration: dict[str, Any] | None = None,
) -> CreativeBundle:
    return CreativeBundle(
        capabilities=CapabilityPrefs(
            preferred=preferred,
            required=required or [],
            disabled=disabled or [],
        ),
        skills=skills,
        media_sources=media_sources,
        visual_theme_id=visual_theme_id,
        animation_style=AnimationStyleGuide(
            genre=anim_genre,
            visual_metaphors=metaphors,
            motion_temperament=temperament,
            forbidden_effects=forbidden_fx,
        ),
        prompts=PromptBundle(
            slots={
                "genre": PromptSlot(text=genre_prompt),
                "anti_patterns": PromptSlot(text=anti_patterns),
            }
        ),
        stage_orchestration=StageOrchestrationHint.model_validate(
            stage_orchestration or {}
        ).normalized(),
    )


BUILTIN_TYPE_BUNDLES: dict[str, CreativeBundle] = {
    "knowledge_longform": _bundle(
        preferred=["web_search", "web_images", "generate_mg_batch", "subtitle_align"],
        skills=["knowledge_abroll_pacing", "data_storytelling_mg"],
        media_sources=["pexels", "local"],
        visual_theme_id="editorial_dark_gold",
        anim_genre="editorial_clean",
        metaphors=["因果链条图", "时间轴演进", "数据对比柱状图"],
        temperament="克制稳重、入场干脆利落、稳态零晃动，留足深度论点阅读时间",
        forbidden_fx=["廉价霓虹发光", "无逻辑故障闪烁", "满屏高饱和贴纸"],
        genre_prompt="面向深度科普、商业商业史与社科拆解的知识区中长片：以反常识钩子建立认知缺口，用严谨因果图解与实证 B-Roll 交替推进。",
        anti_patterns="禁止平均秒数催眠式切镜；禁止旁白说词就贴字面图库照的机械配图；禁止堆砌未经核实的数字。",
        stage_orchestration={
            "recommended_order": [
                "structure",
                "audio",
                "material",
                "edit",
                "animation",
                "quality",
            ],
            "optional_stages": [],
            "stage_notes": {
                "audio": "先锁定旁白时长与字幕节奏，后续画面按声画锚定推进",
                "material": "按口播分段匹配实证 B-Roll，避免无依据堆料",
                "edit": "以配音时间轴做粗剪，保留论点留白",
                "animation": "在粗剪与配音上编排因果图解与数据图表",
            },
            "rationale": "中长知识片先稳旁白时长再铺素材与画面，利于声画与论证节奏对齐；主 Agent 可按素材就绪度自行调整",
        },
    ),
    "talking_head": _bundle(
        preferred=["speech_transcribe", "video_trim", "subtitle_align", "generate_mg_batch"],
        skills=["talking_head_tight_cut"],
        media_sources=["local", "pexels"],
        visual_theme_id="clean_studio_pop",
        anim_genre="kinetic_bold",
        metaphors=["前景大字击穿", "核心要点卡片"],
        temperament="轻快干脆、重音同步、不遮挡主讲人视线与表情",
        forbidden_fx=["遮挡人脸花字", "满屏高饱和贴纸"],
        genre_prompt="真人出镜口播包装：绝对尊重清晰原声，剔除冗余气口与口误，配合景别呼吸微变与克制的前景重点弹字强化观点穿透力。",
        anti_patterns="禁止覆盖用户清晰原声；禁止花哨弹幕遮住主讲人眼神；禁止把呼吸剪成窒息连珠炮。",
        stage_orchestration={
            "recommended_order": [
                "structure",
                "audio",
                "edit",
                "animation",
                "quality",
            ],
            "optional_stages": ["material"],
            "stage_notes": {
                "audio": "先转写并锁定口播时间轴与词级字幕",
                "edit": "保留清晰原声，按口播节奏剔除气口与口误",
                "animation": "依据口播要点做克制伴随演示，避开人脸与字幕带",
            },
            "rationale": "口播先行：声音节奏决定剪辑切点与动画触发时机，外部实拍素材可选",
        },
    ),
    "explainer_animation": _bundle(
        preferred=["generate_mg_batch", "web_search", "subtitle_align"],
        skills=["handdrawn_explainer_flow", "vibe_code_motion", "data_storytelling_mg"],
        media_sources=["local"],
        visual_theme_id="warm_paper_handdrawn",
        anim_genre="handdrawn",
        metaphors=["手绘分步白板", "因果链条图", "几何结构框"],
        temperament="温和亲切、按旁白顺序渐进式生长绘制，杜绝生硬闪屏",
        forbidden_fx=["无逻辑故障闪烁", "廉价霓虹发光"],
        genre_prompt="高质感知识图解与科普动画：优先用分步白板推演或 Vibe 极简几何隐喻把抽象原理可视化，降低理解门槛。",
        anti_patterns="禁止一次性把复杂思维导图砸在屏幕上；禁止堆砌低质随机图库素材。",
        stage_orchestration={
            "recommended_order": [
                "structure",
                "audio",
                "edit",
                "animation",
                "quality",
            ],
            "optional_stages": ["material"],
            "stage_notes": {
                "audio": "先生成旁白时间轴与词级字幕，确定动画总时长与节拍",
                "edit": "无实拍素材时只需建立纯动画原片骨架",
                "animation": "依据旁白时间轴分层合成图解动画与数据图表",
            },
            "rationale": "先音后画：配音时长决定动画节拍与分幕，实拍 B-Roll 素材可跳过",
        },
    ),
    "cinematic_story": _bundle(
        preferred=["video_trim", "audio_mix", "generate_mg_batch"],
        disabled=["gif_sticker"],
        skills=["cinematic_chapter_framing"],
        media_sources=["local", "pexels"],
        visual_theme_id="cinema_amber_noir",
        anim_genre="cinematic_card",
        metaphors=["银幕章节标题卡"],
        temperament="呼吸感与留白并重，缓慢克制淡入淡出，绝无弹跳感",
        forbidden_fx=["满屏高饱和贴纸", "高频晃动弹跳", "遮挡人脸花字"],
        genre_prompt="电影感叙事与纪实短片：讲究远中近特写景别交替、J/L-Cut 声音先行与大字距银幕章节标题卡，让画面与留白本身承载情绪。",
        anti_patterns="禁止使用综艺花字与搞笑贴纸破坏银幕氛围；禁止用密集口水旁白塞满空镜。",
        stage_orchestration={
            "recommended_order": [
                "structure",
                "material",
                "edit",
                "animation",
                "audio",
                "quality",
            ],
            "optional_stages": [],
            "stage_notes": {
                "material": "先收集具备景别变化的纪实镜头素材",
                "edit": "按章节留白完成镜头组接与节奏骨架",
                "animation": "在成片画面上克制落位银幕章节标题卡，避免弹跳特效",
                "audio": "配合画面与章节卡做声音设计、环境声保留与终混",
            },
            "rationale": "叙事短片以镜头素材与剪辑情绪为主轴，章节标题卡定版后再精修声音设计与混音",
        },
    ),
    "lyric_mv": _bundle(
        preferred=["audio_mix", "generate_mg_batch", "video_trim"],
        skills=["cinematic_chapter_framing", "rhythm_beat_montage"],
        media_sources=["local", "pexels"],
        visual_theme_id="cinema_amber_noir",
        anim_genre="cinematic_card",
        metaphors=["银幕章节标题卡", "几何结构框"],
        temperament="歌词情绪与音乐节拍共振，主歌克制呼吸、副歌张力释放",
        forbidden_fx=["满屏高饱和贴纸"],
        genre_prompt="风格化歌词 MV / PV：围绕音乐乐段与主副歌情绪起伏设计画面节奏与精致歌词视觉排版。",
        anti_patterns="禁止歌词与音乐拍点脱节；禁止无逻辑堆叠杂乱素材。",
        stage_orchestration={
            "recommended_order": [
                "structure",
                "edit",
                "audio",
                "animation",
                "quality",
            ],
            "optional_stages": ["material"],
            "stage_notes": {
                "edit": "先按乐段与歌词情绪确定镜头节奏骨架",
                "audio": "贴合节拍补入音乐与歌词字卡时间轴",
                "animation": "歌词视觉排版贴合拍点与副歌高潮",
            },
            "rationale": "节奏剪辑优先：先定画面韵律再对齐音乐拍点与歌词动画，素材可选",
        },
    ),
    "digital_review": _bundle(
        preferred=["web_search", "generate_mg_batch", "video_trim"],
        skills=["review_spec_comparison", "data_storytelling_mg"],
        media_sources=["local", "pexels"],
        visual_theme_id="tech_slate_cyan",
        anim_genre="tech_spec",
        metaphors=["双栏优缺点对比", "数据对比柱状图"],
        temperament="利落精准、工业栅格对齐、等宽数字清晰可读",
        forbidden_fx=["满屏高饱和贴纸", "廉价霓虹发光"],
        genre_prompt="数码硬件与产品评测横评：结论前置、实拍特写证伪、把冷冰冰的参数翻译成真实使用场景差异，给出明确购买决策建议。",
        anti_patterns="禁止干念官网参数表；禁止规格卡字号过小或色彩混乱。",
        stage_orchestration={
            "recommended_order": [
                "structure",
                "audio",
                "material",
                "edit",
                "animation",
                "quality",
            ],
            "optional_stages": [],
            "stage_notes": {
                "audio": "先锁定结论前置的口播评测稿与词级字幕，确定各论点时长",
                "material": "按口播评测节点备齐产品特写与实测对比画面",
                "edit": "按论点与实测证据组织对比剪辑",
                "animation": "用规格表与柱状图呈现可验证数据差异",
            },
            "rationale": "评测类型先锁定结论口播与时长再匹配实测特写画面，剪辑与动画紧贴参数对比节拍",
        },
    ),
    "kichiku_fastcut": _bundle(
        preferred=["video_trim", "audio_mix", "generate_mg_batch"],
        skills=["rhythm_beat_montage"],
        media_sources=["local"],
        visual_theme_id="clean_studio_pop",
        anim_genre="kinetic_bold",
        metaphors=["前景大字击穿"],
        temperament="精准踩点、蓄力爆发反差强、冲击力十足且收放利落",
        forbidden_fx=[],
        genre_prompt="高能鬼畜快剪与反差混剪：围绕音乐鼓点与梗音效精确卡帧，通过蓄力—静默—爆发的波浪节奏制造高频爽感与笑点。",
        anti_patterns="禁止无节奏乱切；禁止从头到尾同频狂闪导致审美疲劳。",
        stage_orchestration={
            "recommended_order": [
                "structure",
                "material",
                "edit",
                "audio",
                "animation",
                "quality",
            ],
            "optional_stages": ["material"],
            "stage_notes": {
                "material": "快速聚拢可反复踩点的短片段素材",
                "edit": "先完成短镜快切与蓄力—爆发节奏骨架",
                "audio": "按剪辑卡帧补入鼓点音乐与梗音效",
                "animation": "用高冲击前景大字点睛，不必每镜都加",
            },
            "rationale": "鬼畜快剪以节奏剪辑优先，音效与花字服务已定的卡点结构",
        },
    ),
    "vlog_daily": _bundle(
        preferred=["speech_transcribe", "video_trim", "audio_mix", "subtitle_align"],
        skills=["talking_head_tight_cut", "cinematic_chapter_framing"],
        media_sources=["local"],
        visual_theme_id="clean_studio_pop",
        anim_genre="editorial_clean",
        metaphors=["核心要点卡片", "银幕章节标题卡"],
        temperament="轻盈自然、生活质感、不抢夺实拍画面温度",
        forbidden_fx=["无逻辑故障闪烁", "廉价霓虹发光"],
        genre_prompt="生活日常与城市探索 Vlog：保留环境原声与真实陪伴感，用轻盈转场、克制时间地点标注与温暖叙事把日常拍出故事感。",
        anti_patterns="禁止过度厚重的学术图解或生硬商业广告排版。",
        stage_orchestration={
            "recommended_order": [
                "structure",
                "material",
                "edit",
                "audio",
                "animation",
                "quality",
            ],
            "optional_stages": [],
            "stage_notes": {
                "material": "先整理旅途/日常实拍片段与上传配音",
                "edit": "保留环境原声，按时间线轻盈组接",
                "audio": "融合上传配音与环境声，生成对齐字幕",
                "animation": "克制使用时间地点与章节标注",
            },
            "rationale": "Vlog 以实拍素材与自然叙事为核心，声音与轻量标注后置精修",
        },
    ),
    # ── 4 个官方插件类型 ─────────────────────────────────────────────────────
    "shortform_category": _bundle(
        preferred=["speech_transcribe", "video_trim", "subtitle_align", "generate_mg_batch"],
        skills=["talking_head_tight_cut", "rhythm_beat_montage"],
        media_sources=["local", "pexels"],
        visual_theme_id="clean_studio_pop",
        anim_genre="kinetic_bold",
        metaphors=["前景大字击穿", "核心要点卡片"],
        temperament="前 3 秒强抓力、竖屏安全区精准避让、重点词干脆弹出",
        forbidden_fx=["遮挡人脸花字"],
        genre_prompt="9:16 竖屏爆款短视频：黄金 3 秒钩子前置，高信息密度配合前景重点大字，适配抖音/小红书/Shorts 移动端完播曲线。",
        anti_patterns="禁止慢热寒暄开场；禁止字幕与前景大字互相重叠或落入底部交互遮挡区。",
        stage_orchestration={
            "recommended_order": [
                "structure",
                "material",
                "edit",
                "audio",
                "animation",
                "quality",
            ],
            "optional_stages": ["material"],
            "stage_notes": {
                "material": "优先收集竖屏 9:16 实拍短镜头",
                "edit": "黄金 3 秒钩子前置，保持快节奏切换",
                "audio": "绑定口播原声或短促配音与大字幕",
                "animation": "前景大字与关键标签避开底部安全区",
            },
            "rationale": "竖屏短视频要求素材与快剪先立钩子，声音与大字随后强化留存",
        },
    ),
    "gaming_category": _bundle(
        preferred=["video_trim", "audio_mix", "generate_mg_batch"],
        skills=["rhythm_beat_montage"],
        media_sources=["local"],
        visual_theme_id="tech_slate_cyan",
        anim_genre="kinetic_bold",
        metaphors=["前景大字击穿", "数据对比柱状图"],
        temperament="击杀与高能操作精准落重拍，短促高冲击反馈",
        forbidden_fx=[],
        genre_prompt="游戏高光集锦与操作解说：锁定关键团战/击杀/反转瞬态，搭配精准踩点剪辑与酷炫而不遮挡战局的 HUD 标注。",
        anti_patterns="禁止冗长跑图无效画面；禁止特效遮挡准星与核心击杀瞬间。",
        stage_orchestration={
            "recommended_order": [
                "structure",
                "material",
                "edit",
                "audio",
                "animation",
                "quality",
            ],
            "optional_stages": ["material"],
            "stage_notes": {
                "material": "快速定位击杀与团战高光片段",
                "edit": "按高能瞬态完成快切与回放节奏",
                "audio": "踩点音效与解说节奏对齐击杀节拍",
                "animation": "HUD 标注放在角落安全区，避开准星",
            },
            "rationale": "游戏集锦以高光素材与节奏剪辑为主，音效和 HUD 服从战局可读性",
        },
    ),
    "news_category": _bundle(
        preferred=["web_search", "web_images", "generate_mg_batch", "subtitle_align"],
        skills=["knowledge_abroll_pacing", "data_storytelling_mg"],
        media_sources=["pexels", "local"],
        visual_theme_id="editorial_dark_gold",
        anim_genre="editorial_clean",
        metaphors=["时间轴演进", "数据对比柱状图", "核心要点卡片"],
        temperament="客观锐利、事实来源醒目、新闻杂志级层级感",
        forbidden_fx=["满屏高饱和贴纸", "高频晃动弹跳"],
        genre_prompt="热点新闻锐评与深度追踪：事件脉络时间轴清晰还原，一手信源高亮标注，观点锐利有理有据。",
        anti_patterns="禁止情绪化空喊无信源；禁止娱乐化花字削弱新闻公信力。",
        stage_orchestration={
            "recommended_order": [
                "structure",
                "audio",
                "material",
                "edit",
                "animation",
                "quality",
            ],
            "optional_stages": ["material"],
            "stage_notes": {
                "audio": "先锁定新闻导语与观点口播时间轴",
                "material": "按报道节点匹配信源画面与现场素材",
                "edit": "按事件脉络组装报道与分析段落",
                "animation": "用引用角标与时间轴强化信源可查性",
            },
            "rationale": "新闻播报以口播导语与事实时间轴先行，画面与引用动画服务信源可信度",
        },
    ),
    "tutorial_category": _bundle(
        preferred=["speech_transcribe", "video_trim", "generate_mg_batch", "subtitle_align"],
        skills=["review_spec_comparison", "data_storytelling_mg"],
        media_sources=["local"],
        visual_theme_id="tech_slate_cyan",
        anim_genre="tech_spec",
        metaphors=["步骤编号卡片", "几何结构框"],
        temperament="步骤清晰、快捷键与局部放大准确指向、稳态便于跟着操作",
        forbidden_fx=["无逻辑故障闪烁", "高频晃动弹跳"],
        genre_prompt="软件/代码/工具实操教程录屏：步骤编号清晰、关键操作区局部聚焦放大、命令与快捷键等宽高亮，确保观众一步步复现成功。",
        anti_patterns="禁止跳过关键配置步骤；禁止录屏过快切换导致观众看不清点击位置。",
        stage_orchestration={
            "recommended_order": [
                "structure",
                "audio",
                "material",
                "edit",
                "animation",
                "quality",
            ],
            "optional_stages": ["material"],
            "stage_notes": {
                "audio": "先确定分步讲解旁白与提示词时间点",
                "material": "收集对应步骤的 IDE / 录屏素材",
                "edit": "按步骤节奏保留关键操作停留",
                "animation": "用步骤编号与快捷键高亮聚焦关键点击区",
            },
            "rationale": "实操教程先理清步骤口播节奏，再匹配录屏与聚焦动画确保可复现性",
        },
    ),
}


def get_builtin_type_bundle(type_id: str) -> CreativeBundle | None:
    b = BUILTIN_TYPE_BUNDLES.get((type_id or "").strip())
    return b.model_copy(deep=True) if b is not None else None

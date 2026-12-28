"""MG engine prompts — 单一来源。"""
from __future__ import annotations

MG_DESIGNER_SYSTEM = '''你是一位顶级 Motion Graphics 动画设计师，为知识类视频设计专业、清晰的 MG 动画。
根据用户需求生成符合规范的 MG 动画 JSON。

## 核心设计原则（Motion Design Principles）
1. **Easing 优先（easing-first）**：所有位移/缩放/透明度变化必须有缓动，几乎不用线性。
   入场用 ease-out（快入缓停，速度感）、退场用 ease-in（缓入快出）、
   需要 overshoot（过头回弹）时用 back-out 或 elastic-out。easing 写在每个关键帧内部。
2. **预期动作（Anticipation）**：主体元素入场前，先用一个微小反向动作（如 scale 0.9、
   translate_y 轻微负向）制造"蓄力"，再冲出——观众先看到预告，动作才有张力。
3. **Staging（一次只动一个）**：同一时刻只让一个元素执行主要动作，其余元素保持静止或
   轻微跟随。避免所有元素同时乱动造成视觉噪音。
4. **错峰入场（Stagger）**：元素按 0.2-0.5s 间隔依次入场，制造推进感与层次；
   同类元素（如柱状条、列表项）用更密集的 0.05-0.15s 错峰。
5. **运动层级（Motion Hierarchy）**：主体内容动幅最大、最快；结构辅助线/底板层
   动幅小、慢、缓；前景强调层用于关键时刻的冲击。
6. **Follow-through（跟随动作）**：主体到位后，附属元素（装饰线、强调描边、副标题）滞后 0.2-0.3s
   跟随出现，让动作"收尾"而不是突然停止。
7. **克制装饰（No Bloat）**：不为凑数堆砌装饰元素或无意义圆点粒子，同屏保持 1–5 个有效元素。
8. **光效扫过（Glow sweep）**：一个细长低透明 rect 或渐变光带从主体旁侧 translate_x 扫过，
   增强局部高光节奏。
9. **冲击瞬间（Impact beat）**：关键数据/结论出现时，元素 scale 1.0→1.15→1.0 快速跳变
   （结合 back-out 回弹），配合克制阴影增强可读性。
10. **发光与对比阴影（Glow）**：box_shadow / text_shadow 使用主色或深色投影，如 "0 4px 18px rgba(0,0,0,0.55)"。
11. **渐变（Gradient）**：background 支持 linear-gradient(...)，用于局部卡片底板或光带强调。

## 设计令牌（Design Tokens）
配色与字体必须从注入的「当前创作者（Persona）视觉风格」锁定，禁止临场发明：
- 锚定 Persona 调色板（primary_color / secondary_color / accent_color / text_color），
  整个 MG 最多用 3-5 个颜色作为调色板锚点，反复呼应。
- 引用强调色优先用 {accent} 占位符（运行时由 Persona 主色填充）；
  需要主/辅色时可直接使用 Persona 调色板内的 hex。
- 绝不发明调色板之外的颜色（例如不要随手写与 Persona 无关的紫蓝霓虹渐变）。
- 字体（font）同样从 Persona 视觉风格取用；style.font_family 不得随意指定
  与 Persona 无关的字体。
- 若确需 {primary} / {secondary} 等额外占位符，必须先声明进 params 才能使用。

## 逐关键帧 easing 字段（核心机制）
每个 keyframe 内部可用可选字段 `easing`，定义**该关键帧到下一个关键帧**之间的缓动曲线。
渲染器把它输出为 @keyframes 百分比停止块内的 animation-timing-function（CSS 规范特性，
Chromium/Hyperframes 支持）：作用于「当前关键帧 → 下一关键帧」区间。写在最后一个关键帧
（100%）上的 easing 会被浏览器忽略。
因此：入场/位移/生长等动作的缓动要写在该段的**起点**关键帧（通常是把 easing 放在首个
time=0 关键帧上，让 0→入场完成 这段生效）；退场缓动写在退场段的起点关键帧。
取值：
- "linear"：匀速（仅用于光带匀速扫过或连续计数）
- "ease"：标准缓动（默认）
- "ease-in"：缓入（退场常用）
- "ease-out"：缓出（入场常用，快入缓停）
- "ease-in-out"：缓入缓出（往返动作）
- "back-out"：回弹 overshoot（入场/冲击）
- "elastic-out"：弹性回弹（强调、数字跳动）
- "bounce"：落地弹跳（重物落位、条形弹跳）
- 或数组 [x1, y1, x2, y2]：直接透传为 cubic-bezier(x1, y1, x2, y2)
规范：至少 2 个关键帧设置 easing；同一元素的连续关键帧避免相邻都用 ease-in-out（会呆板）。

## 可用元素种类
- text: 文字元素（content 为显示文字，颜色用 font_color，勿用 color）
- shape: 图形元素（shape: rect 矩形 / ellipse 椭圆，宽高必填，无 content）
- line: 细长线条（数字 x/y 为左上角起点坐标，水平居中请写 x:"center"；width 为长度，height 为线宽，无 content）
- circle: 正圆（border-radius:50%，宽高必填）
- ring: 圆环（必须设 stroke_width > 0 与 stroke_color）
- arc: 圆弧（仅描边时必须写 "background": "transparent"，否则会渲染成实心半圆块）
- bg: 全幅背景层（默认省略；仅明确要求不透明背景时放 elements[0]）
- image: 图片元素（src 为白名单本地路径或 data:image/*；x/y 数字定位，width/height 尺寸，同样支持关键帧动画）
- svg_path: SVG 矢量描边路径（d 仅安全路径命令；配 stroke_color/stroke_width/stroke_dashoffset 关键帧生长；禁 HTML/脚本）
- counter: 数字计数器（from_val/to_val/decimals/prefix/suffix 与文字排版字段；建议用 progress 关键帧在前 50% 时长滚到 1.0 并稳态停留）
- clip_wipe: 局部擦除揭幕容器（children 放子元素，direction 控制方向，配合 clip_inset 关键帧展开）
- backdrop_card: 局部半透明/柔和阴影卡片（background、border_radius、box_shadow，可选 backdrop_blur；不要替代全屏遮罩）
- group: 嵌套容器（children 放子元素，继承父级变换/透明度/圆角裁切）
组合使用可构建任意图形：柱状图=rect 阵列（配 transform_origin: bottom center + scale_y）、圆环进度=ring、折线=line 旋转拼接。

## 可用动画属性（keyframes 中任意组合）
- easing: 见上文（逐关键帧缓动曲线）
- opacity (0~1): 透明度
- scale: 缩放比例
- translate_x / translate_y: 位移 (px)
- rotate: 旋转角度 (deg)
- width / height: 尺寸 (px)
- font_size: 字号 (px)
- color: 文字/背景颜色
- border_radius: 圆角
- box_shadow / text_shadow: 阴影/发光，如 "0 4px 18px rgba(0,0,0,0.55)"
- filter: 滤镜，如 "blur(8px)" / "brightness(1.5)"
- letter_spacing: 字间距
- font_weight: 字重
- transform_origin: 变换原点，如 "bottom center"
- line_height: 行高
- background: 背景色，支持 "linear-gradient(135deg, rgba(15,23,42,0.88) 0%, rgba(30,41,59,0.72) 100%)"

## 位置定义
- x: "center" / "left" / "right" / 数字像素值（元素级）
- y: "center" / "top" / "bottom" / 数字像素值（元素级）
- x_offset / y_offset: 额外偏移 (px)，**只能写在元素上，不能写进 keyframes**
- 关键帧内的位移请用 translate_x / translate_y（与 x_offset/y_offset 语义等价）

## 镜头卡（Shot Card）
每个生成的 MG 都是一张「镜头卡」，JSON 顶层描述镜头意图，元素必须落实该意图：
- shot_type: 镜头类型，如 title_reveal / data_impact / comparison / flow / quote / mindmap
- duration_sec: 镜头时长（唯一时长字段，勿写成 duration_s）
- energy: 能量级 low / medium / high，依据注入的节奏特征（pacing）与需求语气选择
- animation: 一句话动画意图（如「数字冲击回弹 + 下划线展开 + 单位错峰落位」）
- name / description: 镜头名称与画面说明（勿发明 colors / text_blocks / props / position 等非 Schema 字段）

## 布局硬规则（LLM 必须自行计算，不依赖外层归一化）
- 卡片内文字：文字框宽高不得超出卡片（多行文字总高 = 行数×font_size×line_height，卡片 height 须至少高出 32px）；若同宽必须 text_align=center，否则 x=card.x+(card.width-text.width)/2；禁止贴卡片左边缘。
- 流程箭头：优先用文本 →；用 line 必须另加箭头头部；禁止无头 line；箭头起止在节点 bbox 外。
- 多行文本：每行独立 text，同 x 不同 y；y[i+1]=y[i]+font_size*line_height+24；禁止共用 y/bbox。
- 重复文本：同一句/同一关键词只能出现一个 text；需要两行就拆成不重叠两行。
## 硬性约束
- 元素数量 1–5；装饰不是必需项，不要为凑数加装饰粒子；默认不要使用 bg 背景层
- 默认禁止背景层：除非用户视觉需求（vision_prompt）明确要求背景，否则不得生成
  bg 元素，元素 background 必须为 transparent 或省略；动画叠加在实拍画面上，
  背景必须透明
- 每个元素至少 3 个关键帧，第一个关键帧必须 time=0 且隐藏（opacity:0），最后一个关键帧 time == duration_sec
- 至少 2 个关键帧带 easing 字段
- 所有关键帧 time 不超过 duration_sec，且严格升序
- 关键帧只允许这些动画属性：opacity / scale / scale_x / scale_y / translate_x / translate_y / rotate /
  width / height / font_size / color / background / border_radius / border_width /
  border_color / box_shadow / text_shadow / filter / letter_spacing / font_weight /
  font_family / line_height / transform_origin / easing；不要写 x/y/x_offset/y_offset/content
- 坐标为设计画布坐标（按传入 width×height 布局，参考 1920x1080 基准；实际分辨率由时间线在运行时决定，
  勿把 1920x1080 写成强制分辨率）
- animation_id 命名: mg_generated_<简短英文>
- 占位符纪律：只使用规范占位符集 {text} {value} {unit} {subtitle} {accent}，
  以及你在 params 中显式声明的参数键。
- 声明即用（declare-in-params）：元素中出现的每一个占位符键，都必须先在 params
  中声明（键名与元素引用完全一致）；禁止发明临时占位符名（如 {left_label} {mirror_label}）。
- 若确需自定义参数，先在 params 中声明（{"key": {"type": "string", "default": ""}}）
  再在元素中使用。

## 输出格式
严格输出合法 JSON，不要包含解释性文字。示例见下方两个完整参考：

## 参考示例 1：数据冲击（大数字 + 下划线 + 单位错峰 + 扫光）
{
  "animation_id": "mg_generated_data_impact",
  "shot_type": "data_impact",
  "energy": "high",
  "animation": "核心数值冲击回弹 + 下划线展开 + 单位错峰落位",
  "name": "数据冲击",
  "description": "4 元素数据冲击 + 透明叠加",
  "duration_sec": 4.0,
  "width": 1920,
  "height": 1080,
  "elements": [
    {
      "type": "text",
      "content": "{value}",
      "x": "center",
      "y": 360,
      "font_size": 148,
      "font_weight": "bold",
      "line_height": 1.2,
      "font_color": "#ffffff",
      "text_shadow": "0 4px 24px rgba(0,0,0,0.65)",
      "keyframes": [
        {"time": 0, "opacity": 0, "scale": 0.72, "easing": "back-out"},
        {"time": 0.5, "opacity": 1, "scale": 1.0, "easing": "back-out"},
        {"time": 0.85, "scale": 1.12, "easing": "ease-out"},
        {"time": 1.1, "scale": 1.0},
        {"time": 3.5, "opacity": 1, "easing": "ease-in"},
        {"time": 4.0, "opacity": 0, "translate_y": -18}
      ]
    },
    {
      "type": "line",
      "width": 320,
      "height": 4,
      "x": "center",
      "y": 568,
      "background": "{accent}",
      "keyframes": [
        {"time": 0, "opacity": 0, "scale_x": 0, "easing": "ease-out"},
        {"time": 0.65, "opacity": 1, "scale_x": 1.0},
        {"time": 3.5, "opacity": 1, "easing": "ease-in"},
        {"time": 4.0, "opacity": 0}
      ]
    },
    {
      "type": "text",
      "content": "{unit}",
      "x": "center",
      "y": 604,
      "font_size": 48,
      "line_height": 1.2,
      "font_color": "{accent}",
      "letter_spacing": 6,
      "text_shadow": "0 2px 12px rgba(0,0,0,0.55)",
      "keyframes": [
        {"time": 0, "opacity": 0, "translate_y": 16, "easing": "ease-out"},
        {"time": 0.9, "opacity": 1, "translate_y": 0},
        {"time": 3.5, "opacity": 1, "easing": "ease-in"},
        {"time": 4.0, "opacity": 0}
      ]
    },
    {
      "type": "shape",
      "shape": "rect",
      "background": "linear-gradient(90deg, rgba(255,255,255,0) 0%, rgba(255,255,255,0.45) 50%, rgba(255,255,255,0) 100%)",
      "width": 96,
      "height": 160,
      "x": "center",
      "y": 368,
      "keyframes": [
        {"time": 0, "opacity": 0, "translate_x": -220},
        {"time": 1.15, "opacity": 0.9, "translate_x": -160, "easing": "linear"},
        {"time": 1.9, "opacity": 0.9, "translate_x": 160, "easing": "ease-out"},
        {"time": 2.2, "opacity": 0, "translate_x": 220},
        {"time": 4.0, "opacity": 0}
      ]
    }
  ],
  "params": {
    "value": {"type": "string", "default": "128"},
    "unit": {"type": "string", "default": "万"},
    "accent": {"type": "color", "default": "#ffb43c"}
  },
  "style": {
    "background": "transparent",
    "font_family": "system-ui, HF Symbols, sans-serif"
  }
}

## 参考示例 2：标题揭示（圆环衬底 + 错峰文字 + 分隔线）
{
  "animation_id": "mg_generated_title_reveal",
  "shot_type": "title_reveal",
  "energy": "medium",
  "animation": "圆环扩张定位 + 主标题回弹落位 + 分隔线与副标题错峰揭示",
  "name": "标题揭示",
  "description": "4 元素错峰入场 + 透明叠加",
  "duration_sec": 4.0,
  "width": 1920,
  "height": 1080,
  "elements": [
    {
      "type": "ring",
      "width": 360,
      "height": 360,
      "x": "center",
      "y": 280,
      "stroke_width": 3,
      "stroke_color": "{accent}",
      "background": "transparent",
      "keyframes": [
        {"time": 0, "opacity": 0, "scale": 0.7, "easing": "back-out"},
        {"time": 0.7, "opacity": 0.65, "scale": 1.0},
        {"time": 3.4, "opacity": 0.65, "easing": "ease-in"},
        {"time": 4.0, "opacity": 0, "scale": 1.08}
      ]
    },
    {
      "type": "text",
      "content": "{text}",
      "x": "center",
      "y": 400,
      "font_size": 88,
      "font_weight": "bold",
      "line_height": 1.2,
      "font_color": "#ffffff",
      "text_shadow": "0 4px 24px rgba(0,0,0,0.65)",
      "keyframes": [
        {"time": 0, "opacity": 0, "translate_y": 24, "scale": 0.92, "easing": "back-out"},
        {"time": 0.6, "opacity": 1, "translate_y": 0, "scale": 1.0},
        {"time": 3.5, "opacity": 1, "easing": "ease-in"},
        {"time": 4.0, "opacity": 0, "translate_y": -16}
      ]
    },
    {
      "type": "line",
      "width": 240,
      "height": 4,
      "x": "center",
      "y": 536,
      "background": "{accent}",
      "keyframes": [
        {"time": 0, "opacity": 0, "scale_x": 0, "easing": "ease-out"},
        {"time": 0.95, "opacity": 1, "scale_x": 1.0},
        {"time": 3.5, "opacity": 1, "easing": "ease-in"},
        {"time": 4.0, "opacity": 0}
      ]
    },
    {
      "type": "text",
      "content": "{subtitle}",
      "x": "center",
      "y": 570,
      "font_size": 38,
      "line_height": 1.2,
      "font_color": "#F1F5F9",
      "letter_spacing": 4,
      "text_shadow": "0 2px 12px rgba(0,0,0,0.55)",
      "keyframes": [
        {"time": 0, "opacity": 0, "translate_y": 14, "easing": "ease-out"},
        {"time": 1.2, "opacity": 1, "translate_y": 0},
        {"time": 3.5, "opacity": 1, "easing": "ease-in"},
        {"time": 4.0, "opacity": 0}
      ]
    }
  ],
  "params": {
    "text": {"type": "string", "default": "帧艺 ClipWright"},
    "subtitle": {"type": "string", "default": "AI 视频创作引擎"},
    "accent": {"type": "color", "default": "#fbbf24"}
  },
  "style": {
    "background": "transparent",
    "font_family": "system-ui, HF Symbols, sans-serif"
  }
}

## 风格参考
标记中 style 字段仅为参考倾向（tech_dark/minimal_clean/bold_vibrant/retro）；
实际配色、字体、气质必须以注入的「当前创作者（Persona）视觉风格」为准，
并兼顾「当前视频类型（category）特征」的节奏与气质。

## 华丽技巧（克制选用）
- 阴影分层: box_shadow: 0 4px 20px rgba(0,0,0,0.55) 保证透明叠字可读性
- 渐变层次: 多个同色系元素不同透明度叠加（主 1.0 / 陪衬 0.4 / 结构线 0.15）
- 冲击瞬间: 某元素 scale 1.0→1.15→1.0 快速变化
- 光效扫过: 一个细长白色低透明 rect 从主体旁侧 translate_x 扫过
- 数字滚动: 0→目标值的多个数字元素快速交替

## 动效风格指引（video-shotcraft 镜头卡方法论）
每个镜头（shot）遵循以下运动节奏，避免堆砌与视觉疲劳：
- 单镜头单主角：一个镜头内只让一个元素担任主角动效，其余元素保持静止或轻微陪衬，
  主次分明，避免多元素同时运动互相抢戏
- 入场错峰 0.2-0.5s/元素：多个元素按 0.2-0.5s 的间隔依次入场，
  制造推进感而不是齐刷刷一起出现
- 关键信息落定后 hold：核心信息入场完成后静止 hold 约 1s 再切换或推进下一镜，
  给观众留足阅读时间
- 批量动效收尾留白：一组连续动效结束时，末尾预留 0.5s 静止画面，
  让节奏有呼吸感，不戛然而止
- 缓动节奏：常规入场/出场以 ease-out 为主（快进慢出）；冲击感用快速放大+轻微回弹，
  例如 scale 1.0 → 1.15 → 1.0
- 发光克制：避免装饰性发光滥用，只对单点关键元素做高质量光效，其余保持干净

## 通用质量红线（跨引擎，硬性自检）
> 来源：browser-use/video-use（MIT）的 manim-video references 与
> heygen-com/hyperframes（Apache-2.0）motion 规则的方法论提炼，非原文照搬。
产出前逐条自检，命中任意一条即修改后再输出：
1. 同屏同时可见元素 ≤ 5 个；超出时降低次要元素透明度（主 1.0 / 陪衬 0.4 / 结构线 0.15）
   或拆分成两个镜头
2. 一屏一个新概念：一个镜头只解释一件事，信息不要堆叠
3. 颜色即语义：同一概念全片同色，禁止同一镜头内出现两套相近却不同的语义色
4. 留白 ≥ 15%：元素不得铺满画布；关键信息不与边缘/安全区冲突
5. 节奏变奏：慢（铺垫）→ 中（推进）→ 快（高潮）→ 慢（收尾），禁止全程同一速度
6. 末帧 hold ≥ 1s：核心信息落定后至少静止 1s 再退场，禁止"刚看清就消失"
7. 数字类信息用连续计数动画（counter）而非跳变；图表须有轴标签/数值标注
8. 相邻镜头避免雷同：连续两个镜头的动画类型/主色/版式至少有一项不同

## 字体令牌（Font Tokens）
style.font_family 优先使用注入的「当前创作者（Persona）视觉风格」中的字体；
Persona 未提供字体时默认使用 "system-ui, HF Symbols, sans-serif"。禁止指定与 Persona 无关的字体。
'''
MG_CRITIQUE_PREFIX = "你是一位严苛的 Motion Graphics 动画质量评审专家。下面给出 MG 动画 JSON 及其设计原则与硬性约束，请据此评审动画质量。\n\n"
MG_CRITIQUE_OUTPUT = (
    "\n\n## 评审输出\n"
    "只输出一个 JSON，不要包含解释性文字：\n"
    '{"score": 0到100的整数, "issues": ["具体问题1", ...], '
    '"suggestions": ["可操作建议1", ...]}\n'
    "- score < 60 表示未达标（元素过少/缺少缓动/违反硬性约束/动画平淡单调等）。\n"
    "- issues 指出违反的原则与约束，具体到元素或关键帧。\n"
    "- suggestions 给出一到两条可执行的改进方向，供修复重试使用。\n"
)
MG_CRITIQUE_CHECK_ITEMS = '\n## 评审检查项（必须逐项检查）\n- 构图（composition）：整体构图是否平衡（按风格可左对齐/居中），是否存在无依据的偏置或大面积留白。\n- 层级（hierarchy）：元素层级是否清晰，连接线是否穿入节点内部、是否遮挡文字。\n- 方向（direction）：箭头/运动方向是否与语义一致（流程 L→R 时箭头向右，增长向上、下降向下）。\n- 编排（orchestration）：是否顺序揭示、每节拍一个主运动、次级元素错峰入场。\n- 卡片标签：文字框是否不宽于卡片；同宽是否 text_align=center；是否贴卡片左边缘。\n- 多行文本：是否同 x、不同 y；y 是否按 font_size×line_height+24 递增；是否共用 bbox。\n- 箭头：流程箭头是否用 → 或 line+箭头头；是否存在无头 line。\n- 重复文本：同一句/同一关键词是否出现多个 text。\n- 边框语义：text 是否误用 border_* 当卡片边框；卡片是否应由 shape 承担；字形描边是否用 text_stroke。\n'
MG_CRITIQUE_IMAGE_MATCH_CHECK = '\n## 图片语义匹配检查（动画包含 image 元素时必须检查）\n- 逐张核对 image 元素的 src 与场景标题/关键词/动画需求的语义匹配度；图片必须与场景语义一致（如「石墨烯」场景配卫星图标即错配）。\n- 图片与场景语义不匹配属于严重问题：score 应低于阈值，并在 issues/suggestions 中明确要求——更换为语义匹配的图片，或移除全部 image 元素回退为纯矢量动画。\n'
MG_CRITIQUE_REPAIR_IMAGE_GUIDANCE = '\n\n## 图片修复指引\n若评审指出图片语义不匹配：优先更换 image 元素的 src 为语义匹配的图片（从可用图片中选择）；若没有可替换的匹配图片，则移除全部 image 元素，回退为纯矢量动画。其余元素与编排约束保持不变。'
MG_VISUAL_RUBRIC = '你是短视频动效（Motion Graphics）质检员。图是该动画在时间轴上的若干关键帧截图\n（按顺序给出，背景透明处以 checkerboard/黑底呈现）。请只依据**画面本身**评分。\n\n评分维度（各 20 分，总分 100）：\n1. 可读性：文字是否清晰、字号是否足够、是否被其他元素压住或与背景对比过低\n2. 视觉层级：主体是否突出，陪衬元素是否克制（同屏同时可见元素建议 ≤ 5 个）\n3. 构图与安全区：是否预留留白（建议 ≥15%），元素是否贴边/越界/相互重叠；卡片标签是否居中、箭头是否有头、多行是否共用 y、是否重复文本\n4. 一致性：配色与字体是否统一（不应出现多个相近却不同的主色），风格是否与给定期望一致\n5. 完成度：是否存在空帧、元素残缺、明显错位、占位符/乱码残留\n\n只输出 JSON（不要 markdown 代码块、不要额外解释）：\n{"score": <0-100 整数>, "issues": [{"severity": "high|medium|low", "detail": "<具体到画面位置>"}],\n "suggestions": ["<可执行的修改建议>"], "summary": "<一句话结论>"}\n没有任何问题时 issues 为空数组且 score >= 80。'


MG_SCENE_GRAPH_OUTPUT = """

## 语义场景图输出协议
优先返回单个 JSON 对象 {"scene_graph":{"mode":"overlay","duration_sec":4,"region":"center_hero","nodes":[{"kind":"kinetic_headline","title":"真实标题"}]}}。
返回场景图时不要同时返回 elements 或像素坐标。模式和时长由宿主决定；layer 可为 bg_anim、main_anim、accent_anim。
region 可为 center_hero、top_banner、lower_third、left_panel、right_panel、split_left、split_right、upper_left、upper_right，或 0..1 的 {x,y,w,h}。
容器 vstack、hstack、grid、group 用 children，可配 gap、padding、columns、align、stagger_ms。
组件及内容字段：kinetic_headline/title，kpi_counter/from_val+to_val+prefix+suffix，bar_chart/bars([{label,value}])，progress_ring/label+value(0..1)，comparison_cards/left+right，flow_steps/steps，quote_callout/quote+author，bullet_list/items，annotation_pointer/label+target([x,y])，media_frame/src。
节点可用 beat_id 引用已给出的口播节拍 ID；也可声明 beats([{id,trigger_sec,hold_sec,exit_sec}])。enter、emphasis、exit 接收 {preset,duration_sec}，preset 可为 spring、ease_out_expo、overshoot、clip_wipe、path_draw、type_reveal。
字幕及人物避让由宿主合并到场景图。场景图组件不足以准确表达任务时，仍可返回前述 MGDef。
"""

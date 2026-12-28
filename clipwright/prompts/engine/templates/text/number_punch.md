# 数字冲击（number_punch）

## Intent

用一个数字承担整段的信息量：数字要准、单位要贴、读得完。

## Semantic constraints

- `number_kind=countable|identifier`：`countable`（数量，原文给单位）才允许从 0 计数；
  `identifier`（日期/版本号/编号）必须用原值揭示，禁止从 0 滚上去
- 主数字必须精确出现在源文本里；单位紧邻数字，不单独飞入
- 单片段只有 1 个主数字；文本 ≤9 字（含单位）
- 禁止落入底部字幕带，主数字与单位底边 ≤ height - 160px（1080p 下 ≤920px）

## Composition

数字占画面高 18%–24%（1080p 下 font_size 约 192–240）；单位位于数字下方或右下方且不与数字重叠，字号约主数字 30%；
整体垂直居中偏上；背景保持实拍可见。

## Motion

阶段表（片段 1.6s）：

| 阶段 | t_start | t_end | 目标 | 属性起止 |
|---|---|---|---|---|
| 入场 | 0 | 0.35 | 主数字 | opacity 0→1、scale 0.92→1.0（ease-out-cubic） |
| 落定 | 0.35 | 0.9 | 主数字 | scale 1.0 不变（读数时间） |
| 收束 | 0.8 | 0.9 | 主数字+单位 | scale 1.0→1.015→1.0（ease-out，极轻微，收住画面） |
| 静止 | 0.9 | 1.6 | 主数字+单位 | 无变化 |

逐值跳数与单位错峰层属于 MG HTML 能力（`mg_data_counter`），drawtext 只做整体 scale/opacity。

## Anti-patterns

- 日期/版本号从 0 计数（`identifier` 违规）
- 裸数字没有单位
- 主数字小于画面高 18%
- 同一片段塞两个数字抢焦点

## Example

```json
{
  "animation_id": "number_punch",
  "width": 1920,
  "height": 1080,
  "duration_sec": 1.6,
  "style": {
    "background": "transparent",
    "font_family": "system-ui, HF Symbols, sans-serif"
  },
  "elements": [
    {
      "type": "text",
      "content": "23.5",
      "x": "center",
      "y": 360,
      "font_size": 192,
      "font_color": "#F8FAFC",
      "font_weight": "bold",
      "line_height": 1.2,
      "text_shadow": "0 4px 12px rgba(0,0,0,0.82)",
      "keyframes": [
        {
          "time": 0,
          "opacity": 0,
          "scale": 0.92,
          "easing": "ease-out"
        },
        {
          "time": 0.35,
          "opacity": 1,
          "scale": 1.0,
          "easing": "linear"
        },
        {
          "time": 0.7,
          "opacity": 1,
          "scale": 1.0,
          "easing": "ease-out"
        },
        {
          "time": 0.8,
          "opacity": 1,
          "scale": 1.015,
          "easing": "ease-out"
        },
        {
          "time": 0.9,
          "opacity": 1,
          "scale": 1.0,
          "easing": "linear"
        },
        {
          "time": 1.6,
          "opacity": 1,
          "scale": 1.0
        }
      ]
    },
    {
      "type": "text",
      "content": "分钟",
      "x": "center",
      "y": 616,
      "font_size": 56,
      "font_color": "#00A6A6",
      "font_weight": "bold",
      "line_height": 1.2,
      "text_shadow": "0 4px 10px rgba(0,0,0,0.78)",
      "keyframes": [
        {
          "time": 0,
          "opacity": 0,
          "translate_y": 8,
          "easing": "ease-out"
        },
        {
          "time": 0.2,
          "opacity": 0,
          "translate_y": 8,
          "easing": "ease-out"
        },
        {
          "time": 0.5,
          "opacity": 1,
          "translate_y": 0,
          "easing": "linear"
        },
        {
          "time": 1.6,
          "opacity": 1,
          "translate_y": 0
        }
      ]
    }
  ],
  "text_animation": {
    "style": {
      "font": "system-ui, HF Symbols, sans-serif",
      "font_size": 192,
      "font_weight": "bold",
      "letter_spacing": 0,
      "text_align": "center",
      "fill": "#F8FAFC",
      "box": false,
      "stroke_width": 0,
      "stroke_color": "#000000",
      "shadow_x": 0,
      "shadow_y": 4,
      "shadow_blur": 12,
      "shadow_color": "rgba(0,0,0,0.82)",
      "position": "center",
      "offset_x": 0,
      "offset_y": 0
    },
    "motion": {
      "type": "scale_in",
      "reveal_sec": 0.5
    },
    "display_sec": 1.6,
    "duration_reason": "核心大数字与单位错峰入场 0.5s、轻微收束至 0.9s 后静置 0.7s 供读者看清数值与单位"
  }
}
```

## Style reference

style_modules: [S8, S4]

主画风 S8 发布会数字（`prompts/styles/S8.md`）：单一大数字、单位贴近、入后留读数时间；
备选 S4 图表生长（有真实数值对比时）。

## Constants

| 常量 | 值 |
|---|---|
| 画布 | 动态画布（默认 1920 x 1080，按实际 width × height 布局；字号按 `font_size * width / 1920` 适配） |
| 字幕带 | 底部 160px；所有元素底边 ≤ height - 160px（1080p 下 ≤920px） |
| 单行字数上限 | ≤14 字 |
| 元素数上限 | ≤3（含装饰） |
| 片段时长 | min_duration=0.8，max_duration=8.0；关键帧 ≤ 实际 duration_sec |
| 安全区 | x=8%–92%，y=8%–85% |

## Output

只输出一个 JSON 对象（顶层含 `animation_id` / `duration_sec` / `width` / `height` / `style` / `elements` / `text_animation`；元素平铺字段 `type` / `content` / `x` / `y` / `font_size` / `font_color` / `font_weight` / `line_height` / `text_shadow` / `keyframes`，禁止使用 `props` 嵌套或 `position` 字段）。
关键帧为 `{"time": 秒, <属性>: 值, ...}` 的升序数组，每个元素至少 2 帧（推荐 ≥3 帧），首帧 `time=0`、末帧 `time=duration_sec`；不加围栏、不加注释、不写"其余同上"。

## Self-check

- [ ] 关键帧 time 全部落在 0–duration_sec，且严格升序。
- [ ] 元素数 ≤3，单行 ≤14 字，底边 ≤ height - 160px，不压字幕带。
- [ ] 主体至少一个属性真在变（opacity/scale/translate 之一），不是只加装饰。
- [ ] 末段静止 ≥0.6s，动画在 1.2s 内完成。
- [ ] 每个事实值都能追到旁白/原文；同输入两次生成的关键帧时间完全一致。

## Fallback

1. 解析失败按裸 JSON → ```json 围栏 → 首个 `{` 至末个 `}` 依次重试。
2. 结构问题交给 `_normalize`：时长钳制、关键帧夹取到片段内、元素截断到 3 个、文字键收敛到 `content`。
3. 校验（`validate_text_def`）失败最多重试 2 次；仍失败返回失败并走模板/降级 kind。
4. 文本超长先语义摘要，禁止静默截断；与字幕带冲突时先移 upper/center，再减元素。
5. 降级必须记 type_id、prompt_version、失败字段与 fallback kind；不得把回退说成生成成功。
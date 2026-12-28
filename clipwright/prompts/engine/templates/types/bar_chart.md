# 柱状对比（bar_chart）

## Intent

用柱高比较**同一量纲**的几个值，让读者一眼看出高低差，而不是读数字。

## Semantic constraints

- 每根柱必须同时有 `label`、`value`、`unit`、`source_ref`；缺任一 → 不画该柱
- 柱子数量 2–6；同一张图只能同一单位（元/人/次…），混单位就拆图
- 只允许零基线；排序只在该类型语义允许时使用（对比可不排序，排名才排序）
- 数值来自原文/数据表，不估算、不四舍五入到"好看"的数

## Composition

绘图区占画面 x=12%–88%、y=20%–70%；同宽柱、间距 = 柱宽 0.4 倍；轴标签 24–28px；
数值标签置于柱顶上方 ≥24px；所有元素底边 ≤ height - 160px（避开底部 15% 字幕带）；配色用所选风格模块 2 色 + 1 强调色。

## Motion

阶段表（片段 3.0s）：

| 阶段 | t_start | t_end | 目标 | 属性起止 |
|---|---|---|---|---|
| 轴 | 0 | 0.3 | 轴元素 | opacity 0→1、scale_x 0→1 |
| 柱体生长 | 0.3 | 1.5 | 每根柱 | transform_origin: bottom center，scale_y 0→1（错峰 0.12–0.22s） |
| 数值标签 | 1.1 | 1.7 | 独立 text 标签 | opacity 0→1（跟随各自柱，位于柱顶上方） |
| 静止 | 1.7 | 3.0 | 全部 | 无变化 |

按输入顺序生长，不改数据顺序；末段静止 ≥0.6s；面积/渐变填充属于 MG HTML 能力，可选项不写进关键帧。

## Anti-patterns

- 把「数据对比，垂直柱状图」这种**类型描述**当数据输入
- 无来源的柱、无单位的裸数字
- 非零基线（视觉夸张）
- 混单位同图比较
- 柱数 >6 还硬画

## Example

```json
{
  "animation_id": "bar_chart",
  "width": 1920,
  "height": 1080,
  "duration_sec": 3.0,
  "style": {
    "background": "transparent",
    "font_family": "system-ui, HF Symbols, sans-serif"
  },
  "params": {},
  "elements": [
    {
      "type": "line",
      "x": 960,
      "y": 760,
      "width": 1200,
      "height": 3,
      "background": "#3A86FF",
      "keyframes": [
        {
          "time": 0,
          "opacity": 0,
          "scale_x": 0,
          "easing": "ease-out"
        },
        {
          "time": 0.3,
          "opacity": 1,
          "scale_x": 1.0,
          "easing": "linear"
        },
        {
          "time": 3.0,
          "opacity": 1,
          "scale_x": 1.0
        }
      ]
    },
    {
      "type": "shape",
      "shape": "rect",
      "x": 640,
      "y": 440,
      "width": 160,
      "height": 320,
      "background": "#3A86FF",
      "border_radius": 6,
      "transform_origin": "bottom center",
      "keyframes": [
        {
          "time": 0,
          "opacity": 0,
          "scale_y": 0,
          "easing": "ease-out"
        },
        {
          "time": 0.3,
          "opacity": 1,
          "scale_y": 0,
          "easing": "ease-out"
        },
        {
          "time": 1.2,
          "opacity": 1,
          "scale_y": 1.0,
          "easing": "linear"
        },
        {
          "time": 3.0,
          "opacity": 1,
          "scale_y": 1.0
        }
      ]
    },
    {
      "type": "text",
      "content": "A 方案 1200 次",
      "x": 600,
      "y": 384,
      "width": 240,
      "text_align": "center",
      "font_size": 28,
      "font_color": "#F8FAFC",
      "font_weight": "bold",
      "line_height": 1.2,
      "text_shadow": "0 2px 8px rgba(0,0,0,0.75)",
      "keyframes": [
        {
          "time": 0,
          "opacity": 0
        },
        {
          "time": 1.1,
          "opacity": 0,
          "easing": "ease-out"
        },
        {
          "time": 1.5,
          "opacity": 1,
          "easing": "linear"
        },
        {
          "time": 3.0,
          "opacity": 1
        }
      ]
    },
    {
      "type": "shape",
      "shape": "rect",
      "x": 1040,
      "y": 520,
      "width": 160,
      "height": 240,
      "background": "#FFBE0B",
      "border_radius": 6,
      "transform_origin": "bottom center",
      "keyframes": [
        {
          "time": 0,
          "opacity": 0,
          "scale_y": 0,
          "easing": "ease-out"
        },
        {
          "time": 0.5,
          "opacity": 1,
          "scale_y": 0,
          "easing": "ease-out"
        },
        {
          "time": 1.4,
          "opacity": 1,
          "scale_y": 1.0,
          "easing": "linear"
        },
        {
          "time": 3.0,
          "opacity": 1,
          "scale_y": 1.0
        }
      ]
    },
    {
      "type": "text",
      "content": "B 方案 900 次",
      "x": 1000,
      "y": 464,
      "width": 240,
      "text_align": "center",
      "font_size": 28,
      "font_color": "#F8FAFC",
      "font_weight": "bold",
      "line_height": 1.2,
      "text_shadow": "0 2px 8px rgba(0,0,0,0.75)",
      "keyframes": [
        {
          "time": 0,
          "opacity": 0
        },
        {
          "time": 1.3,
          "opacity": 0,
          "easing": "ease-out"
        },
        {
          "time": 1.7,
          "opacity": 1,
          "easing": "linear"
        },
        {
          "time": 3.0,
          "opacity": 1
        }
      ]
    }
  ]
}
```

## Style reference

style_modules: [S4, S3]

主画风 S4 图表生长（`prompts/styles/S4.md`）：深底、蓝黄数据色、按阅读顺序生长；
备选 S3 极简几何（单色 + 一个强调）。渐变/阴影按需走 MG HTML，mg_fastpath 不支持时降级纯色。

## Constants

| 常量 | 值 |
|---|---|
| 画布 | 按实际传入的 `width x height` 等比布局（默认参考 1920 x 1080） |
| 字幕带 | 底部字幕带（约画布高度 15%，1080p 下 160px）；所有元素底边 ≤ height - 160px |
| 节点/柱/点上限 | ≤6（可读性优先，超过就拆片段） |
| 片段时长 | min_duration=1.5，max_duration=12.0 |
| 安全区 | x=8%–92%，y=8%–85% |

## Output

只输出一个平铺 MGDef JSON 对象：顶层含 `animation_id` / `duration_sec` / `width` / `height` / `style` / `params` / `elements`；
元素平铺字段 `type` / `x` / `y` / `width` / `height` / `background`（或 `shape`）及 `text` 专用 `content` / `font_size` / `font_color` / `line_height` / `keyframes`（禁止 `props` 包裹或 `position` 字段，非 `text` 元素禁止写 `content`）。
关键帧为升序 `{"time": 秒, <属性>: 值, ...}`，每元素至少 2 帧（首帧 `time=0`、末帧 `time=duration_sec`）。禁止注释、围栏、"其余同上"。

## Self-check

- [ ] 每个数值/标签都能追到 `source_ref`；没有来源的不画。
- [ ] 元素数、坐标都在安全区内，底边 ≤ height - 160px，不压字幕带。
- [ ] 关键帧 time 在 0–duration_sec 内且升序；末段静止 ≥0.6s。
- [ ] 同输入两次生成的结构与时间点一致（无随机）。
- [ ] 只用了 MG validator 支持的属性与 easing（linear / ease / ease-in / ease-out / ease-in-out / back-out / elastic-out / bounce）。
## Fallback

1. 解析失败按裸 JSON → ```json 围栏 → 首个 `{` 至末个 `}` 依次重试。
2. `_normalize` 负责结构收敛（时长钳制、关键帧夹取、元素截断到 6）；归一化不等于语义修复。
3. `validate_mg_json` 失败最多重试 2 次；仍失败返回显式错误（记录 `type_id`、`prompt_version` 与失败原因），不降级到旧模板。
4. 数据点不足（<2 柱 / 缺单位 / 缺来源）：不画数值柱图，改强调文字或并列对比，并在结果里说明原因。
5. 失败/降级必须记 `type_id`、`prompt_version`、失败字段与原因；不得把失败/回退描述成生成成功。

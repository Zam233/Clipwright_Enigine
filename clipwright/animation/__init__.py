"""Animation 系统 — 基于 JSON 规范的动画引擎。

## 架构

```
AnimationRegistry          ← 存所有 AnimationDef（onscreen + transition）
  ├── builtin.py            ← 内置动画（12 onscreen + 10 transition）
  ├── plugins/              ← 第三方插件注册新动画
  └── spec.json             ← JSON 格式定义

AnimationAgent             ← 解析 Persona 配置 → 选择动画 → 编排序列
```

## 用法

```python
from clipwright.animation import AnimationRegistry

# 注册动画
AnimationRegistry.register(my_anim_def)
```
"""

from clipwright.animation.builtin import register_builtin_animations
from clipwright.animation.catalog import AnimationCatalog
from clipwright.animation.registry import AnimationRegistry

__all__ = [
    "AnimationCatalog",
    "AnimationRegistry",
    "register_builtin_animations",
]

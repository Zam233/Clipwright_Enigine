"""MG 动画渲染器 — 将 MG JSON 定义转为 HTML/CSS/JS 动画，供 Hyperframes 渲染。

MG 动画 JSON 格式:
{
  "animation_id": "mg_title_reveal",
  "name": "标题揭示",
  "duration_sec": 3.0,
  "width": 1920, "height": 1080,
  "elements": [
    {"type": "text", "content": "{text}", "x": "center", "y": "center",
     "keyframes": [{"time": 0, "opacity": 0, "scale": 0}, ...]},
    {"type": "shape", "shape": "rect", "color": "#4f8cff", ...}
  ],
  "params": {"text": {"type": "string"}},
  "style": {"background": "...", "font_family": "..."}
}
"""

from __future__ import annotations

import base64
import json
import math
import mimetypes
import re
import urllib.parse
from pathlib import Path
from typing import Any

from clipwright.animation.hf_timeline import timeline_script
from clipwright.config import logger


# The registered CSS property follows the same WAAPI easing and seek as opacity.
# Only formatted text needs a DOM write after sampling the paused animations.
_COUNTER_JS = """(function(){
  const timeline = window.__timelines.main;
  const counters = Array.from(document.querySelectorAll('[data-counter]'), el =>
    [el, JSON.parse(el.dataset.counter)]);
  if (!counters.length) return;
  const seek = timeline.seek;
  timeline.seek = function(t){
    seek(t);
    for (const [el, spec] of counters) {
      const p = Math.max(0, Math.min(1, Number(getComputedStyle(el).getPropertyValue('--mg-progress'))));
      const value = (1-p)*spec.from_val + p*spec.to_val;
      el.textContent = spec.prefix + value.toFixed(spec.decimals) + spec.suffix;
    }
  };
  timeline.seek(0);
})();"""


def _camera_group(camera, elements, width, height, duration):
    frames = camera.get('keyframes') or [
        dict(time=0, zoom=camera.get('zoom_from', 1), easing=camera.get('easing', 'linear')),
        dict(time=duration, zoom=camera.get('zoom_to', 1), pan_x=camera.get('pan_x', 0), pan_y=camera.get('pan_y', 0)),
    ]
    stops = []
    pose = dict(zoom=1, pan_x=0, pan_y=0)
    for frame in frames:
        pose.update(frame)
        stops.append(dict(time=frame['time'], scale=pose['zoom'], translate_x=pose['pan_x'],
                          translate_y=pose['pan_y'], easing=frame.get('easing', 'linear')))
    return dict(type='group', x=0, y=0, width=width, height=height, keyframes=stops, children=elements)


class MGRenderer:
    """MG 动画渲染器 — MG JSON → HTML 字符串。"""

    # 命名曲线 → CSS animation-timing-function 映射
    # elastic/bounce 无标准 CSS 关键字，用近似 cubic-bezier
    EASING_MAP: dict[str, str] = {
        "linear": "linear",
        "ease": "ease",
        "ease-in": "ease-in",
        "ease-out": "ease-out",
        "ease-in-out": "ease-in-out",
        "back-out": "cubic-bezier(0.175, 0.885, 0.32, 1.275)",
        "elastic-out": "cubic-bezier(0.68, -0.55, 0.265, 1.55)",
        "bounce": "cubic-bezier(0.25, 0.46, 0.45, 0.94)",
    }

    # 关键帧属性 → CSS 属性名（蛇形命名转连字符）
    KEYFRAME_CSS_MAP: dict[str, str] = {
        "font_size": "font-size",
        "font_weight": "font-weight",
        "font_family": "font-family",
        "font_italic": "font-style",
        "text_align": "text-align",
        "line_height": "line-height",
        "letter_spacing": "letter-spacing",
        "text_shadow": "text-shadow",
        "box_shadow": "box-shadow",
        "border_radius": "border-radius",
        "border_width": "border-width",
        "border_color": "border-color",
        "transform_origin": "transform-origin",
        "filter": "filter",
        "clip_path": "clip-path",
        "object_position": "object-position",
        "background_size": "background-size",
        "background_position": "background-position",
        "font_stretch": "font-stretch",
        "mix_blend_mode": "mix-blend-mode",
        "text_stroke": "-webkit-text-stroke",
    }

    # 需要自动补 px 单位的数值长度属性
    _PX_PROPS: set[str] = {
        "width", "height", "border_radius", "font_size", "letter_spacing", "border_width",
    }

    _CJK_FONT_FALLBACK = (
        "'Microsoft YaHei', 'PingFang SC', 'Noto Sans SC', "
        "'Noto Sans CJK SC', 'Hiragino Sans GB', 'SimHei', sans-serif"
    )
    _GENERIC_FONT_FAMILIES = {
        "sans-serif", "serif", "monospace", "cursive", "fantasy",
        "system-ui", "ui-sans-serif", "ui-serif", "ui-monospace",
        "inherit", "initial", "unset", "revert",
    }
    _FONT_FACE_NAME_RE = re.compile(r"^[^\"'<>{}\\;()/:]+$")

    _NUM_STR_RE = re.compile(r"^[+-]?(?:\d+(?:\.\d*)?|\.\d+)$")

    # 元素级已显式渲染/结构性字段，静态透传时排除，避免重复输出
    STATIC_EXCLUDE_KEYS = {
        "type", "content", "shape", "color", "background", "background_image", "src",
        "x", "y", "x_offset", "y_offset", "keyframes",
        "font_size", "font_color", "font_weight",
        "width", "height", "border_radius",
        "stroke_width", "stroke_color", "border_width", "border_color",
        "text_gradient",
    }

    @staticmethod
    def _css_px(val: Any) -> str:
        """为纯数值或纯数字字符串补齐 px 单位；已有单位/表达式（%/px/em/var(...)）原样保留。"""
        if isinstance(val, bool):
            return str(val)
        if isinstance(val, (int, float)):
            if isinstance(val, float) and val.is_integer():
                return f"{int(val)}px"
            return f"{val}px"
        s = str(val).strip()
        if MGRenderer._NUM_STR_RE.fullmatch(s):
            return f"{s}px"
        return str(val)

    # CSS 值中的 url(...) 会触发 headless Chrome 主动请求（SSRF /
    # 本地文件读取），LLM 生成的 MG JSON 不可信 → 一律中和。
    _URL_CSS_RE = re.compile(r"url\s*\(", re.IGNORECASE)

    @staticmethod
    def _sanitize_css_value(value: Any) -> Any:
        """D12：中和含 url(...) 的 CSS 值（返回 none）。"""
        if isinstance(value, str) and MGRenderer._URL_CSS_RE.search(value):
            logger.warning("MG CSS 值含 url()，已中和: %.80s", value)
            return "none"
        return value

    @classmethod
    def _local_font_face_css(cls, font_family: Any) -> str:
        """Declare local() @font-face aliases for named fonts in the CSS stack.

        Hyperframes lint rejects named font families unless a matching @font-face
        exists (or the family is in its auto-resolved list). These declarations only
        alias already-installed local fonts, so rendering is unchanged while the
        generation lint gate accepts the HTML.
        """
        seen = {"hf symbols"}
        rules: list[str] = []
        for part in str(font_family or "").split(","):
            name = part.strip().strip("'\"").strip()
            low = name.lower()
            if not name or low in seen or low in cls._GENERIC_FONT_FAMILIES:
                continue
            if not cls._FONT_FACE_NAME_RE.fullmatch(name):
                continue
            seen.add(low)
            safe = name.replace("\\", "\\\\").replace('"', '\\"')
            rules.append(f'@font-face{{font-family:"{safe}";src:local("{safe}");}}')
        return "\n".join(rules)

    @staticmethod
    def _inline_image_file(rp: Path) -> str:
        """将已验证的本地图片文件内联为 data:image/*;base64,...。"""
        ext = rp.suffix.lower()
        mime_map = {
            ".png": "image/png",
            ".jpg": "image/jpeg",
            ".jpeg": "image/jpeg",
            ".webp": "image/webp",
            ".gif": "image/gif",
            ".svg": "image/svg+xml",
            ".bmp": "image/bmp",
        }
        mime = mime_map.get(ext)
        if not mime:
            guessed, _ = mimetypes.guess_type(rp.name)
            mime = guessed if guessed and guessed.startswith("image/") else "image/png"
        b64 = base64.b64encode(rp.read_bytes()).decode("ascii")
        return f"data:{mime};base64,{b64}"

    @staticmethod
    def _safe_image_src(src: str, *, base_dir: str | Path | None = None) -> str:
        """D12：图片源白名单——防 SSRF 与越权本地文件读取，并内联安全本地图片。

        - ``data:image/*``：允许（内联，无外部请求）
        - ``http(s)://`` / 协议相对 ``//`` / UNC ``\\\\``：拒绝（Chrome 会主动请求 → SSRF）
        - ``file://`` / 绝对路径：拒绝非空且非 localhost 的 netloc；经 unquote 解码后
          必须落在媒体白名单目录内且文件存在，存在则内联为 ``data:image/*;base64,...``
        - 相对路径：先 ``unquote`` 再拒绝 ``..`` 穿越；存在则内联为 ``data:image/*;base64,...``，
          不存在的普通相对路径（测试 mock）原样保留。

        返回空串表示拒绝渲染该元素。
        """
        s = (src or "").strip()
        if not s:
            return ""
        low = s.lower()
        if low.startswith("data:image/"):
            return s
        if low.startswith(("http://", "https://", "//", "\\\\")):
            return ""
        if low.startswith("file://"):
            parsed = urllib.parse.urlsplit(s)
            if parsed.netloc and parsed.netloc.lower() != "localhost":
                return ""
            raw = urllib.parse.unquote(parsed.path or "")
            # file:///C:/... → C:/...
            if raw.startswith("/") and re.match(r"^/[A-Za-z]:", raw):
                raw = raw[1:]
            p = Path(raw)
        else:
            unquoted = urllib.parse.unquote(s)
            unquoted_low = unquoted.lower()
            if unquoted_low.startswith(("http://", "https://", "//", "\\\\")):
                return ""
            if ".." in unquoted.replace("\\", "/").split("/"):
                return ""
            p = Path(unquoted)
        # Windows 盘符路径在 POSIX 宿主上不是 absolute（Path 语义按宿主判定），
        # 若不显式识别，`file:///C:/Windows/win.ini` 会落进「相对路径原样保留」分支，
        # 把宿主外部路径直接写进 HTML（跨平台越权本地文件读取）。
        win_abs = bool(re.match(r"^[A-Za-z]:[\\/]", str(p)))
        try:
            if p.is_absolute() or win_abs:
                from clipwright.security import assert_allowed_path
                rp = assert_allowed_path(p.resolve())
                return MGRenderer._inline_image_file(rp) if rp.is_file() else ""
            if ".." in p.parts:
                return ""
            if base_dir is not None:
                from clipwright.security import is_within
                base_p = Path(base_dir).resolve()
                cand = (base_p / p).resolve()
                if is_within(base_p, cand) and cand.is_file():
                    return MGRenderer._inline_image_file(cand)
            if p.exists() and p.is_file():
                return MGRenderer._inline_image_file(p.resolve())
            return s
        except Exception:
            return ""

    @staticmethod
    def _css_timing(easing: Any) -> str:
        """将 easing 字段转换为 CSS animation-timing-function 值。

        - 命名曲线 → EASING_MAP
        - [x1, y1, x2, y2] 数组 → cubic-bezier(x1, y1, x2, y2) 透传
        - 未知值回退到 ease（容错）
        """
        if isinstance(easing, (list, tuple)) and len(easing) == 4:
            try:
                nums = ", ".join(str(float(n)) for n in easing)
                return f"cubic-bezier({nums})"
            except (TypeError, ValueError):
                # 审计 P3 修复：非数值 bezier 数组回退 ease，避免整元素渲染失败
                return "ease"
        name = str(easing)
        if name.startswith("cubic-bezier(") and name.endswith(")"):
            return name
        return MGRenderer.EASING_MAP.get(name, "ease")

    # ── 变量参数化（P1-5：上游 data-composition-variables / --variables） ──

    #: 颜色类参数名 hint（用于推断上游变量 type=color）
    _COLOR_HINTS = ("color", "colour", "accent", "primary", "secondary", "bg", "background")
    _COLOR_VALUE_RE = re.compile(r"^#[0-9a-fA-F]{3,8}$|^rgba?\(")

    @staticmethod
    def _json_attr(payload: Any) -> str:
        """把对象序列化为可安全嵌入 HTML 属性的 JSON（双引号属性 + &quot; 转义）。"""
        import json as _json
        return _json.dumps(payload, ensure_ascii=False).replace("&", "&amp;").replace('"', "&quot;")

    @classmethod
    def _infer_var_type(cls, pid: str, spec: Any, resolved: Any) -> str:
        """推断上游变量类型：color / number / string（上游只认这几种标量）。"""
        declared = ""
        default: Any = resolved
        if isinstance(spec, dict):
            declared = str(spec.get("type", "") or "").lower()
            if spec.get("default") is not None:
                default = spec.get("default")
        text = str(default if default not in (None, "") else resolved or "")
        if declared == "number":
            return "number"
        try:
            float(text)
            return "number"
        except (TypeError, ValueError):
            pass
        low = pid.lower()
        if any(h in low for h in cls._COLOR_HINTS) or cls._COLOR_VALUE_RE.match(text):
            return "color"
        return "string"

    @classmethod
    def build_variables(cls, mg_def: dict[str, Any], params: dict[str, Any] | None = None) -> list[dict[str, Any]]:
        """生成 `data-composition-variables` 声明数组（id/type/label/default）。

        取值优先级：调用方传入的 params（本次渲染的真实值）→ 模板声明的 default → 空串。
        这样"不传 --variables 也能正确渲染"（上游用声明里的 default），
        同时 Studio/批量渲染/`--variables` 覆盖都有据可依。
        """
        params = params or {}
        declared = mg_def.get("params") or {}
        ids: list[str] = [str(k) for k in declared]
        # 模板未声明但元素里用到的占位符也要声明，否则会被判为未声明变量
        for m in re.findall(r"\{([a-zA-Z_][a-zA-Z0-9_]*)\}", json.dumps(mg_def, ensure_ascii=False)):
            if m not in ids:
                ids.append(m)
        out: list[dict[str, Any]] = []
        for pid in ids:
            spec = declared.get(pid)
            resolved = params.get(pid)
            if resolved is None:
                resolved = spec.get("default", "") if isinstance(spec, dict) else ""
            out.append({
                "id": pid,
                "type": cls._infer_var_type(pid, spec, resolved),
                "label": pid,
                "default": "" if resolved is None else str(resolved),
            })
        return out

    @staticmethod
    def _bind_or_fill(raw: Any, params: dict[str, Any], bound_ids: set[str]) -> Any:
        """标量占位符 → CSS 变量引用（带内联兜底），其余照旧内联替换。

        - 整个值就是一个 `{key}` 且 key 已声明为变量 → `var(--key, <解析值>)`：
          上游会把每个标量变量自动挂成 `--key` 自定义属性，因此 `--variables` 覆盖生效；
          未传变量时 `var()` 的兜底值保证渲染结果与旧行为一致。
        - 占位符嵌在更长的字符串里（如 `2px solid {accent}`）→ 只能内联替换。
        """
        if not isinstance(raw, str):
            return raw
        m = re.fullmatch(r"\{([a-zA-Z_][a-zA-Z0-9_]*)\}", raw.strip())
        if m and m.group(1) in bound_ids:
            key = m.group(1)
            resolved = str(params.get(key, "") or "")
            return f"var(--{key}, {resolved})" if resolved else f"var(--{key})"
        out = raw
        for k, v in params.items():
            out = out.replace("{" + k + "}", str(v))
        return out

    @staticmethod
    def render(
        mg_def: dict[str, Any],
        params: dict[str, Any] | None = None,
        width: int | None = None,
        height: int | None = None,
        fps: float = 30.0,
        base_dir: str | Path | None = None,
    ) -> str:
        """将 MG 动画定义渲染为完整的 HTML 页面（供 Hyperframes 渲染）。

        Args:
            mg_def: 从 JSON 加载的 MG 动画定义
            params: 用户参数，替换 {text} {value} {unit} 等占位符；
                    同时声明为上游 HyperFrames 变量（data-composition-variables），
                    文本/标量可被 --variables 覆盖
            width: 拟定分辨率宽度（调用方时间线尺寸优先，缺省回退 mg_def/1920）
            height: 拟定分辨率高度（调用方时间线尺寸优先，缺省回退 mg_def/1080）
            fps: 实际时间线帧率（写进 <html data-fps>）

        Returns:
            完整 HTML 字符串（含 <style> 和 <script>）
        """
        params = params or {}
        # 分辨率：调用方传入的时间线尺寸优先 → mg_def 兜底 → 1920x1080
        w = width or mg_def.get("width", 1920)
        h = height or mg_def.get("height", 1080)
        dur = mg_def.get("duration_sec", 3.0)
        bg = MGRenderer._sanitize_css_value(
            mg_def.get("style", {}).get("background", "transparent")
        )
        raw_font_family = MGRenderer._sanitize_css_value(
            mg_def.get("style", {}).get("font_family", "sans-serif")
        )
        raw_ff_str = str(raw_font_family or "sans-serif").strip()
        if "microsoft yahei" not in raw_ff_str.lower() and "noto sans sc" not in raw_ff_str.lower():
            if raw_ff_str.lower() == "sans-serif":
                font_family = MGRenderer._CJK_FONT_FALLBACK
            else:
                font_family = f"{raw_ff_str}, {MGRenderer._CJK_FONT_FALLBACK}"
        else:
            font_family = raw_ff_str
        variables = MGRenderer.build_variables(mg_def, params)
        bound_ids = {str(v["id"]) for v in variables}

        elements_html = []
        css_animations = []
        js_code = []

        from clipwright.animation.mg.validator import is_v2, validate_mg_json

        elements = mg_def.get('elements', [])
        v2 = is_v2(mg_def)
        if v2:
            valid, errors = validate_mg_json(mg_def)
            if not valid:
                raise ValueError('; '.join(errors[:4]))
            css_animations.append('@property --mg-progress {syntax:"<number>";inherits:false;initial-value:0;}')
            if mg_def.get('camera'):
                elements = [_camera_group(mg_def['camera'], elements, w, h, dur)]
        for i, elem in enumerate(elements):
            result = MGRenderer._render_element(
                elem, params, i, dur, bound_ids=bound_ids, canvas_w=int(w or 1920), base_dir=base_dir,
            )
            if result:
                elements_html.append(result["html"])
                css_animations.append(result["css"])
                js_code.append(result["js"])

        all_css = "\n".join(css_animations)
        all_js = "\n".join(js_code)
        # 审计 HFR-2：注册真实 RuntimeTimelineLike（替代旧的 {{paused:true}} 空对象桩）。
        # 上游 init.ts 明确允许「部分实现」（duration/seek 即可），渲染路径只 seek 不 pause；
        # 注册后 producer 不再等 timeline 就绪轮询（实测每次渲染省 45s+）。
        timeline_js = timeline_script() + ("\n" + _COUNTER_JS if v2 else "")
        _font_decls = [font_family]
        for _chunk in (all_css, *elements_html):
            _font_decls.extend(
                m.group(1) for m in re.finditer(r"font-family\s*:\s*([^;\"}]+)", _chunk or "")
            )
        local_font_faces = MGRenderer._local_font_face_css(",".join(_font_decls))

        return f"""<!DOCTYPE html>
<html data-fps="{fps:g}" data-width="{w}" data-height="{h}"
      data-composition-variables="{MGRenderer._json_attr(variables)}">
<head><meta charset="utf-8"><style>
*{{margin:0;padding:0;box-sizing:border-box}}
@font-face{{font-family:"HF Symbols";src:local("Segoe UI Symbol"),local("Segoe UI Emoji"),local("Noto Sans Symbols 2"),local("Arial");}}
{local_font_faces}
body{{width:{w}px;height:{h}px;overflow:hidden;background:{bg};position:relative;font-family:{font_family}}}
.mg-el{{position:absolute;will-change:transform,opacity}}
.mg-shape{{border-radius:4px}}
{all_css}
</style></head><body>
<div id="root" data-composition-id="main" data-width="{w}" data-height="{h}" data-start="0" data-duration="{dur:.2f}" style="width:{w}px;height:{h}px;position:relative;overflow:hidden">
{chr(10).join(elements_html)}
</div>
<script>
(function(){{
const root=document.getElementById('root');
const dur=parseFloat(root.dataset.duration);
{all_js}
}})();
{timeline_js}
</script>
</body></html>"""

    @staticmethod
    def _render_element(
        elem: dict, params: dict, idx: int | str, total_dur: float,
        bound_ids: set[str] | None = None,
        canvas_w: int = 1920,
        base_dir: str | Path | None = None,
    ) -> dict | None:
        """渲染单个元素 → {html, css, js}。

        bound_ids: 已声明为 HyperFrames 变量的参数键；这些键在**整个值就是一个占位符**时
        会渲染成 `var(--key, 兜底值)`（CSS 属性）或 `data-var-text="key"`（文本），
        从而支持 `--variables` 覆盖；其余情况仍内联替换，行为与旧实现一致。
        """
        bound_ids = bound_ids or set()
        elem_type = elem.get("type", "text")
        kfs = elem.get("keyframes", [])
        if not kfs:
            # 审计 P2 修复：静默丢弃改 warning，便于线上排查残缺动画
            logger.warning("MG 元素 #%s (%s) 无关键帧，已跳过", idx, elem.get("type", "text"))
            return None

        eid = f"mg-e{idx}"
        anim_name = f"mg_anim_{idx}"

        # 替换占位符
        def fill(val: Any) -> Any:
            if isinstance(val, str):
                for k, v in params.items():
                    val = val.replace("{" + k + "}", str(v))
            return val

        def bindable(val: Any) -> Any:
            """先尝试变量绑定，再退回内联替换。"""
            return MGRenderer._bind_or_fill(val, params, bound_ids)

        # 文本绑定：内容整体就是一个占位符 → data-var-text（保留解析后文本作兜底）
        var_text_id = ""
        raw_content = elem.get("content", "")
        if elem_type == "text" and isinstance(raw_content, str):
            m = re.fullmatch(r"\{([a-zA-Z_][a-zA-Z0-9_]*)\}", raw_content.strip())
            if m and m.group(1) in bound_ids:
                var_text_id = m.group(1)

        if var_text_id:
            # 兜底文本取解析值；值为空时用空串——绝不能把 `{key}` 字面量留在画面上
            content = str(params.get(var_text_id, "") or "")
        else:
            content = fill(raw_content)

        # 位置计算
        x = elem.get("x", "center")
        y = elem.get("y", "center")
        x_off = elem.get("x_offset", 0)
        y_off = elem.get("y_offset", 0)

        if x == "center":
            # center 定位必须应用 x_offset（与 y 分支对称：y=center 用 calc(50% + y_off)）。
            # 此前忽略 x_offset → LLM 模板用 x_offset 分列 left/right 标签时渲染仍重叠
            # （质检发现 mg_generated_cost_asymmetry 的 {left_label}/{right_label}）。
            # offset 为 0 时保持原 left:50% 输出（向后兼容既有模板）。
            if x_off:
                left_style = f"left:calc(50% + {x_off}px)"
            else:
                left_style = "left:50%"
            xform_x = "translateX(-50%)"
        elif x == "left":
            left_style = f"left:{20 + x_off}px"
            xform_x = ""
        elif x == "right":
            left_style = f"right:{20 + x_off}px"
            xform_x = ""
        else:
            left_style = f"left:{MGRenderer._css_px(fill(x))}"
            xform_x = ""

        if y == "center":
            top_style = f"top:calc(50% + {y_off}px)"
            xform_y = "translateY(-50%)"
        elif y == "top":
            top_style = f"top:{20 + y_off}px"
            xform_y = ""
        elif y == "bottom":
            # 审计 P0 修复 + 约定统一：edge 锚点一律「正 offset = 远离边缘（向画布内）」。
            # 与 x=left(left:20+x_off) / x=right(right:20+x_off) / y=top(top:20+y_off) 对称；
            # 旧式 60-y_off 使模板中 23 处正 offset 渲染到画布外。模板负值已同步翻转。
            top_style = f"bottom:{60 + y_off}px"
            xform_y = ""
        else:
            top_style = f"top:{MGRenderer._css_px(fill(y))}"
            xform_y = ""

        base_transform = f"{xform_x} {xform_y}".strip()
        # 审计修复（V3 验证时发现）：`bg` 是 `inset:0` 的全幅底层，**没有** center 锚点的
        # `translate(-50%,-50%)`。旧实现把 base_transform 一并写进关键帧 → 背景层被平移
        # 自身尺寸的一半，只剩**左上四分之一**可见（实测 alpha 覆盖 25%：1920×1080 只剩
        # 960×540，正是 `verify_mg_fastpath` 一开始误判为"Chrome 裁剪"的那 53%）。
        anchor_transform = "" if elem_type == "bg" else base_transform

        # 规范化关键帧：展平 properties、按时间排序、补齐 0.0% 与 100.0% 端点（与 fill-mode: both 协同）
        dur_safe = max(float(total_dur or 0.0), 0.01)

        def _unpack_kf(raw_kf: dict[str, Any]) -> dict[str, Any]:
            unpacked: dict[str, Any] = {}
            raw_nested = raw_kf.get("properties")
            if isinstance(raw_nested, dict):
                unpacked.update(raw_nested)
            for k_item, v_item in raw_kf.items():
                if k_item not in ("time", "properties"):
                    unpacked[k_item] = v_item
            return unpacked

        normalized_kfs: list[tuple[float, dict[str, Any]]] = []
        for raw_kf in kfs:
            if not isinstance(raw_kf, dict):
                continue
            try:
                kf_t = max(0.0, min(float(raw_kf.get("time", 0.0)), dur_safe))
            except (TypeError, ValueError):
                kf_t = 0.0
            normalized_kfs.append((kf_t, _unpack_kf(raw_kf)))

        if not normalized_kfs:
            logger.warning("MG 元素 #%s (%s) 无有效关键帧，已跳过", idx, elem.get("type", "text"))
            return None

        normalized_kfs.sort(key=lambda item: item[0])
        if normalized_kfs[0][0] > 1e-6:
            first_props = {k: v for k, v in normalized_kfs[0][1].items() if k != "easing"}
            if "opacity" not in first_props or first_props.get("opacity") != 0:
                first_props["opacity"] = 0
            normalized_kfs.insert(0, (0.0, first_props))

        if normalized_kfs[-1][0] < dur_safe - 1e-6:
            acc_props: dict[str, Any] = {}
            for _, kf_p in normalized_kfs:
                for pk, pv in kf_p.items():
                    if pk != "easing":
                        acc_props[pk] = pv
            if not acc_props:
                acc_props = {"opacity": 1}
            normalized_kfs.append((dur_safe, acc_props))

        # 构建 CSS keyframes
        css_parts = [f"@keyframes {anim_name}{{"]
        explicit_progress = any('progress' in props for _, props in normalized_kfs)
        offsets = [abs(p['stroke_dashoffset']) for _, p in normalized_kfs if 'stroke_dashoffset' in p]
        dash = elem.get('stroke_dasharray') or max(offsets, default=0) or 1
        for kf_time, raw_props in normalized_kfs:
            pct = (kf_time / dur_safe) * 100
            props = dict(raw_props)
            for key in ('translate_x', 'translate_y', 'scale', 'scale_x', 'scale_y', 'rotate'):
                if key in elem:
                    props.setdefault(key, elem[key])
            progress = props.pop('progress', None)
            if elem_type == 'counter':
                if not explicit_progress:
                    progress = kf_time / dur_safe
                if progress is not None:
                    props['--mg-progress'] = progress
            elif elem_type == 'clip_wipe' and 'clip_inset' not in props:
                if not explicit_progress:
                    progress = kf_time / dur_safe
                if progress is not None:
                    side = {'left_to_right': 1, 'right_to_left': 3, 'top_to_bottom': 2, 'bottom_to_top': 0}
                    inset = [0]*4
                    inset[side[elem.get('direction', 'left_to_right')]] = 100*(1-progress)
                    props['clip_inset'] = inset
            elif elem_type == 'svg_path':
                if not offsets and not explicit_progress:
                    progress = kf_time / dur_safe
                if progress is not None:
                    props['stroke_dashoffset'] = dash*(1-progress)
                if 'stroke_dashoffset' in props:
                    props['stroke-dashoffset'] = props.pop('stroke_dashoffset')
            transforms = []
            style_attrs = []

            if "perspective" in props:
                pv = props.pop("perspective")
                transforms.append(f"perspective({MGRenderer._css_px(fill(pv))})")
            if "translate_x" in props:
                tx = props.pop("translate_x")
                transforms.append(f"translateX({MGRenderer._css_px(fill(tx))})")
            if "translate_y" in props:
                ty = props.pop("translate_y")
                transforms.append(f"translateY({MGRenderer._css_px(fill(ty))})")
            if "translate_z" in props:
                tz = props.pop("translate_z")
                transforms.append(f"translateZ({MGRenderer._css_px(fill(tz))})")
            if "scale" in props:
                s = props.pop("scale")
                transforms.append(f"scale({fill(s)})")
            if "scale_x" in props:
                sx = props.pop("scale_x")
                transforms.append(f"scaleX({fill(sx)})")
            if "scale_y" in props:
                sy = props.pop("scale_y")
                transforms.append(f"scaleY({fill(sy)})")
            if "rotate" in props:
                r = props.pop("rotate")
                transforms.append(f"rotate({fill(r)}deg)")
            for _rot, _fn in (("rotate_x", "rotateX"), ("rotate_y", "rotateY"), ("rotate_z", "rotateZ")):
                if _rot in props:
                    rv = props.pop(_rot)
                    transforms.append(f"{_fn}({fill(rv)}deg)")
            if "blur" in props:
                bv = props.pop("blur")
                style_attrs.append(f"filter:blur({MGRenderer._css_px(fill(bv))});")
            if "clip_inset" in props:
                ci = props.pop("clip_inset")
                if isinstance(ci, (list, tuple)) and len(ci) == 4:
                    if elem_type == 'clip_wipe':
                        ci = [f'{v}%' if isinstance(v, (float, int)) else v for v in ci]
                    style_attrs.append(
                        "clip-path:inset(" + " ".join(MGRenderer._css_px(fill(v)) for v in ci) + ");")
            if "mask" in props:
                m = props.pop("mask")
                if isinstance(m, dict):
                    try:
                        mx, my = float(m.get("x", 0)), float(m.get("y", 0))
                        mw, mh = float(m.get("w", 1)), float(m.get("h", 1))
                        top = max(0, my) * 100
                        left = max(0, mx) * 100
                        right = max(0, 1 - mx - mw) * 100
                        bottom = max(0, 1 - my - mh) * 100
                        style_attrs.append(
                            f"clip-path:inset({top:.2f}% {right:.2f}% {bottom:.2f}% {left:.2f}%);")
                    except (TypeError, ValueError):
                        pass
            if "width" in props:
                w_kf = props.pop("width")
                style_attrs.append(f"width:{MGRenderer._css_px(fill(w_kf))};")

            # 逐关键帧 easing → animation-timing-function（CSS 规范特性，Chromium/Hyperframes 支持）
            easing = props.pop("easing", None)
            timing = f"animation-timing-function:{MGRenderer._css_timing(easing)};" if easing else ""

            tf = f"{anchor_transform} {' '.join(transforms)}".strip()
            stop = f"  {pct:.1f}%{{" if pct == round(pct, 1) else f"  {pct:.7f}%{{"
            if tf:
                stop += f"transform:{tf};"
            for k, v in props.items():
                css_key = MGRenderer.KEYFRAME_CSS_MAP.get(k, k)
                val_out = bindable(MGRenderer._sanitize_css_value(v))
                if k in MGRenderer._PX_PROPS:
                    val_out = MGRenderer._css_px(val_out)
                stop += f"{css_key}:{val_out};"
            stop += "".join(style_attrs)
            stop += timing
            stop += "}"
            css_parts.append(stop)
        css_parts.append("}")
        css = "\n".join(css_parts)

        # 构建元素 HTML
        base_css = (
            f"position:absolute;{left_style};{top_style};"
            f"transform:{base_transform};"
        )

        # 静态样式透传（非关键帧动画的固定属性）
        static_style = ""
        for k, v in elem.items():
            if k in MGRenderer.STATIC_EXCLUDE_KEYS:
                continue
            css_key = MGRenderer.KEYFRAME_CSS_MAP.get(k)
            if k == "text_stroke" and isinstance(v, str) and v.strip():
                ts_val = bindable(MGRenderer._sanitize_css_value(v.strip()))
                static_style += f"-webkit-text-stroke:{MGRenderer._esc(str(ts_val))};"
            elif k == "opacity" and isinstance(v, (int, float)):
                static_style += f"opacity:{max(0.0, min(1.0, float(v)))};"
            elif k == "font_italic" and isinstance(v, bool):
                static_style += f"font-style:{'italic' if v else 'normal'};"
            elif k == "mask" and isinstance(v, dict):
                try:
                    mx, my = float(v.get("x", 0)), float(v.get("y", 0))
                    mw, mh = float(v.get("w", 1)), float(v.get("h", 1))
                    static_style += (f"clip-path:inset({max(0,my)*100:.2f}% "
                                     f"{max(0,1-mx-mw)*100:.2f}% {max(0,1-my-mh)*100:.2f}% "
                                     f"{max(0,mx)*100:.2f}%);")
                except (TypeError, ValueError):
                    pass
            elif css_key and isinstance(v, (str, int, float)):
                val_out = bindable(MGRenderer._sanitize_css_value(v))
                if k in MGRenderer._PX_PROPS:
                    val_out = MGRenderer._css_px(val_out)
                static_style += f"{css_key}:{val_out};"

        extra_js = ''
        if elem_type in ('svg_path', 'counter', 'clip_wipe', 'backdrop_card', 'group'):
            size = ''.join(f'{key}:{MGRenderer._css_px(elem[key])};' for key in ('width', 'height') if key in elem)
            attrs = f'id="{eid}" class="mg-el mg-{elem_type} clip" data-start="0" data-duration="{total_dur}" data-track-index="1"'
            style = base_css + size + static_style
            if elem_type == 'svg_path':
                # Normalize browser path length to authored offset units (or 0..1).
                stroke = elem.get('stroke_color', '#ffffff')
                sw = elem.get('stroke_width', 2)
                color = elem.get('fill_color', 'none')
                html = (f'<svg {attrs} style="{style}overflow:visible;stroke-dasharray:{dash};">'
                        f'<path d="{elem["d"]}" pathLength="{dash}" fill="{color}" stroke="{stroke}" '
                        f'stroke-width="{sw}" stroke-linecap="round"/></svg>')
            elif elem_type == 'counter':
                spec = dict(from_val=elem['from_val'], to_val=elem['to_val'], decimals=elem.get('decimals', 0),
                            prefix=elem.get('prefix', ''), suffix=elem.get('suffix', ''))
                style += (f'font-size:{MGRenderer._css_px(elem.get("font_size", 48))};'
                          f'color:{elem.get("font_color", "white")};font-weight:{elem.get("font_weight", 400)};'
                          'font-variant-numeric:tabular-nums;white-space:pre;line-height:1.3;')
                html = f'<div {attrs} style="{style}" data-counter="{MGRenderer._json_attr(spec)}"></div>'
            else:
                if elem_type == 'backdrop_card':
                    style += f'backdrop-filter:blur({elem.get("backdrop_blur", 12)}px);'
                    if 'box_shadow' not in elem:
                        style += 'box-shadow:0 6px 18px rgba(0,0,0,.22);'
                default_bg = 'rgba(15,23,42,.72)' if elem_type == 'backdrop_card' else 'transparent'
                style += f'background:{elem.get("background", default_bg)};'
                style += f'border-radius:{MGRenderer._css_px(elem.get("border_radius", 0))};'
                children = []
                for j, child in enumerate(elem.get('children', [])):
                    result = MGRenderer._render_element(child, params, f'{idx}_{j}', total_dur,
                                                        bound_ids, canvas_w, base_dir)
                    if result:
                        children.append(result['html'])
                        css += '\n' + result['css']
                        extra_js += '\n' + result['js']
                html = f'<div {attrs} style="{style}">{"".join(children)}</div>'
        elif elem_type == "text":
            font_size_css = MGRenderer._css_px(fill(elem.get("font_size", 48)))
            font_color = bindable(elem.get("font_color", "#ffffff"))
            font_weight = fill(elem.get("font_weight", "normal"))
            if not elem.get("text_stroke") and elem.get("stroke_width"):
                try:
                    sw_t = float(fill(elem.get("stroke_width")))
                except (TypeError, ValueError):
                    sw_t = 0.0
                if sw_t > 0:
                    sc_t = bindable(MGRenderer._sanitize_css_value(elem.get("stroke_color", "#000000")))
                    static_style += f"-webkit-text-stroke:{sw_t:g}px {MGRenderer._esc(str(sc_t))};"
            var_attr = f' data-var-text="{var_text_id}"' if var_text_id else ""
            gradient_css = ""
            if elem.get("text_gradient") and elem.get("background"):
                gradient_css = (
                    f"background:{bindable(MGRenderer._sanitize_css_value(elem.get('background')))};"
                    "-webkit-background-clip:text;background-clip:text;color:transparent;"
                )
            box_css = "white-space:pre-wrap;overflow-wrap:break-word;"
            if elem.get("width") is not None:
                box_css += f"width:{MGRenderer._css_px(fill(elem.get('width')))};"
            else:
                if x == "center":
                    max_w = max(200, int(canvas_w * 0.9))
                elif x in ("left", "right"):
                    try:
                        max_w = max(200, int(canvas_w - 40 - abs(float(x_off or 0))))
                    except (TypeError, ValueError):
                        max_w = max(200, int(canvas_w * 0.9))
                else:
                    try:
                        max_w = max(200, int(canvas_w - float(x) - 20))
                    except (TypeError, ValueError):
                        max_w = max(200, int(canvas_w * 0.9))
                box_css += f"width:max-content;max-width:{max_w}px;"
            if elem.get("height") is not None:
                box_css += f"height:{MGRenderer._css_px(fill(elem.get('height')))};"
            html = (
                f'<div id="{eid}" class="mg-el clip" data-start="0" data-duration="{total_dur}" data-track-index="1"{var_attr} style="{base_css}'
                f'font-size:{font_size_css};color:{font_color};font-weight:{font_weight};{box_css}'
                + gradient_css
                + static_style
                + f'">{MGRenderer._esc(content)}</div>'
            )
        elif elem_type == "bg":
            # 全幅背景/渐变底层：铺满、置于最底层
            color = elem.get("background") or elem.get("color", "#0e101a")
            _bg_image_css = ""
            _bg_image = elem.get("background_image")
            if isinstance(_bg_image, str) and _bg_image.strip():
                _safe_bg_img = MGRenderer._safe_image_src(str(fill(_bg_image)), base_dir=base_dir)
                if _safe_bg_img:
                    _bg_image_css = (
                        f"background-image:url('{MGRenderer._esc(_safe_bg_img)}');"
                        "background-size:cover;background-position:center;"
                    )
            html = (
                f'<div id="{eid}" class="mg-el clip" data-start="0" data-duration="{total_dur}" data-track-index="1" style="position:absolute;inset:0;z-index:0;'
                f'background:{bindable(MGRenderer._sanitize_css_value(color))};{_bg_image_css}'
                + static_style
                + '"></div>'
            )
        elif elem_type in ("line", "circle", "ring", "arc", "shape"):
            shape = elem.get("shape", "rect")
            _props = elem.get("props") if isinstance(elem.get("props"), dict) else {}
            color = _props.get("color", elem.get("color", "#4f8cff"))
            sw = fill(elem.get("stroke_width", elem.get("border_width", 0)))
            sw_color = elem.get("stroke_color", elem.get("border_color", color))
            w_val = fill(_props.get("width", elem.get("width", 100)))
            h_val = fill(_props.get("height", elem.get("height", 100 if elem_type != "line" else 2)))
            border_radius = elem.get("border_radius", 0)

            if elem_type == "circle":
                # 正圆
                border_radius = "50%"
            elif elem_type == "ring":
                # 空心圆环：border-radius 50% + border 描边
                border_radius = "50%"
            elif elem_type == "arc":
                # 近似圆弧：border 上/右圆角（非真弧）
                border_radius = "50% 50% 0 0"
            elif elem_type == "line":
                # 细长线条
                border_radius = elem.get("border_radius", 0)
            elif shape == "ellipse":
                border_radius = "50%"
            else:
                border_radius = elem.get("border_radius", 4)

            radius_css = (
                f"border-radius:{MGRenderer._css_px(fill(border_radius))};"
                if border_radius not in (0, "0", 0.0)
                else ""
            )
            _bg_image = elem.get("background_image")
            _bg_image_css = ""
            if isinstance(_bg_image, str) and _bg_image.strip():
                _safe_bg_img = MGRenderer._safe_image_src(str(fill(_bg_image)), base_dir=base_dir)
                if _safe_bg_img:
                    _bg_image_css = (
                        f"background-image:url('{MGRenderer._esc(_safe_bg_img)}');"
                        "background-size:cover;background-position:center;"
                    )
            # 审计 P3 修复：stroke_width=0 为合法「显式无边框」，按数值判断而非 truthy
            try:
                sw_num = float(sw)
            except (TypeError, ValueError):
                sw_num = 0.0
            if elem_type == "ring":
                # ring 需要空心底色透明，用 border 画圆环
                bg_css = "background:transparent;"
            else:
                bg_val = elem.get("background") or color
                bg_css = f"background:{bindable(MGRenderer._sanitize_css_value(bg_val))};"

            html = (
                f'<div id="{eid}" class="mg-el mg-shape clip" data-start="0" data-duration="{total_dur}" data-track-index="1" style="{base_css}'
                f'width:{MGRenderer._css_px(w_val)};height:{MGRenderer._css_px(h_val)};{bg_css}'
                f'{radius_css}{_bg_image_css}'
                + (f'border:{MGRenderer._css_px(sw)} solid {bindable(sw_color)};' if sw_num > 0 else "")
                + static_style
                + '"></div>'
            )
        elif elem_type == "image":
            # 图片元素：<img> 渲染。src 为图片资源路径（素材库/本地文件/URL），
            # x/y 定位、width/height 尺寸；opacity/scale/translate 等关键帧动画
            # 复用上方通用 keyframe 机制（与 text/shape 等元素一致）。
            src = MGRenderer._safe_image_src(str(fill(elem.get("src", ""))), base_dir=base_dir)
            if not src:
                logger.warning(
                    "MG 元素 #%s 图片 src 被拒绝（D12：http(s)/越权路径/穿越路径）", idx
                )
                return None
            # P1-5：src 整体是占位符时绑定为变量（保留解析后的 src 作兜底，
            # 上游 lint 的 media_variable_src_no_fallback 正是要求兜底存在）
            var_src_attr = ""
            _raw_src = elem.get("src", "")
            if isinstance(_raw_src, str):
                _m = re.fullmatch(r"\{([a-zA-Z_][a-zA-Z0-9_]*)\}", _raw_src.strip())
                if _m and _m.group(1) in bound_ids:
                    var_src_attr = f' data-var-src="{_m.group(1)}"'
            w_val = fill(elem.get("width", 320))
            h_val = fill(elem.get("height", 240))
            radius_css = ""
            br = elem.get("border_radius", 0)
            if br not in (0, "0", 0.0):
                radius_css = f"border-radius:{MGRenderer._css_px(fill(br))};"
            html = (
                f'<img id="{eid}" class="mg-el mg-image clip" data-start="0" data-duration="{total_dur}" data-track-index="1"{var_src_attr} '
                f'src="{MGRenderer._esc(str(src))}" alt="" '
                f'style="{base_css}width:{MGRenderer._css_px(w_val)};height:{MGRenderer._css_px(h_val)};'
                f'object-fit:contain;{radius_css}'
                + static_style
                + '"/>'
            )
        else:
            # 审计 P2 修复：未知元素类型静默丢弃改 warning
            logger.warning("MG 元素 #%s 类型 %r 不受支持，已跳过", idx, elem_type)
            return None

        # JS 控制（使用 CSS 动画 + animation-fill-mode: both）
        js = (
            f"var el=document.getElementById('{eid}');"
            f"el.style.animation='{anim_name} {total_dur}s linear both';"
            f"el.style.animationDelay='0s';"
        )

        return {"html": html, "css": css, "js": js + extra_js}

    @staticmethod
    def _esc(text: str) -> str:
        """HTML 转义。"""
        return (
            text.replace("&", "&amp;")
            .replace("<", "&lt;")
            .replace(">", "&gt;")
            .replace('"', "&quot;")
            .replace("'", "&#39;")
        )

    @staticmethod
    def _mg_json_from_registry(anim_id: str) -> dict | None:
        """从 `AnimationRegistry` 取插件贡献的 MG JSON（B8-T8.7）。

        插件在 `AnimationDef.properties_meta["mg_json"]` 里携带 JSON 全文；engine
        不再知道插件里的物理素材目录（旧实现写死了它，
        导致插件禁用后仍能读到——"禁用即无能力"不成立）。
        """
        try:
            from clipwright.animation.registry import AnimationRegistry

            defn = AnimationRegistry.get(anim_id)
        except Exception:  # noqa: BLE001 — 注册表不可用 = 没有插件动画
            return None
        if defn is None:
            return None
        meta = (defn.properties_meta or {}).get("mg_json")
        raw = getattr(meta, "default", "") if meta is not None else ""
        if not raw:
            return None
        try:
            data = json.loads(raw)
        except Exception:  # noqa: BLE001
            return None
        return data if isinstance(data, dict) else None

    @staticmethod
    def load_animation(anim_id: str) -> dict | None:
        """按 animation_id 加载 MG 动画定义。

        搜索顺序:
        1. `AnimationRegistry`（插件贡献的 MG JSON，B8-T8.7）
        2. clipwright/animation/mg/templates/（内置模板）
        """
        from_registry = MGRenderer._mg_json_from_registry(anim_id)
        if from_registry is not None:
            return from_registry
        base_dir = Path(__file__).resolve().parent / "mg" / "templates"
        if base_dir.exists():
            for f in base_dir.iterdir():
                if f.suffix == ".json":
                    try:
                        data = json.loads(f.read_text(encoding="utf-8"))
                        if data.get("animation_id") == anim_id:
                            return data
                    except Exception:
                        continue
        return None

    @staticmethod
    def list_animations() -> list[dict]:
        """列出所有可用的 MG 动画（注册表贡献 + 内置模板，按 id 去重）。"""
        seen_ids: set[str] = set()
        anims: list[dict] = []

        # 1) 插件贡献（`mg_json` 在 AnimationDef 里）
        try:
            from clipwright.animation.registry import AnimationRegistry

            for defn in AnimationRegistry.list():
                meta = (defn.properties_meta or {}).get("mg_json")
                raw = getattr(meta, "default", "") if meta is not None else ""
                if not raw:
                    continue
                try:
                    data = json.loads(raw)
                except Exception:  # noqa: BLE001
                    continue
                if not isinstance(data, dict):
                    continue
                aid = str(data.get("animation_id", "") or "")
                if not aid or aid in seen_ids:
                    continue
                seen_ids.add(aid)
                anims.append({
                    "id": aid,
                    "name": data.get("name", ""),
                    "description": data.get("description", ""),
                    "duration_sec": data.get("duration_sec", 3.0),
                    "params": list(data.get("params", {}).keys()),
                })
        except Exception:  # noqa: BLE001 — 注册表不可用就只看内置模板
            pass

        # 2) 内置模板
        base_dir = Path(__file__).resolve().parent / "mg" / "templates"
        if base_dir.exists():
            for f in sorted(base_dir.iterdir()):
                if f.suffix != ".json":
                    continue
                try:
                    data = json.loads(f.read_text(encoding="utf-8"))
                except Exception:  # noqa: BLE001
                    continue
                aid = data.get("animation_id", "")
                if not aid or aid in seen_ids:
                    continue
                seen_ids.add(aid)
                anims.append({
                    "id": aid,
                    "name": data.get("name", ""),
                    "description": data.get("description", ""),
                    "duration_sec": data.get("duration_sec", 3.0),
                    "params": list(data.get("params", {}).keys()),
                })
        return anims

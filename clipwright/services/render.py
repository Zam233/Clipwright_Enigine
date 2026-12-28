"""渲染服务 — 将 Timeline JSON 渲染为 MP4 视频文件。

性能优化 (三阶段):
  S1: 裁剪并行化 — asyncio.gather 同时裁剪所有片段
  S2: MG/图解批量渲染 — 合并到单次 Hyperframes 调用
  M1: 裁剪缓存 — MD5(source+offset+duration) 跳过重复裁剪
  M2: 合并 concat+text — 单次 filter_complex 减少 re-encode
  L1: GPU 编码 — 从配置读取 encoder
  L2: 流式管线 — FFmpeg pipe 链减少中间文件
"""

from __future__ import annotations

import asyncio
import contextvars
import functools
import hashlib
import math
import os
import json
import re
import shutil
import subprocess
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Callable, Optional

from clipwright.config import logger
from clipwright.schema.timeline import Timeline
from clipwright.tool.design import color_to_drawtext, escape_drawtext_text
from clipwright.utils.keyframes_expr import (
    EASING_EXPR,
    easing_u,
    normalize_keyframe_times,
    property_expression,
)
from clipwright.utils.timebase import (
    FrameRate,
    TimebaseError,
    seconds_to_ticks,
    snap_ticks,
    ticks_to_seconds,
)

# 任务 31：字幕新样式字段（与 schema/timeline.py Clip 对齐）。
# 渲染时直接从 Clip 读取并合并进传给 TextStyle.from_dict 的 style dict；
# clip.metadata.style 仅作回退（clip 显式字段优先）。
_CLIP_STYLE_FIELDS = (
    "font_weight", "font_italic", "letter_spacing", "stroke_width", "stroke_color",
    "shadow_x", "shadow_y", "shadow_color", "shadow_blur", "glow_color", "glow_width",
)

# ── 线程池 (并行 FFmpeg 调用) ─────────────────
# 生产加固 1.7: 池大小与 CPU 联动（封顶 8），所有 ffmpeg 调用（trim/concat/overlay）
# 共享同一池 → 天然全局并发上限，配合 _MAX_CONCURRENT_RENDERS 防低配机 OOM。
import os as _os
# 生产加固 1.7: 线程池最大并发限制为 min(8, cpu_count) 并且受限于 max_concurrent_renders
_MAX_CONCURRENT_RENDERS = 2
try:
    from clipwright.config import settings
    _MAX_CONCURRENT_RENDERS = getattr(settings, 'max_concurrent_renders', 2)
except Exception:
    pass
_ffmpeg_pool = ThreadPoolExecutor(max_workers=min(_MAX_CONCURRENT_RENDERS * 2, max(4, min(8, _os.cpu_count() or 8))))

# ── 审计 P0 修复：渲染任务取消 + 僵尸进程清理 ─────────────────
# cancel_id（通常为渲染 task_id）→ 活跃 ffmpeg 子进程句柄；
# 取消时 terminate 全部活跃进程并标记，_run_ff 在进程返回后抛 RenderCancelledError。
_CURRENT_CANCEL_ID: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "clipwright_render_cancel_id", default=None
)
_CANCEL_LOCK = threading.Lock()
_CANCELLED_IDS: set[str] = set()
_ACTIVE_PROCS: dict[str, list[subprocess.Popen]] = {}


def is_plugin_clip_kind(kind: str) -> bool:
    """是否为插件注册的 ClipKind（M4）。导入失败时保守返回 False。"""
    try:
        from clipwright.services.clip_kind_registry import ClipKindRegistry

        return ClipKindRegistry.is_plugin_kind(kind)
    except Exception:  # noqa: BLE001 — 注册表不可用不应影响既有渲染路径
        return False


def _timeline_has_plugin_clips(timeline: Any) -> bool:
    """时间线是否含插件 ClipKind（决定是否需要渲染前回调）。"""
    for track in getattr(timeline, "tracks", []) or []:
        for clip in getattr(track, "clips", []) or []:
            if is_plugin_clip_kind(str(getattr(clip, "kind", ""))):
                return True
    return False


class RenderCancelledError(Exception):
    """渲染任务被用户取消。"""


def cancel_render(task_id: str) -> bool:
    """请求取消渲染：标记 + terminate 当前活跃 ffmpeg 子进程（幂等）。"""
    with _CANCEL_LOCK:
        _CANCELLED_IDS.add(task_id)
        procs = list(_ACTIVE_PROCS.get(task_id, []))
    for p in procs:
        try:
            p.terminate()
        except Exception:
            pass
    return True


def is_render_cancelled(task_id: str | None) -> bool:
    if not task_id:
        return False
    with _CANCEL_LOCK:
        return task_id in _CANCELLED_IDS


def clear_cancel_state(task_id: str) -> None:
    with _CANCEL_LOCK:
        _CANCELLED_IDS.discard(task_id)
        _ACTIVE_PROCS.pop(task_id, None)


def _track_proc(task_id: str | None, proc: subprocess.Popen) -> None:
    if not task_id:
        return
    with _CANCEL_LOCK:
        _ACTIVE_PROCS.setdefault(task_id, []).append(proc)


def _untrack_proc(task_id: str | None, proc: subprocess.Popen) -> None:
    if not task_id:
        return
    with _CANCEL_LOCK:
        lst = _ACTIVE_PROCS.get(task_id)
        if lst and proc in lst:
            lst.remove(proc)


# 活跃子进程集合（含 npx→chrome 链），供 cancel 时统一进程树击杀
_child_procs: set = set()


def _kill_process_tree(proc) -> None:
    """M5: 杀死进程及其全部子进程（Chrome → node → npx 链条）。

    Windows: taskkill /T /F；POSIX: 进程组 SIGKILL。
    """
    if os.name == "nt":
        try:
            subprocess.run(
                ["taskkill", "/T", "/F", "/PID", str(proc.pid)],
                capture_output=True, timeout=10,
            )
        except Exception:
            proc.kill()
    else:
        import signal
        try:
            import os as _os
            _os.killpg(_os.getpgid(proc.pid), signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            proc.kill()


def run_tracked_ff(cmd, **kw) -> subprocess.CompletedProcess:
    """审计 P0 修复：带取消跟踪的同步子进程执行（模块级，供 render/hyperframes 共用）。

    改用 Popen 并登记进程句柄；cancel_render() 会 terminate 活跃进程；
    取消标记存在时抛 RenderCancelledError，避免僵尸 ffmpeg 继续烧 CPU。
    """
    cid = _CURRENT_CANCEL_ID.get()
    if is_render_cancelled(cid):
        raise RenderCancelledError(cid)
    timeout = kw.pop("timeout", None)
    use_text = kw.pop("text", False)
    capture = kw.pop("capture_output", False)
    check = kw.pop("check", False)
    stdout_arg = kw.pop("stdout", subprocess.PIPE if capture else None)
    stderr_arg = kw.pop("stderr", subprocess.PIPE if capture else None)
    proc = subprocess.Popen(
        cmd, stdout=stdout_arg, stderr=stderr_arg, text=use_text, **kw
    )
    # Windows 下用 CREATE_NEW_PROCESS_GROUP + taskkill /T 杀进程树
    # （npx → node → chrome-headless-shell 链条只杀直接子进程会留孤儿 Chrome）
    if os.name == "nt":
        _child_procs.add(proc)
    _track_proc(cid, proc)
    try:
        out, err = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        _kill_process_tree(proc)
        out, err = proc.communicate()
        raise
    finally:
        _untrack_proc(cid, proc)
        _child_procs.discard(proc)
    if is_render_cancelled(cid):
        raise RenderCancelledError(cid)
    if check and proc.returncode != 0:
        raise subprocess.CalledProcessError(proc.returncode, cmd, out, err)
    return subprocess.CompletedProcess(cmd, proc.returncode, out, err)

# ── 并发控制 ──
_MAX_CONCURRENT_RENDERS = 2


def _split_long_text(text: str, limit: int = 100) -> list[str]:
    """生产加固 1.6：长文本按标点/空格拆成 ≤limit 字的段（替代静默硬截断）。

    优先在 ，。！？；、/空格 等边界切分（过半宽即可切），无标点时按字数硬切。
    """
    text = (text or "").strip()
    if not text:
        return []
    if len(text) <= limit:
        return [text]
    chunks: list[str] = []
    buf = ""
    for ch in text:
        buf += ch
        if (ch in "，。！？；、,!?; " and len(buf) >= limit // 2) or len(buf) >= limit:
            if buf.strip():
                chunks.append(buf.strip())
            buf = ""
    if buf.strip():
        chunks.append(buf.strip())
    return chunks
_RENDER_SEMAPHORE: asyncio.Semaphore | None = None

def _get_render_semaphore() -> asyncio.Semaphore:
    global _RENDER_SEMAPHORE, _MAX_CONCURRENT_RENDERS
    if _RENDER_SEMAPHORE is None:
        try:
            from clipwright.config import settings
            _MAX_CONCURRENT_RENDERS = getattr(settings, 'max_concurrent_renders', 2)
        except Exception:
            _MAX_CONCURRENT_RENDERS = 2
        _RENDER_SEMAPHORE = asyncio.Semaphore(_MAX_CONCURRENT_RENDERS)
    return _RENDER_SEMAPHORE

# ── GPU 编码智能探测（Bug3）──────────────────
_encoder_resolved: str | None = None

def reset_render_caches() -> None:
    """配置热更新后失效编码器探测与信号量缓存（下次使用时按新配置重建）。

    注意：``_ffmpeg_pool`` 线程池大小在导入时固定，不随此重建 ——
    ``max_concurrent_renders`` 仍需重启才完全生效（UI 已标注）。
    """
    global _encoder_resolved, _RENDER_SEMAPHORE
    _encoder_resolved = None
    _RENDER_SEMAPHORE = None

def _nvenc_runtime_probe() -> bool:
    """真实 NVENC 编码探针：探测发现 h264_nvenc 后，再做一次微缩真实编码。

    仅凭 ``ffmpeg -encoders`` 含 h264_nvenc 并不代表可用——若 NVIDIA 驱动版本
    低于 ffmpeg 构建要求（如 nvenc API 13.1 需要驱动 ≥610.00），运行时
    ``Error while opening encoder`` 会拖垮整次渲染（所有 trim 失败）。此处用
    320x240 0.2s 合成图真实编码一次，编码成功才算可用。结果不缓存（探测本身
    开销极小，且需反映当前驱动状态）。

    ⚠ 历史：探针帧尺寸曾用 64x64——低于 NVENC 最小支持尺寸（NVENC 对
    H.264 的 H 尺寸要求 ≥ 2 个 16px 宏块行，实际最小高 120），导致驱动返回
    ``invalid param (8)`` 被误判为"驱动版本过低"而错误回退 libx264。
    改用 320x240（高于 NVENC 最小支持尺寸）后，驱动正常时探针通过。
    """
    probe_out = _CLIPWRIGHT_TEMP / "nvenc_probe.mp4"
    try:
        probe_out.parent.mkdir(parents=True, exist_ok=True)
        r = subprocess.run(
            ["ffmpeg", "-y", "-loglevel", "error", "-f", "lavfi",
             "-i", "color=c=black:s=320x240:d=0.2",
             "-c:v", "h264_nvenc", "-pix_fmt", _current_pix_fmt(), str(probe_out)],
            capture_output=True, text=True, timeout=30,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        ok = r.returncode == 0 and probe_out.exists() and probe_out.stat().st_size > 0
        if not ok:
            stderr_head = "\n".join((r.stderr or "").strip().splitlines()[:2]) or "rc!=0"
            logger.warning(
                "[Render] nvenc 运行时编码探测失败（探针帧尺寸过小或驱动版本过旧）：\n%s",
                stderr_head,
            )
        return ok
    except Exception as e:
        logger.warning("[Render] nvenc 运行时编码探测异常: %s", e)
        return False
    finally:
        try:
            probe_out.unlink(missing_ok=True)
        except Exception:
            pass


def _resolve_encoder() -> str:
    """运行时探测可用的视频编码器（结果缓存）。

    判定规则（不硬编码假设）：
    1. ``ffmpeg -encoders`` 输出含 ``h264_nvenc``（编码器存在）
    2. ``nvidia-smi`` 返回 0 且输出含 NVIDIA GPU（驱动就绪）
    3. 真实 NVENC 编码探针通过（驱动版本满足 ffmpeg 构建要求，能实际编码）
    三条全满足 → h264_nvenc + 硬件解码；任一不满足 → 回退 libx264 并记录原因。
    探测结果缓存到模块级变量，并打印 [Render] encoder=... reason=... 日志。
    """
    global _encoder_resolved
    if _encoder_resolved:
        return _encoder_resolved

    # 配置显式指定（render_encoder 非空）→ 尊重配置，跳过探测
    try:
        from clipwright.config import settings
        configured = getattr(settings, 'render_encoder', '')
    except Exception:
        configured = ''
    if configured and configured.strip():
        _encoder_resolved = configured.strip()
        logger.info("[Render] encoder=%s reason=config", _encoder_resolved)
        return _encoder_resolved

    reason = "config 未指定"
    nvenc = False
    try:
        r = subprocess.run(["ffmpeg", "-encoders"], capture_output=True, text=True,
                           timeout=15, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        nvenc = "h264_nvenc" in (r.stdout or "")
    except Exception:
        pass

    gpu = False
    try:
        r = subprocess.run(["nvidia-smi", "--query-gpu=name", "--format=csv,noheader"],
                           capture_output=True, text=True, timeout=15,
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        gpu = r.returncode == 0 and bool((r.stdout or "").strip())
    except Exception:
        pass

    if nvenc and gpu and _nvenc_runtime_probe():
        _encoder_resolved = "h264_nvenc"
        reason = "nvenc encoder + NVIDIA GPU + 运行时探针通过"
    elif nvenc and gpu:
        _encoder_resolved = "libx264"
        reason = "nvenc 存在但运行时编码失败（驱动版本过低）→ 回退 CPU"
    else:
        _encoder_resolved = "libx264"
        reason = f"nvenc={nvenc} gpu={gpu} → 回退 CPU"
    logger.info("[Render] encoder=%s reason=%s", _encoder_resolved, reason)
    return _encoder_resolved

def _hwaccel_args(encoder: str) -> list[str]:
    """NVENC 路径输入解码前缀；libx264 返回空列表。"""
    if encoder == "h264_nvenc":
        return ["-hwaccel", "cuda"]
    return []

def _get_encoder() -> str:
    return _resolve_encoder()

def _get_preset() -> str:
    try:
        from clipwright.config import settings
        return getattr(settings, 'render_preset', 'medium')
    except Exception:
        return 'medium'

# ── Phase 3.3: 单次渲染编码器/预设/像素格式覆盖（contextvar，随 ctx.run 传播到线程池）──
_ENC_OVERRIDE: contextvars.ContextVar[str] = contextvars.ContextVar("clipwright_enc_override", default="")
_PRESET_OVERRIDE: contextvars.ContextVar[str] = contextvars.ContextVar("clipwright_preset_override", default="")
_PFMT_OVERRIDE: contextvars.ContextVar[str] = contextvars.ContextVar("clipwright_pfmt_override", default="")
_EXT_OVERRIDE: contextvars.ContextVar[str] = contextvars.ContextVar("clipwright_ext_override", default="mp4")
_BITRATE_OVERRIDE: contextvars.ContextVar[str] = contextvars.ContextVar("clipwright_bitrate_override", default="cq26")


#: 恒定质量模式的字形：cq26 / crf23 / CQ26 都认
_QUALITY_RE = re.compile(r"^(?:cq|crf)[:\s]?(\d{1,2})$", re.IGNORECASE)
#: 默认质量（用户 2026-10-28 裁定）：1080p30 图文/慢镜头内容 CQ26 肉眼无损
DEFAULT_QUALITY = "cq26"

# Composition can require several FFmpeg invocations. Keep those passes lossless
# and retain the requested delivery codec for the source trims and final encode.
_LOSSLESS_COMPOSITION = contextvars.ContextVar("clipwright_lossless_composition", default=False)



def parse_quality(value: str) -> int | None:
    """`"cq26"` / `"crf23"` → 26 / 23；不是质量语法则返回 None（按 ABR 处理）。"""
    m = _QUALITY_RE.match(str(value or "").strip())
    if not m:
        return None
    try:
        q = int(m.group(1))
    except ValueError:
        return None
    return q if 0 <= q <= 63 else None


def video_rate_args(encoder: str, bitrate: str) -> list[str]:
    """把 `bitrate` 翻译成 ffmpeg 码率/质量参数。

    - `cq26` / `crf26`：恒定质量（推荐，体积最小且画质稳定）
    - `5M` / `3000k`：传统 ABR（平台要求固定码率时用）
    """
    q = parse_quality(bitrate)
    if q is None:
        return ["-b:v", str(bitrate or "5M")]
    if encoder == "h264_nvenc":
        # NVENC 的恒定质量：VBR + CQ，b:v 必须给 0（否则退回 ABR）
        return ["-rc", "vbr", "-cq", str(q), "-b:v", "0"]
    if encoder in ("libx264", "libx265"):
        return ["-crf", str(q)]
    if encoder.startswith("prores"):
        return []  # ProRes 是帧内固定码率，无质量参数
    return ["-b:v", "5M"]


def _current_encoder() -> str:
    ov = _ENC_OVERRIDE.get()
    return ov or _get_encoder()


def _current_preset() -> str:
    ov = _PRESET_OVERRIDE.get()
    return ov or _get_preset()


def _current_pix_fmt() -> str:
    ov = _PFMT_OVERRIDE.get()
    return ov or "yuv420p"


def _current_ext() -> str:
    """批6：中间产物容器扩展名跟随交付预设（ProRes 必须 .mov——MP4 容器
    不支持 prores 编码，旧实现全部中间阶段硬编码 .mp4 → 全链 trim 失败）。"""
    ov = _EXT_OVERRIDE.get()
    return (ov or "mp4").lstrip(".")


def _current_bitrate() -> str:
    ov = _BITRATE_OVERRIDE.get()
    return ov or DEFAULT_QUALITY


def _bt709_args() -> list[str]:
    """显式标注 BT.709 色彩空间与 TV 有限范围，避免播放端/平台偏色与灰度漂移。"""
    return [
        "-colorspace", "bt709",
        "-color_primaries", "bt709",
        "-color_trc", "bt709",
        "-color_range", "tv",
    ]


def _ffmpeg_fps(fps: Any) -> str:
    """返回 FFmpeg 有理数帧率字符串（29.97 -> 30000/1001, 30.0 -> 30）。"""
    try:
        f = float(fps or 30.0)
        if f <= 0:
            f = 30.0
        return FrameRate.from_fps(f).name
    except (TypeError, ValueError, TimebaseError):
        return str(fps or 30)


def _mg_fastpath_enabled() -> bool:
    """V3：MG PIL 快路径开关（默认开；`CLIPWRIGHT_MG_FASTPATH=0/false/no` 关闭）。

    为什么默认开：快路径有**严格白名单**兜底——任何本模块不支持的元素类型/属性/CSS 值
    都会判定为"不可用"并回退 Chrome 路径，因此开启它不会改变"能不能渲染"，
    只改变"谁来渲染"。出问题的兜底手段是把该环境变量设为 0。
    """
    raw = (_os.environ.get("CLIPWRIGHT_MG_FASTPATH") or "").strip().lower()
    if raw in ("0", "false", "no", "off"):
        return False
    return True


def _encoder_stage_args(encoder: str, preset: str, pix_fmt: str | None = None) -> list[str]:
    """R3: 编码器条件化的阶段输出参数。

    - prores_ks 无 -preset 选项（传入会导致 encode error → 全部 trim 失败）；
    - pix_fmt 缺省取当前渲染 override（_current_pix_fmt），修复 PIP/MG/overlay
      阶段硬编码 yuv420p 破坏 10-bit/ProRes 交付的问题。
    """
    args = ["-c:v", encoder]
    if encoder != "prores_ks":
        args += ["-preset", preset]
    args += ["-pix_fmt", pix_fmt or _current_pix_fmt()]
    args += _bt709_args()
    return args



def _composition_ext() -> str:
    return "nut" if _LOSSLESS_COMPOSITION.get() else _current_ext()


def _composition_output_args(encoder: str, preset: str, bitrate: str) -> list[str]:
    if _LOSSLESS_COMPOSITION.get():
        return ["-c:v", "ffv1", "-pix_fmt", _current_pix_fmt(), *_bt709_args()]
    return [*_encoder_stage_args(encoder, preset), *video_rate_args(encoder, bitrate),
            *_delivery_extra_args(encoder)]


def _composition_hwaccel(encoder: str) -> list[str]:
    return [] if _LOSSLESS_COMPOSITION.get() else _hwaccel_args(encoder)


def _delivery_extra_args(encoder: str) -> list[str]:
    """交付级编码器附加参数（ProRes HQ profile / x265 静默模式）。"""
    if encoder.startswith("prores"):
        return ["-profile:v", "3"]  # prores_ks profile 3 = HQ 422
    if encoder == "libx265":
        return ["-x265-params", "log-level=error"]
    return []


# ── Phase 3.1: 渲染指纹与阶段缓存 ────────────────────────────
from clipwright.tool.video import _CLIPWRIGHT_TEMP
_VIDEO_CACHE_DIR = _CLIPWRIGHT_TEMP / "video_cache"
_VIDEO_CACHE_MAX_BYTES = 3 * 1024 ** 3  # 3GB 视频阶段缓存配额
try:
    _VIDEO_CACHE_DIR.mkdir(parents=True, exist_ok=True)
except Exception:
    pass


def _file_ident(p: Path) -> str:
    """文件身份：小文件内容哈希（精确），大文件路径+大小+mtime（廉价）。"""
    try:
        st = p.stat()
        if st.st_size < (1 << 20):  # ≤1MB：内容哈希（小型素材/测试可靠性，不受 mtime 粒度影响）
            try:
                return f"{p}|{hashlib.sha256(p.read_bytes()).hexdigest()}"
            except Exception:
                pass
        return f"{p}|{st.st_size}|{int(st.st_mtime)}"
    except Exception:
        return str(p)


def _media_source(clip) -> str:
    """Resolve the same local file as the editor without changing the asset ID."""
    from clipwright.security import assert_allowed_path

    meta = clip.metadata or {}
    local = meta.get("local_path")
    # 兼容直接挂在 clip.source_path（Clip extra=allow）或 metadata.source_path 的本地文件，
    # 与 asset_id（可能是纯 ID）分离解析。
    direct_source = getattr(clip, "source_path", None) or meta.get("source_path")
    for candidate in (local, direct_source, clip.asset_id):
        if not candidate:
            continue
        path = Path(candidate)
        if path.is_file():
            if candidate == local:
                assert_allowed_path(path.resolve())
            return str(path.resolve())
    if local or str(clip.asset_id).startswith(("asset_", "materials/")):
        raise ValueError(f"找不到素材 {clip.asset_id}，请重新关联文件后导出")
    return clip.asset_id


def _has_embedded_sound(src: str) -> bool:
    if not src or not Path(src).is_file():
        return False
    result = subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", "a:0",
         "-show_entries", "stream=index", "-of", "csv=p=0", src],
        capture_output=True, timeout=15,
    )
    return result.returncode == 0 and bool(result.stdout.strip())


def _timeline_render_fingerprint(
    timeline, output, width, height, fps, bitrate,
    audio_bitrate, audio_file_path, bgm_file_path, encoder, preset, pix_fmt,
) -> str:
    """整条时间线渲染指纹（无操作快速返回用）。"""
    try:
        canonical = json.dumps(timeline.model_dump(mode="json"), sort_keys=True, ensure_ascii=False)
    except Exception:
        canonical = str(timeline)
    payload = "|".join([
        "local-media-v5", canonical, str(output), str(width), str(height), str(fps), bitrate,
        audio_bitrate, audio_file_path or "", bgm_file_path or "", encoder, preset, pix_fmt,
    ])
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _video_stage_fingerprint(
    trimmed, text_overlays, overlay_segments, hf_ov_local,
    width, height, fps, bitrate, encoder, preset, pix_fmt,
    *, subtitle_burn_spec=None, transitions=(),
) -> str:
    """视频合成阶段指纹（trim 产物 + 文本/MG/画中画 + 设置）— 音频变更不影响本阶段。"""
    parts = [
        "lossless-composition-v1", _current_ext(), _caption_renderer(),
        json.dumps(subtitle_burn_spec, sort_keys=True, ensure_ascii=False),
        json.dumps(transitions),
        "|".join(_file_ident(Path(t)) for t in (trimmed or [])),
        json.dumps(text_overlays or [], sort_keys=True, ensure_ascii=False),
        json.dumps(overlay_segments or [], sort_keys=True, ensure_ascii=False),
        json.dumps(hf_ov_local or [], sort_keys=True, ensure_ascii=False),
        f"{width}x{height}@{fps}:{bitrate}:{encoder}:{preset}:{pix_fmt}",
    ]
    return hashlib.sha256("|".join(parts).encode("utf-8")).hexdigest()


def _prune_video_cache_dir() -> None:
    """按 mtime 删除超额旧阶段缓存（启动时 + 每次渲染前）。"""
    try:
        entries = sorted(_VIDEO_CACHE_DIR.glob("stage_*.*"), key=lambda p: p.stat().st_mtime)
        total = sum(p.stat().st_size for p in entries)
        for p in entries:
            if total <= _VIDEO_CACHE_MAX_BYTES:
                break
            try:
                total -= p.stat().st_size
                p.unlink(missing_ok=True)
            except Exception:
                pass
    except Exception:
        pass

def _geq_time_expr(expr: str) -> str:
    """把关键帧表达式的时间变量 `t` 换成 geq 的 `T`。

    只替换**独立的** `t`（`\\bt\\b`）：`lt(...)`、`pow(...)` 里的字母不受影响，
    否则把 `lt` 换成 `lT` 会让 ffmpeg 报未知函数。
    """
    return re.sub(r"\bt\b", "T", expr or "")


def mask_alpha_expression(
    kind: str,
    mask_rect: dict | None,
    *,
    points: int | None = None,
    rotation: float | None = None,
    feather: float | None = None,
    inverted: bool | None = None,
    width: int,
    height: int,
) -> tuple[str | None, str | None]:
    """形状蒙版 → geq 的 alpha 表达式（纯函数，便于单测）。

    返回 `(表达式, 警告)`：表达式为 None 表示该形状后端不支持（此时警告说明原因）。
    几何约定与预览一致：`mask_rect = {x, y, w, h}` 归一化，中心取 `(x+w/2, y+h/2)`，
    半径取 `w/2`、`h/2`（椭圆为半轴，多边形为外接半径）。

    羽化是在**隐函数**上做线性过渡（椭圆用归一化距离 d，多边形用各边内法向距离的最小值），
    因此与预览的软边近似在观感上一致；反相即 `255 - a`。
    """
    if kind in ("star", "heart"):
        return None, f"{kind} 蒙版当前仅预览生效（导出未支持），已跳过蒙版"
    if not isinstance(mask_rect, dict):
        return None, None
    try:
        mx = max(0.0, min(1.0, float(mask_rect.get("x", 0) or 0)))
        my = max(0.0, min(1.0, float(mask_rect.get("y", 0) or 0)))
        mw = max(0.0, min(1.0, float(mask_rect.get("w", 0) or 0)))
        mh = max(0.0, min(1.0, float(mask_rect.get("h", 0) or 0)))
    except (TypeError, ValueError):
        return None, None
    if mw <= 0.01 or mh <= 0.01:
        return None, None

    cx = (mx + mw / 2) * width
    cy = (my + mh / 2) * height
    rx = max(1.0, mw / 2 * width)
    ry = max(1.0, mh / 2 * height)
    # 羽化宽度换算成隐函数单位：椭圆用「相对最短半轴」，多边形用像素
    feather_px = max(0.0, float(feather or 0))
    invert = bool(inverted)

    if kind == "rect":
        # 矩形蒙版：区域内可见（不裁剪画幅），支持羽化与反相
        fx_px = f"{feather_px:.2f}"
        inner_x = f"(min(min(X-({cx-rx:.2f}),({cx+rx:.2f})-X),min(Y-({cy-ry:.2f}),({cy+ry:.2f})-Y)))"
        if feather_px <= 0:
            body = f"if(gte({inner_x},0),255,0)"
        else:
            body = f"255*clip(({inner_x})/{fx_px}+0.5,0,1)"
        return (f"255-({body})" if invert else body), None

    if kind == "ellipse":
        d = (f"(pow(X-{cx:.2f},2)/pow({rx:.2f},2)+pow(Y-{cy:.2f},2)/pow({ry:.2f},2))")
        if feather_px <= 0:
            body = f"if(lt({d},1),255,0)"
        else:
            # 羽化带换算到 d 空间：1 个单位 = 最短半轴像素
            band = max(1e-6, feather_px / max(1.0, min(rx, ry)))
            body = f"255*clip((1+{band:.6f}-{d})/(2*{band:.6f}),0,1)"
        return (f"255-({body})" if invert else body), None

    if kind == "polygon":
        import math

        sides = int(points or 5)
        sides = max(3, min(12, sides))
        rot = math.radians(float(rotation or 0))
        inner = math.cos(math.pi / sides)
        # 每条边的内法向单位向量在归一化椭圆坐标下的判定值
        terms: list[str] = []
        for i in range(sides):
            theta = rot + 2 * math.pi * i / sides
            nx = math.cos(theta)
            ny = math.sin(theta)
            terms.append(
                f"({inner:.6f}-(({nx:.6f})*(X-{cx:.2f})/{rx:.2f}+({ny:.6f})*(Y-{cy:.2f})/{ry:.2f}))"
            )
        if feather_px <= 0:
            expr = "*".join(f"if(gte({t},0),1,0)" for t in terms)
            body = f"255*({expr})"
        else:
            band = max(1e-6, feather_px / max(1.0, min(rx, ry)))
            # 每条边给一个线性过渡因子，乘积即"圆角羽化"（无需几何布尔运算）
            expr = "*".join(f"clip(({t})/{band:.6f}+1,0,1)" for t in terms)
            body = f"255*({expr})"
        return (f"255-({body})" if invert else body), None

    return None, None


def _fmt_sec(v: float) -> str:
    """把秒数格式化为紧凑字符串（去掉尾零，避免浮点噪声污染 filter 表达式）。

    12.5 → "12.5", 15.0 → "15", 0.0 → "0"。
    """
    return f"{v:g}"


# ── 多图层 z-order 与纯动画画布辅助 ──────────────────────────

_OVERLAY_LAYER_RANK = {
    "bg_anim": 0,
    "main_anim": 1,
    "accent_anim": 2,
    "text_mg": 3,
    "text": 3,
    "caption": 3,
}
_HEX_COLOR_RE = re.compile(r"^#([0-9a-fA-F]{3}|[0-9a-fA-F]{6}|[0-9a-fA-F]{8})$")
_RGB_COLOR_RE = re.compile(
    r"^rgba?\(\s*(\d{1,3})\s*,\s*(\d{1,3})\s*,\s*(\d{1,3})(?:\s*,\s*[0-9.]+)?\s*\)$"
)


def _is_valid_mg_def(mg_def: Any) -> bool:
    """轻量结构校验：带非空 elements 列表的 dict 才视为可渲染 MGDef。"""
    return (
        isinstance(mg_def, dict)
        and isinstance(mg_def.get("elements"), list)
        and len(mg_def["elements"]) > 0
    )


def _overlay_layer_rank(layer: Any, default: int = 1) -> int:
    if not layer:
        return default
    return _OVERLAY_LAYER_RANK.get(str(layer).strip().lower(), default)


def _resolve_overlay_layer(track: Any, clip: Any = None, default: str = "main_anim") -> str:
    cmeta = getattr(clip, "metadata", None) or {}
    tmeta = getattr(track, "metadata", None) or {}
    for raw in (cmeta.get("layer"), tmeta.get("layer")):
        if raw is not None and str(raw).strip():
            return str(raw).strip()
    for raw in (getattr(track, "name", ""), getattr(track, "id", "")):
        key = str(raw or "").strip().lower()
        if key in _OVERLAY_LAYER_RANK:
            return key
    return default


def _overlay_track_hidden(track: Any) -> bool:
    if bool(getattr(track, "muted", False)):
        return True
    meta = getattr(track, "metadata", None) or {}
    return (
        meta.get("visible") is False
        or meta.get("hidden") is True
        or meta.get("invisible") is True
    )


def _normalize_ffmpeg_color(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    s = value.strip()
    if not s:
        return None
    m = _HEX_COLOR_RE.match(s)
    if m:
        h = m.group(1).lower()
        if len(h) == 3:
            h = "".join(ch * 2 for ch in h)
        elif len(h) == 8:
            h = h[:6]
        return f"0x{h}"
    if re.fullmatch(r"0x[0-9a-fA-F]{6}", s):
        return "0x" + s[2:].lower()
    m = _RGB_COLOR_RE.match(s)
    if m:
        r, g, b = (max(0, min(255, int(m.group(i)))) for i in (1, 2, 3))
        return f"0x{r:02x}{g:02x}{b:02x}"
    if re.fullmatch(r"[a-zA-Z]{3,20}", s):
        return s.lower()
    return None


def _mg_def_background_color(mg_def: Any) -> str | None:
    if not isinstance(mg_def, dict):
        return None
    for elem in mg_def.get("elements") or []:
        if not isinstance(elem, dict):
            continue
        if str(elem.get("type") or "").strip().lower() not in ("bg", "background"):
            continue
        for key in ("background", "background_color", "color", "fill"):
            color = _normalize_ffmpeg_color(elem.get(key))
            if color:
                return color
    style = mg_def.get("style")
    if isinstance(style, dict):
        color = _normalize_ffmpeg_color(style.get("background"))
        if color:
            return color
    return None


# ── 转场漂移校正（O1：在整数 tick 上算） ────────────────────
#
# xfade 每处转场让成片缩短 transition_duration，下游字幕/MG/PIP/音频必须按
# **该时间点之前累计的转场时长**整体前移。累计值用整数 tick 相加，再用整数
# 减法校正起点；浮点累加会让「同一时间点」经两条路径算出不同值
# （30000/1001 下约 20% 不严格相等，见 utils/timebase.py），而这里算出来的
# 起点正是要跟音频/字幕逐段比较的值。


_NO_XFADE_TRANSITIONS = frozenset({"", "none", "hard_cut", "cut"})


def _segment_xfade_duration_sec(seg: dict | None) -> float:
    """统一的片段边界 xfade 有效时长（秒）。

    - 显式声明了活跃转场（`transition_in` 非 None/""/"none"/"hard_cut"/"cut"）且
      `transition_duration_sec` 为 None 或非法时，与 `_has_active_xfade` / `_concat_xfade_parallel`
      一致默认 0.4s；
    - 未声明 `transition_in`（历史单测夹具仅传数值 `transition_duration_sec`）时，仅采纳合法正数值；
    - 时长 < 0.2s 按硬切处理，返回 0.0s（不产生时间前移或时长侵蚀）。
    """
    if not isinstance(seg, dict):
        return 0.0
    tt = seg.get("transition_in")
    tt_norm = str(tt).strip().lower() if tt is not None else ""
    if tt_norm in _NO_XFADE_TRANSITIONS:
        if tt is None or tt_norm == "":
            raw_td = seg.get("transition_duration_sec", 0.0)
            if raw_td is None:
                return 0.0
            try:
                td = float(raw_td)
            except (TypeError, ValueError):
                return 0.0
            return td if (math.isfinite(td) and td >= 0.2) else 0.0
        return 0.0
    raw_td = seg.get("transition_duration_sec", 0.4)
    if raw_td is None:
        td = 0.4
    else:
        try:
            td = float(raw_td)
        except (TypeError, ValueError):
            td = 0.4
    if not math.isfinite(td):
        td = 0.4
    return td if td >= 0.2 else 0.0


def transition_shift_ticks(video_segments: list[dict]) -> list[int]:
    """每个片段之前累计的转场漂移（tick 整数）。

    `shifts[i]` = 第 i 段起点之前所有转场的时长之和（包含第 i 段自身开头的 `transition_in`，
    因为第 i 段的 xfade 在第 i-1 段末尾提前开始）。非法/缺失时长、`hard_cut`/`none`/`cut`
    以及 `< 0.2s` 短转场按 0 计；活跃转场缺省时长默认 0.4s。
    """
    shifts: list[int] = []
    cumulative = 0
    for index, seg in enumerate(video_segments or []):
        if index > 0:
            duration = _segment_xfade_duration_sec(seg)
            if duration > 0.0:
                cumulative += seconds_to_ticks(duration)
        shifts.append(cumulative)
    return shifts


def _plan_gap_filled_segments(video_segments: list[dict]) -> list[tuple[int | None, dict]]:
    """展开空洞填充段（与 `_concat_segments` 保持完全一致，且不制造幽灵转场）。"""
    planned: list[tuple[int | None, dict]] = []
    cursor = 0.0
    for idx, seg in enumerate(video_segments or []):
        start = float((seg or {}).get("start_sec", 0) or 0)
        dur = float((seg or {}).get("duration_sec", 0) or 0)
        if start > cursor + 0.05:
            planned.append((
                None,
                {
                    "start_sec": cursor,
                    "duration_sec": start - cursor,
                    "transition_in": None,
                    "transition_duration_sec": 0.0,
                    "_is_gap": True,
                },
            ))
        planned.append((idx, seg))
        cursor = max(cursor, start + dur)
    return planned


def _has_active_xfade(video_segments: list[dict]) -> bool:
    """至少 2 个有效片段且存在合法转场（td >= 0.2 且非 hard_cut/none/cut）时启用 xfade。"""
    if len(video_segments or []) < 2:
        return False
    for i in range(1, len(video_segments)):
        seg = video_segments[i] or {}
        tt_norm = str(seg.get("transition_in") or "").strip().lower()
        if tt_norm in _NO_XFADE_TRANSITIONS:
            continue
        if _segment_xfade_duration_sec(seg) >= 0.2:
            return True
    return False


def shift_ticks_for(t_sec: float, video_segments: list[dict], shifts: list[int]) -> int:
    """时间点 `t_sec` 所属片段之前累计的漂移（tick）。"""
    for index in range(len(video_segments) - 1, -1, -1):
        try:
            if float(t_sec) >= float((video_segments[index] or {}).get("start_sec", 0) or 0):
                return shifts[index]
        except (TypeError, ValueError, IndexError):
            continue
    return 0


def frame_align_overlay_enabled() -> bool:
    """校正后的 overlay 起点是否吸附到渲染帧边界（`CLIPWRIGHT_FRAME_ALIGN_OVERLAY=0` 关闭）。

    吸附让 overlay/字幕的 `enable=between(t,a,b)` 落在整帧上，「显示 N 帧」准确；
    不吸附时改前/改后的差通常小于 1 帧，肉眼不可见但会让帧计数不准。
    音频不吸附（见 `corrected_start_sec(align=False)`）。
    """
    return (os.environ.get("CLIPWRIGHT_FRAME_ALIGN_OVERLAY") or "1").strip() != "0"


def corrected_start_sec(
    start: Any,
    video_segments: list[dict],
    shifts: list[int],
    frame_rate: Any = None,
    *,
    align: bool = True,
) -> float | None:
    """按转场漂移前移时间点，返回校正后的秒（非法输入返回 None，调用方保持原值）。

    `align=True`（视觉 overlay）时吸附到帧边界；`align=False`（音频）只做 tick
    精确减法——音频没有帧概念，挪半个帧以内只会引入与画面的无谓相位偏移。
    """
    try:
        at = float(start)
        ticks = seconds_to_ticks(at) - shift_ticks_for(at, video_segments, shifts)
    except (TypeError, ValueError, TimebaseError):
        return None
    if ticks < 0:
        ticks = 0
    if align and frame_align_overlay_enabled():
        try:
            ticks = snap_ticks(ticks, FrameRate.from_fps(float(frame_rate or 30.0)), mode="nearest")
        except (TimebaseError, TypeError, ValueError):
            pass
    return ticks_to_seconds(ticks)

def _caption_renderer() -> str:
    """字幕渲染器：ass（默认，libass 全 14 字段）| drawtext（旧滤镜回退）。"""
    try:
        from clipwright.config import settings
        return getattr(settings, 'caption_renderer', 'ass')
    except Exception:
        return 'ass'

# ── 工具函数 ──────────────────────────────────

_ffmpeg_checked = False
_ffmpeg_ok = False
_ffmpeg_version = ""

def ffmpeg_available() -> tuple[bool, str]:
    global _ffmpeg_checked, _ffmpeg_ok, _ffmpeg_version
    if not _ffmpeg_checked:
        try:
            r = subprocess.run(["ffmpeg", "-version"], capture_output=True, text=True, timeout=10)
            if r.returncode == 0:
                _ffmpeg_ok = True
                _ffmpeg_version = r.stdout.split("\n")[0][:80] if r.stdout else "ffmpeg"
            else:
                _ffmpeg_ok = False
                _ffmpeg_version = "ffmpeg 返回非零退出码"
        except FileNotFoundError:
            _ffmpeg_ok = False
            _ffmpeg_version = "未找到 ffmpeg (PATH 中无)"
        except subprocess.TimeoutExpired:
            _ffmpeg_ok = False
            _ffmpeg_version = "ffmpeg 检测超时"
        except Exception as e:
            _ffmpeg_ok = False
            _ffmpeg_version = f"ffmpeg 检测失败: {e}"
        _ffmpeg_checked = True
    return _ffmpeg_ok, _ffmpeg_version

_xfade_support_cache: bool | None = None


def _ffmpeg_supports_xfade() -> bool:
    """R11: 进程内缓存探测结果（每次转场渲染都 shell out 一次 ffmpeg -filters）。"""
    global _xfade_support_cache
    if _xfade_support_cache is not None:
        return _xfade_support_cache
    try:
        r = subprocess.run(["ffmpeg", "-filters"], capture_output=True, text=True, timeout=10)
        if "xfade" in (r.stdout or ""):
            _xfade_support_cache = True
        else:
            _xfade_support_cache = False
    except Exception:
        _xfade_support_cache = None  # 探测失败不缓存，下次重试
    return _xfade_support_cache

def _sanitize_ffmpeg_error(stderr: bytes | str, max_len: int = 150) -> str:
    text = stderr.decode("utf-8", errors="replace") if isinstance(stderr, bytes) else str(stderr)
    lines = [l.strip() for l in text.split("\n") if l.strip()]
    key = [l for l in lines if any(kw in l.lower() for kw in
           ["error", "invalid", "not found", "cannot", "unknown", "failed", "permission"])]
    return " | ".join((key or lines[-3:])[-3:])[:max_len]

def _get_actual_duration(video_path: str) -> float:
    try:
        r = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration",
                           "-of", "json", video_path], capture_output=True, text=True, timeout=15)
        return float(json.loads(r.stdout).get("format", {}).get("duration", 0))
    except Exception:
        return 0

def _is_valid_video(path: str | Path, min_bytes: int = 1024,
                    require_streams: bool = False) -> bool:
    """ffmpeg 输出有效性：存在且非空（ffmpeg -y 失败也会留下 0 字节占位文件，
    仅检查 exists() 会把失败误判为成功，导致最终导出空视频）。

    require_streams=True 时再经 ffprobe 校验有效时长（拒绝单帧碎片）且含视频流——
    用于拼接/转场/合成/混音等关键产物，防止单帧残片被回退链判为有效而静默丢内容。
    注：无损 NUT 中间件会按「帧数-1」报告 format.duration（如 10fps×1.0s → 0.9s），
    因此阈值不能固定为 1.0s，否则合法短片会被误判为无效并触发递归降级。
    """
    try:
        p = Path(path)
        if not (p.exists() and p.stat().st_size >= min_bytes):
            return False
    except Exception:
        return False
    if not require_streams:
        return True
    try:
        if _get_actual_duration(str(p)) < 0.25:
            return False
        r = subprocess.run(
            ["ffprobe", "-v", "error", "-select_streams", "v", "-of", "json",
             "-show_entries", "stream=codec_type", str(p)],
            capture_output=True, text=True, timeout=20)
        streams = (json.loads(r.stdout or "{}").get("streams") or [])
        return bool(streams)
    except Exception:
        return False

_font_file_cache: str | None = None

def _resolve_system_font() -> str:
    """解析一个可用的字体文件路径（过滤器可用形式）。

    两个硬约束：
    1. 本项目 ffmpeg 是带 fontconfig 的静态构建；Windows 无 fontconfig 配置，
       所有 drawtext 会报 "Fontconfig error: Cannot load default config file"。
    2. 该构建的过滤器解析器**不识别 ``\\:`` 转义**，Windows 盘符 ``C:`` 会被
       当作参数分隔符截断 → fontfile 必须用**无冒号**的路径。
    因此：Windows 下把系统字体复制到项目 ``_fonts/``（相对 CWD 路径，无盘符），
    Unix 下直接返回系统字体绝对路径（无冒号，过滤器可用）。
    """
    global _font_file_cache
    if _font_file_cache is not None:
        return _font_file_cache

    # Windows：复制 CJK 字体到项目 _fonts/（相对路径，过滤器可解析）
    win_fonts = [
        r"C:\Windows\Fonts\msyh.ttc",    # 微软雅黑（中文字幕首选）
        r"C:\Windows\Fonts\msyhbd.ttc",
        r"C:\Windows\Fonts\simhei.ttf",  # 黑体
        r"C:\Windows\Fonts\simsun.ttc",  # 宋体
        r"C:\Windows\Fonts\arial.ttf",
    ]
    for src in win_fonts:
        if Path(src).exists():
            try:
                dest_dir = Path.cwd() / "_fonts"
                dest_dir.mkdir(parents=True, exist_ok=True)
                dest = dest_dir / Path(src).name
                if not dest.exists():
                    import shutil
                    shutil.copy2(src, dest)
                # 用正斜杠相对路径（与 CWD 一致），避免盘符冒号
                _font_file_cache = f"_fonts/{Path(src).name}"
                return _font_file_cache
            except Exception:
                continue

    unix_fonts = [
        "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
        "/System/Library/Fonts/PingFang.ttc",
        "/System/Library/Fonts/Helvetica.ttc",
    ]
    for p in unix_fonts:
        if Path(p).exists():
            _font_file_cache = p
            return p
    _font_file_cache = ""
    return ""

# ── 粗体字体解析（任务 31）────────────────────────
# 项目无 fontconfig.py：已知字族映射到 Windows 粗体变体，找不到回退普通字族。
_BOLD_FONT_MAP: dict[str, str] = {
    "msyh": "msyhbd.ttc",
    "microsoftyahei": "msyhbd.ttc",
    "microsoft yahei": "msyhbd.ttc",
    "微软雅黑": "msyhbd.ttc",
    "simhei": "simhei.ttf",
    "simsun": "simsunb.ttf",
    "宋体": "simsunb.ttf",
    "黑体": "simhei.ttf",
    "msjh": "msjhbd.ttc",
    "microsoft jhenghei": "msjhbd.ttc",
    "malgun": "malgunbd.ttf",
    "malgun gothic": "malgunbd.ttf",
    "sans-serif": "arialbd.ttf",
    "arial": "arialbd.ttf",
    "helvetica": "arialbd.ttf",
    "times new roman": "timesbd.ttf",
    "times": "timesbd.ttf",
    "courier new": "courbd.ttf",
    "jetbrains mono": "JetBrainsMono-Bold.ttf",
    "jetbrainsmono": "JetBrainsMono-Bold.ttf",
}
_bold_font_cache: dict[str, str] = {}


def _resolve_bold_font(family: str = "") -> str:
    """解析字族的粗体变体（过滤器可用形式，无盘符冒号）。

    与 _resolve_system_font 同约束：Windows 下复制到项目 _fonts/ 用相对路径。
    空 family 默认 msyh；找不到映射/文件则回退普通字族。
    """
    key = (family or "msyh").strip().lower()
    if key in _bold_font_cache:
        return _bold_font_cache[key]
    bold_name = _BOLD_FONT_MAP.get(key)
    if not bold_name:
        fallback = _resolve_system_font()
        _bold_font_cache[key] = fallback
        return fallback
    src = Path(r"C:\Windows\Fonts") / bold_name
    if not src.exists():
        fallback = _resolve_system_font()
        _bold_font_cache[key] = fallback
        return fallback
    try:
        dest_dir = Path.cwd() / "_fonts"
        dest_dir.mkdir(parents=True, exist_ok=True)
        dest = dest_dir / src.name
        if not dest.exists():
            import shutil
            shutil.copy2(src, dest)
        resolved = f"_fonts/{src.name}"
        _bold_font_cache[key] = resolved
        return resolved
    except Exception:
        fallback = _resolve_system_font()
        _bold_font_cache[key] = fallback
        return fallback


def _build_glow_underlay(text: str, font_size, glow_color: str, glow_width: float,
                         font_arg: str, x: str, y: str, enable: str, alpha: str = "") -> str:
    """发光底层通道 drawtext（glow 双通道方案）。

    与主文本同 enable 窗口/同坐标/同 fontfile/fontsize；底层在前，主文本在后。
    用描边（bordercolor=glow_color, borderw=glow_width）形成光晕，
    fontcolor 半透明（0xCOLOR@0.6）避免遮盖主文本；glow_width 上限 20px 防 FFmpeg 裁剪。
    """
    c = color_to_drawtext(glow_color)
    w = max(1, min(int(round(float(glow_width))), 20))
    safe = escape_drawtext_text(text)
    parts = [
        f"drawtext=text='{safe}'{font_arg}",
        f"fontsize={font_size}",
        f"fontcolor={c}@0.6",
        f"borderw={w}",
        f"bordercolor={c}",
        f"x={x}",
        f"y={y}",
    ]
    if alpha:
        parts.append(f"alpha={alpha}")
    parts.append(f"enable='{enable}'")
    return ":".join(parts)

# 裁剪缓存（持久化目录，不随 render 清理删除）
# 生产加固 1.7: LRU 淘汰（条数 + 磁盘配额），淘汰时删除磁盘文件；启动时清理超额旧文件。
import threading as _threading
from collections import OrderedDict
from clipwright.tool.video import _CLIPWRIGHT_TEMP
_trim_cache: "OrderedDict[str, str]" = OrderedDict()
_trim_cache_lock = _threading.Lock()
_TRIM_CACHE_MAX = 512
_TRIM_CACHE_MAX_BYTES = 2 * 1024 ** 3  # 2GB 磁盘配额
_TRIM_CACHE_DIR = _CLIPWRIGHT_TEMP / "trim_cache"
_TRIM_CACHE_DIR.mkdir(parents=True, exist_ok=True)


def _trim_cache_put_locked(cache_key: str, path: str) -> None:
    """LRU 写入（调用方持锁）：重复键移到最新；超额淘汰最旧并删盘文件。"""
    _trim_cache[cache_key] = path
    _trim_cache.move_to_end(cache_key)
    while len(_trim_cache) > _TRIM_CACHE_MAX:
        _old_key, _old_path = _trim_cache.popitem(last=False)
        # 不要在这里删盘：同一轮渲染可能已有 >MAX 个 trim 被并发创建，
        # 旧实现删掉“最旧”文件，恰好把本轮还要 concat 的片段删掉 →
        # concat 只剩 55/69 段（video 538s / audio 702s 的根因）。
        # 磁盘清理交给 _prune_trim_cache_dir（只删 >10min 的旧文件）。


def _prune_trim_cache_dir() -> None:
    """按 mtime 删除超额旧文件（启动时 + 每次渲染前调用，成本一次 scandir）。"""
    try:
        import time as _time
        now = _time.time()
        # 10 分钟内的新文件可能被在用渲染引用——清理时跳过
        entries = sorted(
            (p for p in _TRIM_CACHE_DIR.glob("trim_*.*")
             if now - p.stat().st_mtime > 600),
            key=lambda p: p.stat().st_mtime)
        total = sum(p.stat().st_size for p in entries)
        for p in entries:
            if total <= _TRIM_CACHE_MAX_BYTES:
                break
            try:
                total -= p.stat().st_size
                p.unlink(missing_ok=True)
            except Exception:
                pass
    except Exception:
        pass


_prune_trim_cache_dir()

def _trim_cache_key(src: str, offset: float, dur: float, width: int, height: int,
                    speed: float = 1.0, image_fit: str = "", transform: str = "",
                    kfs: str = "", kb: str = "", mask: str = "", frames: int = 0,
                    framing: str = "") -> str:
    # /D2/V4/V3: 速度、填充模式、静态变换与关键帧都影响输出内容，必须进缓存键
    # 轮 85: kenburns 改变画面（图片推近），同样必须进键
    # O-遮罩升级: 蒙版（类型/区域/羽化/反相/点数/旋转）同样改变像素，**必须进键**——
    # 否则同一素材换个蒙版会命中上一版缓存，表现为"蒙版没生效"
    # M4/B4.6: framing_keyframes 改变缩放/平移/圆角/裁切像素，同样必须进键
    raw = (
        f"{src}|{offset:.2f}|{dur:.2f}|{width}x{height}|{speed:.3f}|{image_fit}|"
        f"{transform}|{kfs}|{kb}|{mask}|{frames}|{framing}"
    )
    return hashlib.sha256(raw.encode()).hexdigest()


# ── M4/B4.6: 口播视频自主构图运镜（framing_keyframes → FFmpeg 滤镜） ──────────

_FRAMING_EASING_DIRECT: dict[str, str] = {
    "ease": "ease-in-out",
    "back-out": "ease-out-back",
    "backout": "ease-out-back",
    "elastic-out": "ease-out-elastic",
    "elasticout": "ease-out-elastic",
    "bounce": "ease-out-bounce",
    "bounce-out": "ease-out-bounce",
    "bouncein": "ease-out-bounce",
}


def _framing_finite(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        num = float(value)
    except (TypeError, ValueError):
        return None
    return num if math.isfinite(num) else None


def _framing_num(value: float) -> str:
    """数值 → FFmpeg 表达式字面量（定点格式，避免科学计数法）。"""
    try:
        f = float(value)
    except (TypeError, ValueError):
        return "0"
    if not math.isfinite(f):
        f = 0.0
    s = f"{f:.6f}".rstrip("0").rstrip(".")
    return s if s not in ("", "-0") else "0"


def _parse_cubic_bezier(raw: Any) -> tuple[float, float, float, float] | None:
    """Parse a valid CSS cubic-bezier(x1,y1,x2,y2) timing function."""
    if not isinstance(raw, str):
        return None
    text = raw.strip().lower().replace(" ", "")
    if not (text.startswith("cubic-bezier(") and text.endswith(")")):
        return None
    try:
        parts = [float(part) for part in text[len("cubic-bezier("):-1].split(",")]
    except (TypeError, ValueError):
        return None
    if len(parts) != 4 or not all(math.isfinite(v) for v in parts):
        return None
    x1, y1, x2, y2 = parts
    if not (0.0 <= x1 <= 1.0 and 0.0 <= x2 <= 1.0):
        return None
    return x1, y1, x2, y2


def _cubic_bezier_value(progress: float, params: tuple[float, float, float, float]) -> float:
    x1, y1, x2, y2 = params
    p = max(0.0, min(1.0, float(progress)))
    if p <= 0.0:
        return 0.0
    if p >= 1.0:
        return 1.0
    lo, hi = 0.0, 1.0
    for _ in range(40):
        t = (lo + hi) / 2.0
        x = 3.0 * (1.0 - t) ** 2 * t * x1 + 3.0 * (1.0 - t) * t ** 2 * x2 + t ** 3
        if x < p:
            lo = t
        else:
            hi = t
    t = (lo + hi) / 2.0
    return 3.0 * (1.0 - t) ** 2 * t * y1 + 3.0 * (1.0 - t) * t ** 2 * y2 + t ** 3


def _cubic_bezier_u_expr(params: tuple[float, float, float, float], u: str, segments: int = 24) -> str:
    """Evaluate CSS cubic-bezier(x1,y1,x2,y2) in FFmpeg's expression language."""
    points = [(0.0, 0.0)]
    for i in range(1, segments):
        x = i / segments
        points.append((x, _cubic_bezier_value(x, params)))
    points.append((1.0, 1.0))
    expr = "1"
    for (x0, y0), (x1, y1) in zip(reversed(points[:-1]), reversed(points[1:])):
        seg = f"{_framing_num(y0)}+({_framing_num(y1 - y0)})*(({u})-{_framing_num(x0)})/{_framing_num(x1 - x0)}"
        expr = f"if(lt({u},{_framing_num(x1)}),{seg},{expr})"
    return f"({expr})"


def _framing_easing_expr(name: Any, u: str) -> str:
    params = _parse_cubic_bezier(name)
    if params is not None:
        return _cubic_bezier_u_expr(params, u)
    return easing_u(name, u)


def _framing_easing_key(raw: Any) -> str:
    """把 framing easing 归一为标准名或 canonical cubic-bezier 字符串。"""
    if not isinstance(raw, str) or not raw.strip():
        return "linear"
    low = raw.strip().lower().replace("_", "-").replace(" ", "")
    direct = _FRAMING_EASING_DIRECT.get(low)
    if direct and direct in EASING_EXPR:
        return direct
    if low.startswith("cubic-bezier("):
        parsed = _parse_cubic_bezier(low)
        if parsed is not None:
            compact = tuple(round(v, 6) for v in parsed)
            if compact == (0.42, 0.0, 0.58, 1.0):
                return "ease-in-out"
            if compact == (0.25, 0.1, 0.25, 1.0):
                return "ease-in-out"
            if compact == (0.0, 0.0, 0.58, 1.0):
                return "ease-out"
            return "cubic-bezier(" + ",".join(_framing_num(v) for v in parsed) + ")"
        return "linear"
    try:
        from clipwright.animation.mg.validator import normalize_easing

        normalized = normalize_easing(raw.strip())
    except Exception:  # noqa: BLE001 — 校验器不可用时直接按原始串匹配
        normalized = raw.strip()
    key = str(normalized or "linear").strip().lower().replace("_", "-")
    key = _FRAMING_EASING_DIRECT.get(key, key)
    return key if key in EASING_EXPR else "linear"


def _normalize_framing_keyframes(raw: Any) -> list[dict[str, Any]]:
    """容错归一 clip.framing_keyframes（与前端 normalizeFramingKeyframes 同语义）。

    旧工程/手工编辑可含非法条目：跳过无合法 time_sec 的项，缺省 scale/translate/
    radius/crop 按 identity 补齐；永不抛异常（framing 为空时调用方走原路径）。
    """
    if isinstance(raw, tuple):
        raw = list(raw)
    if not isinstance(raw, list):
        return []
    out: list[dict[str, Any]] = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        t_val = _framing_finite(item.get("time_sec"))
        if t_val is None or t_val < 0.0:
            continue
        scale = _framing_finite(item.get("scale"))
        scale = scale if scale is not None and scale > 0.0 else 1.0
        tx = _framing_finite(item.get("translate_x"))
        ty = _framing_finite(item.get("translate_y"))
        br_raw = _framing_finite(item.get("border_radius"))
        br = max(0.0, br_raw if br_raw is not None else 0.0)
        ease_key = _framing_easing_key(item.get("easing"))
        has_crop = False
        cx = cy = 0.0
        cw = ch = 1.0
        crop = item.get("crop_rect")
        if isinstance(crop, dict):
            cx_r = _framing_finite(crop.get("x"))
            cy_r = _framing_finite(crop.get("y"))
            cw_r = _framing_finite(crop.get("w"))
            ch_r = _framing_finite(crop.get("h"))
            if (
                cx_r is not None and cy_r is not None
                and cw_r is not None and ch_r is not None
                and cw_r > 1e-4 and ch_r > 1e-4
            ):
                cx = max(0.0, min(0.999, cx_r))
                cy = max(0.0, min(0.999, cy_r))
                cw = max(0.001, min(1.0 - cx, cw_r))
                ch = max(0.001, min(1.0 - cy, ch_r))
                has_crop = True
        out.append({
            "time_sec": float(t_val),
            "scale": float(scale),
            "translate_x": float(tx) if tx is not None else 0.0,
            "translate_y": float(ty) if ty is not None else 0.0,
            "border_radius": float(br),
            "easing": ease_key,
            "cx": cx,
            "cy": cy,
            "cw": cw,
            "ch": ch,
            "has_crop": has_crop,
        })
    out.sort(key=lambda kf: float(kf["time_sec"]))
    return out


def _framing_prop_expr(
    kfs: list[dict[str, Any]],
    key: str,
    default: float,
    var: str = "t",
) -> str:
    """构造单属性分段缓动表达式（窗口外钳位端点；纯常量直接化简）。"""
    pts: list[tuple[float, float, str]] = []
    is_crop = key in ("cx", "cy", "cw", "ch")
    for kf in kfs:
        if is_crop:
            if kf.get("has_crop"):
                val = float(kf.get(key, default))
            else:
                val = 0.0 if key in ("cx", "cy") else 1.0
        else:
            val = float(kf.get(key, default))
        pts.append((float(kf["time_sec"]), val, str(kf.get("easing") or "linear")))
    if not pts:
        return _framing_num(default)
    if all(abs(v - pts[0][1]) <= 1e-9 for _, v, _ in pts):
        return _framing_num(pts[0][1])
    expr = _framing_num(pts[-1][1])
    for i in range(len(pts) - 2, -1, -1):
        t0, v0, e0 = pts[i]
        t1, v1, _ = pts[i + 1]
        if abs(v1 - v0) <= 1e-9:
            seg = _framing_num(v0)
        else:
            span = t1 - t0
            if span <= 1e-9:
                seg = _framing_num(v1)
            else:
                u = f"(({var}-{_framing_num(t0)})/{_framing_num(span)})"
                e = _framing_easing_expr(e0, u)
                seg = (
                    f"{_framing_num(v0)}+({_framing_num(v1)}-"
                    f"{_framing_num(v0)})*({e})"
                )
        expr = f"if(lt({var},{_framing_num(t1)}),{seg},{expr})"
    if pts[0][0] > 1e-9:
        expr = (
            f"if(lt({var},{_framing_num(pts[0][0])}),"
            f"{_framing_num(pts[0][1])},{expr})"
        )
    return expr


def _framing_ease_py(name: Any, u: float) -> float:
    """与 keyframes_expr.EASING_EXPR 同公式的 Python 缓动求值（用于 padding 极值采样）。"""
    x = max(0.0, min(1.0, float(u)))
    key = str(name or "linear").strip().lower()
    params = _parse_cubic_bezier(key)
    if params is not None:
        return _cubic_bezier_value(x, params)
    if key in ("linear", ""):
        return x
    if key in ("ease-in", "ease-in-quad"):
        return x * x
    if key in ("ease-out", "ease-out-quad"):
        return x * (2.0 - x)
    if key in ("ease-in-out", "ease-in-out-quad"):
        return 2.0 * x * x if x < 0.5 else -1.0 + (4.0 - 2.0 * x) * x
    if key == "ease-in-cubic":
        return x ** 3
    if key == "ease-out-cubic":
        return 1.0 + (x - 1.0) ** 3
    if key == "ease-in-out-cubic":
        return 4.0 * x ** 3 if x < 0.5 else 1.0 + 4.0 * (x - 1.0) ** 3
    if key == "ease-in-quart":
        return x ** 4
    if key == "ease-out-quart":
        return 1.0 - (x - 1.0) ** 4
    if key == "ease-in-out-quart":
        return 8.0 * x ** 4 if x < 0.5 else 1.0 - 8.0 * (x - 1.0) ** 4
    if key == "ease-in-expo":
        return 2.0 ** (10.0 * x - 10.0)
    if key == "ease-out-expo":
        return 1.0 - 2.0 ** (-10.0 * x)
    if key == "ease-in-out-expo":
        if x < 0.5:
            return (2.0 ** (20.0 * x - 10.0)) / 2.0
        return (2.0 - 2.0 ** (-20.0 * x + 10.0)) / 2.0
    if key == "ease-in-back":
        c = 1.70158
        return (c + 1.0) * x ** 3 - c * x ** 2
    if key == "ease-out-back":
        c = 1.70158
        return 1.0 + (c + 1.0) * (x - 1.0) ** 3 + c * (x - 1.0) ** 2
    if key == "ease-in-out-back":
        c = 1.70158 * 1.525
        if x < 0.5:
            return ((2.0 * x) ** 2 * ((c + 1.0) * 2.0 * x - c)) / 2.0
        return (
            (2.0 * x - 2.0) ** 2 * ((c + 1.0) * (2.0 * x - 2.0) + c) + 2.0
        ) / 2.0
    if key == "ease-out-elastic":
        return 2.0 ** (-10.0 * x) * math.sin((10.0 * x - 0.75) * (2.0 * math.pi / 3.0)) + 1.0
    if key == "ease-out-bounce":
        if x < 0.363636:
            return 7.5625 * x * x
        if x < 0.727273:
            return 7.5625 * (x - 0.545455) ** 2 + 0.75
        if x < 0.909091:
            return 7.5625 * (x - 0.818182) ** 2 + 0.9375
        return 7.5625 * (x - 0.954545) ** 2 + 0.984375
    return x


def _framing_sample_at(kfs: list[dict[str, Any]], t: float) -> dict[str, float]:
    """按前端 interpolateFramingAt 语义在 clip-local 秒 t 求值（含 cropRect 线性插值）。"""
    if not kfs:
        return {
            "scale": 1.0, "translate_x": 0.0, "translate_y": 0.0,
            "border_radius": 0.0, "cx": 0.0, "cy": 0.0, "cw": 1.0, "ch": 1.0,
        }
    if len(kfs) == 1 or t <= float(kfs[0]["time_sec"]):
        kf = kfs[0]
        return {
            "scale": float(kf.get("scale", 1.0)),
            "translate_x": float(kf.get("translate_x", 0.0)),
            "translate_y": float(kf.get("translate_y", 0.0)),
            "border_radius": float(kf.get("border_radius", 0.0)),
            "cx": float(kf.get("cx", 0.0)) if kf.get("has_crop") else 0.0,
            "cy": float(kf.get("cy", 0.0)) if kf.get("has_crop") else 0.0,
            "cw": float(kf.get("cw", 1.0)) if kf.get("has_crop") else 1.0,
            "ch": float(kf.get("ch", 1.0)) if kf.get("has_crop") else 1.0,
        }
    if t >= float(kfs[-1]["time_sec"]):
        kf = kfs[-1]
        return {
            "scale": float(kf.get("scale", 1.0)),
            "translate_x": float(kf.get("translate_x", 0.0)),
            "translate_y": float(kf.get("translate_y", 0.0)),
            "border_radius": float(kf.get("border_radius", 0.0)),
            "cx": float(kf.get("cx", 0.0)) if kf.get("has_crop") else 0.0,
            "cy": float(kf.get("cy", 0.0)) if kf.get("has_crop") else 0.0,
            "cw": float(kf.get("cw", 1.0)) if kf.get("has_crop") else 1.0,
            "ch": float(kf.get("ch", 1.0)) if kf.get("has_crop") else 1.0,
        }
    lo, hi = 0, len(kfs) - 1
    while lo < hi - 1:
        mid = (lo + hi) >> 1
        if float(kfs[mid]["time_sec"]) <= t:
            lo = mid
        else:
            hi = mid
    prev, nxt = kfs[lo], kfs[hi]
    t0, t1 = float(prev["time_sec"]), float(nxt["time_sec"])
    span = t1 - t0
    prog = max(0.0, min(1.0, (t - t0) / span)) if span > 1e-12 else 1.0
    eased = _framing_ease_py(prev.get("easing") or nxt.get("easing") or "linear", prog)

    def _lerp(key: str, default: float) -> float:
        a = float(prev.get(key, default))
        b = float(nxt.get(key, default))
        return a + (b - a) * eased

    a_crop = (
        (float(prev.get("cx", 0.0)), float(prev.get("cy", 0.0)),
         float(prev.get("cw", 1.0)), float(prev.get("ch", 1.0)))
        if prev.get("has_crop") else (0.0, 0.0, 1.0, 1.0)
    )
    b_crop = (
        (float(nxt.get("cx", 0.0)), float(nxt.get("cy", 0.0)),
         float(nxt.get("cw", 1.0)), float(nxt.get("ch", 1.0)))
        if nxt.get("has_crop") else (0.0, 0.0, 1.0, 1.0)
    )
    return {
        "scale": max(0.01, _lerp("scale", 1.0)),
        "translate_x": _lerp("translate_x", 0.0),
        "translate_y": _lerp("translate_y", 0.0),
        "border_radius": max(0.0, _lerp("border_radius", 0.0)),
        "cx": max(0.0, min(1.0, a_crop[0] + (b_crop[0] - a_crop[0]) * eased)),
        "cy": max(0.0, min(1.0, a_crop[1] + (b_crop[1] - a_crop[1]) * eased)),
        "cw": max(0.001, min(1.0, a_crop[2] + (b_crop[2] - a_crop[2]) * eased)),
        "ch": max(0.001, min(1.0, a_crop[3] + (b_crop[3] - a_crop[3]) * eased)),
    }


def _framing_crop_geometry(
    cx: float,
    cy: float,
    cw: float,
    ch: float,
    width: float,
    height: float,
    source_width: float,
    source_height: float,
) -> tuple[float, float, float, float]:
    """按前端 drawMediaFitWithFraming(cover) 把 crop_rect 映射到 contain 底图画布上的有效框。

    返回 ``(ex, ey, ew, eh)``（底图 B 的 W×H 坐标，ew/eh == W/H）。
    """
    w = max(2.0, float(width))
    h = max(2.0, float(height))
    sw = float(source_width or w)
    sh = float(source_height or h)
    if sw <= 0.0 or sh <= 0.0:
        sw, sh = w, h
    base_scale = min(w / sw, h / sh)
    bw = sw * base_scale
    bh = sh * base_scale
    bx0 = (w - bw) / 2.0
    by0 = (h - bh) / 2.0
    # 与前端一致：subAspect > dstAspect 时按裁切高度铺满，否则按裁切宽度铺满
    if (cw * sw) / max(ch * sh, 1e-9) > w / h:
        eh = bh * ch
        ew = eh * (w / h)
        ex = bx0 + bw * cx + (bw * cw - ew) / 2.0
        ey = by0 + bh * cy
    else:
        ew = bw * cw
        eh = ew * (h / w)
        ex = bx0 + bw * cx
        ey = by0 + bh * cy + (bh * ch - eh) / 2.0
    return ex, ey, max(ew, 1e-6), max(eh, 1e-6)


def _framing_crop_geometry_exprs(
    kfs: list[dict[str, Any]],
    width: float,
    height: float,
    source_width: float,
    source_height: float,
    var: str,
) -> tuple[str, str, str, str]:
    """动态 crop_rect → 底图坐标有效框的 FFmpeg 表达式（与 _framing_crop_geometry 同式）。"""
    w = max(2.0, float(width))
    h = max(2.0, float(height))
    sw = float(source_width or w)
    sh = float(source_height or h)
    if sw <= 0.0 or sh <= 0.0:
        sw, sh = w, h
    base_scale = min(w / sw, h / sh)
    bw = sw * base_scale
    bh = sh * base_scale
    bx0 = (w - bw) / 2.0
    by0 = (h - bh) / 2.0
    cx_e = _framing_prop_expr(kfs, "cx", 0.0, var)
    cy_e = _framing_prop_expr(kfs, "cy", 0.0, var)
    cw_e = _framing_prop_expr(kfs, "cw", 1.0, var)
    ch_e = _framing_prop_expr(kfs, "ch", 1.0, var)
    cond = f"gt(({cw_e})*{_framing_num(sw * h)},({ch_e})*{_framing_num(sh * w)})"
    ew_wide = f"({_framing_num(bh * (w / h))}*({ch_e}))"
    ew_tall = f"({_framing_num(bw)}*({cw_e}))"
    ew_e = f"if({cond},{ew_wide},{ew_tall})"
    ex_wide = (
        f"({_framing_num(bx0)}+{_framing_num(bw)}*({cx_e})+"
        f"0.5*({_framing_num(bw)}*({cw_e})-({ew_e})))"
    )
    ex_tall = f"({_framing_num(bx0)}+{_framing_num(bw)}*({cx_e}))"
    ex_e = f"if({cond},{ex_wide},{ex_tall})"
    eh_wide = f"({_framing_num(bh)}*({ch_e}))"
    eh_tall = f"({_framing_num(bw * (h / w))}*({cw_e}))"
    eh_e = f"if({cond},{eh_wide},{eh_tall})"
    ey_wide = f"({_framing_num(by0)}+{_framing_num(bh)}*({cy_e}))"
    ey_tall = (
        f"({_framing_num(by0)}+{_framing_num(bh)}*({cy_e})+"
        f"0.5*({_framing_num(bh)}*({ch_e})-({eh_e})))"
    )
    ey_e = f"if({cond},{ey_wide},{ey_tall})"
    return ex_e, ey_e, ew_e, eh_e


@functools.lru_cache(maxsize=128)
def _probe_video_size_cached(src: str, mtime_ns: int, size_bytes: int) -> tuple[int, int]:
    try:
        r = subprocess.run(
            [
                "ffprobe", "-v", "error", "-select_streams", "v:0",
                "-show_entries", "stream=width,height", "-of", "json", src,
            ],
            capture_output=True, text=True, timeout=15,
        )
        if r.returncode != 0:
            return (0, 0)
        streams = (json.loads(r.stdout or "{}").get("streams") or [])
        if not streams:
            return (0, 0)
        w = int(streams[0].get("width") or 0)
        h = int(streams[0].get("height") or 0)
        return (w, h) if w > 0 and h > 0 else (0, 0)
    except Exception:  # noqa: BLE001 — 探测失败回退到画布比例假设
        return (0, 0)


def _probe_video_size(src: str) -> tuple[int, int]:
    try:
        st = Path(src).stat()
        return _probe_video_size_cached(src, int(st.st_mtime_ns), int(st.st_size))
    except OSError:
        return (0, 0)


def _framing_contain_geometry(
    cx: float,
    cy: float,
    cw: float,
    ch: float,
    width: float,
    height: float,
    source_width: float,
    source_height: float,
) -> tuple[float, float, float, float, float, float]:
    """Contain-fit a source sub-rectangle and return window geometry + dest size."""
    w = max(2.0, float(width))
    h = max(2.0, float(height))
    sw = float(source_width or w)
    sh = float(source_height or h)
    if sw <= 0.0 or sh <= 0.0:
        sw, sh = w, h
    base_scale = min(w / sw, h / sh)
    bw, bh = sw * base_scale, sh * base_scale
    bx0, by0 = (w - bw) / 2.0, (h - bh) / 2.0
    swb = max(1e-6, bw * max(0.001, min(1.0, float(cw))))
    shb = max(1e-6, bh * max(0.001, min(1.0, float(ch))))
    k = min(w / swb, h / shb)
    ew, eh = w / k, h / k
    dw, dh = swb * k, shb * k
    ex = bx0 + bw * (float(cx) + float(cw) / 2.0) - ew / 2.0
    ey = by0 + bh * (float(cy) + float(ch) / 2.0) - eh / 2.0
    return ex, ey, ew, eh, dw, dh


def _framing_contain_geometry_exprs(
    kfs: list[dict[str, Any]],
    width: float,
    height: float,
    source_width: float,
    source_height: float,
    var: str,
) -> tuple[str, str, str, str, str, str]:
    w = max(2.0, float(width))
    h = max(2.0, float(height))
    sw = float(source_width or w)
    sh = float(source_height or h)
    if sw <= 0.0 or sh <= 0.0:
        sw, sh = w, h
    base_scale = min(w / sw, h / sh)
    bw, bh = sw * base_scale, sh * base_scale
    bx0, by0 = (w - bw) / 2.0, (h - bh) / 2.0
    cx_e = _framing_prop_expr(kfs, "cx", 0.0, var)
    cy_e = _framing_prop_expr(kfs, "cy", 0.0, var)
    cw_e = _framing_prop_expr(kfs, "cw", 1.0, var)
    ch_e = _framing_prop_expr(kfs, "ch", 1.0, var)
    swb_e = f"max(0.001,{_framing_num(bw)}*({cw_e}))"
    shb_e = f"max(0.001,{_framing_num(bh)}*({ch_e}))"
    k_e = f"min({_framing_num(w)}/({swb_e}),{_framing_num(h)}/({shb_e}))"
    ew_e = f"({_framing_num(w)}/({k_e}))"
    eh_e = f"({_framing_num(h)}/({k_e}))"
    ex_e = f"({_framing_num(bx0)}+{_framing_num(bw)}*(({cx_e})+0.5*({cw_e}))-0.5*({ew_e}))"
    ey_e = f"({_framing_num(by0)}+{_framing_num(bh)}*(({cy_e})+0.5*({ch_e}))-0.5*({eh_e}))"
    dw_e = f"(({swb_e})*({k_e}))"
    dh_e = f"(({shb_e})*({k_e}))"
    return ex_e, ey_e, ew_e, eh_e, dw_e, dh_e


def _framing_crop_constant(kfs: list[dict[str, Any]]) -> tuple[float, float, float, float]:
    first = kfs[0]
    vals = (
        float(first.get("cx", 0.0)) if first.get("has_crop") else 0.0,
        float(first.get("cy", 0.0)) if first.get("has_crop") else 0.0,
        float(first.get("cw", 1.0)) if first.get("has_crop") else 1.0,
        float(first.get("ch", 1.0)) if first.get("has_crop") else 1.0,
    )
    return vals


def _framing_crop_is_constant(kfs: list[dict[str, Any]]) -> bool:
    if not kfs:
        return True
    cx0, cy0, cw0, ch0 = _framing_crop_constant(kfs)
    for kf in kfs[1:]:
        cx = float(kf.get("cx", 0.0)) if kf.get("has_crop") else 0.0
        cy = float(kf.get("cy", 0.0)) if kf.get("has_crop") else 0.0
        cw = float(kf.get("cw", 1.0)) if kf.get("has_crop") else 1.0
        ch = float(kf.get("ch", 1.0)) if kf.get("has_crop") else 1.0
        if (
            abs(cx - cx0) > 1e-7 or abs(cy - cy0) > 1e-7
            or abs(cw - cw0) > 1e-7 or abs(ch - ch0) > 1e-7
        ):
            return False
    return True


def _build_framing_pre_fit(
    kfs: list[dict[str, Any]],
    width: int,
    height: int,
    image_fit: str,
    source_width: int,
    source_height: int,
) -> tuple[str, bool]:
    """生成 framing 前的基础画布适配链；返回 ``(fit_chain, crop_baked)``。

    - cover / 默认：先 contain 适配到 W×H 保留完整源画面，再由 zoompan 公式按前端
      crop+cover 语义取有效区域，支持动态 crop_rect；
    - contain + 静态 crop_rect：先裁源再 contain 适配（crop_baked=True）；
    - contain 无裁切：直接 contain 适配（crop_baked=True）。
    """
    w = max(2, int(width) // 2 * 2)
    h = max(2, int(height) // 2 * 2)
    fit = str(image_fit or "").strip().lower()
    if fit == "contain":
        any_crop = any(bool(kf.get("has_crop")) for kf in kfs)
        if any_crop and _framing_crop_is_constant(kfs):
            cx, cy, cw, ch = _framing_crop_constant(kfs)
            return (
                f"crop=iw*{_framing_num(cw)}:ih*{_framing_num(ch)}:"
                f"iw*{_framing_num(cx)}:ih*{_framing_num(cy)},"
                f"scale={w}:{h}:force_original_aspect_ratio=decrease,"
                f"pad={w}:{h}:(ow-iw)/2:(oh-ih)/2:black,setsar=1",
                True,
            )
        return (
            f"scale={w}:{h}:force_original_aspect_ratio=decrease,"
            f"pad={w}:{h}:(ow-iw)/2:(oh-ih)/2:black,setsar=1",
            not any_crop,
        )
    # cover / free：保留完整源画面的 contain 底图，交由 zoompan 完成 crop+cover
    _ = (source_width, source_height)
    return (
        f"scale={w}:{h}:force_original_aspect_ratio=decrease,"
        f"pad={w}:{h}:(ow-iw)/2:(oh-ih)/2:black,setsar=1",
        False,
    )


def _framing_padding(
    kfs: list[dict[str, Any]],
    w: int,
    h: int,
    dur: float,
    sw: int,
    sh: int,
    crop_baked: bool,
    const_geom: tuple[float, float, float, float] | None,
    *,
    fit_mode: str = "cover",
) -> tuple[int, int, int, int, int, int]:
    """采样整个 clip 时段计算左右/上下所需黑边 padding，并取同比例 IW/IH。"""
    times: set[float] = {0.0, max(0.0, float(dur))}
    for kf in kfs:
        t = max(0.0, min(float(dur), float(kf["time_sec"])))
        times.add(t)
    marks = sorted(times)
    samples: list[float] = list(marks)
    steps = 32
    for a, b in zip(marks, marks[1:]):
        if b - a <= 1e-9:
            continue
        for j in range(1, steps):
            samples.append(a + (b - a) * j / steps)
    left_need = right_need = top_need = bottom_need = 0.0
    for t in samples:
        v = _framing_sample_at(kfs, t)
        s = max(0.01, float(v["scale"]))
        tx = float(v["translate_x"])
        ty = float(v["translate_y"])
        if crop_baked:
            ex, ey, ew, eh = 0.0, 0.0, float(w), float(h)
        elif fit_mode == "contain":
            ex, ey, ew, eh, _dw, _dh = _framing_contain_geometry(
                v["cx"], v["cy"], v["cw"], v["ch"], w, h, sw, sh
            )
        elif const_geom is not None:
            ex, ey, ew, eh = const_geom
        else:
            ex, ey, ew, eh = _framing_crop_geometry(
                v["cx"], v["cy"], v["cw"], v["ch"], w, h, sw, sh
            )
        left_need = max(left_need, -ex - ew * (0.5 - (0.5 + tx) / s))
        right_need = max(
            right_need, ex + ew * (0.5 + (0.5 - tx) / s) - float(w)
        )
        top_need = max(top_need, -ey - eh * (0.5 - (0.5 + ty) / s))
        bottom_need = max(
            bottom_need, ey + eh * (0.5 + (0.5 - ty) / s) - float(h)
        )
    margin = 4.0
    pad_x = int(math.ceil(max(0.0, left_need) + margin))
    pad_y = int(math.ceil(max(0.0, top_need) + margin))
    right_pad = int(math.ceil(max(0.0, right_need) + margin))
    bottom_pad = int(math.ceil(max(0.0, bottom_need) + margin))
    req_w = w + pad_x + right_pad
    req_h = h + pad_y + bottom_pad
    g = max(1, math.gcd(w, h))
    gw = max(1, w // g)
    gh = max(1, h // g)
    m = max(
        1,
        (req_w + gw - 1) // gw,
        (req_h + gh - 1) // gh,
    )
    while (gw * m) % 2 != 0 or (gh * m) % 2 != 0:
        m += 1
    iw = gw * m
    ih = gh * m
    # 源框本身必须落在 padded 画布内
    pad_x = min(pad_x, max(0, iw - w))
    pad_y = min(pad_y, max(0, ih - h))
    return iw, ih, pad_x, pad_y, right_pad, bottom_pad


def _build_framing_filter_chains(
    kfs: list[dict[str, Any]],
    width: int,
    height: int,
    fps: float,
    dur: float,
    *,
    source_width: int = 0,
    source_height: int = 0,
    crop_baked: bool = False,
    fit_mode: str = "cover",
    input_label: str = "segv",
    tag: str = "frm",
) -> tuple[list[str], str]:
    """生成 framing 的 filter_complex 链（fps 归一化 + 任意 scale/translate 的 zoompan + 圆角）。

    与前端的对应关系（drawMediaFitWithFraming）：
    - 输入为底图 B (W×H，contain 适配保留完整源画面或已 baked 的 contain 裁切)；
    - 先 ``fps=<目标帧率>`` 重采样，修正源 fps 与时间线 fps 不一致时的慢放/快进与 A/V 失步；
    - 以按整个 clip 关键帧极值计算的黑边 padding 与 ``zoompan`` 均匀缩放/平移实现任意
      scale>0 / translate 不截断（scale=1 纯平移也成立）；
    - crop_rect 按前端 cover 语义（不是单轴 min 均匀缩放）得到底图有效框 ex/ey/ew/eh；
    - 圆角用 ``geq`` 在输出画布坐标做圆角矩形 alpha，再 overlay 到黑底。
    """
    w = max(2, int(width) // 2 * 2)
    h = max(2, int(height) // 2 * 2)
    fps_val = max(1.0, float(fps or 30.0))
    fps_lit = _framing_num(fps_val)
    fps_arg = _ffmpeg_fps(fps_val)
    sw = int(source_width or w)
    sh = int(source_height or h)
    t_var = f"(on/{fps_lit})"
    s_expr = _framing_prop_expr(kfs, "scale", 1.0, t_var)
    tx_expr = _framing_prop_expr(kfs, "translate_x", 0.0, t_var)
    ty_expr = _framing_prop_expr(kfs, "translate_y", 0.0, t_var)
    fit = str(fit_mode or "cover").strip().lower()
    crop_const = _framing_crop_is_constant(kfs)
    const_geom: tuple[float, float, float, float] | None = None
    const_contain_dims: tuple[float, float] | None = None
    dynamic_geom_exprs: tuple[str, str, str, str] | None = None
    dynamic_contain_dims: tuple[str, str] | None = None
    contain_unbaked = fit == "contain" and not crop_baked
    if crop_baked:
        const_geom = (0.0, 0.0, float(w), float(h))
    elif fit == "contain" and crop_const:
        cx0, cy0, cw0, ch0 = _framing_crop_constant(kfs)
        ex0, ey0, ew0, eh0, dw0, dh0 = _framing_contain_geometry(
            cx0, cy0, cw0, ch0, float(w), float(h), float(sw), float(sh)
        )
        const_geom = (ex0, ey0, ew0, eh0)
        const_contain_dims = (dw0, dh0)
    elif fit == "contain":
        contain_exprs = _framing_contain_geometry_exprs(
            kfs, float(w), float(h), float(sw), float(sh), t_var
        )
        dynamic_geom_exprs = contain_exprs[:4]
        dynamic_contain_dims = (contain_exprs[4], contain_exprs[5])
    elif crop_const:
        cx0, cy0, cw0, ch0 = _framing_crop_constant(kfs)
        const_geom = _framing_crop_geometry(
            cx0, cy0, cw0, ch0, float(w), float(h), float(sw), float(sh)
        )
    else:
        dynamic_geom_exprs = _framing_crop_geometry_exprs(
            kfs, float(w), float(h), float(sw), float(sh), t_var
        )

    iw, ih, pad_x, pad_y, _right_pad, _bottom_pad = _framing_padding(
        kfs, w, h, dur, sw, sh, crop_baked, const_geom, fit_mode=fit
    )
    if const_geom is not None:
        ex0, ey0, ew0, eh0 = const_geom
        ew0 = max(ew0, 1e-3)
        eh0 = max(eh0, 1e-3)
        x_raw = (
            f"{_framing_num(pad_x + ex0 + ew0 / 2.0)}-"
            f"{_framing_num(ew0)}*(0.5+({tx_expr}))/({s_expr})"
        )
        y_raw = (
            f"{_framing_num(pad_y + ey0 + eh0 / 2.0)}-"
            f"{_framing_num(eh0)}*(0.5+({ty_expr}))/({s_expr})"
        )
        z_raw = f"{_framing_num(iw / ew0)}*({s_expr})"
    else:
        assert dynamic_geom_exprs is not None
        ex_e, ey_e, ew_e, eh_e = dynamic_geom_exprs
        x_raw = (
            f"{_framing_num(pad_x)}+({ex_e})+0.5*({ew_e})-"
            f"({ew_e})*(0.5+({tx_expr}))/({s_expr})"
        )
        y_raw = (
            f"{_framing_num(pad_y)}+({ey_e})+0.5*({eh_e})-"
            f"({eh_e})*(0.5+({ty_expr}))/({s_expr})"
        )
        z_raw = f"{_framing_num(iw)}*({s_expr})/({ew_e})"
    z_expr = f"max(1,{z_raw})"
    x_expr = f"max(0,min(iw-iw/zoom,({x_raw})))"
    y_expr = f"max(0,min(ih-ih/zoom,({y_raw})))"

    chains: list[str] = []
    pre = (
        f"fps={fps_arg},setsar=1,"
        f"pad={iw}:{ih}:{pad_x}:{pad_y}:black,"
        f"zoompan=z='{z_expr}':x='{x_expr}':y='{y_expr}':d=1:fps={fps_arg}:s={w}x{h}"
    )
    max_br = max((float(kf["border_radius"]) for kf in kfs), default=0.0)
    final_label = f"{tag}_out"
    need_mask = max_br > 0.01 or contain_unbaked
    if need_mask:
        zp_label = f"{tag}_zp"
        chains.append(f"[{input_label}]{pre}[{zp_label}]")
        s_t = _framing_prop_expr(kfs, "scale", 1.0, "T")
        tx_t = _framing_prop_expr(kfs, "translate_x", 0.0, "T")
        ty_t = _framing_prop_expr(kfs, "translate_y", 0.0, "T")
        br_t = _framing_prop_expr(kfs, "border_radius", 0.0, "T")
        cx_c = f"({_framing_num(w / 2.0)}+({tx_t})*{_framing_num(w)})"
        cy_c = f"({_framing_num(h / 2.0)}+({ty_t})*{_framing_num(h)})"
        if contain_unbaked:
            if dynamic_contain_dims is not None:
                container_t = _framing_contain_geometry_exprs(
                    kfs, float(w), float(h), float(sw), float(sh), "T"
                )
                rect_w = container_t[4]
                rect_h = container_t[5]
            else:
                assert const_contain_dims is not None
                rect_w = _framing_num(const_contain_dims[0])
                rect_h = _framing_num(const_contain_dims[1])
            hx = f"(0.5*({rect_w})*({s_t}))"
            hy = f"(0.5*({rect_h})*({s_t}))"
        else:
            hx = f"({_framing_num(w / 2.0)}*({s_t}))"
            hy = f"({_framing_num(h / 2.0)}*({s_t}))"
        radius = f"min({br_t},min({hx},{hy}))"
        qx = (
            f"max(({cx_c})-({hx})+({radius}),"
            f"min(({cx_c})+({hx})-({radius}),X))"
        )
        qy = (
            f"max(({cy_c})-({hy})+({radius}),"
            f"min(({cy_c})+({hy})-({radius}),Y))"
        )
        cond = f"lte(hypot(X-({qx}),Y-({qy})),({radius})+0.5)"
        mid_label = f"{tag}_mask"
        chains.append(
            f"[{zp_label}]format=rgba,"
            f"geq=r='r(X,Y)':g='g(X,Y)':b='b(X,Y)':a='255*if({cond},1,0)'"
            f"[{mid_label}]"
        )
        chains.append(
            f"color=c=black:size={w}x{h}:r={fps_arg}:"
            f"d={max(0.1, float(dur) + 1.0):.4f}[{tag}_bg]"
        )
        chains.append(
            f"[{tag}_bg][{mid_label}]overlay=0:0:shortest=1[{final_label}]"
        )
    else:
        chains.append(f"[{input_label}]{pre}[{final_label}]")
    return chains, final_label


class RenderResult:
    def __init__(self, success: bool, output_path: str = "", error: str = "",
                 duration_sec: float = 0, ffmpeg_log: str = "", warnings: list[str] | None = None,
                 review_findings: list[dict] | None = None, visual_score: float | None = None,
                 review_failed: bool = False):
        self.success = success
        self.output_path = output_path
        self.error = error
        self.duration_sec = duration_sec
        self.ffmpeg_log = ffmpeg_log
        self.warnings = warnings or []
        # V4 残余：渲染后复核的派工结论（每条带 redo_agent）；默认复核关闭时为空
        self.review_findings = review_findings or []
        self.visual_score = visual_score
        self.review_failed = review_failed

    def to_dict(self) -> dict[str, Any]:
        return {"success": self.success, "output_path": self.output_path,
                "error": self.error, "duration_sec": self.duration_sec,
                "ffmpeg_log": self.ffmpeg_log, "warnings": self.warnings,
                "review_findings": self.review_findings,
                "visual_score": self.visual_score,
                "review_failed": self.review_failed}


def _split_overlay_clusters(
    overlays: list[dict], *, gap_sec: float = 1.0,
) -> list[tuple[float, float, list[dict]]]:
    """把动画 overlay 按时间聚成簇：`[(簇起点, 簇跨度, 成员)]`。

    为什么需要：整片级的透明 MOV（702s）在 hyperframes 走磁盘抓帧，
    702×30 帧 PNG 需要上百 GB 临时空间，直接拒渲。按簇渲染后每个 MOV
    只有几秒，帧数降到几十~几百。
    """
    items = sorted(
        [o for o in overlays if float(o.get("duration_sec", 0) or 0) > 0],
        key=lambda o: float(o.get("start_sec", 0) or 0),
    )
    clusters: list[tuple[float, float, list[dict]]] = []
    cur: list[dict] = []
    cur_start = 0.0
    cur_end = 0.0
    for ov in items:
        start = float(ov.get("start_sec", 0) or 0)
        end = start + float(ov.get("duration_sec", 0) or 0)
        if cur and start <= cur_end + gap_sec:
            cur.append(ov)
            cur_end = max(cur_end, end)
            continue
        if cur:
            clusters.append((cur_start, max(cur_end - cur_start, 0.1), cur))
        cur = [ov]
        cur_start = start
        cur_end = end
    if cur:
        clusters.append((cur_start, max(cur_end - cur_start, 0.1), cur))
    return clusters


def _batch_overlays(
    overlays: list[dict], *, max_items: int = 8, max_span: float = 45.0,
) -> list[tuple[float, float, list[dict]]]:
    """把动画 overlay 打包成渲染批次：`[(批起点, 批跨度, 成员)]`。

    为什么要批：每次 `hyperframes render` 都要拉起一个浏览器实例（还有 GPU 探针），
    逐个渲染 45 个动画 = 45 次窗口弹出 + 45 次冷启动。
    约束：单批 ≤ max_items 个、跨度 ≤ max_span 秒（控制磁盘抓帧与渲染时长）。
    """
    items = sorted(
        [o for o in overlays if float(o.get("duration_sec", 0) or 0) > 0],
        key=lambda o: float(o.get("start_sec", 0) or 0),
    )
    out: list[tuple[float, float, list[dict]]] = []
    cur: list[dict] = []
    cur_start = 0.0
    cur_end = 0.0
    for ov in items:
        start = float(ov.get("start_sec", 0) or 0)
        end = start + float(ov.get("duration_sec", 0) or 0)
        too_many = len(cur) >= max_items
        too_wide = cur and (max(cur_end, end) - cur_start) > max_span
        if cur and not too_many and not too_wide:
            cur.append(ov)
            cur_end = max(cur_end, end)
            continue
        if cur:
            out.append((cur_start, max(cur_end - cur_start, 0.1), cur))
        cur = [ov]
        cur_start = start
        cur_end = end
    if cur:
        out.append((cur_start, max(cur_end - cur_start, 0.1), cur))
    return out


class RenderService:
    """将 Timeline 渲染为 MP4 视频。"""

    def __init__(self, work_dir: Optional[str | Path] = None) -> None:
        from clipwright.tool.video import _CLIPWRIGHT_TEMP
        self._work_dir = Path(work_dir or _CLIPWRIGHT_TEMP / f"render_{uuid.uuid4().hex[:8]}")
        self._work_dir.mkdir(parents=True, exist_ok=True)
        self._final_ffmpeg_log: list[str] = []
        self._fallback_count = 0  # D6: trim 失败降级纯色段的计数（原静默仅 log）
        # V4 残余：渲染后复核结论（派工列表 / 视觉评分 / 是否未过门槛）
        self._review_findings: list[dict] = []
        self._review_visual_score: float | None = None
        self._review_failed = False
        # 蒙版相关警告（star/heart 后端不支持等），渲染结束时并入 warnings
        self._mask_warnings: list[str] = []
        # 渲染后自检（动画动效多样性等）产生的警告，结束时并入 RenderResult.warnings
        self.warnings: list[str] = []
        self._motion_check: dict | None = None
        self._overlay_errors: list[str] = []

    def _run_ff(self, cmd, **kw) -> subprocess.CompletedProcess:
        """同步执行 ffmpeg/外部命令（供已在线程池里的 sync 代码直接调用）。"""
        # A large filter graph can exceed Windows' process command-line limit
        # even with only one media input. FFmpeg can load the same graph from disk.
        # FFmpeg 7+ uses `-/<option> <file>`; older builds used
        # `-filter_complex_script` / `-filter_script:v`, so try modern first and
        # retry legacy only when the binary reports it does not know the option.
        for option, modern_option, legacy_option in (
            ("-filter_complex", "-/filter_complex", "-filter_complex_script"),
            ("-vf", "-/vf", "-filter_script:v"),
        ):
            if option not in cmd:
                continue
            index = cmd.index(option)
            graph = cmd[index + 1]
            if len(graph) < 8000:
                continue
            script = self._work_dir / f"graph_{uuid.uuid4().hex}.txt"
            script.write_text(graph, encoding="utf-8")
            try:
                args = [*cmd[:index], modern_option, str(script), *cmd[index + 2:]]
                result = run_tracked_ff(args, **kw)
                stderr = getattr(result, "stderr", b"")
                stderr_text = (
                    stderr.decode("utf-8", errors="replace")
                    if isinstance(stderr, (bytes, bytearray)) else str(stderr or "")
                )
                if result.returncode != 0 and (
                    "unrecognized option" in stderr_text.lower()
                    or "option not found" in stderr_text.lower()
                ):
                    legacy_args = [*cmd[:index], legacy_option, str(script), *cmd[index + 2:]]
                    return run_tracked_ff(legacy_args, **kw)
                return result
            finally:
                script.unlink(missing_ok=True)
        return run_tracked_ff(cmd, **kw)

    def _record_overlay_error(self, message: str) -> None:
        self._overlay_errors.append(message)
        self._final_ffmpeg_log.append(message)
        logger.error("%s", message)

    async def _ff(self, cmd, **kw) -> subprocess.CompletedProcess:
        """在 async 上下文把同步 ffmpeg/外部命令 offload 到 _ffmpeg_pool，避免冻住事件循环。

        若当前没有运行中的事件循环（即被 worker 线程调用），则退化为同步执行。
        """
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return self._run_ff(cmd, **kw)
        from functools import partial
        # 复制当前 context（含 cancel_id），保证线程池内可感知取消
        ctx = contextvars.copy_context()
        return await loop.run_in_executor(
            _ffmpeg_pool, ctx.run, partial(self._run_ff, cmd, **kw)
        )

    async def _ff_concat(self, sync_fn, *args):
        """把同步拼接函数（内含阻塞 subprocess）offload 到 _ffmpeg_pool。"""
        loop = asyncio.get_running_loop()
        ctx = contextvars.copy_context()
        from functools import partial
        return await loop.run_in_executor(_ffmpeg_pool, ctx.run, partial(sync_fn, *args))

    async def render(self, timeline: Timeline, output_path: str | Path = "out.mp4",
                     *, width: int | None = None, height: int | None = None,
                     fps: float | None = None, bitrate="5M",
                     audio_bitrate="192k", audio_file_path="", bgm_file_path="",
                     progress_callback=None, enable_progress=True,
                     cancel_id: str | None = None,
                     encoder_override: str = "", preset_override: str = "",
                     pix_fmt_override: str = "", force_render: bool = False,
                     soft_subtitle_srt: str = "",
                     loudnorm_enabled: bool = True,
                     plugin_host: Any = None,
                     plugin_scope: dict[str, Any] | None = None) -> RenderResult:
        # 缺省宽高/帧率跟随 timeline 自身画布（支持 9:16 竖屏 1080x1920 / 720p 等），
        # 显式传入 width/height/fps 时仍以调用方参数为准。
        width = int(width) if width is not None else int(getattr(timeline, "width", 0) or 1920)
        height = int(height) if height is not None else int(getattr(timeline, "height", 0) or 1080)
        fps = float(fps) if fps is not None else float(getattr(timeline, "fps", 0) or 30.0)
        # 审计 P0 修复：取消标识注入 context，线程池内 ffmpeg 调用可感知并 terminate
        _CURRENT_CANCEL_ID.set(cancel_id)
        # Phase 3.3: 单次渲染编码器/像素格式覆盖注入 context（随 ctx.run 传播）
        _ENC_OVERRIDE.set(encoder_override)
        _PRESET_OVERRIDE.set(preset_override)
        _PFMT_OVERRIDE.set(pix_fmt_override)
        _EXT_OVERRIDE.set(str(output_path).rsplit(".", 1)[-1].lower() or "mp4")
        _BITRATE_OVERRIDE.set(bitrate or DEFAULT_QUALITY)
        # 生产加固 1.7 + Phase 3.1: 每次渲染前清理超额缓存（一次 scandir，成本可忽略）
        _prune_trim_cache_dir()
        _prune_video_cache_dir()
        output = Path(output_path)
        output.parent.mkdir(parents=True, exist_ok=True)
        self._final_ffmpeg_log = []
        self._fallback_count = 0
        self._overlay_errors.clear()

        ok, info = await asyncio.to_thread(ffmpeg_available)
        if not ok:
            return RenderResult(False, error=f"FFmpeg 未就绪: {info}")

        # M5：插件 ClipKind 先由插件回调产出媒体，再按普通视频 overlay 合成。
        if _timeline_has_plugin_clips(timeline):
            if plugin_host is None or not plugin_scope:
                return RenderResult(
                    False,
                    error="时间线包含插件片段，渲染需要 plugin_host 与 plugin_scope",
                )
            try:
                from clipwright.services.plugin_render import (
                    PluginRenderError,
                    RenderScope,
                    materialize_plugin_clips,
                )

                scope = RenderScope(
                    plugin_id=str(plugin_scope.get("plugin_id") or ""),
                    project_id=str(plugin_scope.get("project_id") or ""),
                    task_id=str(plugin_scope.get("task_id") or ""),
                )
                timeline = await materialize_plugin_clips(
                    timeline, host=plugin_host, scope=scope,
                    width=width, height=height, fps=fps,
                )
            except PluginRenderError as e:
                return RenderResult(False, error=f"{e.code}: {e.message}")

        # Phase 3.1: 未变更无操作快速返回（指纹 sidecar 比对）
        self._render_fp = _timeline_render_fingerprint(
            timeline, output, width, height, fps, bitrate, audio_bitrate,
            audio_file_path, bgm_file_path, _current_encoder(), _current_preset(), _current_pix_fmt(),
        )
        if not force_render:
            sidecar = Path(str(output) + ".fp")
            if output.exists() and sidecar.exists():
                try:
                    if sidecar.read_text(encoding="utf-8").strip() == self._render_fp:
                        dur = await asyncio.to_thread(_get_actual_duration, str(output))
                        logger.info("渲染跳过（时间线未变更）: %s", output)
                        return RenderResult(True, output_path=str(output.resolve()), duration_sec=dur)
                except Exception:
                    pass

        try:
            async with _get_render_semaphore():
                try:
                    result = await self._render_inner(
                        timeline, output, width, height, fps, bitrate,
                        audio_bitrate, audio_file_path, bgm_file_path, progress_callback,
                        soft_subtitle_srt=soft_subtitle_srt,
                        loudnorm_enabled=loudnorm_enabled)
                    if result.success:
                        try:
                            Path(str(output) + ".fp").write_text(self._render_fp, encoding="utf-8")
                        except Exception:
                            pass
                    return result
                finally:
                    self._cleanup()
        finally:
            if cancel_id:
                clear_cancel_state(cancel_id)

    async def _render_inner(self, timeline, output, width, height, fps, bitrate,
                            audio_bitrate, audio_file_path, bgm_file_path, progress_callback,
                            soft_subtitle_srt: str = "", loudnorm_enabled: bool = True):
        video_segments, overlay_segments, text_overlays, audio_segments, hf_ov_local = \
            self._extract_segments(timeline)

        # Silent video files cannot be used as inputs to the audio filter graph.
        embedded = {s["source_path"] for s in audio_segments if s.get("embedded")}
        audible = await asyncio.to_thread(
            lambda: {src for src in embedded if _has_embedded_sound(src)}
        )
        audio_segments = [s for s in audio_segments
                          if not s.get("embedded") or s["source_path"] in audible]

        # 软字幕模式——caption 类烧入滤镜剔除（字幕走 mov_text 轨封装），
        # TEXT/动画类覆盖物仍烧入
        _soft_sub_active = bool(soft_subtitle_srt and Path(soft_subtitle_srt).exists())
        has_soft_caption = _soft_sub_active and any(t.get("category") == "caption" for t in text_overlays)
        if _soft_sub_active:
            text_overlays = [t for t in text_overlays if t.get("category") != "caption"]

        # 全链路字幕与章节生产烧录（PRD §4.1）：
        # - 读取 timeline.subtitle_config 与 timeline.chapter_config；
        # - enabled=False 时跳过全部字幕烧录（绝不删轨道数据）；
        # - 开启字幕或章节标签/章节卡时，由 resolve_subtitle_burn_style + 章节卡统一烧录，
        #   并从旧 text_overlays 剔除 caption 防止双烧。
        _raw_sub_cfg = getattr(timeline, "subtitle_config", None)
        _raw_chap_cfg = getattr(timeline, "chapter_config", None)
        _sub_cfg_dict = (
            _raw_sub_cfg.model_dump(mode="json")
            if hasattr(_raw_sub_cfg, "model_dump")
            else (dict(_raw_sub_cfg) if isinstance(_raw_sub_cfg, dict) else {})
        )
        _chap_cfg_dict = (
            _raw_chap_cfg.model_dump(mode="json")
            if hasattr(_raw_chap_cfg, "model_dump")
            else (dict(_raw_chap_cfg) if isinstance(_raw_chap_cfg, dict) else {})
        )
        _sub_enabled = _sub_cfg_dict.get("enabled", True) is not False
        if not _sub_enabled:
            text_overlays = [t for t in text_overlays if t.get("category") != "caption"]

        _prod_caption_segments: list[dict[str, Any]] = []
        if _sub_enabled and not _soft_sub_active:
            for _tr in getattr(timeline, "tracks", []) or []:
                for _cl in getattr(_tr, "clips", []) or []:
                    _k = str(getattr(_cl, "kind", ""))
                    _cm = dict(getattr(_cl, "metadata", {}) or {})
                    if _k == "caption" or _cm.get("category") == "caption":
                        if getattr(_cl, "enabled", True) is False:
                            continue
                        _txt = str(getattr(_cl, "text", "") or "").strip()
                        if not _txt:
                            continue
                        _s = float(getattr(_cl, "start_sec", 0.0) or 0.0)
                        _d = float(getattr(_cl, "duration_sec", 0.0) or 0.0)
                        if _d <= 0:
                            continue
                        _prod_caption_segments.append({
                            "clip_id": str(getattr(_cl, "id", "")),
                            "start_sec": _s,
                            "end_sec": _s + _d,
                            "text": _txt,
                            "metadata": _cm,
                            "bilingual": _cm.get("bilingual"),
                            "keywords": _cm.get("keywords"),
                            "words": _cm.get("words"),
                        })
            _prod_caption_segments.sort(key=lambda item: float(item.get("start_sec", 0.0)))

        _has_chapter_overlay = bool(
            (_chap_cfg_dict.get("chapter_tag_enabled") or _chap_cfg_dict.get("chapter_card_enabled"))
            and _chap_cfg_dict.get("chapters")
        )
        _subtitle_burn_spec: Optional[dict[str, Any]] = None
        _subtitle_cap_ready = False
        if (_prod_caption_segments and _sub_cfg_dict and _caption_renderer() != "drawtext"):
            try:
                from clipwright.tool import capabilities as _caps
                _subtitle_cap_ready = _caps.resolve("subtitle_style") is not None
            except Exception:
                _subtitle_cap_ready = False
        if (_prod_caption_segments and _sub_cfg_dict and _subtitle_cap_ready) or _has_chapter_overlay:
            if _subtitle_cap_ready and _prod_caption_segments:
                text_overlays = [t for t in text_overlays if t.get("category") != "caption"]
            _subtitle_burn_spec = {
                "segments": _prod_caption_segments if _subtitle_cap_ready else [],
                "subtitle_config": _sub_cfg_dict,
                "chapter_config": _chap_cfg_dict,
            }

        if progress_callback:
            # Bug4：prepare 从 0 起步，保证全阶段进度单调不减（trim 阶段从 0→50）。
            await progress_callback("prepare", 0, "解析时间线")

        # 空视觉时间线快速失败：无任何视频/图片/动画/文字/字幕可渲染时不再白跑
        # trim/concat/ffmpeg；直接返回带清晰 error 的 RenderResult（F24_T2_01）。
        _has_visual_content = bool(
            video_segments
            or overlay_segments
            or text_overlays
            or hf_ov_local
            or _subtitle_burn_spec
            or has_soft_caption
        )
        if not _has_visual_content:
            return RenderResult(
                False,
                error="时间线没有可渲染的视觉内容（缺少视频/图片/动画/文字/字幕轨）",
            )

        # 并行裁剪
        encoder = _current_encoder()
        preset = _current_preset()
        trimmed = await self._trim_segments_parallel(video_segments, width, height, fps, bitrate,
                                                     encoder, preset, progress_callback)

        # 纯动画时间线（无实拍视频片段）：用 FFmpeg lavfi color 生成底层画布流，
        # 使 MG 多图层动画 / 文本字幕 / 音频仍可按原合成链路正常出片。
        if not video_segments:
            _canvas_dur = self._resolve_pure_animation_duration(timeline)
            if _canvas_dur > 0:
                _bg_color = self._resolve_pure_animation_bg_color(timeline, hf_ov_local)
                _canvas = self._generate_fallback(
                    _canvas_dur, width, height, fps, "canvas", color=_bg_color,
                )
                if _canvas and _is_valid_video(_canvas):
                    trimmed = [_canvas]
                    video_segments = [{
                        "asset_id": "",
                        "source_path": "",
                        "start_sec": 0.0,
                        "duration_sec": _canvas_dur,
                        "source_offset": 0.0,
                        "speed": 1.0,
                        "volume": 0.0,
                        "metadata": {},
                        "keyframes": [],
                    }]
                    self._final_ffmpeg_log.append(
                        f"pure_animation: 无实拍视频，生成 {_canvas_dur:.2f}s 纯色画布 ({_bg_color})"
                    )

        if self._fallback_count and self._fallback_count >= len(video_segments):
            raise ValueError("所有视频素材均无法渲染，请检查源文件和解码日志")

        # Phase 3.1: 视频合成阶段缓存（pre-audio）— 命中时跳过 concat/text/MG/PIP 全量重编
        stage_fp = _video_stage_fingerprint(
            trimmed, text_overlays, overlay_segments, hf_ov_local,
            width, height, fps, bitrate, encoder, preset, _current_pix_fmt(),
            subtitle_burn_spec=_subtitle_burn_spec,
            transitions=[(seg.get("transition_in"), seg.get("transition_duration_sec"))
                         for seg in video_segments],
        )
        cached_stage = _VIDEO_CACHE_DIR / f"stage_{stage_fp}.{_current_ext()}"
        video_from_cache = False

        # 转场时间漂移校正——xfade 每处转场使成片缩短 td，下游字幕/音频/
        # MG/PIP 若仍按原始 start_sec 放置，将随转场逐段累积偏移。
        # 各片段累计漂移在此一次算出；文本烧写在 else 分支内应用，音频/MG/PIP
        # 在 else 之后统一应用（缓存命中路径同样需要）。
        #
        # O1 时间基座：累计漂移与校正后的起点都在**整数 tick** 上算，再回写秒。
        # 理由：浮点累加同一时间点经两条路径会不等（30000/1001 下约 20%，
        # 见 utils/timebase.py），而校正后的起点是要跟音频/字幕逐段比较的值。
        _effective_segments = [s for _, s in _plan_gap_filled_segments(video_segments)]
        _r1_seg_shifts: list[float] = []
        _r1_seg_shifts_ticks: list[int] = []
        if len(trimmed) >= 2 and _has_active_xfade(_effective_segments) and await asyncio.to_thread(_ffmpeg_supports_xfade):
            _r1_seg_shifts_ticks = transition_shift_ticks(_effective_segments)
            _r1_seg_shifts = [ticks_to_seconds(t) for t in _r1_seg_shifts_ticks]

        def _r1_correct(start: Any, *, align: bool = True) -> float | None:
            """按累计漂移前移（tick 精确；视觉 overlay 吸附帧边界，音频不吸附）。"""
            return corrected_start_sec(
                start, _effective_segments, _r1_seg_shifts_ticks, fps, align=align
            )

        if cached_stage.exists() and _is_valid_video(cached_stage):
            final_video = str(cached_stage)
            video_from_cache = True
            if progress_callback:
                await progress_callback("video", 60, "视频阶段命中缓存（音频可快路径混入）")
        else:
            # 拼接
            token = _LOSSLESS_COMPOSITION.set(True)
            try:
                final_video = await self._concat_segments(
                    trimmed, video_segments, fps, bitrate, encoder, preset, progress_callback,
                    width=width, height=height,
                )
            finally:
                _LOSSLESS_COMPOSITION.reset(token)

            # 漂移校正（R1）：文本/MG/PIP/生产字幕 的 start_sec 都要按 xfade 累计漂移前移，
            # 且必须在本轮合成之前完成。音频段的漂移在下面单独处理（缓存命中同样需要）。
            if _r1_seg_shifts:
                for _group in (text_overlays, overlay_segments, hf_ov_local):
                    for _item in _group or []:
                        _fixed = _r1_correct(_item.get("start_sec", 0))
                        if _fixed is not None:
                            _item["start_sec"] = _fixed
                if _subtitle_burn_spec:
                    for _seg in _subtitle_burn_spec.get("segments") or []:
                        _s_orig = float(_seg.get("start_sec", 0.0) or 0.0)
                        _dur = max(0.05, float(_seg.get("end_sec", _s_orig) or _s_orig) - _s_orig)
                        _fixed = _r1_correct(_s_orig)
                        if _fixed is not None:
                            _seg["start_sec"] = _fixed
                            _seg["end_sec"] = round(_fixed + _dur, 3)

            # 合成顺序（video-use 硬规则 1：字幕/文字必须在所有 overlay 之后）：
            # 图解 + MG 动画 → 画中画 → 文本/字幕。旧的顺序把文字烧在中途，
            # MG/图解 overlay 随后覆盖上来 → 动画挡住字幕。
            token = _LOSSLESS_COMPOSITION.set(True)
            try:
                final_video = await self._compose_video_stages(
                    final_video, text_overlays, hf_ov_local, overlay_segments,
                    encoder, preset, width, height, fps, progress_callback,
                    subtitle_burn_spec=_subtitle_burn_spec,
                )
            finally:
                _LOSSLESS_COMPOSITION.reset(token)
            if self._overlay_errors:
                return RenderResult(False, error="；".join(self._overlay_errors),
                                    ffmpeg_log=chr(10).join(self._final_ffmpeg_log[-50:]))
            if final_video and Path(final_video).suffix == ".nut":
                final_video = await self._encode_composition(final_video, encoder, preset, bitrate)

        # 音频段漂移校正（缓存命中路径同样需要：音频在视频阶段之后混入）
        if _r1_seg_shifts:
            for _seg in audio_segments:
                _fixed = _r1_correct(_seg.get("start_sec", 0), align=False)
                if _fixed is not None:
                    _seg["start_sec"] = _fixed

        # 缓存 pre-audio 视频（供「仅音频变更」快路径复用）
        if final_video and _is_valid_video(final_video):
            try:
                shutil.copy2(final_video, cached_stage)
            except Exception as e:
                logger.warning("视频阶段缓存写入失败: %s", e)

        # 音频（C12：混合失败必须标记到结果，而非静默静音成片）
        audio_warnings: list[str] = []
        # Persona 目标响度（时间线元数据）→ loudnorm I 值（缺省 -16）
        loudness_target = None
        try:
            loudness_target = float(
                (getattr(timeline, "metadata", {}) or {}).get("target_loudness_lufs"))
        except (TypeError, ValueError):
            loudness_target = None
        # 轮 95：响度归一开关——timeline.metadata.loudnorm=false 可覆盖关闭
        #（请求级参数优先，时间线元数据兜底细粒度控制）
        if loudnorm_enabled:
            loudnorm_enabled = bool(
                (getattr(timeline, "metadata", {}) or {}).get("loudnorm", True))
        if final_video:
            if progress_callback:
                await progress_callback("audio", 98, "混流音频")
            final_video, mix_marker = await self._mix_audio_safe(
                final_video, audio_segments, audio_file_path, bitrate, audio_bitrate, bgm_file_path,
                video_cached=video_from_cache, loudness_target=loudness_target,
                loudnorm_enabled=loudnorm_enabled)
            if mix_marker:
                audio_warnings.append(mix_marker)
                logger.error("C12 音频混合失败已标记: %s (render=%s)", mix_marker, output)

        # 输出
        if final_video and _is_valid_video(final_video):
            if progress_callback:
                await progress_callback("done", 99, "输出成片")
            # 软字幕封装——SRT 以 mov_text 轨挂入（失败回退硬拷贝无字幕轨）
            _srt_ok = False
            if soft_subtitle_srt and Path(soft_subtitle_srt).exists():
                try:
                    await self._ff(
                        ["ffmpeg", "-y", "-loglevel", "error", "-i", final_video,
                         "-i", soft_subtitle_srt,
                         "-map", "0:v:0", "-map", "0:a?", "-map", "1:0",
                         "-c:v", "copy", "-c:a", "copy", "-c:s", "mov_text",
                         "-movflags", "+faststart", str(output)],
                        capture_output=True, text=False, timeout=3600)
                    _srt_ok = _is_valid_video(output, require_streams=True)
                except Exception as e:
                    logger.warning("D4 软字幕封装失败，回退无字幕轨: %s", e)
            if _soft_sub_active and not _srt_ok:
                return RenderResult(False, error="软字幕封装失败",
                                    ffmpeg_log=chr(10).join(self._final_ffmpeg_log[-50:]))
            if not _srt_ok:
                shutil.copy2(final_video, str(output))
            if not _is_valid_video(output):
                logger.error("渲染输出为空文件: %s（源 %s）", output, final_video)
                return RenderResult(False, error=f"渲染输出为空文件 (final={final_video})",
                                ffmpeg_log=chr(10).join(self._final_ffmpeg_log[-50:]))
            dur = await asyncio.to_thread(_get_actual_duration, str(output))
            if progress_callback:
                await progress_callback("done", 100, "渲染完成")
            logger.info("渲染完成: %s (%.1fs)", output, dur)
            # /D7 + V1 规则 5：成片时长校验——与"时间线时长 − 转场累计侵蚀"比对
            # （video-use 的 self-eval 会用 ffprobe 校验输出时长 == EDL 预期；
            #   早期实现拿原始 duration_sec 比对，转场侵蚀被误报为偏差）
            warnings = list(audio_warnings)
            if self._fallback_count:
                warnings.append(f"{self._fallback_count} 个片段源不可用，已降级纯色段")
            # O-遮罩升级：star/heart 等后端不支持的蒙版在这里显式告知（不静默丢）
            for _mw in self._mask_warnings:
                if _mw not in warnings:
                    warnings.append(_mw)
            # 渲染后自检（动画动效多样性）产生的警告
            for _sw in self.warnings:
                if _sw not in warnings:
                    warnings.append(_sw)
            # V4/V7：渲染后切点复核 + 全片总览（默认关闭，best-effort）；
            # 返回派工列表（每条带 redo_agent），随结果一起交给上层
            await self._post_render_review(str(output), video_segments, warnings, fps=fps,
                                           timeline_duration=float(getattr(timeline, "duration_sec", 0) or 0))
            try:
                tl_dur = float(getattr(timeline, "duration_sec", 0) or 0)
            except (TypeError, ValueError):
                tl_dur = 0.0
            expected_dur = self.expected_output_duration(
                tl_dur, _effective_segments, transitions_applied=bool(_r1_seg_shifts))
            dev = self.duration_deviation(dur, expected_dur)
            if dev is not None:
                warnings.append(
                    f"成片实际时长 {dur:.2f}s 与预期 {expected_dur:.2f}s 偏差 "
                    f"{dev:.2f}s（转场侵蚀已扣除；超出容差）")
                logger.warning("时长校验: 实际 %.2fs / 预期 %.2fs / 偏差 %.2fs",
                               dur, expected_dur, dev)
                if (os.environ.get("CLIPWRIGHT_STRICT_DURATION") or "").strip() in ("1", "true", "yes"):
                    return RenderResult(
                        False, error=f"成片时长偏差超出容差: {dur:.2f}s vs {expected_dur:.2f}s",
                        ffmpeg_log=chr(10).join(self._final_ffmpeg_log[-50:]), warnings=warnings)
            return RenderResult(True, output_path=str(output.resolve()), duration_sec=dur,
                                ffmpeg_log=chr(10).join(self._final_ffmpeg_log[-50:]),
                                warnings=warnings,
                                review_findings=self._review_findings,
                                visual_score=self._review_visual_score,
                                review_failed=self._review_failed)

        return RenderResult(False, error=f"渲染失败 (video={len(video_segments)}, trimmed={len(trimmed)})",
                            ffmpeg_log=chr(10).join(self._final_ffmpeg_log[-50:]))

    # ── 分段提取 ──────────────────────────────────

    def _extract_segments(self, timeline):
        """按 kind 收集片段（内置分支 + 插件类型显式失败，见下）。

        多图层动画/文字按 z-order（bg_anim < main_anim < accent_anim < caption/
        text_mg）排序进入 ``hf_ov_local`` / ``text_overlays``；静音或不可见的
        动画/文字轨跳过。动画 clip 只要带合法 ``mg_def`` 即进入 MG 渲染链路
        （``mg_html`` 缺失时置空，由渲染阶段安全生成），不再被静默丢弃。
        """
        video_segments, overlay_segments, text_overlays, audio_segments = [], [], [], []
        hf_items: list[tuple[tuple[Any, ...], dict[str, Any]]] = []
        text_order: list[tuple[tuple[Any, ...], int]] = []
        order_seq = 0

        for track in timeline.tracks:
            is_overlay = track.index > 0 and str(track.kind) in ("video", "image")
            for clip in (track.clips or []):
                order_seq += 1
                # 跳过禁用的片段
                if getattr(clip, 'enabled', True) is False:
                    continue
                k = str(clip.kind) if clip.kind else str(track.kind)
                # 动画/文字轨静音或不可见 → 整轨不进入画面合成
                # （视频轨 muted 只影响音频，不跳过视频画面，保持既有语义）
                if k in ("animation", "text", "caption") and _overlay_track_hidden(track):
                    continue
                entry = dict(asset_id=clip.asset_id, start_sec=clip.start_sec,
                             duration_sec=clip.duration_sec, source_offset=clip.source_offset_sec,
                             speed=clip.speed, volume=clip.volume, opacity=clip.opacity,
                             image_rect=clip.image_rect, transition_in=clip.transition_in,
                             transition_duration_sec=clip.transition_duration_sec,
                             blend_mode=getattr(clip, 'blend_mode', None),
                             # 死字段接线——image_fit/mask 此前渲染零消费
                             image_fit=str(getattr(clip, 'image_fit', None) or ''),
                             mask_type=getattr(clip, 'mask_type', None),
                             mask_rect=clip.mask_rect,
                             # O-遮罩升级：形状参数与边缘处理必须随 segment 传下去，
                             # 否则 filter 层永远拿到 None（新版字段曾整体漏传）
                             mask_points=getattr(clip, 'mask_points', None),
                             mask_rotation=getattr(clip, 'mask_rotation', None),
                             mask_feather=getattr(clip, 'mask_feather', None),
                             mask_inverted=getattr(clip, 'mask_inverted', None),
                             # /M6: 音频淡入淡出、EQ 预设与立体声声像
                             audio_fade_in_sec=getattr(clip, 'audio_fade_in_sec', None),
                             audio_fade_out_sec=getattr(clip, 'audio_fade_out_sec', None),
                             eq_preset=getattr(clip, 'eq_preset', None),
                             audio_pan=getattr(clip, 'audio_pan', None),
                             # 视频特效
                             fx_brightness=getattr(clip, 'fx_brightness', None),
                             fx_contrast=getattr(clip, 'fx_contrast', None),
                             fx_saturation=getattr(clip, 'fx_saturation', None),
                             fx_blur=getattr(clip, 'fx_blur', None),
                             fx_hue=getattr(clip, 'fx_hue', None),
                             # ⚠ 必修：`metadata` 与 `keyframes` 此前**没有进 segment 字典**，
                             # 于是 trim 层读到的永远是空 → 静态变换（metadata.transform）、
                             # 关键帧变换与 opacity 关键帧全部**静默不生效**（画面与无动画一致）。
                             # 两者是 trim 滤镜链的直接输入，必须在提取阶段带上。
                             metadata=dict(clip.metadata or {}),
                             keyframes=list(clip.keyframes or []),
                             # M4/B4.6：顶层 framing_keyframes 一等公民；缺省/空时兼容
                             # metadata.framing_keyframes（老时间线/夹具）
                             framing_keyframes=(
                                 [dict(kf) for kf in getattr(clip, "framing_keyframes", None) or []
                                  if isinstance(kf, dict)]
                                 or [dict(kf) for kf in ((clip.metadata or {}).get("framing_keyframes") or [])
                                     if isinstance(kf, dict)]
                             ))
                if k in ("video", "image"):
                    entry["source_path"] = _media_source(clip)
                    # 轮 84（数码评测专项）：LUT 调色入口——clip.metadata.lut_path
                    # 指向 .cube 文件时在 trim 滤镜链应用 lut3d
                    _lp = (clip.metadata or {}).get("lut_path")
                    if _lp:
                        entry["lut_path"] = str(_lp)
                    # 轮 85：静态图 Ken Burns 缓慢推近（图片默认开启，
                    # metadata.kenburns=False 可关；视频片段不适用）
                    entry["kenburns"] = (
                        k == "image"
                        and bool((clip.metadata or {}).get("kenburns", True))
                    )
                    # Match preview opacity fades without consuming adjacent frames.
                    if not is_overlay and clip.transition_in in ("fade", "hard_cut"):
                        if clip.transition_in == "fade":
                            duration = clip.transition_duration_sec
                            entry["fade_in_sec"] = max(0.05, 0.5 if duration is None else duration)
                        entry["transition_in"] = None
                        entry["transition_duration_sec"] = None
                    (overlay_segments if is_overlay else video_segments).append(entry)
                    if k == "video" and not track.muted and clip.volume != 0:
                        audio_segments.append(dict(entry, embedded=True))
                elif k == "audio":
                    if track.muted or clip.volume == 0:
                        continue
                    entry["source_path"] = _media_source(clip)
                    # 音源角色标记——供混音阶段做 BGM 自动避让（ducking）
                    _am = clip.metadata or {}
                    entry["is_bgm"] = bool(_am.get("bgm"))
                    entry["is_voice"] = bool(_am.get("narration") or _am.get("dubbing"))
                    # 轮 85：语音降噪标记（afftdn）
                    entry["denoise"] = bool(_am.get("denoise"))
                    audio_segments.append(entry)
                elif k in ("text", "caption"):
                    meta = clip.metadata or {}
                    if meta.get("visible") is False or meta.get("invisible") is True:
                        continue
                    layer = _resolve_overlay_layer(
                        track, clip,
                        default="caption" if (k == "caption" or meta.get("category") == "caption") else "text",
                    )
                    _provider = str(meta.get("text_provider_id") or "")
                    if _provider and _provider != "motion_spec":
                        from clipwright.animation.text_engine import TextMotionRegistry
                        if not TextMotionRegistry.has(_provider):
                            raise RuntimeError(
                                f"TEXT_MOTION_UNAVAILABLE: 文字 clip {clip.id} 需要 provider "
                                f"{_provider}，插件未加载/已禁用"
                            )
                    if meta.get("renderer") == "mg_hyperframes":
                        # 用户裁定：文字动画统一 MG HTML；走 Hyperframes 透明 MOV。
                        # 新路径缺 HTML 是硬错误，不得静默回退 ASS/drawtext。
                        if not meta.get("mg_html"):
                            raise RuntimeError(
                                f"TEXT_MG_HTML_MISSING: 文字 clip {clip.id} renderer=mg_hyperframes "
                                "但没有 mg_html；拒绝回退 ASS/白字"
                            )
                        hf_items.append((
                            (_overlay_layer_rank(layer), int(track.index),
                             float(clip.start_sec or 0.0), order_seq),
                            dict(
                                mg_html=self._ensure_mg_placeholders_filled(meta, clip.text or ""),
                                start_sec=clip.start_sec,
                                duration_sec=clip.duration_sec,
                                _track_idx=track.index,
                                mg_def=meta.get("mg_def"),
                                mg_params=meta.get("mg_params") or {},
                                anim_type=meta.get("anim_type") or "",
                                layer=layer,
                                category="text_mg",
                            ),
                        ))
                    else:
                        # 旧时间线只读兼容：无 mg_html 的旧 clip 仍走 ASS
                        ov = self._extract_text_overlay(clip, track.index, text_overlays)
                        text_order.append((
                            (_overlay_layer_rank(layer), int(track.index),
                             float(clip.start_sec or 0.0), order_seq),
                            len(text_overlays),
                        ))
                        text_overlays.append(ov)
                elif k == "animation":
                    meta = clip.metadata or {}
                    if meta.get("visible") is False or meta.get("invisible") is True:
                        continue
                    mg_def = meta.get("mg_def")
                    has_hf_html = meta.get("renderer") == "mg_hyperframes" and bool(meta.get("mg_html"))
                    has_valid_mg_def = _is_valid_mg_def(mg_def)
                    if has_hf_html or has_valid_mg_def:
                        raw_html = meta.get("mg_html") or ""
                        mg_html = (
                            self._ensure_mg_placeholders_filled(meta, clip.text or "")
                            if raw_html else ""
                        )
                        layer = _resolve_overlay_layer(track, clip, default="main_anim")
                        # V3：把 mg_def/mg_params 一起带上——PIL 快路径需要结构化定义
                        # （按白名单判定是否可绕开 Chrome），只看 HTML 是判不出来的。
                        hf_items.append((
                            (_overlay_layer_rank(layer), int(track.index),
                             float(clip.start_sec or 0.0), order_seq),
                            dict(
                                mg_html=mg_html, start_sec=clip.start_sec,
                                duration_sec=clip.duration_sec, _track_idx=track.index,
                                mg_def=mg_def if isinstance(mg_def, dict) else None,
                                mg_params=(
                                    meta.get("mg_params")
                                    if isinstance(meta.get("mg_params"), dict) else {}
                                ),
                                anim_type=meta.get("anim_type") or "",
                                layer=layer,
                                category=str(meta.get("category") or "animation"),
                                pure_animation=bool(meta.get("pure_animation")),
                                style_bible_locked=bool(meta.get("style_bible_locked")),
                                allow_opaque_background=bool(meta.get("allow_opaque_background")),
                            ),
                        ))
                    else:
                        layer = _resolve_overlay_layer(track, clip, default="main_anim")
                        ov = self._extract_animation_overlay(clip, track.index)
                        text_order.append((
                            (_overlay_layer_rank(layer), int(track.index),
                             float(clip.start_sec or 0.0), order_seq),
                            len(text_overlays),
                        ))
                        text_overlays.append(ov)
                elif is_plugin_clip_kind(k):
                    # M4：插件类型必须由插件渲染回调产出媒体（M5 接入）。
                    # 这里显式失败，不允许像未知 kind 一样被静默丢弃。
                    raise RuntimeError(
                        f"片段类型 {k!r} 由插件提供，渲染回调尚未接入（M5）"
                    )

        # 统一按 z-order（layer 优先级 + 原始 track.index + 时间起点）重排
        hf_items.sort(key=lambda pair: pair[0])
        hf_ov_local = [entry for _, entry in hf_items]
        if text_order:
            ordered_indices = [idx for _, idx in sorted(text_order, key=lambda pair: pair[0])]
            text_overlays = [text_overlays[i] for i in ordered_indices]
        return video_segments, overlay_segments, text_overlays, audio_segments, hf_ov_local

    @staticmethod
    def _ensure_mg_placeholders_filled(meta: dict, text_content: str = "") -> str:
        """确保 MG HTML 不含字面占位符（{key}）。

        老版本生成的 clip 可能把 {left_label}/{accent} 等占位符原样写进 mg_html，
        此处若检测到残留占位符，则用存储的 mg_def + params 重渲一遍：
        优先按 clip.text 的 | 分隔关键段填充（与 generator._build_llm_params 同源逻辑），
        缺失时回退 mg_def.params 默认值，避免占位符字面量渲染进成片。
        重渲失败则退回原始 HTML。
        """
        import json as _json
        import re as _re
        html = meta.get("mg_html", "")
        if not html:
            return html
        if not _re.search(r"\{[a-zA-Z_][a-zA-Z0-9_]*\}", html):
            return html
        mg_def = meta.get("mg_def") or {}
        if not mg_def:
            return html
        try:
            from clipwright.animation.mg.fallback import FallbackEngine
            # 解析 clip.text：可能是 {"text":"A|B","description":...} JSON，也可能是裸文本
            real_text = text_content
            if text_content.lstrip().startswith("{"):
                try:
                    parsed = _json.loads(text_content)
                    real_text = parsed.get("text") or text_content
                except Exception:
                    pass
            parts = FallbackEngine.extract_keywords(real_text)

            param_defs = mg_def.get("params") or {}
            param_keys = list(param_defs.keys())
            # LLM 生成的 mg_def 可能只在元素内容里出现占位符，无 params 声明 → 从内容扫描
            if not param_keys:
                seen: list[str] = []
                for m in _re.findall(
                    r"\{([a-zA-Z_][a-zA-Z0-9_]*)\}", _json.dumps(mg_def, ensure_ascii=False)
                ):
                    if m not in seen:
                        seen.append(m)
                param_keys = seen

            params: dict = {}
            for i, key in enumerate(param_keys):
                if i < len(parts):
                    params[key] = parts[i]
                else:
                    default = param_defs.get(key)
                    params[key] = default.get("default", "") if isinstance(default, dict) else ""
            if parts:
                params["text"] = parts[0]
            stored = meta.get("mg_params") or {}
            for k, v in stored.items():
                if k not in params or not params[k]:
                    params[k] = v if isinstance(v, str) else ""
            from clipwright.animation.mg_renderer import MGRenderer
            rebuilt = MGRenderer.render(mg_def, params)
            if rebuilt and not _re.search(r"\{[a-zA-Z_][a-zA-Z0-9_]*\}", rebuilt):
                logger.info("Render: 重渲 MG HTML 清除占位符 anim=%s", meta.get("anim_type"))
                return rebuilt
        except Exception as e:
            logger.warning("Render: MG 占位符重渲失败: %s", e)
        return html

    @staticmethod
    def _extract_text_overlay(clip, track_idx, existing):
        meta = clip.metadata or {}
        style = dict(meta.get("style", {}))
        # 合并判据：metadata.category == "caption" 或 Clip.kind == caption
        category = meta.get("category", "") or (
            "caption" if str(getattr(clip, "kind", "")) == "caption" else "")
        # 用户反馈（2026-10-28）：两句字幕短暂时重叠时会出现"一句在上、一句在下"。
        # 根因是这里的兜底把 track_idx 当成了"轨道层号"（1→bottom / 2→top / 3→center），
        # 而字幕轨道号只是轨道顺序，与画面位置无关。字幕位置**只认字幕轨的设置**。
        _default_pos = ("bottom" if category == "caption"
                        else {1: "bottom", 2: "top", 3: "center"}.get(track_idx, "bottom"))
        pos = meta.get("position", style.get("position", _default_pos))
        # 字幕（caption，合并双方语义）：offset_y 恒 0（Bug1：同轨字幕不逐条上移）；
        # 管线产出的 caption（携带 metadata）且无显式 style 时注入默认描边
        # （borderw=2，白字可读性）；完全无 metadata 的 legacy ASS 字幕保持原样。
        if category == "caption":
            offset_y = 0
            if not style and meta:
                style = {"stroke_width": 2, "stroke_color": "#000000", "offset_y": 0, "position": pos}
        else:
            offset_y = min(len([t for t in existing if t.get("_track_idx") == track_idx]) * 35, 500)
        # 任务 31：新样式字段直接从 Clip 读取并合并进 style dict（clip 优先，meta.style 兜底）
        for f in _CLIP_STYLE_FIELDS:
            v = getattr(clip, f, None)
            if v is not None:
                style[f] = v
        # 位置/字号必须**写进 style**：ASS 路径以 style 为准，只写在外层 dict 的话
        # `position=center` 会被 `TextStyle.from_dict({})` 的默认 bottom 顶掉 →
        # 文字动画全被画到字幕带里（E2E 2026-10-30 实测：中心文字看不见，与底部字幕叠住）。
        # drawtext 路径读外层字段，两条路都要拿到同一份结论。
        style["position"] = pos
        style["offset_y"] = offset_y
        # 字号/颜色用 setdefault：用户/persona 在 metadata.style 里显式配过的值优先，
        # Clip 字段只补空位（Clip 的默认值会把 meta.style 顶掉——实测 font_size=40 变 48）。
        if clip.font_size:
            style.setdefault("font_size", clip.font_size)
        else:
            style.setdefault("font_size", 48)
        if clip.font_color:
            style.setdefault("font_color", clip.font_color)
        else:
            style.setdefault("font_color", "#ffffff")
        if getattr(clip, "text_align", None):
            style["text_align"] = clip.text_align
        return dict(start_sec=clip.start_sec, duration_sec=clip.duration_sec,
                    text=clip.text or "", font_size=clip.font_size or 48,
                    font_color=clip.font_color or "#ffffff", font=clip.font or "",
                    position=pos, offset_y=offset_y, style=style,
                    anim_type=meta.get("anim_type", ""), renderer=meta.get("renderer", "drawtext"),
                    motion=meta.get("motion") or (meta.get("text_animation") or {}).get("motion") or {},
                    category=category, _track_idx=track_idx, keyframes=clip.keyframes or [],
                    # 关键帧时间基标记（前端 exportTimeline 写 clip_local）
                    kf_time_base=meta.get("kf_time_base"))

    @staticmethod
    def _extract_animation_overlay(clip, track_idx=0):
        meta = clip.metadata or {}
        return dict(start_sec=clip.start_sec, duration_sec=clip.duration_sec,
                    text=clip.text or "", font_size=meta.get("font_size", 72),
                    font_color=meta.get("font_color", "#ffd700"),
                    position=meta.get("position", "center"), offset_y=0,
                    anim_type=meta.get("anim_type", "fade_in"),
                    renderer=meta.get("renderer", "hyperframes"),
                    anim_class=meta.get("anim_class", "hf-fade-in"),
                    diagram_params=meta.get("diagram_params"),
                    diagram_style=meta.get("diagram_style", {}),
                    category=meta.get("category", ""), _track_idx=track_idx)

    # ── S1: 并行裁剪 ────────────────────────────

    async def _trim_segments_parallel(self, segments, width, height, fps, bitrate,
                                       encoder, preset, progress_callback):
        if not segments:
            return []
        if progress_callback:
            await progress_callback("trim", 0, f"裁剪 {len(segments)} 个片段")

        # setsar=1 归一化像素宽高比：Pexels 等来源 SAR 不一致（1215:1216 vs 1:1），
        # concat 过滤器要求所有输入 SAR 相同，否则报 "Invalid argument" 导致拼接失败
        loop = asyncio.get_running_loop()

        def _trim_one(idx, seg):
            # 注意：本函数整体在 _ffmpeg_pool 线程里跑（见下方 run_in_executor），
            # 故内部用同步 _run_ff，禁止在此 await。
            src = seg.get("source_path", "")
            speed = seg.get("speed", 1.0)
            try:
                speed = float(speed or 1.0)
            except (TypeError, ValueError):
                speed = 1.0
            speed = max(0.25, min(4.0, speed))
            dur = max(0.5, seg.get("duration_sec", 5))
            try:
                _fps = max(1.0, float(fps or 30))
                _start = float(seg.get("start_sec", 0) or 0)
                # 按时间线全局帧边界分配，而不是每段独立 round：
                # 69 段各自 round/ceil 会累计 15 帧（702.9s vs 702.4s）。
                _target_frames = max(1, round((_start + dur) * _fps) - round(_start * _fps))
            except (TypeError, ValueError):
                _target_frames = max(1, round(dur * float(fps or 30)))
            if not src:
                self._fallback_count += 1
                return self._generate_fallback(dur, width, height, fps, idx)

            # 源文件损坏预检：无时长/无视频流（如 EditAgent 裁剪失败的 258 字节残留）
            # 直接走 fallback，避免 ffmpeg 对 Duration:N/A 的输入挂死/空输出
            if not self._source_valid(src):
                logger.warning("RenderService: 源文件不可解码，用 fallback 兜底: %s", str(src)[-50:])
                self._final_ffmpeg_log.append(f"trim({str(src)[-30:]}): 源文件不可解码 → fallback")
                self._fallback_count += 1
                return self._generate_fallback(dur, width, height, fps, idx)

            # 缓存（D1/D2: speed 与 image_fit 进键；V4: 静态变换进键）
            image_fit = str(seg.get("image_fit", "") or "").lower()
            # 静态变换（预览 metadata.transform 对齐导出）
            _tf_raw = (seg.get("metadata") or {}).get("transform") or {}
            try:
                _tx = float(_tf_raw.get("x", 0) or 0)
                _ty = float(_tf_raw.get("y", 0) or 0)
                _ts = float(_tf_raw.get("scale", 1) or 1)
                _tr = float(_tf_raw.get("rotation", 0) or 0)
            except (TypeError, ValueError):
                _tx = _ty = 0.0
                _ts = 1.0
                _tr = 0.0
            _has_transform = (abs(_ts - 1.0) > 1e-3 or abs(_tr) > 1e-3
                              or abs(_tx) > 1e-4 or abs(_ty) > 1e-4)
            # 关键帧归一化到片段相对秒（前端 clip_local 标记 / 管线绝对秒启发式）
            _kfs_raw = seg.get("keyframes") or []
            _kf_marker = (seg.get("metadata") or {}).get("kf_time_base")
            _kfs = normalize_keyframe_times(_kfs_raw, dur, seg.get("start_sec", 0) or 0.0,
                                            time_base_marker=_kf_marker)
            _kfs_digest = ""
            if _kfs_raw:
                _kfs_digest = hashlib.sha256(
                    json.dumps(_kfs_raw, sort_keys=True, default=str).encode()).hexdigest()[:16]
            # M4/B4.6：framing_keyframes 归一化 + 缓存键摘要（不同运镜不复用旧 trim 缓存）
            _framing_raw = seg.get("framing_keyframes")
            if not _framing_raw:
                _framing_raw = (seg.get("metadata") or {}).get("framing_keyframes")
            _framing_kfs = _normalize_framing_keyframes(_framing_raw)
            _framing_src_w, _framing_src_h = (0, 0)
            _framing_digest = ""
            if _framing_kfs:
                _framing_src_w, _framing_src_h = _probe_video_size(src)
                _framing_digest = hashlib.sha256(
                    json.dumps(
                        {
                            "kfs": _framing_kfs,
                            "fps": _ffmpeg_fps(fps),
                            "w": width,
                            "h": height,
                            "fit": image_fit,
                            "sw": _framing_src_w,
                            "sh": _framing_src_h,
                        },
                        sort_keys=True, default=str,
                    ).encode()
                ).hexdigest()[:16]
            cache_key = _trim_cache_key(src, seg.get("source_offset", 0), dur, width, height,
                                        speed, image_fit,
                                        transform=f"{_tx:.4f},{_ty:.4f},{_ts:.4f},{_tr:.4f}" if _has_transform else "",
                                        kfs=_kfs_digest,
                                        frames=_target_frames,
                                        kb="1" if seg.get("kenburns") else "",
                                        mask=json.dumps({
                                            "t": seg.get("mask_type"),
                                            "r": seg.get("mask_rect"),
                                            "f": seg.get("mask_feather"),
                                            "i": seg.get("mask_inverted"),
                                            "p": seg.get("mask_points"),
                                            "rot": seg.get("mask_rotation"),
                                            "op": bool(_kfs_raw and any(
                                                "opacity" in (kf.get("properties") or {}) for kf in _kfs_raw)),
                                        }, sort_keys=True, default=str) if seg.get("mask_type") else "",
                                        framing=_framing_digest)
            if seg.get("fade_in_sec"):
                cache_key = hashlib.sha256(f"{cache_key}|fade:{seg['fade_in_sec']}".encode()).hexdigest()
            with _trim_cache_lock:
                cached = _trim_cache.get(cache_key)
                if cached:
                    _trim_cache.move_to_end(cache_key)  # LRU touch
            if cached and Path(cached).exists():
                return cached

            out = str(_TRIM_CACHE_DIR / f"trim_{cache_key}.{_current_ext()}")
            # 先写临时名再原子替换——并发渲染同 key 不再互写半截文件。
            # 临时名必须把**媒体扩展名留在末尾**（`x.part.mp4`）：ffmpeg 仅按输出
            # 文件后缀推断 muxer，`x.mp4.part` 会直接失败
            # （"Error initializing the muxer" / "Error opening output files"）→
            # 每个片段静默降级为 fallback 板。见 _atomic_temp_path。
            out_tmp = self._atomic_temp_path(out, unique=uuid.uuid4().hex[:8])
            try:
                # 关键帧变速——有 speed 关键帧时走分段恒速近似（trim+concat），
                # 全局 setpts 前缀跳过；无关键帧保持 D1 单段 setpts 路径
                _kf_speed_expr = property_expression(_kfs, "speed", speed) if _kfs else None
                if _kf_speed_expr:
                    speed_prefix = ""
                else:
                    speed_prefix = f"setpts=PTS/{speed:.4f}," if abs(speed - 1.0) > 0.01 else ""
                # image_fit 落地——COVER=裁满（increase+crop），CONTAIN=信箱
                # （decrease+pad，与原行为一致）；原实现两模式都走 pad 分支。
                # 轮 85：图片 + kenburns 时先放大 1.3x 供 zoompan 裁切（保证
                # 推近后仍清晰），输出仍为 WxH
                _kb = bool(seg.get("kenburns"))
                _framing_crop_baked = False
                if _framing_kfs:
                    # M4/B4.6：framing 启用时先构建完整保留源画面的底图画布（cover）
                    # 或已裁剪的 contain 画布，由 zoompan 公式消费 crop_rect/scale/translate。
                    _kb = False
                    fit_scale, _framing_crop_baked = _build_framing_pre_fit(
                        _framing_kfs, width, height, image_fit,
                        _framing_src_w, _framing_src_h,
                    )
                elif _kb:
                    _kb_w, _kb_h = int(width * 1.3), int(height * 1.3)
                    if image_fit == "contain":
                        fit_scale = (f"scale={_kb_w}:{_kb_h}:force_original_aspect_ratio=decrease,"
                                     f"pad={_kb_w}:{_kb_h}:(ow-iw)/2:(oh-ih)/2,setsar=1")
                    else:
                        fit_scale = (f"scale={_kb_w}:{_kb_h}:force_original_aspect_ratio=increase,"
                                     f"crop={_kb_w}:{_kb_h},setsar=1")
                elif image_fit == "contain":
                    fit_scale = (f"scale={width}:{height}:force_original_aspect_ratio=decrease,"
                                 f"pad={width}:{height}:(ow-iw)/2:(oh-ih)/2,setsar=1")
                else:
                    fit_scale = (f"scale={width}:{height}:force_original_aspect_ratio=increase,"
                                 f"crop={width}:{height},setsar=1")
                vf = speed_prefix + fit_scale
                if seg.get("fade_in_sec"):
                    vf += f",fade=t=in:st=0:d={seg['fade_in_sec']:.6f}"
                # 本片段是否带 alpha（蒙版 / opacity 关键帧）——决定后面是否强制走 overlay 合成
                _mask_alpha_pending = False
                if _kb:
                    # Ken Burns：中心缓慢推近至 1.10x（zoompan d=1 逐输出帧递增）
                    _kb_frames = max(1, round(dur * float(fps or 30)))
                    _kb_step = 0.10 / _kb_frames
                    vf += (f",zoompan=z='min(1+{_kb_step:.8f}*on,1.10)':"
                           f"x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)':d=1:"
                           f"fps={_ffmpeg_fps(fps)}:s={width}x{height}")

                # /X1: 蒙版落地——rectangle(=rect) 裁剪还原画幅；ellipse geq alpha 椭圆遮罩
                # O-遮罩升级（2026-09-13）：ellipse/rect 支持 feather/inverted，polygon 支持
                # points/rotation/feather/inverted；star/heart 后端不支持 → 记警告并跳过。
                #
                # ⚠ 关键修复：**蒙版必须经 overlay 合成才生效**。片段裁剪产物是不透明编码
                # （yuv420p），贴在 vf 链尾的 geq alpha 会随编码一起丢掉——旧实现正是如此，
                # 椭圆蒙版从未真正生效。这里记录"本片段带蒙版"，下面据此强制走 filter_complex
                # 的「黑底 + overlay」路径，让 alpha 真的参与合成。
                mask_rect = seg.get("mask_rect")
                _mask_type = seg.get("mask_type")
                if _mask_type == "none":
                    _mask_type = None
                _mask_feather = seg.get("mask_feather")
                _mask_inverted = seg.get("mask_inverted")
                _mask_points = seg.get("mask_points")
                _mask_rotation = seg.get("mask_rotation")

                if _mask_type in ("rectangle", "rect") and isinstance(mask_rect, dict) \
                        and not _mask_feather and not _mask_inverted:
                    try:
                        mx = max(0.0, min(1.0, float(mask_rect.get("x", 0) or 0)))
                        my = max(0.0, min(1.0, float(mask_rect.get("y", 0) or 0)))
                        mw = max(0.0, min(1.0, float(mask_rect.get("w", 0) or 0)))
                        mh = max(0.0, min(1.0, float(mask_rect.get("h", 0) or 0)))
                    except (TypeError, ValueError):
                        mx = my = mw = mh = 0.0
                    if mw > 0.01 and mh > 0.01:
                        vf += (f",crop=iw*{mw:.4f}:ih*{mh:.4f}:iw*{mx:.4f}:ih*{my:.4f},"
                               f"scale={width}:{height},setsar=1")
                elif _mask_type in ("rect", "rectangle", "ellipse", "polygon", "star", "heart"):
                    _alpha_expr, _mask_warning = mask_alpha_expression(
                        "rect" if _mask_type in ("rect", "rectangle") else _mask_type,
                        mask_rect if isinstance(mask_rect, dict) else None,
                        points=_mask_points, rotation=_mask_rotation,
                        feather=_mask_feather, inverted=_mask_inverted,
                        width=width, height=height,
                    )
                    if _alpha_expr:
                        vf += (",format=rgba,geq=r='r(X,Y)':g='g(X,Y)':b='b(X,Y)':"
                               f"a='{_alpha_expr}'")
                        # 记号：本片段带蒙版 → 下面强制走「黑底 + overlay」合成，
                        # 否则 alpha 会被不透明编码吃掉（详见上方注释）
                        _mask_alpha_pending = True
                    if _mask_warning and _mask_warning not in self._mask_warnings:
                        self._mask_warnings.append(_mask_warning)
                        self._final_ffmpeg_log.append(f"蒙版: {_mask_warning}")
                        logger.warning("蒙版: %s", _mask_warning)

                # opacity 关键帧 → 缓动感知分段插值表达式（替换旧 0.1s 窗口近似，
                # 旧近似多关键帧时 alpha 叠加越界闪烁）
                #
                # ⚠ 实现注意：`colorchannelmixer` 的参数是 `<double>`（不支持时间表达式），
                # 旧写法 `colorchannelmixer=aa=<expr>` 会让 ffmpeg 直接报 Filter not found，
                # 整条 trim 失败降级成纯色段。时间相关的 alpha 只能走 `geq`（逐帧求值），
                # 变量名是 **T**（时间轴秒），因此把表达式里的 `t` 换成 `T`。
                _kf_op = property_expression(_kfs, "opacity", 1.0) if _kfs else None
                if _kf_op:
                    vf += (",format=rgba,geq=r='r(X,Y)':g='g(X,Y)':b='b(X,Y)':"
                           f"a='255*({_geq_time_expr(_kf_op)})'")
                    # opacity 关键帧同样是 alpha：必须经 overlay 合成才不会丢
                    _mask_alpha_pending = True

                # 视频特效滤镜 (fx_*)
                fx_parts = []
                fb = seg.get("fx_brightness")
                fc = seg.get("fx_contrast")
                fs = seg.get("fx_saturation")
                if fb is not None or fc is not None or fs is not None:
                    eq_args = []
                    if fb is not None and fb != 1.0:
                        eq_args.append(f"brightness={fb - 1.0:.3f}")
                    if fc is not None and fc != 1.0:
                        eq_args.append(f"contrast={fc:.3f}")
                    if fs is not None and fs != 1.0:
                        eq_args.append(f"saturation={fs:.3f}")
                    if eq_args:
                        fx_parts.append(f"eq={':'.join(eq_args)}")
                fh = seg.get("fx_hue")
                if fh is not None and fh != 0:
                    fx_parts.append(f"hue=h={fh:.1f}")
                fbl = seg.get("fx_blur")
                if fbl is not None and fbl > 0:
                    fx_parts.append(f"gblur=sigma={fbl:.1f}")
                # 轮 84（数码评测专项）：LUT 调色（lut3d）——修 LUT 插件双重
                # 死链的渲染端消费；路径经白名单校验且拒特殊字符防滤镜注入
                _lut = seg.get("lut_path")
                if _lut:
                    _lut_s = str(_lut)
                    if (
                        _lut_s.lower().endswith(".cube")
                        and not re.search(r"['\":,;]", _lut_s)
                        and Path(_lut_s).is_file()
                    ):
                        try:
                            from clipwright.security import assert_allowed_path as _aap
                            _lut_safe = _aap(Path(_lut_s))
                            fx_parts.append(f"lut3d=file='{_lut_safe}'")
                        except Exception:
                            logger.debug("LUT 路径不在白名单，跳过: %s", _lut_s)
                if fx_parts:
                    vf += "," + ",".join(fx_parts)

                # 关键帧 transform（translate/scale，画幅比例单位，静态值为缺省
                # 基线）——经 overlay/scale eval=frame 表达式逐帧求值
                _kf_tx = property_expression(_kfs, "translate_x", _tx) if _kfs else None
                _kf_ty = property_expression(_kfs, "translate_y", _ty) if _kfs else None
                _kf_sc = property_expression(_kfs, "scale_x", _ts) if _kfs else None
                _kf_rot = property_expression(_kfs, "rotate", _tr) if _kfs else None
                _has_kf_transform = bool(_kf_tx or _kf_ty or _kf_sc or _kf_rot)

                # 分段恒速近似——speed 关键帧区间取平均速度，源区间按
                # S(t)=∫v 累计（含 source_offset 基准）
                pieces: list[tuple[float, float, float]] = []
                if _kf_speed_expr:
                    spd_pts = sorted(
                        (float(kf.get("time", 0) or 0), float(kf["properties"]["speed"]))
                        for kf in _kfs if "speed" in (kf.get("properties") or {})
                    )
                    if spd_pts:
                        if spd_pts[0][0] > 1e-4:
                            spd_pts.insert(0, (0.0, speed))
                        if spd_pts[-1][0] < dur - 1e-4:
                            spd_pts.append((dur, spd_pts[-1][1]))
                        src_pos = float(seg.get("source_offset", 0) or 0)
                        for (t0, v0), (t1, v1) in zip(spd_pts, spd_pts[1:]):
                            if t1 - t0 <= 1e-4:
                                continue
                            v_avg = max(0.1, (max(0.1, v0) + max(0.1, v1)) / 2)
                            pieces.append((src_pos, src_pos + v_avg * (t1 - t0), v_avg))
                            src_pos += v_avg * (t1 - t0)

                _needs_fc = (_has_transform or _has_kf_transform or pieces
                             or _mask_alpha_pending or bool(_framing_kfs))
                if _needs_fc:
                    body = vf
                    overlay_spec: tuple[str, str, str] | None = None
                    if _has_kf_transform:
                        sc_e = _kf_sc or (f"{_ts:.4f}" if abs(_ts - 1.0) > 1e-3 else None)
                        tx_e = _kf_tx or (f"{_tx:.4f}" if abs(_tx) > 1e-4 else None)
                        ty_e = _kf_ty or (f"{_ty:.4f}" if abs(_ty) > 1e-4 else None)
                        if _kf_rot:
                            # kf rotate：rotate 输出尺寸在 init 定死，不支持逐帧变
                            # 尺寸的下游链——scale 关键帧取最大值恒定化（保留旋转
                            # 动画；rotate+scale 同动画为有损近似，见报告 V3 备注）
                            sc_max = _ts
                            try:
                                sc_vals = [float(kf["properties"]["scale_x"]) for kf in _kfs
                                           if "scale_x" in (kf.get("properties") or {})]
                                if sc_vals:
                                    sc_max = max(max(sc_vals), _ts)
                            except (TypeError, ValueError):
                                pass
                            sc_max = max(0.1, min(4.0, sc_max))
                            sw = max(2, int(width * sc_max) // 2 * 2)
                            sh = max(2, int(height * sc_max) // 2 * 2)
                            body += f",scale={sw}:{sh},rotate='{_kf_rot}*PI/180':c=black:ow={sw}:oh={sh}"
                        else:
                            if sc_e:
                                body += f",scale=w='iw*({sc_e})':h='ih*({sc_e})':eval=frame"
                            if abs(_tr) > 1e-3:
                                body += f",rotate={_tr:.4f}*PI/180:c=black"
                        ox_e = f"(main_w-overlay_w)/2+({tx_e})*main_w" if tx_e else "(main_w-overlay_w)/2"
                        oy_e = f"(main_h-overlay_h)/2+({ty_e})*main_h" if ty_e else "(main_h-overlay_h)/2"
                        overlay_spec = ("expr", ox_e, oy_e)
                    elif _has_transform:
                        # 静态变换——scale/rotate 绕中心，translate × 画幅
                        sw = max(2, int(width * abs(_ts)) // 2 * 2)
                        sh = max(2, int(height * abs(_ts)) // 2 * 2)
                        body += f",scale={sw}:{sh},rotate={_tr:.4f}*PI/180:c=black:ow={sw}:oh={sh}"
                        ox = int(round((width - sw) / 2 + _tx * width))
                        oy = int(round((height - sh) / 2 + _ty * height))
                        overlay_spec = ("static", str(ox), str(oy))
                    if overlay_spec is None and _mask_alpha_pending:
                        # 只有蒙版/透明度关键帧时：黑底原尺寸合成，让 alpha 真正生效
                        overlay_spec = ("static", "0", "0")
                    chains: list[str] = []
                    if pieces:
                        chains.append(f"[0:v]{body}[pre0]")
                        for i, (s0, s1, v_i) in enumerate(pieces):
                            chains.append(
                                f"[pre0]trim=start={s0:.4f}:end={s1:.4f},"
                                f"setpts=(PTS-START)/{v_i:.4f}[pc{i}]")
                        concat_in = "".join(f"[pc{i}]" for i in range(len(pieces)))
                        chains.append(f"{concat_in}concat=n={len(pieces)}:v=1:a=0[segv]")
                    else:
                        chains.append(f"[0:v]{body}[segv]")
                    if overlay_spec:
                        kind, a, b = overlay_spec
                        # ⚠ filter_complex 里 `s=W:H` 是**非法**写法（冒号是选项分隔符），
                        # ffmpeg 会报 "No option name near ':H'" 并让整条 trim 失败 →
                        # 静默降级成纯色段。必须用 `size=WxH`（或把冒号转义）。
                        chains.append(
                            f"color=c=black:size={width}x{height}:r={_ffmpeg_fps(fps)}:d={dur:.4f}[bg]")
                        if kind == "expr":
                            chains.append(f"[bg][segv]overlay=x='{a}':y='{b}':eof_action=pass[vout]")
                        else:
                            chains.append(f"[bg][segv]overlay=x={a}:y={b}:eof_action=pass[vout]")
                    final_label = "vout" if overlay_spec else "segv"
                    if _framing_kfs:
                        # M4/B4.6：在裁剪阶段直接合成 framing（缩放/平移/裁切/圆角），
                        # 不新增时间线级重编码 pass（仍 <=2 lossy reencodes）。
                        _f_chains, _f_label = _build_framing_filter_chains(
                            _framing_kfs, width, height, fps, dur,
                            source_width=_framing_src_w,
                            source_height=_framing_src_h,
                            crop_baked=_framing_crop_baked,
                            fit_mode="contain" if image_fit == "contain" else "cover",
                            input_label=final_label, tag="frm",
                        )
                        chains.extend(_f_chains)
                        final_label = _f_label
                    fc = ";".join(chains)
                    cmd = ["ffmpeg", "-y", "-loglevel", "error", *(_hwaccel_args(encoder)),
                           "-ss", str(seg.get("source_offset", 0)),
                           "-stream_loop", "-1", "-i", src, "-t", str(dur),
                           "-filter_complex", fc, "-map", f"[{final_label}]", "-r", _ffmpeg_fps(fps),
                           "-frames:v", str(_target_frames),
                           *_encoder_stage_args(encoder, preset),
                           *video_rate_args(encoder, bitrate), "-an", out_tmp]
                else:
                    cmd = ["ffmpeg", "-y", "-loglevel", "error", *(_hwaccel_args(encoder)),
                           "-ss", str(seg.get("source_offset", 0)),
                           "-stream_loop", "-1", "-i", src, "-t", str(dur), "-vf", vf, "-r", _ffmpeg_fps(fps),
                           "-frames:v", str(_target_frames),
                           *_encoder_stage_args(encoder, preset),
                           *video_rate_args(encoder, bitrate), "-an", out_tmp]
                r = self._run_ff(cmd, capture_output=True, text=False, timeout=3600)
                if r.returncode == 0 and _is_valid_video(out_tmp):
                    # 原子落位；并发同键时可能已被别的线程落位 → 视为成功
                    import os as _os
                    try:
                        _os.replace(out_tmp, out)
                    except OSError as exc:
                        if not (Path(out).exists() and _is_valid_video(out)):
                            raise exc
                        Path(out_tmp).unlink(missing_ok=True)
                    with _trim_cache_lock:
                        _trim_cache_put_locked(cache_key, out)
                    return out
                self._final_ffmpeg_log.append(f"trim({src[-30:]}): {_sanitize_ffmpeg_error(r.stderr)}")
            except (FileNotFoundError, subprocess.TimeoutExpired) as e:
                self._final_ffmpeg_log.append(f"trim({src[-30:]}): {e}")

            self._fallback_count += 1
            return self._generate_fallback(dur, width, height, fps, idx)

        # 并行执行所有裁剪：每个 _trim_one 是同步阻塞 ffmpeg，丢进线程池才真正并行，
        # 且不冻住事件循环（旧实现 _trim_one 为 async 内同步 subprocess，gather 实为串行）。
        tasks = [loop.run_in_executor(_ffmpeg_pool, contextvars.copy_context().run, _trim_one, i, s) for i, s in enumerate(segments)]
        results = await asyncio.gather(*tasks)
        # 批A(D1)：trim 失败时同步丢弃对应 segment——旧实现只过滤 trimmed，
        # 后续 zip(trimmed, segments) 位置错开 → 空洞检测/转场配对全部错位
        kept = [
            (seg, r) for seg, r in zip(segments, results)
            if r and Path(r).exists()
        ]
        _dropped = [(i, r) for i, r in enumerate(results) if not r or not Path(r).exists()]
        if _dropped:
            _sample = ", ".join(f"#{i}:{r!r}" for i, r in _dropped[:3])
            self._final_ffmpeg_log.append(
                f"trim: 丢弃 {len(_dropped)} 段（{_sample}）")
            logger.warning("trim: 丢弃 %d 段: %s", len(_dropped), _sample)
        segments = [seg for seg, _ in kept]
        trimmed = [t for _, t in kept]

        if progress_callback:
            await progress_callback("trim", 50, f"完成 {len(trimmed)}/{len(segments)} 裁剪")
        return trimmed

    async def _post_render_review(self, output: str, video_segments: list[dict],
                                  result_warnings: list[str], fps: float | None = None,
                                  timeline_duration: float = 0.0) -> list[dict]:
        """渲染后切点复核（V4/V7，默认关闭）：抽切点复核图 + 全片总览图，可选交视觉模型打分。

        开关：环境变量 ``CLIPWRIGHT_POST_RENDER_REVIEW=1``（或 ``render_review`` 设置）。
        产物写 ``CLIPWRIGHT_REVIEW_DIR``（缺省放渲染工作目录）。
        任何失败只记日志、绝不改变渲染结果——自评是"多看一层"，不是新的失败点。

        `fps` 给了就在帧边界上取切点（O1）：抽帧 `-ss` 落在某帧起点，
        复核图上看到的跳变不会被半帧错位的采样掩盖。

        **返回复核问题的派工列表**（V4 残余）：每条带 `redo_agent`，
        由 `services/post_review.py` 按问题描述归类（剪辑/动画/声音/素材），
        供上层自愈机制或质检消费——复核"看见了"必须有人接得住。
        """
        try:
            enabled = (os.environ.get("CLIPWRIGHT_POST_RENDER_REVIEW") or "").strip() in ("1", "true", "yes")
            if not enabled:
                try:
                    from clipwright.config import settings as _settings

                    enabled = bool(getattr(_settings, "render_review", False))
                except Exception:
                    enabled = False
            if not enabled:
                return []
            from clipwright.services.timeline_view import (
                build_overview_sheet, build_review_sheets, cut_times_from_segments, overview_times,
            )

            cut_times = cut_times_from_segments(video_segments, frame_rate=fps)
            base = (os.environ.get("CLIPWRIGHT_REVIEW_DIR") or "").strip()
            review_dir = (
                Path(base) / f"review_{uuid.uuid4().hex[:8]}" if base
                else Path(self._work_dir) / f"review_{uuid.uuid4().hex[:8]}"
            )
            sheets: list[str] = []
            if cut_times:
                sheets = await asyncio.to_thread(build_review_sheets, output, cut_times, review_dir)
                if sheets:
                    logger.info("切点复核: %d 个切点 → %d 张复核图（%s）",
                                len(cut_times), len(sheets), review_dir)
                    result_warnings.append(f"切点复核图 {len(sheets)} 张已生成: {review_dir}")
                    self._final_ffmpeg_log.append(f"切点复核: {len(sheets)} 张 → {review_dir}")
                else:
                    logger.warning("切点复核: 未能生成复核图（抽帧失败）")
            else:
                logger.info("切点复核: 无切点（单片段时间线），只出全片总览")

            # V4 残余：全片总览图（--edl 全片一瞥）——一眼看出节奏是否单调、
            # 有没有大段黑屏/同色块、字幕是否整段缺失
            overview: str | None = None
            duration = float(timeline_duration or 0)
            times = overview_times(duration)
            if not times and video_segments:
                # 时间线时长缺失时用片段末尾兜底
                last = video_segments[-1] or {}
                times = overview_times(float(last.get("start_sec", 0) or 0)
                                       + float(last.get("duration_sec", 0) or 0))
            if times:
                try:
                    overview = await asyncio.to_thread(
                        build_overview_sheet, output, times, review_dir / "overview.png")
                except Exception as exc:
                    logger.debug("全片总览图失败: %s", exc)
                    overview = None
                if overview:
                    logger.info("全片总览: %d 帧 → %s", len(times), overview)
                    self._final_ffmpeg_log.append(f"全片总览: {len(times)} 帧 → {overview}")

            if not sheets and not overview:
                return []

            evidence = ([overview] if overview else []) + list(sheets)
            # 可选：交视觉模型打分（与 MG 视觉自评共用评分器与 enable_visual_llm 门控）
            verdict = None
            try:
                from clipwright.animation.mg.visual_eval import MGVisualEvaluator

                verdict = await MGVisualEvaluator().evaluate(
                    evidence,
                    description=(f"{len(cut_times)} 个剪辑点的前后帧对照 + 一张全片总览"
                                 f"（查跳变/爆闪/字幕遮挡/overlay 错位/大段黑屏/节奏单调）"),
                )
            except Exception as exc:
                logger.debug("切点复核: 视觉打分跳过（%s）", exc)
                verdict = None

            findings: list[dict] = []
            score = None
            if verdict:
                from clipwright.services.post_review import route_findings, summarize

                score = verdict.get("score")
                logger.info("切点复核: 视觉评分 %s（问题 %d 条）",
                            score, len(verdict.get("issues") or []))
                result_warnings.append(f"切点复核视觉评分 {score}")
                findings = route_findings(
                    verdict, evidence=evidence, cut_times=cut_times, default_kind="edit",
                )
                summary = summarize(findings)
                for finding in findings[:3]:
                    result_warnings.append(
                        f"切点复核问题[{finding['kind']}] {finding['detail']}")
                if summary["needs_redo"]:
                    result_warnings.append(
                        f"切点复核建议重做: {summary['redo_agent'] or '未指定'}"
                        f"（致命问题 {summary['high_count']} 条）")
                self._final_ffmpeg_log.append(
                    f"复核派工: {summary['by_kind']} → {summary['redo_agent'] or '未派工'}")

                # 视觉评分门槛（V4 残余：评分入熔断）——`min_score <= 0` 默认不启用，
                # 与质检的 quality_min_score 语义保持一致
                from clipwright.services.post_review import visual_score_gate

                min_score = 0
                try:
                    from clipwright.config import settings as _settings2

                    min_score = getattr(_settings2, "render_review_min_score", 0) or 0
                except Exception:
                    min_score = 0
                env_min = (os.environ.get("CLIPWRIGHT_REVIEW_MIN_SCORE") or "").strip()
                if env_min:
                    try:
                        min_score = int(env_min)
                    except ValueError:
                        pass
                if not visual_score_gate(score, min_score):
                    result_warnings.append(
                        f"切点复核视觉评分未过门槛（{score} < {min_score}）")
                    self._review_failed = True

            self._review_findings = findings
            self._review_visual_score = score
            return findings
        except Exception as exc:
            logger.warning("切点复核失败（不影响成片）: %s", exc)
            return []

    @staticmethod
    def expected_output_duration(
        timeline_duration: float,
        video_segments: list[dict] | None = None,
        transitions_applied: bool = False,
    ) -> float:
        """成片**预期时长** = 时间线时长 − 转场累计侵蚀时长。

        xfade 每处转场会把成片缩短 `transition_duration`；只有真正走 xfade 路径时
        （`_r1_seg_shifts` 非空）才扣减，否则硬切拼接不缩短。用累计值校正后再比对，
        才能把"正常的转场缩短"与"真实偏差"区分开——旧实现拿原始 duration_sec 比对，
        有转场的片子必然误报。
        """
        try:
            base = float(timeline_duration or 0)
        except (TypeError, ValueError):
            base = 0.0
        if base <= 0:
            return 0.0
        erosion = 0.0
        if transitions_applied and video_segments:
            for seg in video_segments[1:]:
                erosion += _segment_xfade_duration_sec(seg)
        return max(0.0, base - erosion)

    @staticmethod
    def duration_deviation(actual: float, expected: float) -> float | None:
        """超出容差时返回偏差绝对值，否则 None。容差 = max(0.3s, 预期 × 1%)。

        预期为 0（时间线未声明时长，如仅音频/仅图片的边界场景）时不做判定。
        """
        try:
            a, e = float(actual or 0), float(expected or 0)
        except (TypeError, ValueError):
            return None
        if e <= 0:
            return None
        tol = max(0.3, e * 0.01)
        diff = abs(a - e)
        return diff if diff > tol else None

    @staticmethod
    def _atomic_temp_path(final_path: str, unique: str = "") -> str:
        """原子替换用的临时路径：把媒体扩展名保留在**末尾**。

        ffmpeg 只按输出文件名的后缀推断 muxer（除非显式 `-f`）。因此
        `trim_x.mp4.part` 会失败（"Error initializing the muxer"），而
        `trim_x.part.mp4` 正常——2026-09-05 的原子替换改造踩过这个坑，
        导致所有 trim 失败并静默降级为 fallback 板。

        ``unique``：**并发同键裁剪必须各写各的临时文件**。两段素材完全相同
        （同源、同起点、同时长）时会算出同一个 cache_key，两个线程写同一个
        `.part` 文件 → Windows 上第二个 `os.replace` 撞"文件被占用"，
        整条渲染失败（第 32 轮 V32 实测踩到）。
        """
        p = Path(str(final_path))
        token = f".{unique}" if unique else ""
        if p.suffix:
            return str(p.with_name(f"{p.stem}{token}.part{p.suffix}"))
        return f"{p}{token}.part"

    def _source_valid(self, src: str) -> bool:
        """检查源视频文件是否可解码（有视频流且时长可读）。"""
        try:
            r = subprocess.run(
                ["ffprobe", "-v", "error", "-select_streams", "v:0",
                 "-show_entries", "stream=codec_type:format=duration", "-of", "json", src],
                capture_output=True, text=True, timeout=15,
            )
            if r.returncode != 0:
                return False
            j = json.loads(r.stdout)
            streams = j.get("streams", []) or []
            dur = j.get("format", {}).get("duration")
            return bool(streams) and dur not in (None, "", "N/A")
        except Exception:
            return False

    @staticmethod
    def _resolve_pure_animation_duration(timeline: Any) -> float:
        """纯动画时间线的画布时长：取 timeline.duration_sec 与可见片段最大结束值的较大者。"""
        try:
            tl_dur = float(getattr(timeline, "duration_sec", 0) or 0)
        except (TypeError, ValueError):
            tl_dur = 0.0
        max_end = 0.0
        for tr in getattr(timeline, "tracks", []) or []:
            tkind = str(getattr(tr, "kind", "") or "")
            if tkind == "audio":
                continue
            if tkind in ("animation", "text", "caption") and _overlay_track_hidden(tr):
                continue
            for cl in getattr(tr, "clips", []) or []:
                if getattr(cl, "enabled", True) is False:
                    continue
                ckind = str(getattr(cl, "kind", "") or tkind)
                if ckind == "audio":
                    continue
                try:
                    end = (
                        float(getattr(cl, "start_sec", 0) or 0)
                        + float(getattr(cl, "duration_sec", 0) or 0)
                    )
                except (TypeError, ValueError):
                    continue
                if end > max_end:
                    max_end = end
        if tl_dur > 0 and max_end > 0:
            return max(tl_dur, max_end)
        return tl_dur if tl_dur > 0 else max_end

    @staticmethod
    def _extract_style_bible_bg_color(timeline: Any) -> str | None:
        """从 StyleBible 底色/背景规格提取 FFmpeg 画布主色（含渐变首色/纹理基底）。"""
        meta = getattr(timeline, "metadata", None) or {}
        if not isinstance(meta, dict):
            return None
        style_bible = meta.get("style_bible")
        if hasattr(style_bible, "model_dump"):
            try:
                style_bible = style_bible.model_dump(mode="json")
            except Exception:  # noqa: BLE001
                style_bible = None
        if isinstance(style_bible, dict):
            candidates: list[Any] = []
            palette = style_bible.get("palette")
            if isinstance(palette, dict):
                candidates.extend([
                    palette.get("background"),
                    palette.get("bg"),
                    palette.get("background_color"),
                    palette.get("surface"),
                ])
            bg_spec = style_bible.get("background")
            if isinstance(bg_spec, str):
                candidates.append(bg_spec)
            elif isinstance(bg_spec, dict):
                candidates.extend([
                    bg_spec.get("color"),
                    bg_spec.get("background"),
                    bg_spec.get("base"),
                ])
                gradient = bg_spec.get("gradient")
                if isinstance(gradient, (list, tuple)) and gradient:
                    candidates.append(gradient[0])
            candidates.extend([
                style_bible.get("background_color"),
                style_bible.get("bg_color"),
            ])
            for cand in candidates:
                color = _normalize_ffmpeg_color(cand)
                if color:
                    return color
        for key in ("background_color", "bg_color", "background"):
            val = meta.get(key)
            if isinstance(val, dict):
                gradient = val.get("gradient")
                val = val.get("color") or val.get("background") or (
                    gradient[0] if isinstance(gradient, (list, tuple)) and gradient else None
                )
            color = _normalize_ffmpeg_color(val)
            if color:
                return color
        return None

    @staticmethod
    def _resolve_pure_animation_bg_color(
        timeline: Any, hf_ov_local: list[dict[str, Any]] | None = None,
    ) -> str:
        """纯动画底层画布颜色：StyleBible 底色/渐变基底 → bg_anim mg_def → 安全默认色。"""
        style_bible_color = RenderService._extract_style_bible_bg_color(timeline)
        if style_bible_color:
            return style_bible_color
        for entry in hf_ov_local or []:
            if not isinstance(entry, dict):
                continue
            layer = str(entry.get("layer") or "").strip().lower()
            if layer != "bg_anim":
                continue
            color = _mg_def_background_color(entry.get("mg_def"))
            if color:
                return color
        return "0x1a1a2e"

    def _generate_fallback(self, dur, width, height, fps, idx, color: str | None = None):
        out = str(self._work_dir / f"fallback_{idx}.{_current_ext()}")
        encoder = _current_encoder()
        preset = _current_preset()
        col = _normalize_ffmpeg_color(color) or "0x1a1a2e"
        try:
            # 超时按时长缩放：长片段（如 113s）色块编码超过固定 30s 会被误杀
            timeout = 60 + int(dur) * 6
            self._run_ff(["ffmpeg", "-y", "-loglevel", "error", "-f", "lavfi", "-i",
                           f"color=c={col}:s={width}x{height}:r={_ffmpeg_fps(fps)}:d={_fmt_sec(float(dur))}",
                           *_encoder_stage_args(encoder, preset),
                           *video_rate_args(encoder, _current_bitrate()),
                           *_delivery_extra_args(encoder),
                           "-r", _ffmpeg_fps(fps), out],
                          capture_output=True, text=False, timeout=timeout)
            return out if _is_valid_video(out) else None
        except Exception:
            return None

    # ── 拼接 ──────────────────────────────────────

    @staticmethod
    def _concat_copy_enabled() -> bool:
        """无转场时的无损拼接开关（`CLIPWRIGHT_CONCAT_COPY=0` 可关闭）。"""
        return (os.environ.get("CLIPWRIGHT_CONCAT_COPY") or "1").strip().lower() not in (
            "0", "false", "off", "no",
        )

    @staticmethod
    def _video_signature(path: str) -> tuple | None:
        """片段视频流指纹（codec / pix_fmt / WxH / fps / SAR）；探测失败返回 None。

        concat demuxer 要求所有输入的视频流参数完全一致，否则 `-c copy` 拼接会产出
        花屏或直接失败——因此拼接前必须逐个比对指纹。
        """
        try:
            r = subprocess.run(
                ["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
                 "stream=codec_name,pix_fmt,width,height,avg_frame_rate,sample_aspect_ratio",
                 "-of", "json", path],
                capture_output=True, text=True, timeout=15,
            )
            if r.returncode != 0:
                return None
            streams = (json.loads(r.stdout) or {}).get("streams") or []
            if not streams:
                return None
            s = streams[0]
            return (
                s.get("codec_name"), s.get("pix_fmt"), s.get("width"), s.get("height"),
                s.get("avg_frame_rate"), s.get("sample_aspect_ratio") or "1:1",
            )
        except Exception:
            return None

    def _try_concat_copy(self, paths: list[str]) -> str | None:
        """V1 规则 2：concat demuxer + `-c copy` 无损拼接，避免二次编码。

        裁剪阶段已把每个片段编码成**最终**参数（分辨率/fps/编码器/pix_fmt/SAR 统一），
        因此无转场时可以直接流拷贝拼接：成片少一代编码损失，且省掉一次全片重编码。
        任一环节不满足（参数不一致 / copy 失败 / 开关关闭）返回 None，
        调用方回退既有的 filter 拼接，行为不退化。
        """
        if len(paths) < 2 or not self._concat_copy_enabled():
            return None
        sigs = [self._video_signature(p) for p in paths]
        if any(s is None for s in sigs) or len(set(sigs)) != 1:
            self._final_ffmpeg_log.append("concat: 片段参数不一致，回退 filter 拼接")
            return None

        def _esc(p: str) -> str:
            # 必须用**绝对路径**：ffconcat 的相对路径按列表文件所在目录解析，
            # 而 trim 片段路径是相对 CWD 的（_cache/tmp/trim_cache/...）→ 会找不到文件。
            # 同时统一成正斜杠并用单引号包裹（ffconcat 语法，内部单引号写成 '\''）。
            return "'" + Path(p).resolve().as_posix().replace("'", "'\\''") + "'"

        list_path = self._work_dir / "concat_list.txt"
        try:
            list_path.write_text(
                "".join(f"file {_esc(p)}\n" for p in paths), encoding="utf-8",
            )
            out = self._work_dir / f"concat_copy.{_current_ext()}"
            r = self._run_ff(
                ["ffmpeg", "-y", "-loglevel", "error", "-f", "concat", "-safe", "0",
                 "-i", str(list_path), "-c", "copy", str(out)],
                capture_output=True, text=False, timeout=600,
            )
            if r.returncode == 0 and _is_valid_video(str(out), require_streams=True):
                self._final_ffmpeg_log.append(
                    f"concat: {len(paths)} 段无损拼接（-c copy）")
                return str(out)
            self._final_ffmpeg_log.append(
                "concat: copy 拼接失败，回退 filter 拼接（"
                f"{_sanitize_ffmpeg_error(getattr(r, 'stderr', b''))[:120]}）")
            return None
        except Exception as e:
            self._final_ffmpeg_log.append(f"concat: copy 拼接异常，回退 filter 拼接（{e}）")
            return None

    async def _concat_segments(self, trimmed, segments, fps, bitrate, encoder, preset, progress_callback,
                               width: int = 1920, height: int = 1080):
        if not trimmed:
            return ""
        # start_sec 空洞黑帧填充——旧实现背靠背拼接，任何空洞之后的画面
        # 整体左移，而字幕/MG/音频按绝对时间定位 → 字幕盖错画面、A/V 错位
        filled: list[str] = []
        filled_segments: list[dict] = []
        gap_idx = 0
        for src_idx, seg in _plan_gap_filled_segments(segments):
            if src_idx is None:
                gap_dur = float(seg.get("duration_sec", 0) or 0)
                black = self._generate_fallback(gap_dur, width, height, fps, f"gap{gap_idx}")
                if black:
                    filled.append(black)
                    filled_segments.append(seg)
                    self._final_ffmpeg_log.append(f"gap fill: {gap_dur:.2f}s 空洞黑帧填充")
            else:
                filled.append(trimmed[src_idx])
                filled_segments.append(seg)
                gap_idx += 1
        if len(filled) != len(trimmed):
            trimmed = filled
            segments = filled_segments
        if progress_callback:
            await progress_callback("concat", 55, f"拼接 {len(trimmed)} 个片段")

        if len(trimmed) == 1:
            f = str(self._work_dir / f"concat.{_current_ext()}"); shutil.copy2(trimmed[0], f); return f
        has_trans = _has_active_xfade(segments)
        if not has_trans:
            # V1 规则 2：无转场 → 优先无损流拷贝拼接（省一代编码 + 一次全片重编码）；
            # 参数不一致或失败自动落到下面的 filter 拼接
            copied = await asyncio.to_thread(self._try_concat_copy, list(trimmed))
            if copied:
                if progress_callback:
                    await progress_callback("concat", 58, f"无损拼接 {len(trimmed)} 个片段（-c copy）")
                return copied
        if len(trimmed) == 2:
            # 修复：两片段时间线的转场此前被硬切短路
            if has_trans and await asyncio.to_thread(_ffmpeg_supports_xfade):
                return await self._concat_xfade_parallel(trimmed, segments, fps, bitrate, encoder, preset)
            return await self._ff_concat(self._run_concat, trimmed[0], trimmed[1], fps, bitrate, encoder, preset)

        if has_trans and await asyncio.to_thread(_ffmpeg_supports_xfade):
            # Phase 3.2: 分治并行拼接（替代 O(N) 串行全片重编）
            return await self._concat_xfade_parallel(trimmed, segments, fps, bitrate, encoder, preset)
        return await self._ff_concat(self._run_concat_all, trimmed, fps, bitrate, encoder, preset)

    def _run_concat(self, a, b, fps, bitrate, encoder, preset, out_name="concat.{ext}"):
        out_name = out_name.format(ext=_composition_ext())
        out = Path(a).parent / out_name
        self._run_ff(["ffmpeg", "-y", "-loglevel", "error", *(_composition_hwaccel(encoder)), "-i", a, "-i", b,
                       "-filter_complex", "[0:v]setsar=1[a];[1:v]setsar=1[b];[a][b]concat=n=2:v=1:a=0[v]",
                       "-map", "[v]", *_composition_output_args(encoder, preset, bitrate), "-r", _ffmpeg_fps(fps), str(out)],
                      capture_output=True, text=False, timeout=3600)
        if _is_valid_video(out, require_streams=True):
            return str(out)
        self._final_ffmpeg_log.append(f"concat({Path(a).name}+{Path(b).name}): 输出无效，丢弃 {Path(b).name}")
        return a

    def _xfade_pair(self, left, right, tt, td, fps, bitrate, encoder, preset, out_name):
        """单次 xfade 合成（Phase 3.2：可并行）；输出无效时回退右片段。

        注意：调用方传进来的 out_name 形如 ``xr1_ab12cd.{ext}``，必须像
        ``_run_concat`` 一样先 ``.format(ext=…)``——否则输出文件名带字面量 ``{ext}``，
        ffmpeg 无法从 ``.{ext}`` 推断 muxer（"Error initializing the muxer"）→ 每次都
        静默降级硬切拼接，转场从未进入成片（连带使转场漂移校正把字幕/音频错误前移）。
        """
        out_name = str(out_name).format(ext=_composition_ext())
        acc = _get_actual_duration(left)
        off = max(0, acc - td)
        out = str(self._work_dir / out_name)
        self._run_ff(["ffmpeg", "-y", "-loglevel", "error", *(_composition_hwaccel(encoder)), "-i", left, "-i", right,
                       "-filter_complex",
                       f"[0:v]setsar=1[a];[1:v]setsar=1[b];[a][b]xfade=transition={tt}:duration={td}:offset={off}[v]",
                       "-map", "[v]", *_composition_output_args(encoder, preset, bitrate), "-r", _ffmpeg_fps(fps), out],
                      capture_output=True, text=False, timeout=3600)
        if _is_valid_video(out, require_streams=True):
            return out
        self._final_ffmpeg_log.append(f"xfade({Path(left).name}×{Path(right).name}): 输出无效，降级硬切拼接")
        fallback = self._run_concat(left, right, fps, bitrate, encoder, preset,
                                    out_name=f"xc_{uuid.uuid4().hex[:6]}.{{ext}}")
        if _is_valid_video(fallback, require_streams=True) and fallback != left:
            return fallback
        self._final_ffmpeg_log.append(f"xfade({Path(left).name}×{Path(right).name}): 硬切降级仍失败，保留右片段")
        return right

    async def _concat_xfade_parallel(self, trimmed, segments, fps, bitrate, encoder, preset):
        """Phase 3.2: 分治并行拼接 — 每轮两两 xfade（asyncio.gather 并行投递线程池），
        把 O(N) 串行全片重编降为 O(log N) 轮（每轮并行），10 段转场拼接的等效
        全片重编码次数从 ~4.5 次降到 ~2.4 次。

        过渡名/时长白名单校验与旧串行路径一致（P0-3 注入防护不退化）。
        """
        from clipwright.animation.xfade_map import XFADE_VALUES

        items: list[dict] = []
        for i, p in enumerate(trimmed):
            tt_raw = segments[i].get("transition_in", "fade") if i < len(segments) else "fade"
            tt_norm = str(tt_raw or "").strip().lower()
            # 精确集合校验——原 regex 形状校验放行任意合法形状名（如 LLM
            # 语义名 crossfade/zoom_in），ffmpeg EINVAL 后 _xfade_pair 静默回退
            # 硬切，LLM 转场决策从未生效；非法名降级 fade 并记录
            if tt_norm in _NO_XFADE_TRANSITIONS:
                tt = "fade"
            elif str(tt_raw) in XFADE_VALUES:
                tt = str(tt_raw)
            else:
                self._final_ffmpeg_log.append(f"transition({str(tt_raw)[:40]!r}) 不在 xfade 白名单，降级 fade")
                tt = "fade"
            if tt_norm in _NO_XFADE_TRANSITIONS:
                td = 0.0
            else:
                td = _segment_xfade_duration_sec(segments[i]) if i < len(segments) else 0.4
            items.append({
                "path": p,
                "acc": _get_actual_duration(p),
                "tt": tt,
                "td": max(0.0, min(td, 60.0)),
            })

        round_no = 0
        while len(items) > 1:
            round_no += 1
            pairs = [(items[j], items[j + 1]) for j in range(0, len(items) - 1, 2)]
            odd = items[-1] if len(items) % 2 == 1 else None

            async def _merge(pair: tuple[dict, dict]) -> dict:
                left, right = pair
                # td<0.2 视为无转场；转场时长不得超过左块时长（否则 offset 归 0
                # → xfade EINVAL → 旧实现丢整个左块）
                if right["td"] < 0.2 or right["td"] >= left["acc"]:
                    out = await self._ff_concat(
                        self._run_concat, left["path"], right["path"], fps, bitrate,
                        encoder, preset, f"cc{round_no}_{uuid.uuid4().hex[:6]}.{{ext}}")
                    if _is_valid_video(out, require_streams=True):
                        return {"path": out, "acc": left["acc"] + right["acc"],
                                "tt": left["tt"], "td": left["td"]}
                    self._final_ffmpeg_log.append(
                        f"concat({Path(left['path']).name}+{Path(right['path']).name}): 硬切失败，保留右块")
                    return right
                out = await self._ff_concat(
                    self._xfade_pair, left["path"], right["path"], right["tt"], right["td"],
                    fps, bitrate, encoder, preset, f"xr{round_no}_{uuid.uuid4().hex[:6]}.{{ext}}",
                )
                return {
                    "path": out,
                    "acc": left["acc"] + right["acc"] - right["td"],
                    "tt": left["tt"],
                    "td": left["td"],
                }

            merged = await asyncio.gather(*(_merge(p) for p in pairs))
            items = list(merged) + ([odd] if odd else [])

        final = str(self._work_dir / f"concat.{_composition_ext()}")
        if _is_valid_video(items[0]["path"], require_streams=True):
            shutil.copy2(items[0]["path"], final)
            return final
        self._final_ffmpeg_log.append("xfade 分治拼接最终产物无效，仅保留首片段（后续内容缺失）")
        return trimmed[0]

    def _run_concat_all(self, clips, fps, bitrate, encoder, preset):
        out = Path(clips[0]).parent / f"concat.{_composition_ext()}"
        inputs = sum([["-i", f] for f in clips], [])
        n = len(clips)
        # 每个输入先 setsar=1 归一化，保证 concat 输入参数一致（含旧缓存里 SAR 未归一化的片段）
        flt = "".join(f"[{i}:v]setsar=1[v{i}];" for i in range(n)) + "".join(f"[v{i}]" for i in range(n)) + f"concat=n={n}:v=1:a=0[v]"
        timeout = 120 + n * 60  # 120s base + 60s per segment
        self._run_ff(["ffmpeg", "-y", "-loglevel", "error", *(_composition_hwaccel(encoder)), *inputs,
                       "-filter_complex", flt, "-map", "[v]",
                       *_composition_output_args(encoder, preset, bitrate), "-r", _ffmpeg_fps(fps), str(out)],
                      capture_output=True, text=False, timeout=timeout)
        if _is_valid_video(out, require_streams=True):
            return str(out)
        # 修复：旧实现失败只返回最后一个片段（其余全部丢失）。降级两两串接，
        # 尽可能保留已成功拼接的部分，并逐段记录丢失
        self._final_ffmpeg_log.append(f"concat_all({n} 段) 输出无效，降级两两串接")
        acc = clips[0]
        for idx, nxt in enumerate(clips[1:], start=1):
            merged = self._run_concat(acc, nxt, fps, bitrate, encoder, preset,
                                      out_name=f"cc_all_{idx}_{uuid.uuid4().hex[:6]}.{{ext}}")
            if _is_valid_video(merged, require_streams=True):
                acc = merged
            else:
                self._final_ffmpeg_log.append(f"concat 降级：第 {idx + 1} 段未能并入（该段内容缺失）")
        return acc

    # ── M2: concat + text 合并 ────────────────────

    async def _encode_composition(self, video, encoder, preset, bitrate):
        out = str(self._work_dir / f"composed.{_current_ext()}")
        result = await self._ff([
            "ffmpeg", "-y", "-loglevel", "error", "-i", video,
            "-map", "0:v:0", "-map", "0:a?", *_encoder_stage_args(encoder, preset),
            *video_rate_args(encoder, bitrate), *_delivery_extra_args(encoder), "-c:a", "copy", out,
        ], capture_output=True, text=False, timeout=3600)
        if result.returncode == 0 and _is_valid_video(out, require_streams=True):
            return out
        self._final_ffmpeg_log.append(f"成片编码失败：{_sanitize_ffmpeg_error(result.stderr)}")
        return None

    async def _compose_video_stages(self, video, text_overlays, hf_ov_local, overlay_segments,
                                    encoder, preset, width, height, fps, progress_callback=None,
                                    subtitle_burn_spec: Optional[dict[str, Any]] = None):
        """视频合成阶段的**固定顺序**（唯一入口，防止顺序被改回去）。

        1. 图解 + MG 动画（HyperFrames）
        2. 画中画
        3. 文本/字幕与章节叠层（**最后**）

        依据 browser-use/video-use 的硬规则 1：「字幕/文字必须在所有 overlay 之后」——
        否则 overlay 会盖住字幕（静默失败：成片里字幕被动画遮住且无任何日志）。
        对应测试：`tests/clipwright/test_render_stage_order.py`。
        """
        _has_hf_diagram_or_text = any(
            o.get("renderer") == "hyperframes" or o.get("diagram_params")
            for o in (text_overlays or [])
        )
        if video and (hf_ov_local or (_has_hf_diagram_or_text and await self._hyperframes_available_async())):
            video = await self._apply_all_hyperframes(video, text_overlays, hf_ov_local,
                                                      width, height, fps, progress_callback)
        if video and overlay_segments:
            if progress_callback:
                await progress_callback("pip", 94, f"合成 {len(overlay_segments)} 个画中画")
            video = await self._apply_overlays_safe(video, overlay_segments, width, height)
        if video and text_overlays:
            # progress_base=95：文本最后执行，95 → 97 封顶，后接音频(98)/完成(99,100)
            video = await self._apply_text_concat(video, text_overlays, encoder, preset,
                                                  progress_callback, width=width, height=height,
                                                  progress_base=95.0)
        if video and subtitle_burn_spec:
            video = await self._apply_production_subtitles_and_chapters(
                video, subtitle_burn_spec, encoder, preset,
                width=width, height=height, progress_callback=progress_callback,
            )
        return video

    async def _apply_production_subtitles_and_chapters(
        self,
        video: str,
        spec: dict[str, Any],
        encoder: str,
        preset: str,
        *,
        width: int = 1920,
        height: int = 1080,
        progress_callback=None,
    ) -> str:
        """通过语义能力 `subtitle_style` 烧录完整生产字幕（双语/关键词/逐字/位置偏移/章节标签）与章节过渡卡。"""
        segs = list(spec.get("segments") or [])
        sub_cfg = dict(spec.get("subtitle_config") or {})
        chap_cfg = dict(spec.get("chapter_config") or {})

        res = await resolve_subtitle_burn_style(
            segs,
            subtitle_config=sub_cfg,
            chapter_config=chap_cfg,
            play_res_x=int(width),
            play_res_y=int(height),
        )
        ass_content = str(res.get("ass_content") or "")

        # 章节过渡卡（chapter_card_enabled == True 且 chapters 非空）
        if chap_cfg.get("chapter_card_enabled") and chap_cfg.get("chapters"):
            ass_content = inject_chapter_cards_into_ass(
                ass_content,
                chap_cfg.get("chapters") or [],
                play_res_x=int(width),
                play_res_y=int(height),
                font_family=str(sub_cfg.get("font_family") or "Noto Sans SC"),
            )

        if not ass_content.strip():
            self._record_overlay_error("生产字幕与章节未生成烧录内容")
            return video

        ass_path = self._work_dir / "production_subtitles.ass"
        ass_path.write_text(ass_content, encoding="utf-8")
        try:
            ass_arg = ass_path.resolve().relative_to(Path.cwd().resolve()).as_posix()
            if " " in ass_arg:
                ass_arg = f"'{ass_arg}'"
        except ValueError:
            _abs = ass_path.resolve().as_posix().replace(":", r"\:")
            ass_arg = f"'{_abs}'"

        out = str(self._work_dir / f"prod_sub.{_composition_ext()}")
        if progress_callback:
            await progress_callback("text", 96.5, "烧录生产字幕与章节叠层")
        cmd = [
            "ffmpeg", "-y", "-loglevel", "error", *(_composition_hwaccel(encoder)), "-i", video,
            "-vf", f"ass={ass_arg}",
            *_composition_output_args(encoder, preset, _current_bitrate()),
            "-c:a", "copy", out,
        ]
        r = await self._ff(cmd, capture_output=True, text=False, timeout=1800)
        if r.returncode == 0 and _is_valid_video(out, require_streams=True):
            return out
        err_tail = _sanitize_ffmpeg_error(getattr(r, "stderr", b""))
        self._record_overlay_error(f"生产字幕与章节烧录失败: {err_tail[:200]}")
        return video

    async def _apply_text_concat(self, video, overlays, encoder, preset, progress_callback=None,
                                 width=1920, height=1080, progress_base=None):
        """将文字叠加层烧录到视频（单次 re-encode）。

        默认走 ASS 路径（``-vf ass=<path>``）：全部 14 个样式字段真实生效。
        ``settings.caption_renderer == "drawtext"`` 时回退到旧 drawtext 滤镜链。

        progress_base: 进度基准（合成顺序调整后文本最后执行 → 传 97.5 保持单调不减）；
        None 时沿用历史语义（60→70），供既有调用方与测试保持零变化。
        """
        if _caption_renderer() == "drawtext":
            return await self._apply_text_concat_drawtext(video, overlays, encoder, preset,
                                                          progress_callback, width=width, height=height,
                                                          progress_base=progress_base)
        return await self._apply_text_ass(video, overlays, encoder, preset, progress_callback,
                                          width=width, height=height, progress_base=progress_base)

    @staticmethod
    def _text_progress_pct(base: float | None, done: int, total: int) -> float:
        """文本阶段的进度百分比。

        - ``base=None``：历史语义 60→70（既有调用方/测试零变化）；
        - 指定 base：从 base 线性推进到 **97.0** 封顶——文本在合成顺序里排最后，
          后接音频(98)/完成(99,100)，封顶保证全链路单调不减（AGENTS.md Bug4）。
        """
        ratio = min(done / max(total, 1), 1.0)
        if base is None:
            return 60 + ratio * 10
        start = min(float(base), 97.0)
        return min(97.0, start + ratio * max(0.5, 97.0 - start))

    async def _apply_text_ass(self, video, overlays, encoder, preset, progress_callback=None,
                              width=1920, height=1080, progress_base=None):
        """ASS 路径：全部文字 overlay → 单个 .ass 文件 + ``-vf ass=<relpath>``。

        字幕起止裁剪到成片实际时长（Bug：``_concat_xfade`` 的转场会缩短成片，
        Dialogue end 若超出实际时长，libass 直接不渲染 → 最后几秒字幕消失）。
        写文件用相对路径（ffmpeg 从 CWD=仓库根运行，同 ``_fonts/`` 哲学，
        规避 Windows 盘符冒号被 filter 解析器截断）。
        """
        from dataclasses import replace
        from clipwright.tool.design import TextStyle, color_to_ass, ass_time
        try:
            actual_dur = await asyncio.to_thread(_get_actual_duration, str(video))
        except Exception:
            actual_dur = 0

        dialogues: list[str] = []
        style_defs: list[tuple[str, TextStyle]] = []
        style_index: dict[tuple, str] = {}

        def _style_name(ts) -> str:
            key = (
                ts.font, ts.font_size, ts.font_color, ts.font_weight, ts.font_italic,
                ts.stroke_width, ts.stroke_color, ts.shadow_x, ts.shadow_y,
                ts.shadow_blur, ts.shadow_color, ts.glow_color, ts.glow_width,
                ts.box, ts.box_color, ts.box_border, ts.position, ts.offset_y,
                ts.letter_spacing,
            )
            name = style_index.get(key)
            if name is None:
                name = f"T{len(style_defs)}"
                style_index[key] = name
                style_defs.append((name, ts))
            return name

        def _cw(ch: str, font_size: float) -> int:
            if ord(ch) > 0x2E80:
                return int(font_size)
            if ch == " ":
                return int(font_size * 0.3)
            return int(font_size * 0.6)

        def _box_event(ts, text: str, style_name: str, start: float, end: float,
                       x: float, y: float, w: float) -> str:
            """ASS 矢量底板：圆角 + 内边距，替代 BorderStyle=3 的方角近似。"""
            pad_x = max(0.0, float(getattr(ts, "box_padding_x", 18) or 18))
            pad_y = max(0.0, float(getattr(ts, "box_padding_y", 8) or 8))
            r = max(0.0, min(float(getattr(ts, "box_radius", 6) or 6),
                             (w + pad_x * 2) / 2, (ts.font_size + pad_y * 2) / 2))
            bx, by = x - pad_x, y - pad_y
            bw, bh = w + pad_x * 2, ts.font_size + pad_y * 2
            if r <= 0:
                path = f"m {bx:.1f} {by:.1f} l {bx+bw:.1f} {by:.1f} l {bx+bw:.1f} {by+bh:.1f} l {bx:.1f} {by+bh:.1f}"
            else:
                path = (
                    f"m {bx+r:.1f} {by:.1f} l {bx+bw-r:.1f} {by:.1f} "
                    f"b {bx+bw-r:.1f} {by:.1f} {bx+bw:.1f} {by+r:.1f} {bx+bw:.1f} {by+r:.1f} "
                    f"l {bx+bw:.1f} {by+bh-r:.1f} "
                    f"b {bx+bw:.1f} {by+bh-r:.1f} {bx+bw-r:.1f} {by+bh:.1f} {bx+bw-r:.1f} {by+bh:.1f} "
                    f"l {bx+r:.1f} {by+bh:.1f} "
                    f"b {bx+r:.1f} {by+bh:.1f} {bx:.1f} {by+bh-r:.1f} {bx:.1f} {by+bh-r:.1f} "
                    f"l {bx:.1f} {by+r:.1f} "
                    f"b {bx:.1f} {by+r:.1f} {bx+r:.1f} {by:.1f} {bx+r:.1f} {by:.1f}"
                )
            color = color_to_ass(ts.box_color)
            return (f"Dialogue: 0,{ass_time(start)},{ass_time(end)},{style_name},,,"
                    f"0,0,0,,{{\\an7\\pos(0,0)\\p1\\1c{color}\\bord0\\shad0}}{path}{{\\p0}}")

        import re as _re

        def _tokens(text: str, word_mode: bool) -> list[str]:
            if not word_mode:
                return list(text)
            # 中文按字、英文/数字按词、标点单独成 token（ASS 逐词即可）
            return _re.findall(r"[\u4e00-\u9fff]|[A-Za-z0-9_]+|[^\w\s]", text)

        for ov in overlays:
            if ov.get("renderer") == "hyperframes" or ov.get("diagram_params"):
                continue
            raw_text = ov.get("text") or ""
            if not raw_text.strip():
                continue
            start = float(ov.get("start_sec", 0) or 0)
            dur = float(ov.get("duration_sec", 3) or 3)
            end = min(start + dur, actual_dur) if actual_dur > 0 else start + dur
            end = max(end, start)
            style_d = ov.get("style") or {}
            if style_d:
                if "font" not in style_d and ov.get("font"):
                    style_d = {**style_d, "font": ov.get("font")}
                ts = TextStyle.from_dict(style_d)
            else:
                ts = TextStyle(
                    font_size=ov.get("font_size", 48),
                    font_color=ov.get("font_color", "#ffffff"),
                    font=ov.get("font", ""),
                    stroke_width=ov.get("stroke_width", 0),
                    position=ov.get("position", "bottom"),
                    offset_y=ov.get("offset_y", 0),
                )
            box_ts = ts if bool(getattr(ts, "box", False)) else None
            if box_ts is not None:
                # 方框由 _box_event 矢量绘制；文字样式本身不能再用 BorderStyle=3，
                # 否则会叠加一个方角底框。
                ts = replace(ts, box=False)
            style_name = _style_name(ts)
            anim = str(ov.get("anim_type") or "")
            motion = dict(ov.get("motion") or {})
            motion_type = str(motion.get("type") or anim or "").lower()
            is_caption = str(ov.get("category") or "") == "caption"

            total_w = sum(_cw(ch, ts.font_size) for ch in raw_text)
            center_x = (int(width) - total_w) / 2 + float(ts.offset_x or 0)
            center_y = int(height) / 2 + float(ts.offset_y or 0)
            if str(ts.position or "center") == "top":
                center_y = ts.font_size + 20 + float(ts.offset_y or 0)
            elif str(ts.position or "center") == "bottom":
                center_y = int(height) - ts.font_size - 20 - float(ts.offset_y or 0)

            if not is_caption and box_ts is not None:
                dialogues.append(_box_event(
                    box_ts, raw_text, style_name, start, end,
                    center_x, center_y - ts.font_size / 2, total_w,
                ))

            # 旧时间线只读：engine 不再实现任何 motion。旧 clip 的
            # typewriter/slide/scale/highlight 等动效退化为静态 ASS 文字，
            # 只保留淡入淡出；新文字必须走 MG HTML 插件路径。
            if not is_caption and motion_type:
                try:
                    self._final_ffmpeg_log.append(
                        f"legacy_text_static: {ov.get('clip_id') or ''} "
                        f"motion={motion_type} 已按只读静态文字处理")
                except Exception:
                    pass

            chunks = _split_long_text(raw_text)
            if not chunks:
                continue
            total_chars = sum(len(c) for c in chunks) or 1
            cursor = start
            for chunk in chunks:
                w = (end - start) * len(chunk) / total_chars
                extra = "" if is_caption else r"\fad(200,200)"
                dialogues.append(ts.build_ass_dialogue(
                    chunk, cursor, min(cursor + w, end),
                    style_name=style_name, extra_tags=extra, layer=1,
                ))
                cursor += w
        if not dialogues:
            return video

        if progress_callback:
            await progress_callback("text", self._text_progress_pct(progress_base, 0, len(dialogues)),
                                    f"烧录 {len(dialogues)} 条字幕/文字")

        # libass reads the dialogue file directly. A single pass also preserves
        # layer ordering when dialogues from different batches overlap.
        batch_size = len(dialogues)
        current = video
        for bi in range(0, len(dialogues), batch_size):
            batch = dialogues[bi:bi + batch_size]
            ass_path = self._work_dir / f"subs_{bi}.ass"
            _first_name, _first_ts = style_defs[0]
            header = _first_ts.build_ass_style(
                int(width), int(height), style_name=_first_name, include_header=True)
            for _name, _ts in style_defs[1:]:
                header += "\n" + _ts.build_ass_style(
                    int(width), int(height), style_name=_name, include_header=False)
            body = ("[Events]\n"
                    "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n"
                    + "\n".join(batch) + "\n")
            ass_path.write_text(header + "\n\n" + body, encoding="utf-8")
            try:
                ass_arg = ass_path.resolve().relative_to(Path.cwd().resolve()).as_posix()
                if " " in ass_arg:
                    ass_arg = f"'{ass_arg}'"
            except ValueError:
                # work_dir 在仓库外/跨盘符（如系统临时目录）：旧实现退化为裸文件名，
                # ffmpeg 以 CWD 解析 → 找不到文件 → 整批字幕静默不入片（本机 e2e 冒烟
                # 用的正是临时 work_dir，字幕长期静默缺失）。
                # 绝对路径必须「转义盘符冒号 + 单引号包裹」：裸 `ass=C:/x.ass` 会被
                # filtergraph 以 `:` 切分，报 `Unable to parse "original_size" option`
                # （本机 ffmpeg 实测：'C\:/…' 引号形式 rc=0，其余 3 种形式全部失败）。
                _abs = ass_path.resolve().as_posix().replace(":", r"\:")
                ass_arg = f"'{_abs}'"
            out = str(self._work_dir / f"txt_{bi}.{_composition_ext()}")
            cmd = ["ffmpeg", "-y", "-loglevel", "error", *(_composition_hwaccel(encoder)), "-i", current,
                   "-vf", f"ass={ass_arg}",
                   *_composition_output_args(encoder, preset, _current_bitrate()),
                   "-c:a", "copy", out]
            r = await self._ff(cmd, capture_output=True, text=False, timeout=1800)
            if r.returncode == 0 and _is_valid_video(out, require_streams=True):
                current = out
            else:
                # 修复：烧录失败原先静默通过 → 成片零字幕交付且无任何日志
                err_tail = _sanitize_ffmpeg_error(getattr(r, "stderr", b""))
                self._record_overlay_error(f"字幕烧录批次 {bi} 失败: {err_tail[:200]}")
            if progress_callback:
                done = bi + len(batch)
                pct = self._text_progress_pct(progress_base, done, len(dialogues))
                await progress_callback("text", pct, f"烧录 {done}/{len(dialogues)} 条字幕")
        return current

    async def _apply_text_concat_drawtext(self, video, overlays, encoder, preset, progress_callback=None,
                                          width=1920, height=1080, progress_base=None):
        """将 drawtext filter 叠加到视频（单次 re-encode）。旧路径，仅 fallback 使用。"""
        from clipwright.tool.design import TextStyle
        filters = []
        for ov in overlays:
            if ov.get("renderer") == "hyperframes" or ov.get("diagram_params"):
                continue
            f = self._build_drawtext_filter(ov, width=width, height=height)
            if f:
                filters.append(f)
        if not filters:
            return video

        if progress_callback:
            await progress_callback("text", self._text_progress_pct(progress_base, 0, len(filters)),
                                    f"烧录 {len(filters)} 条字幕/文字")

        # 分批，每批内所有 filter 以逗号连接，单次 FFmpeg 调用。
        # 长视频（数百秒）单趟重编码就需 5-15 分钟：batch 放大到单批 + 超时放大。
        batch_size = 100
        current = video
        for bi in range(0, len(filters), batch_size):
            batch = filters[bi:bi + batch_size]
            out = str(self._work_dir / f"txt_{bi}.{_composition_ext()}")
            # 用 -vf 而非重新 -filter_complex，减少复杂度
            cmd = ["ffmpeg", "-y", "-loglevel", "error", *(_composition_hwaccel(encoder)), "-i", current,
                   "-vf", ",".join(batch),
                   *_composition_output_args(encoder, preset, _current_bitrate()),
                   "-c:a", "copy", out]
            r = await self._ff(cmd, capture_output=True, text=False, timeout=1800)
            if r.returncode == 0 and _is_valid_video(out, require_streams=True):
                current = out
            else:
                # 修复：烧录失败原先静默通过 → 成片零字幕交付且无任何日志
                err_tail = _sanitize_ffmpeg_error(getattr(r, "stderr", b""))
                self._record_overlay_error(f"字幕烧录批次 {bi} 失败: {err_tail[:200]}")
            if progress_callback:
                done = bi + len(batch)
                pct = self._text_progress_pct(progress_base, done, len(filters))
                await progress_callback("text", pct, f"烧录 {done}/{len(filters)} 条字幕")
        return current

    # ── S2: 单次 Hyperframes 批量 ──────────────────

    async def _check_animation_motion(self, pairs):
        """渲染后自检：动画 MOV 的动效多样性（PRD §5 像素级验收）。

        只写 warning / 计数，不阻断渲染：动画已经生成，这里的目标是让
        「看起来静止」的片段在日志与 RenderResult.warnings 里可见。
        """
        try:
            from clipwright.services import anim_motion_check

            rep = await asyncio.to_thread(anim_motion_check.check_overlays, pairs)
        except Exception:  # noqa: BLE001
            logger.warning("Render: 动画动效自检失败（忽略）", exc_info=True)
            return None
        self._motion_check = rep
        if rep and rep.get("failed"):
            for item in rep.get("failed_items") or []:
                self.warnings.append(
                    f"动画动效不足：@{item.get('start_sec')}s "
                    f"distinct={item.get('distinct_frames')}/{item.get('sampled_frames')}"
                    f"（ratio={item.get('distinct_ratio')}）"
                )
        return rep

    @staticmethod
    def _overlay_skips_scrim(meta: dict[str, Any] | None) -> bool:
        """纯动画 / 风格宪法托管层 / 背景层 / 转场强调层自带完整对比度设计，禁止烘黑底板。"""
        if not isinstance(meta, dict):
            return False
        if (
            meta.get("pure_animation")
            or meta.get("style_bible_locked")
            or meta.get("allow_opaque_background")
        ):
            return True
        layer = str(meta.get("layer") or "").strip().lower()
        if layer in ("bg_anim", "accent_anim"):
            return True
        mg_def = meta.get("mg_def")
        if isinstance(mg_def, dict):
            if str(mg_def.get("mode") or "").strip().lower() == "full_animation":
                return True
            if str(mg_def.get("layer") or "").strip().lower() in ("bg_anim", "accent_anim"):
                return True
            for el in mg_def.get("elements") or []:
                if isinstance(el, dict) and str(el.get("type") or "").strip().lower() == "bg":
                    return True
        return False

    async def _bake_scrims(
        self,
        video,
        pairs,
        progress_callback=None,
        *,
        overlays_meta: list[dict[str, Any] | None] | None = None,
    ):
        """给浅背景上的动画片段烘焙半透明底板（PRD §7.4 渲染期兜底）。

        判定：抽一帧算背景平均亮度，超过 `animation_scrim_light_threshold` 且前景并非深色、
        且不是纯动画/bg_anim/accent_anim 图层时才做；
        做法：把底板烧进动画 MOV（Python 逐帧合成，不改 ffmpeg 滤镜图）。
        任何失败都退回原 MOV——底板是体验优化，不能拖垮渲染。
        """
        from clipwright.services import anim_scrim

        cfg = anim_scrim.settings_of()
        if not cfg.get("enabled") or not pairs:
            return pairs
        out: list[tuple[str, float, float]] = []
        baked_count = 0
        for idx, (mov, start, dur) in enumerate(pairs):
            meta = (
                overlays_meta[idx]
                if overlays_meta is not None and idx < len(overlays_meta)
                else None
            )
            if self._overlay_skips_scrim(meta):
                out.append((mov, start, dur))
                continue
            try:
                need = await asyncio.to_thread(
                    anim_scrim.needs_dark_scrim,
                    video,
                    mov,
                    float(start),
                    float(cfg["light_threshold"]),
                )
            except Exception:  # noqa: BLE001
                need = False
            if need:
                target = str(Path(mov).with_name(f"{Path(mov).stem}_scrim.mov"))
                # 关键字传参：bake_scrim_into_mov 的 alpha/grow/blur 是 **keyword-only**
                # （`def bake_scrim_into_mov(src, out, *, alpha=..., grow=..., blur=...)`）。
                # 旧实现位置传参 → TypeError: takes 2 positional arguments but 5 were given，
                # 而这一层异常被外层吞掉，表现成「渲染 90% 后失败」且日志里没有任何原因
                # （E2E 2026-10-29 实测：整片渲染 100% 失败）。
                baked = await asyncio.to_thread(
                    anim_scrim.bake_scrim_into_mov, mov, target,
                    alpha=float(cfg["alpha"]),
                    grow=int(cfg["grow"]),
                    blur=float(cfg["blur"]),
                )
                if baked:
                    mov = baked
                    baked_count += 1
            out.append((mov, start, dur))
        if baked_count:
            logger.info("Render: %d/%d 个动画片段烘焙了底板（背景偏亮）", baked_count, len(pairs))
            if progress_callback:
                await progress_callback("mg", 96, f"底板兜底 {baked_count}/{len(pairs)}")
        return out

    async def _apply_all_hyperframes(self, video, text_overlays, hf_ov_local, width, height, fps,
                                     progress_callback=None):
        """将图解动画 + MG 动画合并到单次 Hyperframes 调用。

        Phase 1: MG HTML → MOV 有界并发渲染（信号量限制 Chrome 实例并发数）。
        Phase 2: 全部 MG MOV → 单次 filter_complex 链式 overlay（对比旧版 N 次
                 全片 re-encode）。进度回调保持单调不减：70 → 90 → 95 → 96。
        """
        from clipwright.animation.hyperframes_renderer import HyperframesRenderer
        overlays = [o for o in (text_overlays or [])
                    if o.get("renderer") == "hyperframes" or o.get("diagram_params")]

        # 多图层叠加链严格执行 z-order（bg_anim < main_anim < accent_anim < 文字/字幕），
        # 同层多 clip 保持时间起点与输入顺序稳定；即便调用方传入乱序列表也能归一。
        if hf_ov_local:
            def _hf_order_key(item: tuple[int, dict[str, Any]]) -> tuple[Any, ...]:
                idx, ov = item
                layer = ov.get("layer")
                rank = _overlay_layer_rank(layer) if layer else 1
                try:
                    t_idx = int(ov.get("_track_idx", 0) or 0)
                except (TypeError, ValueError):
                    t_idx = 0
                try:
                    start = float(ov.get("start_sec", 0) or 0)
                except (TypeError, ValueError):
                    start = 0.0
                return (rank, t_idx, start, idx)

            hf_ov_local = [
                ov for _, ov in sorted(enumerate(hf_ov_local), key=_hf_order_key)
            ]

        # MG HTML → MOV 并行渲染 (Phase 1: 有界信号量并发)
        if hf_ov_local:
            total = max(len(hf_ov_local), 1)
            if progress_callback:
                await progress_callback("mg", 70, f"渲染 {len(hf_ov_local)} 个 MG 动画")
            # Chrome 渲染是重资源操作：限制同时运行的实例数（默认 6，可用
            # material_concurrency 配置覆盖），避免 44 个 MG 一次性打爆内存。
            # 合并：pipeline_concurrency（远程线键名）优先，回退 material_concurrency。
            try:
                from clipwright.config import settings
                limit = max(1, int(getattr(settings, "pipeline_concurrency", None)
                                   or getattr(settings, "material_concurrency", 6) or 6))
            except Exception:
                limit = 6
            sem = asyncio.Semaphore(limit)
            completed = 0

            async def _render_one(mg_ov):
                nonlocal completed
                async with sem:
                    res = await self._render_mg_mov(mg_ov, width, height, fps)
                completed += 1
                if progress_callback:
                    pct = 70 + (completed / total) * 20  # 70 → 90 单调递增
                    await progress_callback("mg", pct, f"渲染 MG {completed}/{len(hf_ov_local)}")
                return res

            movs = await asyncio.gather(*(_render_one(m) for m in hf_ov_local),
                                        return_exceptions=True)
            # /M2: Phase 2 改单次 filter_complex 链式合成（N 个 MOV 只做 1 次
            # 全片重编，替代串行 N 次）；MOV>8 或命令行超限时由 chained 内部
            # 递归拆批；链式失败回退 per-MOV 逐个叠加。
            pair_rows = [
                (
                    (mov, float(mg.get("start_sec", 0) or 0), float(mg.get("duration_sec", 0) or 0)),
                    mg,
                )
                for mg, mov in zip(hf_ov_local, movs)
                if not isinstance(mov, BaseException) and mov and _is_valid_video(mov)
            ]
            pairs = [row[0] for row in pair_rows]
            pair_metas = [row[1] for row in pair_rows]
            if len(pairs) != len(hf_ov_local):
                self._record_overlay_error(f"{len(hf_ov_local) - len(pairs)} 个 MG 动画未生成可用画面")
            pairs = await self._bake_scrims(
                video, pairs, progress_callback, overlays_meta=pair_metas
            )
            await self._check_animation_motion(pairs)
            if pairs:
                if progress_callback:
                    await progress_callback("mg", 90, "链式叠加 MG 动画")
                video = await self._apply_mg_overlay_chained(
                    video, pairs, width, height, fps, progress_callback=progress_callback)
            if progress_callback:
                await progress_callback("mg", 92, "MG 叠加完成")

        if overlays and await self._hyperframes_available_async():
            if progress_callback:
                await progress_callback("mg", 93, "合成图解动画叠加层")
            # E2E 2026-10-28 修复：旧实现把全部 overlay 编成**一整张覆盖全片**的透明
            # MOV（702s×30fps=21060 帧 PNG ≈ 164GB 临时盘），hyperframes 直接拒渲
            # → 45~52 个图解动画整批丢失，而成片仍报 success。
            # 现在按时间簇分块：每簇只渲自己的时长（几秒），再按簇起点叠回去。
            # 用户 2026-10-28：**每个动画独立渲染**，再统一合并。
            # 每个 MOV 只有 2-6 秒（几十~一百多帧），彻底避开 hyperframes 的
            # "磁盘抓帧需要 164GB" 上限；合并仍走一次性链式 overlay。
            items = sorted(
                [o for o in overlays if float(o.get("duration_sec", 0) or 0) > 0],
                key=lambda o: float(o.get("start_sec", 0) or 0),
            )
            # 用户 2026-10-28：每次 `hyperframes render` 都会拉起浏览器——
            # 45 个动画 = 45 次弹窗。按「数量 ≤8 + 跨度 ≤45s」打包，次数降到个位数。
            batches = _batch_overlays(items, max_items=8, max_span=45.0)
            logger.info(
                "Render: 图解动画 %d 个 → %d 个批次渲染后合并（每批独立浏览器）",
                len(items), len(batches),
            )
            failed_frames = 0
            cluster_pairs: list[tuple[str, float, float]] = []
            for ci, (b_start, b_span, group) in enumerate(batches):
                if progress_callback:
                    await progress_callback(
                        "mg", 93, f"图解动画 {ci + 1}/{len(batches)}（{len(group)} 个）")
                batch_mov = str(self._work_dir / f"anim_{ci}.mov")
                shifted = [
                    {**ov,
                     "start_sec": max(0.0, float(ov.get("start_sec", 0) or 0) - b_start),
                     "duration_sec": float(ov.get("duration_sec", 3) or 3)}
                    for ov in group
                ]
                ok = await HyperframesRenderer.render_overlays(
                    shifted, batch_mov, width, height, fps)
                if not (ok and _is_valid_video(batch_mov)):
                    failed_frames += len(group)
                    continue
                cluster_pairs.append((batch_mov, b_start, b_span))
            if cluster_pairs:
                # 图解批次同样做底板兜底（浅背景时才烘焙）
                cluster_pairs = await self._bake_scrims(
                    video, cluster_pairs, progress_callback)
                # 一次性链式叠加（N 个簇只做 1 次全片重编），避免逐簇重编 N 次。
                video = await self._apply_mg_overlay_chained(
                    video, sorted(cluster_pairs, key=lambda x: x[1]),
                    width, height, fps, progress_callback=progress_callback,
                )
            if failed_frames:
                self._record_overlay_error(f"{failed_frames} 个图解动画未生成可用画面")
        return video

    async def _render_mg_mov(self, mg_ov: dict, width: int, height: int, fps: float) -> str | None:
        """(a)+(b) 单个 MG → 独立工作目录 → MOV（**先试 PIL 快路径，再回退常驻池/Chrome**）。

        P1-01: 核心逻辑抽到 HyperframesRenderer.render_mg_html_to_mov 供预览端点复用，
        本方法注入 _ff 保持既有追踪/并发治理语义。
        V3: `mg_def` 可用且全部特征都在快路径白名单内时，直接 PIL 逐帧 + ffmpeg 编码，
        省掉一次 headless Chrome 启动（实测 1280×720/120 帧：19.2s → 6.9s，2.8×；
        黑底 RGB 平均差 0.06%，见 `scripts/verify_mg_fastpath.py`）。
        快路径**任何**失败都静默回退 Chrome，绝不改变失败语义。
        B1.6: 仅有 `mg_def`、缺少 `mg_html` 时由 MGRenderer.render 安全生成结构化 HTML；
        无 `mg_params` 变量时启用常驻 Chromium 池（失败自动回退 run_cmd 追踪路径）。
        """
        html = str(mg_ov.get("mg_html") or "")
        mg_def = mg_ov.get("mg_def")
        raw_params = mg_ov.get("mg_params")
        params = raw_params if isinstance(raw_params, dict) else {}
        if not html:
            if not _is_valid_mg_def(mg_def):
                return None
            try:
                from clipwright.animation.mg_renderer import MGRenderer

                html = MGRenderer.render(
                    mg_def, params, width=int(width), height=int(height), fps=float(fps),
                )
            except Exception as e:  # noqa: BLE001 — 非法 mg_def 不应抛未捕获异常
                logger.warning("Render: 空 mg_html 生成/MG 渲染失败: %s", e)
                return None
            if not html:
                return None

        from clipwright.animation.hyperframes_renderer import HyperframesRenderer
        work = Path(self._work_dir) / f"mg_{uuid.uuid4().hex[:8]}"
        work.mkdir(parents=True, exist_ok=True)
        mov = str(work / "mg_out.mov")

        # ── V3：PIL 快路径（默认开，CLIPWRIGHT_MG_FASTPATH=0 关闭） ──
        if _mg_fastpath_enabled():
            if isinstance(mg_def, dict) and mg_def.get("elements"):
                try:
                    from clipwright.animation.mg_fastpath import (
                        fastpath_eligible, render_mg_fastpath,
                    )
                    ok, reason = fastpath_eligible(mg_def, params)
                    if ok:
                        loop = asyncio.get_running_loop()
                        out = await loop.run_in_executor(
                            _ffmpeg_pool, contextvars.copy_context().run,
                            functools.partial(
                                render_mg_fastpath, mg_def, mov,
                                (int(width), int(height)), float(fps), params=params,
                            ),
                        )
                        if out and _is_valid_video(out):
                            logger.info("[Render] MG 快路径命中: %s", mg_ov.get("anim_type") or "mg")
                            return out
                        logger.info("[Render] MG 快路径未产出有效 MOV，回退 Chrome")
                    else:
                        logger.info("[Render] MG 快路径不适用（%s），走 Chrome", reason)
                except Exception as e:  # 快路径绝不成为新的失败点
                    logger.warning("MG 快路径异常，回退 Chrome: %s", e)

        async def _run(cmd):
            return await self._ff(cmd, capture_output=True, text=False, timeout=1800,
                                  env=HyperframesRenderer._render_env())

        variables = params if params else None
        try:
            out = await HyperframesRenderer.render_mg_html_to_mov(
                html, self._work_dir, mov, fps=fps, run_cmd=_run,
                validate=lambda p: _is_valid_video(p),
                # P1-5：模板路径的 MG clip 存了 mg_params → 以上游变量覆盖渲染，
                # LLM 路径没有 params 时靠 HTML 里声明的 default（结果一致）。
                # 无 variables 时启用常驻 Chromium 池；有 variables 保持 CLI 兼容
                # （常驻池不消费 --variables，避免静默忽略模板参数）。
                variables=variables,
                use_pool=(variables is None),
            )
            if out and _is_valid_video(out):
                return out
        except Exception as e:
            logger.warning("MG render fail: %s", e)
        return None

    async def _apply_mg_overlay(self, video, mov: str, width: int, height: int, fps: float,
                                start_sec: float = 0.0, duration_sec: float | None = None) -> str:
        """(c) 将已渲染的 MOV overlay 合成到当前视频（严格串行链式）。

        注意：render_overlay_on_video 内部是阻塞的 subprocess.run（对整段视频 re-encode，
        单次可达数分钟），因此 offload 到 _ffmpeg_pool，避免冻结事件循环；
        overlay 顺序仍严格串行（每一轮依赖上一轮输出）。
        start_sec/duration_sec 传入 MOV 在主时间线上的时间窗口，让 overlay 只在
        MG clip 对应时段可见（Bug2 修复）。
        """
        from clipwright.animation.hyperframes_renderer import HyperframesRenderer
        try:
            out_v = str(self._work_dir / f"mg_{uuid.uuid4().hex[:4]}.{_current_ext()}")
            loop = asyncio.get_running_loop()
            ok = await loop.run_in_executor(
                _ffmpeg_pool, contextvars.copy_context().run,
                HyperframesRenderer.render_overlay_on_video, mov, video, out_v,
                start_sec, duration_sec,
            )
            if ok and _is_valid_video(out_v):
                return out_v
        except Exception as e:
            logger.warning("MG overlay fail: %s", e)
        return video

    async def _apply_mg_overlay_chained(
        self, video, movs: list[tuple[str, float, float]], width: int, height: int, fps: float,
        max_len: int = 30000, progress_callback=None, _counter: dict | None = None,
    ) -> str:
        """(c') 全部 MG MOV → 单次 filter_complex 链式 overlay（对比旧版 N 次全片 re-encode）。

        ``movs`` 为 ``(mov_path, start_sec, duration_sec)`` 元组列表，已按 start_sec 排序。
        每个 MOV 单独 ``-i`` 输入，先 scale/pad 到导出分辨率，再链式 overlay 到主视频，
        以 ``enable='between(t,...)'`` 限制到各自时间窗口；最终 ``-map`` 末级标签输出。

        - 缺失/损坏 MOV：调用方已过滤 None；此处再按文件存在性兜底跳过，
          链式图保证任何输入缺失都不断链、不使整次渲染失败。
        - cmdline 长度超过 ``max_len``（Windows 命令行限制）时拆成两半递归分批，
          每批仍为单次 ffmpeg 调用（M8：每批完成上报进度事件）。
        - 失败时回退返回原 ``video``，绝不让 MG 阶段拖垮整个导出。
        """
        if not movs:
            return video
        counter = _counter if _counter is not None else {"done": 0, "total": len(movs)}
        out = str(self._work_dir / f"mg_chain_{uuid.uuid4().hex[:8]}.{_composition_ext()}")
        cmd = self._build_mg_chained_cmd(video, movs, width, height, out)
        command_for_length = cmd.copy()
        graph_index = cmd.index("-filter_complex") + 1
        if len(cmd[graph_index]) >= 8000:
            command_for_length[graph_index] = str(self._work_dir / ("graph_" + "0" * 32 + ".txt"))
        length = len(subprocess.list2cmdline(command_for_length))
        if len(movs) > 1 and length > max_len:
            return await self._split_mg_overlay(
                video, movs, width, height, fps, max_len, progress_callback, counter,
            )
        logger.info("[Render] MG chained overlay: %d inputs, %d chars",
                    len(movs), length)
        try:
            r = await self._ff(cmd, capture_output=True, text=False, timeout=3600)
            if r.returncode == 0 and _is_valid_video(out, require_streams=True):
                counter["done"] += len(movs)
                if progress_callback:
                    frac = 90 + min(counter["done"] / max(counter["total"], 1), 1.0) * 1
                    await progress_callback("mg", frac,
                                            f"链式叠加 MG {counter['done']}/{counter['total']}")
                return out
            detail = _sanitize_ffmpeg_error(r.stderr)
        except RenderCancelledError:
            raise
        except Exception as e:
            detail = str(e)
        if len(movs) > 1:
            return await self._split_mg_overlay(
                video, movs, width, height, fps, max_len, progress_callback, counter,
            )
        self._record_overlay_error(f"MG 动画叠加失败（{movs[0][1]:.3f}s）: {detail[:200]}")
        return video

    async def _split_mg_overlay(self, video, movs, width, height, fps, max_len, progress_callback, counter):
        mid = len(movs) // 2
        for batch in (movs[:mid], movs[mid:]):
            video = await self._apply_mg_overlay_chained(
                video, batch, width, height, fps, max_len=max_len,
                progress_callback=progress_callback, _counter=counter,
            )
        return video

    def _build_mg_chained_cmd(
        self, video, movs: list[tuple[str, float, float]], width: int, height: int, out: str,
    ) -> list[str]:
        """构建单次 ffmpeg 命令：主视频 + N 个 MOV 输入，链式 filter_complex overlay。

        filter_complex 形态（N 个有效 MOV）::

            [0:v]null[base];
            [1:v]scale=W:H:force_original_aspect_ratio=decrease,pad=W:H:(ow-iw)/2:(oh-ih)/2,setsar=1[mg1];
            [base][mg1]overlay=format=rgba:enable='between(t,s0,s0+d0)'[v1];
            [2:v]scale=...:pad=...[mg2];
            [v1][mg2]overlay=...:enable='between(t,s1,s1+d1)'[v2];
            ...
            -map "[vN]" -map 0:a?

        scale/pad 保证 MOV 尺寸对齐实际导出分辨率（大小安全落在链式图内，
        不改动 render_overlay_on_video 的逐 MOV 非链式回退路径）。
        """
        encoder = _current_encoder()
        preset = _current_preset()
        cmd = ["ffmpeg", "-y", "-loglevel", "error", *(_composition_hwaccel(encoder)),
               "-i", str(video)]
        for mov, _start, _dur in movs:
            cmd += ["-i", str(mov)]
        parts = ["[0:v]null[base]"]
        prev = "base"
        for i, (mov, start_sec, duration_sec) in enumerate(movs, start=1):
            start = float(start_sec or 0)
            end = start + float(duration_sec or 0)
            parts.append(
                f"[{i}:v]format=rgba,scale={width}:{height}:force_original_aspect_ratio=decrease,"
                f"pad={width}:{height}:(ow-iw)/2:(oh-ih)/2:color=0x00000000,setsar=1,"
                # ★ 必须把 MG 的时间戳平移到它在主时间线上的起点（E2E 2026-10-30）：
                # 旧实现只做 scale/pad，MG 输入从 t=0 开始被 overlay 消费，而 `enable`
                # 只是"何时显示"。动画 MOV 只有 5–6 秒，等主视频走到 start_sec=33.6s
                # 时 MG 早已播完 → 画面被冻结在**末帧**，成片里"动画不动、只是展示画面"。
                # 单路 overlay（render_overlay_on_video）一直是 `PTS-STARTPTS+start/TB`，
                # 链式路径是后来为省 re-encode 引入的，漏了这一步。
                f"setpts=PTS-STARTPTS+{_fmt_sec(start)}/TB[mg{i}]"
            )
            parts.append(
                # 实渲修复: overlay 的 format 选项是枚举（yuv420/yuv420p10/rgb/gbrp/auto），
                # `rgba` 非法会导致整条链式合成失败（rc=EINVAL）、MG 静默丢失。
                # 用 format=auto —— 与非链式路径 render_overlay_on_video 一致，alpha 由输入像素格式保留。
                f"[{prev}][mg{i}]overlay=format=auto:eof_action=pass:"
                f"enable='between(t,{_fmt_sec(start)},{_fmt_sec(end)})'[v{i}]"
            )
            prev = f"v{i}"
        cmd += ["-filter_complex", ";".join(parts),
                "-map", f"[{prev}]", "-map", "0:a?",
                *_composition_output_args(encoder, preset, _current_bitrate()),
                "-c:a", "copy", str(out)]
        return cmd

    # ── drawtext 构建（同原版） ──────────────────

    def _build_drawtext_filter(self, ov, width: int = 0, height: int = 0):
        from clipwright.tool.design import TextStyle
        # 生产加固 1.6：不再硬截断 100 字；长文本在静态路径自动拆分顺序窗口
        text = (ov.get("text") or "").strip()
        if not text:
            return None
        start, dur = ov.get("start_sec", 0), ov.get("duration_sec", 3)
        anim, kfs = ov.get("anim_type", ""), ov.get("keyframes", []) or []
        style_d = ov.get("style", {})
        ts = TextStyle.from_dict(style_d) if style_d else TextStyle(
            font_size=ov.get("font_size", 48), font_color=ov.get("font_color", "#ffffff"),
            stroke_width=ov.get("stroke_width", 0), position=ov.get("position", "bottom"),
            offset_y=ov.get("offset_y", 0))
        # 显式 fontfile 绕过 Windows fontconfig 缺失：优先片段指定字体（无盘符），否则用系统字体
        explicit_font = ov.get("font") or ""
        if explicit_font and Path(explicit_font).exists() and ":" not in explicit_font:
            font_file = explicit_font
        elif ts.font_weight == "bold":
            font_file = _resolve_bold_font(explicit_font)
        else:
            font_file = _resolve_system_font()
        font_arg = f":fontfile={font_file}" if font_file else ""

        if anim in ("typewriter", "char_by_char"):
            font_size = ts.font_size
            n = max(1, len(text))
            cw = [font_size if ord(c) > 0x2E80 else (int(font_size*0.3) if c in " \t" else int(font_size*0.6)) for c in text]
            if sum(cw) <= 1920 * 0.9:
                parts = []
                for i, ch in enumerate(text):
                    if not ch.strip(): continue
                    cs = start + i * (dur / n)
                    xp = sum(cw[:i]) + 8
                    safe = escape_drawtext_text(ch)
                    parts.append(f"drawtext=text='{safe}'{font_arg}:fontsize={ts.font_size}:fontcolor={color_to_drawtext(ts.font_color)}:x={xp}:y=(h-text_h)/2:enable='between(t,{cs},{start+dur})'")
                if parts:
                    return ",\n".join(parts)
            # 超宽文本 → 降级为静态文字（fall through below）

        if kfs and len(kfs) >= 2 and len(text) <= 1000:
            # kf_time_base 标记区分来源——前端导出（clip_local）translate 为
            # 画幅比例；管线遗留（无标记）为像素
            return self._build_kf_drawtext(text, ts, start, dur, kfs, font_arg,
                                           marker=ov.get("kf_time_base"),
                                           frame_w=width or 0,
                                           frame_h=height or 0)
        # 生产加固 1.6：长文本 → 按字数比例拆成顺序 enable 窗口的多 drawtext
        chunks = _split_long_text(text)
        if len(chunks) > 1:
            total_chars = sum(len(c) for c in chunks) or 1
            parts = []
            cursor = float(start)
            for chunk in chunks:
                w = float(dur) * len(chunk) / total_chars
                parts.append(ts.build_drawtext_filter(chunk, cursor, w, font_file))
                cursor += w
            return ",\n".join(p for p in parts if p)
        base = ts.build_drawtext_filter(text, start, dur, font_file)
        if ts.glow_width > 0 and ts.glow_color:
            # glow 双通道：底层在前（同坐标/同 enable 窗口），主文本在后，`,` 同处一个 filtergraph
            xp, yp = ts.drawtext_position()
            glow = _build_glow_underlay(text, ts.font_size, ts.glow_color, ts.glow_width,
                                        font_arg, xp, yp,
                                        f"between(t,{start},{start + dur})")
            return f"{glow},{base}"
        return base

    @staticmethod
    def _build_kf_drawtext(text, ts, start_sec, duration_sec, keyframes, font_arg="",
                           marker: str | None = None, frame_w: int = 0, frame_h: int = 0):
        from clipwright.utils.keyframes_expr import (
    EASING_EXPR,
    easing_u,
    normalize_keyframe_times,
    property_expression,
)
        if not keyframes: return ""
        # 时间基归一化（前端 clip_local / 管线 absolute → 片段相对秒），
        # 表达式以成片时间轴 t 求值，整体偏移 +start_sec；easing 按段携带生效
        norm = normalize_keyframe_times(keyframes, duration_sec, start_sec,
                                        time_base_marker=marker)
        if len(norm) < 2:
            return ""
        times = [kf["time"] for kf in norm]
        s, e = min(times) + start_sec, max(times) + start_sec
        safe = escape_drawtext_text(text)
        pos = {"center": "(w-text_w)/2", "bottom": "(w-text_w)/2", "top": "(w-text_w)/2",
               "left": "20", "right": "w-text_w-20", "top_left": "20",
               "top_right": "w-text_w-20", "bottom_left": "20", "bottom_right": "w-text_w-20"}
        ymp = {"center": "(h-text_h)/2", "top": "20", "bottom": "h-text_h-20",
               "left": "(h-text_h)/2", "right": "(h-text_h)/2",
               "top_left": "20", "top_right": "20",
               "bottom_left": "h-text_h-20", "bottom_right": "h-text_h-20"}
        bx = pos.get(ts.position, "(w-text_w)/2")
        by = ymp.get(ts.position, "(h-text_h)/2")

        # 缓动感知的分段插值表达式（前端 translate 为画幅比例 → ×w/×h；
        # 管线像素 translate 直接加）。window 缺失时回退 1，比例单位退化为像素
        unit_x = f"*{frame_w}" if (marker == "clip_local" and frame_w) else ""
        unit_y = f"*{frame_h}" if (marker == "clip_local" and frame_h) else ""
        a = property_expression(norm, "opacity", 1.0, t_offset=start_sec) or "1"
        xo = property_expression(norm, "translate_x", 0.0, t_offset=start_sec)
        yo = property_expression(norm, "translate_y", 0.0, t_offset=start_sec)
        sc = property_expression(norm, "scale_x", 1.0, t_offset=start_sec)
        xo_s = f"(({xo})){unit_x}" if xo else "0"
        yo_s = f"(({yo})){unit_y}" if yo else "0"
        fs = f"({ts.font_size})*({sc})" if sc else str(ts.font_size)
        enable = f"between(t,{s},{max(e,start_sec+duration_sec)})"
        parts = [f"drawtext=text='{safe}'{font_arg}", f"fontsize={fs}", f"fontcolor={color_to_drawtext(ts.font_color)}",
                 f"x={bx}+({xo_s})", f"y={by}+({yo_s})", f"alpha={a}",
                 # 与其余 key=value 一致，不加前导冒号——旧写法经 ":".join 产生
                 # "alpha=1.0::enable=…"，ffmpeg 报 "No option name near ':enable'"
                 # 导致整批 drawtext 失败、文字静默消失。
                 f"enable='{enable}'"]
        if ts.stroke_width > 0:
            parts.append(f"borderw={ts.stroke_width}:bordercolor={color_to_drawtext(ts.stroke_color)}")
        if ts.shadow_x != 0 or ts.shadow_y != 0:
            parts.append(f"shadowx={ts.shadow_x}:shadowy={ts.shadow_y}:shadowcolor={color_to_drawtext(ts.shadow_color)}")
        main = ":".join(parts)
        if ts.glow_width > 0 and ts.glow_color:
            # glow 双通道：底层在前（同坐标/同 enable 窗口/随缩放），主文本在后
            glow = _build_glow_underlay(text, fs, ts.glow_color, ts.glow_width, font_arg,
                                        f"{bx}+({xo})", f"{by}+({yo})", enable, alpha=a)
            return f"{glow},{main}"
        return main

    # ── overlay / audio（同原版精简）─────────────

    async def _apply_overlays_safe(self, video, segments, width, height):
        out = str(self._work_dir / f"ov_{uuid.uuid4().hex[:8]}.{_composition_ext()}")
        try:
            await self._apply_overlays(video, segments, out, width, height)
            if _is_valid_video(out, require_streams=True):
                return out
            raise ValueError("生成的视频流无效")
        except RenderCancelledError:
            raise
        except Exception as e:
            if len(segments) > 1:
                midpoint = len(segments) // 2
                video = await self._apply_overlays_safe(video, segments[:midpoint], width, height)
                return await self._apply_overlays_safe(video, segments[midpoint:], width, height)
            self._record_overlay_error(f"画中画合成失败: {e}")
            return video

    async def _apply_overlays(self, input_video, overlays, output_path, tw, th):
        if not overlays:
            shutil.copy2(input_video, output_path); return
        encoder = _current_encoder(); preset = _current_preset()
        filters = []
        base = "[0:v]"
        used = 0
        for i, ov in enumerate(overlays):
            src, dur, start, opacity = ov.get("source_path",""), ov.get("duration_sec",5), ov.get("start_sec",0), ov.get("opacity",1.0)
            rect = ov.get("image_rect") or {"x":0.65,"y":0.05,"w":0.3,"h":0.3}
            if not src or not Path(src).exists():
                raise ValueError(f"素材不可用（{start:.3f}s）")
            used += 1
            ow, oh = int(tw*rect["w"]), int(th*rect["h"])
            ox, oy = int(tw*rect["x"]), int(th*rect["y"])
            # blend_mode 落地——screen/multiply/overlay 三种混合模式经
            # blend 滤镜实现（裁剪底图区域 → 混合 → 贴回）；normal/未知值走
            # 原 overlay 直叠。原实现该字段从不消费。
            mode = str(ov.get("blend_mode") or "normal").lower()
            chain_head = f"[{i+1}:v]"
            if mode in ("screen", "multiply", "overlay"):
                filters.append(
                    f"{chain_head}scale={ow}:{oh},format=yuv420p[ov{i}];"
                    f"{base}split[ovbase{i}][cropsrc{i}];"
                    f"[cropsrc{i}]crop={ow}:{oh}:{ox}:{oy},format=yuv420p[cb{i}];"
                    f"[cb{i}][ov{i}]blend=all_mode={mode}:all_opacity={opacity}[bl{i}];"
                    f"[ovbase{i}][bl{i}]overlay={ox}:{oy}:enable='between(t,{start},{start+dur})'[v{i}]"
                )
            else:
                filters.append(f"{chain_head}scale={ow}:{oh},format=rgba,colorchannelmixer=aa={opacity}[ov{i}];{base}[ov{i}]overlay={ox}:{oy}:enable='between(t,{start},{start+dur})'[v{i}]")
            base = f"[v{i}]"
        if not filters: shutil.copy2(input_video, output_path); return
        inputs = ["-i", input_video]
        for ov in overlays:
            s = ov.get("source_path","")
            if s and Path(s).exists(): inputs.extend(["-i", s])
        c = ";".join(filters)
        result = await self._ff([
            "ffmpeg", "-y", "-loglevel", "error", *_composition_hwaccel(encoder), *inputs,
            "-filter_complex", c, "-map", f"[v{used-1}]", "-map", "0:a?",
            *_composition_output_args(encoder, preset, _current_bitrate()),
            "-c:a", "copy", output_path,
        ], capture_output=True, text=False, timeout=1800)
        if result.returncode != 0:
            raise ValueError(_sanitize_ffmpeg_error(result.stderr))

    async def _mix_audio_safe(self, video, segments, audio_path, bitrate, ab, bgm_path,
                              video_cached: bool = False,
                              loudness_target: float | None = None,
                              loudnorm_enabled: bool = True):
        """混合音频（C12：失败必须标记而非静默静音成片）。返回 (video, failure_marker|None)。"""
        if not video or not Path(video).exists():
            return video, None
        out = str(self._work_dir / f"aud.{_current_ext()}")
        try:
            await self._mix_audio(video, segments, out, audio_path, ab, bgm_path, bitrate,
                                  video_cached=video_cached,
                                  loudness_target=loudness_target,
                                  loudnorm_enabled=loudnorm_enabled)
            if Path(out).exists() and _is_valid_video(out, require_streams=True):
                return out, None
            # 混合失败/输出无效 → 保留无声视频但标记失败
            return video, "audio_mix_failed"
        except Exception as e:
            logger.warning("音频混合失败，跳过音频: %s", e)
            return video, f"audio_mix_error: {str(e)[:120]}"

    # video-use 硬规则 3：每个切点 30ms 淡化，消除波形被硬切产生的爆音。
    # 本项目的画面片段是 -an 裁剪（不带源声），音频全部来自时间线上的音频片段，
    # 因此"切点"= 音频片段自身与静音相接的首尾边界。
    _CUT_FADE_DEFAULT_SEC = 0.03
    #: 「相邻」判定窗口（秒）。O1：以 tick 整数表达，判定不再混用浮点 eps。
    #: 窗口本身仍保留 50ms——时间线里的片段起点是 Agent/LLM 给出的浮点秒，
    #: 本应首尾相接的两段可能带几毫秒的量化缝；一旦端点严格相等（==0 tick）
    #: 立即判相邻，这个窗口只在"有缝但听不出来"时兜底。窗口不可小于
    #: 淡化时长（30ms），否则接缝会被误判成两个独立切点而多补一次淡化。
    _ADJACENT_WINDOW_SEC = 0.05
    _ADJACENT_WINDOW_TICKS = seconds_to_ticks(_ADJACENT_WINDOW_SEC)  # 6000 tick = 50ms

    @classmethod
    def _apply_default_cut_fades(cls, voices: list[dict]) -> None:
        """给未显式设置淡化的音频片段补 30ms 切点淡化（原地修改）。

        只在"片段边界与静音相接"时补：
        - 同组（人声/音乐/整文件音源）中首尾相接的两段（例如逐句配音被切成多段）属于同一
          连续声源，补淡化会在接缝处制造 30ms 下陷；
        - 因此仅当同组内没有另一段的端点落在本段首/尾 ±50ms 内时才补。
        - ``fade_in``/``fade_out`` 为 ``None`` 表示"未设置"（补默认）；显式数值（含 0.0）
          表示调用方已决定，不做覆盖。

        方法结束时把 None 归一为数值，供下游 ``> 0`` 比较使用。

        O1：端点量化到整数 tick 后比较（`gap` 为非负 tick 数），
        「严格相接」= `gap == 0`，与浮点 eps 无关。
        """
        if not voices:
            return

        def _group(v: dict) -> str:
            if v.get("is_voice"):
                return "voice"
            if v.get("is_bgm"):
                return "bgm"
            return "other"

        def _ticks(value: Any) -> int:
            try:
                return seconds_to_ticks(float(value or 0))
            except (TypeError, ValueError, TimebaseError):
                return 0

        eps = cls._ADJACENT_WINDOW_TICKS
        for v in voices:
            start = _ticks(v.get("start"))
            dur = _ticks(v.get("dur"))
            end = start + dur if dur > 0 else start
            gj = _group(v)
            touching_start = False
            touching_end = False
            for other in voices:
                if other is v or _group(other) != gj:
                    continue
                o_start = _ticks(other.get("start"))
                o_dur = _ticks(other.get("dur"))
                o_end = o_start + o_dur if o_dur > 0 else o_start
                if abs(o_end - start) <= eps:
                    touching_start = True
                if dur > 0 and abs(o_start - end) <= eps:
                    touching_end = True
            if v.get("fade_in") is None and not touching_start:
                v["fade_in"] = cls._CUT_FADE_DEFAULT_SEC
            if v.get("fade_out") is None and dur > 0 and not touching_end:
                v["fade_out"] = cls._CUT_FADE_DEFAULT_SEC
            # 归一为数值：下游用 `v["fade_in"] > 0` 直接比较
            v["fade_in"] = float(v.get("fade_in") or 0)
            v["fade_out"] = float(v.get("fade_out") or 0)

    # 音频 EQ 预设 → FFmpeg 滤镜链（与前端 AudioSection.tsx 预设枚举一一对齐）
    _AUDIO_EQ_FILTERS: dict[str, str] = {
        "bass-boost": "equalizer=f=100:width_type=o:width=1.5:g=6,equalizer=f=250:width_type=o:width=1.5:g=3",
        "vocal-boost": "highpass=f=80,equalizer=f=2500:width_type=o:width=1.5:g=4,equalizer=f=5000:width_type=o:width=1.5:g=2",
        "treble-boost": "equalizer=f=6000:width_type=o:width=1.5:g=5,equalizer=f=10000:width_type=o:width=1.5:g=3",
        "bass-reduce": "highpass=f=120,equalizer=f=100:width_type=o:width=1.5:g=-6",
        "loudness": "equalizer=f=100:width_type=o:width=1.5:g=4,equalizer=f=8000:width_type=o:width=1.5:g=4",
        "podcast": "highpass=f=85,equalizer=f=200:width_type=o:width=1.5:g=-2,equalizer=f=3000:width_type=o:width=1.5:g=3,acompressor=threshold=-18dB:ratio=3:attack=10:release=120",
        "voice": "highpass=f=80,equalizer=f=250:width_type=o:width=1.5:g=-2,equalizer=f=3000:width_type=o:width=1.5:g=3.5",
    }

    @classmethod
    def _audio_eq_filter(cls, preset: str | None) -> str:
        """将预设名映射为 FFmpeg 音频 EQ 滤镜链；none/空值/未知预设返回空串安全跳过。"""
        if not preset or not isinstance(preset, str):
            return ""
        key = preset.strip().lower()
        if not key or key == "none":
            return ""
        return cls._AUDIO_EQ_FILTERS.get(key, "")

    @staticmethod
    def _audio_pan_filter(pan: float | None) -> str:
        """立体声声像（-1.0 纯左 ~ 1.0 纯右）→ FFmpeg stereo pan 滤镜；居中或未设返回空串。"""
        if pan is None:
            return ""
        try:
            p = max(-1.0, min(1.0, float(pan)))
        except (TypeError, ValueError):
            return ""
        if abs(p) <= 1e-3:
            return ""
        left = min(1.0, 1.0 - p)
        right = min(1.0, 1.0 + p)
        return f"aformat=channel_layouts=stereo,pan=stereo|c0={left:.3f}*c0|c1={right:.3f}*c1"

    @staticmethod
    def _audio_volume(value):
        """0 是合法音量；不能用 `or 1.0` 把 0 抹成 1。"""
        if value is None:
            return 1.0
        try:
            return max(0.0, float(value))
        except (TypeError, ValueError):
            return 1.0

    async def _mix_audio(self, input_video, segments, output_path, afp="", ab="192k", bfp="", bitrate="5M",                         video_cached: bool = False, loudness_target: float | None = None,
                         loudnorm_enabled: bool = True):
        """混音。任一路径失败都会抛出/返回 False，由 _mix_audio_safe 统一标记。

        C11: 真实混音 — 所有音频片段按时间窗裁剪 + 各自音量 + 淡入淡出，
        延迟对齐后 amix，最终 loudnorm LUFS 归一；失败逐级回退。
        Phase 3.1: video_cached=True 时视频轨 -c:v copy（视频未变，仅重编音频），
        音频变更的迭代从「全片重编码」降为「仅音频编码」。
        """
        encoder = _current_encoder(); preset = _current_preset()

        # 收集实际存在的音源：显式配音 afp > BGM bfp > 时间线音频片段
        voices = []
        if afp and Path(afp).exists():
            voices.append({"path": afp, "volume": 1.0, "start": 0, "dur": 0,
                           "fade_in": None, "fade_out": None, "is_voice": True, "is_bgm": False})
        for seg in segments or []:
            s = seg.get("source_path", "")
            if s and Path(s).exists():
                _fin = seg.get("audio_fade_in_sec")
                _fout = seg.get("audio_fade_out_sec")
                voices.append({
                    "path": s,
                    "volume": self._audio_volume(seg.get("volume", 1.0)),
                    "start": float(seg.get("start_sec", 0) or 0),
                    "dur": float(seg.get("duration_sec", 0) or 0),
                    # None = 未设置 → 由 _apply_default_cut_fades 补 30ms 切点淡化；
                    # 显式数值（含 0.0）= 调用方已决定，不覆盖
                    "fade_in": None if _fin is None else float(_fin or 0),
                    "fade_out": None if _fout is None else float(_fout or 0),
                    "is_voice": bool(seg.get("is_voice")),
                    "is_bgm": bool(seg.get("is_bgm")),
                    # 轮 95：语音降噪标记（afftdn 消费）
                    "denoise": bool(seg.get("denoise")),
                    # EQ 预设与立体声声像
                    "eq_preset": seg.get("eq_preset"),
                    "audio_pan": seg.get("audio_pan"),
                    # 源内偏移与时间线位置分离
                    "source_offset": float(
                        seg.get("source_offset_sec",
                                seg.get("source_offset", 0)) or 0
                    ),
                    # 播放速率——atrim 时长按源时间换算 + atempo 补偿
                    "speed": float(seg.get("speed", 1) or 1),
                })
        if bfp and Path(bfp).exists():
            voices.append({"path": bfp, "volume": 0.3, "start": 0, "dur": 0,
                           "fade_in": None, "fade_out": None, "is_voice": False, "is_bgm": True})

        self._apply_default_cut_fades(voices)

        # 路径：≥2 个音源 → 多输入 amix + loudnorm（真实混音/LUFS）
        if len(voices) >= 2:
            try:
                inputs = ["ffmpeg", "-y", "-loglevel", "error", *( _hwaccel_args(encoder)),
                          "-i", input_video]
                for v in voices:
                    inputs += ["-i", v["path"]]
                chains = []
                mix_inputs: list[str] = []
                # 修复（1.1c）：整文件型音源（显式配音/BGM，dur=0）按画面时长裁齐，
                # 否则 duration=longest 下长 BGM 文件会把混音拖到远超画面
                vdur = await asyncio.to_thread(_get_actual_duration, str(input_video))
                # 阶段 1：每路音源独立预处理链 [i:a]→[a{i}]
                for i, v in enumerate(voices, start=1):
                    parts = []
                    # atrim 用「源内偏移」（素材文件内的起点），adelay 用时间线
                    # start_sec——此前两者混用导致源偏移素材播放错误区域
                    so = v.get("source_offset", 0)
                    # 修复：atrim 恒用「源内偏移」（默认 0）。旧实现把时间线 start
                    # 当源偏移，逐句配音文件（时长数秒、start=20s）被裁成空流 → 整段静音
                    atrim_start = so
                    sp = v.get("speed", 1) or 1
                    # 源时间 atrim 时长 = 时间线时长 × 速率；atempo（单级限
                    # 0.5–2.0，越界链式分级）把源片段压/展到时间线时长，与预览
                    # playbackRate 语义一致
                    trim_dur = v["dur"]
                    if trim_dur <= 0 and vdur > 0:
                        trim_dur = max(0.5, vdur - v["start"])
                    if trim_dur > 0:
                        parts.append(f"atrim=start={atrim_start}:duration={trim_dur * sp:.6f}")
                    elif atrim_start > 0:
                        parts.append(f"atrim=start={atrim_start}")
                    # atrim retains source timestamps. Apply delays and fades in timeline time.
                    parts.append("asetpts=PTS-STARTPTS")
                    # 轮 85：语音去噪——v.get("denoise") 为真时用 afftdn（FFT 降噪，
                    # 对人声友好；上传配音/嘈杂环境录制的旁白显著受益）
                    if v.get("denoise"):
                        parts.append("afftdn=nr=12:nf=-25")
                    eq_f = self._audio_eq_filter(v.get("eq_preset"))
                    if eq_f:
                        parts.append(eq_f)
                    pan_f = self._audio_pan_filter(v.get("audio_pan"))
                    if pan_f:
                        parts.append(pan_f)
                    if abs(sp - 1.0) > 1e-3:
                        remaining = sp
                        while remaining > 2.0:
                            parts.append("atempo=2.0")
                            remaining /= 2.0
                        while remaining < 0.5:
                            parts.append("atempo=0.5")
                            remaining /= 0.5
                        parts.append(f"atempo={remaining:.6f}")
                    if v["start"] > 0:
                        parts.append(f"adelay={int(v['start'] * 1000)}|{int(v['start'] * 1000)}")
                    # 修复：adelay 后 pts 含静音头部，fade 须用时间线绝对位置
                    # （旧实现 st 相对源，对 start>0 的片段淡的是静音区）
                    if v["fade_in"] > 0:
                        parts.append(f"afade=t=in:st={v['start']:.6f}:d={v['fade_in']}")
                    if v["fade_out"] > 0 and v["dur"] > 0:
                        fade_out_st = max(0.0, v["start"] + v["dur"] - v["fade_out"])
                        parts.append(f"afade=t=out:st={fade_out_st:.6f}:d={v['fade_out']}")
                    parts.append(f"volume={v['volume']}")
                    chains.append(f"[{i}:a]{','.join(parts)}[a{i}]")

                # 阶段 2：按角色路由（顺序无关）。M2-BE-3 升级：
                # 1) 所有人声/旁白 clip 先合入统一 `[voice_bus]`（修复多片段逐句配音只有第一句触发闪避）；
                # 2) 移除原 `bgm_bases[:3]` 硬截断，对全部章节 BGM 轨执行侧链闪避。
                voice_bases = [f"a{i}" for i, v in enumerate(voices, start=1) if v.get("is_voice")]
                bgm_bases = [f"a{i}" for i, v in enumerate(voices, start=1) if v.get("is_bgm")]
                ducked_bgms: set[str] = set()
                consumed_voices: set[str] = set()
                if voice_bases and bgm_bases:
                    if len(voice_bases) == 1:
                        voice_bus = voice_bases[0]
                    else:
                        v_in = "".join(f"[{vb}]" for vb in voice_bases)
                        chains.append(
                            f"{v_in}amix=inputs={len(voice_bases)}:duration=longest:normalize=0[voice_bus]"
                        )
                        voice_bus = "voice_bus"
                    consumed_voices.update(voice_bases)
                    split_out = "".join(f"[sc{k}]" for k in range(1, len(bgm_bases) + 1))
                    chains.append(f"[{voice_bus}]asplit={len(bgm_bases) + 1}[mixv]{split_out}")
                    mix_inputs.append("mixv")
                    for k, bb in enumerate(bgm_bases, start=1):
                        chains.append(
                            f"[{bb}][sc{k}]sidechaincompress="
                            f"threshold=0.03:ratio=4:attack=25:release=400[mix{bb}]"
                        )
                        mix_inputs.append(f"mix{bb}")
                        ducked_bgms.add(bb)
                for i, v in enumerate(voices, start=1):
                    base = f"a{i}"
                    if v.get("is_voice") and base in consumed_voices:
                        continue  # 已统一汇入 voice_bus -> mixv
                    if v.get("is_bgm") and base in ducked_bgms:
                        continue  # 已走 sidechaincompress
                    mix_inputs.append(base)

                chains_mix_in = "".join(f"[{m}]" for m in mix_inputs)
                # duration=longest：混音覆盖全部人声窗（旧 first 在首句结束处
                # 截断，逐句配音只有第一句有声且 BGM 被截断）
                # 响度目标可由 Persona audio.target_loudness_lufs 指定（缺省 -16）
                _lufs = f"{loudness_target:g}" if loudness_target is not None else "-16"
                # 轮 95：loudnorm_enabled=false 时仅 amix，不做响度归一
                _tail = (f",loudnorm=I={_lufs}:LRA=11:TP=-1.5" if loudnorm_enabled else "")
                chains.append(
                    f"{chains_mix_in}amix=inputs={len(mix_inputs)}:duration=longest:normalize=0"
                    f"{_tail}[aout]"
                )
                r = await self._ff(inputs + [
                    "-filter_complex", ";".join(chains),
                    "-map", "0:v:0", "-map", "[aout]",
                    # 视频轨已是最终合成产物：混音只重编音频，始终流拷贝避免多一代有损重编码。
                    "-c:v", "copy",
                    "-c:a", "aac", "-b:a", ab, "-movflags", "+faststart", output_path,
                ], capture_output=True, text=False, timeout=1800)
                if _is_valid_video(output_path):
                    logger.info("C11 真实混音成功: %d 音源 + LUFS 归一", len(voices))
                    return
                # 可观测性：C11 失败 stderr 尾部进渲染日志（此前只记 warning，
                # 失败原因如 unconnected output 无从排查）
                self._final_ffmpeg_log.append(
                    f"mix_audio(C11): 输出无效 {_sanitize_ffmpeg_error(r.stderr)}")
                logger.warning("_mix_audio: C11 混音输出无效，回退单音源: %s", output_path)
            except Exception as e:
                logger.warning("_mix_audio: C11 混音异常，回退单音源: %s", str(e)[:200])

        # 回退：单音源直接混入（优先人声——BGM 在前时 voices[0] 可能是音乐，
        # 回退只保留一路时丢内容音频比丢伴奏更糟）
        if voices:
            v0 = next((v for v in voices if v.get("is_voice")), voices[0])
            voice = v0["path"]
            # 轮 84：单音源回退补齐音量/淡入淡出/响度归一——旧实现裸混入，
            # 仅 BGM 时 0.3 衰减失效（原电平炸耳）、仅旁白时无防爆音淡入
            vol = self._audio_volume(v0.get("volume", 1.0))
            fin = float(v0.get("fade_in") or 0)
            fout = float(v0.get("fade_out") or 0)
            so = float(v0.get("source_offset", 0) or 0)
            start = float(v0.get("start", 0) or 0)
            dur = float(v0.get("dur", 0) or 0)
            speed = float(v0.get("speed", 1) or 1)
            afilters: list[str] = []
            # 单音源也必须尊重源内偏移和时间线位置；旧实现裸 map 1:a:0，
            # 会把 2–3s 的旁白播成 0–1s，并忽略 start_sec。
            if dur > 0:
                afilters.append(f"atrim=start={so:.6f}:duration={dur * speed:.6f}")
                afilters.append("asetpts=PTS-STARTPTS")
            elif so > 0:
                afilters.append(f"atrim=start={so:.6f}")
                afilters.append("asetpts=PTS-STARTPTS")
            if v0.get("denoise"):
                afilters.append("afftdn=nr=12:nf=-25")
            eq_fb = self._audio_eq_filter(v0.get("eq_preset"))
            if eq_fb:
                afilters.append(eq_fb)
            pan_fb = self._audio_pan_filter(v0.get("audio_pan"))
            if pan_fb:
                afilters.append(pan_fb)
            if abs(speed - 1.0) > 1e-3:
                remaining = speed
                while remaining > 2.0:
                    afilters.append("atempo=2.0")
                    remaining /= 2.0
                while remaining < 0.5:
                    afilters.append("atempo=0.5")
                    remaining /= 0.5
                afilters.append(f"atempo={remaining:.6f}")
            if start > 0:
                afilters.append(f"adelay={int(start * 1000)}|{int(start * 1000)}")
            if vol != 1.0:
                afilters.append(f"volume={vol:.3f}")
            if fin > 0:
                afilters.append(f"afade=t=in:st={start:.6f}:d={fin:.2f}")
            if fout > 0 and dur > 0:
                fade_out_st = max(0.0, start + dur - fout)
                afilters.append(f"afade=t=out:st={fade_out_st:.6f}:d={fout:.2f}")
            if loudnorm_enabled:
                _lufs_fb = f"{loudness_target:g}" if loudness_target is not None else "-16"
                afilters.append(f"loudnorm=I={_lufs_fb}:LRA=11:TP=-1.5")
            try:
                _af_args = ["-af", ",".join(afilters)] if afilters else []
                await self._ff(["ffmpeg","-y","-loglevel","error",*(_hwaccel_args(encoder)),"-i",input_video,"-i",voice,
                               *_af_args,
                               "-c:v","copy",
                               "-c:a","aac","-b:a",ab,"-map","0:v:0","-map","1:a:0",
                               "-movflags","+faststart",output_path],
                              capture_output=True, text=False, timeout=3600)
                if _is_valid_video(output_path): return
                logger.warning("_mix_audio: 配音混合输出无效: %s", output_path)
            except Exception as e:
                logger.warning("_mix_audio: 配音混合异常: %s", str(e)[:200])
        if not voices:
            logger.warning(
                "_mix_audio: 未找到配音或BGM音源（segments=%d, afp=%s, bfp=%s），输出视频将无声音: %s",
                len(segments or []), afp or "(none)", bfp or "(none)", output_path,
            )
        shutil.copy2(input_video, output_path)

    @staticmethod
    def _calc_char_widths(text, font_size):
        return [font_size if ord(c) > 0x2E80 else (int(font_size*0.3) if c in " \t" else int(font_size*0.6)) for c in text]

    @staticmethod
    def _hyperframes_available():
        try:
            from clipwright.animation.hyperframes_renderer import HyperframesRenderer
            return HyperframesRenderer.is_available()
        except Exception:
            return False

    @staticmethod
    async def _hyperframes_available_async(timeout: float = 60.0):
        """异步探测 Hyperframes 是否可用（含冷启动等待，最多 timeout 秒）。

        与同步版不同：冷启动时 ``is_available()`` 底层缓存探针首次返回 default=False，
        会误跳过 HF 图解/MG 渲染。此方法轮询等待真实可用性，超时仍不可用才返回 False。
        """
        try:
            from clipwright.animation.hyperframes_renderer import HyperframesRenderer
            return await HyperframesRenderer.await_available(timeout)
        except Exception:
            return False

    def _cleanup(self):
        if self._work_dir.exists():
            shutil.rmtree(self._work_dir, ignore_errors=True)
        self._work_dir.mkdir(parents=True, exist_ok=True)


def _fmt_ass_ts(sec: float) -> str:
    s = max(0.0, float(sec or 0.0))
    h = int(s // 3600)
    m = int((s % 3600) // 60)
    rem = s % 60
    whole = int(rem)
    cs = min(99, int(round((rem - whole) * 100)))
    return f"{h}:{m:02d}:{whole:02d}.{cs:02d}"


def inject_chapter_cards_into_ass(
    ass_content: str,
    chapters: list[dict[str, Any]],
    *,
    play_res_x: int = 1920,
    play_res_y: int = 1080,
    font_family: str = "Noto Sans SC",
) -> str:
    """将章节过渡卡（Style: ChapterCard + 半透明矢量底板）注入 ASS 文档。

    - 若已有 ASS 文档，则追加样式定义与 Dialogue 行；
    - 若原 ASS 为空（例如字幕总开关关闭但章节卡开启），自动生成完整最小 ASS 头。
    """
    valid_chapters: list[dict[str, Any]] = []
    for idx, ch in enumerate(chapters or []):
        if not isinstance(ch, dict):
            continue
        title = str(ch.get("title") or "").strip()
        if not title:
            continue
        start = max(0.0, float(ch.get("start_sec", 0.0) or 0.0))
        dur = float(ch.get("card_duration_sec", 2.2) or 0.0)
        if dur <= 0:
            continue
        valid_chapters.append({
            "index": int(ch.get("index", idx) or idx),
            "title": title,
            "start_sec": start,
            "end_sec": start + dur,
        })
    if not valid_chapters:
        return ass_content

    title_size = max(44, round(play_res_y * 0.068))
    card_style = (
        f"Style: ChapterCard,{font_family},{title_size},&H00FFFFFF,&H00FFFFFF,"
        f"&H20000000,&H60000000,-1,0,0,0,100,100,1.5,0,1,3,2,5,80,80,40,1"
    )
    bg_style = (
        f"Style: ChapterCardBg,{font_family},20,&H380A0F14,&H380A0F14,"
        f"&HFF000000,&HFF000000,0,0,0,0,100,100,0,0,1,0,0,7,0,0,0,1"
    )

    events: list[str] = []
    for ch in valid_chapters:
        st = _fmt_ass_ts(ch["start_sec"])
        en = _fmt_ass_ts(ch["end_sec"])
        num_label = f"CHAPTER {ch['index'] + 1:02d}"
        safe_title = ch["title"].replace("{", "(").replace("}", ")").replace("\n", r"\N")
        # 全屏半透明底板（Layer 2）+ 居中章节编号与标题（Layer 3）
        events.append(
            f"Dialogue: 2,{st},{en},ChapterCardBg,,0,0,0,,"
            f"{{\\pos(0,0)\\fad(250,250)\\p1}}m 0 0 l {play_res_x} 0 l {play_res_x} {play_res_y} l 0 {play_res_y}{{\\p0}}"
        )
        events.append(
            f"Dialogue: 3,{st},{en},ChapterCard,,0,0,0,,"
            f"{{\\fad(250,250)}}{{\\fs{max(22, round(title_size * 0.42))}\\c&H0080DE4A&}}{num_label}{{\\r}}\\N{safe_title}"
        )

    base = str(ass_content or "").strip()
    if not base:
        return "\n".join([
            "[Script Info]",
            "ScriptType: v4.00+",
            f"PlayResX: {play_res_x}",
            f"PlayResY: {play_res_y}",
            "WrapStyle: 2",
            "",
            "[V4+ Styles]",
            "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, "
            "Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, "
            "Shadow, Alignment, MarginL, MarginR, MarginV, Encoding",
            bg_style,
            card_style,
            "",
            "[Events]",
            "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text",
            *events,
            "",
        ])

    # 已有 ASS：注入样式行（在 [Events] 前）和 Dialogue 行（在末尾）
    if "Style: ChapterCard," not in base:
        if "[Events]" in base:
            base = base.replace("[Events]", f"{bg_style}\n{card_style}\n\n[Events]", 1)
        else:
            base = base + f"\n{bg_style}\n{card_style}\n"
    return base.rstrip() + "\n" + "\n".join(events) + "\n"


async def resolve_subtitle_burn_style(
    segments: list[dict[str, Any]],
    *,
    visual_direction: Optional[dict[str, Any]] = None,
    plan: Optional[dict[str, Any]] = None,
    scene_id: Optional[str] = None,
    style_overrides: Optional[dict[str, Any]] = None,
    subtitle_config: Optional[dict[str, Any]] = None,
    chapter_config: Optional[dict[str, Any]] = None,
    play_res_x: int = 1920,
    play_res_y: int = 1080,
    degradations: Optional[list[dict[str, Any]]] = None,
) -> dict[str, Any]:
    """R3-BE-2（#1）+ 全链路字幕烧录插件钩子。

    - 若 `subtitle_config.enabled == False` 且未开启章节标签，直接跳过烧录（保留字幕数据不销毁）；
    - 通过语义能力 `subtitle_style` 解析当前最高优先级插件（默认 `subtitle_builtin`，可被第三方插件热接管）；
    - 能力缺失时如实记入 `degradations` 并跳过字幕烧录，保证核心无字幕视频轨正常导出不崩溃。
    """
    from clipwright.schema.tool import ToolStatus
    from clipwright.tool import capabilities

    sub_cfg = dict(subtitle_config or {})
    chap_cfg = dict(chapter_config or {})
    if sub_cfg.get("enabled") is False and not (chap_cfg.get("chapter_tag_enabled") and chap_cfg.get("chapters")):
        return {"available": True, "skipped": True, "reason": "subtitles_disabled", "ass_content": ""}

    tool = capabilities.resolve("subtitle_style")
    if tool is None:
        entry = {
            "capability": "subtitle_style",
            "action": "skipped_burn_in",
            "reason": "capability_missing",
            "status": ToolStatus.NOT_FOUND.value,
        }
        if isinstance(degradations, list):
            degradations.append(entry)
        return {"available": False, "skipped": True, "ass_content": "", "degradation": entry}

    res = await tool.execute(
        segments=list(segments or []),
        visual_direction=visual_direction,
        plan=plan,
        scene_id=scene_id,
        style_overrides=style_overrides,
        subtitle_config=subtitle_config,
        chapter_config=chapter_config,
        play_res_x=play_res_x,
        play_res_y=play_res_y,
    )
    if getattr(res, "status", None) != ToolStatus.SUCCESS:
        entry = {
            "capability": "subtitle_style",
            "action": "skipped_burn_in",
            "reason": str(getattr(res, "error", "") or "subtitle_style_error"),
        }
        if isinstance(degradations, list):
            degradations.append(entry)
        return {"available": False, "skipped": True, "ass_content": "", "degradation": entry}

    out = dict(res.output or {})
    return {"available": True, "skipped": False, "tool_name": getattr(tool, "name", ""), **out}


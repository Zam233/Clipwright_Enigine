"""渲染期底板兜底（PRD §7.4 的落地实现）。

问题：MG 动画的透明层直接叠在实拍画面上，浅背景 + 白字时对比度只有 ~1.1:1，
人眼不可读。生成期已经做了「提示词要求 + 裸文本自动补投影」，但 LLM 仍可能
给出无底板、无投影的文本，或者背景恰好很亮。

这里做最后一公里：**在动画层下方合成一层只在文字附近出现的半透明黑底板**。
实现刻意避开复杂的 ffmpeg 滤镜图（`alphamerge` + `blend` + `lut` 在不同版本上
行为不一致，实测会把底板稀释成几乎不可见），改为：

1. 用 ffmpeg 把动画 MOV 解码成 RGBA 原始帧（管道，不落盘）；
2. 用 PIL 对 **alpha 通道**做形态学膨胀（`MaxFilter`）+ 高斯模糊 → 得到比文字
   大一圈的柔和遮罩；
3. 遮罩乘 `alpha` 强度，作为纯黑 RGBA 层的 alpha；
4. 写回 ffmpeg 编码成带 alpha 的 MOV（qtrle）。

是否启用由**背景亮度采样**决定（`sample_brightness`）：只有偏亮的画面才加底板，
深色画面保持原样，避免无谓压暗。
"""

from __future__ import annotations

import json
import math
import subprocess
from pathlib import Path
from typing import Iterable

from clipwright.config import logger

#: 默认参数（可被 settings 覆盖）
DEFAULT_SCRIM_ALPHA = 0.62
DEFAULT_SCRIM_GROW = 10          # 膨胀像素（底板比文字大一圈）
DEFAULT_SCRIM_BLUR = 6.0         # 柔和边缘
DEFAULT_LIGHT_THRESHOLD = 140    # 背景平均亮度（0-255）超过它就加底板


def _run(cmd: list[str], **kw) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, capture_output=True, **kw)


def probe_frame(path: str) -> tuple[int, int, float, float]:
    """返回 (宽, 高, 帧率, 时长)。"""
    r = _run([
        "ffprobe", "-v", "error", "-select_streams", "v:0",
        "-show_entries", "stream=width,height,r_frame_rate:format=duration",
        "-of", "json", path,
    ], text=True)
    try:
        data = json.loads(r.stdout or "{}")
        st = (data.get("streams") or [{}])[0]
        num, _, den = str(st.get("r_frame_rate") or "30/1").partition("/")
        fps = float(num) / float(den or 1) if float(den or 1) else 30.0
        return int(st.get("width") or 0), int(st.get("height") or 0), fps, float(
            (data.get("format") or {}).get("duration") or 0.0)
    except Exception:  # noqa: BLE001
        return 0, 0, 30.0, 0.0


def sample_brightness(video: str, at_sec: float) -> float:
    """抽一帧算平均亮度（0-255）。失败返回 -1（调用方据此跳过底板）。"""
    png = None
    try:
        import tempfile

        from PIL import Image

        with tempfile.NamedTemporaryFile(suffix=".png", delete=False) as fh:
            png = fh.name
        r = _run(["ffmpeg", "-y", "-loglevel", "error", "-ss", f"{max(0.0, at_sec):.3f}",
                  "-i", video, "-frames:v", "1", png])
        if r.returncode != 0:
            return -1.0
        img = Image.open(png).convert("L")
        hist = img.histogram()
        total = sum(hist) or 1
        return sum(i * c for i, c in enumerate(hist)) / total
    except Exception:  # noqa: BLE001
        return -1.0
    finally:
        if png:
            Path(png).unlink(missing_ok=True)


def _scrim_fps(fps: float) -> str:
    try:
        from clipwright.utils.timebase import FrameRate
        f = float(fps or 30.0)
        if f <= 0:
            f = 30.0
        return FrameRate.from_fps(f).name
    except Exception:
        return f"{float(fps or 30.0):.6f}"


def _read_exact(stream, n: int) -> bytes:
    """从管道精确读取 n 字节，避免单次 read() 短读截断完整帧。"""
    chunks: list[bytes] = []
    remaining = n
    while remaining > 0:
        chunk = stream.read(remaining)
        if not chunk:
            break
        chunks.append(chunk)
        remaining -= len(chunk)
    return b"".join(chunks)


def _split_alpha_regions(
    a_thresh,
    width: int,
    height: int,
    *,
    min_v_gap: int,
    min_h_gap: int,
) -> list[tuple[int, int, int, int]]:
    """通过行列投影把离散的 alpha 区域拆分成独立紧密包围盒，避免全局全屏黑箱。"""
    bbox = a_thresh.getbbox()
    if not bbox:
        return []
    bx0, by0, bx1, by1 = bbox
    raw = a_thresh.tobytes()

    # 1. 垂直分段（空行间距 >= min_v_gap 时切分）
    v_bands: list[tuple[int, int]] = []
    cur_start: int | None = None
    empty_run = 0
    last_active = by0
    for y in range(by0, by1):
        row = raw[y * width + bx0 : y * width + bx1]
        if row.strip(b"\x00"):
            if cur_start is None:
                cur_start = y
            last_active = y + 1
            empty_run = 0
        else:
            if cur_start is not None:
                empty_run += 1
                if empty_run >= min_v_gap:
                    v_bands.append((cur_start, last_active))
                    cur_start = None
                    empty_run = 0
    if cur_start is not None:
        v_bands.append((cur_start, last_active))

    # 2. 每个垂直段内做水平分段（按列投影）
    regions: list[tuple[int, int, int, int]] = []
    from PIL import Image

    for vy0, vy1 in v_bands:
        band = a_thresh.crop((bx0, vy0, bx1, vy1))
        trans = band.transpose(Image.Transpose.ROTATE_270)
        tw, th = trans.size  # tw = vy1 - vy0, th = bx1 - bx0
        t_raw = trans.tobytes()
        h_start: int | None = None
        h_empty = 0
        h_last = 0
        h_bands: list[tuple[int, int]] = []
        for col_idx in range(th):
            col = t_raw[col_idx * tw : (col_idx + 1) * tw]
            if col.strip(b"\x00"):
                if h_start is None:
                    h_start = col_idx
                h_last = col_idx + 1
                h_empty = 0
            else:
                if h_start is not None:
                    h_empty += 1
                    if h_empty >= min_h_gap:
                        h_bands.append((bx0 + h_start, bx0 + h_last))
                        h_start = None
                        h_empty = 0
        if h_start is not None:
            h_bands.append((bx0 + h_start, bx0 + h_last))
        for rx0, rx1 in h_bands:
            sub = a_thresh.crop((rx0, vy0, rx1, vy1)).getbbox()
            if sub:
                regions.append((rx0 + sub[0], vy0 + sub[1], rx0 + sub[2], vy0 + sub[3]))
    return regions


def scrim_frame(rgba, alpha: float = DEFAULT_SCRIM_ALPHA, grow: int = DEFAULT_SCRIM_GROW,
                blur: float = DEFAULT_SCRIM_BLUR):
    """把一帧动画（RGBA）转成「纯黑 + 柔和遮罩 alpha」的底板帧。"""
    from PIL import Image, ImageChops, ImageDraw, ImageFilter

    grow = max(0, int(grow))
    a = rgba.getchannel("A")
    factor = max(0.0, min(1.0, float(alpha)))

    # 阈值滤除微弱抗锯齿/阴影噪点（alpha < 12），避免首帧暴闪
    a_thresh = a.point(lambda p: p if p >= 12 else 0)
    if not a_thresh.getbbox():
        return Image.new("RGBA", rgba.size, (0, 0, 0, 0))

    w, h = rgba.size
    pad_x = int(max(12, grow * 3))
    pad_y = int(max(10, grow * 2))
    regions = _split_alpha_regions(
        a_thresh, w, h,
        min_v_gap=max(24, h // 20),
        min_h_gap=max(32, w // 20),
    )
    if not regions:
        return Image.new("RGBA", rgba.size, (0, 0, 0, 0))

    mask = Image.new("L", rgba.size, 0)
    canvas_area = max(1, w * h)
    drew_any = False
    for rx0, ry0, rx1, ry1 in regions:
        # 跳过占画幅 > 55% 的全屏级包围盒（避免退化为全屏黑箱）
        if ((rx1 - rx0) * (ry1 - ry0)) / canvas_area > 0.55:
            continue
        peak_alpha = a_thresh.crop((rx0, ry0, rx1, ry1)).getextrema()[1]
        if peak_alpha < 12:
            continue
        fill_alpha = int(round(factor * 255 * min(1.0, peak_alpha / 255.0)))
        if fill_alpha <= 0:
            continue
        left = max(0, rx0 - pad_x)
        top = max(0, ry0 - pad_y)
        right = min(w, rx1 + pad_x)
        bottom = min(h, ry1 + pad_y)
        radius = max(6, min(28, (bottom - top) // 3))
        card = Image.new("L", rgba.size, 0)
        ImageDraw.Draw(card).rounded_rectangle(
            [left, top, right, bottom], radius=radius, fill=fill_alpha,
        )
        mask = ImageChops.lighter(mask, card)
        drew_any = True

    if not drew_any:
        return Image.new("RGBA", rgba.size, (0, 0, 0, 0))

    if blur and blur > 0:
        mask = mask.filter(ImageFilter.GaussianBlur(radius=float(blur)))

    scrim = Image.new("RGBA", rgba.size, (0, 0, 0, 0))
    scrim.putalpha(mask)
    return scrim


def build_scrim_mov(
    src_mov: str, out_mov: str, *,
    alpha: float = DEFAULT_SCRIM_ALPHA,
    grow: int = DEFAULT_SCRIM_GROW,
    blur: float = DEFAULT_SCRIM_BLUR,
    timeout: float = 600.0,
) -> str | None:
    """用动画 MOV 的 alpha 生成同尺寸/同帧率/同时长的底板 MOV。"""
    from PIL import Image

    width, height, fps, duration = probe_frame(src_mov)
    if width <= 0 or height <= 0:
        logger.warning("Scrim: 无法读取 %s 尺寸，跳过底板", src_mov)
        return None
    frame_bytes = width * height * 4
    out = Path(out_mov)
    out.parent.mkdir(parents=True, exist_ok=True)

    decode = ["ffmpeg", "-v", "error", "-i", src_mov, "-f", "rawvideo",
              "-pix_fmt", "rgba", "-"]
    encode = [
        "ffmpeg", "-y", "-loglevel", "error",
        "-f", "rawvideo", "-pix_fmt", "rgba", "-s", f"{width}x{height}",
        "-r", _scrim_fps(fps), "-i", "-",
        "-c:v", "qtrle", "-pix_fmt", "argb", str(out),
    ]
    dec = None
    enc = None
    try:
        dec = subprocess.Popen(decode, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        enc = subprocess.Popen(encode, stdin=subprocess.PIPE, stderr=subprocess.DEVNULL)
        assert dec.stdout is not None and enc.stdin is not None
        frames = 0
        while True:
            buf = _read_exact(dec.stdout, frame_bytes)
            if not buf or len(buf) < frame_bytes:
                break
            img = Image.frombytes("RGBA", (width, height), buf)
            enc.stdin.write(scrim_frame(img, alpha=alpha, grow=grow, blur=blur).tobytes())
            frames += 1
            if frames > 20000:  # 防御：异常输入不至于无限循环
                break
        dec.stdout.close()
        dec.wait(timeout=timeout)
        enc.stdin.close()
        enc.wait(timeout=timeout)
        if frames == 0 or enc.returncode != 0 or not out.exists():
            logger.warning("Scrim: 底板 MOV 生成失败（frames=%d rc=%s）", frames, enc.returncode)
            out.unlink(missing_ok=True)
            return None
        logger.info("Scrim: 生成底板 %s（%d 帧，alpha=%.2f grow=%d）", out.name, frames, alpha, grow)
        return str(out)
    except Exception as e:  # noqa: BLE001
        logger.warning("Scrim: 底板生成异常: %s", e)
        for proc in (dec, enc):
            if proc is not None and proc.poll() is None:
                try:
                    proc.kill()
                except Exception:
                    pass
        out.unlink(missing_ok=True)
        return None


def settings_of() -> dict[str, float | int | bool]:
    """从 settings 取底板参数（缺失时用本模块默认）。"""
    try:
        from clipwright.config import settings

        return {
            "enabled": bool(getattr(settings, "animation_render_scrim", True)),
            "alpha": float(getattr(settings, "animation_scrim_alpha", DEFAULT_SCRIM_ALPHA)),
            "grow": int(getattr(settings, "animation_scrim_grow", DEFAULT_SCRIM_GROW)),
            "blur": float(getattr(settings, "animation_scrim_blur", DEFAULT_SCRIM_BLUR)),
            "light_threshold": float(
                getattr(settings, "animation_scrim_light_threshold", DEFAULT_LIGHT_THRESHOLD)),
        }
    except Exception:  # noqa: BLE001
        return {"enabled": True, "alpha": DEFAULT_SCRIM_ALPHA, "grow": DEFAULT_SCRIM_GROW,
                "blur": DEFAULT_SCRIM_BLUR, "light_threshold": DEFAULT_LIGHT_THRESHOLD}


def should_scrim(video: str, at_sec: float, light_threshold: float | None = None) -> bool:
    """背景亮度是否高到需要底板（采样失败时保守返回 False）。"""
    cfg = settings_of()
    threshold = float(cfg["light_threshold"] if light_threshold is None else light_threshold)
    lum = sample_brightness(video, at_sec)
    if lum < 0:
        return False
    return lum >= threshold


def bake_scrim_into_mov(
    src_mov: str, out_mov: str, *,
    alpha: float = DEFAULT_SCRIM_ALPHA,
    grow: int = DEFAULT_SCRIM_GROW,
    blur: float = DEFAULT_SCRIM_BLUR,
    timeout: float = 600.0,
) -> str | None:
    """把底板**烧进**动画 MOV（Python 侧逐帧 alpha 合成）。

    为什么不在 ffmpeg 里叠两层 overlay：实测「scrim 层 + 动画层」两次 overlay 时
    第一层会被吞掉（背景亮度回到未加底板的状态）。逐帧用 PIL 合成只依赖一条
    编解码管道，行为确定、可单测，渲染链路完全不用改滤镜图。
    """
    from PIL import Image

    width, height, fps, _duration = probe_frame(src_mov)
    if width <= 0 or height <= 0:
        logger.warning("Scrim: 无法读取 %s 尺寸，跳过烘焙", src_mov)
        return None
    frame_bytes = width * height * 4
    out = Path(out_mov)
    out.parent.mkdir(parents=True, exist_ok=True)
    decode = ["ffmpeg", "-v", "error", "-i", src_mov, "-f", "rawvideo",
              "-pix_fmt", "rgba", "-"]
    encode = ["ffmpeg", "-y", "-loglevel", "error",
              "-f", "rawvideo", "-pix_fmt", "rgba", "-s", f"{width}x{height}",
              "-r", _scrim_fps(fps), "-i", "-",
              "-c:v", "qtrle", "-pix_fmt", "argb", str(out)]
    dec = None
    enc = None
    try:
        dec = subprocess.Popen(decode, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        enc = subprocess.Popen(encode, stdin=subprocess.PIPE, stderr=subprocess.DEVNULL)
        assert dec.stdout is not None and enc.stdin is not None
        frames = 0
        while True:
            buf = _read_exact(dec.stdout, frame_bytes)
            if not buf or len(buf) < frame_bytes:
                break
            img = Image.frombytes("RGBA", (width, height), buf)
            # 顺序很重要：底板在下、动画在上（alpha_composite 是把参数叠到 self 上）
            merged = scrim_frame(img, alpha=alpha, grow=grow, blur=blur)
            merged.alpha_composite(img)
            enc.stdin.write(merged.tobytes())
            frames += 1
            if frames > 20000:
                break
        dec.stdout.close()
        dec.wait(timeout=timeout)
        enc.stdin.close()
        enc.wait(timeout=timeout)
        if frames == 0 or enc.returncode != 0 or not out.exists():
            logger.warning("Scrim: 烘焙失败（frames=%d rc=%s）", frames, enc.returncode)
            out.unlink(missing_ok=True)
            return None
        logger.info("Scrim: 已烘焙底板 %s（%d 帧 alpha=%.2f）", out.name, frames, alpha)
        return str(out)
    except Exception as e:  # noqa: BLE001
        logger.warning("Scrim: 烘焙异常: %s", e)
        for proc in (dec, enc):
            if proc is not None and proc.poll() is None:
                try:
                    proc.kill()
                except Exception:
                    pass
        out.unlink(missing_ok=True)
        return None


def sample_overlay_luma(mov: str) -> float:
    """采样动画 MOV 中段不透明前景像素的平均亮度（0-255）。失败或全透明返回 -1。"""
    png = None
    try:
        import tempfile
        from PIL import Image

        if not mov or not Path(mov).is_file():
            return -1.0
        _w, _h, _fps, dur = probe_frame(mov)
        at = max(0.0, dur * 0.5) if dur > 0 else 0.0
        with tempfile.NamedTemporaryFile(suffix=".png", delete=False) as fh:
            png = fh.name
        r = _run([
            "ffmpeg", "-y", "-loglevel", "error",
            "-ss", f"{at:.3f}", "-i", mov,
            "-frames:v", "1", "-pix_fmt", "rgba", png,
        ])
        if r.returncode != 0:
            return -1.0
        with Image.open(png) as im:
            rgba = im.convert("RGBA")
            w, h = rgba.size
            if w > 320:
                rgba = rgba.resize((320, max(1, int(h * 320 / w))), Image.Resampling.BILINEAR)
            data = rgba.tobytes()
        total = 0.0
        count = 0
        for idx in range(0, len(data), 4):
            a = data[idx + 3]
            if a < 64:
                continue
            r_c, g_c, b_c = data[idx], data[idx + 1], data[idx + 2]
            total += 0.299 * r_c + 0.587 * g_c + 0.114 * b_c
            count += 1
        return (total / count) if count > 0 else -1.0
    except Exception:  # noqa: BLE001
        return -1.0
    finally:
        if png:
            Path(png).unlink(missing_ok=True)


def needs_dark_scrim(
    video: str,
    mov: str,
    at_sec: float,
    light_threshold: float = DEFAULT_LIGHT_THRESHOLD,
    *,
    dark_fg_threshold: float = 115.0,
) -> bool:
    """判定亮背景上的动画是否真的需要深色底板。

    背景偏亮且前景本身已是深色字/深色图形（如暖纸手绘风深墨文字）时，
    烘焙黑色 scrim 会把「浅底深字」毁成「黑框黑字」，必须跳过。
    """
    if not should_scrim(video, at_sec, light_threshold):
        return False
    fg_luma = sample_overlay_luma(mov)
    if 0.0 <= fg_luma < float(dark_fg_threshold):
        return False
    return True


__all__ = [
    "DEFAULT_LIGHT_THRESHOLD",
    "DEFAULT_SCRIM_ALPHA",
    "DEFAULT_SCRIM_BLUR",
    "DEFAULT_SCRIM_GROW",
    "bake_scrim_into_mov",
    "build_scrim_mov",
    "needs_dark_scrim",
    "probe_frame",
    "sample_brightness",
    "sample_overlay_luma",
    "scrim_frame",
    "settings_of",
    "should_scrim",
]

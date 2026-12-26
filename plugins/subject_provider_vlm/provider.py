"""VLM 多模态主体检测 Provider（M4 B4.5）。

- 将采样帧拼成带 0..1 归一化网格标尺的 Contact Sheet；
- 单次调用 ``LLMService``（默认 ``role=\"vision\"``）输出每帧 persons/faces/salient_regions；
- 兼容结构化 ``observations`` 与扁平 ``{subject_anchor, boxes}`` 两种响应形状；
- 失败可抛异常，由核心 ``frame_subject_detect`` 工具回落或给出诊断。
"""
from __future__ import annotations

import asyncio
import base64
import json
import math
import re
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Any, Optional

from clipwright.providers.subject_base import (
    VALID_ANCHORS,
    FrameSubjectObservation,
    NormalizedBox,
    SampledFrame,
    SubjectDetectionResult,
    SubjectDetectorProvider,
)

VLM_CONFIG_SCHEMA: dict[str, Any] = {
    "max_grid_frames": {
        "type": "integer",
        "label": "Contact Sheet 最大帧数",
        "default": 9,
        "min": 1,
        "max": 16,
        "description": "单次多模态调用最多拼接的采样帧数量",
    },
    "model_role": {
        "type": "string",
        "label": "模型角色",
        "default": "vision",
        "description": "LLMService 角色绑定名（默认 vision）",
    },
    "detect_gestures_and_props": {
        "type": "boolean",
        "label": "检测手势与道具",
        "default": True,
    },
}

_IMAGE_EXTS = frozenset({".png", ".jpg", ".jpeg", ".webp", ".bmp", ".gif"})
_THINK_RE = re.compile(r"<think>.*?</think>", re.DOTALL | re.IGNORECASE)


def _resolve_bin(kind: str) -> str:
    try:
        from clipwright.tool.video import resolve_ffmpeg, resolve_ffprobe

        return resolve_ffmpeg() if kind == "ffmpeg" else resolve_ffprobe()
    except Exception:  # noqa: BLE001 — 退化为 PATH
        return kind


def _probe_video(path: Path) -> dict[str, Any]:
    if path.suffix.lower() in _IMAGE_EXTS:
        from PIL import Image

        with Image.open(path) as im:
            w, h = im.size
        return {"width": int(w), "height": int(h), "duration_sec": 0.0, "is_image": True}
    try:
        proc = subprocess.run(
            [
                _resolve_bin("ffprobe"),
                "-v",
                "error",
                "-print_format",
                "json",
                "-show_format",
                "-show_streams",
                str(path),
            ],
            capture_output=True,
            text=True,
            timeout=30,
        )
        data = json.loads(proc.stdout or "{}") if proc.returncode == 0 else {}
    except Exception:  # noqa: BLE001
        data = {}
    streams = data.get("streams") or []
    fmt = data.get("format") or {}
    video = next((s for s in streams if s.get("codec_type") == "video"), {})
    dur = 0.0
    for cand in (fmt.get("duration"), video.get("duration")):
        try:
            if cand is not None and float(cand) > 0:
                dur = float(cand)
                break
        except (TypeError, ValueError):
            continue
    return {
        "width": int(video.get("width") or 0),
        "height": int(video.get("height") or 0),
        "duration_sec": round(dur, 3),
        "is_image": False,
    }


def _extract_frames(
    video_path: Path,
    start_sec: Optional[float],
    end_sec: Optional[float],
    max_frames: int,
    out_dir: Path,
) -> tuple[list[SampledFrame], dict[str, Any]]:
    probe = _probe_video(video_path)
    out_dir.mkdir(parents=True, exist_ok=True)
    from PIL import Image

    if probe.get("is_image"):
        w, h = int(probe["width"]), int(probe["height"])
        return (
            [
                SampledFrame(
                    time_sec=round(float(start_sec or 0.0), 3),
                    image_path=str(video_path),
                    width=w,
                    height=h,
                    frame_index=0,
                    shot_index=0,
                )
            ],
            probe,
        )
    duration = float(probe.get("duration_sec") or 0.0)
    win_s = 0.0 if start_sec is None else max(0.0, float(start_sec))
    win_e = (duration if duration > 0 else win_s + 1.0) if end_sec is None else float(end_sec)
    if duration > 0:
        win_s = min(win_s, duration)
        win_e = min(win_e, duration)
    if win_e <= win_s:
        win_e = win_s + max(0.1, 0.5)
    span = max(0.05, win_e - win_s)
    n = min(max(1, int(max_frames)), max(2, int(math.ceil(span)) + 1))
    ffmpeg = _resolve_bin("ffmpeg")
    pattern = out_dir / "frame_%03d.png"
    fps = max(0.1, n / span)
    cmd = [
        ffmpeg,
        "-y",
        "-loglevel",
        "error",
        "-ss",
        f"{win_s:.3f}",
        "-t",
        f"{span:.3f}",
        "-i",
        str(video_path),
        "-vf",
        f"fps={fps:.6f}",
        "-frames:v",
        str(n),
        str(pattern),
    ]
    try:
        subprocess.run(cmd, capture_output=True, text=True, timeout=90)
    except Exception:  # noqa: BLE001
        pass
    extracted = sorted(out_dir.glob("frame_*.png"))
    if not extracted:
        for idx in range(n):
            t = win_s + idx * span / max(1, n)
            target = out_dir / f"frame_{idx + 1:03d}.png"
            c = [
                ffmpeg,
                "-y",
                "-loglevel",
                "error",
                "-ss",
                f"{t:.3f}",
                "-i",
                str(video_path),
                "-frames:v",
                "1",
                "-hide_banner",
                str(target),
            ]
            try:
                proc = subprocess.run(c, capture_output=True, text=True, timeout=60)
            except Exception:  # noqa: BLE001
                continue
            if proc.returncode == 0 and target.is_file() and target.stat().st_size > 0:
                continue
        extracted = sorted(out_dir.glob("frame_*.png"))
    frames: list[SampledFrame] = []
    for idx, p in enumerate(extracted[:n]):
        try:
            with Image.open(p) as im:
                w, h = im.size
        except Exception:  # noqa: BLE001
            continue
        t = win_s + idx * span / max(1, n)
        frames.append(
            SampledFrame(
                time_sec=round(min(win_e, max(win_s, t)), 3),
                image_path=str(p),
                width=int(w),
                height=int(h),
                frame_index=idx,
                shot_index=0,
            )
        )
    return frames, probe


def _parse_json_payload(raw: str) -> Optional[dict[str, Any]]:
    text = _THINK_RE.sub("", str(raw or "")).strip()
    if not text:
        return None
    if text.startswith("```"):
        lines = [ln for ln in text.splitlines() if not ln.strip().startswith("```")]
        text = "\n".join(lines).strip()
    start, end = text.find("{"), text.rfind("}")
    if start < 0 or end <= start:
        return None
    try:
        parsed = json.loads(text[start : end + 1])
    except (json.JSONDecodeError, ValueError):
        return None
    return parsed if isinstance(parsed, dict) else None


def _parse_boxes(raw: Any, *, default_label: str) -> list[NormalizedBox]:
    if not isinstance(raw, list):
        return []
    out: list[NormalizedBox] = []
    for item in raw:
        box = NormalizedBox.from_raw(item, default_label=default_label, default_conf=0.8)
        if box is None:
            continue
        if box.w <= 0.0 or box.h <= 0.0:
            continue
        out.append(box)
    return out


class VlmSubjectDetectorProvider(SubjectDetectorProvider):
    """VLM 多模态主体检测 Provider（id=vlm_vision, priority=60, is_local=False）。"""

    provider_id = "vlm_vision"
    display_name = "VLM 多模态视觉（vision）"
    priority = 60
    is_local = False
    config_schema: dict[str, Any] = VLM_CONFIG_SCHEMA
    capabilities: dict[str, Any] = {
        "local": False,
        "priority": 60,
        "supports_frames": True,
        "supports_video": True,
        "vision": True,
        "max_frames": 16,
    }

    def __init__(
        self,
        config: dict[str, Any] | None = None,
        *,
        max_grid_frames: int = 9,
        model_role: str = "vision",
        detect_gestures_and_props: bool = True,
    ) -> None:
        self.max_grid_frames = int(max_grid_frames)
        self.model_role = str(model_role or "vision")
        self.detect_gestures_and_props = bool(detect_gestures_and_props)
        if config:
            self.configure(config)

    def configure(self, config: dict[str, Any] | None) -> None:
        if not isinstance(config, dict):
            return
        src = config.get("fields") if isinstance(config.get("fields"), dict) else config
        if "max_grid_frames" in src:
            try:
                self.max_grid_frames = max(1, min(16, int(src["max_grid_frames"])))
            except (TypeError, ValueError):
                pass
        if "model_role" in src and str(src.get("model_role") or "").strip():
            self.model_role = str(src["model_role"]).strip()
        if "detect_gestures_and_props" in src:
            val = src["detect_gestures_and_props"]
            if isinstance(val, str):
                self.detect_gestures_and_props = val.strip().lower() not in (
                    "false",
                    "0",
                    "no",
                    "off",
                )
            else:
                self.detect_gestures_and_props = bool(val)

    def is_available(self) -> bool:
        """存在 vision / 主模型凭据绑定即视为可调用（真实调用失败由核心回落）。"""
        try:
            from clipwright.services import provider_sources as ps

            bound = ps.resolve(self.model_role or "vision")
            if isinstance(bound, dict) and (
                bound.get("api_key") or bound.get("base_url") or bound.get("provider")
            ):
                return True
        except Exception:  # noqa: BLE001
            pass
        try:
            from clipwright.config import settings

            role = self.model_role or "vision"
            if role == "vision":
                return bool(
                    getattr(settings, "vision_llm_api_key", None)
                    or getattr(settings, "llm_api_key", None)
                    or getattr(settings, "vision_llm_base_url", None)
                    or getattr(settings, "llm_base_url", None)
                )
            return bool(
                getattr(settings, "llm_api_key", None) or getattr(settings, "llm_base_url", None)
            )
        except Exception:  # noqa: BLE001
            return False

    def _resolve_model(self) -> Optional[str]:
        try:
            from clipwright.services import provider_sources as ps

            bound = ps.resolve(self.model_role or "vision")
            if isinstance(bound, dict) and bound.get("model"):
                model = str(bound.get("model")).strip()
                if model:
                    return model
        except Exception:  # noqa: BLE001
            pass
        try:
            from clipwright.config import settings

            if (self.model_role or "vision") == "vision":
                model = getattr(settings, "vision_llm_model", None) or getattr(
                    settings, "llm_model", None
                )
            else:
                model = getattr(settings, "llm_model", None)
            return str(model).strip() if model else None
        except Exception:  # noqa: BLE001
            return None

    def _build_contact_sheet(self, frames: list[SampledFrame], out_path: Path) -> Path:
        """把采样帧拼成带 0..1 归一化网格标尺的 Contact Sheet。"""
        from PIL import Image, ImageDraw

        if not frames:
            raise RuntimeError("没有可用的采样帧用于构造 Contact Sheet")
        n = len(frames)
        cols = 1 if n == 1 else (2 if n <= 4 else 3)
        rows = max(1, int(math.ceil(n / cols)))
        cw, ch = 320, 180
        header = 20
        sheet_w, sheet_h = cols * cw, rows * (ch + header)
        sheet = Image.new("RGB", (sheet_w, sheet_h), (16, 20, 30))
        draw = ImageDraw.Draw(sheet)
        for idx, frame in enumerate(frames):
            r, c = divmod(idx, cols)
            ox, oy = c * cw, r * (ch + header)
            draw.rectangle([ox, oy, ox + cw - 1, oy + header], fill=(28, 36, 52))
            draw.text(
                (ox + 4, oy + 3),
                f"frame {idx} | t={float(frame.time_sec):.2f}s | 0..1 grid",
                fill=(230, 236, 245),
            )
            try:
                with Image.open(frame.image_path) as im:
                    cell = im.convert("RGB").resize((cw, ch))
                sheet.paste(cell, (ox, oy + header))
            except Exception:  # noqa: BLE001
                draw.rectangle([ox, oy + header, ox + cw, oy + header + ch], fill=(30, 30, 30))
            # 0..1 归一化网格标尺
            for frac, lab in ((0.25, "0.25"), (0.5, "0.5"), (0.75, "0.75")):
                gx = ox + int(cw * frac)
                gy = oy + header + int(ch * frac)
                draw.line([(gx, oy + header), (gx, oy + header + ch)], fill=(255, 215, 64), width=1)
                draw.line([(ox, gy), (ox + cw, gy)], fill=(255, 215, 64), width=1)
                draw.text((gx + 2, oy + header + 2), lab, fill=(255, 235, 120))
                draw.text((ox + 2, gy + 2), lab, fill=(255, 235, 120))
            draw.text((ox + 2, oy + header + ch - 12), "0.0", fill=(255, 235, 120))
            draw.text((ox + cw - 22, oy + header + ch - 12), "1.0", fill=(255, 235, 120))
            draw.rectangle([ox, oy, ox + cw - 1, oy + header + ch - 1], outline=(90, 105, 130))
        out_path.parent.mkdir(parents=True, exist_ok=True)
        sheet.save(out_path, format="PNG")
        return out_path

    def _build_prompt(self, frames: list[SampledFrame]) -> str:
        frame_desc = ", ".join(
            f"frame {i} (t={float(f.time_sec):.2f}s)" for i, f in enumerate(frames)
        )
        extra = (
            "Also report gestures and props (salient_regions) when visible."
            if self.detect_gestures_and_props
            else "Only report persons and faces; leave salient_regions empty."
        )
        return (
            "Analyze this contact sheet of sampled video frames with normalized 0..1 grid rulers. "
            f"Frames: {frame_desc}. "
            "Detect all main subjects per frame and return normalized boxes x, y, w, h in [0, 1]. "
            f"{extra} "
            'Output strict JSON only: {"observations":[{"time_sec":0.0,'
            '"persons":[{"x":0.0,"y":0.0,"w":0.1,"h":0.1,"confidence":0.9,"label":"person"}],'
            '"faces":[{"x":0.0,"y":0.0,"w":0.1,"h":0.1,"confidence":0.9,"label":"face"}],'
            '"salient_regions":[{"x":0.0,"y":0.0,"w":0.1,"h":0.1,"confidence":0.8,"label":"prop"}],'
            '"notes":"brief composition note"}]}'
        )

    async def _call_vision(
        self,
        contact_sheet: Path,
        frames: list[SampledFrame],
    ) -> dict[str, Any]:
        from clipwright.services.llm import LLMService

        b64 = base64.b64encode(contact_sheet.read_bytes()).decode("ascii")
        prompt = self._build_prompt(frames)
        messages = [
            {
                "role": "system",
                "content": "你是多模态主体检测器，只输出严格 JSON（observations / persons / faces / salient_regions）。",
            },
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": prompt},
                    {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{b64}"}},
                ],
            },
        ]
        model = self._resolve_model()
        svc = LLMService()
        # 若存在 vision 角色源绑定，尝试按角色构造独立客户端；
        # 在 StubLLMRouter 测试环境该构造会被拦截，静默跳过并由 stub 的 generate 接管。
        try:
            from clipwright.services import provider_sources as ps

            bound = ps.resolve(self.model_role or "vision")
            if isinstance(bound, dict) and (bound.get("provider") or bound.get("api_key")):
                built = LLMService.build_client(
                    provider=str(bound.get("provider") or ""),
                    api_key=str(bound.get("api_key") or ""),
                    model=str(bound.get("model") or model or ""),
                    base_url=str(bound.get("base_url") or ""),
                    role=self.model_role or "vision",
                )
                if built is not None:
                    svc._client = built
        except Exception:  # noqa: BLE001 — stub 环境或未配置时继续走默认
            pass
        resp = await svc.generate(messages=messages, model=model)
        if getattr(resp, "success", True) is False:
            err = str(getattr(resp, "error", "") or getattr(resp, "content", "") or "VLM 失败")
            raise RuntimeError(f"vision 调用失败: {err[:200]}")
        raw = str(getattr(resp, "content", "") or "")
        payload = _parse_json_payload(raw)
        if payload is None:
            raise RuntimeError("vision 返回非合法 JSON")
        return payload

    def _parse_payload(
        self,
        payload: dict[str, Any],
        frames: list[SampledFrame],
    ) -> tuple[list[FrameSubjectObservation], str]:
        hint_anchor = str(
            payload.get("subject_anchor") or payload.get("anchor") or ""
        ).strip().lower()
        if hint_anchor not in VALID_ANCHORS:
            hint_anchor = ""

        def _obs_from_dict(item: dict[str, Any], fallback_time: float, default_frame_idx: int) -> FrameSubjectObservation:
            persons_raw = item.get("persons") or item.get("people") or []
            faces_raw = item.get("faces") or []
            salient_raw = (
                item.get("salient_regions")
                or item.get("regions")
                or item.get("salient")
                or []
            )
            gestures_raw = item.get("gestures") or []
            props_raw = item.get("props") or []
            boxes_raw = item.get("boxes") or item.get("subjects") or []
            persons = _parse_boxes(persons_raw, default_label="person")
            if not persons and isinstance(boxes_raw, list):
                persons = _parse_boxes(boxes_raw, default_label="person")
            faces = _parse_boxes(faces_raw, default_label="face")
            salient = _parse_boxes(salient_raw, default_label="salient")
            gestures = _parse_boxes(gestures_raw, default_label="gesture")
            props = _parse_boxes(props_raw, default_label="prop")
            if not self.detect_gestures_and_props:
                gestures = []
                props = []
            raw_t = item.get("time_sec", item.get("time", fallback_time))
            try:
                t_sec = float(raw_t)
            except (TypeError, ValueError):
                t_sec = float(fallback_time)
            raw_fi = item.get("frame_index", default_frame_idx)
            try:
                fi = int(raw_fi)
            except (TypeError, ValueError):
                fi = default_frame_idx
            return FrameSubjectObservation(
                time_sec=round(t_sec, 3),
                persons=persons,
                faces=faces,
                salient_regions=salient,
                gestures=gestures,
                props=props,
                notes=str(item.get("notes") or ""),
                frame_index=fi,
            )

        observations: list[FrameSubjectObservation] = []
        raw_obs = payload.get("observations")
        if not isinstance(raw_obs, list):
            raw_obs = payload.get("frames")
        if isinstance(raw_obs, list) and raw_obs:
            for idx, item in enumerate(raw_obs):
                if not isinstance(item, dict):
                    continue
                fallback_t = frames[idx].time_sec if idx < len(frames) else 0.0
                if not hint_anchor and str(item.get("subject_anchor") or "").lower() in VALID_ANCHORS:
                    hint_anchor = str(item.get("subject_anchor")).lower()
                observations.append(_obs_from_dict(item, fallback_t, idx))
        else:
            # 扁平响应：{subject_anchor, boxes/persons/faces/salient_regions}
            base = _obs_from_dict(payload, frames[0].time_sec if frames else 0.0, 0)
            if frames:
                for idx, frame in enumerate(frames):
                    copy = base.model_copy(deep=True)
                    copy.time_sec = round(float(frame.time_sec), 3)
                    copy.frame_index = frame.frame_index
                    copy.shot_index = frame.shot_index
                    observations.append(copy)
            else:
                observations.append(base)
        if observations:
            observations[0].notes = observations[0].notes or str(payload.get("notes") or "")
        return observations, hint_anchor

    async def _detect_with_hint(
        self,
        frames: list[SampledFrame],
        hints: dict[str, Any] | None = None,
    ) -> tuple[list[FrameSubjectObservation], str]:
        if not frames:
            raise RuntimeError("vlm_vision 未收到采样帧")
        tmp_dir = Path(tempfile.mkdtemp(prefix="cw_vlm_sheet_"))
        try:
            sheet_path = tmp_dir / "contact_sheet.png"
            await asyncio.to_thread(self._build_contact_sheet, frames, sheet_path)
            payload = await self._call_vision(sheet_path, frames)
            observations, hint = self._parse_payload(payload, frames)
            if not observations:
                raise RuntimeError("vision 未返回可解析的主体观测")
            return observations, hint
        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)

    async def detect_frames(
        self,
        frames: list[SampledFrame],
        hints: dict[str, Any] | None = None,
    ) -> list[FrameSubjectObservation]:
        observations, _hint = await self._detect_with_hint(frames, hints)
        return observations

    async def detect(
        self,
        video_path: str,
        start_sec: float | None = None,
        end_sec: float | None = None,
        hints: dict[str, Any] | None = None,
    ) -> SubjectDetectionResult:
        vp = Path(str(video_path or ""))
        if not vp.is_file():
            raise FileNotFoundError(f"视频文件不存在: {vp}")
        max_frames = max(1, min(16, int(self.max_grid_frames or 9)))
        # 兼顾耗时与多帧覆盖：默认最多取 6 帧拼网格
        sample_n = min(max_frames, 6)
        tmp_dir = Path(tempfile.mkdtemp(prefix="cw_vlm_frames_"))
        try:
            frames, probe = await asyncio.to_thread(
                _extract_frames, vp, start_sec, end_sec, sample_n, tmp_dir
            )
            if not frames:
                raise RuntimeError(f"视频抽帧失败: {vp}")
            observations, hint_anchor = await self._detect_with_hint(frames, hints)
            win_s = float(frames[0].time_sec) if frames else float(start_sec or 0.0)
            win_e = (
                float(end_sec)
                if end_sec is not None
                else float(probe.get("duration_sec") or (frames[-1].time_sec if frames else win_s))
            )
            return SubjectDetectionResult(
                available=True,
                provider=self.provider_id,
                video_path=str(vp),
                width=int(probe.get("width") or (frames[0].width if frames else 0)),
                height=int(probe.get("height") or (frames[0].height if frames else 0)),
                duration_sec=round(float(probe.get("duration_sec") or 0.0), 3),
                start_sec=round(win_s, 3),
                end_sec=round(win_e, 3),
                observations=observations,
                hint_anchor=hint_anchor,
                diagnostics=[f"contact_sheet_frames={len(frames)}", f"role={self.model_role}"],
            )
        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)


__all__ = ["VLM_CONFIG_SCHEMA", "VlmSubjectDetectorProvider"]

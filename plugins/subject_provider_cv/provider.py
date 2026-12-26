"""OpenCV / MediaPipe 本地主体检测 Provider（M4 B4.4）。

- 懒加载本地视觉依赖：仅在实际可用性探测 / 检测时才导入，模块导入本身零重量级依赖；
- 优先尝试 MediaPipe（若已安装）与 OpenCV Haar 级联（若当前 OpenCV 版本仍提供），
  否则以通用像素算法（背景估计 + 前景连通域 + 肤色/轮廓分割）输出归一化 faces/persons；
- 不依赖文件名或固定坐标特判，纯背景/无主体画面不会误报人物。
"""
from __future__ import annotations

import asyncio
import importlib
import sys
from pathlib import Path
from typing import Any, Optional

from clipwright.providers.subject_base import (
    FrameSubjectObservation,
    NormalizedBox,
    SampledFrame,
    SubjectDetectorProvider,
)

CV_CONFIG_SCHEMA: dict[str, Any] = {
    "backend": {
        "type": "string",
        "label": "检测后端",
        "default": "auto",
        "options": ["auto", "mediapipe", "opencv"],
        "description": "auto 优先 MediaPipe（若已安装），缺失时自动回落到 OpenCV",
    },
    "min_confidence": {
        "type": "number",
        "label": "最低置信度",
        "default": 0.35,
        "min": 0.0,
        "max": 1.0,
    },
    "enable_pose": {
        "type": "boolean",
        "label": "启用人姿/躯干估计",
        "default": True,
    },
}


def _lazy_module(name: str) -> Any:
    """按调用时刻动态导入可选依赖（兼容 sys.modules 置 None 的降级测试）。"""
    if name in sys.modules and sys.modules[name] is None:
        return None
    try:
        return importlib.import_module(name)
    except Exception:  # noqa: BLE001 — 缺失/损坏的依赖视为不可用
        return None


def _iou(a: tuple[float, float, float, float], b: tuple[float, float, float, float]) -> float:
    ax0, ay0, ax1, ay1 = a
    bx0, by0, bx1, by1 = b
    ix = max(0.0, min(ax1, bx1) - max(ax0, bx0))
    iy = max(0.0, min(ay1, by1) - max(ay0, by0))
    inter = ix * iy
    if inter <= 0:
        return 0.0
    area_a = max(0.0, (ax1 - ax0) * (ay1 - ay0))
    area_b = max(0.0, (bx1 - bx0) * (by1 - by0))
    union = area_a + area_b - inter
    return inter / union if union > 0 else 0.0


class CvSubjectDetectorProvider(SubjectDetectorProvider):
    """本地离线主体检测 Provider（id=cv_local, priority=100, is_local=True）。"""

    provider_id = "cv_local"
    display_name = "OpenCV / MediaPipe (本地)"
    priority = 100
    is_local = True
    config_schema: dict[str, Any] = CV_CONFIG_SCHEMA
    capabilities: dict[str, Any] = {
        "local": True,
        "priority": 100,
        "backends": ["mediapipe", "opencv"],
        "supports_frames": True,
    }

    def __init__(
        self,
        config: dict[str, Any] | None = None,
        *,
        backend: str = "auto",
        min_confidence: float = 0.35,
        enable_pose: bool = True,
    ) -> None:
        self.backend = str(backend or "auto").strip().lower()
        self.min_confidence = float(min_confidence)
        self.enable_pose = bool(enable_pose)
        if config:
            self.configure(config)

    def configure(self, config: dict[str, Any] | None) -> None:
        if not isinstance(config, dict):
            return
        src = config.get("fields") if isinstance(config.get("fields"), dict) else config
        if "backend" in src and str(src.get("backend") or "").strip():
            self.backend = str(src.get("backend")).strip().lower()
        if "min_confidence" in src:
            try:
                self.min_confidence = max(0.0, min(1.0, float(src["min_confidence"])))
            except (TypeError, ValueError):
                pass
        if "enable_pose" in src:
            val = src["enable_pose"]
            if isinstance(val, str):
                self.enable_pose = val.strip().lower() not in ("false", "0", "no", "off")
            else:
                self.enable_pose = bool(val)

    def is_available(self) -> bool:
        """动态检测本地依赖：mediapipe 缺失但 cv2 可用仍视为可用；两者皆无则 False。"""
        cv2 = _lazy_module("cv2")
        mp = _lazy_module("mediapipe")
        backend = str(self.backend or "auto").strip().lower()
        if backend == "opencv":
            return cv2 is not None
        if backend == "mediapipe":
            return mp is not None
        return cv2 is not None or mp is not None

    async def detect_frames(
        self,
        frames: list[SampledFrame],
        hints: dict[str, Any] | None = None,
    ) -> list[FrameSubjectObservation]:
        if not self.is_available():
            raise RuntimeError(
                "cv_local 不可用：未检测到 OpenCV 或 MediaPipe（请安装 opencv-python 或 mediapipe）"
            )
        return await asyncio.to_thread(self._detect_frames_sync, list(frames or []), dict(hints or {}))

    # ── 同步执行体 ─────────────────────────────────────────

    def _detect_frames_sync(
        self,
        frames: list[SampledFrame],
        _hints: dict[str, Any],
    ) -> list[FrameSubjectObservation]:
        results: list[FrameSubjectObservation] = []
        for frame in frames:
            results.append(self._detect_single_frame(frame))
        return results

    def _load_bgr(self, frame: SampledFrame, cv2: Any, np: Any) -> Any:
        img = None
        path = str(frame.image_path or "")
        if path and Path(path).is_file():
            if cv2 is not None and hasattr(cv2, "imread"):
                try:
                    img = cv2.imread(path, cv2.IMREAD_COLOR)
                except Exception:  # noqa: BLE001
                    img = None
            if img is None:
                from PIL import Image

                with Image.open(path) as im:
                    rgb = np.asarray(im.convert("RGB"))
                img = rgb[:, :, ::-1].copy()
        if img is None and frame.image_bytes:
            arr = np.frombuffer(frame.image_bytes, dtype=np.uint8)
            if cv2 is not None and hasattr(cv2, "imdecode"):
                img = cv2.imdecode(arr, cv2.IMREAD_COLOR)
            if img is None:
                from io import BytesIO

                from PIL import Image

                with Image.open(BytesIO(frame.image_bytes)) as im:
                    rgb = np.asarray(im.convert("RGB"))
                img = rgb[:, :, ::-1].copy()
        if img is None:
            raise RuntimeError(f"无法读取采样帧: {path or '<no path>'}")
        return img

    @staticmethod
    def _morph_mask(mask: Any, cv2: Any, np: Any, kernel_size: int) -> Any:
        if cv2 is None or not hasattr(cv2, "morphologyEx"):
            return mask
        try:
            k = max(3, int(kernel_size) | 1)
            kernel = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (k, k))
            out = cv2.morphologyEx(mask, cv2.MORPH_OPEN, kernel)
            out = cv2.morphologyEx(out, cv2.MORPH_CLOSE, kernel)
            return out
        except Exception:  # noqa: BLE001
            return mask

    @staticmethod
    def _connected_components(mask: Any, cv2: Any, np: Any) -> list[tuple[int, int, int, int, int]]:
        """返回 [(x, y, w, h, area)]（跳过背景）。"""
        if cv2 is not None and hasattr(cv2, "connectedComponentsWithStats"):
            try:
                n, _labels, stats, _cents = cv2.connectedComponentsWithStats(
                    (mask > 0).astype("uint8"), 8
                )
                comps: list[tuple[int, int, int, int, int]] = []
                for i in range(1, n):
                    x, y, bw, bh, area = (int(v) for v in stats[i])
                    comps.append((x, y, bw, bh, area))
                return comps
            except Exception:  # noqa: BLE001
                pass
        # 无 cv2 时用 1/4 降采样网格的 BFS 连通域兜底
        h, w = mask.shape[:2]
        step = 4
        gh, gw = max(1, h // step), max(1, w // step)
        small = mask[: gh * step, : gw * step].reshape(gh, step, gw, step).any(axis=(1, 3))
        visited = np.zeros((gh, gw), dtype=bool)
        comps = []
        for y in range(gh):
            for x in range(gw):
                if not small[y, x] or visited[y, x]:
                    continue
                stack = [(y, x)]
                visited[y, x] = True
                min_x = max_x = x
                min_y = max_y = y
                count = 0
                while stack:
                    cy, cx = stack.pop()
                    count += 1
                    min_x, max_x = min(min_x, cx), max(max_x, cx)
                    min_y, max_y = min(min_y, cy), max(max_y, cy)
                    for dy, dx in ((-1, 0), (1, 0), (0, -1), (0, 1)):
                        ny, nx = cy + dy, cx + dx
                        if 0 <= ny < gh and 0 <= nx < gw and small[ny, nx] and not visited[ny, nx]:
                            visited[ny, nx] = True
                            stack.append((ny, nx))
                comps.append(
                    (
                        min_x * step,
                        min_y * step,
                        (max_x - min_x + 1) * step,
                        (max_y - min_y + 1) * step,
                        count * step * step,
                    )
                )
        return comps

    def _detect_haar_faces(self, cv2: Any, bgr: Any) -> list[tuple[int, int, int, int]]:
        """若当前 OpenCV 版本仍提供 CascadeClassifier，则运行 Haar 正面/侧面检测。"""
        classifier_cls = getattr(cv2, "CascadeClassifier", None) if cv2 is not None else None
        if classifier_cls is None:
            return []
        rects: list[tuple[int, int, int, int]] = []
        try:
            h, w = bgr.shape[:2]
            gray = cv2.cvtColor(bgr, cv2.COLOR_BGR2GRAY)
            gray = cv2.equalizeHist(gray)
            min_side = max(24, int(min(w, h) * 0.08))
            for cname in (
                "haarcascade_frontalface_default.xml",
                "haarcascade_frontalface_alt2.xml",
                "haarcascade_profileface.xml",
            ):
                try:
                    clf = classifier_cls(cv2.data.haarcascades + cname)
                    found = clf.detectMultiScale(
                        gray, scaleFactor=1.1, minNeighbors=4, minSize=(min_side, min_side)
                    )
                    for (x, y, bw, bh) in (found if found is not None else []):
                        rects.append((int(x), int(y), int(bw), int(bh)))
                except Exception:  # noqa: BLE001
                    continue
        except Exception:  # noqa: BLE001
            return []
        return rects

    def _detect_mediapipe_faces(self, mp: Any, rgb: Any) -> list[tuple[int, int, int, int]]:
        """若已安装 MediaPipe，尝试其 FaceDetection 解决方案（失败静默回落）。"""
        if mp is None:
            return []
        rects: list[tuple[int, int, int, int]] = []
        try:
            solutions = getattr(mp, "solutions", None)
            face_mod = getattr(solutions, "face_detection", None) if solutions is not None else None
            if face_mod is None:
                return []
            h, w = rgb.shape[:2]
            with face_mod.FaceDetection(model_selection=0, min_detection_confidence=0.5) as det:
                res = det.process(rgb)
                for d in (getattr(res, "detections", None) or []):
                    box = d.location_data.relative_bounding_box
                    x = int(max(0.0, box.xmin) * w)
                    y = int(max(0.0, box.ymin) * h)
                    bw = int(max(0.0, box.width) * w)
                    bh = int(max(0.0, box.height) * h)
                    if bw > 0 and bh > 0:
                        rects.append((x, y, bw, bh))
        except Exception:  # noqa: BLE001
            return []
        return rects

    def _to_box(
        self,
        x: float,
        y: float,
        bw: float,
        bh: float,
        width: int,
        height: int,
        confidence: float,
        label: str,
    ) -> Optional[NormalizedBox]:
        if width <= 0 or height <= 0:
            return None
        px0 = max(0.0, min(float(width), float(x)))
        py0 = max(0.0, min(float(height), float(y)))
        px1 = max(px0 + 1.0, min(float(width), float(x + bw)))
        py1 = max(py0 + 1.0, min(float(height), float(y + bh)))
        nx = max(0.0, min(1.0, px0 / width))
        ny = max(0.0, min(1.0, py0 / height))
        nw = max(0.0, min(1.0 - nx, (px1 - px0) / width))
        nh = max(0.0, min(1.0 - ny, (py1 - py0) / height))
        if nw <= 0.001 or nh <= 0.001:
            return None
        if float(confidence) < float(self.min_confidence):
            return None
        return NormalizedBox(
            x=round(nx, 4),
            y=round(ny, 4),
            w=round(nw, 4),
            h=round(nh, 4),
            confidence=round(max(0.0, min(1.0, float(confidence))), 4),
            label=label,
        )

    def _detect_single_frame(self, frame: SampledFrame) -> FrameSubjectObservation:
        cv2 = _lazy_module("cv2")
        np = _lazy_module("numpy")
        mp = _lazy_module("mediapipe")
        if np is None:
            raise RuntimeError("numpy 不可用，无法执行像素分割")
        bgr = self._load_bgr(frame, cv2, np)
        h0, w0 = bgr.shape[:2]
        # 大分辨率降采样加速（归一化坐标不受等比缩放影响）
        max_side = max(h0, w0)
        if max_side > 720:
            scale = 720.0 / float(max_side)
            nh, nw = max(1, int(round(h0 * scale))), max(1, int(round(w0 * scale)))
            if cv2 is not None and hasattr(cv2, "resize"):
                bgr = cv2.resize(bgr, (nw, nh), interpolation=cv2.INTER_AREA)
            else:
                from PIL import Image

                bgr = np.asarray(Image.fromarray(bgr[:, :, ::-1]).resize((nw, nh)))[:, :, ::-1]
        h, w = bgr.shape[:2]
        rgb = bgr[:, :, ::-1]
        img_area = float(max(1, w * h))
        backend = str(self.backend or "auto").strip().lower()

        raw_faces: list[tuple[int, int, int, int, float, str]] = []
        # 1) MediaPipe（auto / mediapipe 且有安装）
        if mp is not None and backend in ("auto", "mediapipe"):
            for r in self._detect_mediapipe_faces(mp, rgb):
                raw_faces.append((*r, 0.92, "face"))
        # 2) OpenCV Haar（auto / opencv 且当前版本提供级联）
        if cv2 is not None and backend in ("auto", "opencv"):
            for r in self._detect_haar_faces(cv2, bgr):
                raw_faces.append((*r, 0.88, "face"))

        # 3) 通用前景分割（背景估计 + 色距阈值）
        strip = max(2, min(h, w) // 20)
        samples = np.concatenate(
            [
                rgb[:strip, :, :].reshape(-1, 3),
                rgb[:, :strip, :].reshape(-1, 3),
                rgb[:, -strip:, :].reshape(-1, 3),
            ],
            axis=0,
        )
        bg = np.median(samples, axis=0)
        diff = rgb.astype(np.float32) - bg.astype(np.float32)
        dist = np.sqrt((diff * diff).sum(axis=2))
        fg_mask = (dist > 28.0).astype(np.uint8)
        fg_mask = self._morph_mask(fg_mask, cv2, np, max(3, min(h, w) // 72))
        fg_comps: list[tuple[int, int, int, int, int]] = []
        for (x, y, bw, bh, area) in self._connected_components(fg_mask, cv2, np):
            ratio = area / img_area
            if ratio < 0.004 or ratio > 0.85:
                continue
            fg_comps.append((x, y, bw, bh, area))
        fg_comps.sort(key=lambda c: c[4], reverse=True)

        # 4) 通用肤色/面部候选分割（不依赖特定坐标或文件名）
        r = rgb[:, :, 0].astype(np.int16)
        g = rgb[:, :, 1].astype(np.int16)
        b = rgb[:, :, 2].astype(np.int16)
        skin_mask = (
            (r > 95)
            & (g > 40)
            & (b > 20)
            & (r > g)
            & (r > b)
            & ((r - np.minimum(g, b)) > 15)
            & (np.abs(r - g) > 15)
        ).astype(np.uint8)
        skin_mask = self._morph_mask(skin_mask, cv2, np, max(3, min(h, w) // 45))
        skin_candidates: list[tuple[int, int, int, int, float]] = []
        for (x, y, bw, bh, area) in self._connected_components(skin_mask, cv2, np):
            ratio = area / img_area
            if ratio < 0.003 or ratio > 0.35:
                continue
            aspect = bw / max(1.0, float(bh))
            if aspect < 0.4 or aspect > 2.4:
                continue
            fill = float(area) / max(1.0, float(bw * bh))
            if fill < 0.18:
                continue
            skin_candidates.append((x, y, bw, bh, fill))
        skin_candidates.sort(key=lambda c: c[2] * c[3], reverse=True)

        # 合并面部候选（Haar/MediaPipe 与肤色框去重）
        face_pixels: list[tuple[int, int, int, int, float, str]] = []
        for fx, fy, fw, fh, conf, label in raw_faces:
            rect = (float(fx), float(fy), float(fx + fw), float(fy + fh))
            if any(_iou(rect, (float(p[0]), float(p[1]), float(p[0] + p[2]), float(p[1] + p[3]))) > 0.3 for p in face_pixels):
                continue
            face_pixels.append((fx, fy, fw, fh, conf, label))
        for (sx, sy, sw, sh, fill) in skin_candidates[:3]:
            rect = (float(sx), float(sy), float(sx + sw), float(sy + sh))
            if any(_iou(rect, (float(p[0]), float(p[1]), float(p[0] + p[2]), float(p[1] + p[3]))) > 0.3 for p in face_pixels):
                continue
            conf = min(0.90, 0.70 + 0.22 * fill)
            face_pixels.append((sx, sy, sw, sh, conf, "face"))

        faces: list[NormalizedBox] = []
        persons: list[NormalizedBox] = []
        salient: list[NormalizedBox] = []
        used_fg: set[int] = set()

        # 5) 由面部推导人物框（优先合并包含面部的前景连通域）
        for (fx, fy, fw, fh, fconf, _label) in face_pixels[:5]:
            fbox = self._to_box(fx, fy, fw, fh, w, h, fconf, "face")
            if fbox is not None:
                faces.append(fbox)
            f_rect = (float(fx), float(fy), float(fx + fw), float(fy + fh))
            f_cx, f_cy = fx + fw * 0.5, fy + fh * 0.5
            best_idx: Optional[int] = None
            best_score = 0.0
            for idx, (cx, cy, cw, ch, _area) in enumerate(fg_comps):
                if idx in used_fg:
                    continue
                c_rect = (float(cx), float(cy), float(cx + cw), float(cy + ch))
                contains_center = (cx <= f_cx <= cx + cw) and (cy <= f_cy <= cy + ch)
                overlap = _iou(c_rect, f_rect)
                extends_below = (cy + ch) > f_cy + fh * 0.5
                if (contains_center or overlap > 0.15) and extends_below:
                    score = (1.0 if contains_center else 0.0) + overlap
                    if score > best_score:
                        best_score = score
                        best_idx = idx
            if best_idx is not None:
                used_fg.add(best_idx)
                cx, cy, cw, ch, _area = fg_comps[best_idx]
                ux0 = min(fx, cx)
                uy0 = min(fy, cy)
                ux1 = max(fx + fw, cx + cw)
                uy1 = max(fy + fh, cy + ch)
                pbox = self._to_box(
                    ux0, uy0, ux1 - ux0, uy1 - uy0, w, h, min(0.95, fconf * 0.95), "person"
                )
            else:
                px0 = fx - fw * 0.75
                py0 = fy + fh * 0.35
                pw = fw * 2.5
                ph = min(h - py0, fh * 3.8)
                pbox = self._to_box(px0, py0, pw, ph, w, h, min(0.88, fconf * 0.9), "person")
            if pbox is not None:
                persons.append(pbox)

        # 6) 剩余大块前景作为显著区域（如白板/道具）；纯背景无前景则列表为空
        for idx, (cx, cy, cw, ch, area) in enumerate(fg_comps):
            if idx in used_fg:
                continue
            ratio = area / img_area
            if ratio < 0.015 or ratio > 0.55:
                continue
            sbox = self._to_box(cx, cy, cw, ch, w, h, 0.58, "salient")
            if sbox is not None:
                salient.append(sbox)

        notes = ""
        if faces or persons or salient:
            notes = f"faces={len(faces)} persons={len(persons)} salient={len(salient)}"
        return FrameSubjectObservation(
            time_sec=round(float(frame.time_sec), 3),
            persons=persons,
            faces=faces,
            salient_regions=salient,
            notes=notes,
            frame_index=frame.frame_index,
            shot_index=frame.shot_index,
        )


__all__ = ["CV_CONFIG_SCHEMA", "CvSubjectDetectorProvider"]

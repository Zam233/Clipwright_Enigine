"""Read-only workspace tools for AnimationAgent."""
from __future__ import annotations

import fnmatch
import json
from collections import defaultdict
from pathlib import Path
from typing import Any


def _safe(root: str, rel: str) -> Path:
    base = Path(root).resolve()
    path = (base / rel).resolve()
    if path != base and base not in path.parents:
        raise ValueError("path escapes workspace")
    return path


def _analyze_rgba_image(im, orig_w: int, orig_h: int) -> dict[str, Any]:
    from PIL import Image

    rgba = im.convert("RGBA")
    if rgba.width > 192 or rgba.height > 192:
        rgba.thumbnail((192, 192), Image.Resampling.BILINEAR)
    sw, sh = max(1, rgba.width), max(1, rgba.height)
    pixels = list(rgba.getdata())
    total_px = max(1, len(pixels))

    opaque_px = [p for p in pixels if p[3] >= 16]
    opaque_ratio = round(len(opaque_px) / total_px, 4)
    if not opaque_px:
        zero_grid = [[0.0, 0.0, 0.0], [0.0, 0.0, 0.0], [0.0, 0.0, 0.0]]
        return {
            "luminance": 0.0,
            "luma_grid": zero_grid,
            "dominant_colors": [],
            "opaque_ratio": 0.0,
            "is_transparent": True,
            "summary": f"{orig_w}x{orig_h} transparent",
        }

    # Overall luminance over visible pixels (Rec.709)
    luma_sum = 0.0
    alpha_sum = 0.0
    for r, g, b, a in opaque_px:
        w = a / 255.0
        luma_sum += ((0.2126 * r + 0.7152 * g + 0.0722 * b) / 255.0) * w
        alpha_sum += w
    luminance = round(luma_sum / max(1e-6, alpha_sum), 4)

    # 3x3 luma grid (clamped bounds guard 1x1 / 2x2 tiny images)
    luma_grid: list[list[float]] = []
    for row in range(3):
        y0 = min(sh - 1, (row * sh) // 3)
        y1 = max(y0 + 1, min(sh, ((row + 1) * sh) // 3))
        row_vals: list[float] = []
        for col in range(3):
            x0 = min(sw - 1, (col * sw) // 3)
            x1 = max(x0 + 1, min(sw, ((col + 1) * sw) // 3))
            c_luma = 0.0
            c_weight = 0.0
            c_count = 0
            for yy in range(y0, y1):
                base_idx = yy * sw
                for xx in range(x0, x1):
                    r, g, b, a = pixels[base_idx + xx]
                    c_count += 1
                    if a >= 16:
                        wt = a / 255.0
                        c_luma += ((0.2126 * r + 0.7152 * g + 0.0722 * b) / 255.0) * wt
                        c_weight += wt
            if c_weight > 1e-6:
                row_vals.append(round(c_luma / c_weight, 4))
            else:
                row_vals.append(round(0.0 if c_count else 0.0, 4))
        luma_grid.append(row_vals)

    # Dominant colors: quantize into 16x16x16 buckets and average exact RGBs per bucket
    buckets: dict[tuple[int, int, int], list[int]] = defaultdict(lambda: [0, 0, 0, 0])
    for r, g, b, _a in opaque_px:
        key = (r >> 4, g >> 4, b >> 4)
        acc = buckets[key]
        acc[0] += r
        acc[1] += g
        acc[2] += b
        acc[3] += 1

    ranked = sorted(buckets.values(), key=lambda acc: acc[3], reverse=True)
    chosen_rgb: list[tuple[int, int, int]] = []
    for r_sum, g_sum, b_sum, cnt in ranked:
        rgb = (round(r_sum / cnt), round(g_sum / cnt), round(b_sum / cnt))
        if all(
            abs(rgb[0] - cr) + abs(rgb[1] - cg) + abs(rgb[2] - cb) >= 24
            for cr, cg, cb in chosen_rgb
        ):
            chosen_rgb.append(rgb)
            if len(chosen_rgb) >= 5:
                break
    dominant_colors = [f"#{r:02x}{g:02x}{b:02x}" for r, g, b in chosen_rgb]
    summary = (
        f"{orig_w}x{orig_h} luma={luminance:.2f} opaque={opaque_ratio:.2f} "
        f"colors={','.join(dominant_colors)}"
    )
    return {
        "luminance": luminance,
        "luma_grid": luma_grid,
        "dominant_colors": dominant_colors,
        "opaque_ratio": opaque_ratio,
        "is_transparent": False,
        "summary": summary,
    }


def _match_glob(rel_posix: str, glob: str) -> bool:
    g = (glob or "**/*").replace("\\", "/").strip()
    if not g or g == "**/*":
        return True
    if fnmatch.fnmatch(rel_posix, g):
        return True
    if g.startswith("**/"):
        return fnmatch.fnmatch(rel_posix, g[3:])
    return False


def workspace_tree(root: str = ".", glob: str = "**/*", max_depth: int = 6,
                   include_dirs: bool = False) -> dict[str, Any]:
    base = Path(root).resolve()
    out: list[dict[str, Any]] = []
    if not base.is_dir():
        return {"success": True, "root": str(base), "entries": []}
    for p in sorted(base.rglob("*")):
        try:
            rel = p.relative_to(base)
        except ValueError:
            continue
        if len(rel.parts) > max_depth:
            continue
        rel_posix = rel.as_posix()
        if p.is_dir():
            if include_dirs:
                out.append({"path": rel_posix, "kind": "dir"})
            continue
        if not _match_glob(rel_posix, glob):
            continue
        kind = "image" if p.suffix.lower() in {".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp"} else "file"
        out.append({"path": rel_posix, "kind": kind, "bytes": p.stat().st_size})
    return {"success": True, "root": str(base), "entries": out[:5000]}


def read_file(root: str, path: str, mode: str = "text") -> dict[str, Any]:
    p = _safe(root, path)
    if not p.is_file():
        return {"success": False, "path": path, "error": f"file not found: {path}"}
    rel = str(p.relative_to(Path(root).resolve())).replace("\\", "/")
    if mode == "image" or (mode == "text" and p.suffix.lower() in {".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp"}):
        from PIL import Image
        try:
            with Image.open(p) as im:
                width, height = im.size
                analysis = _analyze_rgba_image(im, width, height)
        except Exception as exc:
            return {"success": False, "path": rel, "error": f"unreadable image: {exc}"}
        ext = p.suffix.lstrip(".").lower() or "png"
        return {
            "success": True,
            "path": rel,
            "src": rel,
            "kind": "image",
            "mime": f"image/{'jpeg' if ext == 'jpg' else ext}",
            "width": width,
            "height": height,
            "artifact_ref": str(p),
            **analysis,
        }
    data = p.read_bytes()
    if mode == "binary":
        return {"success": True, "path": str(p), "kind": "binary", "bytes": len(data), "artifact_ref": str(p)}
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        return {"success": True, "path": str(p), "kind": "binary", "bytes": len(data), "artifact_ref": str(p)}
    if mode == "json":
        try:
            parsed = json.loads(text)
            return {"success": True, "path": rel, "kind": "json", "data": parsed, "bytes": len(data)}
        except (json.JSONDecodeError, ValueError) as exc:
            return {"success": False, "path": rel, "kind": "json", "error": f"JSON 解析失败: {exc}", "bytes": len(data)}
    return {"success": True, "path": str(p), "kind": "text", "text": text, "bytes": len(data)}

"""多图 VLM 识图与幕语义路由插件工具（M3-BE-3 · Plugin 层）。"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any, Optional

from clipwright.schema.tool import ToolExecResult, ToolStatus
from clipwright.tool.base import BaseTool


def _tokens(text: str) -> set[str]:
    raw = str(text or "").lower()
    words = set(re.findall(r"[a-z0-9]+|[\u4e00-\u9fff]{2,}", raw))
    # 单汉字也纳入用于短人名/梗词匹配
    chars = {ch for ch in raw if "\u4e00" <= ch <= "\u9fff"}
    return words | chars


def route_materials_to_scenes(
    material_paths: list[str],
    scenes: list[dict[str, Any]],
    *,
    descriptions: Optional[dict[str, str]] = None,
    max_per_scene: int = 4,
) -> dict[str, Any]:
    """根据视觉描述/文件名把批量用户素材归类到对应幕，如实报告未采用项与原因。"""
    desc_map = dict(descriptions or {})
    scene_tokens = [
        (
            str(s.get("scene_id") or f"A{i + 1:02d}"),
            str(s.get("title") or ""),
            _tokens(
                " ".join([
                    str(s.get("title") or ""),
                    str(s.get("narration") or s.get("script") or ""),
                    str(s.get("visual_notes") or s.get("description") or ""),
                ])
            ),
        )
        for i, s in enumerate(scenes)
        if isinstance(s, dict)
    ]

    assignments: dict[str, list[dict[str, Any]]] = {}
    unassigned: list[dict[str, str]] = []

    for path_str in material_paths:
        rel = str(path_str or "").strip()
        if not rel:
            continue
        desc = str(desc_map.get(rel) or Path(rel).stem)
        mtok = _tokens(desc + " " + Path(rel).stem)
        best_sid = ""
        best_title = ""
        best_score = 0
        for sid, title, stok in scene_tokens:
            score = len(mtok & stok)
            if score > best_score:
                best_score = score
                best_sid = sid
                best_title = title

        if not best_sid or best_score <= 0:
            unassigned.append({"path": rel, "description": desc, "reason": "与现有各幕语义关键词无明显匹配"})
            continue
        bucket = assignments.setdefault(best_sid, [])
        if len(bucket) >= max_per_scene:
            unassigned.append({
                "path": rel,
                "description": desc,
                "reason": f"目标幕 {best_sid}（{best_title}）素材槽位已满（上限 {max_per_scene}）",
            })
            continue
        bucket.append({"path": rel, "description": desc, "score": best_score, "scene_title": best_title})

    affected_scene_ids = sorted(assignments.keys())
    return {
        "total_materials": len(material_paths),
        "assigned_count": sum(len(v) for v in assignments.values()),
        "affected_scene_ids": affected_scene_ids,
        "assignments": assignments,
        "unassigned": unassigned,
    }


class MediaVisionRouteTool(BaseTool):
    name = "media_vision_route"
    capability = "media_vision_route"
    permission_tier = "costly"
    supported_agents: tuple[str, ...] = ("master", "material", "scene")
    description = "识别用户批量上传的素材语义并分配到受影响幕，输出归属表与未采用说明"

    async def execute(
        self,
        material_paths: list[str],
        scenes: list[dict[str, Any]],
        descriptions: Optional[dict[str, str]] = None,
        max_per_scene: int = 4,
        **kwargs: Any,
    ) -> ToolExecResult:
        res = route_materials_to_scenes(
            material_paths, scenes, descriptions=descriptions, max_per_scene=max_per_scene,
        )
        return ToolExecResult(status=ToolStatus.SUCCESS, tool_name=self.name, output=res)

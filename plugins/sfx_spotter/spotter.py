"""转场与节拍音效自动打点插件（M4-BE-3 · Plugin 层）。

严守插件化边界：
- 识别章节切点、大字弹出、数据对比与硬切转场等语义点位；
- 只输出中立的语义分类（whoosh / impact / pop / chime / riser）与强度，
  不写死任何外部厂商或本地素材路径；
- 内置冷却间隔（min_gap_sec，默认 2.5s），避免音效密集堆叠吵闹。
"""

from __future__ import annotations

from typing import Any

from clipwright.schema.tool import ToolExecResult, ToolStatus
from clipwright.tool.base import BaseTool


def spot_sfx_cues(
    *,
    scenes: list[dict[str, Any]] | None = None,
    clips: list[dict[str, Any]] | None = None,
    min_gap_sec: float = 2.5,
    max_cues: int = 40,
) -> dict[str, Any]:
    """扫描幕切点与关键镜头，输出带去抖冷却的 SFX 点位清单。"""
    candidates: list[dict[str, Any]] = []

    # 1. 幕/章节切换点（优先权最高）
    for idx, sc in enumerate(scenes or []):
        if not isinstance(sc, dict):
            continue
        t = float(sc.get("start_sec") or 0.0)
        sid = str(sc.get("scene_id") or f"A{idx + 1:02d}")
        if idx == 0 and t <= 0.2:
            candidates.append({
                "time_sec": round(t, 3),
                "category": "riser",
                "intensity": 0.75,
                "priority": 3,
                "scene_id": sid,
                "reason": f"开篇入场（{sid}）",
            })
        elif t > 0.2:
            candidates.append({
                "time_sec": round(t, 3),
                "category": "whoosh",
                "intensity": 0.65,
                "priority": 3,
                "scene_id": sid,
                "reason": f"章节切换至 {sid}（{str(sc.get('title') or '').strip()}）".rstrip("（）"),
            })

    # 2. MG 标题卡 / 数据卡 / 文本弹出点
    for cl in clips or []:
        if not isinstance(cl, dict):
            continue
        t = float(cl.get("start_sec") or 0.0)
        kind = str(cl.get("kind") or cl.get("track_kind") or "").lower()
        meta = cl.get("metadata") if isinstance(cl.get("metadata"), dict) else {}
        shot_type = str(meta.get("shot_type") or "").lower()
        sid = str(cl.get("scene_id") or "")

        if shot_type in ("data_impact", "comparison"):
            candidates.append({
                "time_sec": round(t, 3),
                "category": "impact",
                "intensity": 0.7,
                "priority": 2,
                "scene_id": sid,
                "reason": f"数据/对比强调镜头（{shot_type}）",
            })
        elif kind in ("animation", "mg", "text") or meta.get("mg_def"):
            candidates.append({
                "time_sec": round(t, 3),
                "category": "pop",
                "intensity": 0.45,
                "priority": 1,
                "scene_id": sid,
                "reason": "视觉卡片/标题弹出",
            })

    # 按时间排序，同时间段内高优先级优先，应用冷却间隔去重
    candidates.sort(key=lambda c: (c["time_sec"], -c["priority"]))
    accepted: list[dict[str, Any]] = []
    skipped_crowded = 0
    gap = max(0.3, float(min_gap_sec))

    for cand in candidates:
        if len(accepted) >= max_cues:
            skipped_crowded += 1
            continue
        if accepted and (cand["time_sec"] - accepted[-1]["time_sec"]) < gap:
            # 若当前候选优先级严格高于上一个且间隔极短（<0.4s），替换之
            if cand["priority"] > accepted[-1]["priority"] and (cand["time_sec"] - accepted[-1]["time_sec"]) < 0.4:
                accepted[-1] = cand
            else:
                skipped_crowded += 1
            continue
        accepted.append(cand)

    cues = [
        {
            "time_sec": c["time_sec"],
            "category": c["category"],
            "intensity": c["intensity"],
            "scene_id": c["scene_id"],
            "reason": c["reason"],
        }
        for c in accepted
    ]
    return {
        "cue_count": len(cues),
        "skipped_crowded": skipped_crowded,
        "min_gap_sec": gap,
        "cues": cues,
    }


class SfxSpotterTool(BaseTool):
    name = "sfx_spotter"
    capability = "sfx_spotter"
    permission_tier = "read"
    dry_run_capable = True
    supported_agents: tuple[str, ...] = ("master", "audio", "scene")
    description = "分析分幕与镜头结构，输出去抖防拥挤的转场/弹出/强调音效语义点位清单"

    async def execute(
        self,
        scenes: list[dict[str, Any]] | None = None,
        clips: list[dict[str, Any]] | None = None,
        min_gap_sec: float = 2.5,
        max_cues: int = 40,
        **kwargs: Any,
    ) -> ToolExecResult:
        res = spot_sfx_cues(
            scenes=scenes,
            clips=clips,
            min_gap_sec=min_gap_sec,
            max_cues=max_cues,
        )
        return ToolExecResult(
            status=ToolStatus.SUCCESS,
            tool_name=self.name,
            output=res,
        )

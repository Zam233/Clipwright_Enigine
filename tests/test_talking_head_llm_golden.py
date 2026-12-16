"""S6 黄金场景（可选 live）：真实 LLM 生成 SpeechEditPlan → 校验 → 落到 Timeline（#13）。

默认跳过（CI 不应联网）；本地设 ``CLIPWRIGHT_LIVE_LLM_GOLDEN=1`` 且配置了真实 LLM 凭据时运行。
"""

from __future__ import annotations

import asyncio
import json
import os

import pytest

from clipwright.config import settings
from clipwright.schema.harness_entry import (
    SpeechEditPlan,
    normalise_speech_edit_plan,
    validate_speech_edit_plan,
)
from clipwright.services import speech_edit as se
from clipwright.services import task_blackboard as bb
from clipwright.services.llm import LLMService
from plugins.speech_edit_builtin.main import SpeechEditApplyTool

RECOGNITION = {
    "source_duration_sec": 8.0,
    "transcript": "开场白停留太久了重来一次今天讲讲剪辑",
    "segments": [
        {"start": 0.2, "end": 1.8, "text": "开场白"},
        {"start": 3.0, "end": 5.0, "text": "今天讲讲剪辑"},
        {"start": 6.0, "end": 7.6, "text": "重来一次"},
    ],
    "silences": [
        {"start": 1.8, "end": 3.0, "where": "between"},
        {"start": 5.0, "end": 6.0, "where": "between"},
    ],
}

SYSTEM_PROMPT = (
    "你是口播剪辑助手。根据转写结果、静音段与用户要求，输出口播剪辑决策（SpeechEditPlan）JSON。"
    "字段：plan_id, version, source_asset_id, source_path, source_duration_sec, items:"
    "[{id, action: keep|cut, src_start_sec, src_end_sec, order, reason_code, reason, text, source: model}], "
    "overlays: [], estimated_duration_sec。"
    "规则：源时间必须在 [0, source_duration_sec] 内；keep 片段单调且不重叠；cut 片段不得与 keep 重叠；"
    "至少保留一个片段；删除静音/停顿/重说/口误，保留口播主体；只输出 JSON，不要解释。"
)


def _live_ready() -> bool:
    return bool(os.environ.get("CLIPWRIGHT_LIVE_LLM_GOLDEN")) and bool(
        str(getattr(settings, "llm_api_key", "") or "").strip()
    )


@pytest.mark.skipif(not _live_ready(), reason="live LLM golden disabled (set CLIPWRIGHT_LIVE_LLM_GOLDEN=1)")
def test_talking_head_live_llm_plan_then_apply(tmp_path) -> None:
    video = tmp_path / "talk.mp4"
    video.write_bytes(b"fake-video")
    user_prompt = (
        "源素材：source_asset_id=sha_golden，source_path=" + str(video) + "，source_duration_sec=8.0\n"
        "识别结果：\n" + json.dumps(RECOGNITION, ensure_ascii=False) + "\n"
        "用户要求：把静音、停顿和重说剪掉，保留口播主体。"
    )
    data = asyncio.run(LLMService().structured_output(
        system_prompt=SYSTEM_PROMPT,
        user_prompt=user_prompt,
        output_schema={
            "type": "object",
            "properties": {
                "plan_id": {"type": "string"},
                "version": {"type": "number"},
                "items": {"type": "array", "items": {"type": "object"}},
            },
        },
        use_flash=True,
    ))
    assert isinstance(data, dict) and data, "LLM 未返回有效 JSON"
    data.setdefault("plan_id", "sep_live_golden")
    data.setdefault("version", 1)
    data.setdefault("source_asset_id", "sha_golden")
    data.setdefault("source_path", str(video))
    data.setdefault("source_duration_sec", 8.0)
    # 模型可能把 estimated 算错/缺省：normalise 重新计算
    plan = normalise_speech_edit_plan(SpeechEditPlan.model_validate(data))
    errors = validate_speech_edit_plan(plan)
    assert errors == [], f"LLM 给出的 SpeechEditPlan 不合法: {errors}; plan={plan.model_dump()}"
    keeps = [i for i in plan.items if i.action == "keep"]
    cuts = [i for i in plan.items if i.action == "cut"]
    assert keeps, "LLM 必须至少保留一个片段"
    assert cuts, f"LLM 应识别出静音/重说并给出 cut 片段: {plan.model_dump()}"
    assert plan.estimated_duration_sec < 8.0

    task_id = "task_llm_golden"
    bb.reset(task_id)
    tool = SpeechEditApplyTool()
    result = asyncio.run(tool.execute(
        plan=plan.model_dump(), task_id=task_id, project_id="",
        workspace_root=str(tmp_path), dry_run=False, idempotency_key="live-golden",
    ))
    assert str(result.status) in ("success", "ok"), result.error
    tl = se.load_task_timeline(task_id)
    assert tl is not None
    v_tracks = [t for t in tl.tracks if str(t.kind) == "video" and not (t.metadata or {}).get("speech_edit_overlay")]
    a_tracks = [t for t in tl.tracks if str(t.kind) == "audio"]
    assert len(v_tracks) == 1 and len(a_tracks) == 1
    vclips = sorted(v_tracks[0].clips, key=lambda c: c.start_sec)
    aclips = sorted(a_tracks[0].clips, key=lambda c: c.start_sec)
    assert len(vclips) == len(keeps)
    assert [round(c.start_sec, 3) for c in vclips] == [round(c.start_sec, 3) for c in aclips]
    assert all(c.speech_edit_item_id not in {i.id for i in cuts} for c in vclips)
    assert round(tl.duration_sec, 3) == round(plan.estimated_duration_sec, 3)
    bb.reset(task_id)

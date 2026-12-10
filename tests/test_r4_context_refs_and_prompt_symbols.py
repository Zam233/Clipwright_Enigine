"""R4-BE-1 单测：ChatRequest.context_refs 注入 context_loader 与 /api/plugin/prompt-symbols 四层元数据契约。"""

from __future__ import annotations

from types import SimpleNamespace

from clipwright.api.requirements import ChatRequest
from clipwright.plugins import prompt_overrides
from clipwright.services import context_loader


def test_chat_request_accepts_context_refs_and_context_loader_injects_mentions() -> None:
    """用户通过 @幕/@片段/@轨道 显式引用实体时，context_loader 解析并注入高优先级区块。"""
    req = ChatRequest(
        session_id="sess_r4",
        message="把 @A04 的字幕颜色改成黄色",
        context_refs=[
            {"kind": "scene", "id": "A04", "label": "A04 牢大冰红茶"},
            {"kind": "clip", "id": "cap_2", "label": "高潮字幕"},
            {"kind": "track", "id": "t_caption", "label": "字幕轨"},
        ],
    )
    assert len(req.context_refs) == 3

    fake_task = SimpleNamespace(
        id="task_r4_mentions",
        request=SimpleNamespace(
            topic="科普视频",
            extra={
                "context_refs": req.context_refs,
                "timeline": {
                    "scenes": [
                        {"scene_id": "A04", "title": "牢大冰红茶", "start_sec": 30.0, "end_sec": 48.0, "status": "ready"},
                    ],
                    "tracks": [
                        {
                            "id": "t_caption",
                            "kind": "caption",
                            "clips": [
                                {"id": "cap_2", "kind": "caption", "start_sec": 31.0, "duration_sec": 3.5, "text": "这就是核心反转"},
                            ],
                        }
                    ],
                },
            },
        ),
    )
    digest, count = context_loader._context_refs_digest(fake_task)
    assert count == 3
    assert "@scene:A04" in digest and "30.0s–48.0s" in digest
    assert "@clip:cap_2" in digest and "这就是核心反转" in digest
    assert "@track:t_caption" in digest and "含 1 个片段" in digest


def test_all_symbols_includes_layers_active_layer_wired_and_preview() -> None:
    """所有符号均携带 layers[]、active_layer、wired 与 preview 字段。"""
    data = prompt_overrides.all_symbols()
    assert len(data["constants"]) > 0
    assert len(data["builders"]) > 0
    for item in data["constants"]:
        assert "layers" in item and isinstance(item["layers"], list) and len(item["layers"]) == 5
        assert item["active_layer"] in ("builtin", "plugin")
        assert isinstance(item["wired"], bool)
        assert isinstance(item["preview"], str)
    for item in data["builders"]:
        assert "layers" in item and isinstance(item["layers"], list) and len(item["layers"]) == 5
        assert item["wired"] is True
        assert isinstance(item["preview"], str)

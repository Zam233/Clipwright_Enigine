"""Check E2E measurement and call contracts even while later milestones skip."""

import ast
import inspect
from pathlib import Path

import pytest

from clipwright.services.blueprint_resolver import BlueprintResolver


@pytest.fixture(scope="module")
def harness():
    import importlib.util

    path = Path(__file__).with_name("e2e_animation_harness.py")
    with pytest.MonkeyPatch.context() as patch:
        patch.syspath_prepend(str(path.parent))
        yield importlib.import_module(path.stem)


def test_pending_case_signatures(harness):
    tree = ast.parse(
        Path(__file__).with_name("test_animation_e2e_suite.py").read_text(encoding="utf8")
    )
    for call in ast.walk(tree):
        if not isinstance(call, ast.Call) or any(k.arg is None for k in call.keywords):
            continue
        fn = call.func
        if isinstance(fn, ast.Name):
            target = getattr(harness, fn.id, None)
            if not inspect.isfunction(target) or target.__module__ != harness.__name__:
                continue
        elif (
            isinstance(fn, ast.Attribute)
            and fn.attr == "resolve"
            and (ast.unparse(fn.value) in {"BlueprintResolver", "BlueprintResolver()"})
        ):
            assert isinstance(fn.value, ast.Call), f"Missing resolver instance at {call.lineno}"
            target = BlueprintResolver.resolve.__get__(object(), BlueprintResolver)
        else:
            continue
        try:
            inspect.signature(target).bind(*call.args, **{k.arg: k.value for k in call.keywords})
        except TypeError as exc:
            pytest.fail(f"Invalid E2E call at line {call.lineno}: {exc}")


@pytest.mark.parametrize("start,duration", [(0.11, 2), (0.08, 2.08), (0, 1.89), (0, None)])
def test_av_sync_rejects_unproven_or_drifting_streams(harness, start, duration):
    info = {
        "duration": 2,
        "has_audio": True,
        "video": {"duration": 2},
        "audio": {"start_time": start, "duration": duration},
    }
    with pytest.raises(AssertionError):
        harness.assert_av_sync(info)
    info["audio"] = {"start_time": 0, "duration": 2.1}
    harness.assert_av_sync(info)


def test_encode_count_uses_codec_not_container(harness):
    cmds = [
        ["ffmpeg", "-c:v:0", codec, f"out.{ext}"]
        for codec, ext in (
            ("libx264", "mov"),
            ("qtrle", "mov"),
            ("copy", "mp4"),
            ("libx265", "mp4"),
        )
    ]
    assert harness.count_lossy_reencodes(cmds) == 2

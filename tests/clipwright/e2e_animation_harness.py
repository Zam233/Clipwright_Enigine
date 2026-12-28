"""Backend E2E Animation Test Harness (`M0`–`M4`).

Provides:
- `e2e_isolation_guard` / `e2e_isolation` / `apply_e2e_isolation` / `registry_snapshot`:
  redirects all disk writes (`MGStorage`, `workspace_dir`, `render_output_dir`,
  `render._VIDEO_CACHE_DIR`, `render._TRIM_CACHE_DIR`, `video._CLIPWRIGHT_TEMP`,
  `frames.write_preview_html`, `chdir`) into `tmp_path`, snapshots/restores
  `ContributionRegistry`, `CategoryRegistry`, and `ToolRegistry`, resets
  `_mg_cache_clear()` and `task_blackboard`, and asserts that
  `clipwright/animation/mg/generations/` file count is strictly unchanged.
- `StubLLMRouter`: fail-closed stubbing of `LLMService` (`_build_client` raises
  `AssertionError("Live network LLM call blocked by StubLLMRouter ...")`;
  `generate`, `structured_output`, and `ask` route deterministically).
- `SyntheticMediaFactory` & `probe_mp4`: deterministic `tmp_path` MP4, talking-head,
  silence/tone WAV, and PNG generation plus `ffprobe` JSON stream inspection.
- Milestone & dependency guards: `require_all_milestones`, `_require_module`,
  `_require_attr`, `_require_dict_key`, `_require_condition`, `_require_ffmpeg`,
  `_require_playwright`, `_mediapipe_available`, `_cv2_available`.
- Canonical fixture builders & audit helpers: `make_valid_mg_v1`, `make_valid_mg_v2`,
  `make_sample_timeline`, `make_pure_animation_timeline`,
  `make_talking_head_timeline`, `make_fastpath_benchmark_suite`,
  `count_lossy_reencodes`, `boxes_intersection_area`, `face_caption_overlap_ratio`,
  `assert_av_sync`, `wcag_contrast_ratio`.
"""

from __future__ import annotations

import copy
import functools
import importlib
import importlib.util
import json
import os
import re
import shutil
import subprocess
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable, Iterator

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
GENERATIONS_DIR = REPO_ROOT / "clipwright" / "animation" / "mg" / "generations"
PLUGINS_ROOT = REPO_ROOT / "plugins"
REQUIRE_ALL_MILESTONES_ENV = "CLIPWRIGHT_E2E_REQUIRE_ALL_MILESTONES"
BASELINE_GENERATIONS_COUNT = 11747


def require_all_milestones() -> bool:
    """Return True when strict Final Milestone acceptance gating is enabled."""
    return os.environ.get(REQUIRE_ALL_MILESTONES_ENV) == "1"


def _require_module(dotted_path: str, *, milestone: str) -> Any:
    """Import an M1–M4 module; skip cleanly now or fail strictly under gate."""
    try:
        return importlib.import_module(dotted_path)
    except (ImportError, ModuleNotFoundError) as exc:
        msg = (
            f"[{milestone}] pending implementation: "
            f"missing required module: {dotted_path} ({exc})"
        )
        if require_all_milestones():
            pytest.fail(msg)
        pytest.skip(msg)


def _require_attr(obj: Any, attr: str, *, milestone: str) -> Any:
    """Fetch an M1–M4 attribute on an existing object; skip or fail strictly."""
    if hasattr(obj, attr):
        return getattr(obj, attr)
    target = getattr(obj, "__name__", repr(obj))
    msg = f"[{milestone}] pending implementation: {target}.{attr}"
    if require_all_milestones():
        pytest.fail(msg)
    pytest.skip(msg)


def _require_dict_key(mapping: Any, key: str, *, milestone: str) -> Any:
    """Check a mapping key added in M1–M4; skip or fail strictly."""
    if isinstance(mapping, dict) and key in mapping:
        return mapping[key]
    msg = f"[{milestone}] pending implementation: key {key!r} missing"
    if require_all_milestones():
        pytest.fail(msg)
    pytest.skip(msg)


def _require_condition(condition: bool, msg: str, *, milestone: str) -> None:
    """Require an M1–M4 observable contract condition; skip or fail strictly."""
    if condition:
        return
    full_msg = f"[{milestone}] pending implementation: {msg}"
    if require_all_milestones():
        pytest.fail(full_msg)
    pytest.skip(full_msg)


def _ffmpeg_available() -> bool:
    return bool(shutil.which("ffmpeg") and shutil.which("ffprobe"))


def _require_ffmpeg() -> None:
    if not _ffmpeg_available():
        msg = "ffmpeg/ffprobe binary unavailable on PATH"
        if require_all_milestones():
            pytest.fail(msg)
        pytest.skip(msg)


def _playwright_available() -> bool:
    return importlib.util.find_spec("playwright") is not None


def _require_playwright() -> None:
    if not _playwright_available():
        msg = "playwright package unavailable"
        if require_all_milestones():
            pytest.fail(msg)
        pytest.skip(msg)


def _cv2_available() -> bool:
    return importlib.util.find_spec("cv2") is not None


def _mediapipe_available() -> bool:
    return importlib.util.find_spec("mediapipe") is not None


def count_generation_files() -> int:
    if not GENERATIONS_DIR.exists():
        return 0
    return sum(1 for p in GENERATIONS_DIR.iterdir() if p.is_file())


def verify_generations_baseline() -> int:
    """Assert `clipwright/animation/mg/generations/` matches `BASELINE_GENERATIONS_COUNT`."""
    count = count_generation_files()
    assert count == BASELINE_GENERATIONS_COUNT, (
        f"Expected {BASELINE_GENERATIONS_COUNT} files in {GENERATIONS_DIR}, found {count}"
    )
    return count


@contextmanager
def registry_snapshot() -> Iterator[None]:
    """Snapshot and restore ContributionRegistry, CategoryRegistry, and ToolRegistry."""
    from clipwright.category.registry import CategoryRegistry
    from clipwright.plugins.contribution import ContributionRegistry
    from clipwright.tool.registry import ToolRegistry

    contrib_items = dict(ContributionRegistry._items)
    contrib_owners = dict(ContributionRegistry._owners)
    contrib_declared = {k: set(v) for k, v in ContributionRegistry._declared.items()}

    cat_plugins = dict(CategoryRegistry._plugins)
    cat_owners = dict(CategoryRegistry._owner_plugin)
    cat_builtins = set(CategoryRegistry._builtin_ids)

    tool_items = dict(ToolRegistry._tools)
    tool_shadowed = {k: list(v) for k, v in ToolRegistry._shadowed.items()}
    tool_fallbacks = {k: list(v) for k, v in ToolRegistry._FALLBACK_CHAINS.items()}

    clip_kind_snapshot: dict[str, Any] | None = None
    plugin_kinds_snapshot: set[str] | None = None
    try:
        from clipwright.schema import timeline as timeline_mod
        from clipwright.services.clip_kind_registry import ClipKindRegistry

        clip_kind_snapshot = dict(ClipKindRegistry._items)
        plugin_kinds_snapshot = set(timeline_mod._PLUGIN_KIND_VALUES)
    except Exception:
        pass

    try:
        yield
    finally:
        ContributionRegistry._items.clear()
        ContributionRegistry._items.update(contrib_items)
        ContributionRegistry._owners.clear()
        ContributionRegistry._owners.update(contrib_owners)
        ContributionRegistry._declared.clear()
        ContributionRegistry._declared.update(contrib_declared)

        CategoryRegistry._plugins.clear()
        CategoryRegistry._plugins.update(cat_plugins)
        CategoryRegistry._owner_plugin.clear()
        CategoryRegistry._owner_plugin.update(cat_owners)
        CategoryRegistry._builtin_ids.clear()
        CategoryRegistry._builtin_ids.update(cat_builtins)

        ToolRegistry._tools.clear()
        ToolRegistry._tools.update(tool_items)
        ToolRegistry._shadowed.clear()
        ToolRegistry._shadowed.update(tool_shadowed)
        ToolRegistry._FALLBACK_CHAINS.clear()
        ToolRegistry._FALLBACK_CHAINS.update(tool_fallbacks)

        if clip_kind_snapshot is not None:
            try:
                from clipwright.schema import timeline as timeline_mod
                from clipwright.services.clip_kind_registry import ClipKindRegistry

                ClipKindRegistry._items.clear()
                ClipKindRegistry._items.update(clip_kind_snapshot)
                if plugin_kinds_snapshot is not None:
                    timeline_mod._PLUGIN_KIND_VALUES.clear()
                    timeline_mod._PLUGIN_KIND_VALUES.update(plugin_kinds_snapshot)
            except Exception:
                pass


registry_snapshot_guard = registry_snapshot


def apply_e2e_isolation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Callable[[], None]:
    """Configure full `tmp_path` isolation and return a teardown assertion callback."""
    from clipwright import config
    from clipwright.animation.agentic import frames as frames_mod
    from clipwright.animation.mg.generator import _mg_cache_clear
    from clipwright.animation.mg.storage import MGStorage
    from clipwright.services import render as render_mod
    from clipwright.services import task_blackboard
    from clipwright.tool import video as video_tool_mod

    before_count = count_generation_files()

    _mg_cache_clear()
    task_blackboard.reset()

    ws_dir = tmp_path / "workspaces"
    render_dir = tmp_path / "renders"
    vid_cache = tmp_path / "video_cache"
    trim_cache = tmp_path / "trim_cache"
    clipwright_tmp = tmp_path / "clipwright_tmp"
    mg_store_dir = tmp_path / "mg_storage"
    preview_root = tmp_path / "agentic-preview"
    plugin_data_dir = tmp_path / "PluginData"
    for d in (
        ws_dir,
        render_dir,
        vid_cache,
        trim_cache,
        clipwright_tmp,
        mg_store_dir,
        preview_root,
        plugin_data_dir,
    ):
        d.mkdir(parents=True, exist_ok=True)

    orig_storage_init = MGStorage.__init__

    @functools.wraps(orig_storage_init)
    def _isolated_storage_init(self: MGStorage, base_dir: Path | None = None) -> None:
        target = mg_store_dir if base_dir is None else base_dir
        orig_storage_init(self, base_dir=target)

    monkeypatch.setattr(MGStorage, "__init__", _isolated_storage_init)
    monkeypatch.setattr(config.settings, "workspace_dir", str(ws_dir))
    monkeypatch.setattr(config.settings, "render_output_dir", str(render_dir))
    monkeypatch.setattr(config.settings, "workspace_roots", [tmp_path])
    monkeypatch.setattr(config.settings, "plugin_data_dir", plugin_data_dir)
    monkeypatch.setattr(render_mod, "_VIDEO_CACHE_DIR", vid_cache)
    monkeypatch.setattr(render_mod, "_TRIM_CACHE_DIR", trim_cache)
    monkeypatch.setattr(render_mod, "_font_file_cache", None)
    monkeypatch.setattr(render_mod, "_bold_font_cache", {})
    monkeypatch.setattr(video_tool_mod, "_CLIPWRIGHT_TEMP", clipwright_tmp)

    orig_write_preview = frames_mod.write_preview_html

    @functools.wraps(orig_write_preview)
    def _isolated_write_preview(
        mg_def: dict[str, Any],
        params: dict[str, Any] | None = None,
        width: int = 1920,
        height: int = 1080,
        fps: float = 30.0,
        out_dir: Path | None = None,
    ) -> Path:
        target = out_dir
        if target is None:
            import hashlib

            digest_payload = json.dumps(
                {"mg_def": mg_def, "w": width, "h": height},
                sort_keys=True,
                default=str,
            ).encode()
            digest = hashlib.sha256(digest_payload).hexdigest()[:16]
            target = preview_root / digest
        return orig_write_preview(
            mg_def,
            params=params,
            width=width,
            height=height,
            fps=fps,
            out_dir=target,
        )

    monkeypatch.setattr(frames_mod, "write_preview_html", _isolated_write_preview)
    monkeypatch.chdir(tmp_path)

    def _teardown() -> None:
        _mg_cache_clear()
        task_blackboard.reset()
        after_count = count_generation_files()
        assert after_count == before_count, (
            "clipwright/animation/mg/generations file count changed: "
            f"{before_count} -> {after_count}"
        )

    return _teardown


class _IsolationGuard:
    """Dual context-manager / generator guard usable with `with` or `yield from`."""

    def __init__(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self._tmp_path = tmp_path
        self._monkeypatch = monkeypatch
        self._reg_cm: Any = None
        self._teardown: Callable[[], None] | None = None

    def __enter__(self) -> Path:
        self._reg_cm = registry_snapshot()
        self._reg_cm.__enter__()
        try:
            self._teardown = apply_e2e_isolation(self._tmp_path, self._monkeypatch)
        except BaseException:
            self._reg_cm.__exit__(None, None, None)
            self._reg_cm = None
            raise
        return self._tmp_path

    def __exit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        try:
            if self._teardown is not None:
                self._teardown()
        finally:
            if self._reg_cm is not None:
                self._reg_cm.__exit__(exc_type, exc_val, exc_tb)
                self._reg_cm = None

    def __iter__(self) -> Iterator[Path]:
        with self as isolated_path:
            yield isolated_path


def e2e_isolation_guard(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> _IsolationGuard:
    """Reusable isolation guard for `test_animation_e2e_suite.py` autouse fixtures."""
    return _IsolationGuard(tmp_path, monkeypatch)


@pytest.fixture
def e2e_isolation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    """Pytest fixture providing isolated workspace/storage/registry execution in `tmp_path`."""
    yield from e2e_isolation_guard(tmp_path, monkeypatch)


@dataclass
class _RouteRule:
    predicate: Callable[[dict[str, Any]], bool]
    handler: Callable[[dict[str, Any]], Any]


@dataclass
class StubLLMRouter:
    """Fail-closed deterministic router for `LLMService` calls."""

    routes: list[_RouteRule] = field(default_factory=list)
    calls: list[dict[str, Any]] = field(default_factory=list)
    wrap_think: bool = False
    fail_next_calls: int = 0

    def add_route(
        self,
        predicate: Callable[[dict[str, Any]], bool],
        handler: Callable[[dict[str, Any]], Any],
    ) -> None:
        self.routes.append(_RouteRule(predicate=predicate, handler=handler))

    def install(self, monkeypatch: pytest.MonkeyPatch) -> "StubLLMRouter":
        from clipwright.services.llm import LLMService

        router = self

        def _blocked_build_client(self_svc: Any, flash: bool = False) -> Any:
            raise AssertionError(
                f"Live network LLM call blocked by StubLLMRouter "
                f"(provider={getattr(self_svc, 'provider', '')}, flash={flash})"
            )

        async def _fake_generate(
            self_svc: Any,
            messages: list[dict[str, Any]],
            model: str | None = None,
            tools: list[dict[str, Any]] | None = None,
            timeout: int | None = None,
            use_flash: bool = False,
            max_retries: int = 2,
            on_reasoning: Callable[[str], Any] | None = None,
            **kwargs: Any,
        ) -> SimpleNamespace:
            ctx = {
                "kind": "generate",
                "messages": copy.deepcopy(messages),
                "model": model,
                "tools": tools,
                "timeout": timeout,
                "use_flash": use_flash,
                "max_retries": max_retries,
                "kwargs": dict(kwargs),
            }
            router.calls.append(ctx)
            if router.fail_next_calls > 0:
                router.fail_next_calls -= 1
                return SimpleNamespace(
                    content="",
                    success=False,
                    status_code=503,
                    tool_calls=[],
                    usage={"input_tokens": 0, "output_tokens": 0},
                    reasoning_content="",
                )
            resp = router._dispatch(ctx)
            reasoning = str(getattr(resp, "reasoning_content", "") or "")
            if reasoning and on_reasoning is not None:
                on_reasoning(reasoning)
            return resp

        async def _fake_structured_output(
            self_svc: Any,
            system_prompt: str,
            user_prompt: str,
            output_schema: dict[str, Any] | None = None,
            use_flash: bool = False,
            **kwargs: Any,
        ) -> dict[str, Any]:
            ctx = {
                "kind": "structured_output",
                "system_prompt": system_prompt,
                "user_prompt": user_prompt,
                "messages": [
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": user_prompt},
                ],
                "output_schema": output_schema,
                "use_flash": use_flash,
                "kwargs": dict(kwargs),
            }
            router.calls.append(ctx)
            if router.fail_next_calls > 0:
                router.fail_next_calls -= 1
                raise RuntimeError("StubLLMRouter transient failure")
            resp = router._dispatch(ctx)
            if isinstance(resp, dict):
                return resp
            content = getattr(resp, "content", "{}")
            cleaned = re.sub(
                r"<think>.*?</think>",
                "",
                str(content),
                flags=re.DOTALL | re.IGNORECASE,
            ).strip()
            return json.loads(cleaned)

        async def _fake_ask(
            self_svc: Any,
            prompt: str,
            tools: list[dict[str, Any]] | None = None,
            use_flash: bool = False,
            **kwargs: Any,
        ) -> SimpleNamespace:
            system_prompt = str(kwargs.pop("system_prompt", "") or "")
            ctx = {
                "kind": "ask",
                "messages": [
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": prompt},
                ],
                "system_prompt": system_prompt,
                "user_prompt": prompt,
                "tools": tools,
                "use_flash": use_flash,
                "kwargs": dict(kwargs),
            }
            router.calls.append(ctx)
            if router.fail_next_calls > 0:
                router.fail_next_calls -= 1
                return SimpleNamespace(
                    content="",
                    success=False,
                    status_code=503,
                    tool_calls=[],
                    usage={"input_tokens": 0, "output_tokens": 0},
                    reasoning_content="",
                )
            return router._dispatch(ctx)

        monkeypatch.setattr(LLMService, "_build_client", _blocked_build_client)
        if hasattr(LLMService, "_construct_client"):
            def _blocked_construct_client(provider: str = "", *args: Any, **kwargs: Any) -> Any:
                raise AssertionError(
                    f"Live network LLM call blocked by StubLLMRouter "
                    f"(_construct_client provider={provider})"
                )

            monkeypatch.setattr(
                LLMService, "_construct_client", staticmethod(_blocked_construct_client)
            )
        monkeypatch.setattr(LLMService, "generate", _fake_generate)
        monkeypatch.setattr(LLMService, "structured_output", _fake_structured_output)
        monkeypatch.setattr(LLMService, "ask", _fake_ask)
        return router

    def _make_response(self, payload: Any, tool_calls: list[Any] | None = None) -> SimpleNamespace:
        if isinstance(payload, SimpleNamespace):
            return payload
        if isinstance(payload, str):
            text = payload
        else:
            text = json.dumps(payload, ensure_ascii=False)
        if self.wrap_think and not text.lstrip().startswith("<think>"):
            text = f"<think>deterministic stub reasoning</think>\n{text}"
        return SimpleNamespace(
            content=text,
            success=True,
            status_code=200,
            tool_calls=tool_calls or [],
            usage={"input_tokens": 12, "output_tokens": 24},
            reasoning_content="",
        )

    def _dispatch(self, ctx: dict[str, Any]) -> Any:
        for rule in reversed(self.routes):
            if rule.predicate(ctx):
                res = rule.handler(ctx)
                if ctx["kind"] == "structured_output" and isinstance(res, dict):
                    return res
                return self._make_response(res)

        joined = "\n".join(str(m.get("content") or "") for m in ctx.get("messages") or [])
        schema = ctx.get("output_schema") or {}
        schema_props = (
            set((schema.get("properties") or {}).keys())
            if isinstance(schema, dict)
            else set()
        )

        # 1. VLM Subject Detection contact sheet
        if (
            "salient_regions" in joined
            or "contact sheet" in joined.lower()
            or "observations" in schema_props
        ):
            payload = {
                "observations": [
                    {
                        "time_sec": 0.0,
                        "persons": [
                            {
                                "x": 0.36,
                                "y": 0.14,
                                "w": 0.28,
                                "h": 0.72,
                                "confidence": 0.92,
                                "label": "speaker",
                            }
                        ],
                        "faces": [
                            {
                                "x": 0.43,
                                "y": 0.18,
                                "w": 0.14,
                                "h": 0.20,
                                "confidence": 0.95,
                                "label": "face",
                            }
                        ],
                        "salient_regions": [
                            {
                                "x": 0.68,
                                "y": 0.22,
                                "w": 0.24,
                                "h": 0.38,
                                "confidence": 0.88,
                                "label": "whiteboard",
                            }
                        ],
                        "notes": "speaker centered with whiteboard prop on right",
                    }
                ]
            }
            return payload if ctx["kind"] == "structured_output" else self._make_response(payload)

        # 2. Visual judge / inspect_frames VLM review
        if "findings" in joined and (
            "视觉" in joined or "inspect" in joined.lower() or "visual" in joined.lower()
        ):
            payload = {
                "score": 4.6,
                "verdict": "pass",
                "findings": [],
                "dimensions": {
                    "layout": 4.8,
                    "readability": 4.7,
                    "subject_fidelity": 4.6,
                    "text_hygiene": 4.8,
                    "aesthetic_harmony": 4.5,
                },
            }
            return payload if ctx["kind"] == "structured_output" else self._make_response(payload)

        # 3. StyleInterpreter palette JSON
        if "primary_color" in joined or "secondary_color" in joined or "text_color" in joined:
            payload = {
                "primary_color": "#0f172a",
                "secondary_color": "#1e293b",
                "accent_color": "#f59e0b",
                "text_color": "#f8fafc",
            }
            return payload if ctx["kind"] == "structured_output" else self._make_response(payload)

        # 4. StructureAgent scenes / markers
        if "scenes" in schema_props:
            payload = {
                "scenes": [
                    {
                        "index": 0,
                        "title": "核心洞察",
                        "description": "开场展示 【逻辑动画】bar_chart：核心指标对比",
                        "keywords": ["指标", "对比"],
                        "duration_sec": 4.0,
                        "voiceover_script": "让我们看看今年核心指标的显著增长。",
                    },
                    {
                        "index": 1,
                        "title": "方法拆解",
                        "description": "分步推演 【文字动画】text_fade_in：三步达成",
                        "keywords": ["步骤", "方法"],
                        "duration_sec": 4.0,
                        "voiceover_script": "通过三步流程即可稳步落地。",
                    },
                ]
            }
            return payload if ctx["kind"] == "structured_output" else self._make_response(payload)

        if "markers" in schema_props:
            payload = {"markers": []}
            return payload if ctx["kind"] == "structured_output" else self._make_response(payload)

        # 5. Text animation JSON
        if "text_animation" in joined or "duration_reason" in joined:
            payload = {
                "animation_id": "stub_text_mg",
                "width": 1920,
                "height": 1080,
                "duration_sec": 3.0,
                "text_animation": {
                    "style": {"fill": "#ffffff", "font_size": 68, "position": "center"},
                    "motion": {"type": "fade_in", "reveal_sec": 0.45},
                    "display_sec": 3.0,
                    "duration_reason": "Stub deterministic text display duration",
                },
                "elements": [
                    {
                        "type": "text",
                        "content": "核心重点",
                        "x": "center",
                        "y": "center",
                        "font_size": 68,
                        "font_color": "#ffffff",
                        "keyframes": [
                            {"time": 0.0, "opacity": 0.0, "translate_y": 24},
                            {"time": 0.45, "opacity": 1.0, "translate_y": 0},
                            {"time": 3.0, "opacity": 1.0, "translate_y": 0},
                        ],
                    }
                ],
            }
            return payload if ctx["kind"] == "structured_output" else self._make_response(payload)

        # 6. MG Critique verdict
        if "critique" in joined.lower() or ("评分" in joined and "animation_id" not in joined):
            payload = {"passed": True, "score": 9.0, "issues": []}
            return payload if ctx["kind"] == "structured_output" else self._make_response(payload)

        # 7. Default MGDef JSON
        mg_payload = make_valid_mg_v1(animation_id="stub_mg_default", duration_sec=3.0)
        return mg_payload if ctx["kind"] == "structured_output" else self._make_response(mg_payload)


@pytest.fixture
def stub_llm(monkeypatch: pytest.MonkeyPatch) -> StubLLMRouter:
    """Install fail-closed deterministic StubLLMRouter."""
    return StubLLMRouter().install(monkeypatch)


def probe_mp4(path: str | Path) -> dict[str, Any]:
    """Run `ffprobe` on a media file and return normalized stream/format metadata."""
    _require_ffmpeg()
    p = Path(path)
    assert p.exists(), f"Media file does not exist: {p}"
    cmd = [
        "ffprobe",
        "-v",
        "error",
        "-show_format",
        "-show_streams",
        "-of",
        "json",
        str(p),
    ]
    res = subprocess.run(cmd, capture_output=True, text=True, check=True)
    data = json.loads(res.stdout or "{}")
    streams = data.get("streams") or []
    fmt = data.get("format") or {}
    video = next((s for s in streams if s.get("codec_type") == "video"), None)
    audio = next((s for s in streams if s.get("codec_type") == "audio"), None)
    pix_fmt = str((video or {}).get("pix_fmt") or "")
    return {
        "format": fmt,
        "streams": streams,
        "video": video,
        "audio": audio,
        "width": int((video or {}).get("width") or 0),
        "height": int((video or {}).get("height") or 0),
        "color_space": str((video or {}).get("color_space") or ""),
        "color_primaries": str((video or {}).get("color_primaries") or ""),
        "color_transfer": str((video or {}).get("color_transfer") or ""),
        "r_frame_rate": str((video or {}).get("r_frame_rate") or ""),
        "avg_frame_rate": str((video or {}).get("avg_frame_rate") or ""),
        "pix_fmt": pix_fmt,
        "has_alpha": ("a" in pix_fmt and pix_fmt not in ("yuv420p", "yuv422p", "yuv444p")),
        "duration": float(fmt.get("duration") or (video or {}).get("duration") or 0.0),
        "video_duration": float((video or {}).get("duration") or 0.0),
        "audio_duration": float((audio or {}).get("duration") or 0.0),
        "bit_rate": int(fmt.get("bit_rate") or (video or {}).get("bit_rate") or 0),
        "has_audio": audio is not None,
    }


def assert_av_sync(
    info: dict[str, Any],
    *,
    max_drift_sec: float = 0.1,
    expected_duration: float | None = None,
) -> None:
    """Assert rendered video and audio streams exist and match within `max_drift_sec`."""
    assert info.get("video") is not None, "Rendered media missing video stream"
    assert info.get("audio") is not None and info.get("has_audio") is True, (
        "Rendered media missing audio stream"
    )
    # A container duration cannot prove both streams have the same time span.
    video, audio = info["video"], info["audio"]
    v_dur = float(info.get("video_duration") or video.get("duration") or 0.0)
    a_dur = float(info.get("audio_duration") or audio.get("duration") or 0.0)
    assert v_dur > 0.0 and a_dur > 0.0, f"Invalid stream durations: video={v_dur}, audio={a_dur}"
    v_start = float(video.get("start_time") or 0.0)
    a_start = float(audio.get("start_time") or 0.0)
    for label, delta in (
        ("start", v_start - a_start),
        ("duration", v_dur - a_dur),
        ("end", (v_start + v_dur) - (a_start + a_dur)),
    ):
        assert abs(delta) <= max_drift_sec + 1e-9, (
            f"AV sync {label} drift {delta:.3f}s exceeds {max_drift_sec:.3f}s"
        )
    if expected_duration is not None:
        assert abs(v_dur - expected_duration) <= max_drift_sec, (
            f"Video duration {v_dur:.3f}s deviates from expected {expected_duration:.3f}s"
        )


def count_lossy_reencodes(cmds: list[list[str]], *, include_trims: bool = False) -> int:
    """Count FFmpeg timeline-level lossy video encode passes from recorded command lists."""
    lossless_or_alpha_codecs = {"copy", "qtrle", "prores", "prores_ks", "ffv1", "png", "rawvideo"}
    video_exts = {".mp4", ".mkv", ".mov", ".webm", ".ts"}
    lossy_count = 0
    for cmd in cmds:
        if not cmd:
            continue
        exe = Path(str(cmd[0])).stem.lower()
        if "ffmpeg" not in exe:
            continue
        out_path = str(cmd[-1])
        if Path(out_path).suffix.lower() not in video_exts:
            continue
        out_name = Path(out_path).name.lower()
        if not include_trims and (
            "trim_cache" in out_path.lower()
            or out_name.startswith(("trim_", "fallback_", "gap"))
        ):
            continue
        vcodec = ""
        for idx, tok in enumerate(cmd[:-1]):
            if tok in ("-c:v", "-vcodec", "-codec:v", "-c:v:0", "-codec:v:0"):
                vcodec = str(cmd[idx + 1]).strip().lower()
            elif tok == "-c" and idx + 1 < len(cmd):
                vcodec = str(cmd[idx + 1]).strip().lower()
        if vcodec in lossless_or_alpha_codecs:
            continue
        if "-vn" in cmd:
            continue
        lossy_count += 1
    return lossy_count


def _as_bbox_coords(box: Any) -> tuple[float, float, float, float]:
    """Normalize a box given as `(x0, y0, x1, y1)` or `{x, y, width/w, height/h}`."""
    if isinstance(box, dict):
        x = float(box.get("x", 0.0) or 0.0)
        y = float(box.get("y", 0.0) or 0.0)
        w = float(box.get("width", box.get("w", 0.0)) or 0.0)
        h = float(box.get("height", box.get("h", 0.0)) or 0.0)
        return (x, y, x + w, y + h)
    vals = tuple(box)
    assert len(vals) == 4, f"Expected 4-value bbox, got {box!r}"
    return (float(vals[0]), float(vals[1]), float(vals[2]), float(vals[3]))


def _normalize_box_collection(boxes: Any) -> list[tuple[float, float, float, float]]:
    """Accept a single bbox or a sequence of bboxes (tuples or dicts)."""
    if boxes is None:
        return []
    if isinstance(boxes, dict):
        return [_as_bbox_coords(boxes)]
    if isinstance(boxes, (list, tuple)):
        if (
            len(boxes) == 4
            and all(isinstance(v, (int, float)) and not isinstance(v, bool) for v in boxes)
        ):
            return [_as_bbox_coords(boxes)]
        return [_as_bbox_coords(item) for item in boxes]
    raise TypeError(f"Unsupported bbox collection: {type(boxes).__name__}")


def boxes_intersection_area(
    a: Any,
    b: Any,
) -> float:
    """Return intersection area between two boxes (tuple or dict form)."""
    ax0, ay0, ax1, ay1 = _as_bbox_coords(a)
    bx0, by0, bx1, by1 = _as_bbox_coords(b)
    ix = max(0.0, min(ax1, bx1) - max(ax0, bx0))
    iy = max(0.0, min(ay1, by1) - max(ay0, by0))
    return ix * iy


def face_caption_overlap_ratio(
    avoid_boxes: Any,
    anim_boxes: Any,
) -> float:
    """Return total intersection / total avoid-box area (`0.0` means zero collision).

    Accepts either single bbox values or collections of bboxes (tuple/list/dict).
    """
    avoid = _normalize_box_collection(avoid_boxes)
    anim = _normalize_box_collection(anim_boxes)
    if not avoid or not anim:
        return 0.0
    total_avoid = sum(max(0.0, (x1 - x0) * (y1 - y0)) for x0, y0, x1, y1 in avoid)
    if total_avoid <= 0.0:
        return 0.0
    overlap = sum(boxes_intersection_area(ab, eb) for ab in avoid for eb in anim)
    return overlap / total_avoid


def _parse_hex_rgb(color: str | tuple[int, int, int]) -> tuple[int, int, int]:
    if isinstance(color, tuple):
        return int(color[0]), int(color[1]), int(color[2])
    s = str(color or "").strip().lstrip("#")
    if len(s) == 3:
        s = "".join(ch * 2 for ch in s)
    elif len(s) == 8:
        s = s[:6]
    if len(s) != 6:
        raise ValueError(f"Unsupported hex color: {color!r}")
    return int(s[0:2], 16), int(s[2:4], 16), int(s[4:6], 16)


def wcag_contrast_ratio(
    fg_color: str | tuple[int, int, int],
    bg_color: str | tuple[int, int, int],
) -> float:
    """Compute WCAG 2.1 contrast ratio (>= 4.5 for AA normal text)."""
    def _rel_luma(rgb: tuple[int, int, int]) -> float:
        chans: list[float] = []
        for c in rgb:
            cs = c / 255.0
            chans.append(cs / 12.92 if cs <= 0.03928 else ((cs + 0.055) / 1.055) ** 2.4)
        return 0.2126 * chans[0] + 0.7152 * chans[1] + 0.0722 * chans[2]

    l1 = _rel_luma(_parse_hex_rgb(fg_color))
    l2 = _rel_luma(_parse_hex_rgb(bg_color))
    hi, lo = max(l1, l2), min(l1, l2)
    return (hi + 0.05) / (lo + 0.05)


def make_fastpath_benchmark_suite() -> list[tuple[str, dict[str, Any]]]:
    """Build a varied 10-item benchmark (titles, lower-thirds, kinetic, cards, rings, v2)."""
    items: list[tuple[str, dict[str, Any]]] = [
        (
            "title_reveal",
            {
                "animation_id": "bench_title",
                "width": 1920,
                "height": 1080,
                "duration_sec": 3.0,
                "style": {"background": "transparent"},
                "elements": [
                    {
                        "type": "text",
                        "id": "title_0",
                        "name": "主标题",
                        "content": "核心突破标题",
                        "x": "center",
                        "y": "center",
                        "text_align": "center",
                        "text_stroke": "2px #0f172a",
                        "font_size": 76,
                        "font_color": "#ffffff",
                        "keyframes": [
                            {"time": 0.0, "opacity": 0.0, "translate_y": 24},
                            {"time": 0.6, "opacity": 1.0, "translate_y": 0},
                            {"time": 3.0, "opacity": 1.0, "translate_y": 0},
                        ],
                    }
                ],
            },
        ),
        (
            "lower_third",
            {
                "animation_id": "bench_lower_third",
                "width": 1920,
                "height": 1080,
                "duration_sec": 3.0,
                "elements": [
                    {
                        "type": "shape",
                        "id": "lt_bg",
                        "shape": "rect",
                        "x": "left",
                        "y": "bottom",
                        "x_offset": 80,
                        "y_offset": 120,
                        "width": 520,
                        "height": 96,
                        "background": "#0f172a",
                        "border_radius": 12,
                        "keyframes": [
                            {"time": 0.0, "opacity": 0.0, "translate_x": -40},
                            {"time": 0.5, "opacity": 1.0, "translate_x": 0},
                            {"time": 3.0, "opacity": 1.0, "translate_x": 0},
                        ],
                    },
                    {
                        "type": "text",
                        "id": "lt_txt",
                        "content": "主讲人 · 架构师",
                        "x": "left",
                        "y": "bottom",
                        "x_offset": 104,
                        "y_offset": 144,
                        "font_size": 42,
                        "font_color": "#f8fafc",
                        "keyframes": [
                            {"time": 0.0, "opacity": 0.0},
                            {"time": 0.5, "opacity": 1.0},
                            {"time": 3.0, "opacity": 1.0},
                        ],
                    },
                ],
            },
        ),
        (
            "kinetic_text",
            {
                "animation_id": "bench_kinetic",
                "width": 1920,
                "height": 1080,
                "duration_sec": 2.5,
                "elements": [
                    {
                        "type": "text",
                        "id": "kin_0",
                        "name": "动能字",
                        "content": "效率提升 300%",
                        "x": "center",
                        "y": "center",
                        "font_size": 84,
                        "font_color": "#fbbf24",
                        "keyframes": [
                            {
                                "time": 0.0,
                                "opacity": 0.0,
                                "scale_x": 0.7,
                                "scale_y": 0.7,
                                "rotate": -6,
                            },
                            {
                                "time": 0.5,
                                "opacity": 1.0,
                                "scale_x": 1.0,
                                "scale_y": 1.0,
                                "rotate": 0,
                            },
                            {
                                "time": 2.5,
                                "opacity": 1.0,
                                "scale_x": 1.0,
                                "scale_y": 1.0,
                                "rotate": 0,
                            },
                        ],
                    }
                ],
            },
        ),
        (
            "bar_card",
            {
                "animation_id": "bench_bar_card",
                "width": 1920,
                "height": 1080,
                "duration_sec": 3.0,
                "elements": [
                    {
                        "type": "shape",
                        "shape": "rect",
                        "x": 200,
                        "y": 300,
                        "width": 600,
                        "height": 220,
                        "background": "#1e293b",
                        "border_radius": 16,
                        "keyframes": [
                            {"time": 0.0, "opacity": 0.0},
                            {"time": 0.4, "opacity": 1.0},
                            {"time": 3.0, "opacity": 1.0},
                        ],
                    },
                    {
                        "type": "line",
                        "x": 240,
                        "y": 420,
                        "width": 440,
                        "height": 16,
                        "color": "#38bdf8",
                        "keyframes": [
                            {"time": 0.0, "width": 20},
                            {"time": 1.0, "width": 440},
                            {"time": 3.0, "width": 440},
                        ],
                    },
                    {
                        "type": "text",
                        "content": "吞吐量对比",
                        "x": 240,
                        "y": 340,
                        "font_size": 44,
                        "font_color": "#ffffff",
                        "keyframes": [{"time": 0.0, "opacity": 1.0}, {"time": 3.0, "opacity": 1.0}],
                    },
                ],
            },
        ),
        (
            "ring_stat",
            {
                "animation_id": "bench_ring_stat",
                "width": 1920,
                "height": 1080,
                "duration_sec": 3.0,
                "elements": [
                    {
                        "type": "ring",
                        "x": 860,
                        "y": 440,
                        "width": 200,
                        "height": 200,
                        "stroke_width": 12,
                        "stroke_color": "#38bdf8",
                        "keyframes": [
                            {"time": 0.0, "scale": 0.6, "opacity": 0.0},
                            {"time": 0.6, "scale": 1.0, "opacity": 1.0},
                            {"time": 3.0, "scale": 1.0, "opacity": 1.0},
                        ],
                    },
                    {
                        "type": "circle",
                        "x": 910,
                        "y": 490,
                        "width": 100,
                        "height": 100,
                        "background": "#0f172a",
                        "keyframes": [{"time": 0.0, "opacity": 1.0}, {"time": 3.0, "opacity": 1.0}],
                    },
                    {
                        "type": "text",
                        "content": "96%",
                        "x": "center",
                        "y": "center",
                        "font_size": 48,
                        "font_color": "#ffffff",
                        "keyframes": [{"time": 0.0, "opacity": 1.0}, {"time": 3.0, "opacity": 1.0}],
                    },
                ],
            },
        ),
        (
            "centered_line",
            {
                "animation_id": "bench_centered_line",
                "width": 1920,
                "height": 1080,
                "duration_sec": 2.0,
                "elements": [
                    {
                        "type": "line",
                        "id": "rule_line",
                        "x": "center",
                        "y": "center",
                        "width": 320,
                        "height": 6,
                        "color": "#f59e0b",
                        "keyframes": [
                            {"time": 0.0, "scale_x": 0.1},
                            {"time": 0.5, "scale_x": 1.0},
                            {"time": 2.0, "scale_x": 1.0},
                        ],
                    }
                ],
            },
        ),
        (
            "cjk_card",
            {
                "animation_id": "bench_cjk_card",
                "width": 1920,
                "height": 1080,
                "duration_sec": 3.0,
                "elements": [
                    {
                        "type": "bg",
                        "background": "#0f172a",
                        "keyframes": [{"time": 0.0, "opacity": 1.0}, {"time": 3.0, "opacity": 1.0}],
                    },
                    {
                        "type": "text",
                        "content": "中文排版与自动换行验证",
                        "x": "center",
                        "y": "center",
                        "text_align": "center",
                        "font_size": 56,
                        "font_color": "#f8fafc",
                        "keyframes": [
                            {"time": 0.0, "opacity": 0.0},
                            {"time": 0.5, "opacity": 1.0},
                            {"time": 3.0, "opacity": 1.0},
                        ],
                    },
                ],
            },
        ),
        (
            "arc_gauge",
            {
                "animation_id": "bench_arc_gauge",
                "width": 1920,
                "height": 1080,
                "duration_sec": 2.0,
                "elements": [
                    {
                        "type": "arc",
                        "x": 800,
                        "y": 400,
                        "width": 240,
                        "height": 240,
                        "stroke_width": 10,
                        "stroke_color": "#22c55e",
                        "keyframes": [
                            {"time": 0.0, "rotate": -90},
                            {"time": 0.8, "rotate": 0},
                            {"time": 2.0, "rotate": 0},
                        ],
                    }
                ],
            },
        ),
        (
            "complex_svg_v2",
            {
                "animation_id": "bench_svg_v2",
                "width": 1920,
                "height": 1080,
                "duration_sec": 3.0,
                "elements": [
                    {
                        "type": "svg_path",
                        "id": "curve_0",
                        "x": 200,
                        "y": 200,
                        "width": 400,
                        "height": 200,
                        "d": "M 0 150 Q 150 20 400 80",
                        "stroke_color": "#38bdf8",
                        "stroke_width": 6,
                        "keyframes": [
                            {"time": 0.0, "opacity": 0.0, "stroke_dashoffset": 500},
                            {"time": 1.0, "opacity": 1.0, "stroke_dashoffset": 0},
                            {"time": 3.0, "opacity": 1.0, "stroke_dashoffset": 0},
                        ],
                    }
                ],
            },
        ),
        (
            "complex_counter_wipe",
            make_valid_mg_v2(duration_sec=3.0),
        ),
    ]
    return items


class SyntheticMediaFactory:
    """Deterministic `tmp_path` media generator for Tier 2–4 E2E tests."""

    def __init__(self, base_dir: Path) -> None:
        self.base_dir = Path(base_dir)
        self.base_dir.mkdir(parents=True, exist_ok=True)

    @staticmethod
    def probe_mp4(path: str | Path) -> dict[str, Any]:
        return probe_mp4(path)

    def make_png(
        self,
        name: str = "sample.png",
        size: tuple[int, int] = (64, 64),
        color: tuple[int, int, int, int] = (255, 80, 20, 255),
    ) -> Path:
        from PIL import Image

        out = self.base_dir / name
        out.parent.mkdir(parents=True, exist_ok=True)
        Image.new("RGBA", size, color).save(out)
        return out

    def make_silence_or_tone_wav(
        self,
        name: str = "speech.wav",
        duration: float = 2.0,
        freq: int = 440,
        *,
        silence: bool = False,
        sample_rate: int = 44100,
    ) -> Path:
        _require_ffmpeg()
        out = self.base_dir / name
        out.parent.mkdir(parents=True, exist_ok=True)
        source = (
            f"anullsrc=r={sample_rate}:cl=mono"
            if silence or freq <= 0
            else f"sine=frequency={freq}:sample_rate={sample_rate}:duration={duration}"
        )
        cmd = [
            "ffmpeg",
            "-y",
            "-f",
            "lavfi",
            "-i",
            source,
            "-t",
            str(duration),
            "-c:a",
            "pcm_s16le",
            str(out),
        ]
        subprocess.run(cmd, capture_output=True, check=True)
        return out

    def make_audio_wav(
        self,
        name: str = "speech.wav",
        duration: float = 2.0,
        freq: int = 440,
    ) -> Path:
        return self.make_silence_or_tone_wav(name=name, duration=duration, freq=freq, silence=False)

    def make_bg_video(
        self,
        name: str = "bg.mp4",
        duration: float = 2.0,
        size: tuple[int, int] = (640, 360),
        fps: float | str = 25,
        color: str = "#182030",
        with_audio: bool = True,
    ) -> Path:
        _require_ffmpeg()
        out = self.base_dir / name
        out.parent.mkdir(parents=True, exist_ok=True)
        w, h = size
        cmd = [
            "ffmpeg",
            "-y",
            "-f",
            "lavfi",
            "-i",
            f"color=c={color}:s={w}x{h}:r={fps}:d={duration}",
        ]
        if with_audio:
            cmd += [
                "-f",
                "lavfi",
                "-i",
                f"sine=frequency=440:sample_rate=44100:duration={duration}",
            ]
        cmd += [
            "-c:v",
            "libx264",
            "-pix_fmt",
            "yuv420p",
            "-colorspace",
            "bt709",
            "-color_primaries",
            "bt709",
            "-color_trc",
            "bt709",
        ]
        if with_audio:
            cmd += ["-c:a", "aac", "-shortest"]
        cmd.append(str(out))
        subprocess.run(cmd, capture_output=True, check=True)
        return out

    def make_talking_head_video(
        self,
        name: str = "talking_head.mp4",
        duration: float = 3.0,
        size: tuple[int, int] = (640, 360),
        fps: int | str = 25,
        anchor: str = "center",
        with_audio: bool = True,
    ) -> Path:
        """Render synthetic frames with a clearly contrasting speaker face/torso silhouette."""
        _require_ffmpeg()
        from PIL import Image, ImageDraw

        w, h = size
        frames_dir = self.base_dir / f"_frames_{Path(name).stem}"
        frames_dir.mkdir(parents=True, exist_ok=True)

        if isinstance(fps, str) and "/" in fps:
            num, den = fps.split("/", 1)
            fps_num = float(num) / float(den)
        else:
            fps_num = float(fps)

        cx_ratio = {"left": 0.25, "center": 0.50, "right": 0.75}.get(anchor, 0.50)
        cx = int(w * cx_ratio)
        face_r = max(24, int(min(w, h) * 0.13))
        face_cy = int(h * 0.34)
        total_frames = max(1, int(round(duration * fps_num)))

        for idx in range(total_frames):
            img = Image.new("RGB", (w, h), (22, 28, 42))
            draw = ImageDraw.Draw(img)
            # Subtle studio gradient-like backdrop blocks
            draw.rectangle([0, int(h * 0.72), w, h], fill=(32, 40, 58))
            # Shoulders / torso
            draw.ellipse(
                [
                    cx - int(face_r * 2.1),
                    face_cy + int(face_r * 0.9),
                    cx + int(face_r * 2.1),
                    h + face_r,
                ],
                fill=(45, 95, 165),
            )
            # Face ellipse (skin tone contrasting with dark blue backdrop)
            draw.ellipse(
                [
                    cx - face_r,
                    face_cy - int(face_r * 1.15),
                    cx + face_r,
                    face_cy + int(face_r * 1.15),
                ],
                fill=(235, 195, 165),
                outline=(190, 145, 115),
                width=2,
            )
            # Eyes, brows, nose & mouth so Haar frontalface cascades can match features
            eye_y = face_cy - int(face_r * 0.22)
            eye_dx = int(face_r * 0.40)
            eye_r = max(3, int(face_r * 0.11))
            draw.rectangle(
                [cx - eye_dx - eye_r, eye_y - eye_r * 2, cx - eye_dx + eye_r, eye_y - eye_r],
                fill=(40, 30, 25),
            )
            draw.rectangle(
                [cx + eye_dx - eye_r, eye_y - eye_r * 2, cx + eye_dx + eye_r, eye_y - eye_r],
                fill=(40, 30, 25),
            )
            draw.ellipse(
                [cx - eye_dx - eye_r, eye_y - eye_r, cx - eye_dx + eye_r, eye_y + eye_r],
                fill=(25, 25, 30),
            )
            draw.ellipse(
                [cx + eye_dx - eye_r, eye_y - eye_r, cx + eye_dx + eye_r, eye_y + eye_r],
                fill=(25, 25, 30),
            )
            draw.line([cx, eye_y, cx, face_cy + int(face_r * 0.25)], fill=(175, 125, 95), width=2)
            mouth_open = 2 + (idx % 4)
            draw.rectangle(
                [
                    cx - int(face_r * 0.35),
                    face_cy + int(face_r * 0.48),
                    cx + int(face_r * 0.35),
                    face_cy + int(face_r * 0.48) + mouth_open,
                ],
                fill=(155, 65, 65),
            )
            img.save(frames_dir / f"f_{idx:04d}.png")

        out = self.base_dir / name
        cmd = [
            "ffmpeg",
            "-y",
            "-framerate",
            str(fps),
            "-i",
            str(frames_dir / "f_%04d.png"),
        ]
        if with_audio:
            cmd += [
                "-f",
                "lavfi",
                "-i",
                f"sine=frequency=330:sample_rate=44100:duration={duration}",
            ]
        cmd += [
            "-c:v",
            "libx264",
            "-pix_fmt",
            "yuv420p",
            "-colorspace",
            "bt709",
            "-color_primaries",
            "bt709",
            "-color_trc",
            "bt709",
        ]
        if with_audio:
            cmd += ["-c:a", "aac", "-shortest"]
        cmd.append(str(out))
        subprocess.run(cmd, capture_output=True, check=True)
        shutil.rmtree(frames_dir, ignore_errors=True)
        return out


@pytest.fixture
def synthetic_media(tmp_path: Path) -> SyntheticMediaFactory:
    return SyntheticMediaFactory(tmp_path / "media")


def make_valid_mg_v1(
    *,
    animation_id: str = "sample_v1",
    duration_sec: float = 3.0,
    width: int = 1920,
    height: int = 1080,
    content: str = "核心观点",
) -> dict[str, Any]:
    """Return a valid MGDef v1 payload satisfying strict endpoints."""
    mid = round(min(0.6, duration_sec * 0.3), 3)
    return {
        "animation_id": animation_id,
        "width": width,
        "height": height,
        "duration_sec": duration_sec,
        "elements": [
            {
                "type": "shape",
                "shape": "rect",
                "x": 360,
                "y": 400,
                "width": 1200,
                "height": 240,
                "background": "rgba(15, 23, 42, 0.85)",
                "border_radius": 18,
                "keyframes": [
                    {"time": 0.0, "opacity": 0.0, "scale": 0.92, "easing": "ease-out"},
                    {"time": mid, "opacity": 1.0, "scale": 1.0, "easing": "ease-out"},
                    {"time": duration_sec, "opacity": 1.0, "scale": 1.0},
                ],
            },
            {
                "type": "text",
                "content": content,
                "x": "center",
                "y": "center",
                "font_size": 72,
                "font_color": "#f8fafc",
                "text_stroke": "2px #0f172a",
                "keyframes": [
                    {"time": 0.0, "opacity": 0.0, "translate_y": 28, "easing": "ease-out"},
                    {"time": mid, "opacity": 1.0, "translate_y": 0, "easing": "ease-out"},
                    {"time": duration_sec, "opacity": 1.0, "translate_y": 0},
                ],
            },
        ],
    }


def make_valid_mg_v2(
    *,
    duration_sec: float = 4.0,
    width: int = 1920,
    height: int = 1080,
) -> dict[str, Any]:
    """Return a representative MGDef v2 payload exercising all 5 v2 primitives + camera."""
    return {
        "animation_id": "sample_v2_all_primitives",
        "width": width,
        "height": height,
        "duration_sec": duration_sec,
        "camera": {
            "zoom_from": 1.0,
            "zoom_to": 1.04,
            "pan_x": 0.0,
            "pan_y": -10.0,
            "easing": "ease-out",
        },
        "elements": [
            {
                "type": "backdrop_card",
                "id": "card_bg",
                "x": 160,
                "y": 140,
                "width": 720,
                "height": 340,
                "background": "rgba(15, 23, 42, 0.78)",
                "border_radius": 24,
                "keyframes": [
                    {"time": 0.0, "opacity": 0.0, "translate_y": 20},
                    {"time": 0.5, "opacity": 1.0, "translate_y": 0},
                    {"time": duration_sec, "opacity": 1.0, "translate_y": 0},
                ],
            },
            {
                "type": "svg_path",
                "id": "trend_curve",
                "x": 200,
                "y": 240,
                "width": 400,
                "height": 160,
                "d": "M 0 120 Q 120 20 240 80 T 400 10",
                "stroke_color": "#38bdf8",
                "stroke_width": 6,
                "keyframes": [
                    {"time": 0.0, "opacity": 0.0, "stroke_dashoffset": 500},
                    {"time": 1.2, "opacity": 1.0, "stroke_dashoffset": 0},
                    {"time": duration_sec, "opacity": 1.0, "stroke_dashoffset": 0},
                ],
            },
            {
                "type": "counter",
                "id": "kpi_num",
                "x": 220,
                "y": 180,
                "from_val": 0.0,
                "to_val": 128.5,
                "decimals": 1,
                "suffix": "万",
                "font_size": 64,
                "font_color": "#fbbf24",
                "keyframes": [
                    {"time": 0.0, "opacity": 0.0},
                    {"time": 0.4, "opacity": 1.0},
                    {"time": duration_sec, "opacity": 1.0},
                ],
            },
            {
                "type": "clip_wipe",
                "id": "wipe_banner",
                "x": 980,
                "y": 220,
                "width": 680,
                "height": 120,
                "background": "#0ea5e9",
                "keyframes": [
                    {"time": 0.0, "opacity": 1.0, "clip_inset": [0, 100, 0, 0]},
                    {"time": 0.8, "opacity": 1.0, "clip_inset": [0, 0, 0, 0]},
                    {"time": duration_sec, "opacity": 1.0, "clip_inset": [0, 0, 0, 0]},
                ],
            },
            {
                "type": "group",
                "id": "callout_grp",
                "x": 980,
                "y": 400,
                "width": 680,
                "height": 200,
                "keyframes": [
                    {"time": 0.0, "opacity": 0.0, "translate_x": 40},
                    {"time": 0.7, "opacity": 1.0, "translate_x": 0},
                    {"time": duration_sec, "opacity": 1.0, "translate_x": 0},
                ],
                "children": [
                    {
                        "type": "text",
                        "content": "分组继承文本",
                        "x": 20,
                        "y": 20,
                        "font_size": 48,
                        "font_color": "#ffffff",
                        "keyframes": [
                            {"time": 0.0, "opacity": 1.0},
                            {"time": duration_sec, "opacity": 1.0},
                        ],
                    }
                ],
            },
        ],
    }


build_sample_mg_v1 = make_valid_mg_v1
build_sample_mg_v2 = make_valid_mg_v2


def _render_mg_html_best_effort(
    mg_def: dict[str, Any],
    *,
    width: int,
    height: int,
    fps: float,
) -> str:
    try:
        from clipwright.animation.mg_renderer import MGRenderer

        return MGRenderer.render(mg_def, {}, width=width, height=height, fps=fps)
    except Exception:
        return ""


def make_sample_timeline(
    *,
    video_path: str | Path = "",
    audio_path: str | Path = "",
    width: int = 640,
    height: int = 360,
    fps: float = 25.0,
    duration_sec: float = 2.0,
    mg_def: dict[str, Any] | None = None,
    caption_text: str = "核心观点展示",
) -> Any:
    """Build a canonical overlay `Timeline` (video + animation + optional audio + caption)."""
    from clipwright.schema.timeline import Clip, Timeline, Track

    eff_mg = copy.deepcopy(
        mg_def or make_valid_mg_v1(duration_sec=duration_sec, width=width, height=height)
    )
    mg_html = _render_mg_html_best_effort(eff_mg, width=width, height=height, fps=fps)

    tracks: list[Track] = []
    idx = 0
    if video_path:
        v_str = str(video_path)
        tracks.append(
            Track(
                id="t_video",
                name="主视频轨",
                kind="video",
                index=idx,
                clips=[
                    Clip(
                        id="clip_video_0",
                        kind="video",
                        asset_id=v_str,
                        track_id="t_video",
                        start_sec=0.0,
                        duration_sec=duration_sec,
                        metadata={"local_path": v_str},
                    )
                ],
            )
        )
        idx += 1

    tracks.append(
        Track(
            id="t_anim_main",
            name="主动画轨",
            kind="animation",
            index=idx,
            clips=[
                Clip(
                    id="clip_anim_0",
                    kind="animation",
                    asset_id="",
                    track_id="t_anim_main",
                    start_sec=0.0,
                    duration_sec=duration_sec,
                    text=caption_text,
                    metadata={
                        "renderer": "mg_hyperframes",
                        "mg_def": eff_mg,
                        "mg_html": mg_html,
                        "mg_params": {},
                        "anim_type": eff_mg.get("animation_id", "sample_v1"),
                        "layer": "main_anim",
                    },
                )
            ],
        )
    )
    idx += 1

    if audio_path:
        a_str = str(audio_path)
        tracks.append(
            Track(
                id="t_audio",
                name="配音轨",
                kind="audio",
                index=idx,
                clips=[
                    Clip(
                        id="clip_audio_0",
                        kind="audio",
                        asset_id=a_str,
                        track_id="t_audio",
                        start_sec=0.0,
                        duration_sec=duration_sec,
                        metadata={"local_path": a_str, "narration": True},
                    )
                ],
            )
        )
        idx += 1

    if caption_text:
        tracks.append(
            Track(
                id="t_caption",
                name="字幕轨",
                kind="caption",
                index=idx,
                clips=[
                    Clip(
                        id="clip_caption_0",
                        kind="caption",
                        asset_id="",
                        track_id="t_caption",
                        start_sec=0.0,
                        duration_sec=duration_sec,
                        text=caption_text,
                        metadata={"category": "caption", "position": "bottom"},
                    )
                ],
            )
        )

    return Timeline(
        id="tl_sample_overlay",
        width=width,
        height=height,
        fps=fps,
        duration_sec=duration_sec,
        tracks=tracks,
    )


def make_pure_animation_timeline(
    *,
    audio_path: str | Path = "",
    width: int = 640,
    height: int = 360,
    fps: float = 25.0,
    duration_sec: float = 3.0,
    bg_color: str = "#0f172a",
    caption_text: str = "纯动画全片模式",
) -> Any:
    """Build a standalone `full_animation` `Timeline` with zero `video` tracks."""
    from clipwright.schema.timeline import Clip, Timeline, Track

    bg_mg = {
        "animation_id": "pure_bg_layer",
        "width": width,
        "height": height,
        "duration_sec": duration_sec,
        "elements": [
            {
                "type": "bg",
                "background": bg_color,
                "x": 0,
                "y": 0,
                "width": width,
                "height": height,
                "keyframes": [
                    {"time": 0.0, "opacity": 1.0},
                    {"time": duration_sec, "opacity": 1.0},
                ],
            }
        ],
    }
    main_mg = make_valid_mg_v1(
        animation_id="pure_main_layer",
        duration_sec=duration_sec,
        width=width,
        height=height,
        content=caption_text,
    )
    accent_mg = {
        "animation_id": "pure_accent_layer",
        "width": width,
        "height": height,
        "duration_sec": duration_sec,
        "elements": [
            {
                "type": "shape",
                "shape": "rect",
                "x": int(width * 0.1),
                "y": int(height * 0.15),
                "width": int(width * 0.25),
                "height": 8,
                "background": "#38bdf8",
                "keyframes": [
                    {"time": 0.0, "opacity": 0.0, "scale_x": 0.2},
                    {"time": round(duration_sec * 0.25, 3), "opacity": 1.0, "scale_x": 1.0},
                    {"time": duration_sec, "opacity": 1.0, "scale_x": 1.0},
                ],
            }
        ],
    }
    caption_mg = {
        "animation_id": "pure_caption_layer",
        "width": width,
        "height": height,
        "duration_sec": duration_sec,
        "style": {"background": "transparent", "font_family": "sans-serif"},
        "elements": [
            {
                "type": "text",
                "content": caption_text,
                "x": "center",
                "y": "bottom",
                "font_size": 24,
                "font_color": "#f8fafc",
                "text_align": "center",
                "keyframes": [
                    {"time": 0.0, "opacity": 1.0},
                    {"time": duration_sec, "opacity": 1.0},
                ],
            }
        ],
    }

    tracks: list[Track] = []
    for idx, (layer_name, mg_def) in enumerate(
        (("bg_anim", bg_mg), ("main_anim", main_mg), ("accent_anim", accent_mg))
    ):
        tracks.append(
            Track(
                id=f"t_{layer_name}",
                name=layer_name,
                kind="animation",
                index=idx,
                metadata={"layer": layer_name},
                clips=[
                    Clip(
                        id=f"clip_{layer_name}_0",
                        kind="animation",
                        asset_id="",
                        track_id=f"t_{layer_name}",
                        start_sec=0.0,
                        duration_sec=duration_sec,
                        text=caption_text if layer_name == "main_anim" else "",
                        metadata={
                            "renderer": "mg_hyperframes",
                            "mg_def": mg_def,
                            "mg_html": _render_mg_html_best_effort(
                                mg_def, width=width, height=height, fps=fps
                            ),
                            "mg_params": {},
                            "anim_type": mg_def["animation_id"],
                            "layer": layer_name,
                        },
                    )
                ],
            )
        )

    next_idx = len(tracks)
    if audio_path:
        a_str = str(audio_path)
        tracks.append(
            Track(
                id="t_audio",
                name="配音轨",
                kind="audio",
                index=next_idx,
                clips=[
                    Clip(
                        id="clip_audio_0",
                        kind="audio",
                        asset_id=a_str,
                        track_id="t_audio",
                        start_sec=0.0,
                        duration_sec=duration_sec,
                        metadata={"local_path": a_str, "narration": True},
                    )
                ],
            )
        )
        next_idx += 1

    if caption_text:
        tracks.append(
            Track(
                id="t_caption",
                name="字幕轨",
                kind="caption",
                index=next_idx,
                clips=[
                    Clip(
                        id="clip_caption_0",
                        kind="caption",
                        asset_id="",
                        track_id="t_caption",
                        start_sec=0.0,
                        duration_sec=duration_sec,
                        text=caption_text,
                        metadata={
                            "category": "caption",
                            "position": "bottom",
                            # Fixture contract: pure-animation timeline carries a valid MGDef
                            # on every clip so T3_19 can validate all tracks uniformly.
                            "mg_def": caption_mg,
                        },
                    )
                ],
            )
        )

    return Timeline(
        id="tl_pure_animation",
        width=width,
        height=height,
        fps=fps,
        duration_sec=duration_sec,
        tracks=tracks,
        metadata={
            "mode": "full_animation",
            "style_bible": {
                "palette": {
                    "background": bg_color,
                    "primary": "#f8fafc",
                    "accent": "#38bdf8",
                },
                "typography": {"font_family": "sans-serif"},
                "motion_tone": "crisp_editorial",
            },
        },
    )


def make_talking_head_timeline(
    *,
    video_path: str | Path,
    audio_path: str | Path = "",
    width: int = 640,
    height: int = 360,
    fps: float = 25.0,
    duration_sec: float = 3.0,
    framing_keyframes: list[dict[str, Any]] | None = None,
    mg_def: dict[str, Any] | None = None,
    caption_text: str = "口播构图伴随演示",
) -> Any:
    """Build a talking-head `Timeline` with `framing_keyframes` and side-panel MG overlay."""
    from clipwright.schema.timeline import Clip, Timeline, Track

    v_str = str(video_path)
    eff_framing = copy.deepcopy(
        framing_keyframes
        if framing_keyframes is not None
        else [
            {
                "time_sec": 0.0,
                "scale": 1.0,
                "translate_x": 0.0,
                "translate_y": 0.0,
                "border_radius": 0,
                "easing": "ease-out",
            },
            {
                "time_sec": round(min(0.6, duration_sec * 0.4), 3),
                "scale": 0.72,
                "translate_x": -0.22,
                "translate_y": 0.0,
                "border_radius": 24,
                "easing": "ease-out",
            },
            {
                "time_sec": duration_sec,
                "scale": 0.72,
                "translate_x": -0.22,
                "translate_y": 0.0,
                "border_radius": 24,
                "easing": "ease-out",
            },
        ]
    )
    eff_mg = copy.deepcopy(
        mg_def
        or {
            "animation_id": "talking_head_sidebar",
            "width": width,
            "height": height,
            "duration_sec": duration_sec,
            "elements": [
                {
                    "type": "shape",
                    "shape": "rect",
                    "x": int(width * 0.56),
                    "y": int(height * 0.14),
                    "width": int(width * 0.38),
                    "height": int(height * 0.56),
                    "background": "rgba(15, 23, 42, 0.88)",
                    "border_radius": 14,
                    "keyframes": [
                        {"time": 0.0, "opacity": 0.0, "translate_x": 36},
                        {"time": 0.6, "opacity": 1.0, "translate_x": 0},
                        {"time": duration_sec, "opacity": 1.0, "translate_x": 0},
                    ],
                },
                {
                    "type": "text",
                    "content": "核心要点",
                    "x": int(width * 0.60),
                    "y": int(height * 0.24),
                    "font_size": 36,
                    "font_color": "#f8fafc",
                    "keyframes": [
                        {"time": 0.0, "opacity": 0.0},
                        {"time": 0.6, "opacity": 1.0},
                        {"time": duration_sec, "opacity": 1.0},
                    ],
                },
            ],
        }
    )

    tracks: list[Track] = [
        Track(
            id="t_video",
            name="口播主视频轨",
            kind="video",
            index=0,
            clips=[
                Clip(
                    id="clip_talking_head_0",
                    kind="video",
                    asset_id=v_str,
                    track_id="t_video",
                    start_sec=0.0,
                    duration_sec=duration_sec,
                    framing_keyframes=eff_framing,
                    metadata={"local_path": v_str, "framing_keyframes": eff_framing},
                )
            ],
        ),
        Track(
            id="t_anim_main",
            name="伴随演示动画轨",
            kind="animation",
            index=1,
            clips=[
                Clip(
                    id="clip_anim_sidebar_0",
                    kind="animation",
                    asset_id="",
                    track_id="t_anim_main",
                    start_sec=0.0,
                    duration_sec=duration_sec,
                    text=caption_text,
                    metadata={
                        "renderer": "mg_hyperframes",
                        "mg_def": eff_mg,
                        "mg_html": _render_mg_html_best_effort(
                            eff_mg, width=width, height=height, fps=fps
                        ),
                        "mg_params": {},
                        "anim_type": eff_mg.get("animation_id", "talking_head_sidebar"),
                        "layer": "main_anim",
                    },
                )
            ],
        ),
    ]

    next_idx = 2
    if audio_path:
        a_str = str(audio_path)
        tracks.append(
            Track(
                id="t_audio",
                name="口播音频轨",
                kind="audio",
                index=next_idx,
                clips=[
                    Clip(
                        id="clip_audio_0",
                        kind="audio",
                        asset_id=a_str,
                        track_id="t_audio",
                        start_sec=0.0,
                        duration_sec=duration_sec,
                        metadata={"local_path": a_str, "narration": True},
                    )
                ],
            )
        )
        next_idx += 1

    if caption_text:
        tracks.append(
            Track(
                id="t_caption",
                name="字幕轨",
                kind="caption",
                index=next_idx,
                clips=[
                    Clip(
                        id="clip_caption_0",
                        kind="caption",
                        asset_id="",
                        track_id="t_caption",
                        start_sec=0.0,
                        duration_sec=duration_sec,
                        text=caption_text,
                        metadata={"category": "caption", "position": "bottom"},
                    )
                ],
            )
        )

    return Timeline(
        id="tl_talking_head",
        width=width,
        height=height,
        fps=fps,
        duration_sec=duration_sec,
        tracks=tracks,
        metadata={"mode": "talking_head"},
    )


__all__ = [
    "BASELINE_GENERATIONS_COUNT",
    "GENERATIONS_DIR",
    "PLUGINS_ROOT",
    "REPO_ROOT",
    "REQUIRE_ALL_MILESTONES_ENV",
    "StubLLMRouter",
    "SyntheticMediaFactory",
    "_cv2_available",
    "_ffmpeg_available",
    "_mediapipe_available",
    "_playwright_available",
    "_require_attr",
    "_require_condition",
    "_require_dict_key",
    "_require_ffmpeg",
    "_require_module",
    "_require_playwright",
    "apply_e2e_isolation",
    "assert_av_sync",
    "boxes_intersection_area",
    "build_sample_mg_v1",
    "build_sample_mg_v2",
    "count_generation_files",
    "count_lossy_reencodes",
    "e2e_isolation",
    "e2e_isolation_guard",
    "face_caption_overlap_ratio",
    "make_fastpath_benchmark_suite",
    "make_pure_animation_timeline",
    "make_sample_timeline",
    "make_talking_head_timeline",
    "make_valid_mg_v1",
    "make_valid_mg_v2",
    "probe_mp4",
    "registry_snapshot",
    "registry_snapshot_guard",
    "require_all_milestones",
    "stub_llm",
    "synthetic_media",
    "verify_generations_baseline",
    "wcag_contrast_ratio",
]

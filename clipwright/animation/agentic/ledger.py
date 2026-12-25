"""Replay-based failure ledger with repeat detection and evidence_sha resolution."""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from .contracts import Failure, Observation

_MG_PRODUCERS = ("generate_mg", "revise_mg", "repair_mg")
_SHA_SCOPED_TOOLS = (
    "generate_mg",
    "revise_mg",
    "repair_mg",
    "inspect_frames",
    "validate_layout",
    "qa_mg",
    "preview_html",
    "capture_preview_frames",
)


def _obs_fields(obs: Any) -> tuple[str, dict[str, Any], tuple[Failure, ...], bool]:
    if isinstance(obs, dict):
        tool = str(obs.get("tool") or "")
        data = obs.get("data") if isinstance(obs.get("data"), dict) else obs
        raw_failures = obs.get("failures") or ()
        failures = tuple(
            f if isinstance(f, Failure) else Failure(**f)
            for f in raw_failures
            if isinstance(f, (Failure, dict))
        )
        ok_flag = bool(obs.get("status") == "ok" or data.get("success"))
    else:
        tool = str(getattr(obs, "tool", "") or "")
        raw_data = getattr(obs, "data", None)
        data = raw_data if isinstance(raw_data, dict) else {}
        failures = tuple(getattr(obs, "failures", ()) or ())
        ok_flag = bool(getattr(obs, "ok", False))

    findings = data.get("findings") or []
    has_blocking_findings = any(
        isinstance(f, dict) and str(f.get("severity") or "") == "blocking"
        for f in findings
    )
    has_blocking_failures = any(f.severity == "blocking" for f in failures)
    is_ok = ok_flag and not has_blocking_findings and not has_blocking_failures
    return tool, data, failures, is_ok


@dataclass
class FailureLedger:
    observations: list[Any] = field(default_factory=list)
    _seen: dict[str, str] = field(default_factory=dict)

    def add(self, obs: Any) -> None:
        self.observations.append(obs)

    def resolve_sha(self, sha: str) -> None:
        """显式标记某个 evidence_sha 对应的历史失败已解决。"""
        if sha:
            self.observations.append(
                Observation(tool="_resolve", status="ok", data={"resolved_sha": str(sha)})
            )

    def clear_resolved(self) -> int:
        """剪除已被后续证据消解的历史失败记录，保留仍未解决的记录。"""
        active_keys = set()
        for f in self.unresolved():
            active_keys.add(f.fingerprint())
        if not active_keys:
            removed = len(self.observations)
            self.observations.clear()
            return removed
        kept: list[Any] = []
        removed = 0
        for obs in self.observations:
            tool, _data, failures, _is_ok = _obs_fields(obs)
            if tool == "_resolve":
                removed += 1
                continue
            if any(f.severity == "blocking" and f.fingerprint() in active_keys for f in failures):
                kept.append(obs)
            else:
                removed += 1
        self.observations = kept
        return removed

    def unresolved(self) -> list[Failure]:
        # Active entries: list of (entry_sha, entry_tool, Failure)
        active: list[tuple[str, str, Failure]] = []

        for obs in self.observations:
            tool, data, failures, is_ok = _obs_fields(obs)
            sha = str(data.get("evidence_sha") or "")

            # 1. Explicit resolution metadata
            resolved_sha = str(data.get("resolved_sha") or "")
            if resolved_sha:
                active = [e for e in active if e[0] != resolved_sha]
            resolved_fps = data.get("resolved_fingerprints")
            if isinstance(resolved_fps, (list, tuple, set)):
                fp_set = {str(x) for x in resolved_fps}
                active = [e for e in active if e[2].fingerprint() not in fp_set]

            # 2. New mg_def / evidence_sha resolution
            if tool in _MG_PRODUCERS and is_ok and (data.get("mg_def") or sha):
                if sha:
                    # Only clear entries from OLD shas; keep same-sha inspect_frames failures!
                    active = [e for e in active if e[0] == sha]
                else:
                    active = [
                        e for e in active
                        if not (e[0] == "" and e[1] in _SHA_SCOPED_TOOLS)
                    ]

            # 3. Passing inspect_frames resolves prior inspect_frames failures for same/unpinned sha
            if tool == "inspect_frames" and is_ok:
                active = [
                    e for e in active
                    if not (
                        e[1] == "inspect_frames"
                        and (not sha or not e[0] or e[0] == sha)
                    )
                ]

            # 4. Same-tool recovery
            if tool in _SHA_SCOPED_TOOLS and is_ok:
                active = [
                    e for e in active
                    if not (
                        e[1] == tool
                        and (not sha or not e[0] or e[0] == sha)
                    )
                ]

            # Append new blocking failures from this observation
            blocking_list = [f for f in failures if f.severity == "blocking"]
            findings = data.get("findings") or []
            if not blocking_list and tool == "inspect_frames":
                for f in findings:
                    if isinstance(f, dict) and str(f.get("severity") or "") == "blocking":
                        blocking_list.append(
                            Failure(
                                code="MG_VISUAL_BLOCKING",
                                category=str(f.get("category") or "visual"),
                                severity="blocking",
                                scope="artifact",
                                observed=str(f.get("observation") or "visual blocking finding"),
                                fix_hint=str(f.get("observation") or ""),
                                evidence_ref=sha,
                            )
                        )

            existing_keys = {(e[0], e[2].fingerprint()) for e in active}
            for f in blocking_list:
                f_sha = sha or str(getattr(f, "evidence_ref", "") or "")
                key = (f_sha, f.fingerprint())
                if key not in existing_keys:
                    existing_keys.add(key)
                    active.append((f_sha, tool, f))

        return [e[2] for e in active]

    def repeated(self, failure: Failure) -> bool:
        fp = failure.fingerprint()
        if fp in self._seen:
            return True
        self._seen[fp] = failure.code
        return False

    def can_final(self) -> bool:
        return not self.unresolved()

    def to_dict(self) -> dict[str, Any]:
        return {
            "observations": [
                obs.to_dict() if hasattr(obs, "to_dict") else dict(obs)
                for obs in self.observations
            ],
            "seen": dict(self._seen),
        }

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> "FailureLedger":
        obs_list: list[Any] = []
        for raw in (payload or {}).get("observations") or []:
            if not isinstance(raw, dict):
                continue
            if "tool" in raw and "status" in raw:
                raw_fs = raw.get("failures") or []
                fs = tuple(
                    f if isinstance(f, Failure) else Failure(**f)
                    for f in raw_fs
                    if isinstance(f, (Failure, dict))
                )
                obs_list.append(
                    Observation(
                        tool=str(raw.get("tool") or ""),
                        status=str(raw.get("status") or "ok"),
                        summary=str(raw.get("summary") or ""),
                        artifact_ref=str(raw.get("artifact_ref") or ""),
                        failures=fs,
                        next_actions=tuple(raw.get("next_actions") or ()),
                        raw_ref=str(raw.get("raw_ref") or ""),
                        data=dict(raw.get("data") or {}) if isinstance(raw.get("data"), dict) else {},
                    )
                )
            else:
                obs_list.append(dict(raw))
        seen = dict((payload or {}).get("seen") or {})
        return cls(observations=obs_list, _seen=seen)

"""Typed TaskEnvelope contract shared across Supervisor, packs, verifier, and legacy tools."""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from typing import Any, Literal

EnvelopeStatus = Literal[
    "success",
    "partial",
    "awaiting_user",
    "awaiting_approval",
    "blocked",
    "not_found",
    "not_implemented",
    "failed",
    "cancelled",
]

_VALID_STATUSES: frozenset[str] = frozenset(
    {
        "success",
        "partial",
        "awaiting_user",
        "awaiting_approval",
        "blocked",
        "not_found",
        "not_implemented",
        "failed",
        "cancelled",
    }
)


def _normalize_status(raw: str | None, *, ok: bool | None = None) -> EnvelopeStatus:
    val = str(raw or "").strip().lower()
    if val in _VALID_STATUSES:
        return val  # type: ignore[return-value]
    if val in {"awaiting_confirmation", "pending_approval"}:
        return "awaiting_approval"
    if val in {"unverified"}:
        return "partial"
    if val in {"aborted"}:
        return "cancelled"
    if ok is False:
        return "failed"
    return "success"


@dataclass(slots=True)
class TaskEnvelope:
    """Canonical result envelope returned by every Supervisor capability dispatch."""

    job_id: str
    capability: str
    status: EnvelopeStatus
    verified: bool
    evidence: dict[str, Any] = field(default_factory=dict)
    artifacts: list[dict[str, Any]] = field(default_factory=list)
    error: str | None = None
    summary: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "job_id": self.job_id,
            "capability": self.capability,
            "status": self.status,
            "verified": bool(self.verified),
            "evidence": dict(self.evidence),
            "artifacts": [dict(a) for a in self.artifacts],
            "error": self.error,
            "summary": self.summary,
        }

    @classmethod
    def from_legacy_result(
        cls,
        capability: str,
        raw: dict[str, Any] | None,
        *,
        job_id: str | None = None,
    ) -> "TaskEnvelope":
        """Convert legacy executor/dispatcher dict payloads into a typed TaskEnvelope."""
        d = dict(raw or {})
        ok_flag = d.get("ok")
        status = _normalize_status(d.get("status"), ok=ok_flag if isinstance(ok_flag, bool) else None)
        if "verified" in d and isinstance(d["verified"], bool):
            verified = d["verified"]
        else:
            verified = status == "success" and ok_flag is not False

        evidence: dict[str, Any] = {}
        for key in (
            "verified_url",
            "verified_title",
            "verified_state",
            "hwnd",
            "output_path",
            "path",
            "browser_name",
            "browser_or_app",
            "tab_decision",
            "url",
            "tab_title",
            "method",
            "digest",
            "chars",
        ):
            val = d.get(key)
            if val is not None and val != "":
                evidence[key] = val

        # Canonicalize path -> output_path if absent
        if "output_path" not in evidence and "path" in evidence:
            evidence["output_path"] = evidence["path"]

        artifacts: list[dict[str, Any]] = []
        raw_arts = d.get("artifacts")
        if isinstance(raw_arts, list):
            for item in raw_arts:
                if isinstance(item, dict) and {"id", "kind", "label", "ref"} <= set(item.keys()):
                    artifacts.append(
                        {
                            "id": str(item["id"]),
                            "kind": str(item["kind"]),
                            "label": str(item["label"]),
                            "ref": str(item["ref"]),
                        }
                    )

        summary = str(d.get("detail") or d.get("summary") or d.get("tab_action") or "").strip()
        err = d.get("error")
        if err is None and status in {"failed", "blocked", "not_found", "not_implemented"}:
            err = summary or status

        return cls(
            job_id=job_id or str(d.get("job_id") or f"job-{uuid.uuid4().hex[:10]}"),
            capability=capability,
            status=status,
            verified=verified,
            evidence=evidence,
            artifacts=artifacts,
            error=str(err) if err else None,
            summary=summary,
        )

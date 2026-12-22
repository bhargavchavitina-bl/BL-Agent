"""Per-session isolated ArtifactBus refusing raw secrets in metadata."""

from __future__ import annotations

import time
import uuid
from dataclasses import dataclass, field
from typing import Any

from orchestrator.core.user_profile import (
    SensitiveFieldError,
    _is_blocked_key,
    _is_secret_value,
)


def _validate_metadata(metadata: dict[str, Any] | None) -> dict[str, Any]:
    """Reject sensitive keys/values in artifact metadata (reuses UserProfileVault blocklist)."""
    clean: dict[str, Any] = {}
    for k, v in (metadata or {}).items():
        key_str = str(k)
        blocked = _is_blocked_key(key_str)
        if blocked is not None:
            raise SensitiveFieldError(
                f"Refused to store sensitive metadata key '{key_str}' in ArtifactBus (matched '{blocked}')."
            )
        if isinstance(v, dict):
            clean[key_str] = _validate_metadata(v)
        else:
            secret_hit = _is_secret_value(key_str, v)
            if secret_hit is not None:
                raise SensitiveFieldError(
                    f"Refused to store secret-shaped value in artifact metadata '{key_str}' ({secret_hit})."
                )
            clean[key_str] = v
    return clean


@dataclass(slots=True)
class ArtifactRecord:
    id: str
    session_id: str
    kind: str
    label: str
    ref: str
    metadata: dict[str, Any] = field(default_factory=dict)
    created_at: float = field(default_factory=time.time)

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "session_id": self.session_id,
            "kind": self.kind,
            "label": self.label,
            "ref": self.ref,
            "metadata": dict(self.metadata),
            "created_at": self.created_at,
        }


class ArtifactBus:
    """In-memory session-isolated artifact registry for cross-step handoffs."""

    def __init__(self) -> None:
        self._store: dict[str, dict[str, ArtifactRecord]] = {}

    def register(
        self,
        session_id: str,
        kind: str,
        label: str,
        ref: str,
        *,
        artifact_id: str | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        sid = str(session_id or "").strip()
        if not sid:
            raise ValueError("session_id is required for ArtifactBus.register")
        safe_meta = _validate_metadata(metadata)
        aid = str(artifact_id or f"art_{uuid.uuid4().hex[:8]}").strip()
        record = ArtifactRecord(
            id=aid,
            session_id=sid,
            kind=str(kind or "generic").strip(),
            label=str(label or aid).strip(),
            ref=str(ref or "").strip(),
            metadata=safe_meta,
        )
        self._store.setdefault(sid, {})[aid] = record
        return record.to_dict()

    def get(self, session_id: str, artifact_id: str) -> dict[str, Any] | None:
        """Return artifact dict ONLY if it belongs to session_id (strict isolation)."""
        bucket = self._store.get(str(session_id or "").strip())
        if not bucket:
            return None
        rec = bucket.get(str(artifact_id or "").strip())
        return rec.to_dict() if rec is not None else None

    def list_by_kind(self, session_id: str, kind: str) -> list[dict[str, Any]]:
        bucket = self._store.get(str(session_id or "").strip())
        if not bucket:
            return []
        target_kind = str(kind or "").strip().lower()
        return [
            rec.to_dict()
            for rec in bucket.values()
            if rec.kind.lower() == target_kind
        ]

    def resolve_ref(self, session_id: str, artifact_id: str) -> str | None:
        art = self.get(session_id, artifact_id)
        return str(art["ref"]) if art is not None else None

    def clear_session(self, session_id: str) -> int:
        bucket = self._store.pop(str(session_id or "").strip(), None)
        return len(bucket) if bucket else 0

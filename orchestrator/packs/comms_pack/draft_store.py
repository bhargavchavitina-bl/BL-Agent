"""Shared per-session pending draft store across email and all 4 messaging platforms."""

from __future__ import annotations

import time
import uuid
from dataclasses import dataclass, field
from typing import Any

DEFAULT_DRAFT_TTL_S = 600.0


@dataclass(slots=True)
class PendingDraft:
    draft_id: str
    session_id: str
    channel: str  # email | whatsapp | instagram | facebook | x
    recipient: str
    recipient_verified: str = ""
    subject: str = ""
    body: str = ""
    attachments: list[dict[str, Any]] = field(default_factory=list)
    engine: str = ""
    thread_id: str = ""
    created_at: float = field(default_factory=time.time)
    expires_at: float = field(default_factory=lambda: time.time() + DEFAULT_DRAFT_TTL_S)

    def is_expired(self) -> bool:
        return time.time() >= self.expires_at

    def to_dict(self) -> dict[str, Any]:
        return {
            "draft_id": self.draft_id,
            "session_id": self.session_id,
            "channel": self.channel,
            "recipient": self.recipient,
            "recipient_verified": self.recipient_verified or self.recipient,
            "subject": self.subject,
            "body": self.body,
            "attachments": [dict(a) for a in self.attachments],
            "engine": self.engine,
            "thread_id": self.thread_id,
            "created_at": self.created_at,
            "expires_at": self.expires_at,
        }


class PendingDraftStore:
    """In-memory per-session draft registry supporting confirm/cancel without re-searching."""

    def __init__(self, ttl_s: float = DEFAULT_DRAFT_TTL_S) -> None:
        self.ttl_s = ttl_s
        self._by_session: dict[str, dict[str, PendingDraft]] = {}

    def _prune(self, session_id: str) -> None:
        bucket = self._by_session.get(session_id)
        if not bucket:
            return
        expired = [did for did, d in bucket.items() if d.is_expired()]
        for did in expired:
            bucket.pop(did, None)

    def save(
        self,
        *,
        session_id: str,
        channel: str,
        recipient: str,
        recipient_verified: str = "",
        subject: str = "",
        body: str = "",
        attachments: list[dict[str, Any]] | None = None,
        engine: str = "",
        thread_id: str = "",
        draft_id: str | None = None,
    ) -> PendingDraft:
        sid = str(session_id or "default").strip() or "default"
        self._prune(sid)
        did = str(draft_id or f"draft_{uuid.uuid4().hex[:8]}")
        now = time.time()
        draft = PendingDraft(
            draft_id=did,
            session_id=sid,
            channel=str(channel or "").strip().lower(),
            recipient=str(recipient or "").strip(),
            recipient_verified=str(recipient_verified or recipient or "").strip(),
            subject=str(subject or ""),
            body=str(body or ""),
            attachments=[dict(a) for a in (attachments or [])],
            engine=str(engine or ""),
            thread_id=str(thread_id or ""),
            created_at=now,
            expires_at=now + self.ttl_s,
        )
        self._by_session.setdefault(sid, {})[did] = draft
        return draft

    def get(self, session_id: str = "default", draft_id: str | None = None) -> PendingDraft | None:
        sid = str(session_id or "default").strip() or "default"
        self._prune(sid)
        bucket = self._by_session.get(sid)
        if not bucket:
            return None
        if draft_id:
            return bucket.get(draft_id)
        # Return most recently created pending draft for this session
        return max(bucket.values(), key=lambda d: d.created_at)

    def pop(self, session_id: str = "default", draft_id: str | None = None) -> PendingDraft | None:
        sid = str(session_id or "default").strip() or "default"
        self._prune(sid)
        bucket = self._by_session.get(sid)
        if not bucket:
            return None
        if draft_id:
            return bucket.pop(draft_id, None)
        latest = max(bucket.values(), key=lambda d: d.created_at)
        return bucket.pop(latest.draft_id, None)

    def clear_session(self, session_id: str = "default") -> int:
        bucket = self._by_session.pop(str(session_id or "default").strip() or "default", None)
        return len(bucket) if bucket else 0

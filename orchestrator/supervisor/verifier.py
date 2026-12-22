"""Central Verifier enforcing honest step statuses, strict workflow rollup, and error sanitization."""

from __future__ import annotations

import re
from typing import Any, Literal

from orchestrator.supervisor.envelope import TaskEnvelope

RollupStatus = Literal[
    "success",
    "partial",
    "blocked",
    "awaiting_user",
    "awaiting_approval",
    "failed",
    "cancelled",
]

_SECRET_SUBS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"AIza[0-9A-Za-z_-]{16,}"), "[REDACTED]"),
    (re.compile(r"AQ\.[0-9A-Za-z._-]{16,}"), "[REDACTED]"),
    (re.compile(r"sk-[0-9A-Za-z_-]{16,}"), "[REDACTED]"),
    (re.compile(r"([?&](?:key|api_key|token)=)([^&\s]+)", re.IGNORECASE), r"\1[REDACTED]"),
    (re.compile(r"(Bearer\s+)([A-Za-z0-9._-]+)", re.IGNORECASE), r"\1[REDACTED]"),
)
_RAW_ERROR_DICT_RE = re.compile(r"\{['\"]error['\"]:\s*\{.*\}\s*\}", re.DOTALL)
_TRACEBACK_RE = re.compile(r"Traceback \(most recent call last\):.*", re.DOTALL)


class Verifier:
    """Gatekeeper refusing fake SUCCESS statuses and leaking raw API keys / tracebacks."""

    @staticmethod
    def verify_step(envelope: TaskEnvelope) -> TaskEnvelope:
        """Downgrade claimed status='success' when verified=False or required capability evidence is missing."""
        if envelope.status != "success":
            if envelope.error:
                envelope.error = Verifier.sanitize_error(envelope.error)
            return envelope

        # Rule 1: Unverified step can NEVER remain status="success"
        if not envelope.verified:
            envelope.status = "partial"
            envelope.error = envelope.error or "Claimed success without post-condition verification."
            return envelope

        ev = envelope.evidence or {}
        cap = envelope.capability.lower()
        state = str(ev.get("verified_state") or "").lower()
        v_url = str(ev.get("verified_url") or ev.get("url") or "").lower()
        summary_low = (envelope.summary or "").lower()

        # Rule 2: YouTube / video playback claim requires /watch?v= evidence
        if ("playing" in state or cap.endswith(".play_video")) and "/watch?v=" not in v_url:
            envelope.status = "partial"
            envelope.verified = False
            envelope.error = envelope.error or "Missing /watch?v= evidence for playback."
            return envelope

        # Rule 3: Add-to-cart claim requires cart / Go to cart evidence
        if ("added_to_cart" in state or "added_to_cart" in cap or "add_to_cart" in cap):
            has_cart_evidence = (
                "/viewcart" in v_url
                or "go to cart" in summary_low
                or bool(ev.get("cart_verified"))
                or bool(ev.get("cart_badge_count"))
            )
            if not has_cart_evidence:
                envelope.status = "partial"
                envelope.verified = False
                envelope.error = envelope.error or "Missing Go to cart / /viewcart verification evidence."
                return envelope

        # Rule 4: External send claim requires explicit post-send or approval evidence
        if cap in {"comms.send_message", "social_message"} and "sent" in summary_low:
            if not (ev.get("sent_verified") or ev.get("approved") or state == "sent"):
                envelope.status = "awaiting_approval"
                envelope.verified = False
                envelope.error = envelope.error or "External send requires post-send or explicit approval evidence."
                return envelope

        # Rule 5: Document write read-back truncation / mismatch check
        if cap in {"docs.write", "write_document_text"}:
            if "truncated" in state or "mismatch" in state or "truncated" in summary_low:
                envelope.status = "partial"
                envelope.verified = False
                envelope.error = envelope.error or "Document write read-back showed truncation/mismatch."
                return envelope

        return envelope

    @staticmethod
    def rollup_workflow(steps: list[TaskEnvelope]) -> RollupStatus:
        """Roll up child step envelopes honestly — never returns 'success' unless ALL steps succeeded & verified."""
        if not steps:
            return "failed"
        statuses = {s.status for s in steps}
        if "awaiting_approval" in statuses:
            return "awaiting_approval"
        if "awaiting_user" in statuses:
            return "awaiting_user"
        if "cancelled" in statuses:
            return "cancelled"
        if "blocked" in statuses:
            return "blocked"
        if "failed" in statuses or "not_found" in statuses or "not_implemented" in statuses:
            return "partial" if "success" in statuses else "failed"
        if "partial" in statuses:
            return "partial"
        if all(s.status == "success" and s.verified for s in steps):
            return "success"
        return "partial"

    @staticmethod
    def sanitize_error(raw: Any) -> str:
        """Redact API keys, tokens, Bearer headers, raw 400 error dicts, and Python tracebacks."""
        text = str(raw or "").strip()
        if not text:
            return "An error occurred."
        for pat, repl in _SECRET_SUBS:
            text = pat.sub(repl, text)
        if _TRACEBACK_RE.search(text):
            lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
            text = lines[-1] if lines else "Unexpected internal error."
        if _RAW_ERROR_DICT_RE.search(text) or ("400 INVALID_ARGUMENT" in text and "{" in text):
            text = "Request rejected by the model API. Please check your configuration and try again."
        if len(text) > 220:
            text = text[:217] + "..."
        return text

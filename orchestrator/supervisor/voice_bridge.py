"""Truthful, concise, secret-redacted voice-reply formatter ready for Gemini Live / TTS."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from orchestrator.supervisor.envelope import TaskEnvelope
from orchestrator.supervisor.verifier import Verifier

_COMPOUND_CUE_RE = re.compile(
    r"\b(?:and\s+then|then\s+|after\s+that|also\s+|,\s*(?:and\s+)?(?:draft|send|reframe|trim|cut|attach|email|message))\b",
    re.IGNORECASE,
)


def should_use_dag_planner(utterance: str) -> bool:
    """Fast bypass so simple single-step commands skip planner latency."""
    text = str(utterance or "").strip()
    if not text:
        return False
    return bool(_COMPOUND_CUE_RE.search(text))


def _trim_sentences(text: str, max_len: int = 220) -> str:
    clean = re.sub(r"\s+", " ", str(text or "").strip())
    if len(clean) <= max_len:
        return clean
    return clean[: max_len - 3].rstrip() + "..."


def format_spoken_reply(env: TaskEnvelope) -> str:
    """Convert any TaskEnvelope into a concise, truthful, secret-safe spoken reply."""
    ev = env.evidence or {}
    st = env.status

    if st == "success" and env.verified:
        title = str(ev.get("verified_title") or ev.get("recipient_verified") or "").strip()
        out_p = str(ev.get("output_path") or "").strip()
        base_name = Path(out_p).name if out_p else ""
        if env.summary:
            return _trim_sentences(Verifier.sanitize_error(env.summary))
        if title:
            return _trim_sentences(f"Done — verified {title}.")
        if base_name:
            return _trim_sentences(f"Done — saved {base_name}.")
        return "Done and verified."

    if st == "awaiting_approval":
        rec = str(ev.get("recipient_verified") or ev.get("to") or "").strip()
        preview = str(ev.get("message_preview") or ev.get("body_preview") or "").strip()
        if rec and preview:
            return _trim_sentences(f"Ready for {rec}: '{preview[:80]}'. Say yes to proceed or cancel.")
        if rec:
            return _trim_sentences(f"Ready to proceed with {rec}. Say yes to proceed or cancel.")
        return "Ready — say yes to proceed or cancel."

    if st == "awaiting_user":
        if env.summary:
            return _trim_sentences(Verifier.sanitize_error(env.summary))
        return "I need your input to continue."

    # partial | blocked | not_found | not_implemented | failed | cancelled
    # Never claim completion ("sent", "playing", "added to cart", "closed")!
    raw_reason = env.summary or env.error or f"Action {st.replace('_', ' ')}."
    safe = Verifier.sanitize_error(raw_reason)
    # Strip any accidental fake-completion words from error summaries
    if st != "success":
        low = safe.lower()
        if any(bad in low for bad in ("sent!", "added to cart", "i'm playing", "closed the tab")):
            return f"Could not complete that action ({st.replace('_', ' ')})."
    return _trim_sentences(safe)


def format_reply(result: TaskEnvelope | dict[str, Any] | Any) -> str:
    """Convenience entry point accepting a TaskEnvelope, ToolResult, or legacy dict."""
    if isinstance(result, TaskEnvelope):
        return format_spoken_reply(result)
    if isinstance(result, dict):
        env = TaskEnvelope.from_legacy_result(
            str(result.get("capability") or result.get("name") or "task"),
            result,
            job_id=str(result.get("job_id") or result.get("id") or "") or None,
        )
        return format_spoken_reply(env)
    # ToolResult-like object
    raw_data = getattr(result, "data", None)
    payload: dict[str, Any] = dict(raw_data) if isinstance(raw_data, dict) else {}
    if getattr(result, "aborted", False):
        payload.setdefault("status", "cancelled")
        payload.setdefault("ok", False)
        payload.setdefault("verified", False)
    elif getattr(result, "denied", False):
        payload.setdefault("status", "blocked")
        payload.setdefault("ok", False)
        payload.setdefault("verified", False)
    else:
        payload.setdefault("ok", bool(getattr(result, "success", False)))
        payload.setdefault("verified", bool(getattr(result, "verified", False)))
    msg = str(getattr(result, "message", "") or "")
    if msg:
        payload.setdefault("summary", msg)
        payload.setdefault("detail", msg)
    env = TaskEnvelope.from_legacy_result(
        str(getattr(result, "name", None) or "task"),
        payload,
        job_id=str(getattr(result, "id", None) or "") or None,
    )
    return format_spoken_reply(env)

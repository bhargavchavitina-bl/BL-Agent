"""Minimal Phase 0 capability router returning not_implemented cleanly for Phase 1-4 packs."""

from __future__ import annotations

from typing import Any, Awaitable, Callable

from orchestrator.supervisor.envelope import TaskEnvelope

PackHandler = Callable[..., Awaitable[TaskEnvelope]]

# Phase 1-4 capabilities registered for clean discovery without falling back to Google site: search
PLANNED_PACK_CAPABILITIES: dict[str, str] = {
    "media.edit_edl": "Phase 3 Media Pack (FFmpeg/Whisper)",
    "media.transcribe": "Phase 3 Media Pack (Whisper)",
    "comms.gmail_oauth": "Phase 2 Comms OAuth Pack",
    "code.sandbox_run": "Phase 4 Code Sandbox Pack",
    "vision.computer_use": "Phase 4 Paid Visual Computer Use Pack",
}


class CapabilityRouter:
    """Routes registered capability names to handlers; returns not_implemented for unwired packs."""

    def __init__(self) -> None:
        self._handlers: dict[str, tuple[str, PackHandler]] = {}

    def register(self, capability: str, pack_name: str, handler: PackHandler) -> None:
        self._handlers[str(capability).strip().lower()] = (pack_name, handler)

    def list_packs(self) -> list[str]:
        return sorted({pack for pack, _ in self._handlers.values()})

    def has_capability(self, capability: str) -> bool:
        return str(capability or "").strip().lower() in self._handlers

    def get_handler(self, capability: str) -> tuple[str, PackHandler] | None:
        return self._handlers.get(str(capability or "").strip().lower())

    async def route(
        self,
        capability: str,
        *,
        job_id: str,
        **kwargs: Any,
    ) -> TaskEnvelope:
        cap = str(capability or "").strip().lower()
        found = self._handlers.get(cap)
        if found is None:
            hint = PLANNED_PACK_CAPABILITIES.get(cap, "not yet wired in Phase 0")
            return TaskEnvelope(
                job_id=job_id,
                capability=cap,
                status="not_implemented",
                verified=False,
                error=f"Capability '{cap}' is not implemented ({hint}).",
                summary=f"Capability '{cap}' is not available yet ({hint}).",
            )
        _pack_name, handler = found
        return await handler(job_id=job_id, **kwargs)

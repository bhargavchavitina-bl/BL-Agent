"""Per-session lightweight asyncio background job queue keeping voice turns non-blocking."""

from __future__ import annotations

import asyncio
import logging
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable

from orchestrator.supervisor.verifier import Verifier

logger = logging.getLogger(__name__)

ProgressCallback = Callable[[dict[str, Any]], Awaitable[None]]


@dataclass(slots=True)
class JobRecord:
    job_id: str
    session_id: str
    capability: str
    status: str = "queued"  # queued | running | success | failed | cancelled
    percent: float = 0.0
    message: str = ""
    result: Any = None
    error: str | None = None
    created_at: float = field(default_factory=time.time)
    updated_at: float = field(default_factory=time.time)

    def to_dict(self) -> dict[str, Any]:
        return {
            "job_id": self.job_id,
            "session_id": self.session_id,
            "capability": self.capability,
            "status": self.status,
            "percent": self.percent,
            "message": self.message,
            "error": self.error,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }


class AsyncJobQueue:
    """Tracks cancellable per-session asyncio background jobs with sanitized progress events."""

    def __init__(self, on_progress: ProgressCallback | None = None) -> None:
        self._jobs: dict[str, JobRecord] = {}
        self._tasks: dict[str, asyncio.Task[Any]] = {}
        self._on_progress = on_progress

    def _emit_progress_bg(self, record: JobRecord) -> None:
        if self._on_progress is None:
            return
        payload = record.to_dict()
        payload["message"] = Verifier.sanitize_error(payload["message"]) if payload["message"] else ""
        try:
            loop = asyncio.get_running_loop()
            loop.create_task(self._on_progress(payload))
        except RuntimeError:
            pass

    def submit(
        self,
        session_id: str,
        capability: str,
        coro_factory: Callable[[str], Awaitable[Any]],
        *,
        job_id: str | None = None,
    ) -> str:
        """Schedule a background task immediately and return its job_id without blocking."""
        jid = str(job_id or f"job-{uuid.uuid4().hex[:10]}")
        record = JobRecord(
            job_id=jid,
            session_id=str(session_id or "").strip(),
            capability=str(capability or "").strip(),
            status="running",
            percent=0.0,
            message="Started",
        )
        self._jobs[jid] = record

        async def _runner() -> Any:
            try:
                res = await coro_factory(jid)
                if record.status != "cancelled":
                    record.status = "success"
                    record.percent = 100.0
                    record.result = res
                    record.message = "Completed"
                    record.updated_at = time.time()
                    self._emit_progress_bg(record)
                return res
            except asyncio.CancelledError:
                record.status = "cancelled"
                record.message = "Cancelled"
                record.updated_at = time.time()
                self._emit_progress_bg(record)
                return None
            except Exception as exc:
                safe_err = Verifier.sanitize_error(exc)
                record.status = "failed"
                record.error = safe_err
                record.message = safe_err
                record.updated_at = time.time()
                logger.warning("Background job %s (%s) failed: %s", jid, capability, safe_err)
                self._emit_progress_bg(record)
                return None
            finally:
                self._tasks.pop(jid, None)

        task = asyncio.create_task(_runner(), name=f"supervisor-job-{jid}")
        self._tasks[jid] = task
        self._emit_progress_bg(record)
        return jid

    def get_status(self, job_id: str) -> dict[str, Any] | None:
        rec = self._jobs.get(str(job_id or "").strip())
        return rec.to_dict() if rec is not None else None

    def list_jobs(self, session_id: str) -> list[dict[str, Any]]:
        sid = str(session_id or "").strip()
        return [rec.to_dict() for rec in self._jobs.values() if rec.session_id == sid]

    def update_progress(self, job_id: str, percent: float, message: str = "") -> bool:
        rec = self._jobs.get(str(job_id or "").strip())
        if rec is None or rec.status in {"cancelled", "success", "failed"}:
            return False
        rec.percent = max(0.0, min(100.0, float(percent)))
        rec.message = Verifier.sanitize_error(message) if message else rec.message
        rec.updated_at = time.time()
        self._emit_progress_bg(rec)
        return True

    def cancel(self, job_id: str) -> bool:
        jid = str(job_id or "").strip()
        rec = self._jobs.get(jid)
        if rec is None or rec.status in {"success", "failed", "cancelled"}:
            return False
        rec.status = "cancelled"
        rec.message = "Cancelled"
        rec.updated_at = time.time()
        task = self._tasks.pop(jid, None)
        if task is not None and not task.done():
            task.cancel()
        self._emit_progress_bg(rec)
        return True

    def cancel_all(self, session_id: str) -> int:
        sid = str(session_id or "").strip()
        count = 0
        for jid, rec in list(self._jobs.items()):
            if rec.session_id == sid and self.cancel(jid):
                count += 1
        return count

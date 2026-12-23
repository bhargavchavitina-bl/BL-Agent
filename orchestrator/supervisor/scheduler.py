"""Persistent session-scoped local task scheduler backed by SQLite under <app_data_dir>/scheduler.db."""

from __future__ import annotations

import asyncio
import json
import sqlite3
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Awaitable, Callable

from orchestrator.core.user_profile import _is_blocked_key
from orchestrator.supervisor.env_caps import get_app_data_dir
from orchestrator.supervisor.envelope import TaskEnvelope
from orchestrator.supervisor.verifier import Verifier

MIN_INTERVAL_SEC = 60
MAX_ACTIVE_PER_SESSION = 50


def _contains_secret_key(obj: Any) -> str | None:
    if isinstance(obj, dict):
        for k, v in obj.items():
            ks = str(k)
            if _is_blocked_key(ks) is not None or ks.lower() in {"api_key", "token", "card_number", "password", "otp", "cvv", "upi_pin"}:
                return ks
            hit = _contains_secret_key(v)
            if hit is not None:
                return hit
    elif isinstance(obj, list):
        for item in obj:
            hit = _contains_secret_key(item)
            if hit is not None:
                return hit
    return None


def _parse_iso(ts: str) -> datetime:
    cleaned = str(ts or "").strip()
    if cleaned.endswith("Z"):
        cleaned = cleaned[:-1] + "+00:00"
    dt = datetime.fromisoformat(cleaned)
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)


def _next_daily_iso(hhmm: str, after: datetime) -> str:
    parts = str(hhmm or "09:00").strip().split(":")
    hour = max(0, min(23, int(parts[0])))
    minute = max(0, min(59, int(parts[1]) if len(parts) > 1 else 0))
    cand = after.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if cand <= after:
        cand += timedelta(days=1)
    return cand.isoformat()


class LocalScheduler:
    """SQLite-backed scheduler executing due jobs with confirmed=False safety."""

    def __init__(
        self,
        *,
        db_path: Path | str | None = None,
        dispatch_fn: Callable[..., Awaitable[TaskEnvelope]] | None = None,
    ) -> None:
        self.db_path = Path(db_path).expanduser() if db_path else (get_app_data_dir() / "scheduler.db")
        self._dispatch_fn = dispatch_fn
        self._loop_task: asyncio.Task[None] | None = None
        self._stop_event: asyncio.Event | None = None
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(self.db_path))
        conn.row_factory = sqlite3.Row
        return conn

    def _init_db(self) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS scheduled_tasks (
                    task_id TEXT PRIMARY KEY,
                    session_id TEXT NOT NULL,
                    label TEXT NOT NULL,
                    capability TEXT NOT NULL,
                    params_json TEXT NOT NULL,
                    trigger_type TEXT NOT NULL,
                    run_at_iso TEXT,
                    interval_sec INTEGER,
                    daily_time_hhmm TEXT,
                    enabled INTEGER NOT NULL DEFAULT 1,
                    status TEXT NOT NULL DEFAULT 'scheduled',
                    last_run_at TEXT,
                    last_result_summary TEXT,
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL
                )
                """
            )
            conn.commit()

    def create(
        self,
        *,
        session_id: str,
        label: str,
        capability: str,
        params: dict[str, Any] | None = None,
        trigger_type: str = "once",
        run_at_iso: str | None = None,
        interval_sec: int | None = None,
        daily_time_hhmm: str | None = None,
        run_immediately: bool = False,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        sid = str(session_id or "default").strip() or "default"
        now_dt = now or datetime.now(timezone.utc)
        p_dict = dict(params or {})
        secret_hit = _contains_secret_key(p_dict)
        if secret_hit is not None:
            raise ValueError(f"Refused to store sensitive key '{secret_hit}' in scheduled task params.")

        trig = str(trigger_type or "once").strip().lower()
        if trig not in {"once", "interval", "daily"}:
            raise ValueError(f"Unsupported trigger_type: '{trigger_type}'.")

        next_iso: str | None = None
        if trig == "once":
            if run_immediately:
                next_iso = now_dt.isoformat()
            else:
                if not run_at_iso:
                    raise ValueError("One-shot task requires run_at_iso.")
                dt = _parse_iso(run_at_iso)
                if dt < now_dt:
                    raise ValueError("One-shot run_at_iso is in the past (pass run_immediately=True to run now).")
                next_iso = dt.isoformat()
        elif trig == "interval":
            if interval_sec is None or int(interval_sec) < MIN_INTERVAL_SEC:
                raise ValueError(f"Interval trigger requires interval_sec >= {MIN_INTERVAL_SEC}.")
            next_iso = (
                now_dt.isoformat()
                if run_immediately
                else (now_dt + timedelta(seconds=int(interval_sec))).isoformat()
            )
        else:  # daily
            next_iso = _next_daily_iso(daily_time_hhmm or "09:00", now_dt)

        with self._connect() as conn:
            active_cnt = conn.execute(
                "SELECT COUNT(*) FROM scheduled_tasks WHERE session_id = ? AND enabled = 1 AND status IN ('scheduled','running','awaiting_approval')",
                (sid,),
            ).fetchone()[0]
            if int(active_cnt) >= MAX_ACTIVE_PER_SESSION:
                raise ValueError(f"Maximum active scheduled tasks ({MAX_ACTIVE_PER_SESSION}) reached for this session.")

            tid = f"sched_{uuid.uuid4().hex[:8]}"
            now_ts = time.time()
            conn.execute(
                """
                INSERT INTO scheduled_tasks (
                    task_id, session_id, label, capability, params_json,
                    trigger_type, run_at_iso, interval_sec, daily_time_hhmm,
                    enabled, status, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 1, 'scheduled', ?, ?)
                """,
                (
                    tid,
                    sid,
                    str(label or capability),
                    str(capability),
                    json.dumps(p_dict),
                    trig,
                    next_iso,
                    int(interval_sec) if interval_sec is not None else None,
                    str(daily_time_hhmm or "") or None,
                    now_ts,
                    now_ts,
                ),
            )
            conn.commit()
            row = conn.execute("SELECT * FROM scheduled_tasks WHERE task_id = ?", (tid,)).fetchone()
            return dict(row)

    def list_tasks(self, session_id: str) -> list[dict[str, Any]]:
        sid = str(session_id or "default").strip() or "default"
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM scheduled_tasks WHERE session_id = ? ORDER BY created_at DESC",
                (sid,),
            ).fetchall()
            return [dict(r) for r in rows]

    def count_active(self) -> int:
        with self._connect() as conn:
            return int(
                conn.execute(
                    "SELECT COUNT(*) FROM scheduled_tasks WHERE enabled = 1 AND status IN ('scheduled','running','awaiting_approval')"
                ).fetchone()[0]
            )

    def _set_state(self, session_id: str, task_id: str, *, enabled: int | None = None, status: str | None = None) -> bool:
        fields: list[str] = ["updated_at = ?"]
        vals: list[Any] = [time.time()]
        if enabled is not None:
            fields.append("enabled = ?")
            vals.append(enabled)
        if status is not None:
            fields.append("status = ?")
            vals.append(status)
        vals.extend([task_id, session_id])
        with self._connect() as conn:
            cur = conn.execute(
                f"UPDATE scheduled_tasks SET {', '.join(fields)} WHERE task_id = ? AND session_id = ?",
                tuple(vals),
            )
            conn.commit()
            return cur.rowcount > 0

    def cancel(self, session_id: str, task_id: str) -> bool:
        return self._set_state(session_id, task_id, enabled=0, status="cancelled")

    def pause(self, session_id: str, task_id: str) -> bool:
        return self._set_state(session_id, task_id, enabled=0)

    def resume(self, session_id: str, task_id: str) -> bool:
        return self._set_state(session_id, task_id, enabled=1, status="scheduled")

    async def run_due_once(self, *, now: datetime | None = None) -> list[dict[str, Any]]:
        """Execute all due enabled tasks once (always passing confirmed=False for safety!)."""
        if self._dispatch_fn is None:
            return []
        now_dt = now or datetime.now(timezone.utc)
        results: list[dict[str, Any]] = []
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM scheduled_tasks WHERE enabled = 1 AND status = 'scheduled'"
            ).fetchall()

        for row in rows:
            run_at_raw = row["run_at_iso"]
            if not run_at_raw:
                continue
            try:
                due_dt = _parse_iso(str(run_at_raw))
            except ValueError:
                continue
            if due_dt > now_dt:
                continue

            tid = str(row["task_id"])
            sid = str(row["session_id"])
            cap = str(row["capability"])
            params = json.loads(str(row["params_json"] or "{}"))
            # Safety rule: scheduled runs ALWAYS execute with confirmed=False!
            params["confirmed"] = False
            params["session_id"] = sid

            self._set_state(sid, tid, status="running")
            env = await self._dispatch_fn(cap, **params)
            safe_summary = Verifier.sanitize_error(env.summary or env.error or env.status)

            trig = str(row["trigger_type"])
            next_run_iso = run_at_raw
            new_enabled = 1
            if env.status == "awaiting_approval":
                new_status = "awaiting_approval"
            elif env.status in {"failed", "blocked"}:
                new_status = "failed" if env.status == "failed" else "scheduled"
                if trig == "once":
                    new_enabled = 0
            elif trig == "once":
                new_status = "completed"
                new_enabled = 0
            elif trig == "interval":
                new_status = "scheduled"
                next_run_iso = (now_dt + timedelta(seconds=int(row["interval_sec"] or MIN_INTERVAL_SEC))).isoformat()
            else:
                new_status = "scheduled"
                next_run_iso = _next_daily_iso(str(row["daily_time_hhmm"] or "09:00"), now_dt)

            with self._connect() as conn:
                conn.execute(
                    """
                    UPDATE scheduled_tasks
                    SET status = ?, enabled = ?, run_at_iso = ?, last_run_at = ?, last_result_summary = ?, updated_at = ?
                    WHERE task_id = ?
                    """,
                    (new_status, new_enabled, next_run_iso, now_dt.isoformat(), safe_summary, time.time(), tid),
                )
                conn.commit()
            results.append({"task_id": tid, "capability": cap, "status": env.status, "summary": safe_summary})
        return results

    def start(self, poll_interval_s: float = 15.0) -> None:
        if self._loop_task is not None and not self._loop_task.done():
            return
        self._stop_event = asyncio.Event()

        async def _loop() -> None:
            assert self._stop_event is not None
            while not self._stop_event.is_set():
                try:
                    await self.run_due_once()
                except Exception:
                    pass
                try:
                    await asyncio.wait_for(self._stop_event.wait(), timeout=poll_interval_s)
                except asyncio.TimeoutError:
                    continue

        self._loop_task = asyncio.create_task(_loop(), name="supervisor-scheduler")

    async def stop(self) -> None:
        if self._stop_event is not None:
            self._stop_event.set()
        if self._loop_task is not None:
            self._loop_task.cancel()
            try:
                await self._loop_task
            except (asyncio.CancelledError, Exception):
                pass
            self._loop_task = None

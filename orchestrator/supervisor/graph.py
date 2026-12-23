"""Phase 0–4 Universal Supervisor facade wiring all packs, scheduler, and privacy-first telemetry."""

from __future__ import annotations

import logging
import os
import time
import uuid
from pathlib import Path
from typing import Any, Awaitable, Callable

from orchestrator.packs import (
    BrowserPack,
    CodeSandboxPack,
    CommsPack,
    MCPPack,
    MediaPack,
    OfficeOSPack,
    VisionFallbackPack,
)
from orchestrator.packs.vision_fallback_pack import is_vision_enabled
from orchestrator.supervisor.artifact_bus import ArtifactBus
from orchestrator.supervisor.env_caps import probe_local_capabilities
from orchestrator.supervisor.envelope import TaskEnvelope
from orchestrator.supervisor.job_queue import AsyncJobQueue
from orchestrator.supervisor.planner import DAGPlanner
from orchestrator.supervisor.recovery import CircuitBreaker, execute_with_recovery
from orchestrator.supervisor.router import CapabilityRouter
from orchestrator.supervisor.scheduler import LocalScheduler
from orchestrator.supervisor.telemetry import LocalTelemetry
from orchestrator.supervisor.verifier import Verifier

logger = logging.getLogger(__name__)


def _detect_observation_backend() -> str:
    try:
        import playwright  # noqa: F401

        return "hybrid"
    except Exception:
        return "uia"


class Supervisor:
    """Per-runtime / per-session coordinator returning verified TaskEnvelopes."""

    def __init__(
        self,
        *,
        executor: Any = None,
        agent_loop_runner: Callable[..., Awaitable[Any]] | None = None,
        artifact_bus: ArtifactBus | None = None,
        job_queue: AsyncJobQueue | None = None,
        router: CapabilityRouter | None = None,
        verifier: Verifier | None = None,
        scheduler: LocalScheduler | None = None,
        telemetry: LocalTelemetry | None = None,
        workspace_dir: Path | str | None = None,
        mcp_config_path: Path | str | None = None,
        scheduler_db_path: Path | str | None = None,
        telemetry_path: Path | str | None = None,
        observation_backend: str | None = None,
        register_default_packs: bool = True,
        log_startup: bool = True,
    ) -> None:
        self.executor = executor
        self.artifact_bus = artifact_bus or ArtifactBus()
        self.job_queue = job_queue or AsyncJobQueue()
        self.router = router or CapabilityRouter()
        self.verifier = verifier or Verifier()
        self.telemetry = telemetry or LocalTelemetry(file_path=telemetry_path)
        self.scheduler = scheduler or LocalScheduler(
            db_path=scheduler_db_path,
            dispatch_fn=self.dispatch,
        )
        self.observation_backend = observation_backend or _detect_observation_backend()
        self.circuit_breaker = CircuitBreaker()
        self.planner = DAGPlanner(
            dispatch_fn=self.dispatch,
            artifact_bus=self.artifact_bus,
            job_queue=self.job_queue,
        )

        self.browser_pack = BrowserPack(
            executor=executor,
            agent_loop_runner=agent_loop_runner,
            artifact_bus=self.artifact_bus,
        )
        self.agent_loop_runner = self.browser_pack.agent_loop_runner
        self.office_os_pack = OfficeOSPack(
            executor=executor,
            artifact_bus=self.artifact_bus,
        )
        self.code_sandbox_pack = CodeSandboxPack(
            workspace_dir=workspace_dir,
            artifact_bus=self.artifact_bus,
        )
        self.comms_pack = CommsPack(
            executor=executor,
            artifact_bus=self.artifact_bus,
            managed_browser=self.browser_pack.managed_browser,
        )
        self.media_pack = MediaPack(
            artifact_bus=self.artifact_bus,
            job_queue=self.job_queue,
            workspace_dir=workspace_dir,
        )
        self.mcp_pack = MCPPack(config_path=mcp_config_path)
        self.vision_fallback_pack = VisionFallbackPack(
            platform_adapter=getattr(executor, "platform", None) if executor is not None else None,
            extra_protected_hosts=getattr(executor, "extra_protected_hosts", None) if executor is not None else None,
        )

        if register_default_packs:
            self.browser_pack.register(self.router)
            self.office_os_pack.register(self.router)
            self.code_sandbox_pack.register(self.router)
            self.comms_pack.register(self.router)
            self.media_pack.register(self.router)
            self.mcp_pack.register(self.router)
            self.vision_fallback_pack.register(self.router)
            self._register_supervisor_capabilities()

        self.capabilities = probe_local_capabilities(
            cdp_endpoint=getattr(executor, "cdp_endpoint", None) if executor is not None else None,
            cdp_timeout_s=0.4,
        )
        self.cdp_detected = bool(self.capabilities.get("cdp_endpoint"))

        if log_startup:
            packs = self.router.list_packs()
            logger.info(
                "[Supervisor] run_agent_loop attached: %s | os=%s | browser=%s | cdp=%s | playwright=%s | ffmpeg=%s | whisper=%s | mcp=%d | vision=%s | packs=%s",
                self.agent_loop_runner is not None,
                self.capabilities.get("platform"),
                self.capabilities.get("default_browser"),
                self.cdp_detected,
                bool(self.capabilities.get("has_playwright")),
                bool(self.capabilities.get("has_ffmpeg")),
                bool(self.capabilities.get("has_faster_whisper")),
                self.mcp_pack.server_count,
                "on" if is_vision_enabled() else "off",
                packs,
            )

    def _register_supervisor_capabilities(self) -> None:
        self.router.register("scheduler.create", "scheduler", self._sched_create)
        self.router.register("scheduler.list", "scheduler", self._sched_list)
        self.router.register("scheduler.cancel", "scheduler", self._sched_cancel)
        self.router.register("scheduler.pause", "scheduler", self._sched_pause)
        self.router.register("scheduler.resume", "scheduler", self._sched_resume)
        self.router.register("scheduler.run_due", "scheduler", self._sched_run_due)
        self.router.register("supervisor.telemetry_summary", "supervisor", self._telemetry_summary)
        self.router.register("supervisor.capabilities", "supervisor", self._capabilities_summary)

    async def _sched_create(self, *, job_id: str, session_id: str = "default", **kw: Any) -> TaskEnvelope:
        try:
            task = self.scheduler.create(
                session_id=session_id,
                label=str(kw.get("label") or kw.get("capability") or "task"),
                capability=str(kw["capability"]),
                params=kw.get("params"),
                trigger_type=str(kw.get("trigger_type") or "once"),
                run_at_iso=kw.get("run_at_iso"),
                interval_sec=kw.get("interval_sec"),
                daily_time_hhmm=kw.get("daily_time_hhmm"),
                run_immediately=bool(kw.get("run_immediately", False)),
            )
            return TaskEnvelope(
                job_id=job_id,
                capability="scheduler.create",
                status="success",
                verified=True,
                evidence={"task": task},
                summary=f"Scheduled '{task['label']}' ({task['task_id']}).",
            )
        except Exception as exc:
            return TaskEnvelope(job_id=job_id, capability="scheduler.create", status="blocked", verified=False, error=str(exc), summary=str(exc))

    async def _sched_list(self, *, job_id: str, session_id: str = "default", **_kw: Any) -> TaskEnvelope:
        tasks = self.scheduler.list_tasks(session_id)
        return TaskEnvelope(job_id=job_id, capability="scheduler.list", status="success", verified=True, evidence={"tasks": tasks, "count": len(tasks)}, summary=f"{len(tasks)} scheduled task(s).")

    async def _sched_cancel(self, *, job_id: str, task_id: str, session_id: str = "default", **_kw: Any) -> TaskEnvelope:
        ok = self.scheduler.cancel(session_id, task_id)
        return TaskEnvelope(job_id=job_id, capability="scheduler.cancel", status="cancelled" if ok else "not_found", verified=ok, evidence={"task_id": task_id}, summary=f"Cancelled {task_id}." if ok else "Task not found.")

    async def _sched_pause(self, *, job_id: str, task_id: str, session_id: str = "default", **_kw: Any) -> TaskEnvelope:
        ok = self.scheduler.pause(session_id, task_id)
        return TaskEnvelope(job_id=job_id, capability="scheduler.pause", status="success" if ok else "not_found", verified=ok, evidence={"task_id": task_id}, summary=f"Paused {task_id}." if ok else "Task not found.")

    async def _sched_resume(self, *, job_id: str, task_id: str, session_id: str = "default", **_kw: Any) -> TaskEnvelope:
        ok = self.scheduler.resume(session_id, task_id)
        return TaskEnvelope(job_id=job_id, capability="scheduler.resume", status="success" if ok else "not_found", verified=ok, evidence={"task_id": task_id}, summary=f"Resumed {task_id}." if ok else "Task not found.")

    async def _sched_run_due(self, *, job_id: str, **_kw: Any) -> TaskEnvelope:
        ran = await self.scheduler.run_due_once()
        return TaskEnvelope(job_id=job_id, capability="scheduler.run_due", status="success", verified=True, evidence={"ran": ran, "count": len(ran)}, summary=f"Ran {len(ran)} due task(s).")

    async def _telemetry_summary(self, *, job_id: str, window_hours: float = 24.0, **_kw: Any) -> TaskEnvelope:
        summary = self.telemetry.get_summary(window_hours=window_hours)
        return TaskEnvelope(job_id=job_id, capability="supervisor.telemetry_summary", status="success", verified=True, evidence=summary, summary=f"{summary['total_calls']} call(s) in last {window_hours:g}h.")

    async def _capabilities_summary(self, *, job_id: str, **_kw: Any) -> TaskEnvelope:
        data = {
            **self.capabilities,
            "packs": self.router.list_packs(),
            "mcp_server_count": self.mcp_pack.server_count,
            "vision_enabled": is_vision_enabled(),
            "active_scheduled_tasks": self.scheduler.count_active(),
        }
        return TaskEnvelope(job_id=job_id, capability="supervisor.capabilities", status="success", verified=True, evidence=data, summary=f"Active packs: {', '.join(data['packs'])}.")

    async def close(self) -> None:
        """Close managed persistent browser, MCP sessions, and scheduler loop cleanly."""
        await self.scheduler.stop()
        await self.mcp_pack.close()
        if hasattr(self.browser_pack, "managed_browser"):
            await self.browser_pack.managed_browser.close()

    def attach_agent_loop_runner(self, runner: Callable[..., Awaitable[Any]] | None) -> None:
        """Keep the router, browser_pack, and runner attribute synchronized if updated after init."""
        self.agent_loop_runner = runner
        self.browser_pack.attach_runner(self.router, runner)

    async def dispatch(
        self,
        capability: str,
        *,
        job_id: str | None = None,
        **kwargs: Any,
    ) -> TaskEnvelope:
        """Route a capability request, apply optional recovery/breaker, enforce Verifier, and record telemetry."""
        t0 = time.perf_counter()
        jid = job_id or f"job-{uuid.uuid4().hex[:10]}"
        handler_entry = self.router.get_handler(capability)
        pack_name = handler_entry[0] if handler_entry is not None else "unwired"
        recovery_raw = os.environ.get("SUPERVISOR_ENABLE_RECOVERY", "true").strip().lower()
        use_recovery = recovery_raw not in {"0", "false", "no", "off"}

        async def _attempt_once() -> TaskEnvelope:
            try:
                return await self.router.route(capability, job_id=jid, **kwargs)
            except Exception as exc:
                safe_err = self.verifier.sanitize_error(exc)
                return TaskEnvelope(
                    job_id=jid,
                    capability=capability,
                    status="failed",
                    verified=False,
                    error=safe_err,
                    summary=safe_err,
                )

        if use_recovery:
            env = await execute_with_recovery(
                capability,
                _attempt_once,
                breaker=self.circuit_breaker,
                max_retries=1,
                base_backoff_s=0.05,
            )
        else:
            env = await _attempt_once()

        verified_env = self.verifier.verify_step(env)
        dur_ms = (time.perf_counter() - t0) * 1000.0
        self.telemetry.record(
            pack=pack_name,
            capability=verified_env.capability,
            status=verified_env.status,
            verified=verified_env.verified,
            duration_ms=dur_ms,
            used_fallback=bool((verified_env.evidence or {}).get("used_fallback", False)),
            error=verified_env.error,
        )
        return verified_env

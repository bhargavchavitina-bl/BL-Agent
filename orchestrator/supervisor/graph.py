"""Thin Phase 0 Supervisor facade wrapping AgentLoopRunner, ArtifactBus, AsyncJobQueue, Verifier, and Router."""

from __future__ import annotations

import logging
import uuid
from typing import Any, Awaitable, Callable

from orchestrator.supervisor.artifact_bus import ArtifactBus
from orchestrator.supervisor.envelope import TaskEnvelope
from orchestrator.supervisor.job_queue import AsyncJobQueue
from orchestrator.supervisor.router import CapabilityRouter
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
        agent_loop_runner: Callable[..., Awaitable[Any]] | None = None,
        artifact_bus: ArtifactBus | None = None,
        job_queue: AsyncJobQueue | None = None,
        router: CapabilityRouter | None = None,
        verifier: Verifier | None = None,
        observation_backend: str | None = None,
        log_startup: bool = True,
    ) -> None:
        self.agent_loop_runner = agent_loop_runner
        self.artifact_bus = artifact_bus or ArtifactBus()
        self.job_queue = job_queue or AsyncJobQueue()
        self.router = router or CapabilityRouter()
        self.verifier = verifier or Verifier()
        self.observation_backend = observation_backend or _detect_observation_backend()

        if self.agent_loop_runner is not None:
            self.router.register("browser.run_loop", "browser_loop", self._run_agent_loop_pack)

        if log_startup:
            packs = self.router.list_packs()
            logger.info(
                "[Supervisor] run_agent_loop attached: %s | observation=%s | packs=%s",
                self.agent_loop_runner is not None,
                self.observation_backend,
                packs,
            )

    def attach_agent_loop_runner(self, runner: Callable[..., Awaitable[Any]] | None) -> None:
        """Keep the router and runner attribute synchronized if updated after init."""
        self.agent_loop_runner = runner
        if runner is not None:
            self.router.register("browser.run_loop", "browser_loop", self._run_agent_loop_pack)

    async def _run_agent_loop_pack(
        self,
        *,
        job_id: str,
        goal: str = "",
        user_reply: str = "",
        max_steps: int | None = None,
        emit: Any = None,
        workflow_id: str | None = None,
    ) -> TaskEnvelope:
        if self.agent_loop_runner is None:
            return TaskEnvelope(
                job_id=job_id,
                capability="browser.run_loop",
                status="blocked",
                verified=False,
                error="run_agent_loop is not attached in this Supervisor.",
                summary="Multi-step browser loop is currently blocked (runner not attached).",
            )
        raw = await self.agent_loop_runner(
            goal,
            user_reply=user_reply,
            max_steps=max_steps,
            emit=emit,
            workflow_id=workflow_id or job_id,
        )
        raw_dict = raw.to_dict() if hasattr(raw, "to_dict") else dict(raw)
        env = TaskEnvelope.from_legacy_result("browser.run_loop", raw_dict, job_id=job_id)
        for extra_key in ("steps_taken", "extracted_options", "pending_state", "plan"):
            if extra_key in raw_dict and raw_dict[extra_key] is not None:
                env.evidence[extra_key] = raw_dict[extra_key]
        return env

    async def dispatch(
        self,
        capability: str,
        *,
        job_id: str | None = None,
        **kwargs: Any,
    ) -> TaskEnvelope:
        """Route a capability request and enforce Verifier checks before returning."""
        jid = job_id or f"job-{uuid.uuid4().hex[:10]}"
        try:
            env = await self.router.route(capability, job_id=jid, **kwargs)
        except Exception as exc:
            safe_err = self.verifier.sanitize_error(exc)
            env = TaskEnvelope(
                job_id=jid,
                capability=capability,
                status="failed",
                verified=False,
                error=safe_err,
                summary=safe_err,
            )
        return self.verifier.verify_step(env)

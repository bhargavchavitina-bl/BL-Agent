"""Phase 0/1 Supervisor facade wiring BrowserPack, OfficeOSPack, and CodeSandboxPack."""

from __future__ import annotations

import logging
import uuid
from pathlib import Path
from typing import Any, Awaitable, Callable

from orchestrator.packs import BrowserPack, CodeSandboxPack, OfficeOSPack
from orchestrator.supervisor.artifact_bus import ArtifactBus
from orchestrator.supervisor.env_caps import probe_local_capabilities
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
        executor: Any = None,
        agent_loop_runner: Callable[..., Awaitable[Any]] | None = None,
        artifact_bus: ArtifactBus | None = None,
        job_queue: AsyncJobQueue | None = None,
        router: CapabilityRouter | None = None,
        verifier: Verifier | None = None,
        workspace_dir: Path | str | None = None,
        observation_backend: str | None = None,
        register_default_packs: bool = True,
        log_startup: bool = True,
    ) -> None:
        self.executor = executor
        self.artifact_bus = artifact_bus or ArtifactBus()
        self.job_queue = job_queue or AsyncJobQueue()
        self.router = router or CapabilityRouter()
        self.verifier = verifier or Verifier()
        self.observation_backend = observation_backend or _detect_observation_backend()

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

        if register_default_packs:
            self.browser_pack.register(self.router)
            self.office_os_pack.register(self.router)
            self.code_sandbox_pack.register(self.router)

        self.capabilities = probe_local_capabilities(
            cdp_endpoint=getattr(executor, "cdp_endpoint", None) if executor is not None else None,
            cdp_timeout_s=0.4,
        )
        self.cdp_detected = bool(self.capabilities.get("cdp_endpoint"))

        if log_startup:
            packs = self.router.list_packs()
            logger.info(
                "[Supervisor] run_agent_loop attached: %s | os=%s | browser=%s | cdp=%s | playwright=%s | packs=%s",
                self.agent_loop_runner is not None,
                self.capabilities.get("platform"),
                self.capabilities.get("default_browser"),
                self.cdp_detected,
                bool(self.capabilities.get("has_playwright")),
                packs,
            )

    async def close(self) -> None:
        """Close managed persistent browser session cleanly on shutdown."""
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

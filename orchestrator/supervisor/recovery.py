"""Safe retry classification, capability-driven fallback cascades, and circuit breaker."""

from __future__ import annotations

import asyncio
import time
from typing import Any, Awaitable, Callable

from orchestrator.supervisor.envelope import TaskEnvelope

# Mutating / external-commit capabilities MUST NEVER auto-retry on timeout!
NON_RETRYABLE_CAPABILITIES: frozenset[str] = frozenset(
    {
        "comms.email_send",
        "comms.email_reply",
        "comms.send_message",
        "comms.send_media",
        "comms.confirm_pending",
        "code.run_python",
        "code.run_powershell",
        "os.file_op",
        "mcp.call_tool",
        "browser.run_loop",
    }
)

# Declarative fallback cascades driven by runtime availability
FALLBACK_CHAINS: dict[str, tuple[str, ...]] = {
    "email": ("gmail_api", "outlook_com", "webmail_dom"),
    "whatsapp": ("whatsapp_desktop", "whatsapp_web"),
    "browser_dom": ("cdp_attach", "managed_playwright", "uia_fallback"),
    "office_docs": ("office_com", "python_office_libs"),
}


def is_retryable_capability(capability: str) -> bool:
    cap = str(capability or "").strip().lower()
    if cap in NON_RETRYABLE_CAPABILITIES:
        return False
    if cap.startswith(("comms.email_send", "comms.email_reply", "comms.send_", "code.run_")):
        return False
    return cap.startswith(("media.probe", "media.detect_silence", "browser.list_tabs", "browser.navigate", "os.launch_app", "supervisor."))


class CircuitBreaker:
    """Lightweight per-capability circuit breaker opening after N consecutive failures in cooldown window."""

    def __init__(self, *, threshold: int = 3, cooldown_s: float = 60.0) -> None:
        self.threshold = max(1, int(threshold))
        self.cooldown_s = max(1.0, float(cooldown_s))
        self._failures: dict[str, list[float]] = {}

    def _prune(self, key: str, now: float) -> list[float]:
        cutoff = now - self.cooldown_s
        recent = [t for t in (self._failures.get(key) or []) if t >= cutoff]
        self._failures[key] = recent
        return recent

    def is_open(self, key: str) -> bool:
        return len(self._prune(key, time.monotonic())) >= self.threshold

    def record_failure(self, key: str) -> None:
        recent = self._prune(key, time.monotonic())
        recent.append(time.monotonic())
        self._failures[key] = recent

    def record_success(self, key: str) -> None:
        self._failures.pop(key, None)

    def reset(self, key: str | None = None) -> None:
        if key is None:
            self._failures.clear()
        else:
            self._failures.pop(key, None)


def select_fallback_engines(domain: str, capabilities: dict[str, Any] | None = None) -> list[str]:
    """Filter declarative fallback chain against local env_caps."""
    caps = capabilities or {}
    chain = FALLBACK_CHAINS.get(domain, ())
    is_win = caps.get("platform") == "win32"
    out: list[str] = []
    for eng in chain:
        if eng in {"outlook_com", "office_com"} and not (is_win and caps.get("has_pywin32")):
            continue
        if eng in {"whatsapp_web", "managed_playwright"} and not caps.get("has_playwright"):
            continue
        if eng == "cdp_attach" and not caps.get("cdp_endpoint"):
            continue
        out.append(eng)
    return out


async def execute_with_recovery(
    capability: str,
    attempt_fn: Callable[[], Awaitable[TaskEnvelope]],
    *,
    fallback_fns: list[tuple[str, Callable[[], Awaitable[TaskEnvelope]]]] | None = None,
    breaker: CircuitBreaker | None = None,
    max_retries: int = 1,
    base_backoff_s: float = 0.05,
) -> TaskEnvelope:
    """Execute a capability with bounded safe retry (idempotent ONLY), fallback cascade, & breaker."""
    if breaker is not None and breaker.is_open(capability):
        return TaskEnvelope(
            job_id=f"cb-{capability}",
            capability=capability,
            status="blocked",
            verified=False,
            evidence={"circuit_open": True},
            error=f"Circuit breaker open for '{capability}' after repeated failures. Try again shortly.",
            summary=f"Temporarily paused '{capability}' after repeated failures.",
        )

    retries = max_retries if is_retryable_capability(capability) else 0
    last_env: TaskEnvelope | None = None

    for attempt in range(retries + 1):
        env = await attempt_fn()
        last_env = env
        if env.status in {"success", "awaiting_approval", "awaiting_user", "cancelled"}:
            if breaker is not None and env.status == "success":
                breaker.record_success(capability)
            return env
        # Non-transient blocks/not_found don't retry
        if env.status in {"blocked", "not_found", "not_implemented"}:
            break
        if breaker is not None:
            breaker.record_failure(capability)
        if attempt < retries:
            await asyncio.sleep(base_backoff_s * (2 ** attempt))

    # Try fallback engines if available
    for fb_name, fb_fn in (fallback_fns or []):
        fb_env = await fb_fn()
        fb_env.evidence = {**(fb_env.evidence or {}), "used_fallback": True, "fallback_engine": fb_name}
        if fb_env.status in {"success", "awaiting_approval", "awaiting_user"}:
            if breaker is not None and fb_env.status == "success":
                breaker.record_success(capability)
            return fb_env
        last_env = fb_env

    assert last_env is not None
    return last_env

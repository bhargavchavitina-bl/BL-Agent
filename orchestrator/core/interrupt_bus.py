"""Global asyncio.Event abort controller for cascading <50ms cancellation."""

from __future__ import annotations

import asyncio
import inspect
import logging
import time
from contextlib import contextmanager
from typing import Any, Callable, Iterator

logger = logging.getLogger(__name__)

AbortCallback = Callable[[str], Any]


class OperationAbortedError(Exception):
    """Raised when an executor or pipeline step observes an active abort signal."""

    def __init__(self, reason: str = "user_stop") -> None:
        self.reason = reason
        super().__init__(f"Operation aborted: {reason}")


class InterruptBus:
    """Thread-safe / asyncio-native abort bus shared across all executors and streams."""

    def __init__(self) -> None:
        self._abort_event = asyncio.Event()
        self._generation: int = 0
        self._active_tasks: set[asyncio.Task[Any]] = set()
        self._callbacks: list[AbortCallback] = []
        self._last_abort_reason: str = ""
        self._last_abort_mono: float = 0.0

    @property
    def generation(self) -> int:
        """Monotonic abort epoch; increments on every abort()."""
        return self._generation

    @property
    def last_abort_reason(self) -> str:
        return self._last_abort_reason

    @property
    def last_abort_monotonic(self) -> float:
        return self._last_abort_mono

    def is_aborted(self, expected_generation: int | None = None) -> bool:
        """Return True immediately if an abort is active or generation advanced."""
        if self._abort_event.is_set():
            return True
        if expected_generation is not None and self._generation != expected_generation:
            return True
        return False

    def raise_if_aborted(self, expected_generation: int | None = None) -> None:
        """Raise OperationAbortedError if aborted."""
        if self.is_aborted(expected_generation):
            raise OperationAbortedError(self._last_abort_reason or "user_stop")

    def register_callback(self, callback: AbortCallback) -> None:
        """Register a sync or async callback invoked immediately on abort()."""
        if callback not in self._callbacks:
            self._callbacks.append(callback)

    def unregister_callback(self, callback: AbortCallback) -> None:
        """Remove a previously registered abort callback."""
        if callback in self._callbacks:
            self._callbacks.remove(callback)

    def register_task(self, task: asyncio.Task[Any]) -> asyncio.Task[Any]:
        """Track a cancellable worker task so abort() cancels it immediately."""
        self._active_tasks.add(task)
        task.add_done_callback(self._active_tasks.discard)
        return task

    @contextmanager
    def track_current_task(self) -> Iterator[None]:
        """Context manager that registers the current asyncio task for cancellation."""
        task = asyncio.current_task()
        if task is not None:
            self._active_tasks.add(task)
        try:
            yield
        finally:
            if task is not None:
                self._active_tasks.discard(task)

    def _cancel_active_tasks(self) -> int:
        """Cancel all tracked tasks except the currently executing task."""
        current = asyncio.current_task()
        cancelled = 0
        for task in list(self._active_tasks):
            if task is not current and not task.done():
                task.cancel()
                cancelled += 1
        return cancelled

    def trigger_abort_nowait(self, reason: str = "user_stop") -> float:
        """Synchronously set the abort event and cancel tracked tasks immediately."""
        t0 = time.perf_counter()
        self._last_abort_reason = reason
        self._last_abort_mono = t0
        self._generation += 1
        self._abort_event.set()
        self._cancel_active_tasks()
        return (time.perf_counter() - t0) * 1000.0

    async def abort(self, reason: str = "user_stop") -> float:
        """Trigger a cascading abort across tasks, callbacks, and executors.

        Returns the propagation latency in milliseconds.
        """
        t0 = time.perf_counter()
        self._last_abort_reason = reason
        self._last_abort_mono = t0
        self._generation += 1
        self._abort_event.set()
        cancelled = self._cancel_active_tasks()

        pending_coros: list[Any] = []
        for cb in list(self._callbacks):
            try:
                res = cb(reason)
                if inspect.isawaitable(res):
                    pending_coros.append(res)
            except Exception as exc:  # pragma: no cover - defensive guard
                logger.warning("Abort callback %r raised: %s", cb, exc)

        if pending_coros:
            await asyncio.gather(*pending_coros, return_exceptions=True)

        # Yield once to let cancelled tasks process CancelledError promptly
        await asyncio.sleep(0)
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        logger.info(
            "InterruptBus.abort(reason=%s) cancelled %d task(s) in %.2f ms",
            reason,
            cancelled,
            elapsed_ms,
        )
        return elapsed_ms

    def reset(self) -> int:
        """Clear the abort flag for a fresh command turn and return generation."""
        self._abort_event.clear()
        return self._generation

    async def sleep_interruptible(
        self,
        duration_s: float,
        expected_generation: int | None = None,
    ) -> bool:
        """Sleep up to duration_s, waking immediately if abort() fires.

        Returns True if the sleep completed normally, False if aborted.
        """
        if self.is_aborted(expected_generation):
            return False
        if duration_s <= 0:
            return not self.is_aborted(expected_generation)
        try:
            await asyncio.wait_for(self._abort_event.wait(), timeout=duration_s)
            return False
        except asyncio.TimeoutError:
            return not self.is_aborted(expected_generation)

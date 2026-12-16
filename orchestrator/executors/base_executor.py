"""Base executor enforcing InterruptBus abort checks and PermissionGate verification."""

from __future__ import annotations

import asyncio
from typing import Any, Callable, TypeVar

from orchestrator.core.interrupt_bus import InterruptBus, OperationAbortedError
from orchestrator.security.permission_gate import EmitCallback, PermissionGate

T = TypeVar("T")


class PermissionDeniedError(Exception):
    """Raised when a sensitive action is denied by the user or timed out."""

    def __init__(self, reason: str = "Permission denied") -> None:
        self.reason = reason
        super().__init__(reason)


class BaseExecutor:
    """Common base enforcing InterruptBus checks and PermissionGate approval on every step."""

    def __init__(
        self,
        interrupt_bus: InterruptBus,
        permission_gate: PermissionGate | None = None,
    ) -> None:
        self.interrupt_bus = interrupt_bus
        self.permission_gate = permission_gate

    def check_abort(self, expected_generation: int | None = None) -> None:
        """Raise OperationAbortedError immediately if abort has fired."""
        self.interrupt_bus.raise_if_aborted(expected_generation)

    async def sleep_checked(
        self,
        duration_s: float,
        expected_generation: int | None = None,
    ) -> None:
        """Sleep interruptibly and raise OperationAbortedError if aborted."""
        completed = await self.interrupt_bus.sleep_interruptible(
            duration_s,
            expected_generation=expected_generation,
        )
        if not completed:
            raise OperationAbortedError(self.interrupt_bus.last_abort_reason or "user_stop")

    async def run_blocking_checked(
        self,
        fn: Callable[..., T],
        *args: Any,
        expected_generation: int | None = None,
        **kwargs: Any,
    ) -> T:
        """Run blocking OS/UI work in a worker thread with pre/post abort checks."""
        self.check_abort(expected_generation)
        result = await asyncio.to_thread(fn, *args, **kwargs)
        self.check_abort(expected_generation)
        return result

    async def check_permission(
        self,
        tool_name: str,
        args: dict[str, Any],
        *,
        active_window_title: str = "",
        target_control_name: str = "",
        app_name: str = "",
        step_index: int = 1,
        total_steps: int = 1,
        workflow_id: str | None = None,
        emit: EmitCallback | None = None,
    ) -> None:
        """Pause and request human approval if the action matches sensitive rules."""
        self.check_abort()
        if self.permission_gate is None:
            return
        approved, assessment = await self.permission_gate.verify_step(
            tool_name=tool_name,
            args=args,
            active_window_title=active_window_title,
            target_control_name=target_control_name,
            app_name=app_name,
            step_index=step_index,
            total_steps=total_steps,
            workflow_id=workflow_id,
            emit=emit,
        )
        self.check_abort()
        if not approved:
            raise PermissionDeniedError(
                assessment.reason or f"Action '{tool_name}' denied by user."
            )

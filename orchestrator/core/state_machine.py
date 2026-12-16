"""Agent mode state machine (IDLE | LISTENING | EXECUTING | AWAITING_PERMISSION | DICTATING | STOPPED)."""

from __future__ import annotations

import inspect
import logging
import time
from typing import Any, Callable

from orchestrator.core.event_types import AgentMode

logger = logging.getLogger(__name__)

StateChangeListener = Callable[[AgentMode, AgentMode, str | None], Any]


class AgentStateMachine:
    """Tracks the agent's operational mode and notifies UI / transport listeners."""

    def __init__(self, initial_mode: AgentMode = AgentMode.IDLE) -> None:
        self._mode: AgentMode = initial_mode
        self._previous_mode: AgentMode = initial_mode
        self._dictation_target: str | None = None
        self._active_command: str | None = None
        self._pending_permission_id: str | None = None
        self._last_reason: str | None = None
        self._updated_at_ms: float = time.time() * 1000.0
        self._listeners: list[StateChangeListener] = []

    @property
    def mode(self) -> AgentMode:
        return self._mode

    @property
    def dictation_target(self) -> str | None:
        return self._dictation_target

    @property
    def active_command(self) -> str | None:
        return self._active_command

    @property
    def pending_permission_id(self) -> str | None:
        return self._pending_permission_id

    @property
    def is_dictating(self) -> bool:
        return self._mode == AgentMode.DICTATING

    @property
    def is_executing(self) -> bool:
        return self._mode == AgentMode.EXECUTING

    @property
    def is_listening(self) -> bool:
        return self._mode == AgentMode.LISTENING

    @property
    def is_awaiting_permission(self) -> bool:
        return self._mode == AgentMode.AWAITING_PERMISSION

    def add_listener(self, listener: StateChangeListener) -> None:
        if listener not in self._listeners:
            self._listeners.append(listener)

    def remove_listener(self, listener: StateChangeListener) -> None:
        if listener in self._listeners:
            self._listeners.remove(listener)

    async def _transition(
        self,
        new_mode: AgentMode,
        reason: str | None = None,
        *,
        dictation_target: str | None = None,
        active_command: str | None = None,
        pending_permission_id: str | None = None,
    ) -> AgentMode:
        old_mode = self._mode
        self._previous_mode = old_mode
        self._mode = new_mode
        self._last_reason = reason
        self._updated_at_ms = time.time() * 1000.0

        self._dictation_target = dictation_target if new_mode == AgentMode.DICTATING else None
        self._active_command = active_command if new_mode == AgentMode.EXECUTING else None
        self._pending_permission_id = (
            pending_permission_id if new_mode == AgentMode.AWAITING_PERMISSION else None
        )

        if old_mode != new_mode:
            logger.debug("State transition: %s -> %s (%s)", old_mode.value, new_mode.value, reason)
            for listener in list(self._listeners):
                try:
                    res = listener(old_mode, new_mode, reason)
                    if inspect.isawaitable(res):
                        await res
                except Exception as exc:  # pragma: no cover - defensive
                    logger.warning("State listener error: %s", exc)
        return new_mode

    def transition_nowait(self, new_mode: AgentMode, reason: str | None = None) -> AgentMode:
        """Synchronous transition for urgent abort paths; async listeners are skipped."""
        old_mode = self._mode
        self._previous_mode = old_mode
        self._mode = new_mode
        self._last_reason = reason
        self._updated_at_ms = time.time() * 1000.0
        if new_mode != AgentMode.DICTATING:
            self._dictation_target = None
        if new_mode != AgentMode.EXECUTING:
            self._active_command = None
        if new_mode != AgentMode.AWAITING_PERMISSION:
            self._pending_permission_id = None
        if old_mode != new_mode:
            for listener in list(self._listeners):
                try:
                    if not inspect.iscoroutinefunction(listener):
                        listener(old_mode, new_mode, reason)
                except Exception:
                    pass
        return new_mode

    async def to_idle(self, reason: str = "idle") -> AgentMode:
        return await self._transition(AgentMode.IDLE, reason)

    async def to_listening(self, reason: str = "listening") -> AgentMode:
        return await self._transition(AgentMode.LISTENING, reason)

    async def to_executing(self, command: str | None = None, reason: str = "executing") -> AgentMode:
        return await self._transition(
            AgentMode.EXECUTING,
            reason,
            active_command=command,
        )

    async def to_awaiting_permission(
        self,
        request_id: str,
        reason: str = "awaiting_permission",
    ) -> AgentMode:
        return await self._transition(
            AgentMode.AWAITING_PERMISSION,
            reason,
            pending_permission_id=request_id,
        )

    async def to_dictating(self, target: str | None = None, reason: str = "dictation_started") -> AgentMode:
        return await self._transition(
            AgentMode.DICTATING,
            reason,
            dictation_target=target,
        )

    async def to_stopped(self, reason: str = "user_stop") -> AgentMode:
        return await self._transition(AgentMode.STOPPED, reason)

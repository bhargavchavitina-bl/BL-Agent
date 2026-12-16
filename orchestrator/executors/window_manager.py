"""Cross-app window readiness & foreground focus barrier between workflow steps."""

from __future__ import annotations

import asyncio
import logging
import sys
import time
from dataclasses import dataclass
from typing import Any

from orchestrator.core.app_indexer import normalize_app_name
from orchestrator.core.interrupt_bus import InterruptBus, OperationAbortedError

logger = logging.getLogger(__name__)


@dataclass(slots=True)
class WindowReadyResult:
    ready: bool
    window_title: str = ""
    process_name: str = ""
    waited_ms: float = 0.0


class WindowManager:
    """Polls GetForegroundWindow + UIA root control until a target window is focused."""

    def __init__(self, interrupt_bus: InterruptBus, platform: Any) -> None:
        self.interrupt_bus = interrupt_bus
        self.platform = platform

    async def get_foreground_context(self) -> tuple[str, str]:
        self.interrupt_bus.raise_if_aborted()
        return await asyncio.to_thread(self.platform.get_active_window_info)

    def _matches(self, hint: str, title: str, proc: str) -> bool:
        norm_hint = normalize_app_name(hint)
        if not norm_hint:
            return bool(title)
        norm_title = normalize_app_name(title)
        norm_proc = normalize_app_name(proc.replace(".exe", ""))
        tokens = [t for t in norm_hint.split() if len(t) >= 2]
        if norm_hint in norm_title or norm_hint in norm_proc:
            return True
        if tokens and all(tok in norm_title or tok in norm_proc for tok in tokens):
            return True
        return False

    def _uia_root_title(self) -> str:
        if sys.platform != "win32":
            return ""
        try:
            import uiautomation as auto

            with auto.UIAutomationInitializerInThread():
                root = auto.GetForegroundControl()
                return (getattr(root, "Name", "") or "").strip() if root else ""
        except Exception:
            return ""

    async def wait_for_window_ready(
        self,
        target_hint: str,
        *,
        timeout_s: float = 2.5,
        poll_interval_s: float = 0.08,
    ) -> WindowReadyResult:
        """Wait interruptibly until target_hint is spawned, visible, and foreground-focused."""
        t0 = time.perf_counter()
        gen = self.interrupt_bus.generation
        deadline = t0 + max(0.1, timeout_s)

        while time.perf_counter() <= deadline:
            self.interrupt_bus.raise_if_aborted(gen)

            title, proc = await asyncio.to_thread(self.platform.get_active_window_info)
            if self._matches(target_hint, title, proc):
                return WindowReadyResult(
                    ready=True,
                    window_title=title,
                    process_name=proc,
                    waited_ms=(time.perf_counter() - t0) * 1000.0,
                )

            # Try focusing a matching window if spawned in background
            focused = await asyncio.to_thread(
                self.platform.focus_matching_window,
                [target_hint],
            )
            if focused:
                uia_title = await asyncio.to_thread(self._uia_root_title)
                return WindowReadyResult(
                    ready=True,
                    window_title=uia_title or focused,
                    process_name=proc,
                    waited_ms=(time.perf_counter() - t0) * 1000.0,
                )

            completed = await self.interrupt_bus.sleep_interruptible(
                poll_interval_s,
                expected_generation=gen,
            )
            if not completed:
                raise OperationAbortedError(
                    self.interrupt_bus.last_abort_reason or "user_stop"
                )

        title, proc = await asyncio.to_thread(self.platform.get_active_window_info)
        return WindowReadyResult(
            ready=False,
            window_title=title,
            process_name=proc,
            waited_ms=(time.perf_counter() - t0) * 1000.0,
        )

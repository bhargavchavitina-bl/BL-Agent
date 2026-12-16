"""Tests verifying <50ms out-of-band interrupt latency and cascading cancellation."""

from __future__ import annotations

import asyncio
import time

import pytest

from orchestrator.core.event_types import AgentMode
from orchestrator.core.interrupt_bus import InterruptBus, OperationAbortedError
from orchestrator.core.state_machine import AgentStateMachine


@pytest.mark.asyncio
async def test_abort_halts_simulated_typing_under_50ms() -> None:
    """Calling abort() must halt an active chunked typing loop in under 50 ms."""
    bus = InterruptBus()
    typed_chunks: list[str] = []
    payload = "This is a long simulated dictation stream that must halt immediately when stop is spoken."
    chunk_size = 4
    abort_called_at: float = 0.0
    loop_exited_at: float = 0.0

    async def simulated_typing() -> None:
        nonlocal loop_exited_at
        gen = bus.generation
        with bus.track_current_task():
            try:
                for idx in range(0, len(payload), chunk_size):
                    if bus.is_aborted(gen):
                        raise OperationAbortedError("aborted_before_chunk")
                    typed_chunks.append(payload[idx : idx + chunk_size])
                    ok = await bus.sleep_interruptible(0.012, expected_generation=gen)
                    if not ok:
                        raise OperationAbortedError("aborted_during_sleep")
            except (OperationAbortedError, asyncio.CancelledError):
                loop_exited_at = time.perf_counter()
                raise

    task = bus.register_task(asyncio.create_task(simulated_typing()))
    await asyncio.sleep(0.035)  # Allow ~2-3 chunks to be typed

    abort_called_at = time.perf_counter()
    propagation_ms = await bus.abort("user_stop")

    with pytest.raises((OperationAbortedError, asyncio.CancelledError)):
        await task

    if loop_exited_at == 0.0:
        loop_exited_at = time.perf_counter()

    halt_latency_ms = (loop_exited_at - abort_called_at) * 1000.0
    typed_text = "".join(typed_chunks)

    assert len(typed_text) > 0, "Should have typed at least one chunk before stop"
    assert len(typed_text) < len(payload), "Should have halted before completing full text"
    assert propagation_ms < 50.0, f"Abort propagation took {propagation_ms:.2f}ms (>= 50ms)"
    assert halt_latency_ms < 50.0, f"Typing loop halted in {halt_latency_ms:.2f}ms (>= 50ms)"
    assert bus.is_aborted() is True


@pytest.mark.asyncio
async def test_interruptible_sleep_wakes_immediately() -> None:
    """Long interruptible sleep wakes in <50ms on abort()."""
    bus = InterruptBus()
    woke_at: float = 0.0

    async def waiter() -> bool:
        nonlocal woke_at
        res = await bus.sleep_interruptible(5.0)
        woke_at = time.perf_counter()
        return res

    task = asyncio.create_task(waiter())
    await asyncio.sleep(0.01)

    t_abort = time.perf_counter()
    await bus.abort("stop_command")
    result = await task
    elapsed_ms = (woke_at - t_abort) * 1000.0

    assert result is False
    assert elapsed_ms < 50.0, f"Waiter woke in {elapsed_ms:.2f}ms (>= 50ms)"


@pytest.mark.asyncio
async def test_cascading_abort_callbacks_and_state_machine() -> None:
    """Abort triggers callbacks and state machine transition to STOPPED in <50ms."""
    bus = InterruptBus()
    sm = AgentStateMachine(AgentMode.DICTATING)
    tts_flushed = False

    async def on_abort(reason: str) -> None:
        nonlocal tts_flushed
        tts_flushed = True
        await sm.to_stopped(reason)

    bus.register_callback(on_abort)
    await sm.to_dictating(target="Mail Body")

    t0 = time.perf_counter()
    await bus.abort("keyword_stop")
    total_ms = (time.perf_counter() - t0) * 1000.0

    assert tts_flushed is True
    assert sm.mode == AgentMode.STOPPED
    assert total_ms < 50.0, f"Cascading abort took {total_ms:.2f}ms"


@pytest.mark.asyncio
async def test_generation_prevents_stale_worker_after_reset() -> None:
    """Workers capturing an old generation remain aborted even after bus.reset()."""
    bus = InterruptBus()
    old_gen = bus.generation
    await bus.abort("stop")
    new_gen = bus.reset()

    assert new_gen > old_gen
    assert bus.is_aborted() is False
    assert bus.is_aborted(expected_generation=old_gen) is True
    assert bus.is_aborted(expected_generation=new_gen) is False

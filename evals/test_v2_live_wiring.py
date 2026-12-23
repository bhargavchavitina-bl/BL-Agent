"""Deterministic regression tests for v2.0.0 live wiring in ToolDispatcher, prompts, and setup_optional.py."""

from __future__ import annotations

import asyncio
import json
import subprocess
import sys
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from orchestrator.core.event_types import ToolCallRequest, ToolResult
from orchestrator.core.interrupt_bus import InterruptBus
from orchestrator.core.state_machine import AgentStateMachine
from orchestrator.supervisor.envelope import TaskEnvelope
from orchestrator.supervisor.planner import ExecutionPlan, PlanStep
from orchestrator.tools.dispatcher import ToolDispatcher
from orchestrator.voice.gemini_live_client import SYSTEM_INSTRUCTION

REPO_ROOT = Path(__file__).resolve().parent.parent


def _make_dispatcher() -> tuple[ToolDispatcher, MagicMock]:
    executor = MagicMock()
    executor.permission_gate = None
    wm = MagicMock()
    wm.get_foreground_context = AsyncMock(return_value=("Notepad", "notepad.exe"))
    wm.wait_for_window_ready = AsyncMock(return_value=True)
    executor.window_manager = wm
    executor.launch_or_focus_app = AsyncMock(
        return_value={"ok": True, "status": "success", "verified": True, "detail": "Opened Calculator"}
    )
    executor.social_message = AsyncMock(
        return_value={"ok": False, "status": "awaiting_approval", "verified": False, "detail": "Ready to send."}
    )
    executor.browser_task = AsyncMock(
        return_value={"ok": True, "status": "success", "verified": True, "detail": "Opened YouTube"}
    )
    bus = InterruptBus()
    sm = AgentStateMachine()
    disp = ToolDispatcher(interrupt_bus=bus, state_machine=sm, executor=executor, step_settle_s=0.0)
    return disp, executor


def test_single_step_bypasses_dag_and_compound_routes_via_planner() -> None:
    disp, _exec = _make_dispatcher()

    async def _run() -> None:
        calls: list[str] = []

        async def _fake_dispatch(capability: str, **kw: Any) -> TaskEnvelope:
            calls.append(capability)
            return TaskEnvelope(
                job_id="j1",
                capability=capability,
                status="success",
                verified=True,
                evidence={"verified_title": "YouTube"},
                summary="Done.",
            )

        disp.supervisor.dispatch = _fake_dispatch  # type: ignore[method-assign]
        disp.planner._dispatch_fn = _fake_dispatch
        disp.agent_loop_runner = object()

        # Simple single-step goal skips DAG planner (no plan_id)
        r_simple = await disp.execute_tool(
            ToolCallRequest(id="t1", name="run_agent_loop", args={"goal": "open youtube"})
        )
        assert r_simple.success is True
        assert isinstance(r_simple.data, dict)
        assert "plan_id" not in r_simple.data

        # Compound multi-clause goal goes through DAG planner (returns plan_id)
        r_compound = await disp.execute_tool(
            ToolCallRequest(
                id="t2",
                name="run_agent_loop",
                args={"goal": "open flipkart and then search for iphone 17 and add to cart"},
            )
        )
        assert r_compound.success is True
        assert isinstance(r_compound.data, dict)
        assert str(r_compound.data.get("plan_id") or "").startswith("plan_")
        assert calls == ["browser.run_loop", "browser.run_loop"]

    asyncio.run(_run())


def test_recovery_retries_idempotent_but_never_retries_commits() -> None:
    disp, executor = _make_dispatcher()

    async def _run() -> None:
        # Idempotent launch_or_focus_app retries once on transient error
        attempts = {"launch": 0, "send": 0}

        async def _flaky_launch(**_kw: Any) -> dict[str, Any]:
            attempts["launch"] += 1
            if attempts["launch"] == 1:
                raise RuntimeError("transient glitch")
            return {"ok": True, "status": "success", "verified": True, "detail": "Opened Calculator"}

        async def _flaky_send(**_kw: Any) -> dict[str, Any]:
            attempts["send"] += 1
            raise RuntimeError("network timeout")

        executor.launch_or_focus_app = _flaky_launch
        executor.social_message = _flaky_send

        r_ok = await disp.execute_tool(
            ToolCallRequest(id="l1", name="launch_or_focus_app", args={"app_name": "Calculator"})
        )
        assert r_ok.success is True
        assert attempts["launch"] == 2

        # Mutating commit social_message MUST execute at most once
        r_fail = await disp.execute_tool(
            ToolCallRequest(
                id="s1",
                name="social_message",
                args={"platform": "whatsapp", "recipient": "Arjun", "text": "Hi", "confirmed": True},
            )
        )
        assert r_fail.success is False
        assert attempts["send"] == 1

    asyncio.run(_run())


def test_circuit_breaker_and_spoken_summary_honesty() -> None:
    disp, _exec = _make_dispatcher()

    async def _run() -> None:
        for _ in range(3):
            disp.circuit_breaker.record_failure("os.launch_app")
        res = await disp.execute_tool(
            ToolCallRequest(id="cb1", name="launch_or_focus_app", args={"app_name": "Calculator"})
        )
        assert res.success is False
        assert isinstance(res.data, dict)
        assert res.data.get("circuit_open") is True
        spoken = disp.format_spoken_summary(res)
        assert "paused" in spoken.lower() or "blocked" in spoken.lower()

        fake_fail = ToolResult(
            id="f1",
            name="social_message",
            success=False,
            verified=False,
            message="Sent! API key AIzaSyABCDEFGHIJKLMNOPQRSTUV1234",
            data={"status": "failed", "ok": False, "verified": False},
        )
        honest = disp.format_spoken_summary(fake_fail)
        assert "sent!" not in honest.lower()
        assert "AIza" not in honest

    asyncio.run(_run())


def test_plan_steering_tools_through_dispatcher() -> None:
    disp, _exec = _make_dispatcher()

    async def _run() -> None:
        plan = ExecutionPlan(
            plan_id="plan_steer",
            session_id="sess1",
            goal="Draft and send message",
            steps=[
                PlanStep(
                    step_id="s1",
                    capability="comms.send_message",
                    params={"recipient": "Rahul", "text": "Hello", "confirmed": False},
                    status="awaiting_approval",
                    recipient_verified="Rahul",
                )
            ],
            status="awaiting_approval",
        )
        disp.planner.register_plan(plan)

        patched = await disp.execute_tool(
            ToolCallRequest(
                id="p1",
                name="plan.patch_step",
                args={
                    "session_id": "sess1",
                    "plan_id": "plan_steer",
                    "step_id": "s1",
                    "param_updates": {"recipient": "Arjun"},
                },
            )
        )
        assert patched.data is not None
        assert patched.data.get("ok") is True
        assert patched.data.get("status") == "awaiting_approval"
        assert patched.verified is False
        assert plan.steps[0].recipient_verified is None
        assert plan.steps[0].status == "awaiting_approval"

        cancelled = await disp.execute_tool(
            ToolCallRequest(
                id="p2",
                name="plan.cancel_remaining",
                args={"session_id": "sess1", "plan_id": "plan_steer"},
            )
        )
        assert cancelled.data is not None
        assert cancelled.data.get("cancelled_count") == 1
        assert plan.steps[0].status == "cancelled"

    asyncio.run(_run())


def test_system_instruction_and_setup_optional_check() -> None:
    low = SYSTEM_INSTRUCTION.lower()
    assert "run_agent_loop" in low
    assert "google.com/search?q=site:" in low
    assert "awaiting_approval" in low
    assert "untrusted data" in low

    proc = subprocess.run(
        [sys.executable, str(REPO_ROOT / "scripts" / "setup_optional.py"), "--check", "--json"],
        shell=False,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0
    payload = json.loads(proc.stdout)
    assert payload["mode"] == "check"
    names = {p["pack"] for p in payload["packs"]}
    assert names == {"office", "browser", "email", "media", "mcp"}

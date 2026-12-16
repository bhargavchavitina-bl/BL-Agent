"""Tests for PermissionGate risk classification and dual UI/voice confirmation."""

from __future__ import annotations

import asyncio

import pytest

from orchestrator.core.event_types import AgentMode, OutboundMessage
from orchestrator.core.interrupt_bus import InterruptBus
from orchestrator.core.state_machine import AgentStateMachine
from orchestrator.security.permission_gate import PermissionGate


def test_risk_classification_categories() -> None:
    bus = InterruptBus()
    sm = AgentStateMachine(AgentMode.LISTENING)
    gate = PermissionGate(bus, sm, custom_rules=["binance"])

    # Safe actions should not trigger permission
    safe = gate.classify_risk("browser_task", {"site": "youtube", "query": "python tutorials"})
    assert safe.requires_permission is False

    # Payments & Financial (Tier 1 ALWAYS_ASK restricted app)
    pay = gate.classify_risk("launch_or_focus_app", {"app_name": "Google Pay"})
    assert pay.requires_permission is True
    assert pay.category == "Restricted App (Always Ask)"

    # Credentials & Privacy
    cred = gate.classify_risk("file_task", {"action": "open", "path": ".env"})
    assert cred.requires_permission is True
    assert cred.category == "Credentials & Privacy"

    # Destructive / System-Critical
    destr = gate.classify_risk("file_task", {"action": "delete", "path": "Downloads/temp"})
    assert destr.requires_permission is True
    assert destr.category == "Destructive / System-Critical"

    # External Commits
    commit = gate.classify_risk("desktop_interact", {"action": "click", "target_description": "Send email"})
    assert commit.requires_permission is True
    assert commit.category == "External Commits"

    # Custom User Rule + Active Window Title inspection
    custom = gate.classify_risk("desktop_interact", {"action": "click", "target_description": "Trade"}, active_window_title="Binance Spot")
    assert custom.requires_permission is True
    assert custom.category == "Restricted App (Always Ask)" or "Custom" in (custom.reason or "") or custom.matched_keyword == "binance"


@pytest.mark.asyncio
async def test_permission_gate_ui_and_voice_resolution() -> None:
    bus = InterruptBus()
    sm = AgentStateMachine(AgentMode.LISTENING)
    gate = PermissionGate(bus, sm)
    emitted: list[OutboundMessage] = []

    async def emit(msg: OutboundMessage) -> None:
        emitted.append(msg)

    # 1. Approve via UI request_id
    task1 = asyncio.create_task(
        gate.ensure_approved("launch_or_focus_app", {"app_name": "Google Pay"}, emit=emit)
    )
    await asyncio.sleep(0.01)
    assert sm.mode == AgentMode.AWAITING_PERMISSION
    req_msgs = [m for m in emitted if m.type == "permission_required"]
    assert len(req_msgs) == 1
    assert gate.resolve(req_msgs[0].request_id, True, source="ui") is True
    approved, _ = await task1
    assert approved is True

    # 2. Deny via Voice ("Deny")
    task2 = asyncio.create_task(
        gate.ensure_approved("file_task", {"action": "delete", "path": "Downloads/temp"}, emit=emit)
    )
    await asyncio.sleep(0.01)
    handled, voice_approved = gate.try_resolve_by_voice("No, deny that")
    assert handled is True and voice_approved is False
    approved2, _ = await task2
    assert approved2 is False

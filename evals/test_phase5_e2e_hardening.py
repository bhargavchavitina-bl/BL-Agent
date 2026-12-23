"""Phase 5 Release-Hardening E2E eval suite: DAG planner, recovery, voice_bridge, and doctor.py."""

from __future__ import annotations

import json
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from orchestrator.supervisor import (
    ArtifactBus,
    AsyncJobQueue,
    CircuitBreaker,
    DAGPlanner,
    ExecutionPlan,
    PlanStep,
    TaskEnvelope,
    execute_with_recovery,
    format_spoken_reply,
    is_retryable_capability,
    select_fallback_engines,
    should_use_dag_planner,
    validate_and_sort_dag,
)


# ---------------------------------------------------------------------------
# 1. 4-step compound DAG workflow with $ref binding
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_01_compound_dag_workflow_with_ref_binding(tmp_path: Path) -> None:
    art_bus = ArtifactBus()
    calls: list[tuple[str, dict[str, Any]]] = []
    out_file = tmp_path / "reel_v2.mp4"
    out_file.write_bytes(b"MP4")

    async def _dispatch(cap: str, **kw: Any) -> TaskEnvelope:
        calls.append((cap, dict(kw)))
        sid = kw.get("session_id", "s1")
        if cap == "media.edit_edl":
            return TaskEnvelope(job_id="j1", capability=cap, status="success", verified=True, evidence={"project_id": "p1"})
        if cap == "media.render_preview":
            art = art_bus.register(sid, "video/mp4", out_file.name, str(out_file), artifact_id="art_reel_1")
            return TaskEnvelope(job_id="j2", capability=cap, status="success", verified=True, artifacts=[{"id": art["id"], "kind": art["kind"], "label": art["label"], "ref": art["ref"]}])
        if cap == "comms.email_draft":
            assert kw["attachments"] == ["art_reel_1"]
            return TaskEnvelope(job_id="j3", capability=cap, status="success", verified=True, evidence={"draft_id": "d1"})
        if cap == "comms.send_message":
            assert kw["attachments"] == ["art_reel_1"]
            return TaskEnvelope(job_id="j4", capability=cap, status="awaiting_approval", verified=False, evidence={"recipient_verified": "Ravi", "message_preview": "Check reel"})
        return TaskEnvelope(job_id="jx", capability=cap, status="failed", verified=False)

    planner = DAGPlanner(dispatch_fn=_dispatch, artifact_bus=art_bus)
    plan = ExecutionPlan(
        plan_id="p-reel",
        session_id="s1",
        goal="trim, render 9:16, email draft to Ravi, send on WhatsApp",
        steps=[
            PlanStep(step_id="s1", capability="media.edit_edl", params={"operations": [{"op": "trim_range", "start": 0, "end": 5}]}),
            PlanStep(step_id="s2", capability="media.render_preview", params={"project_id": "p1"}, depends_on=["s1"]),
            PlanStep(step_id="s3", capability="comms.email_draft", params={"to": "ravi@example.com", "attachments": ["$ref:s2.video/mp4"]}, depends_on=["s2"]),
            PlanStep(step_id="s4", capability="comms.send_message", params={"platform": "whatsapp", "recipient": "Ravi", "attachments": ["$ref:s2.video/mp4"]}, depends_on=["s2"]),
        ],
    )
    done = await planner.execute_plan(plan)
    assert done.status == "awaiting_approval"
    assert [c[0] for c in calls] == ["media.edit_edl", "media.render_preview", "comms.email_draft", "comms.send_message"]


# ---------------------------------------------------------------------------
# 2. DAG cycle rejection & upstream failure blocking
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_02_dag_cycle_rejection_and_upstream_failure_blocking() -> None:
    ok, _, err = validate_and_sort_dag(
        [
            PlanStep(step_id="a", capability="x", depends_on=["b"]),
            PlanStep(step_id="b", capability="y", depends_on=["a"]),
        ]
    )
    assert ok is False and "cycle" in err.lower()

    called: list[str] = []

    async def _fail_first(cap: str, **_kw: Any) -> TaskEnvelope:
        called.append(cap)
        return TaskEnvelope(job_id="j1", capability=cap, status="failed", verified=False, error="boom")

    planner = DAGPlanner(dispatch_fn=_fail_first, artifact_bus=ArtifactBus())
    plan = ExecutionPlan(
        plan_id="p-fail",
        session_id="s1",
        goal="fail upstream",
        steps=[
            PlanStep(step_id="s1", capability="media.render_preview"),
            PlanStep(step_id="s2", capability="comms.send_message", depends_on=["s1"]),
        ],
    )
    done = await planner.execute_plan(plan)
    assert called == ["media.render_preview"]
    assert done.get_step("s2").status == "cancelled"
    assert "upstream_failed:s1" in done.get_step("s2").reason


# ---------------------------------------------------------------------------
# 3. Mid-flight voice steering: resume_pending, patch_step, cancel_remaining
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_03_mid_flight_voice_steering() -> None:
    calls: list[tuple[str, dict[str, Any]]] = []

    async def _dispatch(cap: str, **kw: Any) -> TaskEnvelope:
        calls.append((cap, dict(kw)))
        if cap == "comms.send_message" and not kw.get("confirmed"):
            return TaskEnvelope(job_id="j2", capability=cap, status="awaiting_approval", verified=False, evidence={"recipient_verified": kw.get("recipient")})
        return TaskEnvelope(job_id="j2", capability=cap, status="success", verified=True, evidence={"recipient_verified": kw.get("recipient")})

    jq = AsyncJobQueue()
    planner = DAGPlanner(dispatch_fn=_dispatch, artifact_bus=ArtifactBus(), job_queue=jq)
    plan = ExecutionPlan(
        plan_id="p-steer",
        session_id="s1",
        goal="render and message",
        steps=[
            PlanStep(step_id="s1", capability="media.render_preview"),
            PlanStep(step_id="s2", capability="comms.send_message", params={"platform": "whatsapp", "recipient": "Ravi", "text": "Hi"}, depends_on=["s1"]),
            PlanStep(step_id="s3", capability="comms.email_send", params={"to": "a@b.com"}, depends_on=["s2"]),
        ],
    )
    await planner.execute_plan(plan)
    assert plan.get_step("s2").recipient_verified == "Ravi"

    # Voice correction: switch recipient -> invalidates recipient_verified & resets awaiting_approval
    patched = planner.patch_step("s1", "p-steer", "s2", {"recipient": "Arjun"})
    assert patched is not None and patched.recipient_verified is None and patched.status == "awaiting_approval"

    # Approve step s2 -> runs ONLY s2 (does NOT re-run s1!)
    calls.clear()
    res = await planner.resume_pending("s1", "p-steer", "s2", decision="approve")
    assert res.status == "success" and res.evidence["recipient_verified"] == "Arjun"
    assert [c[0] for c in calls] == ["comms.send_message"]

    # cancel_remaining cancels pending step s3
    cancelled = planner.cancel_remaining("s1", "p-steer")
    assert cancelled == 1 and plan.get_step("s3").status == "cancelled"


# ---------------------------------------------------------------------------
# 4. Fast single-step vs compound routing
# ---------------------------------------------------------------------------
def test_04_fast_single_step_vs_compound_routing() -> None:
    async def _noop(*_a: Any, **_kw: Any) -> TaskEnvelope:
        return TaskEnvelope(job_id="n", capability="x", status="success", verified=True)

    planner = DAGPlanner(dispatch_fn=_noop, artifact_bus=ArtifactBus())
    assert should_use_dag_planner("open youtube") is False
    assert should_use_dag_planner("trim my video and then send it on WhatsApp") is True

    p_yt = planner.plan_sync("open youtube")
    assert len(p_yt.steps) == 1 and p_yt.steps[0].capability == "browser.navigate"
    p_calc = planner.plan_sync("open calculator")
    assert len(p_calc.steps) == 1 and p_calc.steps[0].capability == "os.launch_app"
    p_fk = planner.plan_sync("add iPhone 17 to Flipkart cart")
    assert len(p_fk.steps) == 1 and p_fk.steps[0].capability == "browser.run_loop"


# ---------------------------------------------------------------------------
# 5. Safe retry on idempotent vs non-retryable commit guard
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_05_safe_retry_and_non_retryable_commit_guard() -> None:
    assert is_retryable_capability("media.probe") is True
    assert is_retryable_capability("comms.send_message") is False
    assert is_retryable_capability("comms.email_send") is False

    probe_attempts = {"n": 0}

    async def _flaky_probe() -> TaskEnvelope:
        probe_attempts["n"] += 1
        if probe_attempts["n"] == 1:
            return TaskEnvelope(job_id="p1", capability="media.probe", status="failed", verified=False, error="timeout")
        return TaskEnvelope(job_id="p2", capability="media.probe", status="success", verified=True)

    r_ok = await execute_with_recovery("media.probe", _flaky_probe, max_retries=1, base_backoff_s=0.001)
    assert r_ok.status == "success" and probe_attempts["n"] == 2

    send_attempts = {"n": 0}

    async def _timeout_send() -> TaskEnvelope:
        send_attempts["n"] += 1
        return TaskEnvelope(job_id="s1", capability="comms.send_message", status="failed", verified=False, error="timeout")

    r_send = await execute_with_recovery("comms.send_message", _timeout_send, max_retries=3, base_backoff_s=0.001)
    assert r_send.status == "failed" and send_attempts["n"] == 1  # NEVER retry commits!


# ---------------------------------------------------------------------------
# 6. Fallback cascade & circuit breaker
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_06_fallback_cascade_and_circuit_breaker() -> None:
    # Fallback selection driven by env_caps
    engines_linux = select_fallback_engines("email", {"platform": "linux", "has_pywin32": False})
    assert "outlook_com" not in engines_linux and "webmail_dom" in engines_linux

    async def _primary_fail() -> TaskEnvelope:
        return TaskEnvelope(job_id="e1", capability="comms.email_list", status="failed", verified=False, error="gmail missing")

    async def _webmail_ok() -> TaskEnvelope:
        return TaskEnvelope(job_id="e2", capability="comms.email_list", status="success", verified=True)

    env_fb = await execute_with_recovery(
        "comms.email_list",
        _primary_fail,
        fallback_fns=[("webmail_dom", _webmail_ok)],
        max_retries=0,
    )
    assert env_fb.status == "success"
    assert env_fb.evidence["used_fallback"] is True
    assert env_fb.evidence["fallback_engine"] == "webmail_dom"

    # Circuit breaker opens after 3 consecutive transient failures
    cb = CircuitBreaker(threshold=3, cooldown_s=60.0)
    calls = {"n": 0}

    async def _always_fail() -> TaskEnvelope:
        calls["n"] += 1
        return TaskEnvelope(job_id="c", capability="media.probe", status="failed", verified=False, error="err")

    for _ in range(3):
        await execute_with_recovery("media.probe", _always_fail, breaker=cb, max_retries=0)
    env_open = await execute_with_recovery("media.probe", _always_fail, breaker=cb, max_retries=0)
    assert env_open.status == "blocked"
    assert env_open.evidence["circuit_open"] is True
    assert calls["n"] == 3  # 4th call short-circuited!


# ---------------------------------------------------------------------------
# 7. Truthful voice_bridge replies (no fake completion, zero secrets)
# ---------------------------------------------------------------------------
def test_07_truthful_voice_bridge_replies() -> None:
    s_ok = format_spoken_reply(
        TaskEnvelope(job_id="1", capability="media.export", status="success", verified=True, evidence={"output_path": "C:/out/reel.mp4"})
    )
    assert "reel.mp4" in s_ok

    s_app = format_spoken_reply(
        TaskEnvelope(job_id="2", capability="comms.send_message", status="awaiting_approval", verified=False, evidence={"recipient_verified": "Ravi", "message_preview": "Hi"})
    )
    assert "say yes to proceed or cancel" in s_app.lower()
    assert "sent" not in s_app.lower()

    s_err = format_spoken_reply(
        TaskEnvelope(job_id="3", capability="comms.send_message", status="failed", verified=False, error="400 INVALID_ARGUMENT {'error': {'message': 'AIzaSySECRETKEY1234567890'}}")
    )
    assert "AIzaSySECRETKEY" not in s_err
    assert "400 INVALID_ARGUMENT" not in s_err


# ---------------------------------------------------------------------------
# 8. scripts/doctor.py --json --smoke portability & no hardcoded paths
# ---------------------------------------------------------------------------
def test_08_doctor_cli_json_smoke_and_no_hardcoded_paths() -> None:
    repo_root = Path(__file__).resolve().parent.parent
    proc = subprocess.run(
        [sys.executable, str(repo_root / "scripts" / "doctor.py"), "--json", "--smoke"],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    data = json.loads(proc.stdout)
    assert data["smoke"]["ok"] is True
    assert all(data["smoke"]["checks"].values())
    assert "python_executable" in data and "capabilities" in data

    for rel in (
        "orchestrator/supervisor/planner.py",
        "orchestrator/supervisor/recovery.py",
        "orchestrator/supervisor/voice_bridge.py",
        "scripts/doctor.py",
    ):
        txt = (repo_root / rel).read_text(encoding="utf-8")
        for pat in (r"C:\\Users\\", r"\bbharg\b", r"C:\\Python314"):
            assert not re.search(pat, txt, re.IGNORECASE), f"{rel} matched {pat}"

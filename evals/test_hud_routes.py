"""Deterministic FastAPI TestClient evals for session-scoped /api/hud/* routes."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from fastapi import FastAPI
from fastapi.testclient import TestClient

from orchestrator.supervisor import ArtifactBus, Supervisor
from orchestrator.supervisor.hud_routes import create_hud_router


def _make_client(tmp_path: Path, *, gmail_service: Any = None) -> tuple[TestClient, Supervisor]:
    art_bus = ArtifactBus()
    sup = Supervisor(
        artifact_bus=art_bus,
        workspace_dir=tmp_path / "ws",
        scheduler_db_path=tmp_path / "sched.db",
        telemetry_path=tmp_path / "tel.jsonl",
        mcp_config_path=tmp_path / "no_mcp.json",
        log_startup=False,
    )
    if gmail_service is not None:
        sup.comms_pack.email_engine._gmail_service = gmail_service
    app = FastAPI()
    app.include_router(create_hud_router(sup, extra_allowed_roots=[tmp_path]))
    return TestClient(app), sup


def test_01_hud_state_sanitized_and_session_scoped(tmp_path: Path) -> None:
    client, sup = _make_client(tmp_path)
    # Missing session_id rejected with 401
    assert client.get("/api/hud/state").status_code == 401

    vid = tmp_path / "clip.mp4"
    vid.write_bytes(b"MP4")
    sup.artifact_bus.register("s-a", "video/mp4", "clip.mp4", str(vid), artifact_id="art_a1")
    sup.artifact_bus.register("s-b", "video/mp4", "other.mp4", str(vid), artifact_id="art_b1")
    sup.telemetry.record(pack="media_pack", capability="media.probe", status="success", verified=True, duration_ms=12.0)

    r_a = client.get("/api/hud/state", headers={"x-session-id": "s-a"})
    assert r_a.status_code == 200
    body = r_a.json()
    art_ids = [a["id"] for a in body["artifacts"]]
    assert art_ids == ["art_a1"]
    assert "art_b1" not in str(body)
    assert body["telemetry"]["total_calls"] == 1


def test_02_artifact_preview_isolation_nosniff_and_secret_block(tmp_path: Path) -> None:
    client, sup = _make_client(tmp_path)
    vid = tmp_path / "safe.mp4"
    vid.write_bytes(b"VIDEO_BYTES")
    env_file = tmp_path / ".env"
    env_file.write_text("SECRET=1", encoding="utf-8")

    sup.artifact_bus.register("s-1", "video/mp4", "safe.mp4", str(vid), artifact_id="art_vid")
    sup.artifact_bus.register("s-1", "text/plain", ".env", str(env_file), artifact_id="art_env")

    ok = client.get("/api/hud/artifacts/art_vid/preview", headers={"x-session-id": "s-1"})
    assert ok.status_code == 200
    assert ok.headers.get("x-content-type-options") == "nosniff"
    assert ok.content == b"VIDEO_BYTES"

    # Cross-session blocked (404)
    cross = client.get("/api/hud/artifacts/art_vid/preview", headers={"x-session-id": "s-2"})
    assert cross.status_code == 404

    # Sensitive file blocked (403)
    sec = client.get("/api/hud/artifacts/art_env/preview", headers={"x-session-id": "s-1"})
    assert sec.status_code == 403


def test_03_job_cancel_session_ownership(tmp_path: Path) -> None:
    import asyncio

    client, sup = _make_client(tmp_path)
    sup.job_queue._jobs["job-s1"] = sup.job_queue._jobs.get("job-s1") or type(
        "J",
        (),
        {
            "job_id": "job-s1",
            "session_id": "s-1",
            "capability": "media.export",
            "status": "running",
            "percent": 10.0,
            "message": "Rendering",
            "error": None,
            "created_at": 1.0,
            "updated_at": 1.0,
            "to_dict": lambda self: {
                "job_id": self.job_id,
                "session_id": self.session_id,
                "capability": self.capability,
                "status": self.status,
                "percent": self.percent,
                "message": self.message,
                "error": self.error,
                "created_at": self.created_at,
                "updated_at": self.updated_at,
            },
        },
    )()

    # Another session cannot cancel s-1's job
    r_other = client.post("/api/hud/jobs/job-s1/cancel", headers={"x-session-id": "s-2"})
    assert r_other.status_code == 404

    r_ok = client.post("/api/hud/jobs/job-s1/cancel", headers={"x-session-id": "s-1"})
    assert r_ok.status_code == 200
    assert r_ok.json()["status"] == "cancelled"
    assert asyncio.iscoroutinefunction(sup.close)


def test_04_approval_decision_and_replay_protection(tmp_path: Path) -> None:
    class _FakeExec:
        def __init__(self, res: Any) -> None:
            self._res = res

        def execute(self) -> Any:
            return self._res

    class _FakeGmail:
        def users(self) -> Any:
            return self

        def messages(self) -> Any:
            class _M:
                def send(_s, body: dict[str, Any], **_kw: Any) -> _FakeExec:
                    return _FakeExec({"id": "msg-ok-1", "threadId": "th-1"})

            return _M()

    client, sup = _make_client(tmp_path, gmail_service=_FakeGmail())
    draft = sup.comms_pack.draft_store.save(
        session_id="s-1",
        channel="email",
        recipient="bob@example.com",
        subject="Hi",
        body="Hello Bob",
    )

    # Cancel clears draft and blocks replay (409)
    r_cancel = client.post(
        f"/api/hud/approvals/{draft.draft_id}/decision",
        headers={"x-session-id": "s-1"},
        json={"decision": "cancel"},
    )
    assert r_cancel.status_code == 200
    assert r_cancel.json()["status"] == "cancelled"

    r_replay = client.post(
        f"/api/hud/approvals/{draft.draft_id}/decision",
        headers={"x-session-id": "s-1"},
        json={"decision": "approve"},
    )
    assert r_replay.status_code == 409

    # Approve routes through verified email handler
    d2 = sup.comms_pack.draft_store.save(
        session_id="s-1",
        channel="email",
        recipient="bob@example.com",
        subject="Go",
        body="Ready",
    )
    r_ok = client.post(
        f"/api/hud/approvals/{d2.draft_id}/decision",
        headers={"x-session-id": "s-1"},
        json={"decision": "approve"},
    )
    assert r_ok.status_code == 200
    assert r_ok.json()["status"] == "success"
    assert r_ok.json()["verified"] is True


def test_05_schedule_action_session_scoped(tmp_path: Path) -> None:
    client, sup = _make_client(tmp_path)
    task = sup.scheduler.create(
        session_id="s-1",
        label="Daily status",
        capability="supervisor.capabilities",
        trigger_type="interval",
        interval_sec=60,
    )
    tid = task["task_id"]

    # Another session gets 404
    assert (
        client.post(
            f"/api/hud/schedules/{tid}/action",
            headers={"x-session-id": "s-2"},
            json={"action": "pause"},
        ).status_code
        == 404
    )

    assert (
        client.post(
            f"/api/hud/schedules/{tid}/action",
            headers={"x-session-id": "s-1"},
            json={"action": "pause"},
        ).status_code
        == 200
    )
    assert (
        client.post(
            f"/api/hud/schedules/{tid}/action",
            headers={"x-session-id": "s-1"},
            json={"action": "resume"},
        ).status_code
        == 200
    )
    assert (
        client.post(
            f"/api/hud/schedules/{tid}/action",
            headers={"x-session-id": "s-1"},
            json={"action": "cancel"},
        ).status_code
        == 200
    )

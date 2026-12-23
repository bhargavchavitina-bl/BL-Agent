"""Session-scoped FastAPI router exposing sanitized Supervisor state, previews, and approvals."""

from __future__ import annotations

import mimetypes
import re
from pathlib import Path
from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import FileResponse
from pydantic import BaseModel

from orchestrator.packs.comms_pack.attachments import is_sensitive_attachment_path
from orchestrator.supervisor.env_caps import get_app_data_dir, get_workspace_dir

_SAFE_SESSION_RE = re.compile(r"^[A-Za-z0-9._-]{1,80}$")
_PREVIEWABLE_PREFIXES = ("video/", "audio/", "image/")
_PREVIEWABLE_TEXT_EXTS = {".srt", ".vtt", ".csv", ".txt", ".json", ".md"}


class ApprovalDecisionBody(BaseModel):
    decision: Literal["approve", "cancel"]


class ScheduleActionBody(BaseModel):
    action: Literal["pause", "resume", "cancel"]


def _approved_artifact_roots() -> list[Path]:
    home = Path.home()
    return [
        get_workspace_dir().resolve(),
        get_app_data_dir().resolve(),
        (home / "Videos").resolve(),
        (home / "Downloads").resolve(),
        (home / "Desktop").resolve(),
        (home / "Pictures").resolve(),
        (home / "Documents").resolve(),
        (home / "Music").resolve(),
    ]


def _is_within_allowed_roots(resolved: Path, extra_roots: list[Path] | None = None) -> bool:
    roots = list(_approved_artifact_roots())
    if extra_roots:
        roots.extend(r.resolve() for r in extra_roots)
    for root in roots:
        try:
            resolved.relative_to(root)
            return True
        except ValueError:
            continue
    return False


def _default_session_id(
    request: Request,
    session_id: str | None = Query(default=None),
) -> str:
    sid = str(
        request.headers.get("x-session-id")
        or session_id
        or ""
    ).strip()
    if not sid or not _SAFE_SESSION_RE.match(sid):
        raise HTTPException(status_code=401, detail="Valid session_id required.")
    return sid


def create_hud_router(
    supervisor: Any,
    *,
    extra_allowed_roots: list[Path] | None = None,
    session_dependency: Any = None,
) -> APIRouter:
    """Create session-scoped /api/hud/* router backed by Supervisor."""
    router = APIRouter(prefix="/api/hud", tags=["hud"])
    dep = session_dependency or _default_session_id
    decided_drafts: set[str] = set()

    @router.get("/state")
    async def get_hud_state(sid: str = Depends(dep)) -> dict[str, Any]:
        # Pending approvals from PendingDraftStore (session-scoped)
        pending_items: list[dict[str, Any]] = []
        draft_store = getattr(getattr(supervisor, "comms_pack", None), "draft_store", None)
        if draft_store is not None:
            draft_store._prune(sid)
            for draft in (draft_store._by_session.get(sid) or {}).values():
                pending_items.append(
                    {
                        "id": draft.draft_id,
                        "source": "draft",
                        "channel": draft.channel,
                        "recipient_verified": draft.recipient_verified or draft.recipient,
                        "subject": draft.subject,
                        "body_preview": draft.body[:280],
                        "attachments": [
                            {"filename": a.get("filename", ""), "size_bytes": a.get("size_bytes", 0)}
                            for a in draft.attachments
                        ],
                        "expires_at": draft.expires_at,
                    }
                )

        # Paused awaiting_approval scheduled tasks (session-scoped)
        schedules = supervisor.scheduler.list_tasks(sid)
        for task in schedules:
            if task.get("status") == "awaiting_approval":
                pending_items.append(
                    {
                        "id": str(task["task_id"]),
                        "source": "scheduler",
                        "channel": str(task.get("capability") or "scheduler"),
                        "recipient_verified": str(task.get("label") or ""),
                        "subject": str(task.get("label") or ""),
                        "body_preview": str(task.get("last_result_summary") or "Awaiting approval"),
                        "attachments": [],
                        "expires_at": None,
                    }
                )

        # Artifacts strictly for this session (never cross-session)
        art_bucket = getattr(supervisor.artifact_bus, "_store", {}).get(sid) or {}
        artifacts = [
            {
                "id": rec.id,
                "kind": rec.kind,
                "label": rec.label,
                "metadata": dict(rec.metadata),
                "created_at": rec.created_at,
                "preview_url": f"/api/hud/artifacts/{rec.id}/preview",
            }
            for rec in art_bucket.values()
        ]

        # Sanitized MCP server list (zero secrets)
        mcp_servers = supervisor.mcp_pack.bridge.list_servers() if hasattr(supervisor, "mcp_pack") else []

        return {
            "session_id": sid,
            "capabilities": {
                "platform": supervisor.capabilities.get("platform"),
                "default_browser": supervisor.capabilities.get("default_browser"),
                "cdp_detected": bool(supervisor.cdp_detected),
                "has_playwright": bool(supervisor.capabilities.get("has_playwright")),
                "has_ffmpeg": bool(supervisor.capabilities.get("has_ffmpeg")),
                "has_faster_whisper": bool(supervisor.capabilities.get("has_faster_whisper")),
                "packs": supervisor.router.list_packs(),
                "mcp_server_count": len(mcp_servers),
            },
            "jobs": supervisor.job_queue.list_jobs(sid),
            "pending_approvals": pending_items,
            "artifacts": artifacts,
            "schedules": schedules,
            "telemetry": supervisor.telemetry.get_summary(window_hours=24.0),
            "mcp_servers": mcp_servers,
        }

    @router.get("/artifacts/{artifact_id}/preview")
    async def preview_artifact(artifact_id: str, sid: str = Depends(dep)) -> FileResponse:
        art = supervisor.artifact_bus.get(sid, artifact_id)
        if art is None:
            raise HTTPException(status_code=404, detail="Artifact not found.")

        raw_ref = str(art.get("ref") or "").strip()
        if not raw_ref:
            raise HTTPException(status_code=404, detail="Artifact has no file reference.")
        if ".." in Path(raw_ref).parts or is_sensitive_attachment_path(raw_ref):
            raise HTTPException(status_code=403, detail="Refused to serve sensitive or traversed path.")

        resolved = Path(raw_ref).resolve()
        if is_sensitive_attachment_path(resolved) or not _is_within_allowed_roots(resolved, extra_allowed_roots):
            raise HTTPException(status_code=403, detail="Artifact path is outside approved roots.")
        if not resolved.is_file():
            raise HTTPException(status_code=404, detail="Artifact file missing on disk.")

        mime, _ = mimetypes.guess_type(str(resolved))
        media_type = mime or "application/octet-stream"
        is_previewable = media_type.startswith(_PREVIEWABLE_PREFIXES) or resolved.suffix.lower() in _PREVIEWABLE_TEXT_EXTS
        headers = {"X-Content-Type-Options": "nosniff"}
        if not is_previewable:
            headers["Content-Disposition"] = f'attachment; filename="{resolved.name}"'
        return FileResponse(str(resolved), media_type=media_type, headers=headers)

    @router.post("/jobs/{job_id}/cancel")
    async def cancel_job(job_id: str, sid: str = Depends(dep)) -> dict[str, Any]:
        rec = supervisor.job_queue.get_status(job_id)
        if rec is None or rec.get("session_id") != sid:
            raise HTTPException(status_code=404, detail="Job not found for this session.")
        ok = supervisor.job_queue.cancel(job_id)
        return {"ok": ok, "job_id": job_id, "status": "cancelled" if ok else rec.get("status")}

    @router.post("/approvals/{draft_id}/decision")
    async def decide_approval(
        draft_id: str,
        body: ApprovalDecisionBody,
        sid: str = Depends(dep),
    ) -> dict[str, Any]:
        if draft_id in decided_drafts:
            raise HTTPException(status_code=409, detail="Approval draft already decided.")

        draft_store = getattr(getattr(supervisor, "comms_pack", None), "draft_store", None)
        draft = draft_store.get(sid, draft_id=draft_id) if draft_store is not None else None
        if draft is None:
            raise HTTPException(status_code=404, detail="Approval draft not found or expired.")

        cap = "comms.confirm_pending" if body.decision == "approve" else "comms.cancel_pending"
        env = await supervisor.dispatch(cap, session_id=sid, draft_id=draft_id)
        decided_drafts.add(draft_id)
        return env.to_dict()

    @router.post("/schedules/{task_id}/action")
    async def schedule_action(
        task_id: str,
        body: ScheduleActionBody,
        sid: str = Depends(dep),
    ) -> dict[str, Any]:
        act = body.action
        if act == "pause":
            ok = supervisor.scheduler.pause(sid, task_id)
        elif act == "resume":
            ok = supervisor.scheduler.resume(sid, task_id)
        else:
            ok = supervisor.scheduler.cancel(sid, task_id)
        if not ok:
            raise HTTPException(status_code=404, detail="Scheduled task not found for this session.")
        return {"ok": True, "task_id": task_id, "action": act}

    return router

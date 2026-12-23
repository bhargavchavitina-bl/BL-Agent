"""3-tier portable Email Engine: Gmail API OAuth -> Outlook Desktop COM -> Webmail DOM."""

from __future__ import annotations

import base64
import email.message
import logging
import os
import sys
from pathlib import Path
from typing import Any

from orchestrator.packs.browser_pack.cdp_discovery import ManagedBrowserSession
from orchestrator.packs.comms_pack.attachments import resolve_attachments
from orchestrator.packs.comms_pack.draft_store import PendingDraftStore
from orchestrator.supervisor.artifact_bus import ArtifactBus
from orchestrator.supervisor.env_caps import format_install_hint, get_app_data_dir
from orchestrator.supervisor.envelope import TaskEnvelope
from orchestrator.supervisor.verifier import Verifier

logger = logging.getLogger(__name__)

KEYRING_SERVICE = "bl-agent-gmail"


def wrap_untrusted_email(subject: str, sender: str, body: str) -> dict[str, Any]:
    """Wrap email fields strictly as untrusted data (prompt-injection defense)."""
    return {
        "untrusted_email_data": True,
        "from": str(sender or ""),
        "subject": str(subject or ""),
        "body": str(body or ""),
    }


def _gmail_credentials_path() -> Path:
    env_p = os.environ.get("GMAIL_CREDENTIALS_PATH", "").strip()
    if env_p:
        return Path(env_p).expanduser()
    return get_app_data_dir() / "credentials" / "gmail_client.json"


def _gmail_token_fallback_path() -> Path:
    return get_app_data_dir() / "credentials" / "gmail_token.json"


def _build_mime_message(
    *,
    to: str,
    subject: str,
    body: str,
    cc: str = "",
    bcc: str = "",
    in_reply_to: str = "",
    references: str = "",
    attachments: list[dict[str, Any]] | None = None,
) -> email.message.EmailMessage:
    msg = email.message.EmailMessage()
    msg["To"] = to
    if cc:
        msg["Cc"] = cc
    if bcc:
        msg["Bcc"] = bcc
    msg["Subject"] = subject
    if in_reply_to:
        msg["In-Reply-To"] = in_reply_to
    if references:
        msg["References"] = references
    msg.set_content(body)
    for att in attachments or []:
        p = Path(str(att["path"]))
        mime = str(att.get("mime_type") or "application/octet-stream")
        maintype, subtype = mime.split("/", 1) if "/" in mime else ("application", "octet-stream")
        msg.add_attachment(
            p.read_bytes(),
            maintype=maintype,
            subtype=subtype,
            filename=str(att.get("filename") or p.name),
        )
    return msg


class EmailEngine:
    """Portable 3-tier email engine with strict Tier 2 send/reply confirmation gate."""

    def __init__(
        self,
        *,
        artifact_bus: ArtifactBus | None = None,
        draft_store: PendingDraftStore | None = None,
        managed_browser: ManagedBrowserSession | None = None,
        gmail_service: Any = None,
        outlook_app: Any = None,
        webmail_page: Any = None,
    ) -> None:
        self.artifact_bus = artifact_bus
        self.draft_store = draft_store or PendingDraftStore()
        self.managed_browser = managed_browser
        self._gmail_service = gmail_service
        self._outlook_app = outlook_app
        self._webmail_page = webmail_page

    def _get_gmail_service(self) -> tuple[Any | None, str]:
        if self._gmail_service is not None:
            return self._gmail_service, ""
        try:
            import googleapiclient.discovery  # type: ignore[import-not-found]  # noqa: F401
        except ImportError:
            return None, f"Optional Gmail library missing. Install with: {format_install_hint('google-api-python-client google-auth-oauthlib')}"
        creds_path = _gmail_credentials_path()
        if not creds_path.is_file():
            return None, f"Gmail OAuth credentials not found at {creds_path} (or set GMAIL_CREDENTIALS_PATH)."
        try:
            # Prefer OS keyring for token storage (never expose tokens in evidence/logs)
            token_json = ""
            try:
                import keyring  # type: ignore[import-not-found]

                token_json = str(keyring.get_password(KEYRING_SERVICE, "oauth_token") or "")
            except Exception:
                token_json = ""
            if not token_json:
                fb = _gmail_token_fallback_path()
                if fb.is_file():
                    token_json = fb.read_text(encoding="utf-8")
            if not token_json:
                return None, "Gmail OAuth token not yet authorized; sign in via OAuth or Webmail fallback."
            import json
            from google.oauth2.credentials import Credentials  # type: ignore[import-not-found]
            from googleapiclient.discovery import build  # type: ignore[import-not-found]

            creds = Credentials.from_authorized_user_info(json.loads(token_json))
            return build("gmail", "v1", credentials=creds), ""
        except Exception as exc:
            return None, Verifier.sanitize_error(exc)

    def _get_outlook_app(self) -> tuple[Any | None, str]:
        if self._outlook_app is not None:
            return self._outlook_app, ""
        if sys.platform != "win32":
            return None, f"Outlook COM is only available on Windows (current: {sys.platform})."
        try:
            import win32com.client  # type: ignore[import-not-found]

            app = win32com.client.Dispatch("Outlook.Application")
            return app, ""
        except Exception as exc:
            return None, Verifier.sanitize_error(exc)

    async def list_emails(
        self,
        *,
        job_id: str,
        query: str = "is:unread",
        max_results: int = 10,
        session_id: str = "default",
    ) -> TaskEnvelope:
        svc, err = self._get_gmail_service()
        if svc is not None:
            try:
                res = svc.users().messages().list(userId="me", q=query, maxResults=int(max_results)).execute()
                msgs = list((res or {}).get("messages") or [])
                items: list[dict[str, Any]] = []
                for m in msgs[: int(max_results)]:
                    mid = str(m.get("id") or "")
                    full = svc.users().messages().get(userId="me", id=mid, format="metadata", metadataHeaders=["From", "Subject", "Date"]).execute()
                    hdrs = {h.get("name", ""): h.get("value", "") for h in (full.get("payload", {}).get("headers") or [])}
                    items.append(
                        {
                            "id": mid,
                            "thread_id": str(full.get("threadId") or ""),
                            "from": str(hdrs.get("From") or ""),
                            "subject": str(hdrs.get("Subject") or ""),
                            "date": str(hdrs.get("Date") or ""),
                            "snippet": str(full.get("snippet") or ""),
                            "untrusted_email_data": True,
                        }
                    )
                env = TaskEnvelope(
                    job_id=job_id,
                    capability="comms.email_list",
                    status="success",
                    verified=True,
                    evidence={"provider": "gmail_api", "query": query, "count": len(items), "messages": items},
                    summary=f"Found {len(items)} email(s) matching '{query}'.",
                )
                return env
            except Exception as exc:
                return TaskEnvelope(
                    job_id=job_id,
                    capability="comms.email_list",
                    status="failed",
                    verified=False,
                    error=Verifier.sanitize_error(exc),
                    summary=Verifier.sanitize_error(exc),
                )

        # Tier 3 Webmail login check if page supplied
        if self._webmail_page is not None:
            cur_url = str(getattr(self._webmail_page, "url", "") or "").lower()
            if "accounts.google.com" in cur_url or "login" in cur_url:
                return TaskEnvelope(
                    job_id=job_id,
                    capability="comms.email_list",
                    status="awaiting_user",
                    verified=False,
                    evidence={"provider": "webmail_dom"},
                    summary="Please sign in to Gmail inside the managed browser window, then say 'done, continue'.",
                )

        return TaskEnvelope(
            job_id=job_id,
            capability="comms.email_list",
            status="blocked",
            verified=False,
            error=err or "No email provider configured (Gmail API / Outlook / Webmail).",
            summary=err or "Email provider unavailable.",
        )

    async def read_email(
        self,
        *,
        job_id: str,
        message_id: str,
        session_id: str = "default",
    ) -> TaskEnvelope:
        svc, err = self._get_gmail_service()
        if svc is None:
            return TaskEnvelope(
                job_id=job_id,
                capability="comms.email_read",
                status="blocked",
                verified=False,
                error=err,
                summary=err,
            )
        try:
            full = svc.users().messages().get(userId="me", id=message_id, format="full").execute()
            hdrs = {h.get("name", ""): h.get("value", "") for h in (full.get("payload", {}).get("headers") or [])}
            snippet = str(full.get("snippet") or "")
            raw_body = str(full.get("body_text") or snippet)
            safe_data = wrap_untrusted_email(hdrs.get("Subject", ""), hdrs.get("From", ""), raw_body)
            env = TaskEnvelope(
                job_id=job_id,
                capability="comms.email_read",
                status="success",
                verified=True,
                evidence={
                    "provider": "gmail_api",
                    "message_id": message_id,
                    "thread_id": str(full.get("threadId") or ""),
                    **safe_data,
                },
                summary=f"Email from {safe_data['from']}: '{safe_data['subject']}' (quoted untrusted content).",
            )
            if session_id and self.artifact_bus:
                art = self.artifact_bus.register(
                    session_id,
                    "email_summary",
                    safe_data["subject"] or message_id,
                    message_id,
                    metadata={"from": safe_data["from"], "untrusted": True},
                )
                env.artifacts.append({"id": art["id"], "kind": art["kind"], "label": art["label"], "ref": art["ref"]})
            return env
        except Exception as exc:
            safe = Verifier.sanitize_error(exc)
            return TaskEnvelope(
                job_id=job_id,
                capability="comms.email_read",
                status="failed",
                verified=False,
                error=safe,
                summary=safe,
            )

    async def create_draft(
        self,
        *,
        job_id: str,
        to: str,
        subject: str,
        body: str,
        cc: str = "",
        bcc: str = "",
        attachments: list[str] | None = None,
        thread_id: str = "",
        session_id: str = "default",
    ) -> TaskEnvelope:
        att_status, resolved_atts, att_err = resolve_attachments(
            attachments,
            session_id=session_id,
            artifact_bus=self.artifact_bus,
        )
        if att_status != "ok":
            return TaskEnvelope(
                job_id=job_id,
                capability="comms.email_draft",
                status=att_status,  # type: ignore[arg-type]
                verified=False,
                error=att_err,
                summary=att_err,
            )

        svc, err = self._get_gmail_service()
        if svc is not None:
            try:
                mime_msg = _build_mime_message(
                    to=to,
                    subject=subject,
                    body=body,
                    cc=cc,
                    bcc=bcc,
                    attachments=resolved_atts,
                )
                raw_b64 = base64.urlsafe_b64encode(mime_msg.as_bytes()).decode("ascii")
                payload: dict[str, Any] = {"message": {"raw": raw_b64}}
                if thread_id:
                    payload["message"]["threadId"] = thread_id
                created = svc.users().drafts().create(userId="me", body=payload).execute()
                draft_id = str((created or {}).get("id") or "")
                env = TaskEnvelope(
                    job_id=job_id,
                    capability="comms.email_draft",
                    status="success" if draft_id else "partial",
                    verified=bool(draft_id),
                    evidence={
                        "provider": "gmail_api",
                        "draft_id": draft_id,
                        "to": to,
                        "subject": subject,
                        "attachments": [a["filename"] for a in resolved_atts],
                    },
                    summary=f"Created Gmail draft '{subject}' to {to}.",
                )
                if draft_id and session_id and self.artifact_bus:
                    art = self.artifact_bus.register(
                        session_id,
                        "email_draft",
                        subject or to,
                        draft_id,
                        metadata={"to": to},
                    )
                    env.artifacts.append({"id": art["id"], "kind": art["kind"], "label": art["label"], "ref": art["ref"]})
                return env
            except Exception as exc:
                safe = Verifier.sanitize_error(exc)
                return TaskEnvelope(
                    job_id=job_id,
                    capability="comms.email_draft",
                    status="failed",
                    verified=False,
                    error=safe,
                    summary=safe,
                )

        # Tier 2: Outlook COM draft
        ol_app, _ol_err = self._get_outlook_app()
        if ol_app is not None:
            try:
                mail = ol_app.CreateItem(0)
                mail.To = to
                mail.Subject = subject
                mail.Body = body
                for att in resolved_atts:
                    mail.Attachments.Add(str(att["path"]))
                mail.Save()
                return TaskEnvelope(
                    job_id=job_id,
                    capability="comms.email_draft",
                    status="success",
                    verified=True,
                    evidence={"provider": "outlook_com", "to": to, "subject": subject},
                    summary=f"Saved Outlook draft '{subject}' to {to}.",
                )
            except Exception as exc:
                safe = Verifier.sanitize_error(exc)
                return TaskEnvelope(job_id=job_id, capability="comms.email_draft", status="failed", verified=False, error=safe, summary=safe)

        return TaskEnvelope(
            job_id=job_id,
            capability="comms.email_draft",
            status="blocked",
            verified=False,
            error=err,
            summary=err,
        )

    async def send_email(
        self,
        *,
        job_id: str,
        to: str,
        subject: str,
        body: str,
        cc: str = "",
        bcc: str = "",
        attachments: list[str] | None = None,
        thread_id: str = "",
        in_reply_to: str = "",
        references: str = "",
        confirmed: bool = False,
        session_id: str = "default",
        capability: str = "comms.email_send",
    ) -> TaskEnvelope:
        att_status, resolved_atts, att_err = resolve_attachments(
            attachments,
            session_id=session_id,
            artifact_bus=self.artifact_bus,
        )
        if att_status != "ok":
            return TaskEnvelope(
                job_id=job_id,
                capability=capability,
                status=att_status,  # type: ignore[arg-type]
                verified=False,
                error=att_err,
                summary=att_err,
            )

        # Tier 2 SAFETY GATE: NEVER send or reply without explicit user confirmation!
        if not confirmed:
            draft = self.draft_store.save(
                session_id=session_id,
                channel="email",
                recipient=to,
                recipient_verified=to,
                subject=subject,
                body=body,
                attachments=resolved_atts,
                engine="gmail_api" if self._gmail_service is not None else "outlook_com",
                thread_id=thread_id,
            )
            att_names = [a["filename"] for a in resolved_atts]
            return TaskEnvelope(
                job_id=job_id,
                capability=capability,
                status="awaiting_approval",
                verified=False,
                evidence={
                    "draft_id": draft.draft_id,
                    "to": to,
                    "cc": cc,
                    "bcc": bcc,
                    "subject": subject,
                    "body_preview": body[:200],
                    "attachments": att_names,
                    "thread_id": thread_id,
                },
                summary=(
                    f"Ready to send email '{subject}' to {to}"
                    + (f" with {len(att_names)} attachment(s): {', '.join(att_names)}" if att_names else "")
                    + ". Say yes to send or cancel."
                ),
            )

        # Tier 1: Gmail API
        svc, err = self._get_gmail_service()
        if svc is not None:
            try:
                mime_msg = _build_mime_message(
                    to=to,
                    subject=subject,
                    body=body,
                    cc=cc,
                    bcc=bcc,
                    in_reply_to=in_reply_to,
                    references=references,
                    attachments=resolved_atts,
                )
                raw_b64 = base64.urlsafe_b64encode(mime_msg.as_bytes()).decode("ascii")
                payload: dict[str, Any] = {"raw": raw_b64}
                if thread_id:
                    payload["threadId"] = thread_id
                sent = svc.users().messages().send(userId="me", body=payload).execute()
                sent_id = str((sent or {}).get("id") or "")
                sent_thread = str((sent or {}).get("threadId") or thread_id)
                self.draft_store.pop(session_id)
                return TaskEnvelope(
                    job_id=job_id,
                    capability=capability,
                    status="success" if sent_id else "partial",
                    verified=bool(sent_id),
                    evidence={
                        "provider": "gmail_api",
                        "sent_message_id": sent_id,
                        "thread_id": sent_thread,
                        "to": to,
                        "subject": subject,
                        "sent_verified": bool(sent_id),
                    },
                    summary=f"Sent email '{subject}' to {to} (ID: {sent_id})." if sent_id else "Send triggered, but no sent ID returned.",
                )
            except Exception as exc:
                safe = Verifier.sanitize_error(exc)
                return TaskEnvelope(job_id=job_id, capability=capability, status="failed", verified=False, error=safe, summary=safe)

        # Tier 2: Outlook COM
        ol_app, _ol_err = self._get_outlook_app()
        if ol_app is not None:
            try:
                mail = ol_app.CreateItem(0)
                mail.To = to
                mail.Subject = subject
                mail.Body = body
                for att in resolved_atts:
                    mail.Attachments.Add(str(att["path"]))
                mail.Send()
                self.draft_store.pop(session_id)
                return TaskEnvelope(
                    job_id=job_id,
                    capability=capability,
                    status="success",
                    verified=True,
                    evidence={"provider": "outlook_com", "to": to, "subject": subject, "sent_verified": True},
                    summary=f"Sent email '{subject}' to {to} via Outlook.",
                )
            except Exception as exc:
                safe = Verifier.sanitize_error(exc)
                return TaskEnvelope(job_id=job_id, capability=capability, status="failed", verified=False, error=safe, summary=safe)

        # Tier 3: Webmail login check
        if self._webmail_page is not None:
            cur_url = str(getattr(self._webmail_page, "url", "") or "").lower()
            if "accounts.google.com" in cur_url or "login" in cur_url:
                return TaskEnvelope(
                    job_id=job_id,
                    capability=capability,
                    status="awaiting_user",
                    verified=False,
                    evidence={"provider": "webmail_dom"},
                    summary="Please sign in to Gmail inside the managed browser window, then say 'done, continue'.",
                )

        return TaskEnvelope(
            job_id=job_id,
            capability=capability,
            status="blocked",
            verified=False,
            error=err,
            summary=err,
        )

"""Phase 2 CommsPack registering email.* and unified social messaging comms.* capabilities."""

from __future__ import annotations

from typing import Any

from orchestrator.packs.browser_pack.cdp_discovery import ManagedBrowserSession
from orchestrator.packs.comms_pack.draft_store import PendingDraftStore
from orchestrator.packs.comms_pack.email_engine import EmailEngine
from orchestrator.packs.comms_pack.social_pack import SocialCommsEngine
from orchestrator.supervisor.artifact_bus import ArtifactBus
from orchestrator.supervisor.envelope import TaskEnvelope
from orchestrator.supervisor.router import CapabilityRouter


class CommsPack:
    """Registers all Phase 2 comms.* capabilities onto CapabilityRouter."""

    PACK_NAME = "comms_pack"

    def __init__(
        self,
        *,
        executor: Any = None,
        artifact_bus: ArtifactBus | None = None,
        managed_browser: ManagedBrowserSession | None = None,
        draft_store: PendingDraftStore | None = None,
        gmail_service: Any = None,
        outlook_app: Any = None,
        webmail_page: Any = None,
    ) -> None:
        self.artifact_bus = artifact_bus
        self.draft_store = draft_store or PendingDraftStore()
        self.managed_browser = managed_browser
        self.email_engine = EmailEngine(
            artifact_bus=artifact_bus,
            draft_store=self.draft_store,
            managed_browser=managed_browser,
            gmail_service=gmail_service,
            outlook_app=outlook_app,
            webmail_page=webmail_page,
        )
        self.social_engine = SocialCommsEngine(
            artifact_bus=artifact_bus,
            draft_store=self.draft_store,
            managed_browser=managed_browser,
            platform_adapter=getattr(executor, "platform", None) if executor is not None else None,
            extra_protected_hosts=getattr(executor, "extra_protected_hosts", None) if executor is not None else None,
        )

    def register(self, router: CapabilityRouter) -> None:
        router.register("comms.email_list", self.PACK_NAME, self.email_list)
        router.register("comms.email_read", self.PACK_NAME, self.email_read)
        router.register("comms.email_draft", self.PACK_NAME, self.email_draft)
        router.register("comms.email_reply", self.PACK_NAME, self.email_reply)
        router.register("comms.email_send", self.PACK_NAME, self.email_send)
        router.register("comms.send_message", self.PACK_NAME, self.send_message)
        router.register("comms.send_media", self.PACK_NAME, self.send_media)
        router.register("comms.open_chat", self.PACK_NAME, self.open_chat)
        router.register("comms.confirm_pending", self.PACK_NAME, self.confirm_pending)
        router.register("comms.cancel_pending", self.PACK_NAME, self.cancel_pending)

    async def email_list(self, *, job_id: str, query: str = "is:unread", max_results: int = 10, session_id: str = "default", **_kw: Any) -> TaskEnvelope:
        return await self.email_engine.list_emails(job_id=job_id, query=query, max_results=max_results, session_id=session_id)

    async def email_read(self, *, job_id: str, message_id: str, session_id: str = "default", **_kw: Any) -> TaskEnvelope:
        return await self.email_engine.read_email(job_id=job_id, message_id=message_id, session_id=session_id)

    async def email_draft(
        self,
        *,
        job_id: str,
        to: str,
        subject: str = "",
        body: str = "",
        cc: str = "",
        bcc: str = "",
        attachments: list[str] | None = None,
        thread_id: str = "",
        session_id: str = "default",
        **_kw: Any,
    ) -> TaskEnvelope:
        return await self.email_engine.create_draft(
            job_id=job_id, to=to, subject=subject, body=body, cc=cc, bcc=bcc,
            attachments=attachments, thread_id=thread_id, session_id=session_id,
        )

    async def email_reply(
        self,
        *,
        job_id: str,
        to: str,
        subject: str,
        body: str,
        thread_id: str = "",
        in_reply_to: str = "",
        references: str = "",
        attachments: list[str] | None = None,
        confirmed: bool = False,
        session_id: str = "default",
        **_kw: Any,
    ) -> TaskEnvelope:
        return await self.email_engine.send_email(
            job_id=job_id, to=to, subject=subject, body=body,
            attachments=attachments, thread_id=thread_id, in_reply_to=in_reply_to,
            references=references, confirmed=confirmed, session_id=session_id,
            capability="comms.email_reply",
        )

    async def email_send(
        self,
        *,
        job_id: str,
        to: str,
        subject: str,
        body: str,
        cc: str = "",
        bcc: str = "",
        attachments: list[str] | None = None,
        confirmed: bool = False,
        session_id: str = "default",
        **_kw: Any,
    ) -> TaskEnvelope:
        return await self.email_engine.send_email(
            job_id=job_id, to=to, subject=subject, body=body, cc=cc, bcc=bcc,
            attachments=attachments, confirmed=confirmed, session_id=session_id,
            capability="comms.email_send",
        )

    async def send_message(
        self,
        *,
        job_id: str,
        platform: str,
        recipient: str,
        text: str = "",
        attachments: list[str] | None = None,
        confirmed: bool = False,
        session_id: str = "default",
        page: Any = None,
        platform_adapter: Any = None,
        **_kw: Any,
    ) -> TaskEnvelope:
        return await self.social_engine.send(
            job_id=job_id, platform=platform, recipient=recipient, text=text,
            attachments=attachments, confirmed=confirmed, session_id=session_id,
            page=page, platform_adapter=platform_adapter, capability="comms.send_message",
        )

    async def send_media(
        self,
        *,
        job_id: str,
        platform: str,
        recipient: str,
        attachments: list[str],
        caption: str = "",
        confirmed: bool = False,
        session_id: str = "default",
        page: Any = None,
        platform_adapter: Any = None,
        **_kw: Any,
    ) -> TaskEnvelope:
        return await self.social_engine.send(
            job_id=job_id, platform=platform, recipient=recipient, text=caption,
            attachments=attachments, confirmed=confirmed, session_id=session_id,
            page=page, platform_adapter=platform_adapter, capability="comms.send_media",
        )

    async def open_chat(
        self,
        *,
        job_id: str,
        platform: str,
        recipient: str,
        session_id: str = "default",
        page: Any = None,
        platform_adapter: Any = None,
        **_kw: Any,
    ) -> TaskEnvelope:
        return await self.social_engine.send(
            job_id=job_id, platform=platform, recipient=recipient, open_only=True,
            session_id=session_id, page=page, platform_adapter=platform_adapter,
            capability="comms.open_chat",
        )

    async def confirm_pending(
        self,
        *,
        job_id: str,
        session_id: str = "default",
        draft_id: str | None = None,
        page: Any = None,
        platform_adapter: Any = None,
        **_kw: Any,
    ) -> TaskEnvelope:
        draft = self.draft_store.get(session_id, draft_id=draft_id)
        if draft is None:
            return TaskEnvelope(
                job_id=job_id,
                capability="comms.confirm_pending",
                status="not_found",
                verified=False,
                error="No pending email or message draft found for this session.",
                summary="There is no pending draft to send.",
            )
        att_paths = [str(a["path"]) for a in draft.attachments if a.get("path")]
        if draft.channel == "email":
            return await self.email_engine.send_email(
                job_id=job_id, to=draft.recipient, subject=draft.subject, body=draft.body,
                attachments=att_paths, thread_id=draft.thread_id, confirmed=True,
                session_id=session_id, capability="comms.confirm_pending",
            )
        return await self.social_engine.send(
            job_id=job_id, platform=draft.channel, recipient=draft.recipient, text=draft.body,
            attachments=att_paths, confirmed=True, session_id=session_id,
            page=page, platform_adapter=platform_adapter, capability="comms.confirm_pending",
        )

    async def cancel_pending(
        self,
        *,
        job_id: str,
        session_id: str = "default",
        draft_id: str | None = None,
        **_kw: Any,
    ) -> TaskEnvelope:
        popped = self.draft_store.pop(session_id, draft_id=draft_id)
        if popped is None:
            return TaskEnvelope(
                job_id=job_id,
                capability="comms.cancel_pending",
                status="not_found",
                verified=False,
                summary="No pending draft to cancel.",
            )
        return TaskEnvelope(
            job_id=job_id,
            capability="comms.cancel_pending",
            status="cancelled",
            verified=True,
            evidence={"draft_id": popped.draft_id, "channel": popped.channel},
            summary=f"Cancelled pending {popped.channel} draft to {popped.recipient_verified}.",
        )

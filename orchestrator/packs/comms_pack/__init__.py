"""Phase 2 Communications pack (comms.* capabilities for email and cross-app messaging)."""

from orchestrator.packs.comms_pack.attachments import is_sensitive_attachment_path, resolve_attachments
from orchestrator.packs.comms_pack.draft_store import PendingDraft, PendingDraftStore
from orchestrator.packs.comms_pack.email_engine import EmailEngine, wrap_untrusted_email
from orchestrator.packs.comms_pack.pack import CommsPack
from orchestrator.packs.comms_pack.social_pack import SocialCommsEngine, normalize_platform_alias

__all__ = [
    "CommsPack",
    "EmailEngine",
    "PendingDraft",
    "PendingDraftStore",
    "SocialCommsEngine",
    "is_sensitive_attachment_path",
    "normalize_platform_alias",
    "resolve_attachments",
    "wrap_untrusted_email",
]

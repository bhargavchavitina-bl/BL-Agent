"""Unified social messaging pack: reuses WhatsApp sender + adds Instagram, Facebook/Messenger, and X/Twitter."""

from __future__ import annotations

import asyncio
import logging
import os
import re
import time
from typing import Any, Literal

from orchestrator.adapters.whatsapp_sender import send_whatsapp_message
from orchestrator.packs.browser_pack.cdp_discovery import ManagedBrowserSession
from orchestrator.packs.comms_pack.attachments import resolve_attachments
from orchestrator.packs.comms_pack.draft_store import PendingDraftStore
from orchestrator.security.foreground_guard import assert_safe_keyboard_target
from orchestrator.supervisor.artifact_bus import ArtifactBus
from orchestrator.supervisor.envelope import TaskEnvelope

logger = logging.getLogger(__name__)

PlatformKey = Literal["whatsapp", "instagram", "facebook", "x"]

PLATFORM_INBOX_URLS: dict[PlatformKey, str] = {
    "whatsapp": "https://web.whatsapp.com/",
    "instagram": "https://www.instagram.com/direct/inbox/",
    "facebook": "https://www.facebook.com/messages/",
    "x": "https://x.com/messages",
}

PLATFORM_DOMAINS: dict[PlatformKey, str] = {
    "whatsapp": "web.whatsapp.com",
    "instagram": "instagram.com",
    "facebook": "facebook.com",
    "x": "x.com",
}

PLATFORM_DISPLAY: dict[PlatformKey, str] = {
    "whatsapp": "WhatsApp",
    "instagram": "Instagram",
    "facebook": "Facebook Messenger",
    "x": "X",
}


def normalize_platform_alias(raw: str | None) -> PlatformKey | None:
    """Normalize voice aliases ('insta'/'ig' -> instagram, 'fb'/'messenger' -> facebook, 'twitter'/'x dm' -> x)."""
    val = re.sub(r"\s+", " ", str(raw or "").strip().lower())
    if val in {"whatsapp", "what's app", "whats app", "wa", "web.whatsapp.com"}:
        return "whatsapp"
    if val in {"instagram", "insta", "ig", "instagram dm", "instagram.com"}:
        return "instagram"
    if val in {"facebook", "fb", "messenger", "facebook messenger", "fb messenger", "facebook.com", "messenger.com"}:
        return "facebook"
    if val in {"twitter", "x", "x dm", "twitter dm", "x.com", "twitter.com"}:
        return "x"
    return None


def _norm(text: str) -> str:
    return re.sub(r"\s+", " ", str(text or "").strip()).lower()


async def _detect_login_or_challenge(page: Any) -> bool:
    url = str(getattr(page, "url", "") or "").lower()
    if any(tok in url for tok in ("/login", "/signin", "accounts/login", "/challenge", "/checkpoint")):
        return True
    try:
        body = str(await page.evaluate("() => (document.body ? document.body.innerText : '')") or "").lower()
        if any(tok in body for tok in ("log in", "sign in", "enter verification code", "verify you are human", "captcha")):
            return True
    except Exception:
        pass
    return False


async def _insert_multiline_shift_enter(page: Any, composer: Any, text: str) -> None:
    lines = str(text or "").replace("\r\n", "\n").replace("\r", "\n").split("\n")
    await composer.click()
    for idx, line in enumerate(lines):
        if line:
            if hasattr(page, "keyboard") and hasattr(page.keyboard, "insert_text"):
                await page.keyboard.insert_text(line)
            elif hasattr(composer, "type"):
                await composer.type(line)
            else:
                await composer.fill(line)
        if idx < len(lines) - 1 and hasattr(page, "keyboard"):
            await page.keyboard.press("Shift+Enter")


async def _read_composer(composer: Any) -> str:
    try:
        val = await composer.inner_text()
        if val is not None:
            return str(val).strip()
    except Exception:
        pass
    try:
        return str(await composer.input_value() or "").strip()
    except Exception:
        return ""


class SocialCommsEngine:
    """Unified messaging & media-sharing engine across WhatsApp, Instagram, Facebook, and X."""

    def __init__(
        self,
        *,
        artifact_bus: ArtifactBus | None = None,
        draft_store: PendingDraftStore | None = None,
        managed_browser: ManagedBrowserSession | None = None,
        platform_adapter: Any = None,
        extra_protected_hosts: set[str] | None = None,
    ) -> None:
        self.artifact_bus = artifact_bus
        self.draft_store = draft_store or PendingDraftStore()
        self.managed_browser = managed_browser
        self.platform_adapter = platform_adapter
        self.extra_protected_hosts = extra_protected_hosts

    async def send(
        self,
        *,
        job_id: str,
        platform: str,
        recipient: str,
        text: str = "",
        attachments: list[str] | None = None,
        open_only: bool = False,
        confirmed: bool = False,
        session_id: str = "default",
        page: Any = None,
        platform_adapter: Any = None,
        capability: str = "comms.send_message",
    ) -> TaskEnvelope:
        plat = normalize_platform_alias(platform)
        if plat is None:
            return TaskEnvelope(
                job_id=job_id,
                capability=capability,
                status="failed",
                verified=False,
                error=f"Unsupported messaging platform: '{platform}'.",
                summary=f"Unsupported platform: {platform}.",
            )

        # Resolve & blocklist-check attachments upfront (ArtifactBus same-session + natural phrases + secret block)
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
        first_att_path = resolved_atts[0]["path"] if resolved_atts else None

        adapter = platform_adapter if platform_adapter is not None else self.platform_adapter

        # 1. WhatsApp — delegate directly to existing proven 2-engine sender!
        if plat == "whatsapp":
            env = await send_whatsapp_message(
                recipient=recipient,
                text=text,
                attachment_path=first_att_path,
                confirmed=confirmed,
                page=page,
                managed_browser=self.managed_browser if page is None and adapter is None else None,
                platform_adapter=adapter,
                extra_protected_hosts=self.extra_protected_hosts,
                session_id=session_id,
                job_id=job_id,
            )
            env.capability = capability
            if env.status == "awaiting_approval":
                draft = self.draft_store.save(
                    session_id=session_id,
                    channel="whatsapp",
                    recipient=recipient,
                    recipient_verified=str(env.evidence.get("recipient_verified") or recipient),
                    body=text,
                    attachments=resolved_atts,
                    engine=str(env.evidence.get("engine") or "desktop_webview2"),
                )
                env.evidence["draft_id"] = draft.draft_id
            return env

        # 2. Instagram / Facebook / X — foreground protection BEFORE touching any non-DOM adapter
        disp = PLATFORM_DISPLAY[plat]
        dom = PLATFORM_DOMAINS[plat]
        if page is None:
            if adapter is not None:
                ok_fg, fg_reason, _snap = assert_safe_keyboard_target(
                    expected_app=plat,
                    expected_domains={dom, "messenger.com"} if plat == "facebook" else {dom},
                    extra_protected_hosts=self.extra_protected_hosts,
                    platform_adapter=adapter,
                )
                if not ok_fg:
                    return TaskEnvelope(
                        job_id=job_id,
                        capability=capability,
                        status="blocked",
                        verified=False,
                        evidence={"platform": plat},
                        error=fg_reason,
                        summary=fg_reason,
                    )
            if self.managed_browser is not None:
                page, note = await self.managed_browser.ensure_page()
                if page is None:
                    return TaskEnvelope(
                        job_id=job_id,
                        capability=capability,
                        status="blocked",
                        verified=False,
                        evidence={"platform": plat},
                        error=note,
                        summary=f"Blocked: cannot open {disp} ({note}).",
                    )
            else:
                return TaskEnvelope(
                    job_id=job_id,
                    capability=capability,
                    status="blocked",
                    verified=False,
                    evidence={"platform": plat},
                    error=f"No Playwright page or verified {disp} window available.",
                    summary=f"Cannot access {disp} DMs without a verified browser/app session.",
                )

        # Navigate single managed tab to platform DM inbox if not already there
        cur_url = str(getattr(page, "url", "") or "")
        if dom not in cur_url.lower() and not (plat == "facebook" and "messenger.com" in cur_url.lower()):
            await page.goto(PLATFORM_INBOX_URLS[plat], wait_until="domcontentloaded")

        # Detect login / 2FA / CAPTCHA / cookie walls immediately
        if await _detect_login_or_challenge(page):
            return TaskEnvelope(
                job_id=job_id,
                capability=capability,
                status="awaiting_user",
                verified=False,
                evidence={"platform": plat, "auth_required": True},
                summary=f"Please sign in to {disp} in the managed browser window (and finish any 2FA/CAPTCHA), then say 'done, continue'.",
            )

        verified_recipient = recipient
        staged = self.draft_store.get(session_id) if confirmed else None
        skip_search = bool(staged and staged.channel == plat and _norm(staged.recipient) == _norm(recipient))

        if not skip_search:
            search_loc = page.locator(
                '[role="textbox"][aria-label*="search" i], '
                'input[placeholder*="search" i], '
                'input[aria-label*="search" i], '
                '[aria-label*="new message" i]'
            ).first
            if await search_loc.count() == 0:
                return TaskEnvelope(
                    job_id=job_id,
                    capability=capability,
                    status="partial",
                    verified=False,
                    evidence={"platform": plat},
                    error=f"Could not find {disp} DM search control.",
                    summary=f"Opened {disp}, but couldn't verify the DM search box.",
                )
            await search_loc.click()
            await search_loc.fill(recipient)

            rows = page.locator('[role="listitem"], [role="row"], [role="option"]')
            count = await rows.count()
            target_norm = _norm(recipient)
            exact: list[tuple[int, str]] = []
            partial: list[tuple[int, str]] = []
            for idx in range(min(count, 20)):
                row = rows.nth(idx)
                raw_txt = str(await row.inner_text() or "").strip()
                first_line = raw_txt.splitlines()[0].strip() if raw_txt else ""
                ln_norm = _norm(first_line)
                if not ln_norm:
                    continue
                if ln_norm == target_norm:
                    exact.append((idx, first_line))
                elif target_norm in ln_norm:
                    partial.append((idx, first_line))

            matches = exact if exact else partial
            if len(matches) == 0:
                return TaskEnvelope(
                    job_id=job_id,
                    capability=capability,
                    status="not_found",
                    verified=False,
                    evidence={"platform": plat, "recipient": recipient},
                    error=f"No {disp} contact found matching '{recipient}'.",
                    summary=f"Couldn't find '{recipient}' on {disp}.",
                )
            if len(matches) > 1:
                cands = [name for _, name in matches[:5]]
                return TaskEnvelope(
                    job_id=job_id,
                    capability=capability,
                    status="awaiting_user",
                    verified=False,
                    evidence={"platform": plat, "candidates": cands},
                    summary=f"Multiple {disp} contacts match '{recipient}': {', '.join(cands)}. Please choose one.",
                )
            m_idx, m_name = matches[0]
            await rows.nth(m_idx).click()
            verified_recipient = m_name

        # Verify open chat header matches recipient before typing a single character
        hdr = page.locator('header, [role="heading"]').first
        if await hdr.count() > 0:
            hdr_text = str(await hdr.inner_text() or "").strip()
            hdr_line = hdr_text.splitlines()[0].strip() if hdr_text else hdr_text
            if _norm(recipient) not in _norm(hdr_text):
                return TaskEnvelope(
                    job_id=job_id,
                    capability=capability,
                    status="blocked",
                    verified=False,
                    evidence={"platform": plat, "expected": recipient, "actual_header": hdr_line},
                    error=f"Open {disp} chat header '{hdr_line}' does not match '{recipient}'.",
                    summary=f"Blocked: active {disp} chat '{hdr_line}' did not match '{recipient}'.",
                )
            verified_recipient = hdr_line or verified_recipient

        if open_only:
            return TaskEnvelope(
                job_id=job_id,
                capability=capability,
                status="success",
                verified=True,
                evidence={"platform": plat, "recipient_verified": verified_recipient},
                summary=f"Opened {disp} chat with {verified_recipient}.",
            )

        # Attach media/files via input[type="file"].set_input_files
        if first_att_path:
            file_in = page.locator('input[type="file"]').first
            if await file_in.count() == 0:
                return TaskEnvelope(
                    job_id=job_id,
                    capability=capability,
                    status="failed",
                    verified=False,
                    evidence={"platform": plat},
                    error=f"Could not find file upload input on {disp}.",
                    summary=f"Attachment control not found on {disp}.",
                )
            await file_in.set_input_files(first_att_path)

        composer = page.locator(
            '[contenteditable="true"][role="textbox"], '
            'textarea[placeholder*="message" i], '
            '[aria-label*="message" i][contenteditable="true"]'
        ).first
        if await composer.count() == 0:
            return TaskEnvelope(
                job_id=job_id,
                capability=capability,
                status="not_found",
                verified=False,
                evidence={"platform": plat},
                error=f"Could not find message composer on {disp}.",
                summary=f"{disp} message composer not found.",
            )

        if text and not (confirmed and await _read_composer(composer)):
            await _insert_multiline_shift_enter(page, composer, text)

        if not confirmed:
            draft = self.draft_store.save(
                session_id=session_id,
                channel=plat,
                recipient=recipient,
                recipient_verified=verified_recipient,
                body=text,
                attachments=resolved_atts,
                engine="web_dom",
            )
            att_names = [a["filename"] for a in resolved_atts]
            return TaskEnvelope(
                job_id=job_id,
                capability=capability,
                status="awaiting_approval",
                verified=False,
                evidence={
                    "draft_id": draft.draft_id,
                    "platform": plat,
                    "recipient_verified": verified_recipient,
                    "message_preview": text,
                    "attachments": att_names,
                },
                summary=f"I've drafted '{text}' to {verified_recipient} on {disp}. Say yes to send or cancel.",
            )

        send_btn = page.locator('button[aria-label*="send" i], button:has-text("Send")').first
        if await send_btn.count() > 0:
            await send_btn.click()
        else:
            await composer.click()
            await page.keyboard.press("Enter")

        deadline = time.monotonic() + 3.0
        cleared = False
        while time.monotonic() < deadline:
            if not await _read_composer(composer):
                cleared = True
                break
            await asyncio.sleep(0.1)

        self.draft_store.pop(session_id)
        if cleared:
            return TaskEnvelope(
                job_id=job_id,
                capability=capability,
                status="success",
                verified=True,
                evidence={
                    "platform": plat,
                    "recipient_verified": verified_recipient,
                    "message_preview": text,
                    "verified_state": "sent",
                    "sent_verified": True,
                },
                summary=f"Sent '{text}' to {verified_recipient} on {disp}.",
            )
        return TaskEnvelope(
            job_id=job_id,
            capability=capability,
            status="partial",
            verified=False,
            evidence={
                "platform": plat,
                "recipient_verified": verified_recipient,
                "message_preview": text,
            },
            error=f"Clicked Send on {disp}, but composer did not clear within 3s.",
            summary=f"Attempted sending to {verified_recipient} on {disp}, but couldn't verify delivery.",
        )

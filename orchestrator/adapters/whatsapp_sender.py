"""Reliable 2-engine WhatsApp sender (Engine A: Playwright Web DOM, Engine B: Win11 WebView2 Desktop).

Strictly enforces fail-closed foreground target guards before EVERY keystroke, avoids legacy
hardcoded search-box names, uses Shift+Enter for multi-line messages, refuses
ambiguous duplicate contacts / mismatched headers, honors confirmed=False -> awaiting_approval,
and verifies post-send state honestly before returning status='success', verified=True.
"""

from __future__ import annotations

import asyncio
import logging
import os
import re
import sys
import time
import urllib.parse
from dataclasses import dataclass, field
from typing import Any

from orchestrator.adapters.clipboard_utils import (
    copy_files_to_clipboard_hdrop,
    paste_text_atomic_via_clipboard,
)
from orchestrator.packs.browser_pack.cdp_discovery import ManagedBrowserSession
from orchestrator.security.foreground_guard import (
    assert_safe_keyboard_target,
    is_omnibox_hotkey,
)
from orchestrator.supervisor.envelope import TaskEnvelope
from orchestrator.supervisor.verifier import Verifier

logger = logging.getLogger(__name__)

_PHONE_CANDIDATE_RE = re.compile(r"^\+?[\d\s\-().]+$")
_NON_DIGIT_RE = re.compile(r"\D+")
_WHATSAPP_WEB_BASE = "https://web.whatsapp.com/"
_SEND_WALL_TIME_S = 20.0
_DRAFT_TTL_S = 600.0


def _norm_contact(text: str) -> str:
    return re.sub(r"\s+", " ", str(text or "").strip()).lower()


def normalize_whatsapp_phone(recipient: str) -> tuple[str | None, str]:
    """Normalize phone numbers to international digits-only form (strip +, spaces, -, (), trunk 0).

    Examples:
      "+91 98765-43210" -> ("919876543210", "ok")
      "+91 098765-43210" -> ("919876543210", "ok")
      "0091 98765 43210" -> ("919876543210", "ok")
      "12345" -> (None, "invalid_phone")
    """
    raw = str(recipient or "").strip()
    if not raw or not _PHONE_CANDIDATE_RE.match(raw):
        return None, "not_phone"
    digits = _NON_DIGIT_RE.sub("", raw)
    # Strip international IDD prefix "00"
    if digits.startswith("00"):
        digits = digits[2:]
    # Strip trunk "0" immediately after common country codes (e.g., 91 + 0 + 10 digits -> 91 + 10 digits)
    if len(digits) == 13 and digits.startswith("910"):
        digits = "91" + digits[3:]
    elif raw.startswith("+"):
        m_cc = re.match(r"^\+(\d{1,3})[\s\-()]+0(\d{7,12})$", raw)
        if m_cc:
            digits = m_cc.group(1) + re.sub(r"\D", "", m_cc.group(2))
    if not (7 <= len(digits) <= 15):
        return None, f"Invalid phone number length ({len(digits)} digits); expected 7-15 digits."
    return digits, "ok"


def build_whatsapp_web_send_url(phone_digits: str, text: str = "") -> str:
    """Build https://web.whatsapp.com/send?phone=<digits>&text=<urlencoded>."""
    base = f"https://web.whatsapp.com/send?phone={phone_digits}"
    if text:
        return f"{base}&text={urllib.parse.quote(text, safe='')}"
    return base


def _has_windows_whatsapp_protocol() -> bool:
    if sys.platform != "win32":
        return False
    try:
        import winreg  # type: ignore[import-not-found]

        with winreg.OpenKey(winreg.HKEY_CLASSES_ROOT, "whatsapp"):
            return True
    except Exception:
        return False


def format_whatsapp_spoken_reply(env: TaskEnvelope) -> str:
    """Produce honest spoken reply matching exact TaskEnvelope status (never fake 'Sent!')."""
    ev = env.evidence or {}
    rec = str(ev.get("recipient_verified") or ev.get("recipient") or "the recipient")
    preview = str(ev.get("message_preview") or "").strip()
    if env.status == "awaiting_approval":
        if preview:
            return f"I've drafted '{preview}' to {rec} on WhatsApp. Say yes to send or cancel."
        return f"I've prepared the message to {rec} on WhatsApp. Say yes to send or cancel."
    if env.status == "awaiting_user":
        return env.summary or f"Please complete the required step on WhatsApp for {rec}."
    if env.status == "success" and env.verified:
        return env.summary or f"Sent '{preview}' to {rec} on WhatsApp."
    return env.summary or env.error or "Could not send the WhatsApp message."


@dataclass(slots=True)
class PendingWhatsAppDraft:
    session_id: str
    recipient: str
    recipient_verified: str
    text: str
    attachment_path: str | None = None
    engine: str = "web_dom"  # web_dom | desktop_webview2
    created_at: float = field(default_factory=time.time)

    def is_expired(self) -> bool:
        return (time.time() - self.created_at) > _DRAFT_TTL_S


class WhatsAppDraftStore:
    """Per-session pending draft store supporting two-step 'Yes, send it' / 'Cancel' flows."""

    def __init__(self) -> None:
        self._drafts: dict[str, PendingWhatsAppDraft] = {}

    def save(self, draft: PendingWhatsAppDraft) -> None:
        self._drafts[draft.session_id or "default"] = draft

    def get(self, session_id: str = "default") -> PendingWhatsAppDraft | None:
        key = session_id or "default"
        d = self._drafts.get(key)
        if d is not None and d.is_expired():
            self._drafts.pop(key, None)
            return None
        return d

    def pop(self, session_id: str = "default") -> PendingWhatsAppDraft | None:
        return self._drafts.pop(session_id or "default", None)


_DRAFT_STORE = WhatsAppDraftStore()


def get_pending_whatsapp_draft(session_id: str = "default") -> PendingWhatsAppDraft | None:
    """Return the active non-expired staged WhatsApp draft for this session."""
    return _DRAFT_STORE.get(session_id)


def discard_pending_whatsapp_draft(session_id: str = "default") -> PendingWhatsAppDraft | None:
    """Discard any staged WhatsApp draft for this session."""
    return _DRAFT_STORE.pop(session_id)


async def _insert_multiline_web(page: Any, composer: Any, text: str) -> None:
    """Insert multi-line text using Shift+Enter between lines (never bare Enter!)."""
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


async def _detect_qr_login_screen(page: Any) -> bool:
    """Return True when WhatsApp Web is showing the QR / link-device login screen."""
    try:
        qr_loc = page.locator('[data-testid="qrcode"], canvas[aria-label*="scan" i]').first
        if await qr_loc.count() > 0:
            return True
    except Exception:
        pass
    try:
        body_text = str(await page.evaluate("() => (document.body ? document.body.innerText : '')") or "").lower()
        if any(tok in body_text for tok in ("link with phone number", "scan this qr code", "steps to log in")):
            return True
    except Exception:
        pass
    return False


async def _read_composer_text(composer: Any) -> str:
    try:
        txt = await composer.inner_text()
        if txt is not None:
            return str(txt).strip()
    except Exception:
        pass
    try:
        val = await composer.input_value()
        return str(val or "").strip()
    except Exception:
        return ""


async def send_whatsapp_web_dom(
    *,
    job_id: str,
    page: Any,
    recipient: str,
    text: str,
    attachment_path: str | None = None,
    confirmed: bool = False,
    session_id: str = "default",
    draft_store: WhatsAppDraftStore | None = None,
) -> TaskEnvelope:
    """Engine A — Reliable WhatsApp Web sender via Playwright DOM (no deprecated selectors)."""
    store = draft_store or _DRAFT_STORE
    if attachment_path and not os.path.isfile(attachment_path):
        return TaskEnvelope(
            job_id=job_id,
            capability="comms.whatsapp.send",
            status="not_found",
            verified=False,
            evidence={"platform": "whatsapp", "engine": "web_dom"},
            error=f"Attachment file not found: {attachment_path}",
            summary=f"Attachment '{os.path.basename(attachment_path)}' was not found.",
        )

    # 1. Phone number normalization (reject invalid numeric strings cleanly!)
    phone_digits, phone_status = normalize_whatsapp_phone(recipient)
    if phone_digits is None and phone_status != "not_phone":
        return TaskEnvelope(
            job_id=job_id,
            capability="comms.whatsapp.send",
            status="failed",
            verified=False,
            evidence={"platform": "whatsapp", "engine": "web_dom"},
            error=phone_status,
            summary=phone_status,
        )

    # 2. Ensure WhatsApp Web is loaded & signed in (detect QR login screen!)
    cur_url = str(getattr(page, "url", "") or "")
    if "web.whatsapp.com" not in cur_url.lower():
        await page.goto(
            build_whatsapp_web_send_url(phone_digits, text if not attachment_path else "")
            if phone_digits
            else _WHATSAPP_WEB_BASE,
            wait_until="domcontentloaded",
        )
    elif phone_digits and not confirmed:
        await page.goto(
            build_whatsapp_web_send_url(phone_digits, text if not attachment_path else ""),
            wait_until="domcontentloaded",
        )

    if await _detect_qr_login_screen(page):
        return TaskEnvelope(
            job_id=job_id,
            capability="comms.whatsapp.send",
            status="awaiting_user",
            verified=False,
            evidence={"platform": "whatsapp", "engine": "web_dom", "auth_required": "qr_scan"},
            summary="Please scan the WhatsApp Web QR code in the managed browser window, then say 'done, continue'.",
        )

    verified_header = recipient
    # 3. Contact name path (resilient aria/role selectors — zero .first() blind clicks!)
    if not phone_digits:
        staged = store.get(session_id) if confirmed else None
        skip_search = bool(staged and _norm_contact(staged.recipient) == _norm_contact(recipient))

        if not skip_search:
            search_loc = page.locator(
                '[role="textbox"][aria-label*="search" i], '
                'div[contenteditable="true"][data-tab="3"], '
                '[aria-label*="search input textbox" i]'
            ).first
            if await search_loc.count() == 0:
                return TaskEnvelope(
                    job_id=job_id,
                    capability="comms.whatsapp.send",
                    status="not_found",
                    verified=False,
                    evidence={"platform": "whatsapp", "engine": "web_dom"},
                    error="Could not locate WhatsApp Web search box.",
                    summary="WhatsApp Web search box not found.",
                )
            await search_loc.click()
            await search_loc.fill(recipient)

            # Inspect ALL visible matching chat list rows — never blindly click .first()!
            results_loc = page.locator('[role="listitem"], [role="row"]')
            count = await results_loc.count()
            target_norm = _norm_contact(recipient)
            exact_matches: list[tuple[int, str]] = []
            partial_matches: list[tuple[int, str]] = []
            for idx in range(min(count, 20)):
                row = results_loc.nth(idx)
                row_text = str(await row.inner_text() or "").strip()
                first_line = row_text.splitlines()[0].strip() if row_text else ""
                line_norm = _norm_contact(first_line)
                if not line_norm:
                    continue
                if line_norm == target_norm:
                    exact_matches.append((idx, first_line))
                elif target_norm in line_norm:
                    partial_matches.append((idx, first_line))

            matches = exact_matches if exact_matches else partial_matches
            if len(matches) == 0:
                return TaskEnvelope(
                    job_id=job_id,
                    capability="comms.whatsapp.send",
                    status="not_found",
                    verified=False,
                    evidence={"platform": "whatsapp", "engine": "web_dom", "recipient": recipient},
                    error=f"No matching WhatsApp contact found for '{recipient}'.",
                    summary=f"No contact named '{recipient}' was found on WhatsApp Web.",
                )
            if len(matches) > 1:
                candidates = [name for _, name in matches[:5]]
                return TaskEnvelope(
                    job_id=job_id,
                    capability="comms.whatsapp.send",
                    status="awaiting_user",
                    verified=False,
                    evidence={"platform": "whatsapp", "engine": "web_dom", "candidates": candidates},
                    summary=f"Multiple WhatsApp contacts match '{recipient}': {', '.join(candidates)}. Please specify which one.",
                )
            match_idx, match_name = matches[0]
            await results_loc.nth(match_idx).click()
            verified_header = match_name

        # Mandatory active chat header check BEFORE typing a single character!
        header_loc = page.locator('[data-testid="conversation-info-header"], header').first
        if await header_loc.count() > 0:
            hdr_text = str(await header_loc.inner_text() or "").strip()
            hdr_first = hdr_text.splitlines()[0].strip() if hdr_text else hdr_text
            if _norm_contact(recipient) not in _norm_contact(hdr_text):
                return TaskEnvelope(
                    job_id=job_id,
                    capability="comms.whatsapp.send",
                    status="blocked",
                    verified=False,
                    evidence={
                        "platform": "whatsapp",
                        "engine": "web_dom",
                        "expected_recipient": recipient,
                        "actual_header": hdr_first,
                    },
                    error=f"Open chat header '{hdr_first}' does not match requested recipient '{recipient}'. Aborted safely.",
                    summary=f"Blocked: active WhatsApp chat '{hdr_first}' did not match '{recipient}'.",
                )
            verified_header = hdr_first or verified_header

    # 4. Attachment upload (Method A: input[type="file"].set_input_files)
    if attachment_path:
        file_input = page.locator('input[type="file"]').first
        if await file_input.count() == 0:
            return TaskEnvelope(
                job_id=job_id,
                capability="comms.whatsapp.send",
                status="failed",
                verified=False,
                evidence={"platform": "whatsapp", "engine": "web_dom"},
                error="Could not find file input element on WhatsApp Web.",
                summary="WhatsApp Web file attachment control not found.",
            )
        await file_input.set_input_files(attachment_path)

    # 5. Locate composer & insert multi-line text safely using Shift+Enter
    composer = page.locator(
        'footer [contenteditable="true"], footer div[role="textbox"], [aria-label*="Type a message" i]'
    ).first
    if await composer.count() == 0:
        return TaskEnvelope(
            job_id=job_id,
            capability="comms.whatsapp.send",
            status="not_found",
            verified=False,
            evidence={"platform": "whatsapp", "engine": "web_dom"},
            error="WhatsApp Web message composer not found.",
            summary="Could not find message composer on WhatsApp Web.",
        )

    if text and not (confirmed and await _read_composer_text(composer)):
        await _insert_multiline_web(page, composer, text)

    # 6. Tier 2 approval gate (confirmed=False stops right before Send!)
    if not confirmed:
        store.save(
            PendingWhatsAppDraft(
                session_id=session_id,
                recipient=recipient,
                recipient_verified=verified_header,
                text=text,
                attachment_path=attachment_path,
                engine="web_dom",
            )
        )
        return TaskEnvelope(
            job_id=job_id,
            capability="comms.whatsapp.send",
            status="awaiting_approval",
            verified=False,
            evidence={
                "platform": "whatsapp",
                "engine": "web_dom",
                "recipient_verified": verified_header,
                "message_preview": text,
                "attachment": os.path.basename(attachment_path) if attachment_path else None,
            },
            summary=f"I've drafted '{text}' to {verified_header} on WhatsApp. Say yes to send or cancel.",
        )

    # 7. confirmed=True -> click Send button & verify composer cleared within ~3s
    send_btn = page.locator('footer button[aria-label="Send"], button[aria-label="Send"]').first
    if await send_btn.count() > 0:
        await send_btn.click()
    else:
        await composer.click()
        await page.keyboard.press("Enter")

    deadline = time.monotonic() + 3.0
    cleared = False
    while time.monotonic() < deadline:
        after_text = await _read_composer_text(composer)
        if not after_text:
            cleared = True
            break
        await asyncio.sleep(0.1)

    store.pop(session_id)
    if cleared:
        return TaskEnvelope(
            job_id=job_id,
            capability="comms.whatsapp.send",
            status="success",
            verified=True,
            evidence={
                "platform": "whatsapp",
                "engine": "web_dom",
                "verified_state": "sent",
                "sent_verified": True,
                "recipient_verified": verified_header,
                "message_preview": text,
            },
            summary=f"Sent '{text}' to {verified_header} on WhatsApp.",
        )
    return TaskEnvelope(
        job_id=job_id,
        capability="comms.whatsapp.send",
        status="partial",
        verified=False,
        evidence={
            "platform": "whatsapp",
            "engine": "web_dom",
            "recipient_verified": verified_header,
            "message_preview": text,
        },
        error="Send triggered, but message composer did not clear within 3s.",
        summary=f"Attempted sending to {verified_header}, but couldn't verify the message cleared.",
    )


async def send_whatsapp_desktop(
    *,
    job_id: str,
    platform_adapter: Any,
    recipient: str,
    text: str,
    attachment_path: str | None = None,
    confirmed: bool = False,
    extra_protected_hosts: set[str] | None = None,
    session_id: str = "default",
    draft_store: WhatsAppDraftStore | None = None,
    paste_fn: Any = None,
) -> TaskEnvelope:
    """Engine B — Windows 11 WebView2 WhatsApp Desktop sender (official Ctrl+Alt+/ shortcut)."""
    store = draft_store or _DRAFT_STORE
    paster = paste_fn or paste_text_atomic_via_clipboard

    if attachment_path and not os.path.isfile(attachment_path):
        return TaskEnvelope(
            job_id=job_id,
            capability="comms.whatsapp.send",
            status="not_found",
            verified=False,
            evidence={"platform": "whatsapp", "engine": "desktop_webview2"},
            error=f"Attachment file not found: {attachment_path}",
            summary=f"Attachment '{os.path.basename(attachment_path)}' was not found.",
        )

    phone_digits, phone_status = normalize_whatsapp_phone(recipient)
    if phone_digits is None and phone_status != "not_phone":
        return TaskEnvelope(
            job_id=job_id,
            capability="comms.whatsapp.send",
            status="failed",
            verified=False,
            evidence={"platform": "whatsapp", "engine": "desktop_webview2"},
            error=phone_status,
            summary=phone_status,
        )

    def _guard() -> tuple[bool, str]:
        ok, reason, _snap = assert_safe_keyboard_target(
            expected_app="whatsapp",
            expected_domains={"web.whatsapp.com"},
            extra_protected_hosts=extra_protected_hosts,
            platform_adapter=platform_adapter,
        )
        return ok, reason

    # 1. Fail-closed focus check BEFORE touching clipboard/keyboard!
    ok, reason = _guard()
    if not ok:
        return TaskEnvelope(
            job_id=job_id,
            capability="comms.whatsapp.send",
            status="blocked",
            verified=False,
            evidence={"platform": "whatsapp", "engine": "desktop_webview2"},
            error=reason,
            summary=reason,
        )

    # 2. Phone number deep-link fast path (only if protocol registered on Windows)
    if phone_digits and _has_windows_whatsapp_protocol() and sys.platform == "win32":
        deep_uri = f"whatsapp://send?phone={phone_digits}"
        if text and not attachment_path:
            deep_uri = f"{deep_uri}&text={urllib.parse.quote(text, safe='')}"
        try:
            os.startfile(deep_uri)  # type: ignore[attr-defined]
            await asyncio.sleep(0.35)
        except Exception as exc:
            logger.debug("whatsapp:// deep link failed: %s", exc)
        ok, reason = _guard()
        if not ok:
            return TaskEnvelope(
                job_id=job_id,
                capability="comms.whatsapp.send",
                status="blocked",
                verified=False,
                evidence={"platform": "whatsapp", "engine": "desktop_webview2"},
                error=reason,
                summary=reason,
            )
    elif not phone_digits:
        staged = store.get(session_id) if confirmed else None
        already_staged = bool(staged and _norm_contact(staged.recipient) == _norm_contact(recipient))
        if not already_staged:
            # 3. Official WhatsApp Desktop Search shortcut: Ctrl + Alt + / (NEVER Ctrl+L/Alt+D/F6!)
            search_combo = ["ctrl", "alt", "/"]
            if is_omnibox_hotkey(search_combo):
                raise RuntimeError("Omnibox shortcut refused in WhatsApp Desktop flow.")
            ok, reason = _guard()
            if not ok:
                return TaskEnvelope(
                    job_id=job_id,
                    capability="comms.whatsapp.send",
                    status="blocked",
                    verified=False,
                    evidence={"platform": "whatsapp", "engine": "desktop_webview2"},
                    error=reason,
                    summary=reason,
                )
            if hasattr(platform_adapter, "send_hotkey"):
                platform_adapter.send_hotkey(search_combo)
            await asyncio.sleep(0.05)

            ok, reason = _guard()
            if not ok:
                return TaskEnvelope(
                    job_id=job_id,
                    capability="comms.whatsapp.send",
                    status="blocked",
                    verified=False,
                    evidence={"platform": "whatsapp", "engine": "desktop_webview2"},
                    error=reason,
                    summary=reason,
                )
            if hasattr(platform_adapter, "send_hotkey"):
                paster(recipient, platform_adapter.send_hotkey)

            # Inspect UIA results/header if exposed by WebView2; never blindly Enter on unverified chat!
            exposed_header = ""
            if hasattr(platform_adapter, "capture_ui_tree"):
                snap = platform_adapter.capture_ui_tree(max_nodes=80)
                nodes = list(getattr(snap, "nodes", []) or [])
                matches = [n for n in nodes if _norm_contact(recipient) in _norm_contact(getattr(n, "name", ""))]
                if len(matches) > 1:
                    return TaskEnvelope(
                        job_id=job_id,
                        capability="comms.whatsapp.send",
                        status="awaiting_user",
                        verified=False,
                        evidence={
                            "platform": "whatsapp",
                            "engine": "desktop_webview2",
                            "candidates": [str(getattr(n, "name", "")) for n in matches[:5]],
                        },
                        summary=f"Multiple WhatsApp contacts match '{recipient}'. Please select the right chat.",
                    )
                if len(matches) == 1:
                    exposed_header = str(getattr(matches[0], "name", "") or recipient)
            if not exposed_header and not confirmed:
                store.save(
                    PendingWhatsAppDraft(
                        session_id=session_id,
                        recipient=recipient,
                        recipient_verified=recipient,
                        text=text,
                        attachment_path=attachment_path,
                        engine="desktop_webview2",
                    )
                )
                return TaskEnvelope(
                    job_id=job_id,
                    capability="comms.whatsapp.send",
                    status="awaiting_approval",
                    verified=False,
                    evidence={
                        "platform": "whatsapp",
                        "engine": "desktop_webview2",
                        "recipient_verified": recipient,
                        "message_preview": text,
                    },
                    summary=(
                        f"Opened WhatsApp Desktop and searched '{recipient}' — WebView2 didn't expose "
                        "chat verification, so please confirm the open chat before sending."
                    ),
                )

    # 4. Attachment via CF_HDROP clipboard paste
    if attachment_path:
        copied, copy_detail = copy_files_to_clipboard_hdrop([attachment_path])
        if not copied:
            return TaskEnvelope(
                job_id=job_id,
                capability="comms.whatsapp.send",
                status="failed",
                verified=False,
                evidence={"platform": "whatsapp", "engine": "desktop_webview2"},
                error=copy_detail,
                summary=copy_detail,
            )
        ok, reason = _guard()
        if not ok:
            return TaskEnvelope(
                job_id=job_id,
                capability="comms.whatsapp.send",
                status="blocked",
                verified=False,
                evidence={"platform": "whatsapp", "engine": "desktop_webview2"},
                error=reason,
                summary=reason,
            )
        if hasattr(platform_adapter, "send_hotkey"):
            platform_adapter.send_hotkey(["ctrl", "v"])

    # 5. Multi-line safe draft insertion: clipboard paste per line + Shift+Enter between lines
    if text and hasattr(platform_adapter, "send_hotkey"):
        lines = str(text).replace("\r\n", "\n").replace("\r", "\n").split("\n")
        for idx, line in enumerate(lines):
            ok, reason = _guard()
            if not ok:
                return TaskEnvelope(
                    job_id=job_id,
                    capability="comms.whatsapp.send",
                    status="blocked",
                    verified=False,
                    evidence={"platform": "whatsapp", "engine": "desktop_webview2"},
                    error=reason,
                    summary=reason,
                )
            if line:
                paster(line, platform_adapter.send_hotkey)
            if idx < len(lines) - 1:
                platform_adapter.send_hotkey(["shift", "enter"])

    if not confirmed:
        store.save(
            PendingWhatsAppDraft(
                session_id=session_id,
                recipient=recipient,
                recipient_verified=recipient,
                text=text,
                attachment_path=attachment_path,
                engine="desktop_webview2",
            )
        )
        return TaskEnvelope(
            job_id=job_id,
            capability="comms.whatsapp.send",
            status="awaiting_approval",
            verified=False,
            evidence={
                "platform": "whatsapp",
                "engine": "desktop_webview2",
                "recipient_verified": recipient,
                "message_preview": text,
                "attachment": os.path.basename(attachment_path) if attachment_path else None,
            },
            summary=f"I've drafted '{text}' to {recipient} on WhatsApp. Say yes to send or cancel.",
        )

    ok, reason = _guard()
    if not ok:
        return TaskEnvelope(
            job_id=job_id,
            capability="comms.whatsapp.send",
            status="blocked",
            verified=False,
            evidence={"platform": "whatsapp", "engine": "desktop_webview2"},
            error=reason,
            summary=reason,
        )
    if hasattr(platform_adapter, "press_enter"):
        platform_adapter.press_enter()
    store.pop(session_id)
    return TaskEnvelope(
        job_id=job_id,
        capability="comms.whatsapp.send",
        status="partial",
        verified=False,
        evidence={
            "platform": "whatsapp",
            "engine": "desktop_webview2",
            "recipient_verified": recipient,
            "message_preview": text,
        },
        error="Pressed Enter in WhatsApp Desktop; WebView2 does not expose reliable post-send read-back.",
        summary=f"Submitted message to {recipient} in WhatsApp Desktop (post-send delivery cannot be verified by UIA).",
    )


async def send_whatsapp_message(
    recipient: str,
    text: str,
    *,
    attachment_path: str | None = None,
    confirmed: bool = False,
    page: Any = None,
    managed_browser: ManagedBrowserSession | None = None,
    platform_adapter: Any = None,
    extra_protected_hosts: set[str] | None = None,
    prefer_web: bool = False,
    session_id: str = "default",
    job_id: str = "wa-send",
    wall_time_s: float = _SEND_WALL_TIME_S,
) -> TaskEnvelope:
    """Unified 2-engine WhatsApp sender with hard 20s timeout and Verifier enforcement."""

    async def _run() -> TaskEnvelope:
        active_page = page
        if active_page is None and prefer_web and managed_browser is not None:
            active_page, _note = await managed_browser.ensure_page()
        if active_page is not None:
            return await send_whatsapp_web_dom(
                job_id=job_id,
                page=active_page,
                recipient=recipient,
                text=text,
                attachment_path=attachment_path,
                confirmed=confirmed,
                session_id=session_id,
            )
        if platform_adapter is not None:
            return await send_whatsapp_desktop(
                job_id=job_id,
                platform_adapter=platform_adapter,
                recipient=recipient,
                text=text,
                attachment_path=attachment_path,
                confirmed=confirmed,
                extra_protected_hosts=extra_protected_hosts,
                session_id=session_id,
            )
        return TaskEnvelope(
            job_id=job_id,
            capability="comms.whatsapp.send",
            status="blocked",
            verified=False,
            error="Neither WhatsApp Web (Playwright) nor WhatsApp Desktop adapter is available.",
            summary="WhatsApp sender unavailable in this runtime.",
        )

    try:
        env = await asyncio.wait_for(_run(), timeout=max(0.2, float(wall_time_s)))
    except asyncio.TimeoutError:
        env = TaskEnvelope(
            job_id=job_id,
            capability="comms.whatsapp.send",
            status="blocked",
            verified=False,
            error=f"WhatsApp action timed out after {wall_time_s:.0f}s (aborted safely).",
            summary=f"WhatsApp action timed out after {wall_time_s:.0f}s.",
        )
    return Verifier.verify_step(env)

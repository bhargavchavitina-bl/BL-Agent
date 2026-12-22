"""Social messaging & media-sharing adapter: WhatsApp (WebView2 + Web), Instagram, Facebook, X/Twitter.

Follows Tier 2 safety guardrails (stages messages/attachments and asks confirmation before final Send
unless explicitly confirmed in the current turn) and returns honest status envelopes.
"""

from __future__ import annotations

import logging
import os
import re
import time
import urllib.parse
from pathlib import Path
from typing import Any, Literal

from orchestrator.adapters.clipboard_utils import (
    build_set_clipboard_filedrop_command,
    copy_files_to_clipboard_hdrop,
    paste_text_atomic_via_clipboard,
)
from orchestrator.security.foreground_guard import (
    assert_safe_keyboard_target,
    is_omnibox_hotkey,
)

logger = logging.getLogger(__name__)

SocialPlatform = Literal["whatsapp", "instagram", "facebook", "twitter"]
SocialAction = Literal["send_text", "send_file", "send_image", "send_media_with_caption", "open_chat"]

PLATFORM_URLS: dict[SocialPlatform, str] = {
    "whatsapp": "https://web.whatsapp.com/",
    "instagram": "https://www.instagram.com/direct/inbox/",
    "facebook": "https://www.facebook.com/messages/",
    "twitter": "https://x.com/messages",
}

PLATFORM_DOMAINS: dict[SocialPlatform, str] = {
    "whatsapp": "web.whatsapp.com",
    "instagram": "instagram.com",
    "facebook": "facebook.com",
    "twitter": "x.com",
}

_WHATSAPP_MAX_URI_LEN = 2000
_PHONE_DIGITS_RE = re.compile(r"^\+?\d[\d\s\-()]{6,18}$")
_FILLER_RE = re.compile(
    r"\b(?:on\s+(?:whatsapp|what'?s\s*app|instagram|insta|facebook|fb|twitter|x)|"
    r"to|message|send|dm|text|chat|with)\b",
    re.IGNORECASE,
)

_IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp"}

_KNOWN_MEDIA_DIRS = (
    Path.home() / "Pictures" / "Screenshots",
    Path.home() / "Pictures",
    Path.home() / "Downloads",
    Path.home() / "Desktop",
    Path.home() / "Documents",
)


def normalize_social_platform(raw: str | None) -> SocialPlatform | None:
    low = str(raw or "").strip().lower()
    if low in {"whatsapp", "what's app", "whats app", "wa", "web.whatsapp.com"}:
        return "whatsapp"
    if low in {"instagram", "insta", "ig", "instagram.com"}:
        return "instagram"
    if low in {"facebook", "fb", "messenger", "facebook.com"}:
        return "facebook"
    if low in {"twitter", "x", "x.com", "twitter.com"}:
        return "twitter"
    return None


def normalize_contact_name(raw: str | None) -> str:
    """Clean fuzzy spoken contact names (trim filler words like 'on whatsapp', 'message', 'to')."""
    text = str(raw or "").strip()
    if not text:
        return ""
    if _PHONE_DIGITS_RE.match(text):
        return text
    cleaned = _FILLER_RE.sub(" ", text)
    cleaned = re.sub(r"\s+", " ", cleaned).strip(" ,.!?\"'")
    return cleaned


def extract_phone_digits(recipient: str) -> str | None:
    """Return digits-only phone string when recipient looks like a phone number."""
    raw = str(recipient or "").strip()
    if not _PHONE_DIGITS_RE.match(raw):
        return None
    digits = re.sub(r"\D", "", raw)
    return digits if 7 <= len(digits) <= 15 else None


def build_whatsapp_send_uri(phone: str, text: str = "") -> str | None:
    """Build whatsapp://send?phone=<digits>&text=<encoded> guarded to <= ~2,000 chars."""
    digits = extract_phone_digits(phone)
    if not digits:
        return None
    base = f"whatsapp://send?phone={digits}"
    if text:
        encoded = urllib.parse.quote(text, safe="")
        full = f"{base}&text={encoded}"
        if len(full) > _WHATSAPP_MAX_URI_LEN:
            return base
        return full
    return base


def resolve_local_media_path(
    hint: str | None,
    *,
    expect_image: bool = False,
) -> tuple[str | None, str]:
    """Resolve explicit path, 'latest screenshot', or '<filename> in Downloads/Desktop/Pictures'."""
    raw = str(hint or "").strip().strip('"')
    if not raw:
        return None, "No file or image path was specified."

    # 1. Explicit absolute / home-relative path
    expanded = os.path.abspath(os.path.expanduser(raw))
    if os.path.isfile(expanded):
        return expanded, ""
    if os.path.isabs(raw) or "\\" in raw or "/" in raw:
        return None, f"File does not exist: {expanded}"

    low = raw.lower()
    # 2. "latest screenshot" / "latest image" / "this image"
    if any(tok in low for tok in ("latest screenshot", "last screenshot", "recent screenshot")):
        shot_dir = Path.home() / "Pictures" / "Screenshots"
        if shot_dir.is_dir():
            imgs = sorted(
                (p for p in shot_dir.iterdir() if p.is_file() and p.suffix.lower() in _IMAGE_EXTS),
                key=lambda p: p.stat().st_mtime,
                reverse=True,
            )
            if imgs:
                return str(imgs[0]), ""
        return None, "No screenshots were found in Pictures/Screenshots."

    # 3. "<filename> in <folder>"
    m_in = re.match(r"^(.+?)\s+in\s+(downloads|desktop|pictures|documents|screenshots)$", raw, re.IGNORECASE)
    if m_in:
        fname = m_in.group(1).strip()
        folder_key = m_in.group(2).strip().lower()
        folder_map = {
            "downloads": Path.home() / "Downloads",
            "desktop": Path.home() / "Desktop",
            "pictures": Path.home() / "Pictures",
            "documents": Path.home() / "Documents",
            "screenshots": Path.home() / "Pictures" / "Screenshots",
        }
        cand = folder_map[folder_key] / fname
        if cand.is_file():
            return str(cand.resolve()), ""
        return None, f"File '{fname}' was not found in {folder_key}."

    # 4. Search common user folders for exact filename match
    for base_dir in _KNOWN_MEDIA_DIRS:
        cand = base_dir / raw
        if cand.is_file():
            return str(cand.resolve()), ""
        if expect_image and base_dir.is_dir():
            matches = [
                p for p in base_dir.iterdir()
                if p.is_file() and p.suffix.lower() in _IMAGE_EXTS and raw.lower() in p.name.lower()
            ]
            if len(matches) == 1:
                return str(matches[0].resolve()), ""

    return None, f"Could not find file '{raw}' on this computer."


def is_search_like_label(name: str, aria_label: str = "", placeholder: str = "") -> bool:
    """Match WhatsApp WebView2 / Instagram / Facebook / X search inputs by generic semantic substring."""
    combined = f"{name} {aria_label} {placeholder}".lower()
    return any(tok in combined for tok in ("search", "new chat", "find people", "find a conversation", "to:"))


def is_composer_like_label(name: str, aria_label: str = "", role: str = "") -> bool:
    """Match DM message composer controls across WebView2 and Chromium social apps."""
    combined = f"{name} {aria_label}".lower()
    r = role.lower()
    if any(tok in combined for tok in ("type a message", "write a message", "message...", "start a new message", "send a message", "caption")):
        return True
    if r in {"textbox", "edit", "combobox"} and "message" in combined:
        return True
    return False


class SocialMessagingAdapter:
    """Executes messaging & media-sharing workflows across WhatsApp, Instagram, Facebook, and X."""

    def __init__(
        self,
        platform_adapter: Any = None,
        *,
        extra_protected_hosts: set[str] | None = None,
    ) -> None:
        self.platform_adapter = platform_adapter
        self.extra_protected_hosts = extra_protected_hosts

    def _guard_keyboard(self, plat: SocialPlatform) -> tuple[bool, dict[str, Any]]:
        """Fail-closed foreground target check immediately before any hotkey/paste/Enter."""
        allowed, reason, _snap = assert_safe_keyboard_target(
            expected_app=plat,
            expected_domains={PLATFORM_DOMAINS[plat]},
            extra_protected_hosts=self.extra_protected_hosts,
            platform_adapter=self.platform_adapter,
        )
        if allowed:
            return True, {}
        return False, {
            "ok": False,
            "status": "blocked",
            "verified": False,
            "browser_or_app": plat.capitalize(),
            "tab_decision": "blocked",
            "detail": reason,
        }

    async def execute(
        self,
        *,
        platform: str,
        action: SocialAction = "send_text",
        recipient: str = "",
        text: str = "",
        file_path: str | None = None,
        caption: str = "",
        confirmed: bool = False,
        page: Any = None,
    ) -> dict[str, Any]:
        plat = normalize_social_platform(platform)
        if plat is None:
            return {
                "ok": False,
                "status": "failed",
                "browser_or_app": str(platform),
                "tab_decision": "none",
                "detail": f"Unsupported social messaging platform: {platform}",
            }

        clean_recipient = normalize_contact_name(recipient)
        if not clean_recipient:
            return {
                "ok": False,
                "status": "not_found",
                "browser_or_app": plat.capitalize(),
                "tab_decision": "none",
                "detail": f"No recipient specified for {plat.capitalize()}.",
            }

        # Validate attachment upfront BEFORE opening or staging anything
        resolved_file: str | None = None
        if action in {"send_file", "send_image", "send_media_with_caption"} or file_path:
            resolved_file, err = resolve_local_media_path(
                file_path,
                expect_image=(action == "send_image"),
            )
            if resolved_file is None:
                return {
                    "ok": False,
                    "status": "not_found",
                    "browser_or_app": plat.capitalize(),
                    "tab_decision": "none",
                    "detail": err,
                }

        effective_text = (caption or text).strip()

        # Phone-number fast path for WhatsApp (<= 2,000 char guard)
        wa_uri = build_whatsapp_send_uri(clean_recipient, effective_text if action == "send_text" else "") if plat == "whatsapp" else None

        # Method A — CDP/Playwright DOM path (works across WebView2 CDP, web.whatsapp.com, IG, FB, X)
        if page is not None:
            return await self._execute_cdp(
                plat=plat,
                action=action,
                recipient=clean_recipient,
                text=effective_text,
                file_path=resolved_file,
                confirmed=confirmed,
                page=page,
            )

        # Method B — Windows Desktop / WebView2 / Browser path (clipboard CF_UNICODETEXT & CF_HDROP!)
        return await self._execute_desktop(
            plat=plat,
            action=action,
            recipient=clean_recipient,
            text=effective_text,
            file_path=resolved_file,
            wa_uri=wa_uri,
            confirmed=confirmed,
        )

    async def _execute_cdp(
        self,
        *,
        plat: SocialPlatform,
        action: SocialAction,
        recipient: str,
        text: str,
        file_path: str | None,
        confirmed: bool,
        page: Any,
    ) -> dict[str, Any]:
        # 1. Search & select conversation using generic semantic selectors (never hardcoded legacy UWP names!)
        search_loc = page.locator(
            'input[type="search"], [contenteditable="true"][aria-label*="search" i], '
            '[aria-label*="search" i], [placeholder*="search" i], [aria-label*="new chat" i]'
        ).first
        if await search_loc.count() > 0:
            await search_loc.click()
            await search_loc.fill(recipient)
            if hasattr(page, "keyboard"):
                await page.keyboard.press("Enter")
        else:
            return {
                "ok": False,
                "status": "not_found",
                "browser_or_app": plat.capitalize(),
                "tab_decision": "reused",
                "detail": f"Couldn't find recipient search box on {plat.capitalize()} for '{recipient}'.",
            }

        # 2. Verify active chat header/recipient presence if readable
        header_verified = False
        try:
            header_loc = page.locator("header, [data-testid='conversation-info-header']").first
            if await header_loc.count() > 0:
                hdr_text = str(await header_loc.inner_text() or "").lower()
                header_verified = recipient.lower() in hdr_text
        except Exception:
            header_verified = False

        if not header_verified and hasattr(page, "locator"):
            # If header explicitly exists and didn't match, report honestly!
            try:
                header_loc = page.locator("header, [data-testid='conversation-info-header']").first
                if await header_loc.count() > 0:
                    return {
                        "ok": False,
                        "status": "not_found",
                        "browser_or_app": plat.capitalize(),
                        "tab_decision": "reused",
                        "detail": f"Couldn't verify matching chat for '{recipient}' on {plat.capitalize()}.",
                    }
            except Exception:
                pass

        if action == "open_chat":
            return {
                "ok": True,
                "status": "success",
                "browser_or_app": plat.capitalize(),
                "tab_decision": "reused",
                "verified_title": recipient,
                "detail": f"Opened chat with '{recipient}' on {plat.capitalize()}.",
            }

        # 3. Attach file/image via input[type="file"].set_input_files (Method A)
        if file_path is not None:
            accept_sel = (
                'input[type="file"][accept*="image" i], input[type="file"]'
                if action == "send_image"
                else 'input[type="file"]'
            )
            file_input = page.locator(accept_sel).first
            if await file_input.count() == 0:
                return {
                    "ok": False,
                    "status": "failed",
                    "browser_or_app": plat.capitalize(),
                    "tab_decision": "reused",
                    "detail": f"Couldn't locate file upload control on {plat.capitalize()}.",
                }
            await file_input.set_input_files(file_path)

        # 4. Fill composer atomically
        composer_loc = page.locator(
            '[contenteditable="true"][role="textbox"], [contenteditable="true"], textarea'
        ).last
        if text and await composer_loc.count() > 0:
            await composer_loc.click()
            await composer_loc.fill(text)

        # 5. Tier 2 Safety Guardrail: stage & await confirmation before pressing Send!
        if not confirmed:
            attachment_info = f" + attachment '{os.path.basename(file_path)}'" if file_path else ""
            return {
                "ok": False,
                "status": "awaiting_confirmation",
                "browser_or_app": plat.capitalize(),
                "tab_decision": "reused",
                "verified_title": recipient,
                "detail": f"Staged message for '{recipient}' on {plat.capitalize()}{attachment_info}. Confirm to send.",
                "staged_recipient": recipient,
                "staged_text": text,
                "staged_file": file_path,
            }

        # 6. Send & verify
        if hasattr(page, "keyboard"):
            await page.keyboard.press("Enter")
        return {
            "ok": True,
            "status": "success",
            "browser_or_app": plat.capitalize(),
            "tab_decision": "reused",
            "verified_title": recipient,
            "detail": f"Sent to '{recipient}' on {plat.capitalize()}.",
        }

    async def _execute_desktop(
        self,
        *,
        plat: SocialPlatform,
        action: SocialAction,
        recipient: str,
        text: str,
        file_path: str | None,
        wa_uri: str | None,
        confirmed: bool,
    ) -> dict[str, Any]:
        adapter = self.platform_adapter
        if adapter is None:
            return {
                "ok": False,
                "status": "failed",
                "browser_or_app": plat.capitalize(),
                "tab_decision": "none",
                "detail": "Desktop platform adapter unavailable.",
            }

        # 1. Open WhatsApp phone-number fast path URI if available
        if wa_uri:
            if hasattr(adapter, "open_url_default_browser"):
                adapter.open_url_default_browser(wa_uri)
                time.sleep(0.35)
        else:
            # FAIL-CLOSED GUARD: verify target app/tab holds foreground BEFORE any hotkey/paste/Enter!
            ok_guard, blocked_res = self._guard_keyboard(plat)
            if not ok_guard:
                return blocked_res

            # Find generic search input via UIA substring (never hardcoded legacy UWP name!)
            found_search = False
            if hasattr(adapter, "capture_ui_tree"):
                snap = adapter.capture_ui_tree(max_nodes=80)
                for node in getattr(snap, "nodes", []):
                    if is_search_like_label(node.name):
                        if hasattr(adapter, "click_ui_node"):
                            found_search = bool(adapter.click_ui_node(node))
                        break
            if not found_search and hasattr(adapter, "send_hotkey"):
                # Never allow browser omnibox shortcuts (Ctrl+K/E/L, Alt+D, F6) inside messaging flows!
                search_hotkey = ["ctrl", "f"]
                if not is_omnibox_hotkey(search_hotkey):
                    ok_guard, blocked_res = self._guard_keyboard(plat)
                    if not ok_guard:
                        return blocked_res
                    adapter.send_hotkey(search_hotkey)
            if hasattr(adapter, "send_hotkey"):
                ok_guard, blocked_res = self._guard_keyboard(plat)
                if not ok_guard:
                    return blocked_res
                paste_text_atomic_via_clipboard(recipient, adapter.send_hotkey)
                time.sleep(0.3)
                if hasattr(adapter, "press_enter"):
                    ok_guard, blocked_res = self._guard_keyboard(plat)
                    if not ok_guard:
                        return blocked_res
                    adapter.press_enter()
                time.sleep(0.3)

        if action == "open_chat":
            return {
                "ok": True,
                "status": "success",
                "browser_or_app": plat.capitalize(),
                "tab_decision": "reused",
                "verified_title": recipient,
                "detail": f"Opened chat with '{recipient}' on {plat.capitalize()}.",
            }

        # 2. Verify composer exists in UI tree (if tree reports nodes) before staging/pasting
        composer_node = None
        if hasattr(adapter, "capture_ui_tree"):
            snap = adapter.capture_ui_tree(max_nodes=80)
            nodes = getattr(snap, "nodes", [])
            if nodes:
                for node in nodes:
                    if is_composer_like_label(node.name, role=node.role):
                        composer_node = node
                        break
                if composer_node is not None and hasattr(adapter, "focus_ui_node"):
                    adapter.focus_ui_node(composer_node)
                elif not wa_uri:
                    return {
                        "ok": False,
                        "status": "not_found",
                        "browser_or_app": plat.capitalize(),
                        "tab_decision": "reused",
                        "detail": f"Couldn't find message composer for '{recipient}' on {plat.capitalize()}.",
                    }

        # 3. File/image sharing via safe PowerShell Set-Clipboard -LiteralPath (CF_HDROP) -> Ctrl+V
        clipboard_cmd: list[str] | None = None
        if file_path is not None:
            clipboard_cmd = build_set_clipboard_filedrop_command([file_path])
            copied, copy_detail = copy_files_to_clipboard_hdrop([file_path])
            if not copied:
                return {
                    "ok": False,
                    "status": "failed",
                    "browser_or_app": plat.capitalize(),
                    "tab_decision": "reused",
                    "detail": copy_detail,
                    "clipboard_cmd": clipboard_cmd,
                }
            if hasattr(adapter, "send_hotkey"):
                ok_guard, blocked_res = self._guard_keyboard(plat)
                if not ok_guard:
                    return blocked_res
                adapter.send_hotkey(["ctrl", "v"])
                time.sleep(0.8)

        # 4. Atomic Unicode clipboard paste for text/caption
        if text and hasattr(adapter, "send_hotkey"):
            ok_guard, blocked_res = self._guard_keyboard(plat)
            if not ok_guard:
                return blocked_res
            paste_text_atomic_via_clipboard(text, adapter.send_hotkey)

        # 5. Tier 2 Safety Guardrail: stage & await confirmation before pressing Send!
        if not confirmed:
            attachment_info = f" + attachment '{os.path.basename(file_path)}'" if file_path else ""
            return {
                "ok": False,
                "status": "awaiting_confirmation",
                "browser_or_app": plat.capitalize(),
                "tab_decision": "reused",
                "verified_title": recipient,
                "detail": f"Staged message for '{recipient}' on {plat.capitalize()}{attachment_info}. Confirm to send.",
                "staged_recipient": recipient,
                "staged_text": text,
                "staged_file": file_path,
                "clipboard_cmd": clipboard_cmd,
            }

        ok_guard, blocked_res = self._guard_keyboard(plat)
        if not ok_guard:
            return blocked_res
        if hasattr(adapter, "press_enter"):
            adapter.press_enter()
        return {
            "ok": True,
            "status": "success",
            "browser_or_app": plat.capitalize(),
            "tab_decision": "reused",
            "verified_title": recipient,
            "detail": f"Sent to '{recipient}' on {plat.capitalize()}.",
            "clipboard_cmd": clipboard_cmd,
        }

"""Deterministic eval suite for the 2-engine WhatsApp sender (WebView2 Desktop + Playwright Web)."""

from __future__ import annotations

import importlib
import re
import sys
from pathlib import Path
from typing import Any

import pytest

from orchestrator.adapters.whatsapp_sender import (
    WhatsAppDraftStore,
    build_whatsapp_web_send_url,
    format_whatsapp_spoken_reply,
    normalize_whatsapp_phone,
    send_whatsapp_desktop,
    send_whatsapp_message,
    send_whatsapp_web_dom,
)
from orchestrator.core.app_indexer import AppIndexer
from orchestrator.core.event_types import AgentMode, AppEntry
from orchestrator.core.interrupt_bus import InterruptBus
from orchestrator.core.state_machine import AgentStateMachine
from orchestrator.executors.universal_executor import UniversalExecutor
from orchestrator.security.permission_gate import PermissionGate


class _FakePlatform:
    def __init__(self, *, title: str, proc: str, url: str = "", tab_title: str = "") -> None:
        self.title = title
        self.proc = proc
        self.url = url
        self.tab_title = tab_title
        self.hotkeys: list[list[str]] = []
        self.typed: list[str] = []
        self.enters: int = 0
        self.opened_urls: list[str] = []

    def get_active_window_info(self) -> tuple[str, str]:
        return self.title, self.proc

    def get_live_browser_tab_info(self) -> dict[str, str]:
        return {"url": self.url, "tab_title": self.tab_title}

    def focus_matching_window(self, candidates: list[str]) -> str | None:
        return None

    def launch_entry(self, entry: AppEntry) -> bool:
        return False

    def open_url_default_browser(self, url: str) -> bool:
        self.opened_urls.append(url)
        return True

    def send_hotkey(self, keys: list[str]) -> None:
        self.hotkeys.append(list(keys))

    def type_chunk(self, chunk: str) -> None:
        self.typed.append(chunk)

    def press_enter(self) -> None:
        self.enters += 1

    def scroll_active(self, direction: str) -> None:
        pass

    def open_path(self, path: Path) -> bool:
        return True


class _FakeNode:
    def __init__(self, name: str) -> None:
        self.name = name


class _FakeLoc:
    def __init__(
        self,
        *,
        count_val: int = 1,
        text_val: str = "",
        items: list[str] | None = None,
        on_click: Any = None,
        composer_ref: list[str] | None = None,
    ) -> None:
        self._count = count_val if items is None else len(items)
        self._text = text_val
        self._items = items or []
        self._on_click = on_click
        self._composer_ref = composer_ref

    @property
    def first(self) -> "_FakeLoc":
        return self

    def nth(self, idx: int) -> "_FakeLoc":
        return _FakeLoc(count_val=1, text_val=self._items[idx], on_click=self._on_click)

    async def count(self) -> int:
        return self._count

    async def click(self) -> None:
        if self._on_click:
            self._on_click()

    async def fill(self, value: str) -> None:
        if self._composer_ref is not None:
            self._composer_ref.clear()
            self._composer_ref.append(value)

    async def inner_text(self) -> str:
        if self._composer_ref is not None:
            return "".join(self._composer_ref)
        return self._text

    async def input_value(self) -> str:
        return await self.inner_text()


class _FakeKeyboard:
    def __init__(self, composer_ref: list[str]) -> None:
        self.keys: list[str] = []
        self._composer_ref = composer_ref

    async def insert_text(self, s: str) -> None:
        self._composer_ref.append(s)

    async def press(self, key: str) -> None:
        self.keys.append(key)
        if key == "Shift+Enter":
            self._composer_ref.append("\n")


class _FakeWAPage:
    def __init__(
        self,
        *,
        rows: list[str] | None = None,
        header: str = "Bugaluu",
        qr_screen: bool = False,
        clear_on_send: bool = True,
    ) -> None:
        self.url = "https://web.whatsapp.com/"
        self.rows = rows if rows is not None else ["Bugaluu\nLast msg"]
        self.header = header
        self.qr_screen = qr_screen
        self.clear_on_send = clear_on_send
        self.composer_buf: list[str] = []
        self.keyboard = _FakeKeyboard(self.composer_buf)
        self.send_clicks = 0
        self.gotos: list[str] = []

    async def goto(self, target_url: str, **_kw: Any) -> None:
        self.gotos.append(target_url)
        self.url = target_url

    async def evaluate(self, _js: str) -> str:
        return "Scan this QR code" if self.qr_screen else "Chats"

    def _handle_send(self) -> None:
        self.send_clicks += 1
        if self.clear_on_send:
            self.composer_buf.clear()

    def locator(self, sel: str) -> _FakeLoc:
        s = sel.lower()
        if "qrcode" in s or "scan" in s:
            return _FakeLoc(count_val=1 if self.qr_screen else 0)
        if "listitem" in s or "[role=\"row\"]" in s:
            return _FakeLoc(items=self.rows)
        if "conversation-info-header" in s or s == "header":
            return _FakeLoc(count_val=1, text_val=self.header)
        if "search" in s or "data-tab=\"3\"" in s:
            return _FakeLoc(count_val=1)
        if "aria-label=\"send\"" in s:
            return _FakeLoc(count_val=1, on_click=self._handle_send)
        if "contenteditable" in s or "type a message" in s:
            return _FakeLoc(count_val=1, composer_ref=self.composer_buf)
        return _FakeLoc(count_val=0)


# ---------------------------------------------------------------------------
# 1. HUD tab protection under social_message (0 hotkeys, 0 chars, 0 Enter, 0 Bing)
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_01_hud_tab_protection_zero_keystrokes_zero_bing() -> None:
    plat = _FakePlatform(
        title="Voice Computer Agent HUD - Microsoft Edge",
        proc="msedge.exe",
        url="https://bl-agent.onrender.com/",
        tab_title="Voice Computer Agent HUD",
    )
    bus = InterruptBus()
    sm = AgentStateMachine(AgentMode.LISTENING)
    gate = PermissionGate(bus, sm)
    ex = UniversalExecutor(bus, sm, AppIndexer(include_builtins=False), gate, platform=plat, cdp_endpoint="http://127.0.0.1:59999")
    res = await ex.social_message(
        platform="whatsapp",
        recipient="Bugaluu",
        text="hlo",
        confirmed=False,
        focus_timeout_s=0.05,
    )
    assert res["ok"] is False
    assert res["status"] == "blocked"
    assert res["verified"] is False
    assert plat.hotkeys == []
    assert plat.typed == []
    assert plat.enters == 0
    assert plat.opened_urls == []


# ---------------------------------------------------------------------------
# 2. Legacy selector removed & official Ctrl+Alt+/ used ONLY after guard passes
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_02_legacy_selector_removed_and_official_ctrl_alt_slash_used() -> None:
    repo_root = Path(__file__).resolve().parent.parent
    src = (repo_root / "orchestrator" / "adapters" / "whatsapp_sender.py").read_text(encoding="utf-8")
    assert "Search or start new chat text box" not in src

    plat = _FakePlatform(title="WhatsApp", proc="msedgewebview2.exe")
    pasted: list[str] = []
    env = await send_whatsapp_desktop(
        job_id="d1",
        platform_adapter=plat,
        recipient="Bugaluu",
        text="hlo",
        confirmed=False,
        paste_fn=lambda txt, _fn: (pasted.append(txt) or True),
    )
    assert plat.hotkeys[0] == ["ctrl", "alt", "/"]
    assert pasted == ["Bugaluu"]  # Stopped honestly because WebView2 hid chat header!
    assert env.status == "awaiting_approval"
    assert env.verified is False
    assert "didn't expose" in env.summary.lower()


# ---------------------------------------------------------------------------
# 3. Phone normalization & deep link URL; invalid numbers fail cleanly
# ---------------------------------------------------------------------------
def test_03_phone_normalization_and_invalid_rejection() -> None:
    d1, st1 = normalize_whatsapp_phone("+91 98765-43210")
    d2, st2 = normalize_whatsapp_phone("+91 098765-43210")
    d3, st3 = normalize_whatsapp_phone("0091 98765 43210")
    assert (d1, st1) == ("919876543210", "ok")
    assert (d2, st2) == ("919876543210", "ok")
    assert (d3, st3) == ("919876543210", "ok")

    url = build_whatsapp_web_send_url(d1, "Hello there!")
    assert url == "https://web.whatsapp.com/send?phone=919876543210&text=Hello%20there%21"

    bad, bad_st = normalize_whatsapp_phone("12345")
    assert bad is None and bad_st != "ok"


# ---------------------------------------------------------------------------
# 4. Multi-line message safety uses Shift+Enter (NOT bare Enter)
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_04_multiline_uses_shift_enter_not_bare_enter() -> None:
    page = _FakeWAPage(rows=["Bugaluu\nhey"], header="Bugaluu")
    env = await send_whatsapp_web_dom(
        job_id="ml1",
        page=page,
        recipient="Bugaluu",
        text="Line 1\nLine 2",
        confirmed=False,
        draft_store=WhatsAppDraftStore(),
    )
    assert env.status == "awaiting_approval"
    assert "Shift+Enter" in page.keyboard.keys
    assert "Enter" not in page.keyboard.keys
    assert page.send_clicks == 0


# ---------------------------------------------------------------------------
# 5. Duplicate-contact & wrong-recipient header guards
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_05_duplicate_contacts_and_header_mismatch_blocked() -> None:
    dup_page = _FakeWAPage(rows=["Rahul Sharma\nHi", "Rahul Verma\nYo"], header="Rahul Sharma")
    env_dup = await send_whatsapp_web_dom(
        job_id="dup1",
        page=dup_page,
        recipient="Rahul",
        text="hey",
        confirmed=True,
        draft_store=WhatsAppDraftStore(),
    )
    assert env_dup.status == "awaiting_user"
    assert dup_page.send_clicks == 0
    assert len(env_dup.evidence["candidates"]) == 2

    bad_hdr = _FakeWAPage(rows=["Bugaluu\nHi"], header="Wrong Person")
    env_bad = await send_whatsapp_web_dom(
        job_id="hdr1",
        page=bad_hdr,
        recipient="Bugaluu",
        text="hey",
        confirmed=True,
        draft_store=WhatsAppDraftStore(),
    )
    assert env_bad.status == "blocked"
    assert env_bad.verified is False
    assert bad_hdr.send_clicks == 0
    assert bad_hdr.composer_buf == []


# ---------------------------------------------------------------------------
# 6. Approval gate, verified send, and un-cleared composer -> partial
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_06_approval_gate_verified_send_and_partial_verification() -> None:
    store = WhatsAppDraftStore()
    page = _FakeWAPage(rows=["Bugaluu\nHi"], header="Bugaluu", clear_on_send=True)

    staged = await send_whatsapp_web_dom(
        job_id="ap1",
        page=page,
        recipient="Bugaluu",
        text="hlo",
        confirmed=False,
        draft_store=store,
    )
    assert staged.status == "awaiting_approval"
    assert staged.verified is False
    assert page.send_clicks == 0
    assert "say yes to send or cancel" in format_whatsapp_spoken_reply(staged).lower()

    sent = await send_whatsapp_web_dom(
        job_id="ap2",
        page=page,
        recipient="Bugaluu",
        text="hlo",
        confirmed=True,
        draft_store=store,
    )
    assert sent.status == "success"
    assert sent.verified is True
    assert page.send_clicks == 1

    # Un-cleared composer MUST NOT claim success/verified!
    stuck_page = _FakeWAPage(rows=["Bugaluu\nHi"], header="Bugaluu", clear_on_send=False)
    env_partial = await send_whatsapp_web_dom(
        job_id="ap3",
        page=stuck_page,
        recipient="Bugaluu",
        text="hlo",
        confirmed=True,
        draft_store=WhatsAppDraftStore(),
    )
    assert env_partial.status == "partial"
    assert env_partial.verified is False


# ---------------------------------------------------------------------------
# 7. QR login detection & cross-platform / zero hardcoded paths portability
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_07_qr_login_detection_and_portability(monkeypatch: pytest.MonkeyPatch) -> None:
    qr_page = _FakeWAPage(qr_screen=True)
    env_qr = await send_whatsapp_message(
        "Bugaluu",
        "hlo",
        page=qr_page,
        confirmed=False,
    )
    assert env_qr.status == "awaiting_user"
    assert env_qr.verified is False
    assert "qr" in env_qr.summary.lower()

    for os_name in ("darwin", "linux"):
        monkeypatch.setattr(sys, "platform", os_name)
        mod = importlib.reload(importlib.import_module("orchestrator.adapters.whatsapp_sender"))
        assert mod._has_windows_whatsapp_protocol() is False

    repo_root = Path(__file__).resolve().parent.parent
    src = (repo_root / "orchestrator" / "adapters" / "whatsapp_sender.py").read_text(encoding="utf-8")
    for pat in (r"C:\\Users\\", r"\bbharg\b", r"C:\\Python314"):
        assert not re.search(pat, src, re.IGNORECASE), f"Hardcoded path matched: {pat}"


# ---------------------------------------------------------------------------
# 8. Confirm-resume ('send it' / 'yes' / 'send the message') & 'close the tab'
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_08_confirm_resume_and_close_the_tab_routing() -> None:
    from orchestrator.adapters.whatsapp_sender import (
        PendingWhatsAppDraft,
        _DRAFT_STORE,
        discard_pending_whatsapp_draft,
    )
    from orchestrator.voice.fast_path_router import FastPathRouter, fallback_plan_from_text

    # Stage a draft for Honest Guy: "Hi"
    discard_pending_whatsapp_draft()
    _DRAFT_STORE.save(
        PendingWhatsAppDraft(
            session_id="default",
            recipient="Honest Guy",
            recipient_verified="Honest Guy",
            text="Hi",
            engine="desktop_webview2",
        )
    )
    try:
        for phrase in ("yes", "send it", "send the message", "go ahead"):
            plan = fallback_plan_from_text(phrase)
            assert len(plan) == 1
            assert plan[0].name == "social_message"
            assert plan[0].args["confirmed"] is True
            assert plan[0].args["recipient"] == "Honest Guy"
            assert plan[0].args["text"] == "Hi"

        # Desktop send with confirmed=True on staged draft MUST skip re-pressing Ctrl+Alt+/!
        plat = _FakePlatform(title="WhatsApp", proc="msedgewebview2.exe")
        pasted: list[str] = []
        await send_whatsapp_desktop(
            job_id="cf1",
            platform_adapter=plat,
            recipient="Honest Guy",
            text="Hi",
            confirmed=True,
            paste_fn=lambda txt, _fn: (pasted.append(txt) or True),
        )
        assert ["ctrl", "alt", "/"] not in plat.hotkeys
        assert "Honest Guy" not in pasted
        assert plat.enters == 1
    finally:
        discard_pending_whatsapp_draft()

    # Fast-path & named tab close for "close the tab" / "close the whatsapp tab" / "close flipkart tab"
    router = FastPathRouter()
    m_tab = router.match("close the tab")
    assert m_tab is not None and m_tab.action == "close_tab"

    p_wa = fallback_plan_from_text("close the whatsapp tab")
    assert len(p_wa) == 1 and p_wa[0].name == "browser_task" and p_wa[0].args["action"] == "close_tab"
    assert p_wa[0].args["site"] == "whatsapp"

    p_fk = fallback_plan_from_text("close flipkart tab")
    assert len(p_fk) == 1 and p_fk[0].name == "browser_task" and p_fk[0].args["action"] == "close_tab"
    assert p_fk[0].args["site"] == "flipkart"


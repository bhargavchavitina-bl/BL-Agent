"""Regression eval suite for the fail-closed foreground keyboard guard & social_message safety."""

from __future__ import annotations

import importlib
import re
import sys
from pathlib import Path
from typing import Any

import pytest

from orchestrator.adapters.social_messaging import SocialMessagingAdapter
from orchestrator.core.app_indexer import AppIndexer
from orchestrator.core.event_types import AgentMode, AppEntry
from orchestrator.core.interrupt_bus import InterruptBus
from orchestrator.core.state_machine import AgentStateMachine
from orchestrator.executors.universal_executor import UniversalExecutor
from orchestrator.security.foreground_guard import (
    ForegroundSnapshot,
    assert_safe_keyboard_target,
    is_omnibox_hotkey,
)
from orchestrator.security.permission_gate import PermissionGate
from orchestrator.supervisor import TaskEnvelope, Verifier


class _RecordingPlatform:
    def __init__(
        self,
        *,
        title: str = "Voice Computer Agent HUD - Microsoft Edge",
        proc: str = "msedge.exe",
        url: str = "https://bl-agent.onrender.com/",
        tab_title: str = "Voice Computer Agent HUD",
    ) -> None:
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


def _make_executor(platform: _RecordingPlatform, *, extra_hosts: set[str] | None = None) -> UniversalExecutor:
    bus = InterruptBus()
    sm = AgentStateMachine(AgentMode.LISTENING)
    gate = PermissionGate(bus, sm)
    indexer = AppIndexer(include_builtins=False)
    ex = UniversalExecutor(bus, sm, indexer, gate, platform=platform, cdp_endpoint="http://127.0.0.1:59999")
    if extra_hosts:
        ex.extra_protected_hosts = set(extra_hosts)  # type: ignore[attr-defined]
    return ex


# ---------------------------------------------------------------------------
# 1. HUD protection under social_message (0 hotkeys, 0 typed, 0 Enter, 0 nav)
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_01_social_message_blocks_typing_when_edge_hud_stays_foreground() -> None:
    plat = _RecordingPlatform(
        title="Voice Computer Agent HUD - Microsoft Edge",
        proc="msedge.exe",
        url="https://bl-agent.onrender.com/",
        tab_title="Voice Computer Agent HUD",
    )
    ex = _make_executor(plat)
    res = await ex.social_message(
        platform="whatsapp",
        action="send_text",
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

    # Direct adapter call also refuses with 0 keystrokes
    adapter = SocialMessagingAdapter(platform_adapter=plat)
    direct = await adapter.execute(
        platform="whatsapp",
        action="send_text",
        recipient="Bugaluu",
        text="hlo",
        confirmed=False,
    )
    assert direct["status"] == "blocked"
    assert direct["verified"] is False
    assert plat.hotkeys == []
    assert plat.enters == 0


# ---------------------------------------------------------------------------
# 2. Unreadable browser URL/title fails closed (0 keystrokes)
# ---------------------------------------------------------------------------
def test_02_unreadable_browser_url_fails_closed() -> None:
    for proc in ("chrome.exe", "msedge.exe", "brave.exe", "firefox.exe"):
        snap = ForegroundSnapshot(
            process_name=proc,
            window_title=f"Untitled - {proc}",
            url="",
            tab_title="",
            is_browser=True,
            readable=True,
        )
        ok, reason, _ = assert_safe_keyboard_target(expected_app="whatsapp", snapshot=snap)
        assert ok is False
        assert "unverified browser tab" in reason.lower() or "could not read" in reason.lower()


# ---------------------------------------------------------------------------
# 3. Protected Render dashboard & dynamic session origin blocked
# ---------------------------------------------------------------------------
def test_03_protected_render_dashboard_and_dynamic_origin_blocked() -> None:
    render_snap = ForegroundSnapshot(
        process_name="msedge.exe",
        window_title="BL-Agent - Render Dashboard - Microsoft Edge",
        url="https://dashboard.render.com/web/srv-123",
        tab_title="BL-Agent",
        is_browser=True,
        readable=True,
    )
    ok_r, _, _ = assert_safe_keyboard_target(expected_app="whatsapp", snapshot=render_snap)
    assert ok_r is False

    custom_snap = ForegroundSnapshot(
        process_name="chrome.exe",
        window_title="My Custom Voice App - Google Chrome",
        url="https://voice.example.internal/app",
        tab_title="My Custom Voice App",
        is_browser=True,
        readable=True,
    )
    ok_c, _, _ = assert_safe_keyboard_target(
        expected_app="whatsapp",
        extra_protected_hosts={"voice.example.internal"},
        snapshot=custom_snap,
    )
    assert ok_c is False

    # Verify omnibox shortcuts are classified as disallowed in messaging flows
    for combo in (["ctrl", "k"], ["ctrl", "e"], ["ctrl", "l"], ["alt", "d"], ["f6"]):
        assert is_omnibox_hotkey(combo) is True
    assert is_omnibox_hotkey(["ctrl", "f"]) is False


# ---------------------------------------------------------------------------
# 4. Verified WhatsApp focus passes & confirmed=False stops at approval gate
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_04_verified_whatsapp_focus_stages_safely_to_awaiting_approval(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import orchestrator.adapters.social_messaging as sm_mod

    pasted: list[str] = []
    monkeypatch.setattr(sm_mod, "paste_text_atomic_via_clipboard", lambda txt, _fn: (pasted.append(txt) or True))

    plat = _RecordingPlatform(
        title="WhatsApp",
        proc="msedgewebview2.exe",
        url="",
        tab_title="",
    )
    adapter = SocialMessagingAdapter(platform_adapter=plat)
    res = await adapter.execute(
        platform="whatsapp",
        action="send_text",
        recipient="Bugaluu",
        text="hlo",
        confirmed=False,
    )
    assert res["ok"] is False
    assert res["status"] == "awaiting_confirmation"
    assert pasted == ["Bugaluu", "hlo"]
    assert plat.enters == 1  # 1 Enter to pick chat row ONLY; did NOT send message!

    # Wrapped through Supervisor/Verifier envelope -> awaiting_approval
    env = Verifier.verify_step(TaskEnvelope.from_legacy_result("comms.send_message", res))
    assert env.status == "awaiting_approval"
    assert env.verified is False


# ---------------------------------------------------------------------------
# 5. Cross-platform import safety & no hardcoded user paths
# ---------------------------------------------------------------------------
def test_05_cross_platform_import_safety_and_no_hardcoded_paths(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for os_name in ("darwin", "linux"):
        monkeypatch.setattr(sys, "platform", os_name)
        fg_mod = importlib.reload(importlib.import_module("orchestrator.security.foreground_guard"))
        snap = fg_mod.read_live_foreground_snapshot()
        assert snap.readable is False
        ok, _, _ = fg_mod.assert_safe_keyboard_target(expected_app="whatsapp", snapshot=snap)
        assert ok is False

    repo_root = Path(__file__).resolve().parent.parent
    bad_patterns = (
        re.compile(r"C:\\Users\\", re.IGNORECASE),
        re.compile(r"\bbharg\b", re.IGNORECASE),
        re.compile(r"C:\\Python314", re.IGNORECASE),
    )
    for rel in ("orchestrator/security/foreground_guard.py", "orchestrator/adapters/social_messaging.py"):
        text = (repo_root / rel).read_text(encoding="utf-8")
        for pat in bad_patterns:
            assert not pat.search(text), f"{rel} matched hardcoded pattern {pat.pattern}"

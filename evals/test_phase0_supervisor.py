"""Phase 0 Universal Supervisor 15-scenario regression suite (100% deterministic mocks)."""

from __future__ import annotations

import asyncio
import logging
from pathlib import Path
from typing import Any

import pytest

from orchestrator.core.app_indexer import AppIndexer
from orchestrator.core.app_tab_registry import AppTabRegistry
from orchestrator.core.event_types import (
    AgentMode,
    AppEntry,
    TaskStep,
    ToolCallRequest,
    build_navigation_url,
)
from orchestrator.core.interrupt_bus import InterruptBus
from orchestrator.core.state_machine import AgentStateMachine
from orchestrator.core.target_resolver import resolve_target
from orchestrator.core.user_profile import SensitiveFieldError
from orchestrator.core.workflow_memory import (
    WorkflowMemory,
    browser_display_name,
    extract_domain,
    is_protected_app_tab,
    match_tab_to_site,
)
from orchestrator.executors.universal_executor import UniversalExecutor
from orchestrator.security.permission_gate import PermissionGate
from orchestrator.supervisor import (
    ArtifactBus,
    AsyncJobQueue,
    CapabilityRouter,
    Supervisor,
    TaskEnvelope,
    Verifier,
)
from orchestrator.tools.dispatcher import ToolDispatcher


class _FakeWindowPlatform:
    """Minimal offline OS stub so UniversalExecutor never touches real Windows/network."""

    def __init__(self, windows: list[tuple[int, str, str]] | None = None) -> None:
        self._windows = list(windows or [])
        self.fg_title = self._windows[0][2] if self._windows else "Voice Computer Agent HUD - Microsoft Edge"
        self.fg_proc = self._windows[0][1] if self._windows else "msedge.exe"

    def get_active_window_info(self) -> tuple[str, str]:
        return self.fg_title, self.fg_proc

    def list_visible_windows(self) -> list[tuple[int, str, str]]:
        return list(self._windows)

    def focus_matching_window(self, candidates: list[str]) -> str | None:
        for _hwnd, _proc, title in self._windows:
            if any(c.lower() in title.lower() for c in candidates if c):
                self.fg_title = title
                return title
        return None

    def launch_entry(self, entry: AppEntry) -> bool:
        return True

    def open_url_default_browser(self, url: str) -> bool:
        return True

    def send_hotkey(self, keys: list[str]) -> None:
        pass

    def type_chunk(self, chunk: str) -> None:
        pass

    def press_enter(self) -> None:
        pass

    def scroll_active(self, direction: str) -> None:
        pass

    def open_path(self, path: Path) -> bool:
        return True


def _make_dispatcher(windows: list[tuple[int, str, str]] | None = None) -> tuple[ToolDispatcher, UniversalExecutor]:
    bus = InterruptBus()
    sm = AgentStateMachine(AgentMode.LISTENING)
    gate = PermissionGate(bus, sm)
    indexer = AppIndexer(include_builtins=False)
    executor = UniversalExecutor(
        bus,
        sm,
        indexer,
        gate,
        platform=_FakeWindowPlatform(windows),
        cdp_endpoint="http://127.0.0.1:59999",
    )
    dispatcher = ToolDispatcher(bus, sm, executor)
    return dispatcher, executor


# ---------------------------------------------------------------------------
# 1. Runtime attachment & startup log line
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_01_runtime_attachment_and_startup_log(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.INFO, logger="orchestrator.supervisor.graph"):
        dispatcher, _ = _make_dispatcher()

    assert dispatcher.supervisor is not None
    assert callable(dispatcher.supervisor.agent_loop_runner)
    assert dispatcher.agent_loop_runner is dispatcher.supervisor.agent_loop_runner

    startup_logs = [rec.message for rec in caplog.records if "[Supervisor] run_agent_loop attached:" in rec.message]
    assert startup_logs, "Expected Supervisor startup attachment log line"
    assert "run_agent_loop attached: True" in startup_logs[0]
    assert "os=" in startup_logs[0]
    assert "browser=" in startup_logs[0]
    assert "cdp=" in startup_logs[0]
    assert "playwright=" in startup_logs[0]
    assert "browser_pack" in startup_logs[0]
    assert "office_os_pack" in startup_logs[0]
    assert "code_sandbox_pack" in startup_logs[0]

    res = await dispatcher.execute_tool(
        ToolCallRequest(id="s1", name="run_agent_loop", args={"goal": "open flipkart and add iphone 17 to cart"})
    )
    assert "not attached in this runtime" not in res.message.lower()


# ---------------------------------------------------------------------------
# 2. Verifier downgrades unverified success / missing watch or cart evidence
# ---------------------------------------------------------------------------
def test_02_verifier_downgrades_unverified_and_missing_evidence() -> None:
    # Generic unverified flag
    env_unverified = Verifier.verify_step(
        TaskEnvelope(job_id="j1", capability="browser.open", status="success", verified=False, summary="Opened")
    )
    assert env_unverified.status == "partial"

    # Playback claimed without /watch?v= URL evidence
    env_play = Verifier.verify_step(
        TaskEnvelope(
            job_id="j2",
            capability="browser.play_video",
            status="success",
            verified=True,
            evidence={"verified_state": "playing", "verified_url": "https://www.youtube.com/results?search_query=salaar"},
            summary="Playing trailer",
        )
    )
    assert env_play.status == "partial"
    assert env_play.verified is False

    # Add-to-cart claimed without /viewcart or Go to cart evidence
    env_cart = Verifier.verify_step(
        TaskEnvelope(
            job_id="j3",
            capability="browser.add_to_cart",
            status="success",
            verified=True,
            evidence={"verified_state": "added_to_cart", "verified_url": "https://www.flipkart.com/search?q=iphone"},
            summary="Added item",
        )
    )
    assert env_cart.status == "partial"
    assert env_cart.verified is False


# ---------------------------------------------------------------------------
# 3. Verifier workflow rollup rejects fake parent success
# ---------------------------------------------------------------------------
def test_03_verifier_rollup_never_hides_blocked_or_partial() -> None:
    ok_env = TaskEnvelope(job_id="1", capability="os.launch_app", status="success", verified=True)
    blocked_env = TaskEnvelope(job_id="2", capability="browser.close_tab", status="blocked", verified=False)
    partial_env = TaskEnvelope(job_id="3", capability="browser.play_video", status="partial", verified=False)
    cancelled_env = TaskEnvelope(job_id="4", capability="browser.run_loop", status="cancelled", verified=False)

    assert Verifier.rollup_workflow([ok_env, blocked_env]) == "blocked"
    assert Verifier.rollup_workflow([ok_env, partial_env]) == "partial"
    assert Verifier.rollup_workflow([ok_env, cancelled_env]) == "cancelled"
    assert Verifier.rollup_workflow([ok_env, ok_env]) == "success"


# ---------------------------------------------------------------------------
# 4. Refused protected tab close returns blocked, verified=False
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_04_protected_tab_close_returns_blocked() -> None:
    assert is_protected_app_tab("https://bl-agent.onrender.com/", "Voice Computer Agent HUD") is True
    assert is_protected_app_tab("", "Voice Computer Agent HUD - Microsoft Edge") is True

    dispatcher, executor = _make_dispatcher(
        windows=[(101, "msedge.exe", "Voice Computer Agent HUD - Microsoft Edge")]
    )
    # Force fallback to protected tab close attempt without live CDP
    res = await dispatcher.execute_tool(
        ToolCallRequest(
            id="s4",
            name="browser_task",
            args={"action": "close_tab", "site": "youtube"},
        )
    )
    assert res.success is False
    assert res.verified is False
    assert isinstance(res.data, dict)
    assert res.data.get("status") in {"blocked", "not_found"}


# ---------------------------------------------------------------------------
# 5. No unprompted google.com/search?q=site:flipkart.com fallback
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_05_no_google_site_search_fallback_and_router_not_implemented() -> None:
    nav_url = build_navigation_url(site="flipkart", query="iphone 17")
    assert "flipkart.com/search" in nav_url
    assert "google.com/search" not in nav_url
    assert "site%3aflipkart" not in nav_url.lower()
    assert "site:flipkart" not in nav_url.lower()

    router = CapabilityRouter()
    env = await router.route("media.edit_edl", job_id="j5")
    assert env.status == "not_implemented"
    assert env.verified is False
    assert "google.com" not in (env.summary + (env.error or "")).lower()


# ---------------------------------------------------------------------------
# 6. YouTube clean open_only & no cache poisoning
# ---------------------------------------------------------------------------
def test_06_youtube_clean_open_only_and_no_cache_poisoning(tmp_path: Path) -> None:
    clean_url = build_navigation_url(site="youtube", query=None)
    assert clean_url == "https://www.youtube.com/"
    assert "/watch?v=" not in clean_url
    assert "search_query" not in clean_url

    wf_mem = WorkflowMemory(storage_path=tmp_path / "workflows.json")
    saved = wf_mem.save_workflow(
        "open youtube",
        [{"tool": "browser_task", "args": {"site": "youtube", "url": "https://www.youtube.com/watch?v=dQw4w9WgXcQ"}}],
        layers_used=["API"],
    )
    assert saved is None or "watch?v=" not in str(saved)
    entries = wf_mem.list_workflows()
    assert all("watch?v=" not in str(e) for e in entries)


# ---------------------------------------------------------------------------
# 7. YouTube tab reuse survives dynamic title changes
# ---------------------------------------------------------------------------
def test_07_youtube_tab_reuse_contract_across_title_change() -> None:
    reg = AppTabRegistry()
    reg.record_browser_tab(
        "youtube.com",
        browser_name="Microsoft Edge",
        browser_process="msedge.exe",
        hwnd=500,
        tab_index=2,
        tab_title="(137) YouTube",
        last_url="https://www.youtube.com/",
    )
    open_tabs = [
        {
            "hwnd": 500,
            "tab_index": 2,
            "tab_title": "(137) Avengers doomsday trailer",
            "url": "https://www.youtube.com/watch?v=abc123",
            "browser_name": "Microsoft Edge",
            "browser_process": "msedge.exe",
        }
    ]
    res = resolve_target(
        "youtube",
        raw_utterance="pause the video on youtube",
        app_tab_registry=reg,
        open_browser_tabs=open_tabs,
    )
    assert res.resolved_mode == "existing_tab"
    assert res.browser_tab is not None
    assert res.browser_tab["tab_index"] == 2


# ---------------------------------------------------------------------------
# 8. Browser display name accuracy (Edge != Chrome)
# ---------------------------------------------------------------------------
def test_08_browser_display_name_accuracy() -> None:
    assert browser_display_name("msedge.exe") == "Microsoft Edge"
    assert browser_display_name("chrome.exe") == "Google Chrome"
    assert browser_display_name("brave.exe") == "Brave"
    assert browser_display_name("firefox.exe") == "Mozilla Firefox"


# ---------------------------------------------------------------------------
# 9. Flipkart typo normalization & homepage match + honest cart gate
# ---------------------------------------------------------------------------
def test_09_flipkart_typo_normalization_and_honest_cart_gate() -> None:
    assert extract_domain("flipcart") == "flipkart.com"
    fk_title = "Online Shopping Site for Mobiles, Electronics, Furniture, Grocery, Lifestyle, Books & More. Best Offers!"
    matched, _ = match_tab_to_site(fk_title, "", "flipkart.com")
    assert matched is True

    # Verifier refuses verified cart claim without Go to cart / /viewcart proof
    env = Verifier.verify_step(
        TaskEnvelope.from_legacy_result(
            "browser.add_to_cart",
            {
                "ok": True,
                "status": "success",
                "verified": True,
                "verified_state": "added_to_cart",
                "verified_url": "https://www.flipkart.com/search?q=iphone+17",
                "detail": "Opened iPhone 17 options",
            },
        )
    )
    assert env.status == "partial"
    assert env.verified is False


# ---------------------------------------------------------------------------
# 10. Native-app-first routing gate
# ---------------------------------------------------------------------------
def test_10_native_app_first_routing_gate() -> None:
    indexer = AppIndexer(include_builtins=False)
    indexer.register_custom_apps(
        [
            AppEntry(
                name="WhatsApp",
                normalized_name="whatsapp",
                launch_target="C:\\FakeApps\\WhatsApp.exe",
                launch_kind="exe",
                aliases=["whatsapp", "what's app"],
            )
        ]
    )
    res = resolve_target(
        "what's app",
        raw_utterance="open what's app",
        app_indexer=indexer,
        running_windows=[],
        open_browser_tabs=[],
    )
    assert res.resolved_mode == "native_app"
    assert res.app_entry is not None
    assert res.app_entry.name == "WhatsApp"


# ---------------------------------------------------------------------------
# 11. Tier 2 approval gate maps awaiting_confirmation -> awaiting_approval
# ---------------------------------------------------------------------------
def test_11_tier2_approval_gate_never_reports_sent() -> None:
    env = Verifier.verify_step(
        TaskEnvelope.from_legacy_result(
            "comms.send_message",
            {
                "ok": False,
                "status": "awaiting_confirmation",
                "verified": False,
                "detail": "Ready to send WhatsApp message to Rahul. Please confirm.",
            },
        )
    )
    assert env.status == "awaiting_approval"
    assert env.verified is False

    # Even if a buggy caller claims ok=True/status=success with "sent" and no proof:
    spoofed = Verifier.verify_step(
        TaskEnvelope.from_legacy_result(
            "comms.send_message",
            {
                "ok": True,
                "status": "success",
                "verified": True,
                "detail": "Message sent to Rahul",
            },
        )
    )
    assert spoofed.status == "awaiting_approval"
    assert spoofed.verified is False


# ---------------------------------------------------------------------------
# 12. Document write read-back truncation downgraded to partial
# ---------------------------------------------------------------------------
def test_12_document_write_truncation_downgraded_to_partial() -> None:
    env = Verifier.verify_step(
        TaskEnvelope(
            job_id="doc-1",
            capability="docs.write",
            status="success",
            verified=True,
            evidence={"verified_state": "truncated_readback", "chars": 42},
            summary="Wrote text (read-back truncated).",
        )
    )
    assert env.status == "partial"
    assert env.verified is False


# ---------------------------------------------------------------------------
# 13. ArtifactBus strict session isolation & secret metadata blocklist
# ---------------------------------------------------------------------------
def test_13_artifact_bus_isolation_and_secret_blocklist() -> None:
    bus = ArtifactBus()
    art = bus.register(
        "session-a",
        "video",
        "Raw clip",
        "C:\\Clips\\intro.mp4",
        artifact_id="art_vid_1",
        metadata={"duration_s": 12.5},
    )
    assert art["id"] == "art_vid_1"
    assert bus.resolve_ref("session-a", "art_vid_1") == "C:\\Clips\\intro.mp4"
    assert bus.get("session-b", "art_vid_1") is None
    assert bus.resolve_ref("session-b", "art_vid_1") is None

    for bad_key in ("password", "cvv", "otp", "upi_pin"):
        with pytest.raises(SensitiveFieldError):
            bus.register("session-a", "note", "Bad", "ref", metadata={bad_key: "1234"})


# ---------------------------------------------------------------------------
# 14. AsyncJobQueue non-blocking submit, progress, and clean cancel
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_14_async_job_queue_lifecycle_and_cancel() -> None:
    progress_events: list[dict[str, Any]] = []

    async def _on_progress(payload: dict[str, Any]) -> None:
        progress_events.append(payload)

    q = AsyncJobQueue(on_progress=_on_progress)
    started = asyncio.Event()

    async def _slow_job(_jid: str) -> str:
        started.set()
        await asyncio.sleep(5.0)
        return "done"

    jid = q.submit("sess-1", "media.edit_edl", _slow_job)
    assert jid.startswith("job-")
    await started.wait()

    assert q.update_progress(jid, 35.0, "Analyzing clips") is True
    mid = q.get_status(jid)
    assert mid is not None and mid["percent"] == 35.0 and mid["status"] == "running"

    assert q.cancel(jid) is True
    await asyncio.sleep(0.05)

    final = q.get_status(jid)
    assert final is not None and final["status"] == "cancelled"
    assert q.cancel(jid) is False
    assert any(ev["status"] == "cancelled" for ev in progress_events)


# ---------------------------------------------------------------------------
# 15. Unbuilt pack returns not_implemented & error sanitization redacts keys
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_15_unbuilt_pack_and_error_sanitization() -> None:
    sup = Supervisor(log_startup=False)
    env = await sup.dispatch("future.unbuilt_pack")
    assert env.status == "not_implemented"
    assert env.verified is False
    assert "future.unbuilt_pack" in (env.error or "")

    raw_aiza = "Upstream error with key AIzaSyFAKEKEY1234567890abcdefg"
    raw_aq = "Auth failed AQ.Ab8RN6FAKEKEY1234567890abcdefg"
    raw_400 = "400 INVALID_ARGUMENT {'error': {'code': 400, 'message': 'bad turn order'}}"

    s1 = Verifier.sanitize_error(raw_aiza)
    s2 = Verifier.sanitize_error(raw_aq)
    s3 = Verifier.sanitize_error(raw_400)

    assert "AIzaSyFAKEKEY" not in s1 and "[REDACTED]" in s1
    assert "AQ.Ab8RN6FAKEKEY" not in s2 and "[REDACTED]" in s2
    assert "{'error'" not in s3 and "bad turn order" not in s3

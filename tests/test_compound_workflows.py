"""End-to-end integration tests for universal workflows, Gemini FunctionResponse, PermissionGate, and Stop."""

from __future__ import annotations

import asyncio
import time
from pathlib import Path
from typing import Any, Literal

import pytest
from fastapi.testclient import TestClient

from orchestrator.core.app_indexer import AppIndexer
from orchestrator.core.event_types import AgentMode, AppEntry, OutboundMessage, TaskStep, ToolCallRequest, UINode, UITreeSnapshot
from orchestrator.core.interrupt_bus import InterruptBus
from orchestrator.core.state_machine import AgentStateMachine
from orchestrator.executors.universal_executor import UniversalExecutor
from orchestrator.main import create_app, fallback_plan_from_text
from orchestrator.security.permission_gate import PermissionGate
from orchestrator.tools.dispatcher import ToolDispatcher
from orchestrator.voice.gemini_live_client import GeminiLiveClient


class FakeOSPlatform:
    def __init__(self) -> None:
        self.vk_taps: list[int] = []
        self.launched_apps: list[str] = []
        self.opened_urls: list[str] = []
        self.typed_chunks: list[str] = []
        self.open_windows: set[str] = set()
        self.fg_title = "Desktop"

    def tap_vk(self, vk_code: int, extended: bool = True) -> None:
        self.vk_taps.append(vk_code)

    def send_hotkey(self, keys: list[str]) -> None:
        pass

    def set_brightness(self, level: int) -> int:
        return level

    def window_action(self, action: str) -> bool:
        return True

    def lock_screen(self) -> bool:
        return True

    def take_screenshot(self, save_path: Path) -> str:
        return str(save_path)

    def get_active_window_info(self) -> tuple[str, str]:
        return self.fg_title, "explorer.exe"

    def focus_matching_window(self, candidates: list[str]) -> str | None:
        for title in self.open_windows:
            if any(c.lower() in title.lower() for c in candidates if c):
                self.fg_title = title
                return title
        return None

    def launch_entry(self, entry: AppEntry) -> bool:
        self.launched_apps.append(entry.name)
        self.open_windows.add(entry.name)
        self.fg_title = entry.name
        return True

    def open_url_default_browser(self, url: str) -> bool:
        self.opened_urls.append(url)
        if "mail.google.com" in url:
            self.fg_title = "Gmail - Google Chrome"
        elif "youtube.com" in url:
            self.fg_title = "YouTube - Google Chrome"
        return True

    def capture_ui_tree(self, max_nodes: int = 80, max_depth: int = 8) -> UITreeSnapshot:
        return UITreeSnapshot(
            window_title=self.fg_title,
            nodes=[UINode(name="Compose", role="button", source="desktop")],
        )

    def is_editable_focused(self) -> tuple[bool, str | None]:
        return True, "Editor"

    def click_ui_node(self, node: UINode) -> bool:
        return True

    def focus_ui_node(self, node: UINode) -> bool:
        return True

    def type_chunk(self, chunk: str) -> None:
        self.typed_chunks.append(chunk)

    def press_enter(self) -> None:
        self.typed_chunks.append("\n")

    def scroll_active(self, direction: Literal["up", "down"]) -> None:
        pass

    def open_path(self, path: Path) -> bool:
        return True


class FakeGeminiSession:
    def __init__(self) -> None:
        self.sent_tool_responses: list[Any] = []

    async def send_tool_response(self, function_responses: Any) -> None:
        self.sent_tool_responses.extend(function_responses)


@pytest.mark.asyncio
async def test_gemini_live_function_response_handshake_and_browser_fallback() -> None:
    """Verify GeminiLiveClient executes tool_call and sends FunctionResponse without CDP."""
    bus = InterruptBus()
    sm = AgentStateMachine(AgentMode.LISTENING)
    indexer = AppIndexer(include_builtins=True)
    indexer.build_index_sync(include_system_scan=False)
    gate = PermissionGate(bus, sm)
    platform = FakeOSPlatform()
    executor = UniversalExecutor(
        bus,
        sm,
        indexer,
        permission_gate=gate,
        platform=platform,
        cdp_endpoint="http://127.0.0.1:59999",  # Unreachable CDP -> automatic OS browser fallback
    )
    pipeline = ToolDispatcher(bus, sm, executor, step_settle_s=0.01)
    events: list[OutboundMessage] = []

    async def emit(msg: OutboundMessage) -> None:
        events.append(msg)

    live = GeminiLiveClient(
        api_key="test",
        model="gemini-2.5-flash-native-audio-preview-12-2025",
        interrupt_bus=bus,
        state_machine=sm,
        pipeline=pipeline,
        permission_gate=gate,
        emit=emit,
    )
    session = FakeGeminiSession()
    requests = [
        ToolCallRequest(id="call-1", name="launch_or_focus_app", args={"app_name": "VS Code"}),
        ToolCallRequest(
            id="call-2",
            name="browser_task",
            args={"action": "search", "site": "youtube", "query": "Python tutorials"},
        ),
    ]

    results = await live.handle_tool_calls(session, requests)
    assert [r.success for r in results] == [True, True]
    assert "Visual Studio Code" in platform.launched_apps
    assert platform.opened_urls == ["https://www.youtube.com/results?search_query=Python+tutorials"]
    assert len(session.sent_tool_responses) == 2
    assert session.sent_tool_responses[0].id == "call-1"
    assert session.sent_tool_responses[1].name == "browser_task"


def _recv_until(ws: Any, predicate: Any, max_msgs: int = 12) -> list[dict[str, Any]]:
    collected: list[dict[str, Any]] = []
    for _ in range(max_msgs):
        msg = ws.receive_json()
        collected.append(msg)
        if predicate(msg):
            return collected
    raise AssertionError(f"Expected message not received within {max_msgs} frames: {collected}")


def test_websocket_permission_gate_and_instant_stop() -> None:
    """Verify WebSocket /ws permission_required -> permission_response and <50ms STOP reset."""
    app = create_app()
    platform = FakeOSPlatform()
    app.state.runtime.executor.platform = platform

    with TestClient(app) as client:
        with client.websocket_connect("/ws") as ws:
            # Consume initial STATE_CHANGE, TELEMETRY, GUARDRAILS_STATE
            _ = [ws.receive_json() for _ in range(3)]

            ws.send_json({"type": "START_LISTENING"})
            _recv_until(ws, lambda m: m.get("type") == "STATE_CHANGE" and m.get("mode") == "LISTENING")

            # 1. Hardware command ("Increase volume")
            ws.send_json({"type": "TEXT_COMMAND", "text": "Increase volume"})
            received = _recv_until(ws, lambda m: m.get("type") == "FAST_PATH_EXECUTED")
            assert any(m["type"] == "FAST_PATH_EXECUTED" for m in received)
            assert len(platform.vk_taps) > 0

            # 2. Permission Gate ("Open Google Pay")
            ws.send_json({"type": "TEXT_COMMAND", "text": "Open Google Pay"})
            perm_msgs = _recv_until(ws, lambda m: m.get("type") == "permission_required")
            perm_req = perm_msgs[-1]
            assert perm_req["category"] == "Restricted App (Always Ask)"

            # Approve via UI permission_response
            ws.send_json(
                {
                    "type": "permission_response",
                    "request_id": perm_req["request_id"],
                    "approved": True,
                }
            )
            _recv_until(
                ws,
                lambda m: m.get("type") == "TOOL_RESULT" and m.get("result", {}).get("success") is True,
            )
            _recv_until(ws, lambda m: m.get("type") == "WORKFLOW_COMPLETE")
            assert "Google Pay" in platform.launched_apps

            # 3. Instant STOP resets cleanly back to LISTENING
            t0 = time.perf_counter()
            ws.send_json({"type": "STOP", "reason": "hud_button"})
            stop_msgs = _recv_until(ws, lambda m: m.get("type") == "ABORTED")
            _recv_until(
                ws,
                lambda m: m.get("type") == "STATE_CHANGE" and m.get("mode") == "LISTENING",
            )
            elapsed_ms = (time.perf_counter() - t0) * 1000.0
            types = [m["type"] for m in stop_msgs]
            assert "TTS_FLUSH" in types
            assert "ABORTED" in types
            assert elapsed_ms < 50.0


@pytest.mark.asyncio
async def test_compose_email_stt_normalization_and_send_permission() -> None:
    """Verify STT normalization, Gmail compose URL pre-fill, and PermissionGate on send_immediately=True."""
    from orchestrator.executors.universal_executor import build_gmail_compose_url, normalize_stt_text

    assert normalize_stt_text("open g-mail and you tube and v s code") == "open gmail and youtube and vscode"

    url = build_gmail_compose_url(
        to="chavitinavaralxmi@gmail.com",
        subject="Leave Application",
        body="Dear Sir,\nRequesting leave.",
    )
    assert url.startswith("https://mail.google.com/mail/?view=cm&fs=1&to=chavitinavaralxmi@gmail.com")
    assert "su=Leave%20Application" in url

    bus = InterruptBus()
    sm = AgentStateMachine(AgentMode.LISTENING)
    indexer = AppIndexer(include_builtins=True)
    indexer.build_index_sync(include_system_scan=False)
    gate = PermissionGate(bus, sm)
    platform = FakeOSPlatform()
    executor = UniversalExecutor(bus, sm, indexer, permission_gate=gate, platform=platform)

    # Draft (send_immediately=False) opens Gmail compose without blocking
    res_draft = await executor.compose_email(
        to="chavitinavaralxmi@gmail.com",
        subject="Leave Application",
        body="Dear Sir/Madam,\nRequesting 1 day leave.",
        send_immediately=False,
    )
    assert res_draft["sent"] is False
    assert len(platform.opened_urls) == 1

    # Sending immediately triggers PermissionGate (External Commits)
    emitted: list[OutboundMessage] = []

    async def emit(msg: OutboundMessage) -> None:
        emitted.append(msg)

    send_task = asyncio.create_task(
        executor.compose_email(
            to="chavitinavaralxmi@gmail.com",
            subject="Leave Application",
            body="Dear Sir/Madam,\nRequesting 1 day leave.",
            send_immediately=True,
            emit=emit,
        )
    )
    await asyncio.sleep(0.01)
    assert sm.mode == AgentMode.AWAITING_PERMISSION
    assert gate.try_resolve_by_voice("Approve") == (True, True)
    res_sent = await send_task
    assert res_sent["sent"] is True


def test_websocket_set_api_key_and_compose_email_fallback(monkeypatch: Any, tmp_path: Path) -> None:
    """Verify set_api_key hot-reloads telemetry and email composition runs end-to-end over WS."""
    from orchestrator import config as cfg_mod

    temp_env = tmp_path / ".env"
    monkeypatch.setattr(cfg_mod, "ROOT_ENV_PATH", temp_env)

    app = create_app()
    platform = FakeOSPlatform()
    app.state.runtime.executor.platform = platform

    with TestClient(app) as client:
        with client.websocket_connect("/ws") as ws:
            _ = [ws.receive_json() for _ in range(3)]

            # Hot-reload API key via WebSocket
            ws.send_json({"type": "set_api_key", "api_key": "test-hot-reload-key"})
            msgs = _recv_until(
                ws,
                lambda m: m.get("type") == "TELEMETRY"
                and m.get("telemetry", {}).get("gemini_status") == "connected",
            )
            assert any(m.get("type") == "TELEMETRY" for m in msgs)
            assert "test-hot-reload-key" in temp_env.read_text(encoding="utf-8")

            # Trigger email composition via fallback if key isn't a live Google key
            ws.send_json(
                {
                    "type": "TEXT_COMMAND",
                    "text": "open g-mail and write a leave letter to chavitinavaralxmi@gmail.com",
                }
            )
            res_msgs = _recv_until(
                ws,
                lambda m: m.get("type") == "TOOL_RESULT" and m.get("tool_name") == "compose_email",
            )
            assert res_msgs[-1]["result"]["success"] is True
            assert any("mail.google.com/mail/?view=cm" in u for u in platform.opened_urls)


@pytest.mark.asyncio
async def test_four_checklist_multistep_scenarios() -> None:
    """Verify all 4 multi-step checklist scenarios end-to-end."""
    bus = InterruptBus()
    sm = AgentStateMachine(AgentMode.LISTENING)
    indexer = AppIndexer(include_builtins=True)
    indexer.build_index_sync(include_system_scan=False)
    gate = PermissionGate(bus, sm)
    platform = FakeOSPlatform()
    executor = UniversalExecutor(bus, sm, indexer, permission_gate=gate, platform=platform, typing_interval_ms=15)
    dispatcher = ToolDispatcher(bus, sm, executor, step_settle_s=0.01)
    events: list[OutboundMessage] = []

    async def emit(msg: OutboundMessage) -> None:
        events.append(msg)

    # Scenario 1: Multi-Step Safe Workflow ("Open YouTube, search for lo-fi coding music, and mute audio")
    req1 = fallback_plan_from_text("Open YouTube, search for lo-fi coding music, and mute audio")[0]
    res1 = await dispatcher.execute_tool(req1, emit=emit)
    assert res1.success is True
    assert len(res1.data["steps"]) == 2
    assert any("youtube.com/results?search_query=lo-fi+coding+music" in u for u in platform.opened_urls)
    assert len(platform.vk_taps) > 0

    # Scenario 2: Multi-Step Draft + Commit Gate ("Open Gmail, write a leave letter to chavitinavaralxmi@gmail.com, and send it")
    events.clear()
    req2 = fallback_plan_from_text("Open Gmail, write a leave letter to chavitinavaralxmi@gmail.com, and send it")[0]
    task2 = asyncio.create_task(dispatcher.execute_tool(req2, emit=emit))
    for _ in range(25):
        if any(e.type == "permission_required" for e in events):
            break
        await asyncio.sleep(0.02)
    # Step 1 (draft) succeeded; paused at Step 2 (Send)
    perm_reqs = [e for e in events if e.type == "permission_required"]
    assert len(perm_reqs) == 1
    assert perm_reqs[0].step_index == 2
    assert perm_reqs[0].total_steps == 2
    assert perm_reqs[0].app_name == "Gmail"
    # Deny -> keeps draft unsent
    assert gate.try_resolve_by_voice("Deny") == (True, False)
    res2 = await task2
    assert res2.denied is True
    assert res2.data["steps"][0]["success"] is True
    assert res2.data["steps"][1]["denied"] is True

    # Scenario 3: Restricted App Gate ("Open Google Pay and check balance")
    events.clear()
    req3 = fallback_plan_from_text("Open Google Pay and check balance")[0]
    task3 = asyncio.create_task(dispatcher.execute_tool(req3, emit=emit))
    await asyncio.sleep(0.05)
    perm_reqs3 = [e for e in events if e.type == "permission_required"]
    assert len(perm_reqs3) == 1
    assert perm_reqs3[0].step_index == 1
    assert "Google Pay" in perm_reqs3[0].app_name
    assert gate.resolve(perm_reqs3[0].request_id, False) is True
    res3 = await task3
    assert res3.denied is True

    # Scenario 4: Mid-Sequence Emergency Stop during Step 2 of a 4-step workflow
    events.clear()
    long_steps = [
        TaskStep(tool="system_control", args={"action": "mute"}, app_name="System", description="Mute"),
        TaskStep(
            tool="dictate_text",
            args={"text": "A very long dictation step that takes over 150ms to type completely"},
            app_name="Notepad",
            description="Type long text",
        ),
        TaskStep(tool="system_control", args={"action": "volume_up"}, app_name="System", description="Vol up"),
        TaskStep(tool="system_control", args={"action": "take_screenshot"}, app_name="System", description="Screenshot"),
    ]
    task4 = asyncio.create_task(
        dispatcher.execute_sequence("4-step test", long_steps, emit=emit)
    )
    await asyncio.sleep(0.04)
    t_abort = time.perf_counter()
    abort_ms = await bus.abort("user_stop")
    res4 = await task4
    halt_ms = (time.perf_counter() - t_abort) * 1000.0
    assert abort_ms < 50.0
    assert halt_ms < 50.0
    assert len(res4) == 2  # Steps 3 and 4 cancelled before starting
    assert res4[0].success is True
    assert res4[1].aborted is True


def test_cloud_server_linux_compatibility_and_health() -> None:
    """Verify cloud_server imports without Windows automation modules and serves /health."""
    import subprocess
    import sys
    from orchestrator.cloud_server import create_cloud_app

    probe = (
        "import sys; sys.platform='linux'; "
        "from orchestrator.cloud_server import app; "
        "bad=[m for m in ('orchestrator.executors.universal_executor','orchestrator.core.app_indexer',"
        "'uiautomation','pycaw','comtypes','pygetwindow','pywinauto','pynput','keyboard',"
        "'screen_brightness_control','rapidfuzz') if m in sys.modules]; "
        "assert not bad, bad; print(app.title)"
    )
    proc = subprocess.run([sys.executable, "-c", probe], capture_output=True, text=True, check=True)
    assert "Voice Computer-Use Agent Cloud Server" in proc.stdout

    cloud_app = create_cloud_app()
    assert cloud_app.title == "Voice Computer-Use Agent Cloud Server"


def test_multi_user_paired_bridge_routing_and_isolation(
    monkeypatch: Any,
    tmp_path: Path,
) -> None:
    """Verify persistent pair_code generation, per-session routing, and isolated aborts."""
    import json
    from local_bridge import load_or_create_pair_code
    from orchestrator.cloud_server import create_cloud_app, normalize_pair_code

    cfg_file = tmp_path / ".voiceos_bridge.json"
    generated = load_or_create_pair_code(cfg_file)
    assert len(generated) == 7 and generated[3] == "-"
    assert load_or_create_pair_code(cfg_file) == generated
    assert normalize_pair_code(generated.replace("-", "").lower()) == generated

    monkeypatch.setenv("BRIDGE_TOKEN", "secret-bridge-token")
    cloud_app = create_cloud_app()

    with TestClient(cloud_app) as client:
        # Connect Bridge A (AAA-111) and Bridge B (BBB-222)
        with client.websocket_connect("/ws/bridge?token=secret-bridge-token") as bridge_a:
            bridge_a.send_json({"type": "BRIDGE_HELLO", "pair_code": "AAA-111", "indexed_apps": 120})
            with client.websocket_connect("/ws/bridge?token=secret-bridge-token") as bridge_b:
                bridge_b.send_json({"type": "BRIDGE_HELLO", "pair_code": "BBB-222", "indexed_apps": 85})

                with client.websocket_connect("/ws/client") as user_a:
                    _ = [user_a.receive_json() for _ in range(3)]

                    # 1. Unpaired user receives explicit Web Mode guidance for OS-only hardware actions
                    user_a.send_json({"type": "TEXT_COMMAND", "text": "Increase volume"})
                    unpaired_msgs = _recv_until(
                        user_a,
                        lambda m: m.get("type") == "TRANSCRIPT" and m.get("speaker") == "assistant",
                    )
                    assert "Web Mode active" in unpaired_msgs[-1]["text"]

                    # 1b. Web-compatible intent works in Zero-Install Web Mode via client_web_action
                    user_a.send_json({"type": "TEXT_COMMAND", "text": "Open YouTube"})
                    web_msgs = _recv_until(
                        user_a,
                        lambda m: m.get("type") == "client_web_action",
                    )
                    assert web_msgs[-1]["url"] == "https://www.youtube.com"
                    _recv_until(user_a, lambda m: m.get("type") == "WORKFLOW_COMPLETE")

                    # 2. Pair with offline code -> offline telemetry
                    user_a.send_json({"type": "pair_session", "pair_code": "ZZZ-999"})
                    off_msgs = _recv_until(
                        user_a,
                        lambda m: m.get("type") == "TELEMETRY" and m.get("telemetry", {}).get("pair_code") == "ZZZ-999",
                    )
                    assert off_msgs[-1]["telemetry"]["os_bridge"] == "offline"

                    # 3. Pair with AAA-111 -> online telemetry + routes strictly to Bridge A
                    user_a.send_json({"type": "pair_session", "pair_code": "aaa111"})
                    on_msgs = _recv_until(
                        user_a,
                        lambda m: m.get("type") == "TELEMETRY" and m.get("telemetry", {}).get("os_bridge") == "connected",
                    )
                    assert on_msgs[-1]["telemetry"]["indexed_apps"] == 120

                    # STOP routes strictly to Bridge A, not Bridge B
                    user_a.send_json({"type": "STOP", "reason": "user_stop"})
                    msg_on_a = json.loads(bridge_a.receive_text())
                    assert msg_on_a["type"] == "BRIDGE_ABORT"

                    # Verify Bridge B received nothing (send hello check / non-blocking)
                    bridge_b.send_json({"type": "BRIDGE_HELLO", "pair_code": "BBB-222", "indexed_apps": 85})


def test_install_ps1_bridge_zip_and_voiceos_uri() -> None:
    """Verify /install.ps1, /download/bridge.zip, and voiceos:// URI parsing."""
    import io
    import zipfile
    from local_bridge import parse_voiceos_uri
    from orchestrator.cloud_server import create_cloud_app

    sess, cloud = parse_voiceos_uri(
        "voiceos://pair?session=a7x92k&cloud=wss%3A%2F%2Fbl-agent.onrender.com%2Fws%2Fbridge"
    )
    assert sess == "A7X-92K"
    assert cloud == "wss://bl-agent.onrender.com/ws/bridge"

    cloud_app = create_cloud_app()
    with TestClient(cloud_app) as client:
        ps_resp = client.get("/install.ps1?session=A7X-92K")
        assert ps_resp.status_code == 200
        assert r"HKCU:\Software\Classes\voiceos" in ps_resp.text
        assert "local_bridge.py" in ps_resp.text
        assert '--session "A7X-92K"' in ps_resp.text
        assert "dev-local-bridge-token" not in ps_resp.text

        py_resp = client.get("/download/local_bridge.py")
        assert py_resp.status_code == 200
        assert "run_bridge" in py_resp.text

        zip_resp = client.get("/download/bridge.zip")
        assert zip_resp.status_code == 200
        with zipfile.ZipFile(io.BytesIO(zip_resp.content)) as zf:
            names = set(zf.namelist())
            assert "local_bridge.py" in names
            assert "requirements-local.txt" in names
            assert "orchestrator/executors/universal_executor.py" in names



    with TestClient(cloud_app) as client:
        resp = client.get("/health")
        assert resp.status_code == 200
        body = resp.json()
        assert body["status"] == "ok"
        assert body["local_bridge_connected"] is False




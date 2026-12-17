"""Cross-platform local desktop bridge daemon & system tray app for BeamLeap / Voice Command Center."""

from __future__ import annotations

import argparse
import asyncio
import hmac
import json
import logging
from logging.handlers import RotatingFileHandler
import os
import platform
import re
import secrets
import sys
import threading
import urllib.error
import urllib.request
import webbrowser
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable
from urllib.parse import parse_qs, urlencode, urlparse

import websockets

from adapters import create_os_adapter, get_beamleap_paths
from orchestrator.config import get_settings
from orchestrator.core.app_indexer import AppIndexer
from orchestrator.core.event_types import AgentMode, ToolCallRequest
from orchestrator.core.interrupt_bus import InterruptBus
from orchestrator.core.state_machine import AgentStateMachine
from orchestrator.core.workflow_memory import WorkflowMemory
from orchestrator.executors.universal_executor import UniversalExecutor
from orchestrator.tools.dispatcher import ToolDispatcher

try:
    import bridge_defaults  # Optional non-secret defaults if packaged
except ImportError:
    bridge_defaults = None  # type: ignore[assignment]

logger = logging.getLogger("local_bridge")

PAIR_CODE_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
DEFAULT_CLOUD_HTTP_URL = "https://bl-agent.onrender.com"
DEFAULT_CLOUD_WS_URL = "wss://bl-agent.onrender.com/ws/bridge"
DEFAULT_LOCAL_PORT = 8765
DEFAULT_LOOPBACK_ORIGINS = (
    "https://bl-agent.onrender.com",
    "http://localhost:5173",
    "http://127.0.0.1:5173",
)
_PAIR_CLEAN_RE = re.compile(r"[^A-Z0-9]")


def resolve_allowed_origins(extra_origins: list[str] | None = None) -> list[str]:
    """Return strict WebSocket Origin allowlist for local loopback mode."""
    raw: list[str] = list(DEFAULT_LOOPBACK_ORIGINS)
    env_raw = os.environ.get("ALLOWED_ORIGINS", "")
    for item in env_raw.split(","):
        cleaned = item.strip().rstrip("/")
        if cleaned:
            raw.append(cleaned)
    for item in extra_origins or ():
        cleaned = item.strip().rstrip("/")
        if cleaned:
            raw.append(cleaned)
    # Deduplicate while preserving order
    seen: set[str] = set()
    ordered: list[str] = []
    for origin in raw:
        if origin not in seen:
            seen.add(origin)
            ordered.append(origin)
    return ordered


def is_frozen() -> bool:
    return bool(getattr(sys, "frozen", False))


def get_user_config_dir() -> Path:
    system = platform.system()
    if system == "Windows":
        base = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
        return Path(base) / "BeamLeap"
    if system == "Darwin":
        return Path.home() / "Library" / "Application Support" / "BeamLeap"
    xdg_cfg = os.environ.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")
    return Path(xdg_cfg) / "BeamLeap"


def get_user_log_path() -> Path:
    system = platform.system()
    if system == "Windows":
        base = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
        return Path(base) / "BeamLeap" / "bridge.log"
    if system == "Darwin":
        return Path.home() / "Library" / "Logs" / "BeamLeap" / "bridge.log"
    xdg_state = os.environ.get("XDG_STATE_HOME") or str(Path.home() / ".local" / "state")
    return Path(xdg_state) / "BeamLeap" / "bridge.log"


def get_default_config_path() -> Path:
    return get_user_config_dir() / "bridge_config.json"


def get_default_ipc_path() -> Path:
    return get_user_config_dir() / "bridge_ipc.json"


DEFAULT_CONFIG_PATH = get_default_config_path()
LEGACY_CONFIG_PATH = Path.home() / ".voiceos_bridge.json"


def setup_windowed_stdio_and_logging(log_path: Path | None = None) -> None:
    """Protect against None stdout/stderr in PyInstaller --windowed mode and configure rotating logs."""
    if sys.stdout is None:
        sys.stdout = open(os.devnull, "w", encoding="utf-8")
    if sys.stderr is None:
        sys.stderr = open(os.devnull, "w", encoding="utf-8")

    target_log = log_path or get_user_log_path()
    target_log.parent.mkdir(parents=True, exist_ok=True)

    handlers: list[logging.Handler] = [
        RotatingFileHandler(
            target_log,
            maxBytes=2 * 1024 * 1024,
            backupCount=3,
            encoding="utf-8",
        )
    ]
    if not is_frozen():
        handlers.append(logging.StreamHandler(sys.stderr))

    root = logging.getLogger()
    root.setLevel(logging.INFO)
    for h in list(root.handlers):
        root.removeHandler(h)
    formatter = logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s")
    for h in handlers:
        h.setFormatter(formatter)
        root.addHandler(h)


def normalize_pair_code(raw: str | None) -> str:
    cleaned = _PAIR_CLEAN_RE.sub("", (raw or "").strip().upper())
    if len(cleaned) == 6:
        return f"{cleaned[:3]}-{cleaned[3:]}"
    return cleaned


def normalize_http_server_url(raw: str | None) -> str:
    val = (raw or "").strip()
    if not val:
        return DEFAULT_CLOUD_HTTP_URL
    if val.startswith("wss://"):
        val = "https://" + val[len("wss://") :]
    elif val.startswith("ws://"):
        val = "http://" + val[len("ws://") :]
    elif not val.startswith(("http://", "https://")):
        val = f"https://{val}"
    val = val.rstrip("/")
    for suffix in ("/ws/bridge", "/ws/client", "/ws"):
        if val.endswith(suffix):
            val = val[: -len(suffix)]
            break
    return val.rstrip("/") or DEFAULT_CLOUD_HTTP_URL


def normalize_ws_bridge_url(raw: str | None) -> str:
    val = (raw or "").strip()
    if not val:
        return DEFAULT_CLOUD_WS_URL
    if val.startswith("https://"):
        val = "wss://" + val[len("https://") :]
    elif val.startswith("http://"):
        val = "ws://" + val[len("http://") :]
    elif not val.startswith(("ws://", "wss://")):
        val = f"wss://{val}"
    val = val.rstrip("/")
    if not val.endswith("/ws/bridge"):
        if val.endswith("/ws"):
            val = f"{val}/bridge"
        else:
            val = f"{val}/ws/bridge"
    return val


def read_bridge_config(config_path: Path | None = None) -> dict[str, Any]:
    target = config_path or get_default_config_path()
    candidates = [target]
    if config_path is None and not target.is_file() and LEGACY_CONFIG_PATH.is_file():
        candidates.append(LEGACY_CONFIG_PATH)

    for candidate in candidates:
        if candidate.is_file():
            try:
                data = json.loads(candidate.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    return data
            except Exception:
                continue
    return {}


def write_bridge_config(data: dict[str, Any], config_path: Path | None = None) -> Path:
    target = config_path or get_default_config_path()
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(data, indent=2), encoding="utf-8")
    if sys.platform != "win32":
        try:
            os.chmod(target, 0o600)
        except OSError:
            pass
    return target


def generate_pair_code() -> str:
    """Generate a 6-character pairing code formatted as XXX-XXX (e.g. A7X-92K)."""
    chars = "".join(secrets.choice(PAIR_CODE_ALPHABET) for _ in range(6))
    return f"{chars[:3]}-{chars[3:]}"


def load_or_create_pair_code(
    config_path: Path | None = None,
    override_code: str | None = None,
) -> str:
    """Load persistent pairing code from user-config JSON or save override/new code."""
    existing_cfg = read_bridge_config(config_path)
    if override_code and override_code.strip():
        norm = normalize_pair_code(override_code)
        write_bridge_config({**existing_cfg, "pair_code": norm}, config_path)
        return norm

    existing = normalize_pair_code(str(existing_cfg.get("pair_code") or ""))
    if existing:
        return existing

    code = generate_pair_code()
    write_bridge_config({**existing_cfg, "pair_code": code}, config_path)
    return code


def resolve_connection_settings(
    *,
    cli_server: str = "",
    cli_token: str = "",
    cli_session: str = "",
    config_path: Path | None = None,
) -> tuple[str, str, str]:
    """Resolve (ws_server_url, token, pair_code) honoring CLI -> env -> config JSON -> defaults."""
    saved = read_bridge_config(config_path)

    env_server = os.environ.get("CLOUD_WS_URL", "").strip()
    saved_server = str(saved.get("cloud_ws_url") or "").strip()
    default_baked_server = (
        str(bridge_defaults.CLOUD_WS_URL).strip()
        if bridge_defaults is not None and getattr(bridge_defaults, "CLOUD_WS_URL", "")
        else ""
    )
    server_url = normalize_ws_bridge_url(
        cli_server.strip() or env_server or saved_server or default_baked_server or DEFAULT_CLOUD_WS_URL
    )

    env_token = os.environ.get("BRIDGE_TOKEN", "").strip()
    saved_token = str(saved.get("bridge_token") or "").strip()
    token = cli_token.strip() or env_token or saved_token or ""

    env_pair = os.environ.get("PAIR_CODE", "").strip()
    override_pair = cli_session.strip() or env_pair or None
    pair_code = load_or_create_pair_code(config_path, override_code=override_pair)
    return server_url, token, pair_code


def claim_bootstrap_session(
    bootstrap_id: str,
    server_url: str,
    *,
    config_path: Path | None = None,
    timeout_s: float = 15.0,
) -> tuple[str, str, str]:
    """Claim a single-use bootstrap token via stdlib urllib and persist credentials locally."""
    base_http = normalize_http_server_url(server_url)
    claim_url = f"{base_http}/api/bootstrap-claim/{bootstrap_id.strip()}"
    req = urllib.request.Request(
        claim_url,
        data=b"",
        method="POST",
        headers={"Accept": "application/json", "User-Agent": "BeamLeap-Agent/1.0"},
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout_s) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        if exc.code == 410:
            raise RuntimeError(
                "This bootstrap link has expired or has already been used. "
                "Generate a fresh link in the web dashboard and retry."
            ) from exc
        if exc.code in {400, 404}:
            raise RuntimeError(
                f"Bootstrap session '{bootstrap_id}' is invalid or unknown (HTTP {exc.code})."
            ) from exc
        raise RuntimeError(f"Bootstrap claim failed with HTTP {exc.code}: {exc.reason}") from exc
    except urllib.error.URLError as exc:
        raise RuntimeError(f"Unable to reach cloud server at {base_http}: {exc.reason}") from exc

    cloud_ws_url = normalize_ws_bridge_url(str(payload.get("cloud_ws_url") or base_http))
    pair_code = normalize_pair_code(str(payload.get("pair_code") or ""))
    bridge_token = str(payload.get("bridge_token") or "").strip()
    if not pair_code or not bridge_token:
        raise RuntimeError("Bootstrap response was incomplete (missing pair_code or bridge_token).")

    existing_cfg = read_bridge_config(config_path)
    write_bridge_config(
        {
            **existing_cfg,
            "cloud_ws_url": cloud_ws_url,
            "pair_code": pair_code,
            "bridge_token": bridge_token,
        },
        config_path,
    )
    return cloud_ws_url, pair_code, bridge_token


def parse_voiceos_uri(uri: str) -> tuple[str | None, str | None]:
    """Parse beamleap:// or voiceos:// pair URI into (session_id, cloud_url)."""
    _bootstrap, _server, session, cloud = parse_voiceos_bootstrap_uri(uri)
    return session, cloud


def parse_voiceos_bootstrap_uri(uri: str) -> tuple[str | None, str | None, str | None, str | None]:
    """Parse beamleap:// or voiceos:// pair URIs supporting bootstrap+server or session+cloud."""
    parsed = urlparse(uri.strip())
    if parsed.scheme.lower() not in {"beamleap", "voiceos"}:
        return None, None, None, None
    qs = parse_qs(parsed.query)
    raw_bootstrap = (qs.get("bootstrap") or [""])[0].strip()
    raw_server = (qs.get("server") or [""])[0].strip()
    raw_session = (qs.get("session") or qs.get("pair_code") or [""])[0]
    raw_cloud = (qs.get("cloud") or [""])[0].strip()
    return (
        raw_bootstrap or None,
        raw_server or None,
        normalize_pair_code(raw_session) if raw_session else None,
        raw_cloud or None,
    )


def register_url_protocol(executable_command: str | None = None) -> bool:
    """Register HKCU\\Software\\Classes\\beamleap protocol handler on Windows."""
    if sys.platform != "win32":
        return False
    import winreg

    cmd = executable_command
    if not cmd:
        if is_frozen():
            cmd = f'"{sys.executable}" "%1"'
        else:
            cmd = f'"{sys.executable}" "{Path(__file__).resolve()}" "%1"'

    for scheme in ("beamleap", "voiceos"):
        with winreg.CreateKey(winreg.HKEY_CURRENT_USER, rf"Software\Classes\{scheme}") as key:
            winreg.SetValueEx(key, "", 0, winreg.REG_SZ, "URL:BeamLeap Desktop Protocol")
            winreg.SetValueEx(key, "URL Protocol", 0, winreg.REG_SZ, "")
        with winreg.CreateKey(
            winreg.HKEY_CURRENT_USER, rf"Software\Classes\{scheme}\shell\open\command"
        ) as cmd_key:
            winreg.SetValueEx(cmd_key, "", 0, winreg.REG_SZ, cmd)
    return True


def _default_tkinter_consent_prompt() -> bool:
    import tkinter as tk

    decision = {"allowed": False}
    root = tk.Tk()
    root.title("BeamLeap — Desktop Control Permission")
    root.geometry("460x240")
    root.resizable(False, False)
    root.configure(bg="#0f172a")
    try:
        root.attributes("-topmost", True)
    except Exception:
        pass

    frame = tk.Frame(root, bg="#0f172a", padx=20, pady=18)
    frame.pack(fill="both", expand=True)

    heading = tk.Label(
        frame,
        text="Allow BeamLeap Desktop Control?",
        font=("Segoe UI", 13, "bold"),
        fg="#f8fafc",
        bg="#0f172a",
        anchor="w",
    )
    heading.pack(fill="x")

    body = tk.Label(
        frame,
        text=(
            "BeamLeap enables your cloud voice assistant to control this computer:\n"
            "• Launching and focusing applications\n"
            "• Adjusting system media and volume\n"
            "• Performing keyboard and mouse automation\n\n"
            "You can pause execution or reset consent anytime from the system tray."
        ),
        font=("Segoe UI", 9),
        fg="#cbd5e1",
        bg="#0f172a",
        justify="left",
        anchor="w",
        wraplength=415,
    )
    body.pack(fill="x", pady=(10, 16))

    btn_row = tk.Frame(frame, bg="#0f172a")
    btn_row.pack(fill="x", side="bottom")

    def on_allow() -> None:
        decision["allowed"] = True
        root.destroy()

    def on_decline() -> None:
        decision["allowed"] = False
        root.destroy()

    decline_btn = tk.Button(
        btn_row,
        text="Decline",
        command=on_decline,
        bg="#1e293b",
        fg="#f8fafc",
        relief="flat",
        padx=14,
        pady=6,
    )
    decline_btn.pack(side="right", padx=(8, 0))

    allow_btn = tk.Button(
        btn_row,
        text="Allow",
        command=on_allow,
        bg="#2563eb",
        fg="#ffffff",
        relief="flat",
        padx=18,
        pady=6,
    )
    allow_btn.pack(side="right")

    root.protocol("WM_DELETE_WINDOW", on_decline)
    root.mainloop()
    return decision["allowed"]


def _terminal_yes_no_consent_prompt() -> bool:
    """Prompt [Y/n] in terminal before enabling desktop control."""
    print(
        "\nBeam Leap Desktop Access Consent\n"
        "Allow Beam Leap to control apps, browser actions, volume/media, UI trees, and local scripts on this device?"
    )
    try:
        answer = input("Allow desktop control? [Y/n]: ").strip().lower()
    except (EOFError, KeyboardInterrupt):
        return False
    return answer in {"", "y", "yes"}


def ensure_desktop_consent(
    config_path: Path | None = None,
    *,
    prompt_fn: Callable[[], bool] | None = None,
    prefer_terminal: bool = False,
) -> bool:
    """Return True if desktop_consent is already granted or user approves consent prompt."""
    cfg = read_bridge_config(config_path)
    if cfg.get("desktop_consent") is True:
        return True

    if prompt_fn is not None:
        chooser = prompt_fn
    elif prefer_terminal or (not is_frozen() and sys.stdin is not None and sys.stdin.isatty()):
        chooser = _terminal_yes_no_consent_prompt
    else:
        chooser = _default_tkinter_consent_prompt

    try:
        allowed = bool(chooser())
    except Exception as exc:
        logger.warning("Consent prompt failed (%s); denying by default.", exc)
        return False

    write_bridge_config({**cfg, "desktop_consent": allowed}, config_path)
    return allowed


def reset_desktop_consent(config_path: Path | None = None) -> None:
    cfg = read_bridge_config(config_path)
    cfg.pop("desktop_consent", None)
    write_bridge_config(cfg, config_path)


def try_forward_to_running_instance(
    payload: dict[str, Any],
    *,
    ipc_path: Path | None = None,
    timeout_s: float = 1.5,
) -> bool:
    """Forward a beamleap:// or focus command to an already-running tray instance over loopback TCP."""
    import socket

    target = ipc_path or get_default_ipc_path()
    if not target.is_file():
        return False
    try:
        info = json.loads(target.read_text(encoding="utf-8"))
        port = int(info["port"])
        token = str(info["token"])
    except Exception:
        return False

    message = json.dumps({"token": token, **payload}).encode("utf-8") + b"\n"
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=timeout_s) as sock:
            sock.sendall(message)
            ack = sock.recv(64).decode("utf-8", errors="ignore").strip()
            return ack == "OK"
    except OSError:
        return False


def create_tray_icon_image(connected: bool = False) -> Any:
    """Generate an in-memory 64x64 RGBA icon for the system tray using Pillow."""
    from PIL import Image, ImageDraw

    img = Image.new("RGBA", (64, 64), (15, 23, 42, 255))
    draw = ImageDraw.Draw(img)
    ring_color = (56, 189, 248, 255) if connected else (148, 163, 184, 255)
    draw.ellipse((6, 6, 58, 58), outline=ring_color, width=5)
    bar_heights = (14, 26, 34, 20)
    bar_color = (74, 222, 128, 255) if connected else (56, 189, 248, 255)
    for idx, height in enumerate(bar_heights):
        x0 = 18 + idx * 8
        y0 = 32 - height // 2
        draw.rounded_rectangle((x0, y0, x0 + 5, y0 + height), radius=2, fill=bar_color)
    return img


@dataclass
class BridgeRuntimeController:
    """Thread-safe shared control state between asyncio bridge worker and pystray tray UI."""

    server_url: str
    token: str
    pair_code: str
    config_path: Path | None = None
    ipc_path: Path | None = None
    status: str = "Waiting"
    paused: bool = False
    tray_icon: Any = None
    loop: asyncio.AbstractEventLoop | None = None
    active_ws: Any = None
    reconnect_event: asyncio.Event | None = None
    stop_event: asyncio.Event | None = None
    interrupt_bus: InterruptBus | None = None
    _lock: threading.Lock = field(default_factory=threading.Lock)

    @property
    def dashboard_url(self) -> str:
        return normalize_http_server_url(self.server_url)

    def set_status(self, status: str) -> None:
        with self._lock:
            self.status = status
        icon = self.tray_icon
        if icon is not None:
            try:
                icon.icon = create_tray_icon_image(connected=(status == "Connected" and not self.paused))
                icon.update_menu()
            except Exception:
                pass

    def toggle_pause(self) -> None:
        with self._lock:
            self.paused = not self.paused
            is_paused = self.paused
        if is_paused and self.interrupt_bus is not None and self.loop is not None:
            self.loop.call_soon_threadsafe(
                lambda: asyncio.create_task(self.interrupt_bus.abort("paused_by_user"))
            )
        icon = self.tray_icon
        if icon is not None:
            try:
                icon.icon = create_tray_icon_image(
                    connected=(self.status == "Connected" and not is_paused)
                )
                icon.update_menu()
            except Exception:
                pass

    def apply_pairing_update(
        self,
        *,
        server_url: str,
        token: str,
        pair_code: str,
    ) -> None:
        with self._lock:
            self.server_url = normalize_ws_bridge_url(server_url)
            self.token = token
            self.pair_code = normalize_pair_code(pair_code)

        if self.loop is not None:
            def _wake() -> None:
                if self.reconnect_event is not None:
                    self.reconnect_event.set()
                if self.active_ws is not None:
                    asyncio.create_task(self.active_ws.close(code=1000, reason="Re-pairing session"))

            self.loop.call_soon_threadsafe(_wake)

    def request_quit(self) -> None:
        if self.loop is not None:
            def _shutdown() -> None:
                if self.stop_event is not None:
                    self.stop_event.set()
                if self.reconnect_event is not None:
                    self.reconnect_event.set()
                if self.active_ws is not None:
                    asyncio.create_task(self.active_ws.close(code=1000, reason="Tray exit"))

            self.loop.call_soon_threadsafe(_shutdown)


async def _start_single_instance_ipc(
    controller: BridgeRuntimeController,
) -> tuple[asyncio.AbstractServer | None, Path | None]:
    ipc_target = controller.ipc_path or get_default_ipc_path()
    ipc_target.parent.mkdir(parents=True, exist_ok=True)
    ipc_secret = secrets.token_urlsafe(24)

    async def _handle_conn(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            raw = await asyncio.wait_for(reader.readline(), timeout=2.0)
            msg = json.loads(raw.decode("utf-8"))
            if not hmac.compare_digest(str(msg.get("token") or ""), ipc_secret):
                writer.write(b"ERR\n")
                await writer.drain()
                return

            uri = str(msg.get("uri") or "").strip()
            bootstrap_id = str(msg.get("bootstrap") or "").strip()
            server_arg = str(msg.get("server") or "").strip()
            session_arg = str(msg.get("session") or "").strip()

            if uri:
                u_boot, u_srv, u_sess, u_cloud = parse_voiceos_bootstrap_uri(uri)
                if u_boot:
                    bootstrap_id = u_boot
                if u_srv:
                    server_arg = u_srv
                if u_sess and not session_arg:
                    session_arg = u_sess
                if u_cloud and not server_arg:
                    server_arg = u_cloud

            if bootstrap_id:
                try:
                    ws_url, new_code, new_tok = await asyncio.to_thread(
                        claim_bootstrap_session,
                        bootstrap_id,
                        server_arg or controller.dashboard_url,
                        config_path=controller.config_path,
                    )
                    controller.apply_pairing_update(
                        server_url=ws_url,
                        token=new_tok,
                        pair_code=new_code,
                    )
                    logger.info("IPC claimed bootstrap -> pair_code=%s", new_code)
                except Exception as exc:
                    logger.warning("IPC bootstrap claim failed: %s", exc)
            elif session_arg or server_arg:
                new_code = load_or_create_pair_code(
                    controller.config_path, override_code=session_arg or None
                )
                controller.apply_pairing_update(
                    server_url=server_arg or controller.server_url,
                    token=controller.token,
                    pair_code=new_code,
                )

            writer.write(b"OK\n")
            await writer.drain()
        except Exception:
            try:
                writer.write(b"ERR\n")
                await writer.drain()
            except Exception:
                pass
        finally:
            writer.close()

    server = await asyncio.start_server(_handle_conn, "127.0.0.1", 0)
    sock = server.sockets[0]
    port = int(sock.getsockname()[1])
    ipc_target.write_text(json.dumps({"port": port, "token": ipc_secret}), encoding="utf-8")
    if sys.platform != "win32":
        try:
            os.chmod(ipc_target, 0o600)
        except OSError:
            pass
    return server, ipc_target


async def _build_bridge_runtime() -> tuple[
    InterruptBus,
    AppIndexer,
    int,
    Any,
    dict[str, Any],
    UniversalExecutor,
    ToolDispatcher,
]:
    settings = get_settings()
    interrupt_bus = InterruptBus()
    state_machine = AgentStateMachine(AgentMode.LISTENING)
    app_indexer = AppIndexer(
        extra_dirs=settings.extra_app_dir_paths,
        match_threshold=settings.app_match_threshold,
    )
    count = await app_indexer.build_index(include_system_scan=(sys.platform == "win32"))
    os_adapter = create_os_adapter()
    capabilities = os_adapter.discover_environment(indexed_apps=count).to_dict()
    executor = UniversalExecutor(
        interrupt_bus=interrupt_bus,
        state_machine=state_machine,
        app_indexer=app_indexer,
        permission_gate=None,
        cdp_endpoint=settings.cdp_endpoint,
        typing_chunk_size=settings.typing_chunk_size,
        typing_interval_ms=settings.typing_interval_ms,
    )
    workflow_memory = WorkflowMemory(get_beamleap_paths().workflows_file)
    dispatcher = ToolDispatcher(
        interrupt_bus,
        state_machine,
        executor,
        os_adapter=os_adapter,
        workflow_memory=workflow_memory,
    )
    return interrupt_bus, app_indexer, count, os_adapter, capabilities, executor, dispatcher


async def _handle_bridge_ws_session(
    ws: Any,
    *,
    interrupt_bus: InterruptBus,
    executor: UniversalExecutor,
    dispatcher: ToolDispatcher,
    os_adapter: Any,
    hello_payload: dict[str, Any] | None = None,
    is_paused_fn: Callable[[], bool] | None = None,
) -> None:
    """Shared WebSocket step/foreground/vision/abort message loop for cloud & local modes."""
    send_lock = asyncio.Lock()

    async def _send_json(obj: dict[str, Any]) -> None:
        async with send_lock:
            await ws.send(json.dumps(obj))

    async def _handle_step(payload: dict[str, Any]) -> None:
        exec_id = str(payload.get("exec_id") or "")
        if is_paused_fn is not None and is_paused_fn():
            await _send_json(
                {
                    "type": "BRIDGE_STEP_RESULT",
                    "exec_id": exec_id,
                    "success": False,
                    "error": "Desktop control is paused in the BeamLeap system tray.",
                }
            )
            return

        wait_for_window = str(payload.get("wait_for_window") or "").strip()
        call = ToolCallRequest.model_validate(payload["call"])
        try:
            interrupt_bus.reset()
            data = await dispatcher._dispatch_atomic(call)
            if wait_for_window:
                await executor.window_manager.wait_for_window_ready(
                    wait_for_window,
                    timeout_s=1.2,
                    poll_interval_s=0.06,
                )
            await _send_json(
                {
                    "type": "BRIDGE_STEP_RESULT",
                    "exec_id": exec_id,
                    "success": True,
                    "data": data,
                }
            )
        except Exception as exc:
            await _send_json(
                {
                    "type": "BRIDGE_STEP_RESULT",
                    "exec_id": exec_id,
                    "success": False,
                    "error": str(exc),
                }
            )

    async for raw in ws:
        msg = json.loads(raw)
        mtype = str(msg.get("type") or "").upper()

        if mtype == "PING":
            await _send_json({"type": "PONG"})
            continue

        if mtype in {"BRIDGE_CLIENT_HELLO", "CLIENT_HELLO", "BRIDGE_HELLO"} and hello_payload is not None:
            await _send_json(hello_payload)
            continue

        if mtype == "BRIDGE_ABORT":
            await interrupt_bus.abort(str(msg.get("reason") or "remote_stop"))
            interrupt_bus.reset()
            continue

        if mtype == "BRIDGE_GET_FOREGROUND":
            exec_id = str(msg.get("exec_id") or "")
            title, proc = await executor.window_manager.get_foreground_context()
            await _send_json(
                {
                    "type": "BRIDGE_FOREGROUND",
                    "exec_id": exec_id,
                    "title": title,
                    "process": proc,
                }
            )
            continue

        if mtype == "BRIDGE_CAPTURE_SCREEN":
            exec_id = str(msg.get("exec_id") or "")
            try:
                shot = await asyncio.to_thread(os_adapter.capture_screen, int(msg.get("max_width") or 1280))
                tree = await asyncio.to_thread(os_adapter.get_ui_tree, 40)
                await _send_json(
                    {
                        "type": "BRIDGE_STEP_RESULT",
                        "exec_id": exec_id,
                        "success": True,
                        "data": {"capture": shot.to_dict(), "ui_tree": tree},
                    }
                )
            except Exception as exc:
                await _send_json(
                    {
                        "type": "BRIDGE_STEP_RESULT",
                        "exec_id": exec_id,
                        "success": False,
                        "error": str(exc),
                    }
                )
            continue

        if mtype == "BRIDGE_EXECUTE_STEP":
            interrupt_bus.register_task(asyncio.create_task(_handle_step(msg)))


async def run_local_loopback_server(
    port: int = DEFAULT_LOCAL_PORT,
    allowed_origins: list[str] | None = None,
    *,
    is_paused_fn: Callable[[], bool] | None = None,
    stop_event: asyncio.Event | None = None,
    ready_event: asyncio.Event | None = None,
    bound_port_out: list[int] | None = None,
) -> None:
    """Run token-free 127.0.0.1 WebSocket server with strict browser Origin validation."""
    from websockets.asyncio.server import serve

    (
        interrupt_bus,
        _app_indexer,
        count,
        os_adapter,
        capabilities,
        executor,
        dispatcher,
    ) = await _build_bridge_runtime()

    origins = resolve_allowed_origins(allowed_origins)
    hello_payload = {
        "type": "BRIDGE_HELLO",
        "mode": "local",
        "pair_code": "",
        "indexed_apps": count,
        "platform": sys.platform,
        "capabilities": capabilities,
    }

    async def _handle_loopback_client(websocket: Any) -> None:
        logger.info("Local browser tab connected to ws://127.0.0.1:%d", port)
        await websocket.send(json.dumps(hello_payload))
        try:
            await _handle_bridge_ws_session(
                websocket,
                interrupt_bus=interrupt_bus,
                executor=executor,
                dispatcher=dispatcher,
                os_adapter=os_adapter,
                hello_payload=hello_payload,
                is_paused_fn=is_paused_fn,
            )
        except websockets.WebSocketException:
            logger.info("Local browser tab disconnected from ws://127.0.0.1:%d", port)

    async with serve(
        _handle_loopback_client,
        "127.0.0.1",
        port,
        origins=origins,  # type: ignore[arg-type]
        ping_interval=20,
        ping_timeout=20,
    ) as server:
        actual_port = port
        if server.sockets:
            actual_port = int(server.sockets[0].getsockname()[1])
        if bound_port_out is not None:
            bound_port_out.append(actual_port)
        ready_msg = f"Beam Leap local agent ready on ws://127.0.0.1:{actual_port} (no token required)"
        logger.info(ready_msg)
        print(ready_msg, flush=True)
        if ready_event is not None:
            ready_event.set()
        if stop_event is not None:
            await stop_event.wait()
        else:
            await asyncio.Future()


async def run_bridge_with_controller(controller: BridgeRuntimeController) -> None:
    loop = asyncio.get_running_loop()
    controller.loop = loop
    controller.reconnect_event = asyncio.Event()
    controller.stop_event = asyncio.Event()

    (
        interrupt_bus,
        _app_indexer,
        count,
        os_adapter,
        capabilities,
        executor,
        dispatcher,
    ) = await _build_bridge_runtime()
    controller.interrupt_bus = interrupt_bus
    logger.info(
        "Indexed %d local apps (pair_code=%s, os=%s, arch=%s, display=%s, layers=%s)",
        count,
        controller.pair_code,
        capabilities.get("os"),
        capabilities.get("arch"),
        capabilities.get("display_server"),
        capabilities.get("available_layers"),
    )
    if capabilities.get("guidance"):
        logger.warning("Platform notice: %s", capabilities["guidance"])

    ipc_server, ipc_file = await _start_single_instance_ipc(controller)
    backoff_s = 2.0

    try:
        while not controller.stop_event.is_set():
            controller.reconnect_event.clear()
            server_url = controller.server_url
            token = controller.token
            pair_code = controller.pair_code

            connect_url = server_url
            if token:
                sep = "&" if "?" in server_url else "?"
                connect_url = f"{server_url}{sep}{urlencode({'token': token})}"

            try:
                controller.set_status("Waiting")
                logger.info("Connecting to cloud bridge at %s ...", server_url)
                async with websockets.connect(connect_url, ping_interval=20, ping_timeout=20) as ws:
                    controller.active_ws = ws
                    hello_payload = {
                        "type": "BRIDGE_HELLO",
                        "pair_code": pair_code,
                        "token": token,
                        "indexed_apps": count,
                        "platform": sys.platform,
                        "capabilities": capabilities,
                    }
                    await ws.send(json.dumps(hello_payload))
                    backoff_s = 2.0
                    controller.set_status("Connected")
                    logger.info("Connected! Laptop '%s' is online.", pair_code)

                    await _handle_bridge_ws_session(
                        ws,
                        interrupt_bus=interrupt_bus,
                        executor=executor,
                        dispatcher=dispatcher,
                        os_adapter=os_adapter,
                        is_paused_fn=lambda: controller.paused,
                    )
            except (OSError, websockets.WebSocketException) as exc:
                controller.set_status("Waiting")
                logger.warning("Bridge connection closed (%s); retrying in %.1fs...", exc, backoff_s)
            finally:
                controller.active_ws = None

            if controller.stop_event.is_set():
                break
            if not controller.reconnect_event.is_set():
                try:
                    await asyncio.wait_for(controller.reconnect_event.wait(), timeout=backoff_s)
                except asyncio.TimeoutError:
                    pass
                backoff_s = min(backoff_s * 1.5, 15.0)
    finally:
        if ipc_server is not None:
            ipc_server.close()
            await ipc_server.wait_closed()
        if ipc_file is not None and ipc_file.is_file():
            try:
                ipc_file.unlink()
            except OSError:
                pass


async def run_bridge(
    server_url: str,
    token: str = "",
    *,
    config_path: Path | None = None,
    session_override: str | None = None,
) -> None:
    """Headless asyncio entrypoint retained cleanly for programmatic/test callers."""
    pair_code = load_or_create_pair_code(config_path, override_code=session_override)
    controller = BridgeRuntimeController(
        server_url=server_url,
        token=token,
        pair_code=pair_code,
        config_path=config_path,
    )
    await run_bridge_with_controller(controller)


def run_with_system_tray(controller: BridgeRuntimeController) -> None:
    """Run the asyncio bridge in a background thread and pystray menu on the main thread."""
    import pystray

    worker_thread = threading.Thread(
        target=lambda: asyncio.run(run_bridge_with_controller(controller)),
        name="beamleap-bridge-asyncio",
        daemon=True,
    )
    worker_thread.start()

    def on_open_dashboard(_icon: Any, _item: Any) -> None:
        webbrowser.open(controller.dashboard_url, new=2)

    def on_toggle_pause(_icon: Any, _item: Any) -> None:
        controller.toggle_pause()

    def on_reset_consent(icon: Any, _item: Any) -> None:
        reset_desktop_consent(controller.config_path)
        if not controller.paused:
            controller.toggle_pause()
        try:
            granted = ensure_desktop_consent(controller.config_path)
        except Exception:
            granted = False
        if granted and controller.paused:
            controller.toggle_pause()
        elif not granted:
            controller.request_quit()
            icon.stop()

    def on_view_workflows(_icon: Any, _item: Any) -> None:
        wf_path = get_beamleap_paths().workflows_file
        wf_mem = WorkflowMemory(wf_path)
        items = wf_mem.list_workflows()
        try:
            import tkinter as tk
            from tkinter import messagebox

            root = tk.Tk()
            root.withdraw()
            summary = (
                "\n".join(f"• {w.get('goal', '')} ({w.get('run_count', 1)}x)" for w in items[:15])
                if items
                else "No saved workflows cached yet."
            )
            messagebox.showinfo(
                "BeamLeap — Saved Workflows",
                f"Cached Workflows ({len(items)}):\n\n{summary}\n\nFile: {wf_path}",
            )
            root.destroy()
        except Exception:
            logger.info("Saved workflows (%d): %s", len(items), wf_path)

    def on_clear_workflows(_icon: Any, _item: Any) -> None:
        WorkflowMemory(get_beamleap_paths().workflows_file).clear_workflows()
        logger.info("Cleared saved workflows from local cache.")

    def on_quit(icon: Any, _item: Any) -> None:
        controller.request_quit()
        icon.stop()

    menu = pystray.Menu(
        pystray.MenuItem(
            lambda _item: f"Status: {'Paused' if controller.paused else controller.status} ({controller.pair_code})",
            None,
            enabled=False,
        ),
        pystray.Menu.SEPARATOR,
        pystray.MenuItem("Open Web Dashboard", on_open_dashboard),
        pystray.MenuItem(
            lambda _item: "Resume Desktop Control" if controller.paused else "Pause Desktop Control",
            on_toggle_pause,
        ),
        pystray.MenuItem(
            "Saved Workflows",
            pystray.Menu(
                pystray.MenuItem("Inspect Saved Workflows", on_view_workflows),
                pystray.MenuItem("Clear Saved Workflows", on_clear_workflows),
            ),
        ),
        pystray.MenuItem("Reset Consent", on_reset_consent),
        pystray.Menu.SEPARATOR,
        pystray.MenuItem("Quit", on_quit),
    )

    icon = pystray.Icon(
        "BeamLeap",
        create_tray_icon_image(connected=False),
        "BeamLeap Desktop Agent",
        menu=menu,
    )
    controller.tray_icon = icon
    icon.run()


def main() -> None:
    setup_windowed_stdio_and_logging()
    parser = argparse.ArgumentParser(description="BeamLeap Desktop Agent")
    parser.add_argument(
        "positional_uri",
        nargs="?",
        default="",
        help="Optional beamleap://pair?... URI passed directly by OS URL handler",
    )
    parser.add_argument(
        "--server",
        default="",
        help="Cloud orchestrator base HTTP or bridge WebSocket URL (default: https://bl-agent.onrender.com)",
    )
    parser.add_argument(
        "--bootstrap",
        default="",
        help="Single-use bootstrap session ID generated by the web dashboard",
    )
    parser.add_argument(
        "--token",
        default="",
        help="Optional admin or per-bridge token",
    )
    parser.add_argument(
        "--session",
        default="",
        help="Explicit pairing session ID (e.g. A7X-92K)",
    )
    parser.add_argument(
        "--uri",
        default="",
        help="Custom beamleap://pair?... URI passed by OS protocol handler",
    )
    parser.add_argument(
        "--headless",
        action="store_true",
        help="Run without system tray UI",
    )
    parser.add_argument(
        "--local",
        action="store_true",
        help="Run as a token-free localhost WebSocket server on ws://127.0.0.1:8765",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=DEFAULT_LOCAL_PORT,
        help="Port for --local loopback server (default: 8765)",
    )
    parser.add_argument(
        "--register-protocol",
        action="store_true",
        help="Register beamleap:// protocol handler in Windows Registry and exit",
    )
    args = parser.parse_args()

    if args.register_protocol:
        ok = register_url_protocol()
        print("Registered beamleap:// protocol handler." if ok else "Protocol registration skipped (Windows only).")
        return

    if args.local:
        if not ensure_desktop_consent(prefer_terminal=True):
            logger.info("Desktop control consent was declined; exiting cleanly.")
            return
        try:
            asyncio.run(run_local_loopback_server(port=args.port))
        except KeyboardInterrupt:
            logger.info("Beam Leap local agent stopped.")
        return

    bootstrap_id = args.bootstrap.strip()
    server_arg = args.server.strip()
    session_arg = args.session.strip()
    token_arg = args.token.strip()
    raw_uri = (args.uri or args.positional_uri or "").strip()

    # Enforce single-instance IPC forwarding when invoked by beamleap:// or repeated launch
    ipc_payload = {
        "uri": raw_uri,
        "bootstrap": bootstrap_id,
        "server": server_arg,
        "session": session_arg,
    }
    if try_forward_to_running_instance(ipc_payload):
        logger.info("Forwarded invocation to existing BeamLeap Desktop Agent instance.")
        return

    if raw_uri:
        uri_bootstrap, uri_server, uri_session, uri_cloud = parse_voiceos_bootstrap_uri(raw_uri)
        if uri_bootstrap:
            bootstrap_id = uri_bootstrap
        if uri_server:
            server_arg = uri_server
        if uri_session and not session_arg:
            session_arg = uri_session
        if uri_cloud and not server_arg:
            server_arg = uri_cloud

    if not ensure_desktop_consent():
        logger.info("Desktop control consent was declined; exiting cleanly.")
        return

    if bootstrap_id:
        try:
            cloud_ws, claimed_pair_code, claimed_token = claim_bootstrap_session(
                bootstrap_id,
                server_arg or DEFAULT_CLOUD_HTTP_URL,
            )
            server_url, token, pair_code = cloud_ws, claimed_token, claimed_pair_code
            logger.info("Claimed bootstrap session -> pair_code=%s", pair_code)
        except RuntimeError as exc:
            logger.error("Bootstrap claim failed: %s", exc)
            print(f"\n[BeamLeap Bootstrap Error] {exc}", file=sys.stderr)
            sys.exit(1)
    else:
        server_url, token, pair_code = resolve_connection_settings(
            cli_server=server_arg,
            cli_token=token_arg,
            cli_session=session_arg,
        )

    controller = BridgeRuntimeController(
        server_url=server_url,
        token=token,
        pair_code=pair_code,
    )

    if args.headless:
        asyncio.run(run_bridge_with_controller(controller))
        return

    try:
        run_with_system_tray(controller)
    except Exception as exc:
        logger.warning("System tray unavailable (%s); falling back to headless mode.", exc)
        asyncio.run(run_bridge_with_controller(controller))


if __name__ == "__main__":
    main()

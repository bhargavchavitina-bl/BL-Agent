"""Universal local computer-use executor: system, apps, browser, UI automation, dictation, and files."""

from __future__ import annotations

import ctypes
import logging
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.parse
import webbrowser
from pathlib import Path
from typing import Any, Literal, Protocol

from rapidfuzz import fuzz

from orchestrator.core.app_indexer import AppIndexer, normalize_app_name
from orchestrator.core.event_types import AgentMode, AppEntry, UINode, UITreeSnapshot, normalize_stt_text
from orchestrator.core.interrupt_bus import InterruptBus, OperationAbortedError
from orchestrator.core.state_machine import AgentStateMachine
from orchestrator.executors.base_executor import BaseExecutor
from orchestrator.executors.window_manager import WindowManager
from orchestrator.security.permission_gate import EmitCallback, PermissionGate

logger = logging.getLogger(__name__)

# Win32 virtual key codes
VK_VOLUME_MUTE = 0xAD
VK_VOLUME_DOWN = 0xAE
VK_VOLUME_UP = 0xAF
VK_MEDIA_NEXT_TRACK = 0xB0
VK_MEDIA_PREV_TRACK = 0xB1
VK_MEDIA_PLAY_PAUSE = 0xB3
VK_MENU = 0x12
VK_TAB = 0x09
VK_CONTROL = 0x11
VK_SHIFT = 0x10
VK_LWIN = 0x5B
VK_RETURN = 0x0D
VK_PRIOR = 0x21  # Page Up
VK_NEXT = 0x22   # Page Down

KEYEVENTF_EXTENDEDKEY = 0x0001
KEYEVENTF_KEYUP = 0x0002

INTERACTIVE_UIA_CONTROLS = {
    "ButtonControl",
    "EditControl",
    "DocumentControl",
    "HyperlinkControl",
    "MenuItemControl",
    "TabItemControl",
    "ComboBoxControl",
    "CheckBoxControl",
    "RadioButtonControl",
    "ListItemControl",
}
EDITABLE_UIA_CONTROLS = {"EditControl", "DocumentControl"}
BROWSER_PROCESS_NAMES = {"chrome.exe", "msedge.exe", "firefox.exe", "brave.exe", "arc.exe"}

KNOWN_FOLDERS: dict[str, Path] = {
    "downloads": Path.home() / "Downloads",
    "documents": Path.home() / "Documents",
    "desktop": Path.home() / "Desktop",
    "pictures": Path.home() / "Pictures",
    "music": Path.home() / "Music",
    "videos": Path.home() / "Videos",
    "home": Path.home(),
}


def build_gmail_compose_url(to: str, subject: str, body: str) -> str:
    """Build a pre-filled Gmail compose URL."""
    q_to = urllib.parse.quote(to.strip(), safe="@.")
    q_su = urllib.parse.quote(subject.strip(), safe="")
    q_body = urllib.parse.quote(body.strip(), safe="")
    return f"https://mail.google.com/mail/?view=cm&fs=1&to={q_to}&su={q_su}&body={q_body}"


def build_navigation_url(
    url: str | None = None,
    query: str | None = None,
    site: str | None = None,
) -> str:
    """Resolve a target URL from explicit URL, site name, and optional search query."""
    if url:
        cleaned = url.strip()
        if not cleaned.startswith(("http://", "https://", "about:", "file://")):
            return f"https://{cleaned}"
        return cleaned

    site_key = (site or "").strip().lower()
    encoded_q = urllib.parse.quote_plus(query.strip()) if query else ""

    if site_key in {"youtube", "yt"}:
        return (
            f"https://www.youtube.com/results?search_query={encoded_q}"
            if encoded_q
            else "https://www.youtube.com"
        )
    if site_key in {"gmail", "mail"}:
        return (
            f"https://mail.google.com/mail/u/0/#search/{encoded_q}"
            if encoded_q
            else "https://mail.google.com/mail/u/0/#inbox?compose=new"
            if query == "compose"
            else "https://mail.google.com"
        )
    if site_key == "github":
        return (
            f"https://github.com/search?q={encoded_q}"
            if encoded_q
            else "https://github.com"
        )
    if site_key in {"google pay", "gpay"}:
        return "https://pay.google.com"
    if site_key in {"google", ""}:
        return (
            f"https://www.google.com/search?q={encoded_q}"
            if encoded_q
            else "https://www.google.com"
        )

    domain = site_key if "." in site_key else f"{site_key}.com"
    if encoded_q:
        return f"https://www.google.com/search?q=site:{urllib.parse.quote_plus(domain)}+{encoded_q}"
    return f"https://{domain}"


class OSPlatformAdapter(Protocol):
    """Testable OS interface for Win32 input, windows, apps, UIA, and browser fallback."""

    def tap_vk(self, vk_code: int, extended: bool = True) -> None: ...
    def send_hotkey(self, keys: list[str]) -> None: ...
    def set_brightness(self, level: int) -> int | None: ...
    def window_action(self, action: str) -> bool: ...
    def lock_screen(self) -> bool: ...
    def take_screenshot(self, save_path: Path) -> str: ...
    def get_active_window_info(self) -> tuple[str, str]: ...
    def focus_matching_window(self, candidates: list[str]) -> str | None: ...
    def launch_entry(self, entry: AppEntry) -> bool: ...
    def open_url_default_browser(self, url: str) -> bool: ...
    def capture_ui_tree(self, max_nodes: int = 80, max_depth: int = 8) -> UITreeSnapshot: ...
    def is_editable_focused(self) -> tuple[bool, str | None]: ...
    def click_ui_node(self, node: UINode) -> bool: ...
    def focus_ui_node(self, node: UINode) -> bool: ...
    def type_chunk(self, chunk: str) -> None: ...
    def press_enter(self) -> None: ...
    def scroll_active(self, direction: Literal["up", "down"]) -> None: ...
    def open_path(self, path: Path) -> bool: ...


class WindowsPlatformAdapter:
    """Thread-safe Windows implementation using Win32 user32.keybd_event, pynput, and UIA."""

    def __init__(self) -> None:
        self._kb: Any = None

    def _keyboard(self) -> Any:
        if self._kb is None:
            from pynput.keyboard import Controller

            self._kb = Controller()
        return self._kb

    def tap_vk(self, vk_code: int, extended: bool = True) -> None:
        if sys.platform != "win32":
            return
        flags_down = KEYEVENTF_EXTENDEDKEY if extended else 0
        flags_up = flags_down | KEYEVENTF_KEYUP
        ctypes.windll.user32.keybd_event(vk_code, 0, flags_down, 0)
        ctypes.windll.user32.keybd_event(vk_code, 0, flags_up, 0)

    def send_hotkey(self, keys: list[str]) -> None:
        if not keys or sys.platform != "win32":
            return
        from pynput.keyboard import Key

        special_map: dict[str, Any] = {
            "ctrl": Key.ctrl,
            "control": Key.ctrl,
            "alt": Key.alt,
            "shift": Key.shift,
            "win": Key.cmd,
            "cmd": Key.cmd,
            "enter": Key.enter,
            "return": Key.enter,
            "tab": Key.tab,
            "esc": Key.esc,
            "escape": Key.esc,
            "space": Key.space,
            "backspace": Key.backspace,
            "delete": Key.delete,
            "up": Key.up,
            "down": Key.down,
            "left": Key.left,
            "right": Key.right,
            "pageup": Key.page_up,
            "pagedown": Key.page_down,
        }
        kb = self._keyboard()
        resolved = [special_map.get(k.lower().strip(), k.lower().strip()) for k in keys]
        pressed: list[Any] = []
        try:
            for k in resolved:
                kb.press(k)
                pressed.append(k)
        finally:
            for k in reversed(pressed):
                kb.release(k)

    def set_brightness(self, level: int) -> int | None:
        if sys.platform != "win32":
            return None
        clamped = max(0, min(100, level))
        try:
            import screen_brightness_control as sbc

            sbc.set_brightness(clamped)
            return clamped
        except Exception as exc:
            logger.warning("Brightness control unavailable: %s", exc)
            return None

    def window_action(self, action: str) -> bool:
        if sys.platform != "win32":
            return False
        if action == "switch":
            self.send_hotkey(["alt", "tab"])
            return True
        try:
            import pygetwindow as gw

            win = gw.getActiveWindow()
            if win is None:
                return False
            if action == "minimize":
                win.minimize()
            elif action == "maximize":
                win.maximize()
            elif action == "close":
                win.close()
            return True
        except Exception as exc:
            logger.warning("window_action(%s) failed: %s", action, exc)
            return False

    def lock_screen(self) -> bool:
        if sys.platform != "win32":
            return False
        return bool(ctypes.windll.user32.LockWorkStation())

    def take_screenshot(self, save_path: Path) -> str:
        save_path.parent.mkdir(parents=True, exist_ok=True)
        try:
            from PIL import ImageGrab

            img = ImageGrab.grab()
            img.save(save_path)
            return str(save_path)
        except Exception:
            # Universal Windows PrintScreen / Snipping shortcut fallback
            self.send_hotkey(["win", "shift", "s"])
            return "Snipping overlay opened (Win+Shift+S)"

    def _pid_to_name(self, pid: int) -> str:
        if not pid or sys.platform != "win32":
            return ""
        handle = ctypes.windll.kernel32.OpenProcess(0x1000, False, pid)
        if not handle:
            return ""
        try:
            buf = ctypes.create_unicode_buffer(260)
            size = ctypes.c_uint(260)
            if ctypes.windll.kernel32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(size)):
                return buf.value.rsplit("\\", 1)[-1]
        finally:
            ctypes.windll.kernel32.CloseHandle(handle)
        return ""

    def get_active_window_info(self) -> tuple[str, str]:
        if sys.platform != "win32":
            return "", ""
        try:
            hwnd = ctypes.windll.user32.GetForegroundWindow()
            if not hwnd:
                return "", ""
            length = ctypes.windll.user32.GetWindowTextLengthW(hwnd)
            buf = ctypes.create_unicode_buffer(length + 1)
            ctypes.windll.user32.GetWindowTextW(hwnd, buf, length + 1)
            pid = ctypes.c_ulong()
            ctypes.windll.user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
            return buf.value.strip(), self._pid_to_name(pid.value)
        except Exception:
            return "", ""

    def focus_matching_window(self, candidates: list[str]) -> str | None:
        if sys.platform != "win32":
            return None
        try:
            import pygetwindow as gw

            norm_candidates = [normalize_app_name(c) for c in candidates if c]
            for win in gw.getAllWindows():
                title = (win.title or "").strip()
                if not title:
                    continue
                norm_title = normalize_app_name(title)
                if any(cand and cand in norm_title for cand in norm_candidates):
                    if win.isMinimized:
                        win.restore()
                    try:
                        win.activate()
                    except Exception:
                        hwnd = getattr(win, "_hWnd", None)
                        if hwnd:
                            ctypes.windll.user32.ShowWindow(hwnd, 9)
                            ctypes.windll.user32.SetForegroundWindow(hwnd)
                    return title
        except Exception as exc:
            logger.debug("focus_matching_window failed: %s", exc)
        return None

    def launch_entry(self, entry: AppEntry) -> bool:
        target = entry.launch_target
        if sys.platform == "win32":
            try:
                os.startfile(target)  # type: ignore[attr-defined]
                return True
            except OSError:
                try:
                    subprocess.Popen(
                        [target],
                        shell=False,
                        creationflags=getattr(subprocess, "DETACHED_PROCESS", 0),
                    )
                    return True
                except OSError as exc:
                    logger.warning("Failed to launch %s: %s", target, exc)
                    return False
        try:
            subprocess.Popen([target])
            return True
        except OSError:
            return False

    def open_url_default_browser(self, url: str) -> bool:
        return webbrowser.open(url, new=2)

    def capture_ui_tree(self, max_nodes: int = 80, max_depth: int = 8) -> UITreeSnapshot:
        if sys.platform != "win32":
            return UITreeSnapshot()
        import uiautomation as auto

        nodes: list[UINode] = []
        with auto.UIAutomationInitializerInThread():
            root = auto.GetForegroundControl()
            if root is None:
                return UITreeSnapshot()
            title = (root.Name or "").strip()
            proc_name = self._pid_to_name(root.ProcessId)
            is_browser = proc_name.lower() in BROWSER_PROCESS_NAMES

            stack: list[tuple[Any, int]] = [(root, 0)]
            while stack and len(nodes) < max_nodes:
                ctrl, depth = stack.pop()
                ctrl_type = getattr(ctrl, "ControlTypeName", "")
                name = (getattr(ctrl, "Name", "") or "").strip()
                if ctrl_type in INTERACTIVE_UIA_CONTROLS and name:
                    rect = getattr(ctrl, "BoundingRectangle", None)
                    bounds = (
                        (int(rect.left), int(rect.top), int(rect.right), int(rect.bottom))
                        if rect and rect.width() > 0 and rect.height() > 0
                        else None
                    )
                    nodes.append(
                        UINode(
                            name=name,
                            role=ctrl_type.replace("Control", "").lower(),
                            control_id=getattr(ctrl, "AutomationId", None) or None,
                            focused=bool(getattr(ctrl, "HasKeyboardFocus", False)),
                            enabled=bool(getattr(ctrl, "IsEnabled", True)),
                            bounds=bounds,
                            source="desktop",
                        )
                    )
                if depth < max_depth:
                    try:
                        for child in reversed(ctrl.GetChildren()):
                            stack.append((child, depth + 1))
                    except Exception:
                        continue

            return UITreeSnapshot(
                window_title=title,
                process_name=proc_name,
                is_browser=is_browser,
                nodes=nodes,
                captured_at_ms=time.time() * 1000.0,
            )

    def is_editable_focused(self) -> tuple[bool, str | None]:
        if sys.platform != "win32":
            return False, None
        try:
            import uiautomation as auto

            with auto.UIAutomationInitializerInThread():
                ctrl = auto.GetFocusedControl()
                if ctrl is None:
                    return False, None
                ctrl_type = getattr(ctrl, "ControlTypeName", "")
                name = (getattr(ctrl, "Name", "") or "").strip() or None
                is_edit = ctrl_type in EDITABLE_UIA_CONTROLS
                if not is_edit:
                    try:
                        vp = ctrl.GetValuePattern()
                        is_edit = vp is not None and not vp.IsReadOnly
                    except Exception:
                        is_edit = False
                return is_edit, name
        except Exception:
            return False, None

    def _find_control(self, node: UINode) -> Any:
        import uiautomation as auto

        root = auto.GetForegroundControl()
        if root is None:
            return None
        if node.control_id:
            found = root.Control(AutomationId=node.control_id, Name=node.name, searchDepth=10)
            if found.Exists(0.2, 0.05):
                return found
        found = root.Control(Name=node.name, searchDepth=10)
        return found if found.Exists(0.3, 0.05) else None

    def click_ui_node(self, node: UINode) -> bool:
        if sys.platform != "win32":
            return False
        import uiautomation as auto

        with auto.UIAutomationInitializerInThread():
            ctrl = self._find_control(node)
            if ctrl is not None:
                try:
                    ctrl.Click(simulateMove=False)
                    return True
                except Exception:
                    pass
            if node.bounds:
                cx = (node.bounds[0] + node.bounds[2]) // 2
                cy = (node.bounds[1] + node.bounds[3]) // 2
                auto.Click(cx, cy)
                return True
        return False

    def focus_ui_node(self, node: UINode) -> bool:
        if sys.platform != "win32":
            return False
        import uiautomation as auto

        with auto.UIAutomationInitializerInThread():
            ctrl = self._find_control(node)
            if ctrl is not None:
                try:
                    ctrl.SetFocus()
                    return True
                except Exception:
                    return self.click_ui_node(node)
        return False

    def type_chunk(self, chunk: str) -> None:
        if not chunk or sys.platform != "win32":
            return
        self._keyboard().type(chunk)

    def press_enter(self) -> None:
        if sys.platform != "win32":
            return
        from pynput.keyboard import Key

        kb = self._keyboard()
        kb.press(Key.enter)
        kb.release(Key.enter)

    def scroll_active(self, direction: Literal["up", "down"]) -> None:
        if sys.platform != "win32":
            return
        from pynput.mouse import Controller as MouseController

        MouseController().scroll(0, 5 if direction == "up" else -5)

    def open_path(self, path: Path) -> bool:
        if sys.platform == "win32":
            os.startfile(str(path))  # type: ignore[attr-defined]
            return True
        return webbrowser.open(path.as_uri())


class UniversalExecutor(BaseExecutor):
    """Unified executor covering system, app launching, web/CDP+fallback, UIA, dictation, and files."""

    def __init__(
        self,
        interrupt_bus: InterruptBus,
        state_machine: AgentStateMachine,
        app_indexer: AppIndexer,
        permission_gate: PermissionGate | None = None,
        platform: OSPlatformAdapter | None = None,
        cdp_endpoint: str = "http://127.0.0.1:9222",
        typing_chunk_size: int = 4,
        typing_interval_ms: int = 14,
    ) -> None:
        super().__init__(interrupt_bus, permission_gate=permission_gate)
        self.state_machine = state_machine
        self.app_indexer = app_indexer
        self.platform: OSPlatformAdapter = platform or WindowsPlatformAdapter()
        self.window_manager = WindowManager(self.interrupt_bus, self.platform)
        self.cdp_endpoint = cdp_endpoint
        self.typing_chunk_size = max(1, typing_chunk_size)
        self.typing_interval_ms = max(1, typing_interval_ms)

        self._playwright: Any = None
        self._browser: Any = None
        self._active_page: Any = None
        self._committed_partial: str = ""

    def reset_dictation_buffer(self) -> None:
        self._committed_partial = ""

    async def _get_foreground_title(self) -> str:
        title, _ = await self.run_blocking_checked(self.platform.get_active_window_info)
        return title

    # ------------------------------------------------------------------
    # 1. system_control
    # ------------------------------------------------------------------
    async def system_control(
        self,
        action: str,
        value: int | None = None,
        *,
        emit: EmitCallback | None = None,
        skip_permission: bool = False,
    ) -> dict[str, Any]:
        gen = self.interrupt_bus.generation
        if not skip_permission:
            fg_title = await self._get_foreground_title()
            await self.check_permission(
                "system_control",
                {"action": action, "value": value},
                active_window_title=fg_title,
                emit=emit,
            )

        # Volume & Media keys use fast, thread-safe Win32 virtual key events
        if action == "volume_up":
            steps = max(1, min(10, (value or 10) // 2))
            for _ in range(steps):
                self.check_abort(gen)
                await self.run_blocking_checked(self.platform.tap_vk, VK_VOLUME_UP, expected_generation=gen)
            return {"action": action, "steps": steps}

        if action == "volume_down":
            steps = max(1, min(10, (value or 10) // 2))
            for _ in range(steps):
                self.check_abort(gen)
                await self.run_blocking_checked(self.platform.tap_vk, VK_VOLUME_DOWN, expected_generation=gen)
            return {"action": action, "steps": steps}

        if action == "volume_set":
            # Reset baseline with mute/down pulses then step up deterministically via VK events
            target = max(0, min(100, int(value if value is not None else 50)))
            steps = round(target / 2)
            for _ in range(50):
                self.check_abort(gen)
                await self.run_blocking_checked(self.platform.tap_vk, VK_VOLUME_DOWN, expected_generation=gen)
            for _ in range(steps):
                self.check_abort(gen)
                await self.run_blocking_checked(self.platform.tap_vk, VK_VOLUME_UP, expected_generation=gen)
            return {"action": action, "level": target}

        if action in {"mute", "unmute"}:
            await self.run_blocking_checked(self.platform.tap_vk, VK_VOLUME_MUTE, expected_generation=gen)
            return {"action": action}

        if action == "media_play_pause":
            await self.run_blocking_checked(self.platform.tap_vk, VK_MEDIA_PLAY_PAUSE, expected_generation=gen)
            return {"action": action}

        if action == "media_next":
            await self.run_blocking_checked(self.platform.tap_vk, VK_MEDIA_NEXT_TRACK, expected_generation=gen)
            return {"action": action}

        if action == "media_prev":
            await self.run_blocking_checked(self.platform.tap_vk, VK_MEDIA_PREV_TRACK, expected_generation=gen)
            return {"action": action}

        if action == "brightness_set":
            target = max(0, min(100, int(value if value is not None else 70)))
            level = await self.run_blocking_checked(self.platform.set_brightness, target, expected_generation=gen)
            return {"action": action, "level": level}

        if action in {"minimize_window", "maximize_window", "close_window", "switch_window"}:
            win_op = action.replace("_window", "")
            ok = await self.run_blocking_checked(self.platform.window_action, win_op, expected_generation=gen)
            return {"action": action, "ok": ok}

        if action == "lock_screen":
            ok = await self.run_blocking_checked(self.platform.lock_screen, expected_generation=gen)
            return {"action": action, "ok": ok}

        if action == "take_screenshot":
            out_path = Path.home() / "Pictures" / "Screenshots" / f"voice_agent_{int(time.time())}.png"
            saved = await self.run_blocking_checked(self.platform.take_screenshot, out_path, expected_generation=gen)
            return {"action": action, "path": saved}

        if action == "open_settings":
            entry = AppEntry(
                name="Settings",
                normalized_name="settings",
                launch_target="ms-settings:",
                launch_type="uri",
            )
            ok = await self.run_blocking_checked(self.platform.launch_entry, entry, expected_generation=gen)
            return {"action": action, "ok": ok}

        raise ValueError(f"Unsupported system_control action: {action}")

    # ------------------------------------------------------------------
    # 2. launch_or_focus_app
    # ------------------------------------------------------------------
    async def launch_or_focus_app(
        self,
        app_name: str,
        *,
        emit: EmitCallback | None = None,
        focus_timeout_s: float = 1.8,
        skip_permission: bool = False,
    ) -> dict[str, Any]:
        gen = self.interrupt_bus.generation
        normalized_app = normalize_stt_text(app_name)
        if not skip_permission:
            fg_title = await self._get_foreground_title()
            await self.check_permission(
                "launch_or_focus_app",
                {"app_name": normalized_app},
                active_window_title=fg_title,
                app_name=normalized_app,
                emit=emit,
            )

        entry = self.app_indexer.resolve(normalized_app)
        candidates = [normalized_app, app_name]
        if entry is not None:
            candidates.extend([entry.name, *entry.aliases])
            if entry.process_hint:
                candidates.append(entry.process_hint.replace(".exe", ""))

        focused = await self.run_blocking_checked(
            self.platform.focus_matching_window,
            candidates,
            expected_generation=gen,
        )
        if focused:
            return {
                "app": entry.name if entry else app_name,
                "status": "focused",
                "window_title": focused,
            }

        if entry is None:
            # Support direct URI / website launch if spoken app looks like a web service or URI
            cleaned = app_name.strip()
            if ":" in cleaned or "." in cleaned:
                entry = AppEntry(
                    name=cleaned,
                    normalized_name=normalize_app_name(cleaned),
                    launch_target=cleaned if ":" in cleaned else f"https://{cleaned}",
                    launch_type="uri",
                )
            else:
                raise ValueError(f"Application '{app_name}' not found in indexed apps.")

        launched = await self.run_blocking_checked(
            self.platform.launch_entry,
            entry,
            expected_generation=gen,
        )
        if not launched:
            raise RuntimeError(f"Failed to launch {entry.name} ({entry.launch_target})")

        ready = await self.window_manager.wait_for_window_ready(
            entry.name,
            timeout_s=focus_timeout_s,
            poll_interval_s=0.08,
        )
        if ready.ready:
            return {
                "app": entry.name,
                "status": "launched_and_focused",
                "window_title": ready.window_title,
                "waited_ms": ready.waited_ms,
            }

        return {
            "app": entry.name,
            "status": "launched",
            "target": entry.launch_target,
        }

    # ------------------------------------------------------------------
    # 3. browser_task (CDP optional + automatic OS browser fallback)
    # ------------------------------------------------------------------
    async def _try_connect_cdp(self) -> Any | None:
        if self._browser is not None:
            try:
                if self._browser.is_connected():
                    return self._browser
            except Exception:
                self._browser = None
        try:
            from playwright.async_api import async_playwright

            if self._playwright is None:
                self._playwright = await async_playwright().start()
            self._browser = await self._playwright.chromium.connect_over_cdp(
                self.cdp_endpoint,
                timeout=1200,
            )
            return self._browser
        except Exception as exc:
            logger.debug("CDP port unavailable (%s); using OS browser fallback", exc)
            return None

    async def browser_task(
        self,
        action: str = "navigate",
        url: str | None = None,
        query: str | None = None,
        site: str | None = None,
        target_description: str | None = None,
        text: str | None = None,
        new_tab: bool = True,
        enter_after: bool = False,
        *,
        emit: EmitCallback | None = None,
        skip_permission: bool = False,
    ) -> dict[str, Any]:
        gen = self.interrupt_bus.generation
        if not skip_permission:
            fg_title = await self._get_foreground_title()
            await self.check_permission(
                "browser_task",
                {
                    "action": action,
                    "url": url,
                    "query": query,
                    "site": site,
                    "target_description": target_description,
                    "text": text,
                },
                active_window_title=fg_title,
                target_control_name=target_description or "",
                app_name=site or "Browser",
                emit=emit,
            )

        # Navigation & search tasks work with CDP or seamlessly fall back to webbrowser.open()
        if action in {"navigate", "search", "open_url"} or (url or query or site):
            normalized_site = normalize_stt_text(site) if site else None
            target_url = build_navigation_url(url=url, query=query, site=normalized_site)
            browser = await self._try_connect_cdp()
            if browser is not None:
                try:
                    contexts = browser.contexts
                    ctx = contexts[0] if contexts else await browser.new_context()
                    page = await ctx.new_page() if (new_tab or not ctx.pages) else ctx.pages[-1]
                    self._active_page = page
                    await page.bring_to_front()
                    await page.goto(target_url, wait_until="domcontentloaded")
                    self.check_abort(gen)
                    return {
                        "mode": "cdp",
                        "url": page.url,
                        "title": await page.title(),
                    }
                except Exception as exc:
                    logger.debug("CDP navigation failed, falling back to OS browser: %s", exc)

            opened = await self.run_blocking_checked(
                self.platform.open_url_default_browser,
                target_url,
                expected_generation=gen,
            )
            return {"mode": "os_browser_fallback", "url": target_url, "opened": opened}

        # Tab & Scroll controls via CDP or universal keyboard shortcuts
        browser = await self._try_connect_cdp()
        if browser is not None and browser.contexts and browser.contexts[0].pages:
            ctx = browser.contexts[0]
            pages = ctx.pages
            page = self._active_page if self._active_page in pages else pages[-1]
            if action == "new_tab":
                self._active_page = await ctx.new_page()
                return {"mode": "cdp", "action": action, "tabs": len(ctx.pages)}
            if action == "close_tab":
                await page.close()
                self._active_page = ctx.pages[-1] if ctx.pages else None
                return {"mode": "cdp", "action": action}
            if action in {"next_tab", "prev_tab"}:
                idx = pages.index(page)
                nxt = pages[(idx + (1 if action == "next_tab" else -1)) % len(pages)]
                await nxt.bring_to_front()
                self._active_page = nxt
                return {"mode": "cdp", "action": action, "url": nxt.url}
            if action in {"scroll_down", "scroll_up"}:
                delta = 650 if action == "scroll_down" else -650
                await page.mouse.wheel(0, delta)
                return {"mode": "cdp", "action": action}
            if action in {"click", "type"} and target_description:
                loc = page.get_by_role("button", name=target_description).or_(
                    page.get_by_role("link", name=target_description)
                ).or_(page.get_by_role("textbox", name=target_description)).first
                await loc.click()
                if action == "type" and text:
                    await self.type_text_chunked(text, enter_after=enter_after, expected_generation=gen)
                return {"mode": "cdp", "action": action, "target": target_description}

        # Universal keyboard/UIA fallback when no CDP port is active
        shortcut_map: dict[str, list[str]] = {
            "new_tab": ["ctrl", "t"],
            "close_tab": ["ctrl", "w"],
            "next_tab": ["ctrl", "tab"],
            "prev_tab": ["ctrl", "shift", "tab"],
            "scroll_down": ["pagedown"],
            "scroll_up": ["pageup"],
        }
        if action in shortcut_map:
            await self.run_blocking_checked(
                self.platform.send_hotkey,
                shortcut_map[action],
                expected_generation=gen,
            )
            return {"mode": "keyboard_fallback", "action": action}

        if action == "play_first_video":
            browser = await self._try_connect_cdp()
            if browser is not None and browser.contexts and browser.contexts[0].pages:
                page = self._active_page or browser.contexts[0].pages[-1]
                video_link = page.locator("a#video-title, ytd-video-renderer a#thumbnail").first
                if await video_link.count() > 0:
                    await video_link.click()
                    return {"mode": "cdp", "action": "play_first_video"}
            # Fallback: focus browser and press Tab/Enter or click matching UIA link
            await self.sleep_checked(0.6, expected_generation=gen)
            try:
                return await self.desktop_interact(
                    action="click",
                    target_description=target_description or "video",
                    skip_permission=True,
                )
            except Exception:
                await self.run_blocking_checked(
                    self.platform.send_hotkey,
                    ["enter"],
                    expected_generation=gen,
                )
                return {"mode": "keyboard_fallback", "action": "play_first_video"}

        if action in {"click", "type", "focus"} and target_description:
            return await self.desktop_interact(
                action=action,
                target_description=target_description,
                text=text,
                enter_after=enter_after,
                emit=emit,
                skip_permission=True,
            )

        raise ValueError(f"Unsupported browser_task action: {action}")

    # ------------------------------------------------------------------
    # 4. desktop_interact (Shortcuts, UI Automation, Chunked Typing)
    # ------------------------------------------------------------------
    async def type_text_chunked(
        self,
        text: str,
        *,
        enter_after: bool = False,
        expected_generation: int | None = None,
    ) -> int:
        gen = expected_generation if expected_generation is not None else self.interrupt_bus.generation
        typed = 0
        for idx in range(0, len(text), self.typing_chunk_size):
            self.check_abort(gen)
            chunk = text[idx : idx + self.typing_chunk_size]
            await self.run_blocking_checked(self.platform.type_chunk, chunk, expected_generation=gen)
            typed += len(chunk)
            await self.sleep_checked(self.typing_interval_ms / 1000.0, expected_generation=gen)
        if enter_after:
            self.check_abort(gen)
            await self.run_blocking_checked(self.platform.press_enter, expected_generation=gen)
        return typed

    def _match_best_node(self, nodes: list[UINode], description: str) -> UINode | None:
        if not nodes:
            return None
        query = description.strip().lower()
        best: UINode | None = None
        best_score = 0.0
        for node in nodes:
            score = float(fuzz.WRatio(query, node.name.lower()))
            if query in node.name.lower():
                score = min(100.0, score + 8.0)
            if score > best_score:
                best_score = score
                best = node
        return best if best_score >= 55.0 else None

    async def desktop_interact(
        self,
        action: str,
        target_description: str | None = None,
        text: str | None = None,
        shortcut: str | None = None,
        enter_after: bool = False,
        *,
        emit: EmitCallback | None = None,
        skip_permission: bool = False,
    ) -> dict[str, Any]:
        gen = self.interrupt_bus.generation
        if not skip_permission:
            fg_title = await self._get_foreground_title()
            await self.check_permission(
                "desktop_interact",
                {
                    "action": action,
                    "target_description": target_description,
                    "text": text,
                    "shortcut": shortcut,
                },
                active_window_title=fg_title,
                target_control_name=target_description or shortcut or "",
                emit=emit,
            )

        if action in {"shortcut", "hotkey"}:
            if not shortcut:
                raise ValueError("shortcut string required for action='shortcut'")
            keys = [k.strip() for k in shortcut.replace("-", "+").split("+") if k.strip()]
            await self.run_blocking_checked(self.platform.send_hotkey, keys, expected_generation=gen)
            return {"action": "shortcut", "keys": keys}

        if action == "scroll":
            direction: Literal["up", "down"] = (
                "up" if target_description and "up" in target_description.lower() else "down"
            )
            await self.run_blocking_checked(self.platform.scroll_active, direction, expected_generation=gen)
            return {"action": "scroll", "direction": direction}

        if action == "type" and not target_description:
            typed = await self.type_text_chunked(
                text or "",
                enter_after=enter_after,
                expected_generation=gen,
            )
            return {"action": "type", "typed_chars": typed}

        if not target_description:
            raise ValueError(f"target_description required for action='{action}'")

        snapshot = await self.run_blocking_checked(self.platform.capture_ui_tree, expected_generation=gen)
        matched = self._match_best_node(snapshot.nodes, target_description)
        if matched is None:
            raise LookupError(
                f"No matching UI control for '{target_description}' in '{snapshot.window_title}'"
            )

        if action == "click":
            ok = await self.run_blocking_checked(self.platform.click_ui_node, matched, expected_generation=gen)
            return {"action": "click", "matched": matched.name, "ok": ok}

        if action == "focus":
            ok = await self.run_blocking_checked(self.platform.focus_ui_node, matched, expected_generation=gen)
            return {"action": "focus", "matched": matched.name, "ok": ok}

        if action == "type":
            await self.run_blocking_checked(self.platform.focus_ui_node, matched, expected_generation=gen)
            typed = 0
            if text:
                typed = await self.type_text_chunked(text, enter_after=enter_after, expected_generation=gen)
            elif enter_after:
                await self.run_blocking_checked(self.platform.press_enter, expected_generation=gen)
            return {"action": "type", "matched": matched.name, "typed_chars": typed}

        raise ValueError(f"Unsupported desktop_interact action: {action}")

    async def app_ui_action(
        self,
        action: str,
        target_description: str | None = None,
        text: str | None = None,
        hotkey: str | None = None,
        enter_after: bool = False,
        app_name: str | None = None,
        *,
        emit: EmitCallback | None = None,
        skip_permission: bool = False,
    ) -> dict[str, Any]:
        """Universal per-app UI Automation, hotkey, and chunked text injection."""
        if app_name:
            await self.window_manager.wait_for_window_ready(app_name, timeout_s=1.2)
        return await self.desktop_interact(
            action=action,
            target_description=target_description,
            text=text,
            shortcut=hotkey,
            enter_after=enter_after,
            emit=emit,
            skip_permission=skip_permission,
        )

    async def dictate_text(
        self,
        text: str | None = None,
        enter_after: bool = False,
        *,
        emit: EmitCallback | None = None,
        skip_permission: bool = False,
    ) -> dict[str, Any]:
        """Either inject chunked dictated text now or enter live DICTATING mode."""
        if text is not None and text != "":
            gen = self.interrupt_bus.generation
            if not skip_permission:
                fg_title = await self._get_foreground_title()
                await self.check_permission(
                    "dictate_text",
                    {"text": text},
                    active_window_title=fg_title,
                    emit=emit,
                )
            typed = await self.type_text_chunked(
                text,
                enter_after=enter_after,
                expected_generation=gen,
            )
            return {"action": "dictate_text", "typed_chars": typed}
        return await self.start_dictation(emit=emit, skip_permission=skip_permission)

    # ------------------------------------------------------------------
    # 5. file_task
    # ------------------------------------------------------------------
    def _resolve_path(self, raw_path: str) -> Path:
        cleaned = raw_path.strip().strip('"')
        low = cleaned.lower()
        for alias, known_path in KNOWN_FOLDERS.items():
            if low == alias:
                return known_path
            if low.startswith(alias + "/") or low.startswith(alias + "\\"):
                rel = cleaned[len(alias) + 1 :]
                return known_path / rel
        return Path(cleaned).expanduser()

    async def file_task(
        self,
        action: str,
        path: str,
        destination: str | None = None,
        *,
        emit: EmitCallback | None = None,
        skip_permission: bool = False,
    ) -> dict[str, Any]:
        gen = self.interrupt_bus.generation
        if not skip_permission:
            fg_title = await self._get_foreground_title()
            await self.check_permission(
                "file_task",
                {"action": action, "path": path, "destination": destination},
                active_window_title=fg_title,
                app_name="File Explorer",
                emit=emit,
            )

        target = self._resolve_path(path)
        if action == "open":
            if not target.exists():
                raise FileNotFoundError(f"Path does not exist: {target}")
            ok = await self.run_blocking_checked(self.platform.open_path, target, expected_generation=gen)
            return {"action": "open", "path": str(target), "ok": ok}

        if action == "create_folder":
            await self.run_blocking_checked(
                lambda: target.mkdir(parents=True, exist_ok=True),
                expected_generation=gen,
            )
            return {"action": "create_folder", "path": str(target)}

        if action == "create_file":
            def _mkfile() -> None:
                target.parent.mkdir(parents=True, exist_ok=True)
                target.touch(exist_ok=True)

            await self.run_blocking_checked(_mkfile, expected_generation=gen)
            return {"action": "create_file", "path": str(target)}

        if action == "move":
            if not destination:
                raise ValueError("destination required for file_task action='move'")
            dest_path = self._resolve_path(destination)

            def _move() -> str:
                dest_path.parent.mkdir(parents=True, exist_ok=True)
                return str(shutil.move(str(target), str(dest_path)))

            moved = await self.run_blocking_checked(_move, expected_generation=gen)
            return {"action": "move", "from": str(target), "to": moved}

        if action == "delete":
            def _delete() -> None:
                if target.is_dir():
                    shutil.rmtree(target)
                elif target.exists():
                    target.unlink()
                else:
                    raise FileNotFoundError(f"Path not found: {target}")

            await self.run_blocking_checked(_delete, expected_generation=gen)
            return {"action": "delete", "path": str(target)}

        if action == "list":
            if not target.exists():
                raise FileNotFoundError(f"Path does not exist: {target}")
            items = await self.run_blocking_checked(
                lambda: sorted(p.name for p in target.iterdir())[:40],
                expected_generation=gen,
            )
            return {"action": "list", "path": str(target), "items": items}

        raise ValueError(f"Unsupported file_task action: {action}")

    # ------------------------------------------------------------------
    # 6. compose_email (Gmail compose URL / active mail + PermissionGate on send)
    # ------------------------------------------------------------------
    async def compose_email(
        self,
        to: str,
        subject: str,
        body: str,
        send_immediately: bool = False,
        *,
        emit: EmitCallback | None = None,
        skip_permission: bool = False,
    ) -> dict[str, Any]:
        gen = self.interrupt_bus.generation
        if not skip_permission:
            fg_title = await self._get_foreground_title()
            await self.check_permission(
                "compose_email",
                {
                    "to": to,
                    "subject": subject,
                    "body": body,
                    "send_immediately": send_immediately,
                },
                active_window_title=fg_title,
                app_name="Gmail",
                emit=emit,
            )

        compose_url = build_gmail_compose_url(to=to, subject=subject, body=body)
        browser = await self._try_connect_cdp()
        sent = False
        mode = "os_browser_fallback"

        if browser is not None:
            try:
                contexts = browser.contexts
                ctx = contexts[0] if contexts else await browser.new_context()
                page = await ctx.new_page()
                self._active_page = page
                await page.bring_to_front()
                await page.goto(compose_url, wait_until="domcontentloaded")
                self.check_abort(gen)
                mode = "cdp"
                if send_immediately:
                    send_btn = page.get_by_role("button", name="Send").first
                    if await send_btn.count() > 0:
                        await send_btn.click()
                        sent = True
            except Exception as exc:
                logger.debug("CDP compose_email fell back to OS browser: %s", exc)
                mode = "os_browser_fallback"

        if mode == "os_browser_fallback":
            await self.run_blocking_checked(
                self.platform.open_url_default_browser,
                compose_url,
                expected_generation=gen,
            )
            if send_immediately:
                await self.sleep_checked(1.2, expected_generation=gen)
                await self.run_blocking_checked(
                    self.platform.send_hotkey,
                    ["ctrl", "enter"],
                    expected_generation=gen,
                )
                sent = True

        return {
            "mode": mode,
            "to": to,
            "subject": subject,
            "compose_url": compose_url,
            "sent": sent,
        }

    # ------------------------------------------------------------------
    # 7. start_dictation & live streaming dictation
    # ------------------------------------------------------------------
    async def start_dictation(
        self,
        *,
        emit: EmitCallback | None = None,
        skip_permission: bool = False,
    ) -> dict[str, Any]:
        fg_title = await self._get_foreground_title()
        if not skip_permission:
            await self.check_permission(
                "start_dictation",
                {},
                active_window_title=fg_title,
                emit=emit,
            )
        editable, label = await self.run_blocking_checked(self.platform.is_editable_focused)
        target = label or fg_title or "active_cursor"
        await self.state_machine.to_dictating(target=target)
        return {
            "mode": AgentMode.DICTATING.value,
            "target": target,
            "verified_editable": editable,
        }

    async def stream_dictation(self, text: str, is_final: bool) -> int:
        if not self.state_machine.is_dictating:
            return 0
        cleaned = text.strip()
        if not cleaned:
            return 0

        gen = self.interrupt_bus.generation
        if self.interrupt_bus.is_aborted(gen):
            return 0

        to_type = ""
        if is_final:
            if self._committed_partial and cleaned.startswith(self._committed_partial):
                to_type = cleaned[len(self._committed_partial) :] + " "
            else:
                to_type = cleaned + " "
            self.reset_dictation_buffer()
        else:
            if cleaned.startswith(self._committed_partial):
                to_type = cleaned[len(self._committed_partial) :]
                self._committed_partial = cleaned
            else:
                return 0

        if not to_type:
            return 0

        try:
            with self.interrupt_bus.track_current_task():
                return await self.type_text_chunked(to_type, expected_generation=gen)
        except OperationAbortedError:
            self.reset_dictation_buffer()
            return 0

    async def close(self) -> None:
        if self._browser is not None:
            try:
                await self._browser.close()
            except Exception:
                pass
            self._browser = None
        if self._playwright is not None:
            try:
                await self._playwright.stop()
            except Exception:
                pass
            self._playwright = None

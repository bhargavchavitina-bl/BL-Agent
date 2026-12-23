"""Universal local computer-use executor: system, apps, browser, UI automation, dictation, and files."""

from __future__ import annotations

import asyncio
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
from difflib import SequenceMatcher
from pathlib import Path
from typing import Any, Literal, Protocol

try:
    from rapidfuzz import fuzz
except ImportError:
    fuzz = None  # type: ignore[assignment]

from orchestrator.adapters.clipboard_utils import paste_text_atomic_via_clipboard
from orchestrator.adapters.document_writer import write_to_notepad, write_to_word
from orchestrator.adapters.social_messaging import (
    PLATFORM_DOMAINS,
    PLATFORM_URLS,
    SocialMessagingAdapter,
    normalize_social_platform,
)
from orchestrator.core.app_indexer import AppIndexer, normalize_app_name
from orchestrator.core.app_tab_registry import AppTabRegistry, _is_placeholder_tab_title
from orchestrator.core.event_types import (
    AgentMode,
    AppEntry,
    UINode,
    UITreeSnapshot,
    build_gmail_compose_url,
    build_navigation_url,
    normalize_stt_text,
)
from orchestrator.core.interrupt_bus import InterruptBus, OperationAbortedError
from orchestrator.core.state_machine import AgentStateMachine
from orchestrator.core.target_resolver import (
    ActionIntent,
    classify_action_intent,
    detect_target_overrides,
    guard_explicit_new_tab,
    resolve_target,
)
from orchestrator.core.workflow_memory import (
    ActiveTabContext,
    browser_display_name,
    extract_domain,
    is_blank_new_tab,
    is_protected_app_tab,
    is_protected_dashboard_tab,
    match_tab_to_site,
    normalize_tab_title,
    rank_tab_candidates,
    resolve_target_site,
)
from orchestrator.executors.base_executor import BaseExecutor
from orchestrator.executors.platform_adapters import (
    launch_posix_app,
    run_posix_system_volume,
)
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
            # Dynamic Store/UWP/MSIX launch via explorer.exe shell:AppsFolder\<AppID>
            if entry.launch_type == "uwp" or target.lower().startswith("shell:appsfolder\\"):
                try:
                    subprocess.Popen(
                        ["explorer.exe", target],
                        shell=False,
                        creationflags=getattr(subprocess, "DETACHED_PROCESS", 0),
                    )
                    return True
                except OSError as exc:
                    logger.warning("Failed to launch UWP app %s: %s", target, exc)
                    return False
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
        ok, _msg = launch_posix_app(
            entry.name if target.lower().endswith(".exe") else target
        )
        return ok

    def open_url_default_browser(self, url: str) -> bool:
        return webbrowser.open(url, new=2)

    def get_active_window_hwnd(self) -> int | None:
        if sys.platform != "win32":
            return None
        try:
            hwnd = int(ctypes.windll.user32.GetForegroundWindow())
            return hwnd if hwnd else None
        except Exception:
            return None

    def focus_hwnd(self, hwnd: int) -> str | None:
        if sys.platform != "win32" or not hwnd:
            return None
        try:
            if not ctypes.windll.user32.IsWindow(hwnd):
                return None
            ctypes.windll.user32.ShowWindow(hwnd, 9)
            ctypes.windll.user32.SetForegroundWindow(hwnd)
            length = ctypes.windll.user32.GetWindowTextLengthW(hwnd)
            if length > 0:
                buf = ctypes.create_unicode_buffer(length + 1)
                ctypes.windll.user32.GetWindowTextW(hwnd, buf, length + 1)
                return buf.value.strip()
        except Exception as exc:
            logger.debug("focus_hwnd failed: %s", exc)
        return None

    def _find_browser_root(self, hwnd: int | None = None) -> Any:
        if sys.platform != "win32":
            return None
        import uiautomation as auto

        if hwnd and ctypes.windll.user32.IsWindow(hwnd):
            try:
                return auto.ControlFromHandle(hwnd)
            except Exception:
                pass
        root = auto.GetForegroundControl()
        if root is not None:
            proc_name = self._pid_to_name(root.ProcessId).lower()
            if proc_name in BROWSER_PROCESS_NAMES:
                return root
        return None

    def list_browser_tabs(self, hwnd: int | None = None) -> list[dict[str, Any]]:
        """List non-dashboard UIA TabItem controls for the active/tracked browser window."""
        if sys.platform != "win32":
            return []
        import uiautomation as auto

        tabs: list[dict[str, Any]] = []
        with auto.UIAutomationInitializerInThread():
            root = self._find_browser_root(hwnd)
            if root is None:
                return []
            stack: list[tuple[Any, int]] = [(root, 0)]
            seen: set[str] = set()
            while stack and len(tabs) < 40:
                ctrl, depth = stack.pop()
                ctrl_type = getattr(ctrl, "ControlTypeName", "")
                if ctrl_type == "TabItemControl":
                    name = (getattr(ctrl, "Name", "") or "").strip()
                    if name and name not in seen and not is_protected_dashboard_tab(name, ""):
                        seen.add(name)
                        selected = False
                        try:
                            sel_pat = ctrl.GetSelectionItemPattern()
                            selected = bool(getattr(sel_pat, "IsSelected", False))
                        except Exception:
                            pass
                        tabs.append({"name": name, "hwnd": int(getattr(root, "NativeWindowHandle", 0) or 0), "selected": selected})
                if depth < 7:
                    try:
                        for child in reversed(ctrl.GetChildren()):
                            stack.append((child, depth + 1))
                    except Exception:
                        pass
        return tabs

    def select_browser_tab(self, match_candidates: list[str], hwnd: int | None = None) -> str | None:
        """Select a non-dashboard TabItem matching candidates (never touching the dashboard tab)."""
        if sys.platform != "win32":
            return None
        import uiautomation as auto

        norm_candidates = [c.strip().lower() for c in match_candidates if c and c.strip()]
        with auto.UIAutomationInitializerInThread():
            root = self._find_browser_root(hwnd)
            if root is None:
                return None
            stack: list[tuple[Any, int]] = [(root, 0)]
            matched_ctrl: Any = None
            matched_name: str = ""
            while stack:
                ctrl, depth = stack.pop()
                if getattr(ctrl, "ControlTypeName", "") == "TabItemControl":
                    name = (getattr(ctrl, "Name", "") or "").strip()
                    if name and not is_protected_dashboard_tab(name, ""):
                        low_name = name.lower()
                        if any(cand in low_name for cand in norm_candidates):
                            matched_ctrl = ctrl
                            matched_name = name
                            break
                if depth < 7:
                    try:
                        for child in reversed(ctrl.GetChildren()):
                            stack.append((child, depth + 1))
                    except Exception:
                        pass
            if matched_ctrl is None:
                return None
            try:
                sel_pat = matched_ctrl.GetSelectionItemPattern()
                sel_pat.Select()
            except Exception:
                try:
                    matched_ctrl.Click(simulateMove=False)
                except Exception:
                    return None
            return matched_name

    def enumerate_browser_windows(self) -> list[tuple[int, str, str]]:
        """Return [(hwnd, process_name, window_title)] for all visible Chromium & Firefox browser windows."""
        if sys.platform != "win32":
            return []
        results: list[tuple[int, str, str]] = []
        browser_classes = {"Chrome_WidgetWin_1", "MozillaWindowClass"}
        try:
            WNDENUMPROC = ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)
            user32 = ctypes.windll.user32

            def _cb(hwnd_val: int, _lparam: int) -> bool:
                if not hwnd_val or not user32.IsWindowVisible(hwnd_val):
                    return True
                cls_buf = ctypes.create_unicode_buffer(128)
                user32.GetClassNameW(hwnd_val, cls_buf, 128)
                cls_name = cls_buf.value
                pid = ctypes.c_ulong()
                user32.GetWindowThreadProcessId(hwnd_val, ctypes.byref(pid))
                proc_name = self._pid_to_name(pid.value).lower()
                if proc_name not in BROWSER_PROCESS_NAMES and cls_name not in browser_classes:
                    return True
                length = user32.GetWindowTextLengthW(hwnd_val)
                title = ""
                if length > 0:
                    buf = ctypes.create_unicode_buffer(length + 1)
                    user32.GetWindowTextW(hwnd_val, buf, length + 1)
                    title = buf.value.strip()
                if proc_name not in BROWSER_PROCESS_NAMES and not any(
                    b in title.lower() for b in ("microsoft edge", "google chrome", "brave", "mozilla firefox")
                ):
                    return True
                results.append((int(hwnd_val), proc_name, title))
                return True

            user32.EnumWindows(WNDENUMPROC(_cb), 0)
        except Exception as exc:
            logger.debug("enumerate_browser_windows failed: %s", exc)
        return results

    def find_all_browser_tabs(self) -> list[dict[str, Any]]:
        """Scan all open browser windows (Edge, Chrome, Brave, Firefox) for non-dashboard UIA TabItems."""
        if sys.platform != "win32":
            return []
        import uiautomation as auto

        fg_hwnd = self.get_active_window_hwnd()
        found: list[dict[str, Any]] = []
        with auto.UIAutomationInitializerInThread():
            for hwnd, proc_name, win_title in self.enumerate_browser_windows():
                try:
                    root = auto.ControlFromHandle(hwnd)
                except Exception:
                    continue
                if root is None:
                    continue
                is_fg = fg_hwnd is not None and hwnd == fg_hwnd
                selected_url = ""
                tab_items: list[tuple[int, str, bool]] = []
                stack: list[tuple[Any, int]] = [(root, 0)]
                seen_in_win: set[str] = set()
                tab_idx = 0
                while stack and len(found) < 120:
                    ctrl, depth = stack.pop()
                    ctype = getattr(ctrl, "ControlTypeName", "")
                    cname = (getattr(ctrl, "Name", "") or "").strip()
                    auto_id = (getattr(ctrl, "AutomationId", "") or "").strip().lower()
                    if not selected_url and ctype == "EditControl":
                        if (
                            "address" in cname.lower()
                            or "search bar" in cname.lower()
                            or "url" in auto_id
                            or "address" in auto_id
                            or "omnibox" in auto_id
                        ):
                            try:
                                vp = ctrl.GetValuePattern()
                                val = str(getattr(vp, "Value", "") or "").strip()
                                if val:
                                    selected_url = val
                            except Exception:
                                pass
                    if ctype == "TabItemControl" and cname and cname not in seen_in_win:
                        seen_in_win.add(cname)
                        is_selected = False
                        try:
                            sel_pat = ctrl.GetSelectionItemPattern()
                            is_selected = bool(getattr(sel_pat, "IsSelected", False))
                        except Exception:
                            pass
                        tab_items.append((tab_idx, cname, is_selected))
                        tab_idx += 1
                    if depth < 7:
                        try:
                            for child in reversed(ctrl.GetChildren()):
                                stack.append((child, depth + 1))
                        except Exception:
                            pass
                b_name = browser_display_name(proc_name or win_title)
                for idx_val, t_name, is_sel in tab_items:
                    t_url = selected_url if is_sel else ""
                    if is_protected_app_tab(t_url, t_name):
                        continue
                    _norm, is_audio = normalize_tab_title(t_name)
                    found.append(
                        {
                            "hwnd": hwnd,
                            "browser_process": proc_name,
                            "browser_name": b_name,
                            "tab_index": idx_val,
                            "window_title": win_title,
                            "tab_title": t_name,
                            "url": t_url,
                            "is_selected": is_sel,
                            "is_foreground": is_fg,
                            "is_audio_playing": is_audio,
                            "source": "uia",
                        }
                    )
        return found

    def select_tab_in_window(self, hwnd: int, tab_title: str) -> bool:
        """Restore owning browser window if minimized, focus it, and select the matched TabItem."""
        if sys.platform != "win32":
            return False
        self.focus_hwnd(hwnd)
        time.sleep(0.08)
        selected = self.select_browser_tab([tab_title], hwnd=hwnd)
        if selected:
            time.sleep(0.18)
            return True
        return False

    def read_active_tab_live_info(self) -> tuple[str, str]:
        """Read the LIVE active browser tab URL (UIA Address Bar Edit) and active TabItem/window title.

        Returns ("", "") when unreadable so fail-closed guards refuse in-place Ctrl+L / shortcuts.
        """
        if sys.platform != "win32":
            return "", ""
        try:
            import uiautomation as auto

            with auto.UIAutomationInitializerInThread():
                root = auto.GetForegroundControl()
                if root is None:
                    return "", ""
                proc_name = self._pid_to_name(root.ProcessId).lower()
                if proc_name not in BROWSER_PROCESS_NAMES:
                    return "", ""
                win_title = (getattr(root, "Name", "") or "").strip()
                live_url = ""
                active_tab_name = ""

                stack: list[tuple[Any, int]] = [(root, 0)]
                while stack:
                    ctrl, depth = stack.pop()
                    ctype = getattr(ctrl, "ControlTypeName", "")
                    cname = (getattr(ctrl, "Name", "") or "").strip()
                    auto_id = (getattr(ctrl, "AutomationId", "") or "").strip().lower()
                    if not live_url and ctype == "EditControl":
                        is_addr = (
                            "address" in cname.lower()
                            or "search bar" in cname.lower()
                            or "url" in auto_id
                            or "address" in auto_id
                            or "omnibox" in auto_id
                        )
                        if is_addr:
                            try:
                                vp = ctrl.GetValuePattern()
                                val = str(getattr(vp, "Value", "") or "").strip()
                                if val:
                                    live_url = val
                            except Exception:
                                pass
                    if not active_tab_name and ctype == "TabItemControl" and cname:
                        try:
                            sel_pat = ctrl.GetSelectionItemPattern()
                            if bool(getattr(sel_pat, "IsSelected", False)):
                                active_tab_name = cname
                        except Exception:
                            pass
                    if live_url and active_tab_name:
                        break
                    if depth < 7:
                        try:
                            for child in reversed(ctrl.GetChildren()):
                                stack.append((child, depth + 1))
                        except Exception:
                            pass
                return live_url, (active_tab_name or win_title)
        except Exception as exc:
            logger.debug("read_active_tab_live_info failed: %s", exc)
            return "", ""

    def navigate_active_tab_in_place(self, url: str) -> bool:
        """Navigate the currently focused non-dashboard tab in-place by ATOMICALLY pasting the full URL.

        Never types URLs character-by-character so Edge omnibox autocomplete cannot inject stale videos.
        """
        if sys.platform != "win32":
            self.send_hotkey(["ctrl", "l"])
            time.sleep(0.08)
            self.type_chunk(url)
            self.press_enter()
            return True
        try:
            self.send_hotkey(["ctrl", "l"])
            time.sleep(0.08)
            pasted = paste_text_atomic_via_clipboard(url, self.send_hotkey, restore_delay_s=0.06)
            if not pasted:
                self.type_chunk(url)
            self.press_enter()
            return True
        except Exception as exc:
            logger.debug("navigate_active_tab_in_place failed: %s", exc)
            return False

    def click_youtube_video_result(self, query: str = "") -> tuple[bool, str]:
        """UIA Path 2: find & invoke a YouTube search-result video link inside the active browser pane."""
        if sys.platform != "win32":
            return False, ""
        skip_labels = {
            "home",
            "youtube home",
            "shorts",
            "subscriptions",
            "sign in",
            "skip navigation",
            "search",
            "history",
            "you",
            "explore",
            "library",
            "filters",
            "settings",
            "help",
            "send feedback",
            "about",
            "press",
            "copyright",
            "contact",
            "creators",
            "advertise",
            "developers",
            "terms",
            "privacy",
            "policy & safety",
            "how youtube works",
            "test new features",
            "show more",
            "clear",
            "dismiss",
            "all",
            "videos",
            "unwatched",
            "watched",
            "recently uploaded",
            "live",
            "music",
            "gaming",
            "news",
            "podcasts",
            "mixes",
            "new to you",
        }
        generic_words = {"first", "video", "trailer", "play", "the", "a", "an", "it", "now", "watch", "on", "youtube"}
        q_tokens = [
            tok
            for tok in re.findall(r"[a-z0-9]+", str(query or "").lower())
            if len(tok) >= 2 and tok not in generic_words
        ]
        try:
            import uiautomation as auto

            with auto.UIAutomationInitializerInThread():
                root = auto.GetForegroundControl()
                if root is None:
                    return False, ""
                proc_name = self._pid_to_name(root.ProcessId).lower()
                if proc_name not in BROWSER_PROCESS_NAMES:
                    return False, ""
                candidates: list[tuple[int, Any, str]] = []
                stack: list[tuple[Any, int]] = [(root, 0)]
                while stack and len(candidates) < 40:
                    ctrl, depth = stack.pop()
                    ctype = getattr(ctrl, "ControlTypeName", "")
                    cname = (getattr(ctrl, "Name", "") or "").strip()
                    if ctype == "HyperlinkControl" and len(cname) >= 12:
                        low_n = cname.lower()
                        if low_n not in skip_labels and not low_n.startswith(("http://", "https://", "search with")):
                            if "short" not in low_n or "short" in str(query or "").lower():
                                score = sum(1 for tok in q_tokens if tok in low_n)
                                if not q_tokens or score > 0 or len(cname) >= 24:
                                    # Keep discovery order tiebreak by storing (score, order_bonus)
                                    candidates.append((score, ctrl, cname))
                    if depth < 10:
                        try:
                            for child in reversed(ctrl.GetChildren()):
                                stack.append((child, depth + 1))
                        except Exception:
                            pass
                if not candidates:
                    return False, ""
                # Pick highest keyword match; preserve DOM top-to-bottom order on ties
                best_score = max(c[0] for c in candidates)
                best_ctrl, best_name = next((ctrl, name) for sc, ctrl, name in candidates if sc == best_score)
                try:
                    inv = best_ctrl.GetInvokePattern()
                    inv.Invoke()
                    return True, best_name
                except Exception:
                    try:
                        best_ctrl.Click(simulateMove=False)
                        return True, best_name
                    except Exception:
                        rect = getattr(best_ctrl, "BoundingRectangle", None)
                        if rect and rect.width() > 0 and rect.height() > 0:
                            cx = (int(rect.left) + int(rect.right)) // 2
                            cy = (int(rect.top) + int(rect.bottom)) // 2
                            auto.Click(cx, cy)
                            return True, best_name
        except Exception as exc:
            logger.debug("click_youtube_video_result UIA failed: %s", exc)
        return False, ""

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


def _standard_action_result(
    *,
    ok: bool,
    status: Literal["success", "blocked", "not_found", "failed"],
    browser_or_app: str,
    tab_decision: Literal[
        "reused",
        "opened_new",
        "closed",
        "blocked",
        "not_found",
        "focused",
        "launched",
        "none",
    ],
    verified_title: str = "",
    verified_url: str = "",
    detail: str = "",
    **extra: Any,
) -> dict[str, Any]:
    """Standardized honest result envelope shared across browser, app, UI, and system tools."""
    payload: dict[str, Any] = {
        "ok": bool(ok),
        "status": status,
        "browser_or_app": browser_or_app,
        "tab_decision": tab_decision,
        "verified_title": verified_title,
        "verified_url": verified_url,
        "detail": detail,
        **extra,
    }
    return payload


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
        active_tab_context: ActiveTabContext | None = None,
        extra_protected_hosts: set[str] | None = None,
        app_tab_registry: AppTabRegistry | None = None,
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
        self.active_tab_context: ActiveTabContext = active_tab_context or ActiveTabContext()
        self.app_tab_registry: AppTabRegistry = app_tab_registry or AppTabRegistry()
        self.extra_protected_hosts: set[str] = set(extra_protected_hosts or set())
        self._committed_partial: str = ""
        self._last_user_utterance: str = ""

    def set_last_user_utterance(self, text: str) -> None:
        self._last_user_utterance = str(text or "").strip()

    async def wait_for_settled_tab_metadata(
        self,
        *,
        hwnd: int | None = None,
        expected_domain: str = "",
        page: Any = None,
        timeout_s: float = 4.0,
        poll_interval_s: float = 0.25,
        gen: int | None = None,
    ) -> tuple[str, str, int | None]:
        """Poll every ~250ms up to timeout_s until tab title/URL settles (never returning placeholder loading strings)."""
        real_title = ""
        real_url = ""
        tab_index: int | None = None
        deadline = time.monotonic() + max(0.0, timeout_s)

        if page is not None:
            while True:
                if gen is not None:
                    self.check_abort(gen)
                try:
                    real_url = str(getattr(page, "url", "") or "").strip()
                    cand_title = str(await page.title()).strip() if hasattr(page, "title") else ""
                except Exception:
                    break
                if cand_title and not _is_placeholder_tab_title(cand_title, expected_domain):
                    real_title = cand_title
                    break
                if time.monotonic() >= deadline:
                    break
                await self.sleep_checked(poll_interval_s, expected_generation=gen)
            return real_title, real_url, None

        live_info_fn = getattr(self.platform, "read_active_tab_live_info", None)
        if callable(live_info_fn):
            while True:
                if gen is not None:
                    self.check_abort(gen)
                res_info = await self.run_blocking_checked(live_info_fn, expected_generation=gen)
                cand_url = ""
                cand_title = ""
                if isinstance(res_info, tuple) and len(res_info) == 2:
                    cand_url = str(res_info[0] or "").strip()
                    cand_title = str(res_info[1] or "").strip()
                if cand_url:
                    real_url = cand_url
                is_window_agg = "and " in cand_title.lower() and "more page" in cand_title.lower()
                if (
                    cand_title
                    and not is_window_agg
                    and not is_protected_app_tab(cand_url, cand_title, self.extra_protected_hosts)
                    and not _is_placeholder_tab_title(cand_title, expected_domain)
                ):
                    real_title = cand_title
                    break
                if time.monotonic() >= deadline:
                    break
                await self.sleep_checked(poll_interval_s, expected_generation=gen)

        find_all_fn = getattr(self.platform, "find_all_browser_tabs", None)
        if callable(find_all_fn):
            try:
                tabs = list(await self.run_blocking_checked(find_all_fn, expected_generation=gen) or [])
                selected = [t for t in tabs if t.get("is_selected") and t.get("is_foreground")]
                if hwnd is not None:
                    hwnd_sel = [t for t in tabs if t.get("hwnd") is not None and int(t["hwnd"]) == int(hwnd) and t.get("is_selected")]
                    if hwnd_sel:
                        selected = hwnd_sel
                if not selected:
                    selected = [t for t in tabs if t.get("is_selected")]
                if selected:
                    sel = selected[-1]
                    if sel.get("tab_index") is not None:
                        tab_index = int(sel["tab_index"])
                    sel_title = str(sel.get("tab_title") or "").strip()
                    sel_url = str(sel.get("url") or "").strip()
                    if (
                        not real_title
                        and sel_title
                        and not is_protected_app_tab(sel_url, sel_title, self.extra_protected_hosts)
                        and not _is_placeholder_tab_title(sel_title, expected_domain)
                    ):
                        real_title = sel_title
                    if not real_url and sel_url:
                        real_url = sel_url
            except Exception:
                pass
        return real_title, real_url, tab_index

    async def _wait_for_real_tab_metadata(
        self,
        *,
        expected_domain: str,
        page: Any = None,
        max_wait_s: float = 4.0,
        gen: int | None = None,
    ) -> tuple[str, str, int | None]:
        return await self.wait_for_settled_tab_metadata(
            expected_domain=expected_domain,
            page=page,
            timeout_s=max_wait_s,
            poll_interval_s=0.25,
            gen=gen,
        )

    async def _click_youtube_video_result(
        self,
        query: str,
        *,
        page: Any = None,
        initial_title: str = "",
        initial_url: str = "",
        gen: int | None = None,
    ) -> tuple[bool, str, str, str]:
        """Actually click a YouTube video result and verify /watch?v= (or title change from search results)."""
        q_clean = str(query or "").strip()
        want_shorts = "short" in q_clean.lower()

        # Path 1 — Playwright / CDP DOM (preferred when active)
        if page is not None:
            selectors = (
                "#contents ytd-video-renderer a#video-title",
                'a#video-title[href*="/watch?v="]',
                'a[href*="/watch?v="]',
            )
            clicked = False
            picked_label = ""
            for sel in selectors:
                try:
                    loc = page.locator(sel)
                    cnt = await loc.count()
                    if cnt <= 0:
                        continue
                    generic_words = {"first", "video", "trailer", "play", "the", "a", "an", "it", "now", "watch"}
                    q_tokens = [t for t in re.findall(r"[a-z0-9]+", q_clean.lower()) if len(t) >= 2 and t not in generic_words]
                    chosen = None
                    best_score = -1
                    for idx in range(min(cnt, 10)):
                        cand = loc.nth(idx)
                        try:
                            href = str(await cand.get_attribute("href") or "")
                            if not want_shorts and "/shorts/" in href:
                                continue
                            text = str(await cand.inner_text() or "").strip()
                        except Exception:
                            href = ""
                            text = ""
                        score = sum(1 for tok in q_tokens if tok in text.lower()) if q_tokens else 0
                        if chosen is None or score > best_score:
                            chosen = cand
                            best_score = score
                            picked_label = text
                        if q_tokens and score == len(q_tokens):
                            break
                    if chosen is None:
                        chosen = loc.first
                    await chosen.click()
                    clicked = True
                    break
                except Exception:
                    continue

            if not clicked:
                return (
                    False,
                    initial_title,
                    initial_url,
                    f"I opened YouTube search for {q_clean or 'your request'}, but couldn't start the video automatically.",
                )

            deadline = time.monotonic() + 6.0
            final_url = str(getattr(page, "url", "") or initial_url)
            final_title = initial_title
            while time.monotonic() <= deadline:
                if gen is not None:
                    self.check_abort(gen)
                final_url = str(getattr(page, "url", "") or "")
                try:
                    final_title = str(await page.title() or "").strip()
                except Exception:
                    final_title = ""
                if "/watch?v=" in final_url:
                    shown = final_title if (final_title and not _is_placeholder_tab_title(final_title, "youtube.com")) else (picked_label or final_url)
                    return (True, shown, final_url, f"Clicked video result: {shown} -> verified {final_url}")
                await self.sleep_checked(0.25, expected_generation=gen)

            return (
                False,
                final_title,
                final_url,
                f"I opened YouTube search for {q_clean or 'your request'}, but couldn't verify playback started.",
            )

        # Path 2 — Windows UIA fallback when CDP is unavailable
        clicked_uia = False
        picked_label = ""
        click_yt_fn = getattr(self.platform, "click_youtube_video_result", None)
        if callable(click_yt_fn):
            res_click = await self.run_blocking_checked(click_yt_fn, q_clean, expected_generation=gen)
            if isinstance(res_click, tuple) and len(res_click) == 2:
                clicked_uia = bool(res_click[0])
                picked_label = str(res_click[1] or "")
        else:
            try:
                await self.desktop_interact(
                    action="click",
                    target_description=q_clean or "video",
                    skip_permission=True,
                )
                clicked_uia = True
                picked_label = q_clean
            except Exception:
                clicked_uia = False

        if not clicked_uia:
            return (
                False,
                initial_title,
                initial_url,
                f"I opened YouTube search for {q_clean or 'your request'}, but couldn't start the video automatically.",
            )

        live_info_fn = getattr(self.platform, "read_active_tab_live_info", None)
        deadline = time.monotonic() + 4.0
        final_url = initial_url
        final_title = initial_title
        while time.monotonic() <= deadline:
            if gen is not None:
                self.check_abort(gen)
            if callable(live_info_fn):
                cand_u, cand_t = await self.run_blocking_checked(live_info_fn, expected_generation=gen)
                if cand_u:
                    final_url = str(cand_u).strip()
                if cand_t:
                    final_title = str(cand_t).strip()
            title_changed = bool(
                final_title
                and initial_title
                and final_title.lower() != initial_title.lower()
                and not _is_placeholder_tab_title(final_title, "youtube.com")
                and "/results?" not in final_url
            )
            if "/watch?v=" in final_url or title_changed:
                shown = final_title if (final_title and not _is_placeholder_tab_title(final_title, "youtube.com")) else (picked_label or final_url)
                return (True, shown, final_url, f"Clicked video result: {shown} -> verified {final_url or shown}")
            if not callable(live_info_fn):
                break
            await self.sleep_checked(0.25, expected_generation=gen)

        return (
            False,
            final_title,
            final_url,
            f"I opened YouTube search for {q_clean or 'your request'}, but couldn't start the video automatically.",
        )

    def add_protected_host(self, host_or_origin: str) -> None:
        cleaned = str(host_or_origin or "").strip()
        if cleaned:
            self.extra_protected_hosts.add(cleaned)

    async def verify_active_tab_safe(
        self,
        *,
        expected_domain: str = "",
        page: Any = None,
        require_blank: bool = False,
        gen: int | None = None,
    ) -> tuple[bool, str, str]:
        """Fail-closed live check immediately before any in-place Ctrl+L, shortcut, or page.goto.

        Refuses in-place actions whenever:
          - live URL/title matches is_protected_app_tab(...)
          - live URL AND title are unreadable (empty)
          - require_blank=True and live tab is not verified blank/new-tab
          - expected_domain is provided and live tab does not match it
        """
        live_url = ""
        live_title = ""
        if page is not None:
            try:
                live_url = str(getattr(page, "url", "") or "").strip()
                live_title = str(await page.title()) if hasattr(page, "title") else ""
            except Exception:
                return False, "", ""
        else:
            live_info_fn = getattr(self.platform, "read_active_tab_live_info", None)
            if callable(live_info_fn):
                res_info = await self.run_blocking_checked(live_info_fn, expected_generation=gen)
                if isinstance(res_info, tuple) and len(res_info) == 2:
                    live_url = str(res_info[0] or "").strip()
                    live_title = str(res_info[1] or "").strip()
            else:
                # Minimal/mock adapter fallback: read window title only (still fail-closed on protected/empty)
                fg_t, _fg_p = await self.run_blocking_checked(
                    self.platform.get_active_window_info,
                    expected_generation=gen,
                )
                live_title = str(fg_t or "").strip()

        if is_protected_app_tab(live_url, live_title, self.extra_protected_hosts):
            logger.warning(
                "Fail-closed guard blocked action on protected app tab (url=%r, title=%r)",
                live_url,
                live_title,
            )
            return False, live_url, live_title

        if require_blank:
            if not is_blank_new_tab(live_url, live_title):
                logger.warning(
                    "Fail-closed guard: new tab was not verified blank (url=%r, title=%r)",
                    live_url,
                    live_title,
                )
                return False, live_url, live_title
            return True, live_url, live_title

        # Fail closed if neither URL nor title could be verified
        if not live_url and not live_title:
            logger.warning("Fail-closed guard refused in-place action: live tab URL/title unreadable")
            return False, live_url, live_title

        if expected_domain:
            matched, _ = match_tab_to_site(live_title, live_url, expected_domain)
            if not matched:
                logger.warning(
                    "Fail-closed guard refused in-place action: live tab (url=%r, title=%r) != %s",
                    live_url,
                    live_title,
                    expected_domain,
                )
                return False, live_url, live_title

        return True, live_url, live_title

    async def open_verified_new_tab_and_navigate(
        self,
        target_url: str,
        *,
        site: str | None = None,
        query: str | None = None,
        reason: str = "no existing tab found",
        gen: int | None = None,
    ) -> dict[str, Any]:
        """Open a brand-new blank tab, VERIFY it is blank & not the app tab, then navigate."""
        target_domain = extract_domain(target_url) or extract_domain(site)
        display_label = (site or target_domain or target_url).strip()

        # CDP path: explicitly allocate a fresh Page (never overwrites dashboard tab)
        browser = await self._try_connect_cdp()
        if browser is not None:
            try:
                contexts = browser.contexts
                ctx = contexts[0] if contexts else await browser.new_context()
                page = await ctx.new_page()
                await page.bring_to_front()
                ok_new, _, _ = await self.verify_active_tab_safe(page=page, require_blank=True, gen=gen)
                if not ok_new:
                    raise RuntimeError("CDP new page failed blank-tab safety verification")
                await page.goto(target_url, wait_until="domcontentloaded")
                if gen is not None:
                    self.check_abort(gen)
                self._active_page = page
                real_title, real_url, _ = await self._wait_for_real_tab_metadata(
                    expected_domain=target_domain,
                    page=page,
                    max_wait_s=1.2,
                    gen=gen,
                )
                page_url = real_url or str(getattr(page, "url", "") or target_url)
                page_title = real_title or (str(await page.title()) if hasattr(page, "title") else display_label)
                page_id_val = str(getattr(page, "target_id", "") or id(page))
                self.active_tab_context.update(
                    cdp_target_id=page_id_val,
                    page_id=page_id_val,
                    url=page_url,
                    site=site,
                    tab_title=real_title or None,
                    entity=site.capitalize() if site else (target_domain or display_label),
                    query=query,
                    opened_by_agent=True,
                )
                self.app_tab_registry.record_browser_tab(
                    target_domain or page_url,
                    browser_name="Browser",
                    tab_title=real_title,
                    last_url=page_url,
                    last_query=query or "",
                    cdp_target_id=page_id_val,
                    opened_by_agent=True,
                    extra_protected_hosts=self.extra_protected_hosts,
                )
                shown_title = real_title or page_title
                tab_action = f"Opened new {display_label} tab: {shown_title} ({reason})"
                logger.info(tab_action)
                return _standard_action_result(
                    ok=True,
                    status="success",
                    browser_or_app="Browser",
                    tab_decision="opened_new",
                    verified_title=real_title,
                    verified_url=page_url,
                    detail=tab_action,
                    mode="cdp_new_tab",
                    url=page_url,
                    title=shown_title,
                    tab_title=shown_title,
                    cdp_target_id=page_id_val,
                    reused_tab=False,
                    tab_action=tab_action,
                    active_tab_context=self.active_tab_context.to_dict(),
                )
            except Exception as exc:
                logger.debug("CDP verified new-tab navigation fell back to desktop Ctrl+T: %s", exc)

        # Desktop / UIA path: focus browser window -> Ctrl+T ONCE -> poll selected TabItem + Address Bar
        live_info_fn = getattr(self.platform, "read_active_tab_live_info", None)
        find_all_fn = getattr(self.platform, "find_all_browser_tabs", None)
        focused_win = await self.run_blocking_checked(
            self.platform.focus_matching_window,
            ["edge", "chrome", "brave", "firefox"],
            expected_generation=gen,
        )
        if focused_win:
            before_count = 0
            if callable(find_all_fn):
                before_tabs = list(await self.run_blocking_checked(find_all_fn) or [])
                before_count = len(before_tabs)

            await self.run_blocking_checked(self.platform.send_hotkey, ["ctrl", "t"], expected_generation=gen)

            # Poll briefly until the newly created selected TabItem + Address Bar are ready
            ok_blank = False
            new_url = ""
            new_title = ""
            if callable(live_info_fn):
                for _attempt in range(5):
                    await self.sleep_checked(0.16, expected_generation=gen)
                    ok_blank, new_url, new_title = await self.verify_active_tab_safe(
                        require_blank=True,
                        gen=gen,
                    )
                    if ok_blank:
                        break
            else:
                await self.sleep_checked(0.25, expected_generation=gen)
                ok_blank, new_url, new_title = (True, "about:blank", "New Tab")

            if not ok_blank:
                # DO NOT spawn a duplicate tab via webbrowser.open() or a second Ctrl+T!
                b_fail = browser_display_name(str(focused_win))
                err_msg = (
                    f"Blocked duplicate tab creation: new tab verification failed "
                    f"(url={new_url!r}, title={new_title!r}, before_tabs={before_count})."
                )
                logger.warning(err_msg)
                return _standard_action_result(
                    ok=False,
                    status="blocked",
                    browser_or_app=b_fail,
                    tab_decision="blocked",
                    verified_title=new_title,
                    verified_url=new_url,
                    detail=err_msg,
                    mode="new_tab_verification_failed",
                    url=target_url,
                    browser_name=b_fail,
                    reused_tab=False,
                    verified=False,
                    tab_action=err_msg,
                    active_tab_context=self.active_tab_context.to_dict(),
                )

            nav_inplace_fn = getattr(self.platform, "navigate_active_tab_in_place", None)
            if callable(nav_inplace_fn):
                await self.run_blocking_checked(nav_inplace_fn, target_url, expected_generation=gen)
            else:
                await self.run_blocking_checked(self.platform.send_hotkey, ["ctrl", "l"], expected_generation=gen)
                await self.run_blocking_checked(self.platform.type_chunk, target_url, expected_generation=gen)
                await self.run_blocking_checked(self.platform.press_enter, expected_generation=gen)

            fg_title, fg_proc = await self.run_blocking_checked(
                self.platform.get_active_window_info,
                expected_generation=gen,
            )
            b_name = browser_display_name(fg_proc or str(focused_win))
            get_hwnd_fn = getattr(self.platform, "get_active_window_hwnd", None)
            hwnd_val = (
                await self.run_blocking_checked(get_hwnd_fn, expected_generation=gen)
                if callable(get_hwnd_fn)
                else None
            )
            real_title, real_url, tab_idx = await self.wait_for_settled_tab_metadata(
                hwnd=hwnd_val,
                expected_domain=target_domain,
                timeout_s=4.0,
                poll_interval_s=0.25,
                gen=gen,
            )
            resolved_url = real_url or target_url
            # NEVER cache placeholder "youtube (title loading)" in active_tab_context or app_tab_registry!
            display_title = real_title or resolved_url
            self.active_tab_context.update(
                hwnd=hwnd_val,
                browser_process=fg_proc or "",
                browser_name=b_name,
                tab_index=tab_idx,
                url=resolved_url,
                site=site,
                tab_title=real_title or None,
                entity=site.capitalize() if site else (target_domain or display_label),
                query=query,
                opened_by_agent=True,
            )
            self.app_tab_registry.record_browser_tab(
                target_domain or resolved_url,
                browser_name=b_name,
                browser_process=fg_proc or "",
                hwnd=hwnd_val,
                tab_index=tab_idx,
                tab_title=real_title,
                last_url=resolved_url,
                last_query=query or "",
                opened_by_agent=True,
                extra_protected_hosts=self.extra_protected_hosts,
            )
            tab_action = f"Opened 1 new {b_name} {display_label} tab: {display_title} ({reason})"
            logger.info(tab_action)
            return _standard_action_result(
                ok=True,
                status="success",
                browser_or_app=b_name,
                tab_decision="opened_new",
                verified_title=real_title,
                verified_url=resolved_url,
                detail=tab_action,
                mode="uia_verified_new_tab",
                url=resolved_url,
                title=display_title,
                tab_title=real_title,
                tab_index=tab_idx,
                browser_name=b_name,
                hwnd=hwnd_val,
                browser_process=fg_proc or "",
                reused_tab=False,
                new_tab_reason=reason,
                tab_action=tab_action,
                active_tab_context=self.active_tab_context.to_dict(),
            )

        # Only when NO browser window is currently open at all: launch default browser once
        opened = await self.run_blocking_checked(
            self.platform.open_url_default_browser,
            target_url,
            expected_generation=gen,
        )
        fg_title, fg_proc = await self.run_blocking_checked(
            self.platform.get_active_window_info,
            expected_generation=gen,
        )
        b_name = browser_display_name(fg_proc or fg_title)
        get_hwnd_fn = getattr(self.platform, "get_active_window_hwnd", None)
        hwnd_val = (
            await self.run_blocking_checked(get_hwnd_fn, expected_generation=gen)
            if callable(get_hwnd_fn)
            else None
        )
        real_title, real_url, tab_idx = await self._wait_for_real_tab_metadata(
            expected_domain=target_domain,
            max_wait_s=0.9 if callable(live_info_fn) else 0.0,
            gen=gen,
        )
        if not real_title and fg_title and not is_protected_app_tab("", fg_title, self.extra_protected_hosts) and not _is_placeholder_tab_title(fg_title, target_domain):
            real_title = fg_title
        resolved_url = real_url or target_url
        display_title = real_title or display_label
        self.active_tab_context.update(
            hwnd=hwnd_val,
            browser_process=fg_proc or "",
            browser_name=b_name,
            tab_index=tab_idx,
            url=resolved_url,
            site=site,
            tab_title=real_title or None,
            entity=site.capitalize() if site else (target_domain or display_label),
            query=query,
            opened_by_agent=True,
        )
        self.app_tab_registry.record_browser_tab(
            target_domain or resolved_url,
            browser_name=b_name,
            browser_process=fg_proc or "",
            hwnd=hwnd_val,
            tab_index=tab_idx,
            tab_title=real_title,
            last_url=resolved_url,
            last_query=query or "",
            opened_by_agent=True,
            extra_protected_hosts=self.extra_protected_hosts,
        )
        tab_action = f"Opened 1 new {b_name} {display_label} tab: {display_title} ({reason})"
        logger.info(tab_action)
        return _standard_action_result(
            ok=bool(opened),
            status="success" if opened else "failed",
            browser_or_app=b_name,
            tab_decision="opened_new" if opened else "not_found",
            verified_title=real_title,
            verified_url=resolved_url,
            detail=tab_action,
            mode="os_browser_initial",
            url=resolved_url,
            opened=opened,
            title=display_title,
            tab_title=real_title or display_title,
            tab_index=tab_idx,
            browser_name=b_name,
            hwnd=hwnd_val,
            browser_process=fg_proc or "",
            reused_tab=False,
            tab_action=tab_action,
            active_tab_context=self.active_tab_context.to_dict(),
        )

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

        if (
            sys.platform != "win32"
            and isinstance(self.platform, Win32OSPlatform)
            and action in {"volume_up", "volume_down", "volume_set", "mute", "unmute"}
        ):
            ok, detail = await self.run_blocking_checked(
                run_posix_system_volume,
                action,
                value,
                expected_generation=gen,
            )
            if not ok:
                raise RuntimeError(detail)
            return {"action": action, "detail": detail}

        # Volume & Media keys use fast, thread-safe Win32 virtual key events
        if action == "volume_up":
            steps = max(1, min(10, (value or 10) // 2))
            for _ in range(steps):
                self.check_abort(gen)
                await self.run_blocking_checked(self.platform.tap_vk, VK_VOLUME_UP, expected_generation=gen)
            return _standard_action_result(ok=True, status="success", browser_or_app="System", tab_decision="none", detail=f"Increased volume ({steps} steps)", action=action, steps=steps)

        if action == "volume_down":
            steps = max(1, min(10, (value or 10) // 2))
            for _ in range(steps):
                self.check_abort(gen)
                await self.run_blocking_checked(self.platform.tap_vk, VK_VOLUME_DOWN, expected_generation=gen)
            return _standard_action_result(ok=True, status="success", browser_or_app="System", tab_decision="none", detail=f"Decreased volume ({steps} steps)", action=action, steps=steps)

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
            return _standard_action_result(ok=True, status="success", browser_or_app="System", tab_decision="none", detail=f"Set volume to {target}%", action=action, level=target)

        if action in {"mute", "unmute"}:
            await self.run_blocking_checked(self.platform.tap_vk, VK_VOLUME_MUTE, expected_generation=gen)
            return _standard_action_result(ok=True, status="success", browser_or_app="System", tab_decision="none", detail=f"Audio {action} toggled", action=action)

        if action == "media_play_pause":
            await self.run_blocking_checked(self.platform.tap_vk, VK_MEDIA_PLAY_PAUSE, expected_generation=gen)
            return _standard_action_result(ok=True, status="success", browser_or_app="System", tab_decision="none", detail="Toggled media playback", action=action)

        if action == "media_next":
            await self.run_blocking_checked(self.platform.tap_vk, VK_MEDIA_NEXT_TRACK, expected_generation=gen)
            return _standard_action_result(ok=True, status="success", browser_or_app="System", tab_decision="none", detail="Skipped to next track", action=action)

        if action == "media_prev":
            await self.run_blocking_checked(self.platform.tap_vk, VK_MEDIA_PREV_TRACK, expected_generation=gen)
            return _standard_action_result(ok=True, status="success", browser_or_app="System", tab_decision="none", detail="Went to previous track", action=action)

        if action == "brightness_set":
            target = max(0, min(100, int(value if value is not None else 70)))
            level = await self.run_blocking_checked(self.platform.set_brightness, target, expected_generation=gen)
            ok_b = level is not None
            return _standard_action_result(ok=ok_b, status="success" if ok_b else "failed", browser_or_app="System", tab_decision="none", detail=f"Brightness set to {level}%" if ok_b else "Brightness control unavailable", action=action, level=level)

        if action in {"minimize_window", "maximize_window", "close_window", "switch_window"}:
            win_op = action.replace("_window", "")
            ok = await self.run_blocking_checked(self.platform.window_action, win_op, expected_generation=gen)
            return _standard_action_result(ok=bool(ok), status="success" if ok else "failed", browser_or_app="System", tab_decision="none", detail=f"Window action '{win_op}'" + (" succeeded" if ok else " failed"), action=action)

        if action == "lock_screen":
            ok = await self.run_blocking_checked(self.platform.lock_screen, expected_generation=gen)
            return _standard_action_result(ok=bool(ok), status="success" if ok else "failed", browser_or_app="System", tab_decision="none", detail="Screen locked" if ok else "Failed to lock screen", action=action)

        if action == "take_screenshot":
            out_path = Path.home() / "Pictures" / "Screenshots" / f"voice_agent_{int(time.time())}.png"
            saved = await self.run_blocking_checked(self.platform.take_screenshot, out_path, expected_generation=gen)
            return _standard_action_result(ok=True, status="success", browser_or_app="System", tab_decision="none", verified_title=str(saved), detail=f"Saved screenshot: {saved}", action=action, path=saved)

        if action == "open_settings":
            entry = AppEntry(
                name="Settings",
                normalized_name="settings",
                launch_target="ms-settings:",
                launch_type="uri",
            )
            ok = await self.run_blocking_checked(self.platform.launch_entry, entry, expected_generation=gen)
            return _standard_action_result(ok=bool(ok), status="success" if ok else "failed", browser_or_app="Settings", tab_decision="launched" if ok else "none", detail="Opened Windows Settings" if ok else "Failed to open Settings", action=action)

        raise ValueError(f"Unsupported system_control action: {action}")

    # ------------------------------------------------------------------
    # 2. launch_or_focus_app
    # ------------------------------------------------------------------
    async def launch_or_focus_app(
        self,
        app_name: str,
        *,
        emit: EmitCallback | None = None,
        focus_timeout_s: float = 4.5,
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

        # Auto-refresh stale local app cache (only if previously built from OS scan) on miss
        if (
            self.app_indexer.resolve(normalized_app) is None
            and getattr(self.app_indexer, "_last_built_at", 0.0) > 0.0
            and self.app_indexer.is_stale()
        ):
            await self.run_blocking_checked(self.app_indexer.ensure_fresh_sync, expected_generation=gen)

        # Unified native-app-first Skydive resolution:
        # recent registry -> running native app -> installed native app -> existing tab -> 1 new tab
        raw_utt = self._last_user_utterance or normalized_app
        force_native, force_web, explicit_new = detect_target_overrides(raw_utt)
        resolution = resolve_target(
            normalized_app,
            raw_utterance=raw_utt,
            app_tab_registry=self.app_tab_registry,
            app_indexer=self.app_indexer,
            extra_protected_hosts=self.extra_protected_hosts,
        )
        # If target is web-only (like YouTube) OR user explicitly asked for browser ("in browser"):
        if force_web or (
            not force_native
            and resolution.resolved_mode in {"existing_tab", "new_tab"}
            and resolution.site_domain
            and resolution.site_domain != "google.com"
        ):
            target_site_dom = resolution.site_domain
            nav_res = await self.safe_navigate_tab(
                build_navigation_url(site=target_site_dom),
                site=target_site_dom,
                reuse_active_tab=not explicit_new,
                focus_only_if_found=True,
                raw_utterance=raw_utt,
                gen=gen,
            )
            return {
                "app": target_site_dom,
                "resolved_mode": "existing_tab" if nav_res.get("reused_tab") else "new_tab",
                "trace": resolution.trace,
                "launch_status": "focused_existing_tab" if nav_res.get("reused_tab") else "launched",
                **nav_res,
            }

        entry = resolution.app_entry or self.app_indexer.resolve(normalized_app)
        app_label = entry.name if entry else app_name
        app_exe = (entry.process_hint or "") if entry else ""
        candidates = [normalized_app, app_name]
        if entry is not None:
            candidates.extend([entry.name, *entry.aliases])
            if entry.process_hint:
                candidates.append(entry.process_hint.replace(".exe", ""))

        # Step A: Restore/focus previously tracked native app hwnd first
        tracked_app = self.app_tab_registry.get_native_app(app_label)
        focus_hwnd_fn = getattr(self.platform, "focus_hwnd", None)
        if tracked_app is not None and tracked_app.hwnd is not None and callable(focus_hwnd_fn):
            restored_title = await self.run_blocking_checked(
                focus_hwnd_fn,
                int(tracked_app.hwnd),
                expected_generation=gen,
            )
            if restored_title:
                self.app_tab_registry.record_native_app(
                    app_label,
                    exe=app_exe or tracked_app.exe,
                    hwnd=int(tracked_app.hwnd),
                    window_title=str(restored_title),
                )
                return _standard_action_result(
                    ok=True,
                    status="success",
                    browser_or_app=app_label,
                    tab_decision="focused",
                    verified_title=str(restored_title),
                    detail=f"Checked registry & local apps -> {app_label} (native_app, focused)",
                    resolved_mode="native_app",
                    app=app_label,
                    exe=app_exe or tracked_app.exe,
                    hwnd=int(tracked_app.hwnd),
                    window_title=str(restored_title),
                    launch_status="focused",
                )

        # Step B: Scan running native desktop windows before launching a new instance
        focused = await self.run_blocking_checked(
            self.platform.focus_matching_window,
            candidates,
            expected_generation=gen,
        )
        get_hwnd_fn = getattr(self.platform, "get_active_window_hwnd", None)
        if focused:
            hwnd_val = (
                await self.run_blocking_checked(get_hwnd_fn, expected_generation=gen)
                if callable(get_hwnd_fn)
                else None
            )
            self.app_tab_registry.record_native_app(
                app_label,
                exe=app_exe,
                hwnd=hwnd_val,
                window_title=str(focused),
            )
            return _standard_action_result(
                ok=True,
                status="success",
                browser_or_app=app_label,
                tab_decision="focused",
                verified_title=str(focused),
                detail=f"Checked running apps -> {app_label} (native_app, focused)",
                resolved_mode="native_app",
                app=app_label,
                exe=app_exe,
                hwnd=hwnd_val,
                window_title=str(focused),
                launch_status="focused",
            )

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
        hwnd_val = (
            await self.run_blocking_checked(get_hwnd_fn, expected_generation=gen)
            if callable(get_hwnd_fn)
            else None
        )
        if ready.ready:
            self.app_tab_registry.record_native_app(
                entry.name,
                exe=entry.process_hint or "",
                hwnd=hwnd_val,
                window_title=ready.window_title,
            )
            return _standard_action_result(
                ok=True,
                status="success",
                browser_or_app=entry.name,
                tab_decision="launched",
                verified_title=ready.window_title,
                detail=f"Checked registry & local apps -> {entry.name} (native_app, launched)",
                resolved_mode="native_app",
                app=entry.name,
                exe=entry.process_hint or "",
                hwnd=hwnd_val,
                window_title=ready.window_title,
                waited_ms=ready.waited_ms,
                launch_status="launched_and_focused",
            )

        self.app_tab_registry.record_native_app(
            entry.name,
            exe=entry.process_hint or "",
            hwnd=hwnd_val,
            window_title=entry.name,
        )
        return _standard_action_result(
            ok=True,
            status="success",
            browser_or_app=entry.name,
            tab_decision="launched",
            verified_title="",
            detail=f"Checked registry & local apps -> {entry.name} (native_app, launched)",
            resolved_mode="native_app",
            app=entry.name,
            exe=entry.process_hint or "",
            hwnd=hwnd_val,
            target=entry.launch_target,
            launch_status="launched",
        )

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
        from orchestrator.packs.browser_pack.cdp_discovery import discover_cdp_endpoint

        endpoint = discover_cdp_endpoint(self.cdp_endpoint, timeout_s=1.0)
        if not endpoint:
            logger.debug("No reachable CDP endpoint (fast probe <=1.0s); using OS browser fallback")
            return None
        try:
            from playwright.async_api import async_playwright

            if self._playwright is None:
                self._playwright = await async_playwright().start()
            self._browser = await self._playwright.chromium.connect_over_cdp(
                endpoint,
                timeout=1200,
            )
            return self._browser
        except Exception as exc:
            logger.debug("CDP port unavailable (%s); using OS browser fallback", exc)
            return None

    async def _find_reusable_cdp_page(self, ctx: Any, target_url: str) -> Any | None:
        """Select tracked non-dashboard Playwright Page matching active_tab_context or target domain."""
        pages = list(getattr(ctx, "pages", None) or [])
        target_domain = extract_domain(target_url)
        candidates: list[Any] = []
        for p in pages:
            try:
                p_url = str(getattr(p, "url", "") or "")
                p_title = str(await p.title()) if hasattr(p, "title") else ""
            except Exception:
                continue
            if is_protected_dashboard_tab(p_title, p_url):
                continue
            candidates.append((p, p_url, p_title))

        if not candidates:
            return None

        # 1. Exact tracked Playwright page handle
        if self._active_page is not None:
            for p, _u, _t in candidates:
                if p is self._active_page:
                    return p

        # 2. Match tracked CDP page_id / target_id
        tracked_id = self.active_tab_context.cdp_target_id or self.active_tab_context.page_id
        if tracked_id:
            for p, _u, _t in candidates:
                if str(id(p)) == tracked_id or str(getattr(p, "target_id", "") or "") == tracked_id:
                    return p

        # 3. Match target domain or previously opened agent domain
        for wanted_dom in (target_domain, self.active_tab_context.last_domain):
            if wanted_dom:
                for p, p_url, _t in candidates:
                    if extract_domain(p_url) == wanted_dom:
                        return p

        # 4. If agent previously opened a tab, reuse the last non-dashboard tab
        if self.active_tab_context.opened_by_agent:
            return candidates[-1][0]
        return None

    async def find_existing_site_tab(
        self,
        target_site: str,
        *,
        prefer_audio: bool = False,
    ) -> dict[str, Any] | None:
        """Scan ALL open browser windows & tabs across CDP and desktop UIA for target_site.

        Never matches the app's dashboard tab, search-engine results pages, or YouTube Music
        when searching for YouTube.
        """
        target_domain = extract_domain(target_site)
        if not target_domain:
            return None

        # Path A — CDP / Playwright scan across all browser contexts and pages
        browser = await self._try_connect_cdp()
        if browser is not None:
            cdp_matches: list[dict[str, Any]] = []
            for ctx in list(getattr(browser, "contexts", None) or []):
                for p in list(getattr(ctx, "pages", None) or []):
                    try:
                        p_url = str(getattr(p, "url", "") or "")
                        p_title = str(await p.title()) if hasattr(p, "title") else ""
                    except Exception:
                        continue
                    matched, is_audio = match_tab_to_site(p_title, p_url, target_domain)
                    if matched:
                        cdp_matches.append(
                            {
                                "source": "cdp",
                                "page": p,
                                "cdp_target_id": str(getattr(p, "target_id", "") or id(p)),
                                "url": p_url,
                                "tab_title": p_title,
                                "is_audio_playing": is_audio,
                                "is_foreground": p is self._active_page,
                                "is_selected": p is self._active_page,
                            }
                        )
            best_cdp = rank_tab_candidates(
                cdp_matches,
                active_tab_context=self.active_tab_context,
                prefer_audio=prefer_audio,
            )
            if best_cdp is not None:
                return best_cdp

        # Path B — Cross-window Windows UIA scan across Edge, Chrome, Brave, Firefox
        find_all_fn = getattr(self.platform, "find_all_browser_tabs", None)
        raw_tabs: list[dict[str, Any]] = []
        if callable(find_all_fn):
            raw_tabs = list(await self.run_blocking_checked(find_all_fn) or [])
        else:
            list_fn = getattr(self.platform, "list_browser_tabs", None)
            if callable(list_fn):
                fallback_list = list(await self.run_blocking_checked(list_fn, self.active_tab_context.hwnd) or [])
                for item in fallback_list:
                    raw_tabs.append(
                        {
                            "source": "uia",
                            "hwnd": item.get("hwnd"),
                            "browser_process": self.active_tab_context.browser_process,
                            "tab_title": item.get("name") or item.get("tab_title") or "",
                            "url": item.get("url") or "",
                            "is_selected": bool(item.get("selected")),
                            "is_foreground": False,
                        }
                    )

        uia_matches: list[dict[str, Any]] = []
        reg_entry = self.app_tab_registry.get_browser_tab(target_domain)
        reg_title_norm, _ = normalize_tab_title(reg_entry.tab_title) if reg_entry and reg_entry.tab_title else ("", False)
        ctx_domain = extract_domain(self.active_tab_context.last_domain)
        ctx_hwnd = self.active_tab_context.hwnd
        ctx_title_norm, _ = normalize_tab_title(self.active_tab_context.last_tab_title)
        ctx_tab_idx = self.active_tab_context.tab_index

        for item in raw_tabs:
            title = str(item.get("tab_title") or item.get("name") or "")
            url = str(item.get("url") or "")
            if is_protected_app_tab(url, title, self.extra_protected_hosts):
                continue
            matched, is_audio = match_tab_to_site(title, url, target_domain)
            item_hwnd = item.get("hwnd")
            item_idx = item.get("tab_index")
            item_norm, item_audio = normalize_tab_title(title)

            # Multi-signal registry lookup (survives Live reconnects & matches real titles without site word!)
            if not matched:
                by_title = self.app_tab_registry.find_browser_tab_by_title(title)
                if by_title is not None and by_title.key == target_domain:
                    matched = True
                    is_audio = bool(item.get("is_audio_playing") or item_audio)

            if not matched and reg_entry is not None:
                same_reg_hwnd = (
                    reg_entry.hwnd is not None
                    and item_hwnd is not None
                    and int(item_hwnd) == int(reg_entry.hwnd)
                )
                if (
                    same_reg_hwnd
                    and (
                        (reg_title_norm and item_norm and item_norm.lower() == reg_title_norm.lower())
                        or (reg_entry.tab_index is not None and item_idx is not None and int(item_idx) == int(reg_entry.tab_index))
                    )
                ):
                    matched = True
                    is_audio = bool(item.get("is_audio_playing") or item_audio)

            if not matched and ctx_domain == target_domain:
                same_hwnd = ctx_hwnd is not None and item_hwnd is not None and int(item_hwnd) == int(ctx_hwnd)
                if (
                    same_hwnd
                    and (
                        (ctx_tab_idx is not None and item_idx is not None and int(item_idx) == int(ctx_tab_idx))
                        or (ctx_title_norm and item_norm and item_norm.lower() == ctx_title_norm.lower())
                    )
                ):
                    matched = True
                    is_audio = bool(item.get("is_audio_playing") or item_audio)
            if matched:
                b_name = str(
                    item.get("browser_name")
                    or browser_display_name(item.get("browser_process") or item.get("window_title") or title)
                )
                uia_matches.append(
                    {
                        **item,
                        "source": "uia",
                        "browser_name": b_name,
                        "tab_title": title,
                        "is_audio_playing": bool(item.get("is_audio_playing") or is_audio),
                    }
                )
        return rank_tab_candidates(
            uia_matches,
            active_tab_context=self.active_tab_context,
            prefer_audio=prefer_audio,
        )

    async def _focus_discovered_tab(
        self,
        match: dict[str, Any],
        *,
        target_domain: str,
        gen: int | None = None,
    ) -> str:
        """Restore/focus the discovered tab and update active_tab_context (preserving opened_by_agent=False for user tabs)."""
        was_same_agent_tab = bool(
            self.active_tab_context.opened_by_agent
            and (
                (match.get("cdp_target_id") and match.get("cdp_target_id") == self.active_tab_context.cdp_target_id)
                or (
                    match.get("hwnd") is not None
                    and self.active_tab_context.hwnd is not None
                    and int(match["hwnd"]) == int(self.active_tab_context.hwnd)
                )
            )
        )
        tab_title = str(match.get("tab_title") or target_domain)

        if match.get("source") == "cdp" and match.get("page") is not None:
            page = match["page"]
            self._active_page = page
            await page.bring_to_front()
            await self.sleep_checked(0.18, expected_generation=gen)
            p_url = str(getattr(page, "url", "") or match.get("url") or "")
            p_title = str(await page.title()) if hasattr(page, "title") else tab_title
            tid = str(match.get("cdp_target_id") or id(page))
            self.active_tab_context.update(
                cdp_target_id=tid,
                page_id=tid,
                url=p_url or None,
                site=target_domain,
                tab_title=p_title,
                opened_by_agent=was_same_agent_tab,
            )
            return p_title

        hwnd = match.get("hwnd")
        select_in_win = getattr(self.platform, "select_tab_in_window", None)
        if callable(select_in_win) and hwnd is not None:
            await self.run_blocking_checked(select_in_win, int(hwnd), tab_title, expected_generation=gen)
        else:
            focus_hwnd_fn = getattr(self.platform, "focus_hwnd", None)
            if callable(focus_hwnd_fn) and hwnd is not None:
                await self.run_blocking_checked(focus_hwnd_fn, int(hwnd), expected_generation=gen)
            select_fn = getattr(self.platform, "select_browser_tab", None)
            if callable(select_fn):
                await self.run_blocking_checked(select_fn, [tab_title], hwnd, expected_generation=gen)
        await self.sleep_checked(0.18, expected_generation=gen)
        self.active_tab_context.update(
            hwnd=int(hwnd) if hwnd is not None else self.active_tab_context.hwnd,
            browser_process=str(match.get("browser_process") or "") or None,
            browser_name=str(match.get("browser_name") or "") or None,
            tab_index=match.get("tab_index"),
            url=str(match.get("url") or "") or None,
            site=target_domain,
            tab_title=tab_title,
            opened_by_agent=was_same_agent_tab,
        )
        return tab_title

    async def safe_navigate_tab(
        self,
        target_url: str,
        *,
        site: str | None = None,
        query: str | None = None,
        reuse_active_tab: bool = True,
        focus_only_if_found: bool = False,
        raw_utterance: str | None = None,
        gen: int | None = None,
    ) -> dict[str, Any]:
        """Single fail-closed navigation gateway.

        1. Blocks hallucinated new_tab=True unless raw user utterance requested a new tab/window.
        2. Discovers existing non-protected site tab across all browser windows (CDP + UIA + AppTabRegistry).
        3. Re-verifies the LIVE focused URL & title RIGHT BEFORE any in-place Ctrl+L / page.goto.
        4. Refuses in-place action if protected or unreadable -> opens 1 verified blank tab (reason='protected_tab_guard').
        """
        target_domain = extract_domain(target_url) or extract_domain(site)
        display_label = (site or target_domain or target_url).strip()
        site_disp = "YouTube" if target_domain == "youtube.com" else display_label

        utt = raw_utterance if raw_utterance is not None else self._last_user_utterance
        if not reuse_active_tab:
            if utt and not guard_explicit_new_tab(True, utt):
                logger.info(
                    "Ignored LLM new_tab=True because raw utterance %r did not request a new tab",
                    utt,
                )
                reuse_active_tab = True
            else:
                return await self.open_verified_new_tab_and_navigate(
                    target_url,
                    site=site,
                    query=query,
                    reason="explicit_new_tab",
                    gen=gen,
                )

        # 1. Live cross-window discovery matching target_site (never includes protected app/dashboard tabs)
        if target_domain:
            discovered = await self.find_existing_site_tab(target_domain)
            if discovered is not None:
                focused_label = await self._focus_discovered_tab(discovered, target_domain=target_domain, gen=gen)
                disc_page = discovered.get("page") if discovered.get("source") == "cdp" else None

                # MANDATORY fail-closed live re-verification after selecting the tab!
                safe_ok, live_url, live_title = await self.verify_active_tab_safe(
                    expected_domain=target_domain,
                    page=disc_page,
                    gen=gen,
                )
                if not safe_ok:
                    return await self.open_verified_new_tab_and_navigate(
                        target_url,
                        site=site,
                        query=query,
                        reason="protected_tab_guard",
                        gen=gen,
                    )

                if focus_only_if_found and not query:
                    b_disp = self.active_tab_context.browser_name or browser_display_name(self.active_tab_context.browser_process)
                    final_url = live_url or self.active_tab_context.last_url or target_url
                    final_title = live_title or focused_label
                    self.app_tab_registry.record_browser_tab(
                        target_domain,
                        browser_name=b_disp,
                        browser_process=self.active_tab_context.browser_process,
                        hwnd=self.active_tab_context.hwnd,
                        tab_index=discovered.get("tab_index"),
                        tab_title=final_title,
                        last_url=final_url,
                        cdp_target_id=str(discovered.get("cdp_target_id") or ""),
                        extra_protected_hosts=self.extra_protected_hosts,
                    )
                    tab_action = f"Reused existing {b_disp} {site_disp} tab: {final_title}"
                    logger.info(tab_action)
                    return _standard_action_result(
                        ok=True,
                        status="success",
                        browser_or_app=b_disp,
                        tab_decision="reused",
                        verified_title=final_title,
                        verified_url=final_url,
                        detail=tab_action,
                        mode=f"{discovered['source']}_focused_existing",
                        url=final_url,
                        title=final_title,
                        tab_title=final_title,
                        tab_index=discovered.get("tab_index"),
                        browser_name=b_disp,
                        hwnd=self.active_tab_context.hwnd,
                        browser_process=self.active_tab_context.browser_process,
                        reused_tab=True,
                        tab_action=tab_action,
                        active_tab_context=self.active_tab_context.to_dict(),
                    )

                if disc_page is not None:
                    await disc_page.goto(target_url, wait_until="domcontentloaded")
                    if gen is not None:
                        self.check_abort(gen)
                    real_title, real_url, _ = await self._wait_for_real_tab_metadata(
                        expected_domain=target_domain,
                        page=disc_page,
                        max_wait_s=1.2,
                        gen=gen,
                    )
                    p_url = real_url or str(getattr(disc_page, "url", "") or target_url)
                    p_title = real_title or focused_label
                    self.active_tab_context.update(url=p_url, tab_title=real_title or None, query=query)
                    self.app_tab_registry.record_browser_tab(
                        target_domain,
                        browser_name="Browser",
                        tab_title=real_title,
                        last_url=p_url,
                        last_query=query or "",
                        cdp_target_id=self.active_tab_context.cdp_target_id,
                        extra_protected_hosts=self.extra_protected_hosts,
                    )
                    tab_action = f"Reused existing {site_disp} tab: {p_title}"
                    logger.info(tab_action)
                    return _standard_action_result(
                        ok=True,
                        status="success",
                        browser_or_app="Browser",
                        tab_decision="reused",
                        verified_title=real_title,
                        verified_url=p_url,
                        detail=tab_action,
                        mode="cdp",
                        url=p_url,
                        title=p_title,
                        tab_title=p_title,
                        cdp_target_id=self.active_tab_context.cdp_target_id,
                        reused_tab=True,
                        tab_action=tab_action,
                        active_tab_context=self.active_tab_context.to_dict(),
                    )

                # Verified non-protected UIA target tab: navigate directly in-place via URL bar
                # (deterministic for YouTube search queries / replacing an active video page!).
                nav_inplace_fn = getattr(self.platform, "navigate_active_tab_in_place", None)
                if callable(nav_inplace_fn):
                    await self.run_blocking_checked(nav_inplace_fn, target_url, expected_generation=gen)
                else:
                    await self.run_blocking_checked(self.platform.send_hotkey, ["ctrl", "l"], expected_generation=gen)
                    await self.run_blocking_checked(self.platform.type_chunk, target_url, expected_generation=gen)
                    await self.run_blocking_checked(self.platform.press_enter, expected_generation=gen)

                real_title, real_url, real_idx = await self._wait_for_real_tab_metadata(
                    expected_domain=target_domain,
                    max_wait_s=1.2,
                    gen=gen,
                )
                resolved_url = real_url or target_url
                final_title = real_title or focused_label
                b_disp = self.active_tab_context.browser_name or browser_display_name(self.active_tab_context.browser_process)
                self.active_tab_context.update(
                    url=resolved_url,
                    tab_title=real_title or None,
                    tab_index=real_idx if real_idx is not None else discovered.get("tab_index"),
                    query=query,
                )
                self.app_tab_registry.record_browser_tab(
                    target_domain,
                    browser_name=b_disp,
                    browser_process=self.active_tab_context.browser_process,
                    hwnd=self.active_tab_context.hwnd,
                    tab_index=real_idx if real_idx is not None else discovered.get("tab_index"),
                    tab_title=real_title,
                    last_url=resolved_url,
                    last_query=query or "",
                    extra_protected_hosts=self.extra_protected_hosts,
                )
                tab_action = f"Reused existing {b_disp} {site_disp} tab: {final_title}"
                logger.info(tab_action)
                return _standard_action_result(
                    ok=True,
                    status="success",
                    browser_or_app=b_disp,
                    tab_decision="reused",
                    verified_title=real_title,
                    verified_url=resolved_url,
                    detail=tab_action,
                    mode="uia_in_place",
                    url=resolved_url,
                    title=final_title,
                    tab_title=final_title,
                    tab_index=real_idx if real_idx is not None else discovered.get("tab_index"),
                    browser_name=b_disp,
                    hwnd=self.active_tab_context.hwnd,
                    browser_process=self.active_tab_context.browser_process,
                    reused_tab=True,
                    tab_action=tab_action,
                    active_tab_context=self.active_tab_context.to_dict(),
                )

        # 2. If agent previously opened a non-protected tab (switching domains like YouTube -> Wikipedia),
        #    reuse it ONLY after selecting it AND fail-closed live verification passes!
        if self.active_tab_context.opened_by_agent and self.active_tab_context.last_domain:
            prev_domain = self.active_tab_context.last_domain
            prev_match = await self.find_existing_site_tab(prev_domain)
            if prev_match is not None:
                focused_label = await self._focus_discovered_tab(prev_match, target_domain=prev_domain, gen=gen)
                prev_page = prev_match.get("page") if prev_match.get("source") == "cdp" else None
                safe_ok, _live_url, _live_title = await self.verify_active_tab_safe(
                    expected_domain=prev_domain,
                    page=prev_page,
                    gen=gen,
                )
                if safe_ok:
                    if prev_page is not None:
                        await prev_page.goto(target_url, wait_until="domcontentloaded")
                        real_title, real_url, _ = await self._wait_for_real_tab_metadata(
                            expected_domain=target_domain,
                            page=prev_page,
                            max_wait_s=1.2,
                            gen=gen,
                        )
                        p_url = real_url or str(getattr(prev_page, "url", "") or target_url)
                        p_title = real_title or display_label
                        if target_domain and prev_domain != target_domain:
                            self.app_tab_registry.remove_browser_tab(prev_domain)
                        self.active_tab_context.update(url=p_url, site=site, tab_title=real_title or None, query=query, opened_by_agent=True)
                        self.app_tab_registry.record_browser_tab(
                            target_domain or p_url,
                            browser_name="Browser",
                            tab_title=real_title,
                            last_url=p_url,
                            last_query=query or "",
                            cdp_target_id=self.active_tab_context.cdp_target_id,
                            opened_by_agent=True,
                            extra_protected_hosts=self.extra_protected_hosts,
                        )
                        tab_action = f"Reused existing tab: {p_title}"
                        return _standard_action_result(
                            ok=True,
                            status="success",
                            browser_or_app="Browser",
                            tab_decision="reused",
                            verified_title=real_title,
                            verified_url=p_url,
                            detail=tab_action,
                            mode="cdp",
                            url=p_url,
                            title=p_title,
                            tab_title=p_title,
                            reused_tab=True,
                            tab_action=tab_action,
                            active_tab_context=self.active_tab_context.to_dict(),
                        )
                    nav_inplace_fn = getattr(self.platform, "navigate_active_tab_in_place", None)
                    if callable(nav_inplace_fn):
                        await self.run_blocking_checked(nav_inplace_fn, target_url, expected_generation=gen)
                    else:
                        await self.run_blocking_checked(self.platform.send_hotkey, ["ctrl", "l"], expected_generation=gen)
                        await self.run_blocking_checked(self.platform.type_chunk, target_url, expected_generation=gen)
                        await self.run_blocking_checked(self.platform.press_enter, expected_generation=gen)
                    real_title, real_url, real_idx = await self._wait_for_real_tab_metadata(
                        expected_domain=target_domain,
                        max_wait_s=1.2,
                        gen=gen,
                    )
                    resolved_url = real_url or target_url
                    shown_title = real_title or focused_label
                    b_disp = self.active_tab_context.browser_name or browser_display_name(self.active_tab_context.browser_process)
                    if target_domain and prev_domain != target_domain:
                        self.app_tab_registry.remove_browser_tab(prev_domain)
                    self.active_tab_context.update(
                        url=resolved_url,
                        site=site,
                        tab_title=real_title or None,
                        tab_index=real_idx,
                        query=query,
                        opened_by_agent=True,
                    )
                    self.app_tab_registry.record_browser_tab(
                        target_domain or resolved_url,
                        browser_name=b_disp,
                        browser_process=self.active_tab_context.browser_process,
                        hwnd=self.active_tab_context.hwnd,
                        tab_index=real_idx,
                        tab_title=real_title,
                        last_url=resolved_url,
                        last_query=query or "",
                        opened_by_agent=True,
                        extra_protected_hosts=self.extra_protected_hosts,
                    )
                    tab_action = f"Reused existing tab: {shown_title}"
                    return _standard_action_result(
                        ok=True,
                        status="success",
                        browser_or_app=b_disp,
                        tab_decision="reused",
                        verified_title=real_title,
                        verified_url=resolved_url,
                        detail=tab_action,
                        mode="uia_in_place",
                        url=resolved_url,
                        title=shown_title,
                        tab_title=shown_title,
                        tab_index=real_idx,
                        browser_name=b_disp,
                        hwnd=self.active_tab_context.hwnd,
                        browser_process=self.active_tab_context.browser_process,
                        reused_tab=True,
                        tab_action=tab_action,
                        active_tab_context=self.active_tab_context.to_dict(),
                    )

        # 3. No verified safe tab found -> open ONE verified blank new tab and navigate (NEVER touch the app tab!)
        return await self.open_verified_new_tab_and_navigate(
            target_url,
            site=site,
            query=query,
            reason="no_existing_tab",
            gen=gen,
        )

    async def navigate_single_tab(
        self,
        target_url: str,
        *,
        site: str | None = None,
        query: str | None = None,
        reuse_active_tab: bool = True,
        focus_only_if_found: bool = False,
        raw_utterance: str | None = None,
        gen: int | None = None,
    ) -> dict[str, Any]:
        """Alias delegating directly to the fail-closed safe_navigate_tab gateway."""
        return await self.safe_navigate_tab(
            target_url,
            site=site,
            query=query,
            reuse_active_tab=reuse_active_tab,
            focus_only_if_found=focus_only_if_found,
            raw_utterance=raw_utterance,
            gen=gen,
        )

    async def browser_task(
        self,
        action: str = "navigate",
        url: str | None = None,
        query: str | None = None,
        site: str | None = None,
        target_description: str | None = None,
        text: str | None = None,
        new_tab: bool = False,
        reuse_active_tab: bool | None = None,
        auto_play: bool = False,
        enter_after: bool = False,
        action_intent: str | None = None,
        raw_utterance: str | None = None,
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

        effective_utt = str(raw_utterance if raw_utterance is not None else self._last_user_utterance).strip()
        requested_new_tab = bool(new_tab) if reuse_active_tab is None else (not bool(reuse_active_tab))
        # Guard against hallucinated new_tab=True from LLM when raw user utterance never requested one
        if requested_new_tab and effective_utt and not guard_explicit_new_tab(True, effective_utt):
            logger.info("browser_task ignored hallucinated new_tab=True for utterance %r", effective_utt)
            requested_new_tab = False
        effective_reuse = not requested_new_tab

        intent: ActionIntent = (
            action_intent  # type: ignore[assignment]
            if action_intent in {"open_only", "search_only", "search_and_play", "control_existing", "close_target"}
            else classify_action_intent(
                effective_utt,
                action=action,
                query=query,
                auto_play=auto_play,
            )
        )

        # Named or generic close_tab / close_target MUST run BEFORE navigation routing so
        # browser_task(action="close_tab", site="youtube") locates & closes YouTube
        # instead of navigating to it or firing blind Ctrl+W on the HUD tab!
        if action == "close_tab" or intent == "close_target":
            target_dom = extract_domain(site or url or "")
            if target_dom:
                site_disp = "YouTube" if target_dom == "youtube.com" else (site or target_dom)
                discovered = await self.find_existing_site_tab(target_dom)
                if discovered is None:
                    msg_nf = f"I couldn't find an open {site_disp} tab to close."
                    return _standard_action_result(
                        ok=False,
                        status="not_found",
                        browser_or_app="Browser",
                        tab_decision="not_found",
                        detail=msg_nf,
                        mode="tab_not_found",
                        action="close_tab",
                        reused_tab=False,
                        verified=False,
                        tab_action=msg_nf,
                    )
                focused_label = await self._focus_discovered_tab(discovered, target_domain=target_dom, gen=gen)
                disc_page = discovered.get("page") if discovered.get("source") == "cdp" else None
                b_disp = str(
                    discovered.get("browser_name")
                    or self.active_tab_context.browser_name
                    or browser_display_name(self.active_tab_context.browser_process)
                )
                safe_ok, live_url, live_title = await self.verify_active_tab_safe(
                    expected_domain=target_dom,
                    page=disc_page,
                    gen=gen,
                )
                if not safe_ok:
                    msg_blk = f"Refused closing protected/unverified tab: {live_title or live_url or 'unknown'}"
                    return _standard_action_result(
                        ok=False,
                        status="blocked",
                        browser_or_app=b_disp,
                        tab_decision="blocked",
                        verified_title=live_title,
                        verified_url=live_url,
                        detail=msg_blk,
                        mode="blocked_protected_tab",
                        action="close_tab",
                        browser_name=b_disp,
                        reused_tab=False,
                        verified=False,
                        tab_action=msg_blk,
                    )
                if disc_page is not None:
                    await disc_page.close()
                    if self._active_page is disc_page:
                        self._active_page = None
                else:
                    await self.run_blocking_checked(
                        self.platform.send_hotkey,
                        ["ctrl", "w"],
                        expected_generation=gen,
                    )
                self.app_tab_registry.remove_browser_tab(target_dom)
                if extract_domain(self.active_tab_context.last_domain) == target_dom:
                    self.active_tab_context.clear()
                closed_title = live_title or focused_label
                msg_ok = f"Closed {b_disp} {site_disp} tab: {closed_title}"
                return _standard_action_result(
                    ok=True,
                    status="success",
                    browser_or_app=b_disp,
                    tab_decision="closed",
                    verified_title=closed_title,
                    verified_url=live_url,
                    detail=msg_ok,
                    mode="cdp" if disc_page is not None else "uia_closed_tab",
                    action="close_tab",
                    browser_name=b_disp,
                    tab_title=closed_title,
                    tab_action=msg_ok,
                    active_tab_context=self.active_tab_context.to_dict(),
                )

            # Generic "close tab" without a site name: fail-closed live check first
            browser_chk = await self._try_connect_cdp()
            if browser_chk is not None and browser_chk.contexts and browser_chk.contexts[0].pages:
                ctx = browser_chk.contexts[0]
                page = self._active_page if self._active_page in ctx.pages else ctx.pages[-1]
                safe_ok, live_url, live_title = await self.verify_active_tab_safe(page=page, gen=gen)
                if not safe_ok:
                    msg_blk = f"Refused closing protected/unverified tab: {live_title or live_url or 'unknown'}"
                    return _standard_action_result(
                        ok=False,
                        status="blocked",
                        browser_or_app="Browser",
                        tab_decision="blocked",
                        verified_title=live_title,
                        verified_url=live_url,
                        detail=msg_blk,
                        mode="blocked_protected_tab",
                        action="close_tab",
                        verified=False,
                        tab_action=msg_blk,
                    )
                closed_dom = extract_domain(live_url)
                await page.close()
                self._active_page = ctx.pages[-1] if ctx.pages else None
                if closed_dom:
                    self.app_tab_registry.remove_browser_tab(closed_dom)
                    if extract_domain(self.active_tab_context.last_domain) == closed_dom:
                        self.active_tab_context.clear()
                msg_ok = f"Closed tab: {live_title or live_url}"
                return _standard_action_result(
                    ok=True,
                    status="success",
                    browser_or_app="Browser",
                    tab_decision="closed",
                    verified_title=live_title,
                    verified_url=live_url,
                    detail=msg_ok,
                    mode="cdp",
                    action="close_tab",
                    tab_action=msg_ok,
                )

            fg_title, fg_proc = await self.run_blocking_checked(
                self.platform.get_active_window_info,
                expected_generation=gen,
            )
            b_disp = browser_display_name(fg_proc or fg_title)
            safe_ok, live_url, live_title = await self.verify_active_tab_safe(gen=gen)
            if not safe_ok:
                msg_blk = f"Refused Ctrl+W on protected/unverified tab: {live_title or live_url or 'unknown'}"
                return _standard_action_result(
                    ok=False,
                    status="blocked",
                    browser_or_app=b_disp,
                    tab_decision="blocked",
                    verified_title=live_title,
                    verified_url=live_url,
                    detail=msg_blk,
                    mode="blocked_protected_tab",
                    action="close_tab",
                    browser_name=b_disp,
                    verified=False,
                    tab_action=msg_blk,
                )
            await self.run_blocking_checked(self.platform.send_hotkey, ["ctrl", "w"], expected_generation=gen)
            closed_dom = extract_domain(live_url)
            if closed_dom:
                self.app_tab_registry.remove_browser_tab(closed_dom)
                if extract_domain(self.active_tab_context.last_domain) == closed_dom:
                    self.active_tab_context.clear()
            msg_ok = f"Closed {b_disp} tab: {live_title or live_url}"
            return _standard_action_result(
                ok=True,
                status="success",
                browser_or_app=b_disp,
                tab_decision="closed",
                verified_title=live_title,
                verified_url=live_url,
                detail=msg_ok,
                mode="keyboard_fallback",
                action="close_tab",
                browser_name=b_disp,
                tab_action=msg_ok,
            )

        # Route all navigation & search tasks through the shared single-tab helper
        if action in {"navigate", "search", "open_url", "focus_site"} or (url or query or site):
            normalized_site = normalize_stt_text(site) if site else None
            if not normalized_site and not url and query and self.active_tab_context.last_domain:
                normalized_site = self.active_tab_context.last_domain
            bare_focus = (
                action in {"navigate", "focus_site"}
                and not query
                and (not url or url.rstrip("/") in {"https://www.youtube.com", "https://youtube.com", "https://mail.google.com", "https://github.com"})
            )
            if action in {"pause_video", "resume_video", "mute_video", "unmute_video", "next_video", "skip_forward", "skip_back", "fullscreen"}:
                resolved_dom, _ = resolve_target_site(site or "youtube", self.active_tab_context)
                target_dom = resolved_dom or "youtube.com"
                match = await self.find_existing_site_tab(target_dom, prefer_audio=True)
                if match is not None:
                    focused = await self._focus_discovered_tab(match, target_domain=target_dom, gen=gen)
                    disc_page = match.get("page") if match.get("source") == "cdp" else None
                    safe_ok, live_url, live_title = await self.verify_active_tab_safe(
                        expected_domain=target_dom,
                        page=disc_page,
                        gen=gen,
                    )
                    if not safe_ok:
                        msg_blk = f"Blocked shortcut on unverified/protected tab: {live_title or live_url or 'unknown'}"
                        return _standard_action_result(
                            ok=False,
                            status="blocked",
                            browser_or_app=str(match.get("browser_name") or "Browser"),
                            tab_decision="blocked",
                            verified_title=live_title,
                            verified_url=live_url,
                            detail=msg_blk,
                            mode="blocked_protected_tab",
                            action=action,
                            reused_tab=False,
                            verified=False,
                            tab_action=msg_blk,
                        )
                    shortcut_for_video: dict[str, list[str]] = {
                        "pause_video": ["k"],
                        "resume_video": ["k"],
                        "mute_video": ["m"],
                        "unmute_video": ["m"],
                        "next_video": ["shift", "n"],
                        "skip_forward": ["l"],
                        "skip_back": ["j"],
                        "fullscreen": ["f"],
                    }
                    keys = shortcut_for_video[action]
                    await self.run_blocking_checked(self.platform.send_hotkey, keys, expected_generation=gen)
                    b_disp = str(match.get("browser_name") or self.active_tab_context.browser_name or "Browser")
                    tab_action = f"Focused existing {b_disp} YouTube tab: {focused}"
                    return _standard_action_result(
                        ok=True,
                        status="success",
                        browser_or_app=b_disp,
                        tab_decision="reused",
                        verified_title=live_title or focused,
                        verified_url=live_url,
                        detail=tab_action,
                        mode=f"{match['source']}_video_control",
                        action=action,
                        browser_name=b_disp,
                        keys=keys,
                        reused_tab=True,
                        tab_title=focused,
                        tab_action=tab_action,
                        active_tab_context=self.active_tab_context.to_dict(),
                    )
                msg_nf = f"No existing {target_dom} tab found"
                return _standard_action_result(
                    ok=False,
                    status="not_found",
                    browser_or_app="Browser",
                    tab_decision="not_found",
                    detail=msg_nf,
                    mode="no_matching_tab",
                    action=action,
                    reused_tab=False,
                    verified=False,
                    tab_action=msg_nf,
                )

            if action == "play_first_video":
                pass
            else:
                # Strict open_only hygiene: NEVER attach a stray ?search_query= on plain "open youtube"!
                if intent == "open_only" and action in {"navigate", "open_url", "focus_site"}:
                    query = None
                    if normalized_site and extract_domain(normalized_site) == "youtube.com":
                        url = "https://www.youtube.com/"
                target_url = build_navigation_url(url=url, query=query, site=normalized_site)
                want_play = bool(
                    (auto_play or intent == "search_and_play")
                    and extract_domain(target_url) == "youtube.com"
                )

                # If user says "now play the trailer" / "play the first video" while ALREADY on a YouTube
                # search results tab matching the active session, skip reloading and click directly in-place!
                if want_play and not query:
                    existing_yt = await self.find_existing_site_tab("youtube.com")
                    if existing_yt is not None:
                        focused_label = await self._focus_discovered_tab(existing_yt, target_domain="youtube.com", gen=gen)
                        disc_page = existing_yt.get("page") if existing_yt.get("source") == "cdp" else None
                        safe_ok, live_u, live_t = await self.verify_active_tab_safe(
                            expected_domain="youtube.com",
                            page=disc_page,
                            gen=gen,
                        )
                        if safe_ok:
                            b_disp = str(existing_yt.get("browser_name") or self.active_tab_context.browser_name or "Browser")
                            played, v_title, v_url, v_detail = await self._click_youtube_video_result(
                                target_description or self.active_tab_context.last_query or "trailer",
                                page=disc_page,
                                initial_title=live_t or focused_label,
                                initial_url=live_u or self.active_tab_context.last_url,
                                gen=gen,
                            )
                            if played:
                                self.active_tab_context.update(url=v_url, tab_title=v_title)
                                self.app_tab_registry.record_browser_tab(
                                    "youtube.com",
                                    browser_name=b_disp,
                                    hwnd=self.active_tab_context.hwnd,
                                    tab_index=existing_yt.get("tab_index"),
                                    tab_title=v_title,
                                    last_url=v_url,
                                    extra_protected_hosts=self.extra_protected_hosts,
                                )
                            return _standard_action_result(
                                ok=played,
                                status="success" if played else "partial",
                                browser_or_app=b_disp,
                                tab_decision="reused",
                                verified_title=v_title,
                                verified_url=v_url,
                                verified_state="playing" if played else "search_results_only",
                                detail=v_detail,
                                mode="cdp" if disc_page is not None else "uia_in_place",
                                url=v_url,
                                tab_title=v_title,
                                browser_name=b_disp,
                                reused_tab=True,
                                played_video=played,
                                verified=played,
                                tab_action=v_detail,
                                active_tab_context=self.active_tab_context.to_dict(),
                            )

                nav_res = await self.safe_navigate_tab(
                    target_url,
                    site=normalized_site,
                    query=query,
                    reuse_active_tab=effective_reuse,
                    focus_only_if_found=bare_focus or (intent == "open_only" and not query),
                    raw_utterance=effective_utt,
                    gen=gen,
                )
                if intent == "search_only" and query and nav_res.get("ok", True) is not False:
                    nav_res["verified_state"] = "search_results_only"
                    nav_res["played_video"] = False
                    if extract_domain(target_url) == "youtube.com":
                        nav_res["detail"] = f"Opened YouTube search results for '{query}'."
                elif want_play and query and nav_res.get("ok", True) is not False and nav_res.get("verified", True) is not False:
                    disc_page = (
                        self._active_page
                        if nav_res.get("mode") in {"cdp", "cdp_new_tab"} and self._active_page is not None
                        else None
                    )
                    # Reuse settled metadata from safe_navigate_tab when available; only poll again if still unsettled
                    if nav_res.get("verified_title") and not _is_placeholder_tab_title(str(nav_res.get("verified_title")), "youtube.com"):
                        settled_t = str(nav_res["verified_title"])
                        settled_u = str(nav_res.get("verified_url") or nav_res.get("url") or target_url)
                        settled_idx = nav_res.get("tab_index")
                    else:
                        settled_t, settled_u, settled_idx = await self.wait_for_settled_tab_metadata(
                            hwnd=nav_res.get("hwnd"),
                            expected_domain="youtube.com",
                            page=disc_page,
                            timeout_s=4.0,
                            poll_interval_s=0.25,
                            gen=gen,
                        )
                    played, v_title, v_url, v_detail = await self._click_youtube_video_result(
                        target_description or query,
                        page=disc_page,
                        initial_title=settled_t or str(nav_res.get("verified_title") or ""),
                        initial_url=settled_u or str(nav_res.get("verified_url") or target_url),
                        gen=gen,
                    )
                    final_title = v_title or settled_t
                    final_url = v_url or settled_u or str(nav_res.get("url") or target_url)
                    b_disp = str(nav_res.get("browser_name") or nav_res.get("browser_or_app") or "Browser")
                    self.active_tab_context.update(
                        url=final_url,
                        tab_title=final_title or None,
                        tab_index=settled_idx if settled_idx is not None else nav_res.get("tab_index"),
                        query=query,
                    )
                    self.app_tab_registry.record_browser_tab(
                        "youtube.com",
                        browser_name=b_disp,
                        hwnd=nav_res.get("hwnd"),
                        tab_index=settled_idx if settled_idx is not None else nav_res.get("tab_index"),
                        tab_title=final_title,
                        last_url=final_url,
                        last_query=query,
                        extra_protected_hosts=self.extra_protected_hosts,
                    )
                    nav_res["url"] = final_url
                    nav_res["verified_url"] = final_url
                    nav_res["verified_title"] = final_title
                    nav_res["tab_title"] = final_title
                    nav_res["played_video"] = played
                    nav_res["verified"] = played
                    nav_res["verified_state"] = "playing" if played else "search_results_only"
                    nav_res["ok"] = played
                    nav_res["status"] = "success" if played else "partial"
                    nav_res["detail"] = v_detail
                    nav_res["tab_action"] = f"[{b_disp}] {v_detail}" if b_disp and b_disp not in v_detail else v_detail
                    nav_res["active_tab_context"] = self.active_tab_context.to_dict()
                return nav_res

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
                safe_ok, live_url, live_title = await self.verify_active_tab_safe(page=page, gen=gen)
                if not safe_ok:
                    return {
                        "mode": "blocked_protected_tab",
                        "action": action,
                        "tab_action": f"Refused closing protected/unverified tab: {live_title or live_url or 'unknown'}",
                    }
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
            if action == "close_tab":
                safe_ok, live_url, live_title = await self.verify_active_tab_safe(gen=gen)
                if not safe_ok:
                    return {
                        "mode": "blocked_protected_tab",
                        "action": action,
                        "tab_action": f"Refused Ctrl+W on protected/unverified tab: {live_title or live_url or 'unknown'}",
                    }
            await self.run_blocking_checked(
                self.platform.send_hotkey,
                shortcut_map[action],
                expected_generation=gen,
            )
            return {"mode": "keyboard_fallback", "action": action}

        if action == "play_first_video":
            target_dom = extract_domain(site) or self.active_tab_context.last_domain or "youtube.com"
            discovered = await self.find_existing_site_tab(target_dom)
            if discovered is not None:
                focused_label = await self._focus_discovered_tab(discovered, target_domain=target_dom, gen=gen)
                disc_page = discovered.get("page") if discovered.get("source") == "cdp" else None
                b_disp = str(discovered.get("browser_name") or self.active_tab_context.browser_name or "Browser")
                played, v_title, v_url, v_detail = await self._click_youtube_video_result(
                    target_description or self.active_tab_context.last_query or "video",
                    page=disc_page,
                    initial_title=focused_label,
                    initial_url=str(discovered.get("url") or self.active_tab_context.last_url),
                    gen=gen,
                )
                if played:
                    self.active_tab_context.update(url=v_url, tab_title=v_title)
                    self.app_tab_registry.record_browser_tab(
                        target_dom,
                        browser_name=b_disp,
                        hwnd=self.active_tab_context.hwnd,
                        tab_index=discovered.get("tab_index"),
                        tab_title=v_title,
                        last_url=v_url,
                        extra_protected_hosts=self.extra_protected_hosts,
                    )
                return _standard_action_result(
                    ok=played,
                    status="success" if played else "partial",
                    browser_or_app=b_disp,
                    tab_decision="reused",
                    verified_title=v_title,
                    verified_url=v_url,
                    verified_state="playing" if played else "search_results_only",
                    detail=v_detail,
                    mode="cdp" if disc_page is not None else "uia_play_first",
                    action="play_first_video",
                    url=v_url,
                    browser_name=b_disp,
                    reused_tab=True,
                    played_video=played,
                    verified=played,
                    tab_title=v_title,
                    tab_action=v_detail,
                    active_tab_context=self.active_tab_context.to_dict(),
                )
            # No existing YouTube tab found -> open clean homepage once, settle, then click a real /watch?v= link!
            nav_res = await self.open_verified_new_tab_and_navigate(
                "https://www.youtube.com/",
                site="youtube",
                reason="no_existing_tab",
                gen=gen,
            )
            if nav_res.get("ok", True) is False or nav_res.get("verified", True) is False:
                return nav_res
            disc_page = (
                self._active_page
                if nav_res.get("mode") in {"cdp", "cdp_new_tab"} and self._active_page is not None
                else None
            )
            b_disp = str(nav_res.get("browser_name") or nav_res.get("browser_or_app") or "Browser")
            played, v_title, v_url, v_detail = await self._click_youtube_video_result(
                target_description or "video",
                page=disc_page,
                initial_title=str(nav_res.get("verified_title") or ""),
                initial_url=str(nav_res.get("verified_url") or "https://www.youtube.com/"),
                gen=gen,
            )
            if played:
                self.active_tab_context.update(url=v_url, tab_title=v_title)
                self.app_tab_registry.record_browser_tab(
                    "youtube.com",
                    browser_name=b_disp,
                    hwnd=nav_res.get("hwnd"),
                    tab_index=nav_res.get("tab_index"),
                    tab_title=v_title,
                    last_url=v_url,
                    extra_protected_hosts=self.extra_protected_hosts,
                )
            return _standard_action_result(
                ok=played,
                status="success" if played else "partial",
                browser_or_app=b_disp,
                tab_decision="opened_new",
                verified_title=v_title,
                verified_url=v_url,
                verified_state="playing" if played else "search_results_only",
                detail=v_detail,
                mode=str(nav_res.get("mode") or "uia_verified_new_tab"),
                action="play_first_video",
                url=v_url,
                browser_name=b_disp,
                reused_tab=False,
                played_video=played,
                verified=played,
                tab_title=v_title,
                tab_action=f"[{b_disp}] {v_detail}",
                active_tab_context=self.active_tab_context.to_dict(),
            )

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
            if fuzz is not None:
                score = float(fuzz.WRatio(query, node.name.lower()))
            else:
                score = SequenceMatcher(None, query, node.name.lower()).ratio() * 100.0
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
        res = await self.desktop_interact(
            action=action,
            target_description=target_description,
            text=text,
            shortcut=hotkey,
            enter_after=enter_after,
            emit=emit,
            skip_permission=skip_permission,
        )
        ok_val = bool(res.get("ok", True))
        return {
            **_standard_action_result(
                ok=ok_val,
                status="success" if ok_val else "failed",
                browser_or_app=app_name or "Desktop",
                tab_decision="none",
                verified_title=str(res.get("matched") or ""),
                detail=f"{action} on {app_name or 'active window'}" + (f": {res['matched']}" if res.get("matched") else ""),
            ),
            **res,
        }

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
        nav = await self.navigate_single_tab(
            compose_url,
            site="gmail",
            query=subject,
            reuse_active_tab=True,
            gen=gen,
        )
        mode = str(nav.get("mode") or "os_browser_initial")
        sent = False
        if mode == "cdp" and send_immediately and self._active_page is not None:
            send_btn = self._active_page.get_by_role("button", name="Send").first
            if await send_btn.count() > 0:
                await send_btn.click()
                sent = True
        elif send_immediately:
            await self.sleep_checked(1.2, expected_generation=gen)
            await self.run_blocking_checked(
                self.platform.send_hotkey,
                ["ctrl", "enter"],
                expected_generation=gen,
            )
            sent = True

        return {
            **nav,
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

    async def social_message(
        self,
        platform: str,
        action: str = "send_text",
        recipient: str = "",
        text: str = "",
        file_path: str | None = None,
        caption: str = "",
        confirmed: bool = False,
        *,
        emit: EmitCallback | None = None,
        skip_permission: bool = False,
        focus_timeout_s: float = 5.0,
    ) -> dict[str, Any]:
        """Stage or send messages/files/images across WhatsApp (WebView2/Web), Instagram, Facebook, and X."""
        plat = normalize_social_platform(platform)
        if plat is None:
            return _standard_action_result(
                ok=False,
                status="failed",
                browser_or_app=str(platform),
                tab_decision="none",
                detail=f"Unsupported messaging platform: {platform}",
            )
        gen = self.interrupt_bus.generation
        if not skip_permission and confirmed:
            fg_title = await self._get_foreground_title()
            await self.check_permission(
                "social_message",
                {"platform": plat, "action": action, "recipient": recipient, "text": text, "file_path": file_path},
                active_window_title=fg_title,
                app_name=plat.capitalize(),
                emit=emit,
            )

        # Native-app-first resolution (e.g., WhatsApp Desktop WebView2 or installed IG/FB/X PWA)
        # Never blindly open a browser URL or press keys if target app/tab cannot be verified!
        cdp_page = None
        dom = PLATFORM_DOMAINS[plat]
        if plat == "whatsapp":
            focused = await self.run_blocking_checked(
                self.platform.focus_matching_window,
                ["whatsapp", "WhatsApp"],
                expected_generation=gen,
            )
            if not focused:
                entry = self.app_indexer.resolve("whatsapp") if self.app_indexer is not None else None
                if entry is not None and entry.launch_kind != "url":
                    await self.run_blocking_checked(
                        self.platform.launch_entry,
                        entry,
                        expected_generation=gen,
                    )
                else:
                    existing = await self.find_existing_site_tab(dom)
                    if existing is not None:
                        await self._focus_discovered_tab(existing, target_domain=dom, gen=gen)
                        if existing.get("source") == "cdp":
                            cdp_page = existing.get("page")
        else:
            existing = await self.find_existing_site_tab(dom)
            if existing is not None:
                await self._focus_discovered_tab(existing, target_domain=dom, gen=gen)
                if existing.get("source") == "cdp":
                    cdp_page = existing.get("page")
            else:
                entry = self.app_indexer.resolve(plat) if self.app_indexer is not None else None
                if entry is not None and entry.launch_kind != "url":
                    await self.run_blocking_checked(
                        self.platform.launch_entry,
                        entry,
                        expected_generation=gen,
                    )

        # Wait up to ~5s for target app/tab to genuinely hold foreground focus (fail-closed!)
        if cdp_page is None:
            from orchestrator.security.foreground_guard import assert_safe_keyboard_target

            deadline = time.monotonic() + max(0.0, float(focus_timeout_s))
            last_guard_reason = f"'{plat}' did not gain foreground focus."
            focused_ok = False
            while True:
                self.interrupt_bus.raise_if_aborted(gen)
                allowed, reason, _snap = assert_safe_keyboard_target(
                    expected_app=plat,
                    expected_domains={dom},
                    extra_protected_hosts=getattr(self, "extra_protected_hosts", None),
                    platform_adapter=self.platform,
                )
                if allowed:
                    focused_ok = True
                    break
                last_guard_reason = reason
                if time.monotonic() >= deadline:
                    break
                await asyncio.sleep(0.15)
            if not focused_ok:
                return _standard_action_result(
                    ok=False,
                    status="blocked",
                    browser_or_app=plat.capitalize(),
                    tab_decision="blocked",
                    detail=(
                        f"Refused to type recipient '{recipient}' because {plat.capitalize()} "
                        f"did not gain verified foreground focus within 5s ({last_guard_reason})."
                    ),
                    verified=False,
                )

        if plat == "whatsapp":
            from orchestrator.adapters.whatsapp_sender import (
                format_whatsapp_spoken_reply,
                send_whatsapp_message,
            )

            env = await send_whatsapp_message(
                recipient=recipient,
                text=(caption or text).strip(),
                attachment_path=file_path,
                confirmed=confirmed,
                page=cdp_page,
                platform_adapter=self.platform,
                extra_protected_hosts=getattr(self, "extra_protected_hosts", None),
                wall_time_s=20.0,
            )
            return _standard_action_result(
                ok=(env.status == "success" and env.verified),
                status=env.status,
                browser_or_app="WhatsApp",
                tab_decision="reused" if env.status in {"success", "awaiting_approval", "partial"} else "blocked",
                detail=format_whatsapp_spoken_reply(env),
                verified=env.verified,
                evidence=env.evidence,
            )

        adapter = SocialMessagingAdapter(
            platform_adapter=self.platform,
            extra_protected_hosts=getattr(self, "extra_protected_hosts", None),
        )
        try:
            return await asyncio.wait_for(
                adapter.execute(
                    platform=plat,
                    action=action,  # type: ignore[arg-type]
                    recipient=recipient,
                    text=text,
                    file_path=file_path,
                    caption=caption,
                    confirmed=confirmed,
                    page=cdp_page,
                ),
                timeout=20.0,
            )
        except asyncio.TimeoutError:
            return _standard_action_result(
                ok=False,
                status="blocked",
                browser_or_app=plat.capitalize(),
                tab_decision="blocked",
                detail=f"{plat.capitalize()} messaging action timed out after 20s (stopped safely without hanging).",
                verified=False,
            )

    async def write_document_text(
        self,
        app: str,
        content: str,
        mode: str = "append",
        target_file: str | None = None,
        format_hints: dict[str, Any] | None = None,
        *,
        emit: EmitCallback | None = None,
        skip_permission: bool = False,
    ) -> dict[str, Any]:
        """Write clean, verified text into Windows 11 Notepad (RichEditD2DPT) or Microsoft Word (COM / .docx)."""
        app_low = str(app or "notepad").strip().lower()
        target_name = "Microsoft Word" if "word" in app_low else "Notepad"
        gen = self.interrupt_bus.generation
        if not skip_permission:
            fg_title = await self._get_foreground_title()
            await self.check_permission(
                "write_document_text",
                {"app": app_low, "mode": mode, "chars": len(content)},
                active_window_title=fg_title,
                app_name=target_name,
                emit=emit,
            )

        if target_name == "Notepad":
            try:
                await self.launch_or_focus_app("notepad", skip_permission=True)
            except Exception:
                pass
            await self.sleep_checked(0.25, expected_generation=gen)
            return await self.run_blocking_checked(
                lambda: write_to_notepad(
                    content,
                    mode=mode if mode in {"append", "replace", "at_cursor"} else "append",  # type: ignore[arg-type]
                    send_hotkey_fn=self.platform.send_hotkey,
                ),
                expected_generation=gen,
            )

        if not target_file:
            try:
                await self.launch_or_focus_app("microsoft word", skip_permission=True)
            except Exception:
                pass
        return await self.run_blocking_checked(
            lambda: write_to_word(
                content,
                target_file=target_file,
                mode=mode if mode in {"append", "replace", "at_cursor"} else "append",  # type: ignore[arg-type]
                format_hints=format_hints,
                send_hotkey_fn=self.platform.send_hotkey,
                open_file_fn=self.platform.open_path,
            ),
            expected_generation=gen,
        )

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

"""Windows OSAdapter implementation with guarded Win32/UIA/DPI imports."""

from __future__ import annotations

import ctypes
import logging
import os
import platform
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

from adapters.base import (
    EnvironmentCapabilities,
    MonitorInfo,
    OSAdapter,
    ScreenCapture,
    SemanticElement,
    compress_pil_image,
    move_path_to_trash,
)

logger = logging.getLogger(__name__)


def _require_windows() -> None:
    if sys.platform != "win32":
        raise RuntimeError("WindowsAdapter methods require Windows (win32).")


class WindowsAdapter(OSAdapter):
    os_name = "Windows"

    def _enumerate_monitors(self) -> list[MonitorInfo]:
        if sys.platform != "win32":
            return [MonitorInfo(id="display-1", width=1920, height=1080, dpi_scale=1.0, primary=True)]
        monitors: list[MonitorInfo] = []
        try:
            from ctypes import wintypes

            user32 = ctypes.windll.user32
            shcore = getattr(ctypes.windll, "shcore", None)

            MONITORENUMPROC = ctypes.WINFUNCTYPE(
                wintypes.BOOL,
                wintypes.HMONITOR,
                wintypes.HDC,
                ctypes.POINTER(wintypes.RECT),
                wintypes.LPARAM,
            )

            def _cb(hmon: Any, _hdc: Any, lprect: Any, _lparam: Any) -> bool:
                rect = lprect.contents
                idx = len(monitors) + 1
                scale = 1.0
                if shcore is not None and hasattr(shcore, "GetScaleFactorForMonitor"):
                    factor = ctypes.c_int(100)
                    try:
                        if shcore.GetScaleFactorForMonitor(hmon, ctypes.byref(factor)) == 0:
                            scale = max(1.0, float(factor.value) / 100.0)
                    except Exception:
                        scale = 1.0
                monitors.append(
                    MonitorInfo(
                        id=f"display-{idx}",
                        width=max(1, int(rect.right - rect.left)),
                        height=max(1, int(rect.bottom - rect.top)),
                        dpi_scale=scale,
                        left=int(rect.left),
                        top=int(rect.top),
                        primary=(rect.left == 0 and rect.top == 0),
                    )
                )
                return True

            user32.EnumDisplayMonitors(0, 0, MONITORENUMPROC(_cb), 0)
        except Exception:
            pass
        if not monitors:
            try:
                w = ctypes.windll.user32.GetSystemMetrics(0)
                h = ctypes.windll.user32.GetSystemMetrics(1)
                monitors.append(MonitorInfo(id="display-1", width=max(1, w), height=max(1, h)))
            except Exception:
                monitors.append(MonitorInfo(id="display-1", width=1920, height=1080))
        return monitors

    def list_apps(self) -> list[dict[str, Any]]:
        if sys.platform != "win32":
            return []
        from orchestrator.core.app_indexer import AppIndexer

        indexer = AppIndexer()
        indexer.build_index_sync(include_system_scan=True)
        return [entry.model_dump() for entry in indexer.all_entries()]

    def launch_app(self, app_name: str) -> dict[str, Any]:
        _require_windows()
        target = app_name.strip()
        if not target:
            return {"ok": False, "detail": "Empty app name."}
        try:
            os.startfile(target)  # type: ignore[attr-defined]
            return {"ok": True, "app": target, "method": "os.startfile"}
        except OSError:
            try:
                subprocess.Popen([target], shell=False)
                return {"ok": True, "app": target, "method": "subprocess"}
            except OSError as exc:
                return {"ok": False, "detail": str(exc)}

    def list_windows(self) -> list[dict[str, Any]]:
        if sys.platform != "win32":
            return []
        windows: list[dict[str, Any]] = []
        try:
            import pygetwindow as gw

            for win in gw.getAllWindows():
                title = (getattr(win, "title", "") or "").strip()
                if title and getattr(win, "visible", True):
                    windows.append(
                        {
                            "title": title,
                            "left": int(getattr(win, "left", 0)),
                            "top": int(getattr(win, "top", 0)),
                            "width": int(getattr(win, "width", 0)),
                            "height": int(getattr(win, "height", 0)),
                            "active": bool(getattr(win, "isActive", False)),
                        }
                    )
        except Exception as exc:
            logger.debug("list_windows failed: %s", exc)
        return windows

    def focus_window(self, title_hint: str) -> dict[str, Any]:
        _require_windows()
        hint = title_hint.strip().lower()
        try:
            import pygetwindow as gw

            for win in gw.getAllWindows():
                title = (getattr(win, "title", "") or "").strip()
                if title and hint in title.lower():
                    try:
                        if getattr(win, "isMinimized", False):
                            win.restore()
                        win.activate()
                    except Exception:
                        hwnd = getattr(win, "_hWnd", None)
                        if hwnd:
                            ctypes.windll.user32.ShowWindow(hwnd, 9)
                            ctypes.windll.user32.SetForegroundWindow(hwnd)
                    return {"ok": True, "title": title}
        except Exception as exc:
            return {"ok": False, "detail": str(exc)}
        return {"ok": False, "detail": f"No visible window matching '{title_hint}'."}

    def get_ui_tree(self, max_nodes: int = 80) -> dict[str, Any]:
        if sys.platform != "win32":
            return {"window_title": "", "elements": []}
        try:
            import uiautomation as auto
        except ImportError:
            return {"window_title": "", "elements": [], "detail": "uiautomation unavailable"}

        elements: list[dict[str, Any]] = []
        win_title = ""
        with auto.UIAutomationInitializerInThread():
            root = auto.GetForegroundControl()
            if root is None:
                return {"window_title": "", "elements": []}
            win_title = (getattr(root, "Name", "") or "").strip()
            stack: list[tuple[Any, int]] = [(root, 0)]
            while stack and len(elements) < max_nodes:
                ctrl, depth = stack.pop(0)
                if depth > 8:
                    continue
                try:
                    cname = (getattr(ctrl, "Name", "") or "").strip()
                    ctype = str(getattr(ctrl, "ControlTypeName", "") or "").replace("Control", "")
                    rect = getattr(ctrl, "BoundingRectangle", None)
                    bounds = (
                        (int(rect.left), int(rect.top), int(rect.width()), int(rect.height()))
                        if rect is not None
                        else None
                    )
                    if cname and ctype in {
                        "Button",
                        "Edit",
                        "MenuItem",
                        "TabItem",
                        "CheckBox",
                        "RadioButton",
                        "ComboBox",
                        "Hyperlink",
                        "ListItem",
                        "Document",
                    }:
                        auto_id = (getattr(ctrl, "AutomationId", "") or "").strip()
                        val = ""
                        try:
                            vp = ctrl.GetValuePattern()
                            if vp is not None:
                                val = str(vp.Value or "")[:120]
                        except Exception:
                            pass
                        elem = SemanticElement(
                            id=auto_id or f"uia-{len(elements) + 1}",
                            role=ctype.lower(),
                            name=cname[:120],
                            value=val,
                            bounds=bounds,
                            enabled=bool(getattr(ctrl, "IsEnabled", True)),
                            focused=bool(getattr(ctrl, "HasKeyboardFocus", False)),
                        )
                        elements.append(elem.to_dict())
                    for child in ctrl.GetChildren():
                        stack.append((child, depth + 1))
                except Exception:
                    continue
        return {"window_title": win_title, "elements": elements}

    def mouse_action(
        self,
        action: str,
        x: int | None = None,
        y: int | None = None,
        end_x: int | None = None,
        end_y: int | None = None,
        clicks: int = 1,
        button: str = "left",
        delta: int = 0,
    ) -> dict[str, Any]:
        _require_windows()
        from pynput.mouse import Button, Controller

        mouse = Controller()
        btn = Button.right if button == "right" else Button.middle if button == "middle" else Button.left
        if x is not None and y is not None:
            mouse.position = (int(x), int(y))

        act = action.strip().lower()
        if act == "click":
            mouse.click(btn, max(1, clicks))
        elif act == "double_click":
            mouse.click(btn, 2)
        elif act == "right_click":
            mouse.click(Button.right, 1)
        elif act == "drag":
            if end_x is None or end_y is None:
                return {"ok": False, "detail": "drag requires end_x and end_y."}
            mouse.press(btn)
            time.sleep(0.05)
            mouse.position = (int(end_x), int(end_y))
            time.sleep(0.05)
            mouse.release(btn)
        elif act == "scroll":
            mouse.scroll(0, int(delta or -3))
        else:
            return {"ok": False, "detail": f"Unsupported mouse action: {action}"}
        return {"ok": True, "action": act, "x": x, "y": y}

    def keyboard_action(
        self,
        action: str,
        text: str = "",
        hotkey: str = "",
    ) -> dict[str, Any]:
        _require_windows()
        from pynput.keyboard import Controller, Key

        kb = Controller()
        act = action.strip().lower()
        if act in {"type", "type_text"}:
            if text:
                kb.type(text)
            return {"ok": True, "action": "type_text", "chars": len(text)}

        if act in {"hotkey", "shortcut"} and hotkey:
            special = {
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
            }
            parts = [p.strip().lower() for p in hotkey.split("+") if p.strip()]
            keys: list[Any] = [special.get(p, p[0] if len(p) == 1 else p) for p in parts]
            for k in keys[:-1]:
                kb.press(k)
            if keys:
                kb.tap(keys[-1])
            for k in reversed(keys[:-1]):
                kb.release(k)
            return {"ok": True, "action": "hotkey", "hotkey": hotkey}

        return {"ok": False, "detail": f"Unsupported keyboard action: {action}"}

    def set_volume(self, action: str, value: int | None = None) -> dict[str, Any]:
        _require_windows()
        vk_map = {
            "volume_mute": 0xAD,
            "mute": 0xAD,
            "unmute": 0xAD,
            "volume_down": 0xAE,
            "volume_up": 0xAF,
            "media_next": 0xB0,
            "media_prev": 0xB1,
            "media_play_pause": 0xB3,
        }
        if action in vk_map:
            vk = vk_map[action]
            taps = max(1, min(10, (value or 10) // 2)) if action in {"volume_up", "volume_down"} else 1
            for _ in range(taps):
                ctypes.windll.user32.keybd_event(vk, 0, 1, 0)
                ctypes.windll.user32.keybd_event(vk, 0, 3, 0)
            return {"ok": True, "action": action, "taps": taps}
        return {"ok": False, "detail": f"Unsupported volume action: {action}"}

    def file_ops(
        self,
        action: str,
        path: str,
        destination: str | None = None,
        content: str | None = None,
    ) -> dict[str, Any]:
        p = Path(os.path.expandvars(os.path.expanduser(path))).resolve()
        act = action.strip().lower()
        if act == "list":
            if not p.is_dir():
                return {"ok": False, "detail": f"Not a directory: {p}"}
            items = [item.name for item in sorted(p.iterdir(), key=lambda x: x.name.lower())[:80]]
            return {"ok": True, "path": str(p), "items": items}
        if act == "create_folder":
            p.mkdir(parents=True, exist_ok=True)
            return {"ok": True, "path": str(p)}
        if act == "create_file":
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(content or "", encoding="utf-8")
            return {"ok": True, "path": str(p)}
        if act == "move":
            if not destination:
                return {"ok": False, "detail": "move requires destination."}
            dest = Path(os.path.expandvars(os.path.expanduser(destination))).resolve()
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(p), str(dest))
            return {"ok": True, "source": str(p), "destination": str(dest)}
        if act in {"delete", "remove"}:
            ok, detail = move_path_to_trash(p)
            return {"ok": ok, "detail": detail}
        if act == "open" and sys.platform == "win32":
            os.startfile(str(p))  # type: ignore[attr-defined]
            return {"ok": True, "path": str(p)}
        return {"ok": False, "detail": f"Unsupported file_ops action: {action}"}

    def capture_screen(self, max_width: int = 1280) -> ScreenCapture:
        _require_windows()
        from PIL import ImageGrab

        monitors = self._enumerate_monitors()
        primary = next((m for m in monitors if m.primary), monitors[0])
        fg_title = ""
        try:
            hwnd = ctypes.windll.user32.GetForegroundWindow()
            if hwnd:
                length = ctypes.windll.user32.GetWindowTextLengthW(hwnd)
                if length > 0:
                    buf = ctypes.create_unicode_buffer(length + 1)
                    ctypes.windll.user32.GetWindowTextW(hwnd, buf, length + 1)
                    fg_title = buf.value
        except Exception:
            pass

        img = ImageGrab.grab()
        return compress_pil_image(
            img,
            logical_width=primary.width,
            logical_height=primary.height,
            max_width=max_width,
            dpi_scale=primary.dpi_scale,
            active_window_title=fg_title,
        )

    def read_clipboard(self) -> str:
        if sys.platform != "win32":
            return ""
        try:
            import tkinter as tk

            r = tk.Tk()
            r.withdraw()
            val = r.clipboard_get()
            r.destroy()
            return str(val)
        except Exception:
            return ""

    def write_clipboard(self, text: str) -> bool:
        if sys.platform != "win32":
            return False
        try:
            import tkinter as tk

            r = tk.Tk()
            r.withdraw()
            r.clipboard_clear()
            r.clipboard_append(text)
            r.update()
            r.destroy()
            return True
        except Exception:
            return False

    def discover_environment(self, indexed_apps: int = 0) -> EnvironmentCapabilities:
        arch = "arm64" if "arm" in platform.machine().lower() else "x64"
        monitors = self._enumerate_monitors()
        layers = ["api", "ui_tree", "vision_gui", "script_runner"]
        try:
            import playwright  # noqa: F401

            layers.insert(2, "browser_dom")
        except ImportError:
            pass

        return EnvironmentCapabilities(
            os="Windows",
            arch=arch,
            display_server="win32",
            monitors=monitors,
            indexed_apps=indexed_apps,
            available_layers=layers,
            missing_permissions=[],
            app_launch=True,
            url_open=True,
            volume_control=True,
            window_management=True,
            input_automation=True,
            guidance="",
        )

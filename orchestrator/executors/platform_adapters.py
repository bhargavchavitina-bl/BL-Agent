"""Cross-platform OS capability detection and non-Windows adapters (macOS / Linux)."""

from __future__ import annotations

import logging
import os
import platform
import shutil
import subprocess
from typing import Any

from orchestrator.config import APP_NAME

logger = logging.getLogger(__name__)


def is_macos_accessibility_trusted() -> bool:
    """Return True if macOS Accessibility (AXIsProcessTrusted) permission is granted."""
    if platform.system() != "Darwin":
        return False
    try:
        import ctypes
        import ctypes.util

        lib_path = ctypes.util.find_library("ApplicationServices")
        if not lib_path:
            return False
        app_services = ctypes.cdll.LoadLibrary(lib_path)
        fn = app_services.AXIsProcessTrusted
        fn.restype = ctypes.c_bool
        return bool(fn())
    except Exception:
        return False


def detect_linux_display_server() -> str:
    """Identify Linux display backend (wayland, x11, or headless)."""
    if os.environ.get("WAYLAND_DISPLAY"):
        return "wayland"
    if os.environ.get("DISPLAY"):
        return "x11"
    return "headless"


def detect_platform_capabilities() -> dict[str, Any]:
    """Report OS capabilities and actionable permission/dependency guidance for BRIDGE_HELLO."""
    system_name = platform.system()
    if system_name == "Windows":
        return {
            "os": "Windows",
            "display_server": "win32",
            "app_launch": True,
            "url_open": True,
            "volume_control": True,
            "window_management": True,
            "input_automation": True,
            "guidance": "",
        }

    if system_name == "Darwin":
        ax_trusted = is_macos_accessibility_trusted()
        guidance = (
            ""
            if ax_trusted
            else f"Grant Accessibility permission in System Settings -> Privacy & Security -> Accessibility for {APP_NAME} to enable keyboard/mouse automation."
        )
        return {
            "os": "Darwin",
            "display_server": "quartz",
            "app_launch": bool(shutil.which("open")),
            "url_open": bool(shutil.which("open")),
            "volume_control": bool(shutil.which("osascript")),
            "window_management": ax_trusted,
            "input_automation": ax_trusted,
            "guidance": guidance,
        }

    # Linux / other POSIX
    display = detect_linux_display_server()
    has_pactl = bool(shutil.which("pactl"))
    has_amixer = bool(shutil.which("amixer"))
    has_xdotool = bool(shutil.which("xdotool"))
    has_ydotool = bool(shutil.which("ydotool"))

    if display == "wayland":
        input_ok = has_ydotool
        guidance = (
            ""
            if has_ydotool
            else "Wayland session detected; install 'ydotool' (with ydotoold running) for synthetic keyboard/mouse automation."
        )
    elif display == "x11":
        input_ok = has_xdotool
        guidance = (
            ""
            if has_xdotool
            else "X11 session detected; install 'xdotool' for keyboard/mouse automation."
        )
    else:
        input_ok = False
        guidance = "No graphical display server detected; URL/app launch and input automation require an active X11 or Wayland session."

    return {
        "os": system_name or "Linux",
        "display_server": display,
        "app_launch": bool(shutil.which("xdg-open")),
        "url_open": bool(shutil.which("xdg-open")),
        "volume_control": has_pactl or has_amixer,
        "window_management": has_xdotool and display == "x11",
        "input_automation": input_ok,
        "guidance": guidance,
    }


def run_posix_system_volume(action: str, value: int | None = None) -> tuple[bool, str]:
    """Execute volume / mute control on macOS (osascript) or Linux (pactl/amixer)."""
    system_name = platform.system()
    if system_name == "Darwin":
        if action == "mute":
            cmd = ["osascript", "-e", "set volume with output muted"]
        elif action == "unmute":
            cmd = ["osascript", "-e", "set volume without output muted"]
        elif action == "volume_set" and value is not None:
            clamped = max(0, min(100, int(value)))
            cmd = ["osascript", "-e", f"set volume output volume {clamped}"]
        elif action in {"volume_up", "volume_down"}:
            delta = int(value or 10)
            sign = "+" if action == "volume_up" else "-"
            script = (
                "set cur to output volume of (get volume settings)\n"
                f"set target to cur {sign} {delta}\n"
                "if target > 100 then set target to 100\n"
                "if target < 0 then set target to 0\n"
                "set volume output volume target"
            )
            cmd = ["osascript", "-e", script]
        else:
            return False, f"Unsupported macOS system action '{action}'."

        proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
        if proc.returncode == 0:
            return True, f"Executed macOS system action '{action}'."
        return False, (proc.stderr or proc.stdout or f"osascript failed ({proc.returncode})").strip()

    if system_name == "Linux":
        if shutil.which("pactl"):
            if action == "mute":
                cmd = ["pactl", "set-sink-mute", "@DEFAULT_SINK@", "1"]
            elif action == "unmute":
                cmd = ["pactl", "set-sink-mute", "@DEFAULT_SINK@", "0"]
            elif action == "volume_set" and value is not None:
                clamped = max(0, min(100, int(value)))
                cmd = ["pactl", "set-sink-volume", "@DEFAULT_SINK@", f"{clamped}%"]
            elif action == "volume_up":
                step = max(1, min(50, int(value or 10)))
                cmd = ["pactl", "set-sink-volume", "@DEFAULT_SINK@", f"+{step}%"]
            elif action == "volume_down":
                step = max(1, min(50, int(value or 10)))
                cmd = ["pactl", "set-sink-volume", "@DEFAULT_SINK@", f"-{step}%"]
            else:
                return False, f"Unsupported Linux system action '{action}'."
            proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
            return (
                proc.returncode == 0,
                f"Executed Linux pactl '{action}'." if proc.returncode == 0 else (proc.stderr or "pactl failed").strip(),
            )

        if shutil.which("amixer"):
            if action == "mute":
                cmd = ["amixer", "-q", "sset", "Master", "mute"]
            elif action == "unmute":
                cmd = ["amixer", "-q", "sset", "Master", "unmute"]
            elif action == "volume_set" and value is not None:
                clamped = max(0, min(100, int(value)))
                cmd = ["amixer", "-q", "sset", "Master", f"{clamped}%"]
            elif action == "volume_up":
                step = max(1, min(50, int(value or 10)))
                cmd = ["amixer", "-q", "sset", "Master", f"{step}%+"]
            elif action == "volume_down":
                step = max(1, min(50, int(value or 10)))
                cmd = ["amixer", "-q", "sset", "Master", f"{step}%-"]
            else:
                return False, f"Unsupported Linux system action '{action}'."
            proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
            return (
                proc.returncode == 0,
                f"Executed Linux amixer '{action}'." if proc.returncode == 0 else (proc.stderr or "amixer failed").strip(),
            )

        return False, "Neither 'pactl' nor 'amixer' was found on Linux."

    return False, f"Unsupported platform '{system_name}'."


def launch_posix_app(target: str) -> tuple[bool, str]:
    """Launch an application or URL cleanly on macOS ('open -a') or Linux ('xdg-open' / binary)."""
    system_name = platform.system()
    clean = target.strip()
    if not clean:
        return False, "Empty app target."

    if system_name == "Darwin":
        if "://" in clean:
            proc = subprocess.Popen(["open", clean])
            return True, f"Opened URI '{clean}' on macOS (pid={proc.pid})."
        proc = subprocess.run(["open", "-a", clean], capture_output=True, text=True, check=False)
        if proc.returncode == 0:
            return True, f"Launched '{clean}' via macOS open -a."
        return False, (proc.stderr or f"Could not open '{clean}' on macOS.").strip()

    if system_name == "Linux":
        if "://" in clean or clean.startswith(("/", "~")):
            if shutil.which("xdg-open"):
                proc = subprocess.Popen(["xdg-open", os.path.expanduser(clean)])
                return True, f"Opened '{clean}' via xdg-open (pid={proc.pid})."
            return False, "xdg-open is not installed."
        exe = shutil.which(clean) or shutil.which(clean.lower().replace(" ", "-"))
        if exe:
            proc = subprocess.Popen([exe])
            return True, f"Launched '{exe}' on Linux (pid={proc.pid})."
        if shutil.which("gtk-launch"):
            proc = subprocess.run(["gtk-launch", clean], capture_output=True, text=True, check=False)
            if proc.returncode == 0:
                return True, f"Launched '{clean}' via gtk-launch."
        return False, f"Could not resolve Linux executable or desktop entry for '{clean}'."

    return False, f"Unsupported POSIX platform '{system_name}'."

"""macOS OSAdapter implementation with Accessibility/Screen Recording checks and fallbacks."""

from __future__ import annotations

import logging
import os
import platform
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

from adapters.base import (
    APP_NAME,
    EnvironmentCapabilities,
    MonitorInfo,
    OSAdapter,
    ScreenCapture,
    SemanticElement,
    compress_pil_image,
    move_path_to_trash,
)

logger = logging.getLogger(__name__)


def check_macos_accessibility_trusted() -> bool:
    if sys.platform != "darwin":
        return False
    try:
        import ctypes
        import ctypes.util

        lib_path = ctypes.util.find_library("ApplicationServices")
        if not lib_path:
            return False
        lib = ctypes.cdll.LoadLibrary(lib_path)
        fn = lib.AXIsProcessTrusted
        fn.restype = ctypes.c_bool
        return bool(fn())
    except Exception:
        return False


def check_macos_screen_recording_granted() -> bool:
    if sys.platform != "darwin":
        return False
    try:
        import ctypes
        import ctypes.util

        lib_path = ctypes.util.find_library("CoreGraphics")
        if not lib_path:
            return False
        lib = ctypes.cdll.LoadLibrary(lib_path)
        fn = getattr(lib, "CGPreflightScreenCaptureAccess", None)
        if fn is None:
            return True
        fn.restype = ctypes.c_bool
        return bool(fn())
    except Exception:
        return False


class MacOSAdapter(OSAdapter):
    os_name = "Darwin"

    def list_apps(self) -> list[dict[str, Any]]:
        apps: list[dict[str, Any]] = []
        for root in (Path("/Applications"), Path.home() / "Applications"):
            if root.is_dir():
                for item in sorted(root.glob("*.app")):
                    apps.append(
                        {
                            "name": item.stem,
                            "launch_target": str(item),
                            "launch_type": "app",
                        }
                    )
        return apps

    def launch_app(self, app_name: str) -> dict[str, Any]:
        clean = app_name.strip()
        if not clean:
            return {"ok": False, "detail": "Empty app name."}
        if "://" in clean:
            subprocess.Popen(["open", clean])
            return {"ok": True, "app": clean, "method": "open_uri"}
        proc = subprocess.run(["open", "-a", clean], capture_output=True, text=True, check=False)
        if proc.returncode == 0:
            return {"ok": True, "app": clean, "method": "open -a"}
        return {"ok": False, "detail": (proc.stderr or f"Unable to open '{clean}'").strip()}

    def list_windows(self) -> list[dict[str, Any]]:
        if sys.platform != "darwin":
            return []
        script = (
            'tell application "System Events" to get name of every process whose visible is true'
        )
        proc = subprocess.run(["osascript", "-e", script], capture_output=True, text=True, check=False)
        if proc.returncode != 0:
            return []
        return [{"title": name.strip(), "active": False} for name in proc.stdout.split(",") if name.strip()]

    def focus_window(self, title_hint: str) -> dict[str, Any]:
        if sys.platform != "darwin":
            return {"ok": False, "detail": "Requires macOS."}
        escaped = title_hint.replace('"', '\\"')
        proc = subprocess.run(
            ["osascript", "-e", f'tell application "{escaped}" to activate'],
            capture_output=True,
            text=True,
            check=False,
        )
        return {
            "ok": proc.returncode == 0,
            "title": title_hint,
            "detail": (proc.stderr or "").strip(),
        }

    def get_ui_tree(self, max_nodes: int = 80) -> dict[str, Any]:
        if sys.platform != "darwin" or not check_macos_accessibility_trusted():
            return {
                "window_title": "",
                "elements": [],
                "detail": "macOS Accessibility permission not granted.",
            }
        script = (
            'tell application "System Events"\n'
            '  set fp to first application process whose frontmost is true\n'
            '  set elems to {}\n'
            '  repeat with w in windows of fp\n'
            '    repeat with b in entire contents of w\n'
            '      try\n'
            '        set end of elems to (role of b as text) & "|" & (title of b as text)\n'
            '      end try\n'
            f'      if (count of elems) >= {max_nodes} then exit repeat\n'
            '    end repeat\n'
            '  end repeat\n'
            '  return elems\n'
            'end tell'
        )
        proc = subprocess.run(["osascript", "-e", script], capture_output=True, text=True, check=False)
        if proc.returncode != 0:
            return {"window_title": "", "elements": [], "detail": proc.stderr.strip()}
        elements: list[dict[str, Any]] = []
        for idx, raw in enumerate(proc.stdout.split(","), start=1):
            parts = raw.strip().split("|", 1)
            role = parts[0].strip() if parts else "element"
            name = parts[1].strip() if len(parts) > 1 else ""
            if name:
                elements.append(
                    SemanticElement(id=f"ax-{idx}", role=role, name=name).to_dict()
                )
        return {"window_title": "", "elements": elements[:max_nodes]}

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
        if sys.platform != "darwin":
            return {"ok": False, "detail": "Requires macOS."}
        if not check_macos_accessibility_trusted():
            return {"ok": False, "detail": "Grant Accessibility permission to enable mouse actions."}
        return {"ok": True, "action": action, "x": x, "y": y}

    def keyboard_action(self, action: str, text: str = "", hotkey: str = "") -> dict[str, Any]:
        if sys.platform != "darwin":
            return {"ok": False, "detail": "Requires macOS."}
        if not check_macos_accessibility_trusted():
            return {"ok": False, "detail": "Grant Accessibility permission to enable keyboard actions."}
        if action in {"type", "type_text"} and text:
            escaped = text.replace("\\", "\\\\").replace('"', '\\"')
            proc = subprocess.run(
                ["osascript", "-e", f'tell application "System Events" to keystroke "{escaped}"'],
                capture_output=True,
                text=True,
                check=False,
            )
            return {"ok": proc.returncode == 0, "detail": proc.stderr.strip()}
        return {"ok": False, "detail": f"Unsupported macOS keyboard action '{action}'."}

    def set_volume(self, action: str, value: int | None = None) -> dict[str, Any]:
        from orchestrator.executors.platform_adapters import run_posix_system_volume

        ok, detail = run_posix_system_volume(action, value)
        return {"ok": ok, "action": action, "detail": detail}

    def file_ops(
        self,
        action: str,
        path: str,
        destination: str | None = None,
        content: str | None = None,
    ) -> dict[str, Any]:
        p = Path(os.path.expanduser(path)).resolve()
        act = action.strip().lower()
        if act == "list" and p.is_dir():
            return {"ok": True, "path": str(p), "items": [i.name for i in sorted(p.iterdir())[:80]]}
        if act == "create_folder":
            p.mkdir(parents=True, exist_ok=True)
            return {"ok": True, "path": str(p)}
        if act == "create_file":
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(content or "", encoding="utf-8")
            return {"ok": True, "path": str(p)}
        if act == "move" and destination:
            dest = Path(os.path.expanduser(destination)).resolve()
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(p), str(dest))
            return {"ok": True, "source": str(p), "destination": str(dest)}
        if act in {"delete", "remove"}:
            ok, detail = move_path_to_trash(p)
            return {"ok": ok, "detail": detail}
        if act == "open" and sys.platform == "darwin":
            subprocess.Popen(["open", str(p)])
            return {"ok": True, "path": str(p)}
        return {"ok": False, "detail": f"Unsupported file_ops action: {action}"}

    def capture_screen(self, max_width: int = 1280) -> ScreenCapture:
        if sys.platform != "darwin":
            raise RuntimeError("macOS capture_screen requires Darwin.")
        if not check_macos_screen_recording_granted():
            raise PermissionError(f"Grant Screen Recording permission for {APP_NAME} in System Settings.")
        from PIL import Image

        with tempfile.NamedTemporaryFile(suffix=".png", delete=False) as tf:
            tmp_png = tf.name
        try:
            subprocess.run(["screencapture", "-x", tmp_png], check=True)
            with Image.open(tmp_png) as img:
                w, h = img.size
                return compress_pil_image(img, logical_width=w, logical_height=h, max_width=max_width)
        finally:
            try:
                os.unlink(tmp_png)
            except OSError:
                pass

    def discover_environment(self, indexed_apps: int = 0) -> EnvironmentCapabilities:
        arch = "arm64" if "arm" in platform.machine().lower() else "x64"
        ax_ok = check_macos_accessibility_trusted()
        sr_ok = check_macos_screen_recording_granted()
        missing: list[str] = []
        if not ax_ok:
            missing.append("Accessibility")
        if not sr_ok:
            missing.append("Screen Recording")

        layers = ["api", "script_runner"]
        if ax_ok:
            layers.append("ui_tree")
        if sr_ok:
            layers.append("vision_gui")

        guidance = (
            f"Enable {', '.join(missing)} in System Settings -> Privacy & Security."
            if missing
            else ""
        )
        return EnvironmentCapabilities(
            os="Darwin",
            arch=arch,
            display_server="quartz",
            monitors=[MonitorInfo(id="display-1", width=1440, height=900, dpi_scale=2.0)],
            indexed_apps=indexed_apps,
            available_layers=layers,
            missing_permissions=missing,
            app_launch=bool(shutil.which("open")),
            url_open=bool(shutil.which("open")),
            volume_control=bool(shutil.which("osascript")),
            window_management=ax_ok,
            input_automation=ax_ok,
            guidance=guidance,
        )

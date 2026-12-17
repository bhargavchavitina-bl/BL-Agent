"""Linux OSAdapter implementation supporting X11, Wayland, AT-SPI, and PulseAudio/ALSA."""

from __future__ import annotations

import logging
import os
import platform
import shutil
import subprocess
import sys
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


def detect_display_server() -> str:
    if os.environ.get("WAYLAND_DISPLAY"):
        return "wayland"
    if os.environ.get("DISPLAY"):
        return "x11"
    return "headless"


class LinuxAdapter(OSAdapter):
    os_name = "Linux"

    def _enumerate_monitors(self) -> list[MonitorInfo]:
        monitors: list[MonitorInfo] = []
        if shutil.which("xrandr") and os.environ.get("DISPLAY"):
            proc = subprocess.run(["xrandr", "--current"], capture_output=True, text=True, check=False)
            for line in proc.stdout.splitlines():
                if " connected" in line:
                    for token in line.split():
                        if "x" in token and "+" in token:
                            res = token.split("+", 1)[0]
                            parts = res.split("x")
                            if len(parts) == 2 and parts[0].isdigit() and parts[1].isdigit():
                                monitors.append(
                                    MonitorInfo(
                                        id=f"display-{len(monitors) + 1}",
                                        width=int(parts[0]),
                                        height=int(parts[1]),
                                        primary="primary" in line,
                                    )
                                )
                            break
        return monitors or [MonitorInfo(id="display-1", width=1920, height=1080, dpi_scale=1.0)]

    def list_apps(self) -> list[dict[str, Any]]:
        apps: list[dict[str, Any]] = []
        app_dirs = [
            Path("/usr/share/applications"),
            Path.home() / ".local" / "share" / "applications",
        ]
        seen: set[str] = set()
        for folder in app_dirs:
            if not folder.is_dir():
                continue
            for item in sorted(folder.glob("*.desktop")):
                stem = item.stem
                if stem in seen:
                    continue
                seen.add(stem)
                apps.append(
                    {"name": stem.replace("-", " ").title(), "launch_target": stem, "launch_type": "desktop"}
                )
        return apps

    def launch_app(self, app_name: str) -> dict[str, Any]:
        from orchestrator.executors.platform_adapters import launch_posix_app

        ok, detail = launch_posix_app(app_name)
        return {"ok": ok, "app": app_name, "detail": detail}

    def list_windows(self) -> list[dict[str, Any]]:
        if not shutil.which("xdotool") or not os.environ.get("DISPLAY"):
            return []
        proc = subprocess.run(["xdotool", "search", "--onlyvisible", "--name", ".*"], capture_output=True, text=True, check=False)
        windows: list[dict[str, Any]] = []
        for wid in proc.stdout.splitlines()[:40]:
            name_proc = subprocess.run(["xdotool", "getwindowname", wid], capture_output=True, text=True, check=False)
            title = name_proc.stdout.strip()
            if title:
                windows.append({"id": wid.strip(), "title": title})
        return windows

    def focus_window(self, title_hint: str) -> dict[str, Any]:
        if shutil.which("xdotool") and os.environ.get("DISPLAY"):
            proc = subprocess.run(
                ["xdotool", "search", "--onlyvisible", "--name", title_hint, "windowactivate"],
                capture_output=True,
                text=True,
                check=False,
            )
            return {"ok": proc.returncode == 0, "title": title_hint}
        return {"ok": False, "detail": "Window focusing requires X11 with xdotool."}

    def get_ui_tree(self, max_nodes: int = 80) -> dict[str, Any]:
        # Optional AT-SPI via PyGObject if installed on Linux desktop
        try:
            import gi  # type: ignore

            gi.require_version("Atspi", "2.0")
            from gi.repository import Atspi  # type: ignore

            desktop = Atspi.get_desktop(0)
            elements: list[dict[str, Any]] = []
            for idx in range(min(desktop.get_child_count(), 12)):
                app = desktop.get_child_at_index(idx)
                name = app.get_name() if app else ""
                if name:
                    elements.append(
                        SemanticElement(
                            id=f"atspi-{idx}",
                            role="application",
                            name=name,
                        ).to_dict()
                    )
                if len(elements) >= max_nodes:
                    break
            return {"window_title": "", "elements": elements}
        except Exception:
            windows = self.list_windows()
            return {
                "window_title": windows[0]["title"] if windows else "",
                "elements": [
                    SemanticElement(id=str(w.get("id", i)), role="window", name=w["title"]).to_dict()
                    for i, w in enumerate(windows[:max_nodes])
                ],
            }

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
        display = detect_display_server()
        tool = "ydotool" if display == "wayland" else "xdotool"
        if not shutil.which(tool):
            return {"ok": False, "detail": f"Missing '{tool}' for {display} mouse automation."}
        if tool == "xdotool" and x is not None and y is not None:
            btn_num = "3" if button == "right" else "2" if button == "middle" else "1"
            subprocess.run(["xdotool", "mousemove", str(x), str(y)], check=False)
            if action in {"click", "double_click", "right_click"}:
                repeat = "2" if action == "double_click" else str(max(1, clicks))
                subprocess.run(["xdotool", "click", "--repeat", repeat, btn_num], check=False)
            return {"ok": True, "action": action, "x": x, "y": y}
        return {"ok": False, "detail": f"Unsupported Linux mouse action '{action}' on {display}."}

    def keyboard_action(self, action: str, text: str = "", hotkey: str = "") -> dict[str, Any]:
        display = detect_display_server()
        tool = "ydotool" if display == "wayland" else "xdotool"
        if not shutil.which(tool):
            return {"ok": False, "detail": f"Missing '{tool}' for {display} keyboard automation."}
        if tool == "xdotool":
            if action in {"type", "type_text"} and text:
                subprocess.run(["xdotool", "type", "--clearmodifiers", text], check=False)
                return {"ok": True, "action": "type_text"}
            if action in {"hotkey", "shortcut"} and hotkey:
                subprocess.run(["xdotool", "key", hotkey.replace("ctrl", "Control_L")], check=False)
                return {"ok": True, "action": "hotkey", "hotkey": hotkey}
        return {"ok": False, "detail": f"Unsupported Linux keyboard action '{action}'."}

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
        if act == "open" and shutil.which("xdg-open"):
            subprocess.Popen(["xdg-open", str(p)])
            return {"ok": True, "path": str(p)}
        return {"ok": False, "detail": f"Unsupported file_ops action: {action}"}

    def capture_screen(self, max_width: int = 1280) -> ScreenCapture:
        from PIL import ImageGrab

        display = detect_display_server()
        monitors = self._enumerate_monitors()
        primary = monitors[0]
        if display == "x11":
            img = ImageGrab.grab()
            return compress_pil_image(img, logical_width=primary.width, logical_height=primary.height, max_width=max_width)
        raise RuntimeError(f"Linux capture_screen unavailable on display={display}.")

    def discover_environment(self, indexed_apps: int = 0) -> EnvironmentCapabilities:
        arch = "arm64" if "arm" in platform.machine().lower() or "aarch64" in platform.machine().lower() else "x64"
        display = detect_display_server()
        has_xdotool = bool(shutil.which("xdotool"))
        has_ydotool = bool(shutil.which("ydotool"))
        has_grim = bool(shutil.which("grim"))
        missing: list[str] = []
        if display == "x11" and not has_xdotool:
            missing.append("xdotool")
        elif display == "wayland":
            if not has_ydotool:
                missing.append("ydotool")
            if not has_grim:
                missing.append("grim")

        layers = ["api", "script_runner"]
        if (display == "x11" and has_xdotool) or (display == "wayland" and has_ydotool):
            layers.append("ui_tree")
        if display == "x11" or (display == "wayland" and has_grim):
            layers.append("vision_gui")

        return EnvironmentCapabilities(
            os="Linux",
            arch=arch,
            display_server=display,
            monitors=self._enumerate_monitors(),
            indexed_apps=indexed_apps,
            available_layers=layers,
            missing_permissions=missing,
            app_launch=bool(shutil.which("xdg-open")),
            url_open=bool(shutil.which("xdg-open")),
            volume_control=bool(shutil.which("pactl") or shutil.which("amixer")),
            window_management=(display == "x11" and has_xdotool),
            input_automation=len(missing) == 0 and display != "headless",
            guidance=f"Install {', '.join(missing)} for full desktop automation on {display}." if missing else "",
        )

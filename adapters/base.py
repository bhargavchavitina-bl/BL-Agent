"""Abstract cross-platform adapter interface, standard OS paths, and isolated script execution."""

from __future__ import annotations

import base64
import io
import os
import platform
import shutil
import subprocess
import sys
import tempfile
import time
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

APP_SLUG = "bl-agent"
APP_NAME = os.environ.get("APP_NAME", "").strip() or "Desktop Agent"


@dataclass(frozen=True, slots=True)
class AppPaths:
    data_dir: Path
    config_dir: Path
    log_file: Path
    config_file: Path
    ipc_file: Path
    workflows_file: Path


BeamLeapPaths = AppPaths


def get_app_paths(system_override: str | None = None) -> AppPaths:
    """Resolve standard per-OS user data, config, log, and workflow memory directories."""
    system = system_override or platform.system()
    if system == "Windows":
        local = Path(os.environ.get("LOCALAPPDATA") or (Path.home() / "AppData" / "Local"))
        data_dir = local / APP_SLUG
        config_dir = data_dir
        log_file = data_dir / "bridge.log"
    elif system == "Darwin":
        app_support = Path.home() / "Library" / "Application Support" / APP_SLUG
        data_dir = app_support
        config_dir = app_support
        log_file = Path.home() / "Library" / "Logs" / APP_SLUG / "bridge.log"
    else:
        xdg_data = Path(os.environ.get("XDG_DATA_HOME") or (Path.home() / ".local" / "share"))
        xdg_cfg = Path(os.environ.get("XDG_CONFIG_HOME") or (Path.home() / ".config"))
        xdg_state = Path(os.environ.get("XDG_STATE_HOME") or (Path.home() / ".local" / "state"))
        data_dir = xdg_data / APP_SLUG
        config_dir = xdg_cfg / APP_SLUG
        log_file = xdg_state / APP_SLUG / "bridge.log"

    return AppPaths(
        data_dir=data_dir,
        config_dir=config_dir,
        log_file=log_file,
        config_file=config_dir / "device_session.json",
        ipc_file=config_dir / "bridge_ipc.json",
        workflows_file=data_dir / "workflows.json",
    )


get_beamleap_paths = get_app_paths


@dataclass(slots=True)
class MonitorInfo:
    id: str
    width: int
    height: int
    dpi_scale: float = 1.0
    left: int = 0
    top: int = 0
    primary: bool = True

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "width": self.width,
            "height": self.height,
            "dpi_scale": self.dpi_scale,
            "left": self.left,
            "top": self.top,
            "primary": self.primary,
        }


@dataclass(slots=True)
class SemanticElement:
    id: str
    role: str
    name: str
    value: str = ""
    bounds: tuple[int, int, int, int] | None = None
    enabled: bool = True
    focused: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "role": self.role,
            "name": self.name,
            "value": self.value,
            "bounds": list(self.bounds) if self.bounds else None,
            "enabled": self.enabled,
            "focused": self.focused,
        }


@dataclass(slots=True)
class ScreenCapture:
    image_b64: str
    mime_type: str
    width: int
    height: int
    logical_width: int
    logical_height: int
    scale_x: float
    scale_y: float
    dpi_scale: float = 1.0
    active_window_title: str = ""

    def map_point_to_screen(self, image_x: float, image_y: float) -> tuple[int, int]:
        """Scale resized model image coordinates back to real OS logical pixels."""
        return (round(image_x * self.scale_x), round(image_y * self.scale_y))

    def to_dict(self) -> dict[str, Any]:
        return {
            "image_b64": self.image_b64,
            "mime_type": self.mime_type,
            "width": self.width,
            "height": self.height,
            "logical_width": self.logical_width,
            "logical_height": self.logical_height,
            "scale_x": self.scale_x,
            "scale_y": self.scale_y,
            "dpi_scale": self.dpi_scale,
            "active_window_title": self.active_window_title,
        }


@dataclass(slots=True)
class ScriptResult:
    language: str
    success: bool
    returncode: int
    stdout: str
    stderr: str
    duration_ms: float
    created_files: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "language": self.language,
            "success": self.success,
            "returncode": self.returncode,
            "stdout": self.stdout,
            "stderr": self.stderr,
            "duration_ms": self.duration_ms,
            "created_files": self.created_files,
        }


@dataclass(slots=True)
class EnvironmentCapabilities:
    os: str
    arch: str
    display_server: str
    monitors: list[MonitorInfo] = field(default_factory=list)
    indexed_apps: int = 0
    available_layers: list[str] = field(default_factory=list)
    missing_permissions: list[str] = field(default_factory=list)
    app_launch: bool = True
    url_open: bool = True
    volume_control: bool = True
    window_management: bool = True
    input_automation: bool = True
    guidance: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "os": self.os,
            "arch": self.arch,
            "display_server": self.display_server,
            "monitors": [m.to_dict() for m in self.monitors],
            "indexed_apps": self.indexed_apps,
            "available_layers": list(self.available_layers),
            "missing_permissions": list(self.missing_permissions),
            "app_launch": self.app_launch,
            "url_open": self.url_open,
            "volume_control": self.volume_control,
            "window_management": self.window_management,
            "input_automation": self.input_automation,
            "guidance": self.guidance,
        }


def compress_pil_image(
    img: Any,
    logical_width: int,
    logical_height: int,
    *,
    max_width: int = 1280,
    dpi_scale: float = 1.0,
    active_window_title: str = "",
) -> ScreenCapture:
    """Compress and scale a Pillow Image into PNG/JPEG with exact coordinate scaling factors."""
    orig_w, orig_h = img.size
    if orig_w > max_width and orig_w > 0:
        ratio = max_width / float(orig_w)
        new_w = max(1, int(orig_w * ratio))
        new_h = max(1, int(orig_h * ratio))
        resized = img.resize((new_w, new_h))
    else:
        resized = img
        new_w, new_h = orig_w, orig_h

    buf = io.BytesIO()
    rgb = resized.convert("RGB")
    rgb.save(buf, format="JPEG", quality=78, optimize=True)
    encoded = base64.b64encode(buf.getvalue()).decode("ascii")
    log_w = logical_width or orig_w or 1
    log_h = logical_height or orig_h or 1
    return ScreenCapture(
        image_b64=encoded,
        mime_type="image/jpeg",
        width=new_w,
        height=new_h,
        logical_width=log_w,
        logical_height=log_h,
        scale_x=log_w / float(max(1, new_w)),
        scale_y=log_h / float(max(1, new_h)),
        dpi_scale=dpi_scale,
        active_window_title=active_window_title,
    )


def move_path_to_trash(target: Path) -> tuple[bool, str]:
    """Move a path cleanly to Trash / Recycle Bin where supported instead of hard-deleting."""
    if not target.exists():
        return False, f"Path not found: {target}"
    system = platform.system()
    if system == "Windows":
        try:
            import ctypes
            from ctypes import wintypes

            class SHFILEOPSTRUCTW(ctypes.Structure):
                _fields_ = [
                    ("hwnd", wintypes.HWND),
                    ("wFunc", ctypes.c_uint),
                    ("pFrom", wintypes.LPCWSTR),
                    ("pTo", wintypes.LPCWSTR),
                    ("fFlags", ctypes.c_uint16),
                    ("fAnyOperationsAborted", wintypes.BOOL),
                    ("hNameMappings", ctypes.c_void_p),
                    ("lpszProgressTitle", wintypes.LPCWSTR),
                ]

            FO_DELETE = 3
            FOF_SILENT = 0x0004
            FOF_NOCONFIRMATION = 0x0010
            FOF_ALLOWUNDO = 0x0040
            op = SHFILEOPSTRUCTW()
            op.wFunc = FO_DELETE
            op.pFrom = f"{str(target)}\0\0"
            op.fFlags = FOF_ALLOWUNDO | FOF_NOCONFIRMATION | FOF_SILENT
            rc = ctypes.windll.shell32.SHFileOperationW(ctypes.byref(op))
            if rc == 0:
                return True, f"Moved '{target}' to Recycle Bin."
        except Exception:
            pass
    elif system == "Darwin" and shutil.which("osascript"):
        escaped = str(target).replace('"', '\\"')
        proc = subprocess.run(
            ["osascript", "-e", f'tell application "Finder" to delete POSIX file "{escaped}"'],
            capture_output=True,
            text=True,
            check=False,
        )
        if proc.returncode == 0:
            return True, f"Moved '{target}' to Trash."
    elif system == "Linux" and shutil.which("gio"):
        proc = subprocess.run(["gio", "trash", str(target)], capture_output=True, text=True, check=False)
        if proc.returncode == 0:
            return True, f"Moved '{target}' to Trash."

    # Fallback: move into local trash holding directory before permanent removal
    trash_dir = get_app_paths().data_dir / "Trash"
    trash_dir.mkdir(parents=True, exist_ok=True)
    dest = trash_dir / f"{int(time.time())}_{target.name}"
    shutil.move(str(target), str(dest))
    return True, f"Moved '{target}' to recoverable {APP_NAME} Trash ({dest})."


def execute_script_isolated(
    language: str,
    code: str,
    *,
    timeout_s: float = 30.0,
) -> ScriptResult:
    """Execute an approved Python/PowerShell/sh script inside an isolated temp directory."""
    lang = language.strip().lower()
    t0 = time.perf_counter()
    with tempfile.TemporaryDirectory(prefix="bl_agent_script_") as tmpdir:
        tmp_path = Path(tmpdir)
        if lang in {"py", "python"}:
            script_file = tmp_path / "task.py"
            script_file.write_text(code, encoding="utf-8")
            cmd = [sys.executable, str(script_file)]
        elif lang in {"ps1", "powershell"}:
            exe = shutil.which("powershell") or shutil.which("pwsh")
            if not exe:
                return ScriptResult(
                    language=lang,
                    success=False,
                    returncode=-1,
                    stdout="",
                    stderr="PowerShell executable not available on this OS.",
                    duration_ms=0.0,
                )
            script_file = tmp_path / "task.ps1"
            script_file.write_text(code, encoding="utf-8")
            cmd = [exe, "-NoProfile", "-File", str(script_file)]
        elif lang in {"sh", "bash"}:
            exe = shutil.which("bash") or shutil.which("sh")
            if not exe:
                return ScriptResult(
                    language=lang,
                    success=False,
                    returncode=-1,
                    stdout="",
                    stderr="POSIX shell executable not available on this OS.",
                    duration_ms=0.0,
                )
            script_file = tmp_path / "task.sh"
            script_file.write_text(code, encoding="utf-8")
            cmd = [exe, str(script_file)]
        else:
            return ScriptResult(
                language=lang,
                success=False,
                returncode=-1,
                stdout="",
                stderr=f"Unsupported script language: {language}",
                duration_ms=0.0,
            )

        try:
            proc = subprocess.run(
                cmd,
                cwd=tmpdir,
                capture_output=True,
                text=True,
                timeout=timeout_s,
                check=False,
            )
            created = sorted(
                str(p.relative_to(tmp_path)).replace("\\", "/")
                for p in tmp_path.rglob("*")
                if p.is_file() and p != script_file
            )
            return ScriptResult(
                language=lang,
                success=(proc.returncode == 0),
                returncode=proc.returncode,
                stdout=(proc.stdout or "")[-4000:],
                stderr=(proc.stderr or "")[-4000:],
                duration_ms=(time.perf_counter() - t0) * 1000.0,
                created_files=created,
            )
        except subprocess.TimeoutExpired as exc:
            return ScriptResult(
                language=lang,
                success=False,
                returncode=-1,
                stdout=(exc.stdout.decode("utf-8", errors="ignore") if isinstance(exc.stdout, bytes) else (exc.stdout or ""))[-2000:],
                stderr=f"Script timed out after {timeout_s:.1f}s.",
                duration_ms=(time.perf_counter() - t0) * 1000.0,
            )


class OSAdapter(ABC):
    """Cross-platform interface implemented by Windows, macOS, and Linux adapters."""

    os_name: str = "Unknown"

    @abstractmethod
    def list_apps(self) -> list[dict[str, Any]]:
        """List discoverable applications installed on the machine."""

    @abstractmethod
    def launch_app(self, app_name: str) -> dict[str, Any]:
        """Launch or open an application, file target, or URL."""

    @abstractmethod
    def list_windows(self) -> list[dict[str, Any]]:
        """Enumerate visible top-level windows with titles and bounds."""

    @abstractmethod
    def focus_window(self, title_hint: str) -> dict[str, Any]:
        """Focus the top-level window matching title_hint."""

    @abstractmethod
    def get_ui_tree(self, max_nodes: int = 80) -> dict[str, Any]:
        """Return compact semantic accessibility elements for the focused window."""

    @abstractmethod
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
        """Perform click, double_click, right_click, drag, or scroll at screen coordinates."""

    @abstractmethod
    def keyboard_action(
        self,
        action: str,
        text: str = "",
        hotkey: str = "",
    ) -> dict[str, Any]:
        """Perform key press/hotkey or type text."""

    @abstractmethod
    def set_volume(self, action: str, value: int | None = None) -> dict[str, Any]:
        """Adjust system volume, mute, or media playback."""

    @abstractmethod
    def file_ops(
        self,
        action: str,
        path: str,
        destination: str | None = None,
        content: str | None = None,
    ) -> dict[str, Any]:
        """Perform safe cross-platform file & folder operations (open, list, create, move, trash delete)."""

    @abstractmethod
    def capture_screen(self, max_width: int = 1280) -> ScreenCapture:
        """Capture and scale active screen/monitor into ScreenCapture."""

    def run_script(self, language: str, code: str, timeout_s: float = 30.0) -> ScriptResult:
        """Run an approved script in an isolated temporary workspace."""
        return execute_script_isolated(language, code, timeout_s=timeout_s)

    def read_clipboard(self) -> str:
        """Optional cross-platform clipboard read."""
        return ""

    def write_clipboard(self, text: str) -> bool:
        """Optional cross-platform clipboard write."""
        return False

    @abstractmethod
    def discover_environment(self, indexed_apps: int = 0) -> EnvironmentCapabilities:
        """Report OS, arch, monitors + DPI, display server, available layers, and missing permissions."""

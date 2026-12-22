"""OS-aware local environment paths, dynamic install hints, and cached capability manifest."""

from __future__ import annotations

import importlib.util
import os
import shutil
import sys
import time
from pathlib import Path
from typing import Any

APP_SLUG = "bl-agent"
_CAPS_CACHE_TTL_S = 10.0
_cached_caps: dict[str, Any] | None = None
_cached_caps_at: float = 0.0


def get_app_data_dir() -> Path:
    """Return standard OS user-data directory for this app (zero hardcoded usernames/drives)."""
    if sys.platform == "win32":
        local_app = os.environ.get("LOCALAPPDATA", "").strip()
        if local_app:
            return Path(local_app) / APP_SLUG
        return Path.home() / "AppData" / "Local" / APP_SLUG
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / APP_SLUG
    xdg = os.environ.get("XDG_DATA_HOME", "").strip()
    if xdg:
        return Path(xdg) / APP_SLUG
    return Path.home() / ".local" / "share" / APP_SLUG


def get_workspace_dir() -> Path:
    """Return sandbox workspace dir, honoring AGENT_WORKSPACE_DIR override."""
    override = os.environ.get("AGENT_WORKSPACE_DIR", "").strip()
    if override:
        return Path(override).expanduser()
    return get_app_data_dir() / "workspace"


def get_browser_profile_dir() -> Path:
    """Return persistent Playwright managed browser profile directory."""
    return get_app_data_dir() / "browser_profile"


def get_user_profile_path() -> Path:
    """Return local-only user_profile.json path inside OS user-data dir."""
    return get_app_data_dir() / "user_profile.json"


def format_install_hint(package: str) -> str:
    """Build dynamic pip install hint using the running Python executable."""
    return f"{sys.executable} -m pip install {package}"


def _has_module(mod_name: str) -> bool:
    try:
        return importlib.util.find_spec(mod_name) is not None
    except Exception:
        return False


def _windows_browser_candidates() -> list[tuple[str, list[Path]]]:
    pf = Path(os.environ.get("PROGRAMFILES", r"C:\Program Files"))
    pfx86 = Path(os.environ.get("PROGRAMFILES(X86)", r"C:\Program Files (x86)"))
    local = Path(os.environ.get("LOCALAPPDATA", str(Path.home() / "AppData" / "Local")))
    return [
        (
            "msedge",
            [
                pfx86 / "Microsoft" / "Edge" / "Application" / "msedge.exe",
                pf / "Microsoft" / "Edge" / "Application" / "msedge.exe",
            ],
        ),
        (
            "chrome",
            [
                pf / "Google" / "Chrome" / "Application" / "chrome.exe",
                pfx86 / "Google" / "Chrome" / "Application" / "chrome.exe",
                local / "Google" / "Chrome" / "Application" / "chrome.exe",
            ],
        ),
        (
            "brave",
            [
                pf / "BraveSoftware" / "Brave-Browser" / "Application" / "brave.exe",
                local / "BraveSoftware" / "Brave-Browser" / "Application" / "brave.exe",
            ],
        ),
        (
            "firefox",
            [
                pf / "Mozilla Firefox" / "firefox.exe",
                pfx86 / "Mozilla Firefox" / "firefox.exe",
            ],
        ),
    ]


def _posix_browser_candidates() -> list[tuple[str, list[Path]]]:
    if sys.platform == "darwin":
        apps = Path("/Applications")
        return [
            ("chrome", [apps / "Google Chrome.app" / "Contents" / "MacOS" / "Google Chrome"]),
            ("msedge", [apps / "Microsoft Edge.app" / "Contents" / "MacOS" / "Microsoft Edge"]),
            ("brave", [apps / "Brave Browser.app" / "Contents" / "MacOS" / "Brave Browser"]),
            ("firefox", [apps / "Firefox.app" / "Contents" / "MacOS" / "firefox"]),
        ]
    return [
        ("chrome", []),
        ("msedge", []),
        ("brave", []),
        ("firefox", []),
    ]


def detect_installed_browsers() -> list[str]:
    """Detect installed browsers via PATH + standard OS install directories."""
    which_map: dict[str, tuple[str, ...]] = {
        "msedge": ("msedge", "msedge.exe", "microsoft-edge"),
        "chrome": ("chrome", "chrome.exe", "google-chrome"),
        "brave": ("brave", "brave.exe", "brave-browser"),
        "firefox": ("firefox", "firefox.exe"),
    }
    found: list[str] = []
    candidates = _windows_browser_candidates() if sys.platform == "win32" else _posix_browser_candidates()
    for name, paths in candidates:
        if any(shutil.which(cmd) for cmd in which_map.get(name, ())) or any(p.is_file() for p in paths):
            if name not in found:
                found.append(name)
    return found


def detect_default_browser(installed: list[str] | None = None) -> str:
    """Return best-guess default browser name (never hardcoded to Edge when only Chrome exists)."""
    avail = list(installed if installed is not None else detect_installed_browsers())
    if sys.platform == "win32":
        try:
            import winreg  # type: ignore[import-not-found]

            with winreg.OpenKey(
                winreg.HKEY_CURRENT_USER,
                r"Software\Microsoft\Windows\Shell\Associations\UrlAssociations\https\UserChoice",
            ) as key:
                prog_id, _ = winreg.QueryValueEx(key, "ProgId")
                low = str(prog_id or "").lower()
                if "chrome" in low:
                    return "chrome"
                if "edge" in low:
                    return "msedge"
                if "brave" in low:
                    return "brave"
                if "firefox" in low:
                    return "firefox"
        except Exception:
            pass
    for preferred in ("chrome", "msedge", "brave", "firefox"):
        if preferred in avail:
            return preferred
    return avail[0] if avail else "none"


def probe_local_capabilities(
    *,
    force_refresh: bool = False,
    cdp_endpoint: str | None = None,
    cdp_timeout_s: float = 0.4,
) -> dict[str, Any]:
    """Probe non-secret local runtime capabilities with brief caching."""
    global _cached_caps, _cached_caps_at
    now = time.monotonic()
    if not force_refresh and _cached_caps is not None and (now - _cached_caps_at) < _CAPS_CACHE_TTL_S and cdp_endpoint is None:
        return dict(_cached_caps)

    from orchestrator.packs.browser_pack.cdp_discovery import discover_cdp_endpoint_detailed

    installed = detect_installed_browsers()
    default_b = detect_default_browser(installed)
    found_cdp, cdp_reason = discover_cdp_endpoint_detailed(cdp_endpoint, timeout_s=cdp_timeout_s)

    caps: dict[str, Any] = {
        "platform": sys.platform,
        "python_executable": sys.executable,
        "installed_browsers": installed,
        "default_browser": default_b,
        "cdp_endpoint": found_cdp or "",
        "cdp_reason": cdp_reason,
        "has_playwright": _has_module("playwright"),
        "has_pywin32": _has_module("win32com") if sys.platform == "win32" else False,
        "has_pywinauto": _has_module("pywinauto") if sys.platform == "win32" else False,
        "has_docx": _has_module("docx"),
        "has_openpyxl": _has_module("openpyxl"),
        "has_pptx": _has_module("pptx"),
        "has_ffmpeg": bool(shutil.which("ffmpeg")),
        "has_ffprobe": bool(shutil.which("ffprobe")),
        "has_faster_whisper": _has_module("faster_whisper"),
        "has_wsl": bool(shutil.which("wsl.exe") or shutil.which("wsl")),
        "workspace_dir": str(get_workspace_dir()),
        "browser_profile_dir": str(get_browser_profile_dir()),
    }
    if cdp_endpoint is None:
        _cached_caps = dict(caps)
        _cached_caps_at = now
    return caps

"""Factory selecting the active OSAdapter for Windows, macOS, or Linux."""

from __future__ import annotations

import platform

from adapters.base import OSAdapter
from adapters.linux import LinuxAdapter
from adapters.macos import MacOSAdapter
from adapters.windows import WindowsAdapter


def create_os_adapter(target_os: str | None = None) -> OSAdapter:
    """Instantiate the matching OSAdapter for the current or requested platform."""
    system = (target_os or platform.system()).strip().lower()
    if system in {"windows", "win32"}:
        return WindowsAdapter()
    if system in {"darwin", "macos", "osx"}:
        return MacOSAdapter()
    return LinuxAdapter()

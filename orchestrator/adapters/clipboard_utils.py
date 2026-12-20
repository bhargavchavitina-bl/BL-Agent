"""Atomic Unicode clipboard (CF_UNICODETEXT) & safe CF_HDROP file-drop helpers (no pyperclip required)."""

from __future__ import annotations

import ctypes
import hashlib
import logging
import os
import subprocess
import sys
import time
from typing import Any

logger = logging.getLogger(__name__)

CF_UNICODETEXT = 13
GMEM_MOVEABLE = 0x0002


def normalize_newlines_crlf(text: str) -> str:
    """Normalize any line ending combination to Windows CRLF for clipboard paste."""
    return str(text or "").replace("\r\n", "\n").replace("\r", "\n").replace("\n", "\r\n")


def normalize_newlines_lf(text: str) -> str:
    """Normalize line endings to LF for read-back accuracy comparisons."""
    return str(text or "").replace("\r\n", "\n").replace("\r", "\n")


def text_digest(text: str) -> str:
    norm = normalize_newlines_lf(text)
    return hashlib.sha256(norm.encode("utf-8", errors="replace")).hexdigest()[:16]


def read_clipboard_unicode() -> str | None:
    """Read CF_UNICODETEXT from Windows clipboard without requiring pyperclip."""
    if sys.platform != "win32":
        return None
    try:
        import win32clipboard  # type: ignore[import-not-found]

        win32clipboard.OpenClipboard()
        try:
            if win32clipboard.IsClipboardFormatAvailable(win32clipboard.CF_UNICODETEXT):
                data = win32clipboard.GetClipboardData(win32clipboard.CF_UNICODETEXT)
                return str(data) if data is not None else ""
            return ""
        finally:
            win32clipboard.CloseClipboard()
    except Exception:
        pass
    try:
        user32 = ctypes.windll.user32
        kernel32 = ctypes.windll.kernel32
        if not user32.OpenClipboard(0):
            return None
        try:
            handle = user32.GetClipboardData(CF_UNICODETEXT)
            if not handle:
                return ""
            ptr = kernel32.GlobalLock(handle)
            if not ptr:
                return ""
            try:
                return ctypes.wstring_at(ptr)
            finally:
                kernel32.GlobalUnlock(handle)
        finally:
            user32.CloseClipboard()
    except Exception as exc:
        logger.debug("read_clipboard_unicode failed: %s", exc)
        return None


def write_clipboard_unicode(text: str) -> bool:
    """Atomically write CF_UNICODETEXT (CRLF-normalized) to Windows clipboard."""
    payload = normalize_newlines_crlf(text)
    if sys.platform != "win32":
        return False
    try:
        import win32clipboard  # type: ignore[import-not-found]

        win32clipboard.OpenClipboard()
        try:
            win32clipboard.EmptyClipboard()
            win32clipboard.SetClipboardData(win32clipboard.CF_UNICODETEXT, payload)
        finally:
            win32clipboard.CloseClipboard()
        return True
    except Exception:
        pass
    try:
        user32 = ctypes.windll.user32
        kernel32 = ctypes.windll.kernel32
        raw = (payload + "\x00").encode("utf-16-le")
        if not user32.OpenClipboard(0):
            return False
        try:
            user32.EmptyClipboard()
            h_mem = kernel32.GlobalAlloc(GMEM_MOVEABLE, len(raw))
            if not h_mem:
                return False
            ptr = kernel32.GlobalLock(h_mem)
            if not ptr:
                kernel32.GlobalFree(h_mem)
                return False
            try:
                ctypes.memmove(ptr, raw, len(raw))
            finally:
                kernel32.GlobalUnlock(h_mem)
            user32.SetClipboardData(CF_UNICODETEXT, h_mem)
        finally:
            user32.CloseClipboard()
        return True
    except Exception as exc:
        logger.debug("write_clipboard_unicode failed: %s", exc)
        return False


def build_set_clipboard_filedrop_command(file_paths: list[str]) -> list[str]:
    """Build a safe PowerShell Set-Clipboard -LiteralPath command handling spaces and brackets."""
    if not file_paths:
        raise ValueError("At least one file path is required for CF_HDROP clipboard copy.")
    # Escape single quotes using PowerShell doubled-single-quote rule (' -> '')
    escaped = ["'" + os.path.abspath(p).replace("'", "''") + "'" for p in file_paths]
    ps_expr = f"Set-Clipboard -LiteralPath @({', '.join(escaped)})"
    return [
        "powershell.exe",
        "-NoProfile",
        "-NonInteractive",
        "-STA",
        "-Command",
        ps_expr,
    ]


def copy_files_to_clipboard_hdrop(file_paths: list[str]) -> tuple[bool, str]:
    """Place verified existing file(s) onto Windows clipboard as CF_HDROP FileDropList."""
    abs_paths: list[str] = []
    for p in file_paths:
        ap = os.path.abspath(str(p).strip().strip('"'))
        if not os.path.isfile(ap):
            return False, f"File does not exist: {ap}"
        abs_paths.append(ap)
    if sys.platform != "win32":
        return False, "CF_HDROP clipboard requires Windows."
    try:
        cmd = build_set_clipboard_filedrop_command(abs_paths)
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=6.0,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        if proc.returncode != 0:
            err = (proc.stderr or proc.stdout or "").strip()
            return False, f"Set-Clipboard failed: {err or proc.returncode}"
        return True, f"Copied {len(abs_paths)} file(s) to clipboard"
    except Exception as exc:
        return False, f"Set-Clipboard failed: {exc}"


def paste_text_atomic_via_clipboard(
    text: str,
    send_hotkey_fn: Any,
    *,
    restore_delay_s: float = 0.16,
) -> bool:
    """Back up existing clipboard -> write CF_UNICODETEXT -> Ctrl+V -> restore previous clipboard."""
    prev = read_clipboard_unicode()
    if not write_clipboard_unicode(text):
        return False
    try:
        send_hotkey_fn(["ctrl", "v"])
        time.sleep(restore_delay_s)
        return True
    finally:
        if prev is not None:
            try:
                write_clipboard_unicode(prev)
            except Exception:
                pass

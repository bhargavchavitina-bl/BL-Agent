"""Fail-closed foreground target guard run BEFORE every global hotkey, paste, type, or Enter."""

from __future__ import annotations

import logging
import sys
from dataclasses import dataclass
from typing import Any

from orchestrator.core.workflow_memory import extract_domain, is_protected_app_tab

logger = logging.getLogger(__name__)

BROWSER_PROCESS_NAMES: frozenset[str] = frozenset(
    {
        "msedge.exe",
        "chrome.exe",
        "brave.exe",
        "firefox.exe",
        "opera.exe",
        "arc.exe",
        "msedge",
        "chrome",
        "brave",
        "firefox",
        "opera",
        "arc",
    }
)

OMNIBOX_HOTKEYS: frozenset[tuple[str, ...]] = frozenset(
    {
        ("ctrl", "k"),
        ("ctrl", "e"),
        ("ctrl", "l"),
        ("alt", "d"),
        ("f6",),
    }
)


def is_browser_process(proc_name: str | None) -> bool:
    return str(proc_name or "").strip().lower() in BROWSER_PROCESS_NAMES


def is_omnibox_hotkey(keys: list[str] | tuple[str, ...]) -> bool:
    norm = tuple(str(k or "").strip().lower() for k in keys if str(k or "").strip())
    return norm in OMNIBOX_HOTKEYS


@dataclass(slots=True)
class ForegroundSnapshot:
    """Live foreground window/tab snapshot inspected at action time (never cached)."""

    hwnd: int | None = None
    process_name: str = ""
    window_title: str = ""
    root_title: str = ""
    url: str = ""
    tab_title: str = ""
    is_browser: bool = False
    readable: bool = False

    @property
    def effective_title(self) -> str:
        return (self.tab_title or self.window_title or self.root_title or "").strip()


def _read_windows_browser_tab_uia(hwnd: int) -> tuple[str, str]:
    """Read live Address Bar Edit URL and selected TabItem.Name on Windows via lazy UIA import."""
    if sys.platform != "win32" or not hwnd:
        return "", ""
    url = ""
    tab_title = ""
    try:
        import uiautomation as auto  # type: ignore[import-not-found]

        with auto.UIAutomationInitializerInThread():
            win = auto.ControlFromHandle(hwnd)
            if win is None:
                return "", ""
            # 1. Selected TabItem name
            try:
                tab_item = win.TabItemControl(searchDepth=8)
                if tab_item.Exists(0.15, 0.05):
                    tab_title = str(tab_item.Name or "").strip()
            except Exception:
                pass
            # 2. Address bar Edit value (bounded searchDepth so it stays fast)
            try:
                for label in ("Address and search bar", "Address", "Search or enter address"):
                    edit = win.EditControl(Name=label, searchDepth=8)
                    if edit.Exists(0.1, 0.03):
                        vp = edit.GetValuePattern()
                        if vp is not None and vp.Value:
                            url = str(vp.Value).strip()
                            break
            except Exception:
                pass
    except Exception as exc:
        logger.debug("_read_windows_browser_tab_uia failed: %s", exc)
    return url, tab_title


def _read_windows_foreground_live() -> ForegroundSnapshot:
    """Inspect live GetForegroundWindow() on Windows via lazy ctypes/win32 imports."""
    if sys.platform != "win32":
        return ForegroundSnapshot(readable=False)
    try:
        import ctypes
        from ctypes import wintypes

        user32 = ctypes.windll.user32
        hwnd = int(user32.GetForegroundWindow() or 0)
        if not hwnd:
            return ForegroundSnapshot(readable=False)

        length = int(user32.GetWindowTextLengthW(hwnd) or 0)
        buf = ctypes.create_unicode_buffer(max(1, length + 1))
        user32.GetWindowTextW(hwnd, buf, length + 1)
        win_title = str(buf.value or "").strip()

        pid = wintypes.DWORD(0)
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        proc_name = ""
        if pid.value:
            try:
                import psutil  # type: ignore[import-not-found]

                proc_name = str(psutil.Process(pid.value).name() or "")
            except Exception:
                try:
                    kernel32 = ctypes.windll.kernel32
                    h_proc = kernel32.OpenProcess(0x1000, False, pid.value)  # PROCESS_QUERY_LIMITED_INFORMATION
                    if h_proc:
                        try:
                            pbuf = ctypes.create_unicode_buffer(512)
                            sz = wintypes.DWORD(512)
                            if kernel32.QueryFullProcessImageNameW(h_proc, 0, pbuf, ctypes.byref(sz)):
                                raw_path = str(pbuf.value or "")
                                proc_name = raw_path.rsplit("\\", 1)[-1]
                        finally:
                            kernel32.CloseHandle(h_proc)
                except Exception:
                    proc_name = ""

        # Resolve root window title for hosted WebView2 / ApplicationFrameWindow apps (e.g. WhatsApp Desktop)
        root_title = win_title
        try:
            root_hwnd = int(user32.GetAncestor(hwnd, 2) or 0)  # GA_ROOT = 2
            if root_hwnd and root_hwnd != hwnd:
                rlen = int(user32.GetWindowTextLengthW(root_hwnd) or 0)
                rbuf = ctypes.create_unicode_buffer(max(1, rlen + 1))
                user32.GetWindowTextW(root_hwnd, rbuf, rlen + 1)
                rt = str(rbuf.value or "").strip()
                if rt:
                    root_title = rt
        except Exception:
            pass

        browser_flag = is_browser_process(proc_name)
        live_url = ""
        live_tab_title = ""
        if browser_flag:
            live_url, live_tab_title = _read_windows_browser_tab_uia(hwnd)

        return ForegroundSnapshot(
            hwnd=hwnd,
            process_name=proc_name,
            window_title=win_title,
            root_title=root_title,
            url=live_url,
            tab_title=live_tab_title,
            is_browser=browser_flag,
            readable=bool(proc_name or win_title),
        )
    except Exception as exc:
        logger.debug("_read_windows_foreground_live failed: %s", exc)
        return ForegroundSnapshot(readable=False)


def read_live_foreground_snapshot(platform_adapter: Any = None) -> ForegroundSnapshot:
    """Read current foreground context from injected mock adapter or live OS."""
    if platform_adapter is not None:
        if hasattr(platform_adapter, "get_live_foreground_snapshot"):
            snap = platform_adapter.get_live_foreground_snapshot()
            if isinstance(snap, ForegroundSnapshot):
                return snap
        if hasattr(platform_adapter, "get_active_window_info"):
            try:
                title, proc = platform_adapter.get_active_window_info()
                title_s = str(title or "").strip()
                proc_s = str(proc or "").strip()
                url_s = ""
                tab_title_s = ""
                if hasattr(platform_adapter, "get_live_browser_tab_info"):
                    try:
                        b_info = platform_adapter.get_live_browser_tab_info()
                        if isinstance(b_info, dict):
                            url_s = str(b_info.get("url") or "").strip()
                            tab_title_s = str(b_info.get("tab_title") or "").strip()
                    except Exception:
                        pass
                browser_flag = is_browser_process(proc_s)
                # Real Windows browser with no mock tab info -> attempt UIA only on win32 real adapter
                return ForegroundSnapshot(
                    process_name=proc_s,
                    window_title=title_s,
                    root_title=title_s,
                    url=url_s,
                    tab_title=tab_title_s,
                    is_browser=browser_flag,
                    readable=bool(proc_s or title_s),
                )
            except Exception:
                return ForegroundSnapshot(readable=False)

    return _read_windows_foreground_live()


def _matches_expected_app(snap: ForegroundSnapshot, expected_app: str) -> bool:
    exp = str(expected_app or "").strip().lower()
    if not exp:
        return True
    proc_low = snap.process_name.lower()
    title_low = f"{snap.window_title} {snap.root_title} {snap.tab_title}".lower()

    if exp in {"whatsapp", "what's app", "wa"}:
        if "whatsapp" in proc_low:
            return True
        if proc_low in {"applicationframewindow", "msedgewebview2.exe", "webview2.exe"} and "whatsapp" in title_low:
            return True
        # Generic fallback: native window title contains whatsapp AND NOT a browser exe
        if not snap.is_browser and "whatsapp" in title_low:
            return True
        return False

    if not snap.is_browser:
        return exp in proc_low or exp in title_low
    return False


def _matches_expected_domains(snap: ForegroundSnapshot, expected_domains: set[str] | None) -> bool:
    if not expected_domains or not snap.url:
        return False
    live_dom = extract_domain(snap.url)
    url_low = snap.url.lower()
    for raw_dom in expected_domains:
        dom = str(raw_dom or "").strip().lower()
        if not dom:
            continue
        if live_dom == dom or (live_dom and live_dom.endswith(f".{dom}")) or dom in url_low:
            return True
    return False


def assert_safe_keyboard_target(
    *,
    expected_app: str | None = None,
    expected_domains: set[str] | None = None,
    extra_protected_hosts: set[str] | None = None,
    allow_browser_fallback: bool = False,
    snapshot: ForegroundSnapshot | None = None,
    platform_adapter: Any = None,
) -> tuple[bool, str, ForegroundSnapshot]:
    """Fail-closed check run immediately before EVERY hotkey, paste, typewrite, or Enter.

    Returns (allowed, reason, snapshot).
    """
    snap = snapshot if snapshot is not None else read_live_foreground_snapshot(platform_adapter)

    if not snap.readable:
        return (
            False,
            "Blocked keyboard input: unable to verify live foreground window/app.",
            snap,
        )

    # Rule A — Never type into a protected app/HUD/Render tab OR an unreadable browser tab!
    if snap.is_browser:
        live_title = snap.tab_title or snap.window_title
        if is_protected_app_tab(snap.url, live_title, extra_protected_hosts):
            return (
                False,
                f"Blocked keyboard input on protected app/dashboard tab: '{live_title or snap.url}'.",
                snap,
            )
        if not snap.url and not snap.tab_title:
            return (
                False,
                f"Blocked keyboard input on unverified browser tab ({snap.process_name}): could not read active URL/title.",
                snap,
            )
        # Also block if title is unreadable/blank even with URL, unless URL explicitly matches expected_domains
        if expected_domains and _matches_expected_domains(snap, expected_domains):
            return True, "ok (verified target browser tab)", snap
        if allow_browser_fallback and snap.url and not is_protected_app_tab(snap.url, live_title, extra_protected_hosts):
            if not expected_app and not expected_domains:
                return True, "ok (verified non-protected browser tab)", snap
        return (
            False,
            f"Blocked keyboard input: foreground browser tab ('{live_title or snap.url}') does not match target '{expected_app or expected_domains}'.",
            snap,
        )

    # Rule B — Non-browser window must match expected_app if specified
    if expected_app and not _matches_expected_app(snap, expected_app):
        return (
            False,
            f"Blocked keyboard input: foreground app '{snap.process_name or snap.window_title}' does not match expected '{expected_app}'.",
            snap,
        )

    return True, "ok (verified target window)", snap


def nudge_webview2_accessibility(hwnd: int) -> bool:
    """Gently wake WebView2 UIA accessibility tree via WM_GETOBJECT on Chrome_RenderWidgetHostHWND."""
    if sys.platform != "win32" or not hwnd:
        return False
    try:
        import ctypes
        from ctypes import wintypes

        user32 = ctypes.windll.user32
        WM_GETOBJECT = 0x003D
        OBJID_CLIENT = 0xFFFFFFFC
        child_hwnd = 0

        @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
        def _enum_child(ch: int, _lp: int) -> bool:
            nonlocal child_hwnd
            cls_buf = ctypes.create_unicode_buffer(128)
            user32.GetClassNameW(ch, cls_buf, 128)
            if "Chrome_RenderWidgetHostHWND" in str(cls_buf.value or ""):
                child_hwnd = int(ch)
                return False
            return True

        user32.EnumChildWindows(hwnd, _enum_child, 0)
        target = child_hwnd or int(hwnd)
        user32.SendMessageTimeoutW(target, WM_GETOBJECT, 0, OBJID_CLIENT, 0x0002, 200, None)
        return True
    except Exception as exc:
        logger.debug("nudge_webview2_accessibility failed: %s", exc)
        return False


def _find_whatsapp_hwnd_windows(extra_protected_hosts: set[str] | None = None) -> int:
    """Locate a running WhatsApp Desktop window handle (excluding browser HUD/dashboard tabs)."""
    if sys.platform != "win32":
        return 0
    try:
        import ctypes
        from ctypes import wintypes

        user32 = ctypes.windll.user32
        found = 0

        @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
        def _enum_top(hwnd: int, _lp: int) -> bool:
            nonlocal found
            if not user32.IsWindowVisible(hwnd):
                return True
            tlen = int(user32.GetWindowTextLengthW(hwnd) or 0)
            if tlen <= 0:
                return True
            tbuf = ctypes.create_unicode_buffer(tlen + 1)
            user32.GetWindowTextW(hwnd, tbuf, tlen + 1)
            title = str(tbuf.value or "").strip()
            if "whatsapp" not in title.lower():
                return True
            if is_protected_app_tab("", title, extra_protected_hosts):
                return True
            cls_buf = ctypes.create_unicode_buffer(128)
            user32.GetClassNameW(hwnd, cls_buf, 128)
            cls_name = str(cls_buf.value or "").strip()
            pid = wintypes.DWORD(0)
            user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
            proc_name = ""
            if pid.value:
                try:
                    kernel32 = ctypes.windll.kernel32
                    h_proc = kernel32.OpenProcess(0x1000, False, pid.value)
                    if h_proc:
                        try:
                            pbuf = ctypes.create_unicode_buffer(512)
                            sz = wintypes.DWORD(512)
                            if kernel32.QueryFullProcessImageNameW(h_proc, 0, pbuf, ctypes.byref(sz)):
                                proc_name = str(pbuf.value or "").rsplit("\\", 1)[-1].lower()
                        finally:
                            kernel32.CloseHandle(h_proc)
                except Exception:
                    proc_name = ""
            if is_browser_process(proc_name):
                return True
            if (
                "whatsapp" in proc_name
                or cls_name == "ApplicationFrameWindow"
                or proc_name in {"applicationframehost.exe", "msedgewebview2.exe", "webview2.exe"}
            ):
                found = int(hwnd)
                return False
            return True

        user32.EnumWindows(_enum_top, 0)
        return found
    except Exception as exc:
        logger.debug("_find_whatsapp_hwnd_windows failed: %s", exc)
        return 0


def restore_and_focus_whatsapp_window(
    *,
    timeout_s: float = 5.0,
    extra_protected_hosts: set[str] | None = None,
) -> tuple[bool, str, ForegroundSnapshot]:
    """Restore minimized WhatsApp Desktop, bypass Win32 foreground lock safely, and poll focus up to timeout_s."""
    import time

    if sys.platform != "win32":
        snap = ForegroundSnapshot(readable=False)
        return False, f"Native WhatsApp window activation is only supported on Windows (current: {sys.platform}).", snap

    hwnd = _find_whatsapp_hwnd_windows(extra_protected_hosts)
    if not hwnd:
        snap = read_live_foreground_snapshot()
        return False, "WhatsApp Desktop window not found.", snap

    try:
        import ctypes
        from ctypes import wintypes

        user32 = ctypes.windll.user32
        kernel32 = ctypes.windll.kernel32
        SW_RESTORE = 9
        VK_MENU = 0x12
        KEYEVENTF_KEYUP = 0x0002

        if user32.IsIconic(hwnd):
            user32.ShowWindow(hwnd, SW_RESTORE)

        user32.AllowSetForegroundWindow(-1)  # ASFW_ANY
        user32.SetForegroundWindow(hwnd)

        # Fallback nudge if Windows foreground lock held focus on previous window
        if int(user32.GetForegroundWindow() or 0) != hwnd:
            fg = int(user32.GetForegroundWindow() or 0)
            cur_tid = int(kernel32.GetCurrentThreadId())
            fg_tid = int(user32.GetWindowThreadProcessId(fg, None)) if fg else 0
            attached = False
            try:
                if fg_tid and fg_tid != cur_tid:
                    attached = bool(user32.AttachThreadInput(fg_tid, cur_tid, True))
                # Synthetic Alt tap unlocks SetForegroundWindow gently
                user32.keybd_event(VK_MENU, 0, 0, 0)
                user32.keybd_event(VK_MENU, 0, KEYEVENTF_KEYUP, 0)
                user32.BringWindowToTop(hwnd)
                user32.SetForegroundWindow(hwnd)
            finally:
                if attached and fg_tid and fg_tid != cur_tid:
                    user32.AttachThreadInput(fg_tid, cur_tid, False)
    except Exception as exc:
        logger.debug("restore_and_focus_whatsapp_window nudge failed: %s", exc)

    deadline = time.monotonic() + max(0.0, float(timeout_s))
    last_reason = "WhatsApp Desktop did not gain foreground focus."
    while True:
        allowed, reason, snap = assert_safe_keyboard_target(
            expected_app="whatsapp",
            expected_domains={"web.whatsapp.com"},
            extra_protected_hosts=extra_protected_hosts,
        )
        if allowed:
            nudge_webview2_accessibility(hwnd)
            return True, "ok (WhatsApp Desktop focused)", snap
        last_reason = reason
        if time.monotonic() >= deadline:
            return False, last_reason, snap
        time.sleep(0.15)

"""Persistent per-session App & Browser Tab Registry surviving pauses and Live reconnects."""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Any

from orchestrator.core.workflow_memory import (
    browser_display_name,
    extract_domain,
    is_blank_new_tab,
    is_protected_app_tab,
    normalize_tab_title,
)


def _is_placeholder_tab_title(title: str | None, domain: str | None = "") -> bool:
    """Reject bare hostnames, loading labels, or blank/new-tab strings from overwriting real tab titles."""
    cleaned = str(title or "").strip()
    if not cleaned:
        return True
    low = cleaned.lower()
    if low in {"new tab", "untitled", "about:blank", "browser", "loading"}:
        return True
    if "title loading" in low or "(loading" in low or low.endswith("loading..."):
        return True
    if low.startswith("loading ") and len(low) < 28:
        return True
    dom = extract_domain(domain)
    if dom and (low == dom or low == f"www.{dom}" or low == dom.split(".")[0]):
        return True
    if is_blank_new_tab("", cleaned):
        return True
    return False


def normalize_app_slug(app_name: str | None) -> str:
    """Normalize a native app name into a stable registry key."""
    raw = str(app_name or "").strip().lower()
    if not raw:
        return ""
    for suffix in (".exe", " desktop", " app"):
        if raw.endswith(suffix):
            raw = raw[: -len(suffix)].strip()
    aliases = {
        "visual studio code": "vscode",
        "vs code": "vscode",
        "code": "vscode",
        "windows terminal": "terminal",
        "command prompt": "cmd",
        "file explorer": "explorer",
        "microsoft word": "winword",
        "word": "winword",
        "calc": "calculator",
        "windows settings": "settings",
    }
    return aliases.get(raw, raw.replace(" ", "_"))


@dataclass(slots=True)
class BrowserTabEntry:
    key: str  # canonical domain, e.g. "youtube.com"
    browser_name: str = ""
    browser_process: str = ""
    hwnd: int | None = None
    tab_index: int | None = None
    tab_title: str = ""
    last_url: str = ""
    last_query: str = ""
    cdp_target_id: str = ""
    opened_by_agent: bool = False
    updated_at: float = field(default_factory=time.time)

    def to_dict(self) -> dict[str, Any]:
        return {
            "key": self.key,
            "browser_name": self.browser_name or browser_display_name(self.browser_process),
            "browser_process": self.browser_process,
            "hwnd": self.hwnd,
            "tab_index": self.tab_index,
            "tab_title": self.tab_title,
            "last_url": self.last_url,
            "last_query": self.last_query,
            "cdp_target_id": self.cdp_target_id,
            "opened_by_agent": self.opened_by_agent,
            "updated_at": self.updated_at,
        }


@dataclass(slots=True)
class NativeAppEntry:
    key: str  # normalized app slug, e.g. "notepad", "vscode"
    exe: str = ""
    hwnd: int | None = None
    window_title: str = ""
    updated_at: float = field(default_factory=time.time)

    def to_dict(self) -> dict[str, Any]:
        return {
            "key": self.key,
            "exe": self.exe,
            "hwnd": self.hwnd,
            "window_title": self.window_title,
            "updated_at": self.updated_at,
        }


class AppTabRegistry:
    """Tracks live open browser tabs (keyed by domain) and native desktop apps (keyed by slug)."""

    def __init__(self) -> None:
        self.browser_tabs: dict[str, BrowserTabEntry] = {}
        self.native_apps: dict[str, NativeAppEntry] = {}

    def record_browser_tab(
        self,
        domain_or_url: str,
        *,
        browser_name: str = "",
        browser_process: str = "",
        hwnd: int | None = None,
        tab_index: int | None = None,
        tab_title: str = "",
        last_url: str = "",
        last_query: str = "",
        cdp_target_id: str = "",
        opened_by_agent: bool | None = None,
        extra_protected_hosts: set[str] | None = None,
    ) -> BrowserTabEntry | None:
        key = extract_domain(domain_or_url or last_url)
        if not key:
            return None
        if is_protected_app_tab(last_url, tab_title, extra_protected_hosts):
            return None

        existing = self.browser_tabs.get(key)
        clean_title = str(tab_title or "").strip()
        is_placeholder = _is_placeholder_tab_title(clean_title, key)
        if existing is not None:
            if not is_placeholder:
                existing.tab_title = clean_title
            if browser_name:
                existing.browser_name = browser_name
            elif browser_process:
                existing.browser_name = browser_display_name(browser_process)
            if browser_process:
                existing.browser_process = browser_process.lower()
            if hwnd is not None:
                existing.hwnd = int(hwnd)
            if tab_index is not None:
                existing.tab_index = int(tab_index)
            if last_url:
                existing.last_url = last_url
            if last_query:
                existing.last_query = last_query
            if cdp_target_id:
                existing.cdp_target_id = cdp_target_id
            if opened_by_agent is not None:
                existing.opened_by_agent = bool(opened_by_agent)
            existing.updated_at = time.time()
            return existing

        entry = BrowserTabEntry(
            key=key,
            browser_name=browser_name or browser_display_name(browser_process),
            browser_process=browser_process.lower(),
            hwnd=int(hwnd) if hwnd is not None else None,
            tab_index=int(tab_index) if tab_index is not None else None,
            # Never seed placeholder bare domain as tab_title
            tab_title="" if is_placeholder else clean_title,
            last_url=last_url,
            last_query=last_query,
            cdp_target_id=cdp_target_id,
            opened_by_agent=bool(opened_by_agent) if opened_by_agent is not None else False,
            updated_at=time.time(),
        )
        self.browser_tabs[key] = entry
        return entry

    def get_browser_tab(self, domain_or_site: str) -> BrowserTabEntry | None:
        key = extract_domain(domain_or_site)
        return self.browser_tabs.get(key) if key else None

    def find_browser_tab_by_title(self, raw_title: str) -> BrowserTabEntry | None:
        """Reverse-lookup a tracked domain entry using normalized real tab title."""
        norm_in, _ = normalize_tab_title(raw_title)
        if not norm_in:
            return None
        low_in = norm_in.lower()
        for entry in self.browser_tabs.values():
            if not entry.tab_title:
                continue
            norm_stored, _ = normalize_tab_title(entry.tab_title)
            if norm_stored and norm_stored.lower() == low_in:
                return entry
        return None

    def remove_browser_tab(self, domain_or_site: str) -> BrowserTabEntry | None:
        key = extract_domain(domain_or_site)
        return self.browser_tabs.pop(key, None) if key else None

    def record_native_app(
        self,
        app_name: str,
        *,
        exe: str = "",
        hwnd: int | None = None,
        window_title: str = "",
    ) -> NativeAppEntry | None:
        key = normalize_app_slug(app_name or exe)
        if not key:
            return None
        existing = self.native_apps.get(key)
        if existing is not None:
            if exe:
                existing.exe = exe
            if hwnd is not None:
                existing.hwnd = int(hwnd)
            if window_title:
                existing.window_title = window_title
            existing.updated_at = time.time()
            return existing

        entry = NativeAppEntry(
            key=key,
            exe=exe,
            hwnd=int(hwnd) if hwnd is not None else None,
            window_title=window_title,
            updated_at=time.time(),
        )
        self.native_apps[key] = entry
        return entry

    def get_native_app(self, app_name: str) -> NativeAppEntry | None:
        key = normalize_app_slug(app_name)
        return self.native_apps.get(key) if key else None

    def remove_native_app(self, app_name: str) -> NativeAppEntry | None:
        key = normalize_app_slug(app_name)
        return self.native_apps.pop(key, None) if key else None

    def to_dict(self) -> dict[str, Any]:
        return {
            "browser_tabs": {k: v.to_dict() for k, v in self.browser_tabs.items()},
            "native_apps": {k: v.to_dict() for k, v in self.native_apps.items()},
        }

    def format_registry_summary(self, max_age_s: float = 3600.0) -> str:
        now = time.time()
        parts: list[str] = []
        tab_items: list[str] = []
        for entry in self.browser_tabs.values():
            if now - entry.updated_at > max_age_s:
                continue
            label = entry.tab_title or "(title pending)"
            b = entry.browser_name or "Browser"
            q_info = f", query='{entry.last_query}'" if entry.last_query else ""
            idx_info = f", idx={entry.tab_index}" if entry.tab_index is not None else ""
            tab_items.append(f"{entry.key}[{b}{idx_info}: '{label}'{q_info}]")
        if tab_items:
            parts.append("open_tabs=" + "; ".join(tab_items))

        app_items: list[str] = []
        for entry in self.native_apps.values():
            if now - entry.updated_at > max_age_s:
                continue
            title_info = f": '{entry.window_title[:50]}'" if entry.window_title else ""
            app_items.append(f"{entry.key}(hwnd={entry.hwnd}{title_info})")
        if app_items:
            parts.append("open_apps=" + "; ".join(app_items))

        return " | ".join(parts)

    def clear(self) -> None:
        self.browser_tabs.clear()
        self.native_apps.clear()

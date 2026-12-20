"""Unified Skydive-style target resolver: observe -> recent -> native -> tab -> new tab."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Literal

from orchestrator.core.app_tab_registry import AppTabRegistry, normalize_app_slug
from orchestrator.core.event_types import AppEntry, normalize_stt_text
from orchestrator.core.workflow_memory import (
    extract_domain,
    is_protected_app_tab,
    resolve_target_site,
)

if TYPE_CHECKING:
    from orchestrator.core.app_indexer import AppIndexer

_NORM_NON_ALNUM_RE = re.compile(r"[^a-z0-9\s]+")
_NORM_MULTI_SPACE_RE = re.compile(r"\s+")


def _normalize_app_name(name: str) -> str:
    """Pure-Python app name normalization (Linux-safe without importing rapidfuzz/app_indexer)."""
    cleaned = _NORM_NON_ALNUM_RE.sub(" ", str(name or "").lower())
    return _NORM_MULTI_SPACE_RE.sub(" ", cleaned).strip()

ActionIntent = Literal[
    "open_only",
    "search_only",
    "search_and_play",
    "control_existing",
    "close_target",
]

ResolvedMode = Literal["native_app", "existing_tab", "new_tab", "unresolved"]

_EXPLICIT_NEW_TAB_STRICT_RE = re.compile(
    r"\b(?:new\s+tab|another\s+tab|separate\s+tab|new\s+window)\b",
    re.IGNORECASE,
)
_FORCE_NATIVE_RE = re.compile(
    r"\b(?:not\s+in\s+(?:a\s+|the\s+)?(?:web\s*)?browser|desktop\s+app|native\s+app|local\s+app|desktop\s+version)\b",
    re.IGNORECASE,
)
_APP_WORD_RE = re.compile(r"\bapp\b", re.IGNORECASE)
_FORCE_WEB_RE = re.compile(
    r"\b(?:in\s+(?:a\s+|the\s+)?(?:web\s*)?browser|web\s+version|web\s+app|webbrowser|in\s+edge|in\s+chrome|in\s+firefox|in\s+brave|website)\b",
    re.IGNORECASE,
)
_EXPLICIT_URL_RE = re.compile(r"(?:https?://|www\.|\b[a-z0-9-]+\.(?:com|org|net|io|in|co|ai|dev|edu|gov)\b)", re.IGNORECASE)

_HYBRID_NATIVE_APPS = {
    "whatsapp",
    "instagram",
    "facebook",
    "twitter",
    "x",
    "spotify",
    "discord",
    "telegram",
    "slack",
    "notion",
    "teams",
    "zoom",
    "outlook",
    "mail",
}

_SITE_ALIAS_TO_DOMAIN: dict[str, str] = {
    "youtube": "youtube.com",
    "yt": "youtube.com",
    "youtube music": "music.youtube.com",
    "yt music": "music.youtube.com",
    "whatsapp": "web.whatsapp.com",
    "instagram": "instagram.com",
    "insta": "instagram.com",
    "facebook": "facebook.com",
    "fb": "facebook.com",
    "twitter": "x.com",
    "x": "x.com",
    "spotify": "open.spotify.com",
    "flipkart": "flipkart.com",
    "flipcart": "flipkart.com",
    "fk": "flipkart.com",
    "amazon": "amazon.in",
    "amzon": "amazon.in",
    "myntra": "myntra.com",
    "meesho": "meesho.com",
    "swiggy": "swiggy.com",
    "zomato": "zomato.com",
    "gmail": "mail.google.com",
    "github": "github.com",
    "google": "google.com",
    "wikipedia": "wikipedia.org",
    "reddit": "reddit.com",
    "discord": "discord.com",
    "telegram": "web.telegram.org",
    "slack": "app.slack.com",
    "notion": "www.notion.so",
}


def detect_target_overrides(raw_utterance: str) -> tuple[bool, bool, bool]:
    """Return (force_native, force_web, explicit_new_tab) strictly from raw user utterance."""
    raw = str(raw_utterance or "").strip()
    if not raw:
        return False, False, False

    explicit_new_tab = bool(_EXPLICIT_NEW_TAB_STRICT_RE.search(raw))
    force_web = bool(_FORCE_WEB_RE.search(raw) or _EXPLICIT_URL_RE.search(raw))
    force_native = bool(_FORCE_NATIVE_RE.search(raw))

    if not force_web and not force_native and _APP_WORD_RE.search(raw):
        low = normalize_stt_text(raw).lower()
        if any(name in low for name in _HYBRID_NATIVE_APPS):
            force_native = True

    if force_native:
        force_web = False
    return force_native, force_web, explicit_new_tab


def guard_explicit_new_tab(llm_new_tab: bool | None, raw_utterance: str) -> bool:
    """Allow new_tab=True ONLY when the raw user utterance explicitly asked for a new tab/window."""
    if not llm_new_tab:
        return False
    _, _, explicit = detect_target_overrides(raw_utterance)
    return explicit


def classify_action_intent(
    command: str = "",
    *,
    action: str = "",
    query: str | None = None,
    auto_play: bool = False,
) -> ActionIntent:
    """Classify a browser/site request into a strict ActionIntent enum."""
    act = str(action or "").strip().lower()
    low = normalize_stt_text(command or "").strip().lower()
    has_q = bool(str(query or "").strip())

    if act == "close_tab" or re.match(r"^(?:close|exit)\s+(?:the\s+)?.+\s+tab$", low):
        return "close_target"
    if act in {
        "pause_video",
        "resume_video",
        "mute_video",
        "unmute_video",
        "next_video",
        "skip_forward",
        "skip_back",
        "fullscreen",
    }:
        return "control_existing"
    if act == "play_first_video" or (act == "search" and auto_play):
        return "search_and_play"
    if re.search(r"\b(?:and\s+play(?:\s+it)?|play\s+the\s+(?:first|trailer|video)|now\s+play)\b", low):
        return "search_and_play"
    if re.match(r"^(?:play|watch)\s+.+$", low):
        return "search_and_play"
    if act == "search" and has_q:
        return "search_only"
    if has_q and re.search(r"\bsearch\b", low):
        return "search_only"
    if act in {"navigate", "open_url", "focus_site"} and not has_q:
        return "open_only"
    if re.match(r"^(?:open|go\s+to|launch|focus|switch\s+to)\s+.+$", low) and not has_q:
        return "open_only"
    return "search_only" if has_q else "open_only"


def _is_native_app_entry(entry: AppEntry | None) -> bool:
    if entry is None:
        return False
    target = str(entry.launch_target or "").strip().lower()
    # Web-only URLs (like Google Pay https://pay.google.com) are NOT native desktop apps
    if target.startswith(("http://", "https://")):
        return False
    if entry.launch_type in {"uwp", "exe", "lnk", "custom"}:
        return True
    if entry.launch_type == "uri" and ":" in target:
        return True
    return False


def _domain_for_entity(entity: str, fallback_url: str = "") -> str:
    if fallback_url:
        dom = extract_domain(fallback_url)
        if dom:
            return dom
    norm = normalize_stt_text(entity).strip().lower()
    if norm in _SITE_ALIAS_TO_DOMAIN:
        return _SITE_ALIAS_TO_DOMAIN[norm]
    if "." in norm and " " not in norm:
        return extract_domain(norm)
    site_dom, _ = resolve_target_site(norm, None)
    return site_dom or ""


@dataclass(slots=True)
class TargetResolution:
    entity: str
    resolved_mode: ResolvedMode
    app_entry: AppEntry | None = None
    native_hwnd: int | None = None
    browser_tab: dict[str, Any] | None = None
    site_domain: str = ""
    url: str = ""
    force_native: bool = False
    force_web: bool = False
    explicit_new_tab: bool = False
    new_tab_reason: str = ""
    trace: str = ""


def resolve_target(
    target_name: str,
    *,
    raw_utterance: str = "",
    app_tab_registry: AppTabRegistry | None = None,
    app_indexer: AppIndexer | None = None,
    running_windows: list[tuple[int, str, str]] | None = None,
    open_browser_tabs: list[dict[str, Any]] | None = None,
    extra_protected_hosts: set[str] | None = None,
    explicit_url: str = "",
) -> TargetResolution:
    """Resolve an entity deterministically: recent -> running native -> installed native -> open tab -> new tab."""
    norm_text = normalize_stt_text(target_name).strip()
    entity_norm = _normalize_app_name(norm_text)
    entity_slug = normalize_app_slug(norm_text)
    force_native, force_web, explicit_new_tab = detect_target_overrides(
        raw_utterance or target_name
    )
    site_dom = _domain_for_entity(norm_text, explicit_url)

    # Step A — Recent access (app_tab_registry)
    if app_tab_registry is not None:
        if not force_web:
            reg_app = app_tab_registry.get_native_app(entity_slug or norm_text)
            if reg_app is not None and reg_app.hwnd:
                # Confirm hwnd still appears in running_windows if provided
                alive = True
                if running_windows is not None:
                    alive = any(int(h) == int(reg_app.hwnd) for h, _p, _t in running_windows)
                if alive:
                    return TargetResolution(
                        entity=entity_norm or norm_text,
                        resolved_mode="native_app",
                        native_hwnd=int(reg_app.hwnd),
                        site_domain=site_dom,
                        force_native=force_native,
                        force_web=force_web,
                        explicit_new_tab=explicit_new_tab,
                        trace=f"Checked registry -> {reg_app.window_title or reg_app.key} (native_app, hwnd={reg_app.hwnd})",
                    )

        if not force_native and site_dom and not explicit_new_tab and open_browser_tabs is not None:
            reg_tab = app_tab_registry.get_browser_tab(site_dom)
            if reg_tab is not None:
                for tab in open_browser_tabs:
                    t_title = str(tab.get("tab_title") or "")
                    t_url = str(tab.get("url") or "")
                    if is_protected_app_tab(t_url, t_title, extra_protected_hosts):
                        continue
                    same_hwnd = (
                        reg_tab.hwnd is not None
                        and tab.get("hwnd") is not None
                        and int(tab["hwnd"]) == int(reg_tab.hwnd)
                    )
                    same_idx = (
                        reg_tab.tab_index is not None
                        and tab.get("tab_index") is not None
                        and int(tab["tab_index"]) == int(reg_tab.tab_index)
                    )
                    same_title = bool(reg_tab.tab_title and t_title and reg_tab.tab_title.lower() == t_title.lower())
                    if same_hwnd and (same_title or same_idx):
                        return TargetResolution(
                            entity=entity_norm or norm_text,
                            resolved_mode="existing_tab",
                            browser_tab=tab,
                            site_domain=site_dom,
                            url=t_url or reg_tab.last_url,
                            force_native=force_native,
                            force_web=force_web,
                            explicit_new_tab=explicit_new_tab,
                            trace=f"Checked registry -> reused {tab.get('browser_name') or 'Browser'} tab: {t_title}",
                        )

    # Step B — Running native Windows app (before installed scan or browser!)
    if not force_web and running_windows:
        for hwnd, proc_name, win_title in running_windows:
            if not win_title or is_protected_app_tab("", win_title, extra_protected_hosts):
                continue
            p_low = str(proc_name or "").lower()
            # Skip browser windows here (they are handled in Step D!)
            if p_low in {"msedge.exe", "chrome.exe", "firefox.exe", "brave.exe", "arc.exe"}:
                continue
            norm_win = _normalize_app_name(win_title)
            norm_proc = _normalize_app_name(p_low.replace(".exe", ""))
            if entity_norm and (entity_norm in norm_win or entity_norm == norm_proc or (len(entity_norm) >= 4 and entity_norm in norm_proc)):
                return TargetResolution(
                    entity=entity_norm or norm_text,
                    resolved_mode="native_app",
                    native_hwnd=int(hwnd),
                    site_domain=site_dom,
                    force_native=force_native,
                    force_web=force_web,
                    explicit_new_tab=explicit_new_tab,
                    trace=f"Checked running apps -> {win_title} (native_app)",
                )

    # Step C — Installed native Windows app (BEFORE falling back to a browser!)
    if not force_web and app_indexer is not None and norm_text:
        entry = app_indexer.resolve(norm_text)
        if _is_native_app_entry(entry):
            return TargetResolution(
                entity=entity_norm or norm_text,
                resolved_mode="native_app",
                app_entry=entry,
                site_domain=site_dom,
                force_native=force_native,
                force_web=force_web,
                explicit_new_tab=explicit_new_tab,
                trace=f"Checked registry & local apps -> {entry.name} (native_app, {entry.launch_type})",
            )

    if force_native:
        return TargetResolution(
            entity=entity_norm or norm_text,
            resolved_mode="unresolved",
            site_domain=site_dom,
            force_native=True,
            force_web=False,
            explicit_new_tab=False,
            trace=f"Native app '{norm_text}' not found (browser skipped due to native override)",
        )

    # Step D — Existing open browser tab (fallback when no native app exists, or force_web=True)
    if site_dom and not explicit_new_tab and open_browser_tabs:
        for tab in open_browser_tabs:
            t_title = str(tab.get("tab_title") or "")
            t_url = str(tab.get("url") or "")
            if is_protected_app_tab(t_url, t_title, extra_protected_hosts):
                continue
            low_t = t_title.lower()
            dom_hit = bool(t_url and extract_domain(t_url) == site_dom)
            name_hit = site_dom.split(".")[0] in low_t and "search" not in low_t
            if site_dom == "youtube.com" and "youtube music" in low_t:
                name_hit = False
            if dom_hit or name_hit:
                return TargetResolution(
                    entity=entity_norm or norm_text,
                    resolved_mode="existing_tab",
                    browser_tab=tab,
                    site_domain=site_dom,
                    url=t_url,
                    force_native=force_native,
                    force_web=force_web,
                    explicit_new_tab=explicit_new_tab,
                    trace=f"Reused existing {tab.get('browser_name') or 'Browser'} tab: {t_title}",
                )

    # Step E — Open 1 new browser tab (LAST resort)
    reason = "explicit_new_tab" if explicit_new_tab else "no_existing_tab"
    return TargetResolution(
        entity=entity_norm or norm_text,
        resolved_mode="new_tab" if (site_dom or explicit_url) else "unresolved",
        site_domain=site_dom,
        url=explicit_url,
        force_native=force_native,
        force_web=force_web,
        explicit_new_tab=explicit_new_tab,
        new_tab_reason=reason,
        trace=f"No native app or existing tab for '{norm_text}' -> opening 1 new tab ({reason})",
    )

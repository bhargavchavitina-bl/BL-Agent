"""Local sanitized workflow/skill memory stored in OS standard user data directory."""

from __future__ import annotations

import json
import logging
import os
import re
import sys
import time
import urllib.parse
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from adapters.base import get_app_paths

logger = logging.getLogger(__name__)

_SENSITIVE_ARG_KEYS = frozenset(
    {
        "password",
        "token",
        "bridge_token",
        "api_key",
        "secret",
        "otp",
        "image_b64",
        "content",
        "body",
    }
)
_GOAL_CLEAN_RE = re.compile(r"[^a-z0-9\s]+")

_SITE_DOMAINS: dict[str, str] = {
    "youtube music": "music.youtube.com",
    "yt music": "music.youtube.com",
    "music.youtube.com": "music.youtube.com",
    "youtube": "youtube.com",
    "yt": "youtube.com",
    "youtu.be": "youtube.com",
    "m.youtube.com": "youtube.com",
    "www.youtube.com": "youtube.com",
    "gmail": "mail.google.com",
    "mail": "mail.google.com",
    "mail.google.com": "mail.google.com",
    "google": "google.com",
    "github": "github.com",
    "whatsapp": "web.whatsapp.com",
    "web.whatsapp.com": "web.whatsapp.com",
    "reddit": "reddit.com",
    "wikipedia": "wikipedia.org",
    "gpay": "pay.google.com",
    "google pay": "pay.google.com",
    "flipkart": "flipkart.com",
    "flipcart": "flipkart.com",
    "fk": "flipkart.com",
    "fkrt.it": "flipkart.com",
    "amazon": "amazon.in",
    "amzon": "amazon.in",
    "myntra": "myntra.com",
    "meesho": "meesho.com",
    "swiggy": "swiggy.com",
    "zomato": "zomato.com",
}

_SITE_DISPLAY_NAMES: dict[str, str] = {
    "youtube.com": "YouTube",
    "music.youtube.com": "YouTube Music",
    "mail.google.com": "Gmail",
    "google.com": "Google",
    "github.com": "GitHub",
    "web.whatsapp.com": "WhatsApp",
    "reddit.com": "Reddit",
    "wikipedia.org": "Wikipedia",
    "pay.google.com": "Google Pay",
    "flipkart.com": "Flipkart",
    "amazon.in": "Amazon",
    "myntra.com": "Myntra",
    "meesho.com": "Meesho",
    "swiggy.com": "Swiggy",
    "zomato.com": "Zomato",
}

_BROWSER_APP_HINTS = ("chrome", "edge", "msedge", "firefox", "brave", "opera", "safari", "browser")

_LEADING_COUNTER_RE = re.compile(r"^\s*[\(\[]\d+[\)\]]\s*")
_TRAILING_STATUS_RES: tuple[re.Pattern[str], ...] = (
    re.compile(r"\s*[-–—]\s*(?:microsoft\s+edge|google\s+chrome|brave|mozilla\s+firefox|opera|arc)\s*$", re.IGNORECASE),
    re.compile(r"\s*[-–—]\s*(?:audio\s+playing|playing\s+audio|tab\s+playing\s+audio|muted|high\s+memory\s+usage|memory\s+usage.*|sleeping(?:\s+tab)?|inactive(?:\s+tab)?)\s*$", re.IGNORECASE),
)
_AUDIO_PLAYING_RE = re.compile(r"[-–—]\s*(?:audio\s+playing|playing\s+audio|tab\s+playing\s+audio)\b", re.IGNORECASE)
_SEARCH_RESULTS_SUFFIX_RE = re.compile(r"[-–—]\s*(?:google\s+search|bing\s+search|duckduckgo|search)\s*$", re.IGNORECASE)
_EXPLICIT_NEW_TAB_RE = re.compile(
    r"\b(?:in\s+)?(?:a\s+|an\s+)?(?:new|another|separate)\s+(?:tab|window)\b",
    re.IGNORECASE,
)
_VIDEO_CENTRIC_RE = re.compile(
    r"\b(?:any|a|the|first|next|previous|this|that)?\s*(?:music\s+)?videos?\b"
    r"|\b(?:play|watch)\s+\S+"
    r"|\b(?:pause|resume|skip\s+(?:ahead|forward|back)|fullscreen|full\s+screen)\b",
    re.IGNORECASE,
)


def normalize_tab_title(raw_title: str | None) -> tuple[str, bool]:
    """Strip leading unread counters and trailing browser/status suffixes.

    Returns (normalized_title, is_audio_playing).
    """
    text = str(raw_title or "").strip()
    if not text:
        return "", False
    is_audio_playing = bool(_AUDIO_PLAYING_RE.search(text))
    text = _LEADING_COUNTER_RE.sub("", text)
    # Iteratively strip browser name + status suffixes (e.g. "- Audio playing - Microsoft Edge")
    for _ in range(4):
        prev = text
        for pat in _TRAILING_STATUS_RES:
            text = pat.sub("", text).strip()
        if text == prev:
            break
    return text.strip(), is_audio_playing


def _canonical_hostname(url_or_site: str | None) -> str:
    dom = extract_domain(url_or_site)
    if dom in {"youtu.be", "m.youtube.com"}:
        return "youtube.com"
    return dom


def match_tab_to_site(title: str | None, url: str | None, target_site: str | None) -> tuple[bool, bool]:
    """Match a browser tab (by URL hostname or normalized title) against target_site.

    Returns (matched, is_audio_playing). Never matches dashboard tabs or search-engine result pages.
    """
    raw_title = str(title or "")
    raw_url = str(url or "")
    if is_protected_dashboard_tab(raw_title, raw_url):
        return False, False

    target_domain = _canonical_hostname(target_site)
    if not target_domain:
        return False, False

    norm_title, audio_playing = normalize_tab_title(raw_title)

    # 1. Authoritative URL hostname matching (e.g. CDP / Playwright pages)
    if raw_url:
        host = _canonical_hostname(raw_url)
        if host:
            if target_domain == "youtube.com":
                # Keep music.youtube.com strictly distinct from youtube.com
                return (host == "youtube.com" or host.endswith(".youtube.com") and host != "music.youtube.com"), audio_playing
            if target_domain == "music.youtube.com":
                return host == "music.youtube.com", audio_playing
            if target_domain == "google.com":
                return host == "google.com", audio_playing
            return (host == target_domain or host.endswith(f".{target_domain}")), audio_playing

    if not norm_title:
        return False, False

    # 2. Exclude search-engine result pages (e.g. "youtube login - Google Search")
    if target_domain != "google.com" and _SEARCH_RESULTS_SUFFIX_RE.search(norm_title):
        return False, False

    low_norm = norm_title.lower()

    if target_domain == "youtube.com":
        # Strictly exclude YouTube Music unless specifically requested
        if low_norm == "youtube music" or "youtube music" in low_norm or "music.youtube.com" in low_norm:
            return False, False
        if (
            low_norm == "youtube"
            or re.search(r"[-–—]\s*youtube\s*$", low_norm) is not None
            or "youtube.com" in low_norm
            or "youtu.be" in low_norm
        ):
            return True, audio_playing
        return False, False

    if target_domain == "music.youtube.com":
        if (
            low_norm == "youtube music"
            or re.search(r"[-–—]\s*youtube\s+music\s*$", low_norm) is not None
            or "music.youtube.com" in low_norm
        ):
            return True, audio_playing
        return False, False

    if target_domain == "flipkart.com":
        if (
            "flipkart" in low_norm
            or "flipcart" in low_norm
            or "fkrt.it" in low_norm
            or "online shopping site for mobiles" in low_norm
        ):
            return True, audio_playing
        return False, False

    display = _SITE_DISPLAY_NAMES.get(target_domain, target_domain.split(".")[0]).lower()
    if (
        low_norm == display
        or re.search(rf"[-–—]\s*{re.escape(display)}\s*$", low_norm) is not None
        or target_domain in low_norm
    ):
        return True, audio_playing
    return False, False


def resolve_target_site(
    command: str,
    active_tab_context: Any | None = None,
) -> tuple[str | None, bool]:
    """Resolve (canonical_domain, explicit_new_tab) from a natural-language command."""
    text = str(command or "").strip()
    if not text:
        return None, False
    explicit_new_tab = bool(_EXPLICIT_NEW_TAB_RE.search(text))
    low = text.lower()

    # Check explicit URLs / multi-word sites first ("youtube music" before "youtube"!)
    for phrase, domain in (
        ("music.youtube.com", "music.youtube.com"),
        ("youtube music", "music.youtube.com"),
        ("yt music", "music.youtube.com"),
        ("mail.google.com", "mail.google.com"),
        ("web.whatsapp.com", "web.whatsapp.com"),
        ("youtube.com", "youtube.com"),
        ("youtu.be", "youtube.com"),
        ("youtube", "youtube.com"),
        ("gmail", "mail.google.com"),
        ("github.com", "github.com"),
        ("github", "github.com"),
        ("whatsapp", "web.whatsapp.com"),
        ("flipkart.com", "flipkart.com"),
        ("fkrt.it", "flipkart.com"),
        ("flipkart", "flipkart.com"),
        ("flipcart", "flipkart.com"),
        ("amazon.in", "amazon.in"),
        ("amazon.com", "amazon.in"),
        ("amazon", "amazon.in"),
        ("amzon", "amazon.in"),
        ("myntra", "myntra.com"),
        ("meesho", "meesho.com"),
        ("swiggy", "swiggy.com"),
        ("zomato", "zomato.com"),
        ("wikipedia.org", "wikipedia.org"),
        ("wikipedia", "wikipedia.org"),
        ("reddit.com", "reddit.com"),
        ("reddit", "reddit.com"),
        ("google.com", "google.com"),
        ("google", "google.com"),
    ):
        if re.search(rf"(?<![a-z0-9]){re.escape(phrase)}(?![a-z0-9])", low):
            return domain, explicit_new_tab

    # Extract explicit active_tab_context.last_domain if present
    ctx_dom = ""
    if active_tab_context is not None:
        if isinstance(active_tab_context, dict):
            ctx_dom = str(active_tab_context.get("last_domain") or "").strip().lower()
        else:
            ctx_dom = str(getattr(active_tab_context, "last_domain", "") or "").strip().lower()

    # Implicit follow-ups resolve to active_tab_context domain when present
    if ctx_dom and re.search(
        r"\b(?:video|play|pause|resume|mute|unmute|skip|fullscreen|full\s+screen|search|next|previous)\b",
        low,
    ):
        return _canonical_hostname(ctx_dom), explicit_new_tab

    # Even on a fresh session (empty active_tab_context), video-centric commands target YouTube
    if _VIDEO_CENTRIC_RE.search(low):
        return "youtube.com", explicit_new_tab

    return None, explicit_new_tab


def rank_tab_candidates(
    candidates: list[dict[str, Any]],
    *,
    active_tab_context: Any | None = None,
    prefer_audio: bool = False,
) -> dict[str, Any] | None:
    """Rank matched browser tabs using the required tie-breaker order.

    1. Exact match with active_tab_context (if still open).
    2. Matching tab showing 'Audio playing' (when prefer_audio=True for playback controls).
    3. Currently selected/active matching tab inside the foreground browser window.
    4. Most recently focused / first matching tab found across all open browser windows.
    """
    if not candidates:
        return None

    ctx_target_id = ""
    ctx_hwnd: int | None = None
    ctx_norm_title = ""
    if active_tab_context is not None:
        if isinstance(active_tab_context, dict):
            ctx_target_id = str(active_tab_context.get("cdp_target_id") or active_tab_context.get("page_id") or "")
            ctx_hwnd = active_tab_context.get("hwnd")
            ctx_norm_title, _ = normalize_tab_title(str(active_tab_context.get("last_tab_title") or ""))
        else:
            ctx_target_id = str(
                getattr(active_tab_context, "cdp_target_id", "") or getattr(active_tab_context, "page_id", "")
            )
            ctx_hwnd = getattr(active_tab_context, "hwnd", None)
            ctx_norm_title, _ = normalize_tab_title(str(getattr(active_tab_context, "last_tab_title", "") or ""))

    def _score(idx_item: tuple[int, dict[str, Any]]) -> tuple[int, int, int, int, int]:
        idx, item = idx_item
        item_tid = str(item.get("cdp_target_id") or item.get("page_id") or "")
        item_hwnd = item.get("hwnd")
        item_norm, item_audio_flag = normalize_tab_title(str(item.get("tab_title") or item.get("name") or item.get("title") or ""))
        is_audio = bool(item.get("is_audio_playing") or item_audio_flag)

        exact_ctx = 0
        if ctx_target_id and item_tid and item_tid == ctx_target_id:
            exact_ctx = 1
        elif (
            ctx_hwnd is not None
            and item_hwnd is not None
            and int(item_hwnd) == int(ctx_hwnd)
            and ctx_norm_title
            and item_norm.lower() == ctx_norm_title.lower()
        ):
            exact_ctx = 1
        elif ctx_norm_title and item_norm and item_norm.lower() == ctx_norm_title.lower():
            exact_ctx = 1

        audio_rank = 1 if (prefer_audio and is_audio) else 0
        fg_selected_rank = 1 if (item.get("is_foreground") and item.get("is_selected")) else 0
        any_audio_tie = 1 if is_audio else 0
        # Higher tuple wins; negative idx preserves first-found order on full ties
        return (exact_ctx, audio_rank, fg_selected_rank, any_audio_tie, -idx)

    best_idx, best_item = max(enumerate(candidates), key=_score)
    _ = best_idx
    return best_item

def _collect_protected_hosts(extra_hosts: set[str] | None = None) -> set[str]:
    hosts: set[str] = {
        "bl-agent.onrender.com",
        "dashboard.render.com",
        "localhost:5173",
        "127.0.0.1:5173",
        "localhost:8765",
        "127.0.0.1:8765",
    }
    for env_key in ("APP_BASE_URL", "PUBLIC_APP_URL", "PUBLIC_BASE_URL", "PROTECTED_TAB_HOSTS"):
        raw = os.environ.get(env_key, "")
        for part in re.split(r"[,\s;]+", raw):
            token = part.strip().lower()
            if not token:
                continue
            if "://" in token:
                try:
                    parsed = urllib.parse.urlparse(token)
                    if parsed.netloc:
                        hosts.add(parsed.netloc.lower())
                    if parsed.hostname:
                        hosts.add(parsed.hostname.lower())
                except Exception:
                    pass
            else:
                hosts.add(token)
    if extra_hosts:
        for h in extra_hosts:
            cleaned = str(h or "").strip().lower()
            if not cleaned:
                continue
            if "://" in cleaned:
                try:
                    parsed = urllib.parse.urlparse(cleaned)
                    if parsed.netloc:
                        hosts.add(parsed.netloc.lower())
                    if parsed.hostname:
                        hosts.add(parsed.hostname.lower())
                except Exception:
                    pass
            else:
                hosts.add(cleaned)
    return hosts


def is_protected_app_tab(
    url: str | None = "",
    title: str | None = "",
    extra_hosts: set[str] | None = None,
) -> bool:
    """Fail-closed check protecting this app's dashboard tab (and Render dashboard) from overwrite."""
    raw_url = str(url or "").strip().lower()
    raw_title = str(title or "").strip().lower()
    if not raw_url and not raw_title:
        return False

    protected_hosts = _collect_protected_hosts(extra_hosts)
    if raw_url:
        try:
            parsed = urllib.parse.urlparse(raw_url if "://" in raw_url else f"https://{raw_url}")
            netloc = (parsed.netloc or "").lower()
            hostname = (parsed.hostname or "").lower()
            if netloc in protected_hosts or hostname in protected_hosts:
                return True
        except Exception:
            pass
        for host in protected_hosts:
            if host and host in raw_url:
                return True

    app_name_low = os.environ.get("APP_NAME", "").strip().lower() or "desktop agent"
    protected_titles = (
        "voice command center",
        "voice computer agent hud",
        "voice computer agent",
        "bl-agent",
        app_name_low,
    )
    return any(marker and marker in raw_title for marker in protected_titles)


def is_protected_dashboard_tab(
    title: str | None = "",
    url: str | None = "",
    extra_hosts: set[str] | None = None,
) -> bool:
    """Backward-compatible wrapper delegating to centralized is_protected_app_tab."""
    return is_protected_app_tab(url=url, title=title, extra_hosts=extra_hosts)


_BROWSER_PROCESS_DISPLAY: dict[str, str] = {
    "msedge.exe": "Microsoft Edge",
    "msedge": "Microsoft Edge",
    "chrome.exe": "Google Chrome",
    "chrome": "Google Chrome",
    "brave.exe": "Brave",
    "brave": "Brave",
    "firefox.exe": "Mozilla Firefox",
    "firefox": "Mozilla Firefox",
    "opera.exe": "Opera",
    "opera": "Opera",
    "arc.exe": "Arc",
    "arc": "Arc",
}


def browser_display_name(process_or_title: str | None) -> str:
    """Resolve human-readable browser name from process name or window title (never hardcode Chrome)."""
    raw = str(process_or_title or "").strip().lower()
    if not raw:
        return "Browser"
    if raw in _BROWSER_PROCESS_DISPLAY:
        return _BROWSER_PROCESS_DISPLAY[raw]
    if "msedge" in raw or "microsoft edge" in raw or raw == "edge":
        return "Microsoft Edge"
    if "brave" in raw:
        return "Brave"
    if "firefox" in raw:
        return "Mozilla Firefox"
    if "opera" in raw:
        return "Opera"
    if "arc" in raw:
        return "Arc"
    if "chrome" in raw:
        return "Google Chrome"
    return "Browser"


_EDGE_MULTI_TAB_TITLE_RE = re.compile(
    r"\s+and\s+\d+\s+more\s+pages?\s*[-–—].*$",
    re.IGNORECASE,
)


def is_blank_new_tab(url: str | None = "", title: str | None = "") -> bool:
    """Return True only when the live Address Bar URL / selected TabItem is a safe blank/new tab."""
    raw_url = str(url or "").strip().lower()
    raw_title = str(title or "").strip().lower()
    # Strip Edge multi-tab suffix if a window title was accidentally passed
    clean_title = _EDGE_MULTI_TAB_TITLE_RE.sub("", raw_title).strip()
    if is_protected_app_tab(url=raw_url, title=clean_title):
        return False
    blank_urls = (
        "about:blank",
        "edge://newtab",
        "chrome://newtab",
        "brave://newtab",
        "chrome-search://local-ntp",
        "about:newtab",
    )
    if any(raw_url.startswith(prefix) for prefix in blank_urls):
        return True
    if not raw_url and clean_title in {"new tab", "untitled", ""}:
        return True
    if clean_title == "new tab":
        return True
    return False


def extract_domain(url_or_site: str | None) -> str:
    """Extract normalized bare domain from a URL, hostname, or common site alias."""
    raw = str(url_or_site or "").strip().lower()
    if not raw:
        return ""
    if raw in _SITE_DOMAINS:
        return _SITE_DOMAINS[raw]
    candidate = raw if "://" in raw else f"https://{raw}" if "." in raw else ""
    if candidate:
        try:
            host = (urllib.parse.urlparse(candidate).hostname or "").lower()
            if host.startswith("www."):
                host = host[4:]
            return host
        except Exception:
            pass
    if re.fullmatch(r"[a-z0-9-]+", raw):
        return _SITE_DOMAINS.get(raw, f"{raw}.com")
    return ""


def _infer_domain_from_window_title(window_title: str) -> str:
    low = (window_title or "").lower()
    for token, domain in (
        ("youtube", "youtube.com"),
        ("flipkart", "flipkart.com"),
        ("flipcart", "flipkart.com"),
        ("online shopping site for mobiles", "flipkart.com"),
        ("amazon", "amazon.in"),
        ("myntra", "myntra.com"),
        ("gmail", "mail.google.com"),
        ("github", "github.com"),
        ("reddit", "reddit.com"),
        ("wikipedia", "wikipedia.org"),
        ("google", "google.com"),
    ):
        if token in low:
            return domain
    return ""


@dataclass(slots=True)
class RecentContext:
    """Lightweight per-session active/recent app & browser context for follow-up commands."""

    last_app: str = ""
    last_browser_window_title: str = ""
    last_domain: str = ""
    last_url: str = ""
    last_tab_title: str = ""
    last_entity: str = ""
    last_query: str = ""
    updated_at: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "last_app": self.last_app,
            "last_browser_window_title": self.last_browser_window_title,
            "last_domain": self.last_domain,
            "last_url": self.last_url,
            "last_tab_title": self.last_tab_title,
            "last_entity": self.last_entity,
            "last_query": self.last_query,
            "updated_at": self.updated_at,
        }

    def update(
        self,
        *,
        app_name: str | None = None,
        window_title: str | None = None,
        url: str | None = None,
        site: str | None = None,
        tab_title: str | None = None,
        entity: str | None = None,
        query: str | None = None,
    ) -> None:
        if app_name:
            self.last_app = str(app_name).strip()
        if window_title:
            wt = str(window_title).strip()
            if any(h in wt.lower() for h in _BROWSER_APP_HINTS) or _infer_domain_from_window_title(wt):
                self.last_browser_window_title = wt
                if not tab_title:
                    self.last_tab_title = wt.split(" - ")[0].strip()
        if url:
            clean_url = str(url).strip()
            self.last_url = clean_url
            dom = extract_domain(clean_url)
            if dom:
                self.last_domain = dom
        elif site:
            dom = extract_domain(site)
            if dom:
                self.last_domain = dom
        if tab_title:
            self.last_tab_title = str(tab_title).strip()
        if entity:
            self.last_entity = str(entity).strip()
        if query:
            self.last_query = str(query).strip()
        if not self.last_domain and self.last_browser_window_title:
            inferred = _infer_domain_from_window_title(self.last_browser_window_title)
            if inferred:
                self.last_domain = inferred
        self.updated_at = time.time()

    def update_from_tool_result(
        self,
        tool_name: str,
        args: dict[str, Any] | None,
        result_data: dict[str, Any] | None = None,
        *,
        window_title: str = "",
        app_hint: str = "",
    ) -> None:
        a = dict(args or {})
        d = dict(result_data or {})
        res_url = str(d.get("url") or a.get("url") or "").strip()
        res_site = str(a.get("site") or "").strip()
        res_query = str(a.get("query") or "").strip()
        res_title = str(d.get("window_title") or d.get("title") or window_title or "").strip()
        res_app = str(a.get("app_name") or app_hint or "").strip()

        if tool_name == "browser_task":
            self.update(
                app_name=res_app or self.last_app or "Browser",
                window_title=res_title or (f"{res_site.capitalize()} - Browser" if res_site else ""),
                url=res_url or None,
                site=res_site or None,
                tab_title=str(d.get("tab_title") or "").strip() or None,
                entity=res_site.capitalize() if res_site else (extract_domain(res_url) or self.last_entity),
                query=res_query or None,
            )
            return

        if tool_name == "compose_email":
            self.update(
                app_name="Gmail",
                window_title=res_title or "Gmail - Compose",
                url=res_url or "https://mail.google.com",
                site="gmail",
                entity=str(a.get("to") or "Gmail"),
                query=str(a.get("subject") or "") or None,
            )
            return

        if tool_name == "launch_or_focus_app":
            self.update(
                app_name=res_app or str(d.get("matched_app") or "").strip(),
                window_title=res_title or None,
                entity=res_app or None,
            )
            return

        if tool_name in {"app_ui_action", "desktop_interact"}:
            target = str(a.get("target_description") or "").strip()
            self.update(
                app_name=res_app or None,
                window_title=res_title or None,
                entity=target or None,
            )
            return

        if res_title or res_url:
            self.update(
                app_name=res_app or None,
                window_title=res_title or None,
                url=res_url or None,
            )

    def format_summary(self, max_age_s: float = 1800.0) -> str:
        """Return a compact single-line summary for LLM/vision planning turns."""
        if not self.updated_at or (time.time() - self.updated_at) > max_age_s:
            return ""
        parts: list[str] = []
        if self.last_app:
            parts.append(f"app={self.last_app}")
        if self.last_domain:
            parts.append(f"domain={self.last_domain}")
        if self.last_url:
            parts.append(f"url={self.last_url[:140]}")
        if self.last_tab_title:
            parts.append(f"tab={self.last_tab_title[:80]}")
        elif self.last_browser_window_title:
            parts.append(f"window={self.last_browser_window_title[:80]}")
        if self.last_entity:
            parts.append(f"entity={self.last_entity[:60]}")
        if self.last_query:
            parts.append(f"query={self.last_query[:60]}")
        return ", ".join(parts)


def _normalize_goal(goal: str) -> str:
    return " ".join(_GOAL_CLEAN_RE.sub(" ", goal.lower()).split())


def _sanitize_args(args: dict[str, Any]) -> dict[str, Any]:
    """Strip sensitive values and long raw contents before persisting workflow templates."""
    cleaned: dict[str, Any] = {}
    for k, v in args.items():
        if k.lower() in _SENSITIVE_ARG_KEYS:
            cleaned[k] = f"<{k}>"
        elif isinstance(v, str) and len(v) > 200:
            cleaned[k] = v[:120] + "..."
        elif isinstance(v, dict):
            cleaned[k] = _sanitize_args(v)
        else:
            cleaned[k] = v
    return cleaned


@dataclass(slots=True)
class SavedWorkflow:
    id: str
    goal: str
    normalized_goal: str
    steps: list[dict[str, Any]] = field(default_factory=list)
    layers_used: list[str] = field(default_factory=list)
    run_count: int = 1
    updated_at: float = field(default_factory=time.time)

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "goal": self.goal,
            "normalized_goal": self.normalized_goal,
            "steps": self.steps,
            "layers_used": self.layers_used,
            "run_count": self.run_count,
            "updated_at": self.updated_at,
        }


@dataclass(slots=True)
class ActiveTabContext:
    """Dedicated per-session handle for the single agent-managed browser tab."""

    hwnd: int | None = None
    browser_process: str = ""
    browser_name: str = ""
    tab_index: int | None = None
    cdp_target_id: str = ""
    page_id: str = ""
    last_url: str = ""
    last_domain: str = ""
    last_tab_title: str = ""
    last_entity: str = ""
    last_query: str = ""
    opened_by_agent: bool = False
    updated_at: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "hwnd": self.hwnd,
            "browser_process": self.browser_process,
            "browser_name": self.browser_name or browser_display_name(self.browser_process),
            "tab_index": self.tab_index,
            "cdp_target_id": self.cdp_target_id,
            "page_id": self.page_id,
            "last_url": self.last_url,
            "last_domain": self.last_domain,
            "last_tab_title": self.last_tab_title,
            "last_entity": self.last_entity,
            "last_query": self.last_query,
            "opened_by_agent": self.opened_by_agent,
            "updated_at": self.updated_at,
        }

    def clear(self) -> None:
        self.hwnd = None
        self.browser_process = ""
        self.browser_name = ""
        self.tab_index = None
        self.cdp_target_id = ""
        self.page_id = ""
        self.last_url = ""
        self.last_domain = ""
        self.last_tab_title = ""
        self.last_entity = ""
        self.last_query = ""
        self.opened_by_agent = False
        self.updated_at = 0.0

    def update(
        self,
        *,
        hwnd: int | None = None,
        browser_process: str | None = None,
        browser_name: str | None = None,
        tab_index: int | None = None,
        cdp_target_id: str | None = None,
        page_id: str | None = None,
        url: str | None = None,
        site: str | None = None,
        tab_title: str | None = None,
        entity: str | None = None,
        query: str | None = None,
        opened_by_agent: bool | None = None,
    ) -> None:
        # Never bind active_tab_context to the app's own dashboard tab
        if is_protected_dashboard_tab(tab_title or "", url or ""):
            return
        if hwnd is not None:
            self.hwnd = int(hwnd)
        if browser_process:
            self.browser_process = str(browser_process).strip().lower()
            if not browser_name:
                self.browser_name = browser_display_name(self.browser_process)
        if browser_name:
            self.browser_name = str(browser_name).strip()
        if tab_index is not None:
            self.tab_index = int(tab_index)
        if cdp_target_id is not None and cdp_target_id:
            self.cdp_target_id = str(cdp_target_id).strip()
        if page_id is not None and page_id:
            self.page_id = str(page_id).strip()
        if url:
            clean_url = str(url).strip()
            self.last_url = clean_url
            dom = extract_domain(clean_url)
            if dom:
                self.last_domain = dom
        elif site:
            dom = extract_domain(site)
            if dom:
                self.last_domain = dom
        if tab_title:
            clean_title = str(tab_title).strip()
            self.last_tab_title = clean_title
            if not self.last_domain:
                inferred = _infer_domain_from_window_title(clean_title)
                if inferred:
                    self.last_domain = inferred
        if entity:
            self.last_entity = str(entity).strip()
        if query:
            self.last_query = str(query).strip()
        if opened_by_agent is not None:
            self.opened_by_agent = bool(opened_by_agent)
        self.updated_at = time.time()

    def update_from_tool_result(
        self,
        tool_name: str,
        args: dict[str, Any] | None,
        result_data: dict[str, Any] | None = None,
        *,
        window_title: str = "",
        app_hint: str = "",
    ) -> None:
        d = dict(result_data or {})
        nested_ctx = d.get("active_tab_context")
        if isinstance(nested_ctx, dict):
            self.update(
                hwnd=nested_ctx.get("hwnd"),
                browser_process=nested_ctx.get("browser_process") or None,
                browser_name=nested_ctx.get("browser_name") or None,
                tab_index=nested_ctx.get("tab_index"),
                cdp_target_id=nested_ctx.get("cdp_target_id") or None,
                page_id=nested_ctx.get("page_id") or None,
                url=nested_ctx.get("last_url") or None,
                tab_title=nested_ctx.get("last_tab_title") or None,
                entity=nested_ctx.get("last_entity") or None,
                query=nested_ctx.get("last_query") or None,
                opened_by_agent=nested_ctx.get("opened_by_agent"),
            )
            return

        if tool_name not in {"browser_task", "compose_email"}:
            return
        a = dict(args or {})
        res_url = str(d.get("url") or d.get("compose_url") or a.get("url") or "").strip()
        res_site = str(a.get("site") or ("gmail" if tool_name == "compose_email" else "")).strip()
        res_title = str(d.get("tab_title") or d.get("title") or d.get("window_title") or window_title or "").strip()
        if is_protected_dashboard_tab(res_title, res_url):
            return
        self.update(
            hwnd=d.get("hwnd"),
            browser_process=str(d.get("browser_process") or "") or None,
            cdp_target_id=str(d.get("cdp_target_id") or "") or None,
            page_id=str(d.get("page_id") or "") or None,
            url=res_url or None,
            site=res_site or None,
            tab_title=res_title or (res_site.capitalize() if res_site else None),
            entity=res_site.capitalize() if res_site else (extract_domain(res_url) or app_hint or self.last_entity),
            query=str(a.get("query") or a.get("subject") or "") or None,
            opened_by_agent=True if (res_url or res_site or d.get("opened")) else self.opened_by_agent,
        )

    def format_summary(self, max_age_s: float = 1800.0) -> str:
        """Return a compact single-line summary for planner, fast-path, and Live turns."""
        if not self.updated_at or (time.time() - self.updated_at) > max_age_s:
            return ""
        parts: list[str] = []
        if self.opened_by_agent:
            parts.append("opened_by_agent=true")
        if self.browser_name or self.browser_process:
            parts.append(f"browser={self.browser_name or browser_display_name(self.browser_process)}")
        if self.hwnd is not None:
            parts.append(f"hwnd={self.hwnd}")
        if self.tab_index is not None:
            parts.append(f"tab_index={self.tab_index}")
        if self.last_domain:
            parts.append(f"domain={self.last_domain}")
        if self.last_url:
            parts.append(f"url={self.last_url[:140]}")
        if self.last_tab_title:
            parts.append(f"tab_title={self.last_tab_title[:80]}")
        if self.last_entity:
            parts.append(f"entity={self.last_entity[:60]}")
        if self.last_query:
            parts.append(f"query={self.last_query[:60]}")
        return ", ".join(parts)


_GENERIC_YT_GOALS = frozenset({"open youtube", "youtube", "go to youtube", "launch youtube", "open yt"})


def _is_poisoned_youtube_watch_workflow(norm_goal: str, steps: list[dict[str, Any]]) -> bool:
    """Block generic 'open youtube' commands from caching or returning specific /watch?v=... URLs."""
    if norm_goal not in _GENERIC_YT_GOALS:
        return False
    for st in steps:
        args = st.get("args") if isinstance(st.get("args"), dict) else {}
        url_val = str(args.get("url") or "").lower()
        if "/watch?v=" in url_val or "youtu.be/" in url_val or "search_query=" in url_val:
            return True
    return False


class WorkflowMemory:
    """Stores abstract successful multi-step workflows locally without sensitive payloads."""

    def __init__(self, storage_path: Path | None = None, *, max_entries: int = 100) -> None:
        self.storage_path = storage_path or get_app_paths().workflows_file
        self.max_entries = max_entries
        self.recent_context = RecentContext()
        self.active_tab_context = ActiveTabContext()
        from orchestrator.core.app_tab_registry import AppTabRegistry

        self.app_tab_registry = AppTabRegistry()

    def get_app_tab_registry(self) -> Any:
        return self.app_tab_registry

    def get_active_tab_context(self) -> ActiveTabContext:
        return self.active_tab_context

    def format_tab_context_summary(self, max_age_s: float = 1800.0) -> str:
        return self.active_tab_context.format_summary(max_age_s=max_age_s)

    def get_recent_context(self) -> RecentContext:
        return self.recent_context

    def update_recent_context(
        self,
        tool_name: str,
        args: dict[str, Any] | None,
        result_data: dict[str, Any] | None = None,
        *,
        window_title: str = "",
        app_hint: str = "",
    ) -> RecentContext:
        self.recent_context.update_from_tool_result(
            tool_name,
            args,
            result_data,
            window_title=window_title,
            app_hint=app_hint,
        )
        return self.recent_context

    def format_context_summary(self, max_age_s: float = 1800.0) -> str:
        return self.recent_context.format_summary(max_age_s=max_age_s)

    def _load_raw(self) -> list[dict[str, Any]]:
        if not self.storage_path.is_file():
            return []
        try:
            data = json.loads(self.storage_path.read_text(encoding="utf-8"))
            return data if isinstance(data, list) else []
        except Exception:
            return []

    def _save_raw(self, entries: list[dict[str, Any]]) -> None:
        self.storage_path.parent.mkdir(parents=True, exist_ok=True)
        self.storage_path.write_text(json.dumps(entries[: self.max_entries], indent=2), encoding="utf-8")
        if sys.platform != "win32":
            try:
                os.chmod(self.storage_path, 0o600)
            except OSError:
                pass

    def list_workflows(self) -> list[dict[str, Any]]:
        return self._load_raw()

    def clear_workflows(self) -> None:
        self._save_raw([])

    def delete_workflow(self, workflow_id: str) -> bool:
        entries = self._load_raw()
        filtered = [e for e in entries if e.get("id") != workflow_id]
        if len(filtered) == len(entries):
            return False
        self._save_raw(filtered)
        return True

    def save_workflow(
        self,
        goal: str,
        steps: list[dict[str, Any]],
        layers_used: list[str] | None = None,
    ) -> dict[str, Any] | None:
        norm = _normalize_goal(goal)
        if _is_poisoned_youtube_watch_workflow(norm, steps):
            logger.warning("Refused to cache poisoned YouTube video URL under generic goal %r", goal)
            return None
        sanitized_steps = [
            {
                "tool": str(s.get("tool") or ""),
                "app_name": s.get("app_name"),
                "description": s.get("description"),
                "args": _sanitize_args(dict(s.get("args") or {})),
            }
            for s in steps
        ]
        entries = self._load_raw()
        for entry in entries:
            if entry.get("normalized_goal") == norm:
                entry["steps"] = sanitized_steps
                entry["layers_used"] = list(dict.fromkeys(layers_used or []))
                entry["run_count"] = int(entry.get("run_count") or 1) + 1
                entry["updated_at"] = time.time()
                self._save_raw(entries)
                return entry

        record = SavedWorkflow(
            id=uuid.uuid4().hex[:10],
            goal=goal,
            normalized_goal=norm,
            steps=sanitized_steps,
            layers_used=list(dict.fromkeys(layers_used or [])),
        ).to_dict()
        entries.insert(0, record)
        self._save_raw(entries)
        return record

    def find_matching(self, goal: str) -> dict[str, Any] | None:
        norm = _normalize_goal(goal)
        if not norm:
            return None
        for entry in self._load_raw():
            if entry.get("normalized_goal") == norm:
                steps = entry.get("steps") if isinstance(entry.get("steps"), list) else []
                if _is_poisoned_youtube_watch_workflow(norm, steps):
                    logger.warning("Ignoring poisoned cached YouTube workflow for %r", goal)
                    return None
                return entry
        return None

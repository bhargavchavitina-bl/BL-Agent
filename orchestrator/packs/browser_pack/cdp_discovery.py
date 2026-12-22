"""3-tier zero-setup Chromium CDP auto-discovery + managed persistent Playwright browser."""

from __future__ import annotations

import logging
import os
import socket
import sys
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Iterable

from orchestrator.supervisor.env_caps import (
    detect_default_browser,
    format_install_hint,
    get_browser_profile_dir,
)

logger = logging.getLogger(__name__)

CDP_HELP_HINT = (
    "Enable Remote debugging in edge://inspect (or chrome://inspect), "
    "set CDP_ENDPOINT (e.g. http://127.0.0.1:9222), "
    "or install Playwright for zero-setup managed browser control."
)


def is_managed_browser_disabled() -> bool:
    return os.environ.get("DISABLE_MANAGED_BROWSER", "").strip().lower() in {"1", "true", "yes", "on"}


def default_chromium_user_data_dirs() -> list[Path]:
    """Return standard Edge, Chrome, and Brave user-data dirs for the current OS."""
    if sys.platform == "win32":
        local_app = os.environ.get("LOCALAPPDATA", "").strip()
        base = Path(local_app) if local_app else (Path.home() / "AppData" / "Local")
        return [
            base / "Microsoft" / "Edge" / "User Data",
            base / "Google" / "Chrome" / "User Data",
            base / "BraveSoftware" / "Brave-Browser" / "User Data",
        ]
    if sys.platform == "darwin":
        base = Path.home() / "Library" / "Application Support"
        return [
            base / "Microsoft Edge",
            base / "Google" / "Chrome",
            base / "BraveSoftware" / "Brave-Browser",
        ]
    xdg = os.environ.get("XDG_CONFIG_HOME", "").strip()
    base = Path(xdg) if xdg else (Path.home() / ".config")
    return [
        base / "microsoft-edge",
        base / "google-chrome",
        base / "BraveSoftware" / "Brave-Browser",
    ]


def _normalize_http_endpoint(raw: str) -> str:
    cleaned = str(raw or "").strip().rstrip("/")
    if not cleaned:
        return ""
    if cleaned.startswith(("ws://", "wss://", "http://", "https://")):
        return cleaned
    return f"http://{cleaned}"


def _probe_cdp_http_detailed(endpoint: str, *, timeout_s: float = 1.0) -> tuple[bool, str]:
    """Quick TCP + HTTP probe against /json/version returning (ok, reason)."""
    url = _normalize_http_endpoint(endpoint)
    if not url:
        return False, "port_not_found"
    parsed = urllib.parse.urlparse(url if "://" in url else f"http://{url}")
    host = parsed.hostname
    port = parsed.port or (443 if parsed.scheme in {"https", "wss"} else 80)
    if not host or not port:
        return False, "port_not_found"

    tcp_timeout = min(0.2, max(0.05, float(timeout_s))) if host in {"127.0.0.1", "localhost", "::1"} else min(0.5, float(timeout_s))
    try:
        with socket.create_connection((host, port), timeout=tcp_timeout):
            pass
    except TimeoutError:
        return False, "timeout"
    except ConnectionRefusedError:
        return False, "connection_refused"
    except OSError:
        return False, "connection_refused"

    if parsed.scheme in {"ws", "wss"}:
        scheme = "https" if parsed.scheme == "wss" else "http"
        probe_url = f"{scheme}://{host}:{port}/json/version"
    else:
        probe_url = url if url.endswith("/json/version") else f"{url}/json/version"
    try:
        req = urllib.request.Request(probe_url, method="GET")
        with urllib.request.urlopen(req, timeout=max(0.1, float(timeout_s))) as resp:
            ok = 200 <= getattr(resp, "status", 200) < 400
            return (True, "ok") if ok else (False, "connection_refused")
    except TimeoutError:
        return False, "timeout"
    except Exception:
        return False, "connection_refused"


def _read_devtools_active_port(user_data_dir: Path) -> str | None:
    """Parse Chromium DevToolsActivePort (line 1: port, line 2: /devtools/browser/...)."""
    port_file = user_data_dir / "DevToolsActivePort"
    if not port_file.is_file():
        return None
    try:
        lines = [ln.strip() for ln in port_file.read_text(encoding="utf-8", errors="ignore").splitlines() if ln.strip()]
        if not lines or not lines[0].isdigit():
            return None
        port = int(lines[0])
        if port <= 0 or port > 65535:
            return None
        if len(lines) >= 2 and lines[1].startswith("/"):
            return f"ws://127.0.0.1:{port}{lines[1]}"
        return f"http://127.0.0.1:{port}"
    except Exception as exc:
        logger.debug("Failed reading %s: %s", port_file, exc)
        return None


def discover_cdp_endpoint_detailed(
    explicit_endpoint: str | None = None,
    *,
    timeout_s: float = 1.0,
    user_data_dirs: Iterable[Path] | None = None,
    probe_fn: Any = None,
) -> tuple[str | None, str]:
    """Auto-discover a live CDP endpoint and return (endpoint_or_none, reason)."""
    candidates: list[str] = []

    for raw in (explicit_endpoint, os.environ.get("CDP_ENDPOINT", "")):
        norm = _normalize_http_endpoint(str(raw or ""))
        if norm and norm not in candidates:
            candidates.append(norm)

    default_9222 = "http://127.0.0.1:9222"
    if default_9222 not in candidates:
        candidates.append(default_9222)

    dirs = list(user_data_dirs) if user_data_dirs is not None else default_chromium_user_data_dirs()
    for d in dirs:
        ep = _read_devtools_active_port(d)
        if ep and ep not in candidates:
            candidates.append(ep)

    if not candidates:
        return None, "port_not_found"

    last_reason = "port_not_found"
    for cand in candidates:
        try:
            if probe_fn is not None:
                if probe_fn(cand):
                    return cand, "ok"
                last_reason = "connection_refused"
            else:
                ok, reason = _probe_cdp_http_detailed(cand, timeout_s=timeout_s)
                if ok:
                    return cand, "ok"
                last_reason = reason
        except TimeoutError:
            last_reason = "timeout"
        except Exception:
            last_reason = "connection_refused"
    return None, last_reason


def discover_cdp_endpoint(
    explicit_endpoint: str | None = None,
    *,
    timeout_s: float = 1.0,
    user_data_dirs: Iterable[Path] | None = None,
    probe_fn: Any = None,
) -> str | None:
    """Backward-compatible wrapper returning endpoint string or None."""
    ep, _reason = discover_cdp_endpoint_detailed(
        explicit_endpoint,
        timeout_s=timeout_s,
        user_data_dirs=user_data_dirs,
        probe_fn=probe_fn,
    )
    return ep


def is_cdp_available(explicit_endpoint: str | None = None, *, timeout_s: float = 0.4) -> bool:
    return discover_cdp_endpoint(explicit_endpoint, timeout_s=timeout_s) is not None


class ManagedBrowserSession:
    """Tier 2 zero-setup persistent Playwright browser session (reuses one context & page)."""

    def __init__(
        self,
        *,
        profile_dir: Path | None = None,
        preferred_channel: str | None = None,
        playwright_factory: Any = None,
    ) -> None:
        self.profile_dir = Path(profile_dir) if profile_dir else get_browser_profile_dir()
        self.preferred_channel = preferred_channel
        self._playwright_factory = playwright_factory
        self._playwright: Any = None
        self._context: Any = None
        self._page: Any = None
        self.channel_used: str = ""
        self.label: str = ""

    def _channel_order(self) -> list[str | None]:
        pref = self.preferred_channel or detect_default_browser()
        order: list[str | None] = []
        if pref in {"msedge", "chrome"}:
            order.append(pref)
        for fallback in ("msedge", "chrome"):
            if fallback not in order:
                order.append(fallback)
        order.append(None)  # Bundled Chromium last resort
        return order

    async def ensure_page(self) -> tuple[Any | None, str]:
        """Launch or reuse the single managed persistent browser page."""
        if is_managed_browser_disabled():
            return None, "Managed browser disabled via DISABLE_MANAGED_BROWSER=true."

        if self._page is not None:
            try:
                if hasattr(self._page, "is_closed") and self._page.is_closed():
                    self._page = None
                else:
                    return self._page, self.label
            except Exception:
                self._page = None

        if self._context is not None:
            pages = list(getattr(self._context, "pages", None) or [])
            self._page = pages[0] if pages else await self._context.new_page()
            return self._page, self.label

        try:
            if self._playwright_factory is not None:
                self._playwright = await self._playwright_factory()
            else:
                from playwright.async_api import async_playwright

                self._playwright = await async_playwright().start()
        except ImportError:
            return None, f"Playwright is not installed. Install with: {format_install_hint('playwright')}"
        except Exception as exc:
            return None, f"Failed to initialize Playwright: {exc}"

        self.profile_dir.mkdir(parents=True, exist_ok=True)
        last_err: Exception | None = None
        for ch in self._channel_order():
            try:
                kwargs: dict[str, Any] = {"headless": False}
                if ch is not None:
                    kwargs["channel"] = ch
                self._context = await self._playwright.chromium.launch_persistent_context(
                    str(self.profile_dir),
                    **kwargs,
                )
                pages = list(getattr(self._context, "pages", None) or [])
                self._page = pages[0] if pages else await self._context.new_page()
                self.channel_used = ch or "chromium"
                display = {"msedge": "Microsoft Edge", "chrome": "Google Chrome"}.get(
                    self.channel_used,
                    "Chromium",
                )
                self.label = f"Opened managed {display} profile (no manual remote-debugging setup required)"
                return self._page, self.label
            except Exception as exc:
                last_err = exc
                continue

        return None, f"Could not launch managed Playwright browser: {last_err}"

    async def close(self) -> None:
        self._page = None
        if self._context is not None:
            try:
                await self._context.close()
            except Exception:
                pass
            self._context = None
        if self._playwright is not None:
            try:
                await self._playwright.stop()
            except Exception:
                pass
            self._playwright = None

"""Fast Chromium CDP auto-discovery with ~1.0s probe timeout and DevToolsActivePort support."""

from __future__ import annotations

import logging
import os
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Iterable

logger = logging.getLogger(__name__)

CDP_HELP_HINT = (
    "Enable Remote debugging in edge://inspect (or chrome://inspect), "
    "set CDP_ENDPOINT (e.g. http://127.0.0.1:9222), "
    "or launch a persistent Playwright browser profile for in-page DOM control."
)


def default_chromium_user_data_dirs() -> list[Path]:
    local_app = os.environ.get("LOCALAPPDATA", "").strip()
    if not local_app:
        return []
    base = Path(local_app)
    return [
        base / "Microsoft" / "Edge" / "User Data",
        base / "Google" / "Chrome" / "User Data",
    ]


def _normalize_http_endpoint(raw: str) -> str:
    cleaned = str(raw or "").strip().rstrip("/")
    if not cleaned:
        return ""
    if cleaned.startswith(("ws://", "wss://")):
        return cleaned
    if cleaned.startswith(("http://", "https://")):
        return cleaned
    return f"http://{cleaned}"


def _probe_cdp_http(endpoint: str, *, timeout_s: float = 1.0) -> bool:
    """Quick TCP + HTTP probe against /json/version (returns False fast on Windows closed loopback)."""
    import socket

    url = _normalize_http_endpoint(endpoint)
    if not url:
        return False
    parsed = urllib.parse.urlparse(url if "://" in url else f"http://{url}")
    host = parsed.hostname
    port = parsed.port or (443 if parsed.scheme in {"https", "wss"} else 80)
    if not host or not port:
        return False
    # Fast TCP pre-check avoids ~1-2s Windows HTTP/connect waits when port isn't listening
    tcp_timeout = min(0.2, max(0.05, float(timeout_s))) if host in {"127.0.0.1", "localhost", "::1"} else min(0.5, float(timeout_s))
    try:
        with socket.create_connection((host, port), timeout=tcp_timeout):
            pass
    except OSError:
        return False
    if parsed.scheme in {"ws", "wss"}:
        scheme = "https" if parsed.scheme == "wss" else "http"
        probe_url = f"{scheme}://{host}:{port}/json/version"
    else:
        probe_url = url if url.endswith("/json/version") else f"{url}/json/version"
    try:
        req = urllib.request.Request(probe_url, method="GET")
        with urllib.request.urlopen(req, timeout=max(0.1, float(timeout_s))) as resp:
            return 200 <= getattr(resp, "status", 200) < 400
    except Exception:
        return False


def _read_devtools_active_port(user_data_dir: Path) -> str | None:
    """Read port/path from Chromium DevToolsActivePort file when Remote Debugging is enabled."""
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
        return f"http://127.0.0.1:{port}"
    except Exception as exc:
        logger.debug("Failed reading %s: %s", port_file, exc)
        return None


def discover_cdp_endpoint(
    explicit_endpoint: str | None = None,
    *,
    timeout_s: float = 1.0,
    user_data_dirs: Iterable[Path] | None = None,
    probe_fn: Any = None,
) -> str | None:
    """Auto-discover a live Chromium CDP endpoint quickly (~1.0s max per candidate).

    Order:
    1. Explicit argument / CDP_ENDPOINT env var
    2. http://127.0.0.1:9222
    3. Edge / Chrome DevToolsActivePort files under %LOCALAPPDATA%
    """
    checker = probe_fn or (lambda ep: _probe_cdp_http(ep, timeout_s=timeout_s))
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

    for cand in candidates:
        try:
            if checker(cand):
                return cand
        except Exception:
            continue
    return None


def is_cdp_available(explicit_endpoint: str | None = None, *, timeout_s: float = 0.4) -> bool:
    return discover_cdp_endpoint(explicit_endpoint, timeout_s=timeout_s) is not None


# Typing import kept minimal without runtime overhead
from typing import Any  # noqa: E402

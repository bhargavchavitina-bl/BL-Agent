"""Multi-user Linux-compatible cloud orchestrator server for Render deployment.

Routes tool executions and emergency aborts from each browser session strictly
to the paired laptop WebSocket in `bridges[pair_code]`.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import io
import json
import logging
import os
import re
import secrets
import sqlite3
import time
import uuid
import urllib.error
import urllib.request
import zipfile
from collections import deque
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import uvicorn
from fastapi import FastAPI, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles

from orchestrator.config import APP_NAME, APP_SLUG, Settings, get_settings, persist_api_key
from orchestrator.core.event_types import (
    AgentMode,
    ClientMessageType,
    FastPathMatch,
    InboundMessage,
    OutboundMessage,
    ServerMessageType,
    TaskStep,
    ToolCallRequest,
    ToolResult,
    build_gmail_compose_url,
    build_navigation_url,
    normalize_stt_text,
)
from orchestrator.core.app_tab_registry import AppTabRegistry
from orchestrator.core.interrupt_bus import InterruptBus, OperationAbortedError
from orchestrator.core.state_machine import AgentStateMachine
from orchestrator.core.workflow_memory import ActiveTabContext, RecentContext, extract_domain
from orchestrator.engine.four_layer_engine import choose_execution_layer
from orchestrator.security.permission_gate import EmitCallback, PermissionGate
from orchestrator.skills.daily_tasks import load_active_registry_summary
from orchestrator.tools.dispatcher import ExecuteTaskSequenceParams
from orchestrator.voice.fast_path_router import FastPathRouter, fallback_plan_from_text
from orchestrator.voice.gemini_live_client import GeminiLiveSessionManager

logger = logging.getLogger(__name__)

_PAIR_CLEAN_RE = re.compile(r"[^A-Z0-9]")
_BOOTSTRAP_ID_RE = re.compile(r"^[A-Za-z0-9_.-]{8,256}$")
_GITHUB_RELEASE_RE = re.compile(
    r"^https?://github\.com/([^/]+)/([^/]+)/releases(?:/|$)", re.IGNORECASE
)
_PAIR_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
DEVICE_USER_CODE_ALPHABET = "BCDFGHJKMNPQRSTVWXZ23456789"
DEVICE_CODE_TTL_SECONDS = 600
DEVICE_POLL_INTERVAL_SECONDS = 5
DEVICE_POLL_JITTER_GRACE_SECONDS = 0.75
BOOTSTRAP_TTL_SECONDS = 600
BOOTSTRAP_MAX_PENDING = 200
NONCE_CACHE_MAXLEN = 2000
DEFAULT_PUBLIC_BASE_URL = "https://bl-agent.onrender.com"
DEFAULT_RELEASE_BASE_URL = "https://github.com/bhargavchavitina-bl/BL-Agent/releases/latest/download"
RELEASE_STATUS_CACHE_TTL_SECONDS = 300
_EPHEMERAL_FALLBACK_SECRET = secrets.token_bytes(32)
_WARNED_EPHEMERAL_SECRET = False


def _b64u_encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _b64u_decode(data: str) -> bytes:
    pad = "=" * ((4 - len(data) % 4) % 4)
    return base64.urlsafe_b64decode((data + pad).encode("ascii"))


def resolve_session_signing_secret() -> bytes:
    """Resolve HMAC-SHA256 key from SESSION_SIGNING_SECRET or BRIDGE_TOKEN (survives Render restarts)."""
    global _WARNED_EPHEMERAL_SECRET
    explicit = os.environ.get("SESSION_SIGNING_SECRET", "").strip()
    if explicit:
        return hashlib.sha256(explicit.encode("utf-8")).digest()
    bridge_tok = os.environ.get("BRIDGE_TOKEN", "").strip()
    if bridge_tok:
        return hashlib.sha256(f"beamleap-bootstrap:{bridge_tok}".encode("utf-8")).digest()
    if not _WARNED_EPHEMERAL_SECRET:
        _WARNED_EPHEMERAL_SECRET = True
        logger.warning(
            "Neither SESSION_SIGNING_SECRET nor BRIDGE_TOKEN is configured; "
            "stateless bootstrap tokens generated before a restart will not validate after restart."
        )
    return _EPHEMERAL_FALLBACK_SECRET


class ConsumedNonceStore:
    """Bounded replay protection store with optional SQLite persistence via DATABASE_URL.

    Stateless HMAC signing alone preserves unclaimed bootstrap links and per-device tokens
    across Render restarts; configuring SQLite DATABASE_URL persists replay nonces across
    single-host restarts and an external store is recommended for multi-worker deployments.
    """

    def __init__(self, database_url: str | None = None, *, maxlen: int = NONCE_CACHE_MAXLEN) -> None:
        self._mem_queue: deque[str] = deque()
        self._mem_set: set[str] = set()
        self._maxlen = maxlen
        self._sqlite_path: str | None = None

        raw_db = (database_url if database_url is not None else os.environ.get("DATABASE_URL", "")).strip()
        if raw_db.startswith("sqlite:///"):
            self._sqlite_path = raw_db[len("sqlite:///") :]
        elif raw_db.startswith("sqlite://"):
            self._sqlite_path = raw_db[len("sqlite://") :]
        elif raw_db.endswith(".db") or raw_db == ":memory:":
            self._sqlite_path = raw_db

        if self._sqlite_path:
            try:
                if self._sqlite_path != ":memory:":
                    Path(self._sqlite_path).parent.mkdir(parents=True, exist_ok=True)
                with sqlite3.connect(self._sqlite_path) as conn:
                    conn.execute(
                        "CREATE TABLE IF NOT EXISTS consumed_nonces (nonce TEXT PRIMARY KEY, expires_at REAL)"
                    )
            except Exception as exc:
                logger.warning("SQLite nonce store init failed (%s); using bounded RAM store.", exc)
                self._sqlite_path = None

    def consume_if_fresh(self, nonce: str, *, expires_at: float) -> bool:
        """Return True and record nonce if unused; return False if replayed."""
        if not nonce:
            return False
        now = time.time()
        if self._sqlite_path:
            try:
                with sqlite3.connect(self._sqlite_path) as conn:
                    conn.execute("DELETE FROM consumed_nonces WHERE expires_at < ?", (now,))
                    cur = conn.execute("SELECT 1 FROM consumed_nonces WHERE nonce = ?", (nonce,))
                    if cur.fetchone() is not None:
                        return False
                    conn.execute(
                        "INSERT INTO consumed_nonces (nonce, expires_at) VALUES (?, ?)",
                        (nonce, expires_at),
                    )
                    return True
            except Exception as exc:
                logger.debug("SQLite nonce fallback to RAM (%s)", exc)

        if nonce in self._mem_set:
            return False
        self._mem_set.add(nonce)
        self._mem_queue.append(nonce)
        while len(self._mem_queue) > self._maxlen:
            evicted = self._mem_queue.popleft()
            self._mem_set.discard(evicted)
        return True


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req: Any, fp: Any, code: int, msg: str, headers: Any, newurl: str) -> None:
        return None


def _parse_github_owner_repo(release_base_url: str) -> tuple[str, str] | None:
    m = _GITHUB_RELEASE_RE.match(release_base_url.strip())
    if not m:
        return None
    return m.group(1), m.group(2)


def _check_non_github_asset(url: str, timeout_s: float = 4.0) -> bool:
    """HEAD without redirects accepting 200/302, with small Range GET fallback."""
    opener = urllib.request.build_opener(_NoRedirectHandler)
    head_req = urllib.request.Request(
        url,
        method="HEAD",
        headers={"User-Agent": f"{APP_SLUG}-ReleaseCheck/1.0"},
    )
    try:
        with opener.open(head_req, timeout=timeout_s) as resp:
            if getattr(resp, "status", 0) in {200, 302}:
                return True
    except urllib.error.HTTPError as exc:
        if exc.code == 302:
            return True
    except Exception:
        pass

    get_req = urllib.request.Request(
        url,
        method="GET",
        headers={"User-Agent": f"{APP_SLUG}-ReleaseCheck/1.0", "Range": "bytes=0-1023"},
    )
    try:
        with opener.open(get_req, timeout=timeout_s) as resp:
            return getattr(resp, "status", 0) in {200, 206, 302}
    except urllib.error.HTTPError as exc:
        return exc.code == 302
    except Exception:
        return False


def _http_get_json(url: str, *, headers: dict[str, str], timeout_s: float = 5.0) -> tuple[int, dict[str, Any]]:
    req = urllib.request.Request(url, method="GET", headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout_s) as resp:
            body = json.loads(resp.read().decode("utf-8"))
            return int(getattr(resp, "status", 200)), body if isinstance(body, dict) else {}
    except urllib.error.HTTPError as exc:
        return int(exc.code), {}


def _fetch_github_release_status(owner: str, repo: str, release_base: str) -> dict[str, Any]:
    """Query GitHub Releases API for latest uploaded installer assets without triggering CDN 403s."""
    headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": f"{APP_SLUG}-Server",
    }
    api_url = f"https://api.github.com/repos/{owner}/{repo}/releases/latest"
    win_default = f"{release_base}/{APP_SLUG}-Setup-Windows.exe"
    mac_default = f"{release_base}/{APP_SLUG}-macOS-arm64.dmg"
    lin_default = f"{release_base}/{APP_SLUG}-Linux-x86_64.AppImage"

    try:
        status_code, data = _http_get_json(api_url, headers=headers)
    except Exception:
        status_code, data = 0, {}

    if status_code == 200:
        assets = {
            str(item.get("name") or ""): str(item.get("browser_download_url") or "")
            for item in (data.get("assets") or [])
            if isinstance(item, dict) and item.get("name")
        }
        win_url = assets.get(f"{APP_SLUG}-Setup-Windows.exe") or win_default
        mac_url = assets.get(f"{APP_SLUG}-macOS-arm64.dmg") or mac_default
        win_ok = f"{APP_SLUG}-Setup-Windows.exe" in assets
        mac_ok = f"{APP_SLUG}-macOS-arm64.dmg" in assets

        if f"{APP_SLUG}-Linux-x86_64.AppImage" in assets:
            lin_ok = True
            lin_url = assets[f"{APP_SLUG}-Linux-x86_64.AppImage"] or lin_default
        elif f"{APP_SLUG}-Linux-x86_64.tar.gz" in assets:
            lin_ok = True
            lin_url = assets[f"{APP_SLUG}-Linux-x86_64.tar.gz"] or f"{release_base}/{APP_SLUG}-Linux-x86_64.tar.gz"
        else:
            lin_ok = False
            lin_url = lin_default

        available = bool(win_ok or mac_ok or lin_ok)
        reason = "ok" if available else "missing_assets"
        return {
            "available": available,
            "status": reason,
            "reason": reason,
            "windows": {"url": win_url, "available": win_ok},
            "macos": {"url": mac_url, "available": mac_ok},
            "linux": {"url": lin_url, "available": lin_ok},
        }

    if status_code == 404:
        try:
            repo_code, _ = _http_get_json(f"https://api.github.com/repos/{owner}/{repo}", headers=headers)
        except Exception:
            repo_code = 0
        reason = "no_published_release" if repo_code == 200 else "private_or_not_found"
    elif status_code in {403, 429}:
        reason = "rate_limited"
    else:
        reason = "error"

    return {
        "available": False,
        "status": reason,
        "reason": reason,
        "windows": {"url": win_default, "available": False},
        "macos": {"url": mac_default, "available": False},
        "linux": {"url": lin_default, "available": False},
    }


def normalize_pair_code(raw: str | None) -> str:
    """Normalize pairing code to canonical XXX-XXX format when 6 chars."""
    cleaned = _PAIR_CLEAN_RE.sub("", (raw or "").strip().upper())
    if len(cleaned) == 6:
        return f"{cleaned[:3]}-{cleaned[3:]}"
    return cleaned


def _hash_token(raw_token: str) -> str:
    return hashlib.sha256(raw_token.encode("utf-8")).hexdigest()


def normalize_user_code(raw: str | None) -> str:
    """Strip spaces, hyphens, and non-alphanumerics, then uppercase for RFC 8628 user_code."""
    return _PAIR_CLEAN_RE.sub("", (raw or "").strip().upper())


def format_user_code(norm_code: str) -> str:
    return f"{norm_code[:3]}-{norm_code[3:]}" if len(norm_code) == 6 else norm_code


def resolve_client_ip(request: Request) -> str:
    """Extract visitor IP safely behind Render's reverse proxy (X-Forwarded-For)."""
    xff = request.headers.get("x-forwarded-for", "").strip()
    if xff:
        first_ip = xff.split(",")[0].strip()
        if first_ip:
            return first_ip
    x_real = request.headers.get("x-real-ip", "").strip()
    if x_real:
        return x_real
    return request.client.host if request.client else "unknown"


class SlidingWindowRateLimiter:
    """Simple per-key sliding-window rate limiter for device-code endpoints."""

    def __init__(self, *, max_hits: int, window_seconds: float) -> None:
        self.max_hits = max_hits
        self.window_seconds = window_seconds
        self._hits: dict[str, deque[float]] = {}

    def _prune(self, key: str, now: float) -> deque[float]:
        dq = self._hits.setdefault(key, deque())
        cutoff = now - self.window_seconds
        while dq and dq[0] <= cutoff:
            dq.popleft()
        return dq

    def is_limited(self, key: str, now: float | None = None) -> bool:
        ts = time.time() if now is None else now
        dq = self._prune(key, ts)
        return len(dq) >= self.max_hits

    def record(self, key: str, now: float | None = None) -> bool:
        """Record one event; return True if allowed, False if limit already reached."""
        ts = time.time() if now is None else now
        dq = self._prune(key, ts)
        if len(dq) >= self.max_hits:
            return False
        dq.append(ts)
        return True


_BRIDGE_ZIP_CACHE: dict[str, Any] = {"sig": None, "bytes": b""}


def _iter_bridge_bundle_files(repo_root: Path) -> list[tuple[Path, str]]:
    """Collect local_bridge.py, requirements-local.txt, adapters/, and orchestrator/ cleanly without secrets."""
    candidates: list[tuple[Path, str]] = []
    for fixed_name in ("local_bridge.py", "requirements-local.txt"):
        fpath = repo_root / fixed_name
        if fpath.is_file():
            candidates.append((fpath, fixed_name))

    excluded_dirs = {"__pycache__", ".pytest_cache", ".git", ".venv", "venv", "node_modules", "tests", "client", "installer"}
    for pkg_dir_name in ("adapters", "orchestrator"):
        pkg_root = repo_root / pkg_dir_name
        if not pkg_root.is_dir():
            continue
        for path in sorted(pkg_root.rglob("*")):
            if not path.is_file():
                continue
            rel = path.relative_to(repo_root)
            rel_parts = set(rel.parts)
            if rel_parts & excluded_dirs:
                continue
            name_lower = path.name.lower()
            if (
                name_lower.startswith(".env")
                or name_lower.endswith((".pyc", ".pyo", ".db", ".sqlite", ".pem", ".key", ".log"))
                or path.suffix.lower() != ".py"
            ):
                continue
            candidates.append((path, rel.as_posix()))

    return sorted(candidates, key=lambda item: item[1])


def build_bridge_zip_bytes(repo_root: Path | None = None) -> bytes:
    """Assemble and cache bridge.zip in memory keyed by source file mtimes."""
    root = repo_root or Path(__file__).resolve().parent.parent
    files = _iter_bridge_bundle_files(root)
    sig = tuple((arc, p.stat().st_mtime_ns, p.stat().st_size) for p, arc in files)
    if repo_root is None and _BRIDGE_ZIP_CACHE["sig"] == sig and _BRIDGE_ZIP_CACHE["bytes"]:
        return bytes(_BRIDGE_ZIP_CACHE["bytes"])

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, mode="w", compression=zipfile.ZIP_DEFLATED) as zf:
        for src_path, arcname in files:
            zf.write(src_path, arcname=arcname)
    data = buf.getvalue()
    if repo_root is None:
        _BRIDGE_ZIP_CACHE["sig"] = sig
        _BRIDGE_ZIP_CACHE["bytes"] = data
    return data


def resolve_api_base_url(request: Request) -> str:
    """Resolve external HTTP(S) base URL from PUBLIC_BASE_URL or forwarded/host headers."""
    configured = os.environ.get("PUBLIC_BASE_URL", "").strip()
    if configured:
        return configured.rstrip("/")

    host = (
        request.headers.get("x-forwarded-host")
        or request.headers.get("host")
        or ""
    ).split(",")[0].strip()
    if not host:
        return DEFAULT_PUBLIC_BASE_URL

    proto = request.headers.get("x-forwarded-proto", "").split(",")[0].strip().lower()
    if proto not in {"http", "https"}:
        lowered_host = host.lower()
        if (
            lowered_host.startswith("127.0.0.1")
            or lowered_host.startswith("localhost")
            or lowered_host.startswith("testserver")
            or request.url.scheme == "http"
        ):
            proto = "http"
        else:
            proto = "https"
    return f"{proto}://{host}".rstrip("/")


def http_to_ws_bridge_url(api_base_url: str) -> str:
    clean = api_base_url.rstrip("/")
    if clean.startswith("https://"):
        return f"wss://{clean[len('https://'):]}/ws/bridge"
    if clean.startswith("http://"):
        return f"ws://{clean[len('http://'):]}/ws/bridge"
    return f"wss://{clean}/ws/bridge"


@dataclass
class BootstrapSession:
    bootstrap_id: str
    pair_code: str
    bridge_token: str
    created_at: float
    expires_at: float
    claimed: bool = False


@dataclass
class DeviceAuthRecord:
    """In-memory RFC 8628 device authorization state (--workers 1; resets on restart)."""

    device_code: str
    user_code_norm: str
    user_code: str
    created_at: float
    expires_at: float
    interval: int = DEVICE_POLL_INTERVAL_SECONDS
    status: str = "pending"
    session_pair_code: str | None = None
    device_token: str | None = None
    last_poll_at: float | None = None


@dataclass
class BridgeSession:
    pair_code: str
    ws: WebSocket
    send_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    pending: dict[str, asyncio.Future[dict[str, Any]]] = field(default_factory=dict)
    indexed_apps: int = 0
    client_platform: str = "win32"
    capabilities: dict[str, Any] = field(default_factory=dict)


class RemoteBridgeHub:
    """Multi-user registry mapping pair_code -> connected desktop agent with RFC 8628 device-code auth.

    Note: Pending device-code records are held in memory (--workers 1) and reset on Render restarts/redeploys.
    """

    def __init__(self, bridge_token: str = "", database_url: str | None = None) -> None:
        self.bridge_token = bridge_token.strip()
        self.bridges: dict[str, WebSocket] = {}
        self._sessions: dict[str, BridgeSession] = {}
        self._status_listeners: dict[str, list[Any]] = {}
        self.pending_bootstraps: dict[str, BootstrapSession] = {}
        self._retired_bootstrap_ids: deque[str] = deque(maxlen=500)
        self.active_bridge_tokens: dict[str, str] = {}
        self.revoked_token_hashes: set[str] = set()
        self.nonce_store = ConsumedNonceStore(database_url=database_url)
        # RFC 8628-style device-code pairing state (requires --workers 1 in single-process deploys)
        self.device_records: dict[str, DeviceAuthRecord] = {}
        self.device_by_user_code: dict[str, str] = {}
        self.active_client_sessions: dict[str, int] = {}
        self.device_start_limiter = SlidingWindowRateLimiter(max_hits=20, window_seconds=60.0)
        self.device_approve_ip_limiter = SlidingWindowRateLimiter(max_hits=8, window_seconds=120.0)
        self.device_approve_pair_limiter = SlidingWindowRateLimiter(max_hits=8, window_seconds=120.0)

    def register_client_session(self, pair_code: str) -> None:
        norm = normalize_pair_code(pair_code)
        if not norm:
            return
        self.active_client_sessions[norm] = self.active_client_sessions.get(norm, 0) + 1

    def unregister_client_session(self, pair_code: str) -> None:
        norm = normalize_pair_code(pair_code)
        if not norm:
            return
        cur = self.active_client_sessions.get(norm, 0)
        if cur <= 1:
            self.active_client_sessions.pop(norm, None)
        else:
            self.active_client_sessions[norm] = cur - 1

    def is_client_session_active(self, pair_code: str) -> bool:
        norm = normalize_pair_code(pair_code)
        return bool(norm and self.active_client_sessions.get(norm, 0) > 0)

    def _prune_device_records(self, now: float | None = None) -> None:
        ts = time.time() if now is None else now
        for dcode, rec in list(self.device_records.items()):
            if ts >= rec.expires_at:
                self.device_records.pop(dcode, None)
                if self.device_by_user_code.get(rec.user_code_norm) == dcode:
                    self.device_by_user_code.pop(rec.user_code_norm, None)

    def _unique_user_code(self) -> tuple[str, str]:
        taken_norms = set(self.device_by_user_code.keys())
        for _ in range(64):
            chars = "".join(secrets.choice(DEVICE_USER_CODE_ALPHABET) for _ in range(6))
            if chars not in taken_norms:
                return format_user_code(chars), chars
        raise RuntimeError("Unable to allocate unique user_code")

    def create_device_authorization(self, now: float | None = None) -> DeviceAuthRecord:
        ts = time.time() if now is None else now
        self._prune_device_records(ts)
        user_code, user_code_norm = self._unique_user_code()
        device_code = secrets.token_urlsafe(32)
        rec = DeviceAuthRecord(
            device_code=device_code,
            user_code_norm=user_code_norm,
            user_code=user_code,
            created_at=ts,
            expires_at=ts + DEVICE_CODE_TTL_SECONDS,
            interval=DEVICE_POLL_INTERVAL_SECONDS,
            status="pending",
        )
        self.device_records[device_code] = rec
        self.device_by_user_code[user_code_norm] = device_code
        return rec

    def approve_device_code(self, raw_user_code: str, raw_pair_code: str) -> tuple[DeviceAuthRecord | None, str]:
        now = time.time()
        self._prune_device_records(now)
        norm_user = normalize_user_code(raw_user_code)
        norm_pair = normalize_pair_code(raw_pair_code)
        if not norm_pair or not self.is_client_session_active(norm_pair):
            return None, "inactive_session"
        if len(norm_user) != 6:
            return None, "invalid_code"
        dcode = self.device_by_user_code.get(norm_user)
        rec = self.device_records.get(dcode) if dcode else None
        if rec is None:
            return None, "invalid_or_expired_code"
        if now >= rec.expires_at:
            self._prune_device_records(now)
            return None, "expired_code"
        if rec.status != "pending":
            return None, "already_used"

        # Retire any prior device token for this pair_code so re-approvals isolate cleanly
        prev_hash = self.active_bridge_tokens.get(norm_pair)
        if prev_hash:
            self.revoked_token_hashes.add(prev_hash)
        device_token = self._mint_stateless_device_token(norm_pair)
        self.active_bridge_tokens[norm_pair] = _hash_token(device_token)
        rec.status = "approved"
        rec.session_pair_code = norm_pair
        rec.device_token = device_token
        return rec, "ok"

    def poll_device_code(self, device_code: str, now: float | None = None) -> tuple[dict[str, Any] | None, str, int]:
        ts = time.time() if now is None else now
        self._prune_device_records(ts)
        clean_code = (device_code or "").strip()
        rec = self.device_records.get(clean_code)
        if rec is None or ts >= rec.expires_at:
            if rec is not None:
                self.device_records.pop(clean_code, None)
                self.device_by_user_code.pop(rec.user_code_norm, None)
            return None, "expired_token", 400

        if rec.status == "denied":
            self.device_records.pop(clean_code, None)
            self.device_by_user_code.pop(rec.user_code_norm, None)
            return None, "access_denied", 400

        if rec.last_poll_at is not None and (ts - rec.last_poll_at) < (
            rec.interval - DEVICE_POLL_JITTER_GRACE_SECONDS
        ):
            rec.last_poll_at = ts
            return None, "slow_down", 400

        rec.last_poll_at = ts
        if rec.status == "pending":
            return None, "authorization_pending", 400

        if rec.status == "approved" and rec.device_token and rec.session_pair_code:
            # Consume immediately so device_code and user_code cannot be replayed
            self.device_records.pop(clean_code, None)
            self.device_by_user_code.pop(rec.user_code_norm, None)
            return (
                {
                    "status": "approved",
                    "device_token": rec.device_token,
                    "pair_code": rec.session_pair_code,
                },
                "approved",
                200,
            )
        return None, "expired_token", 400

    def _retire_bootstrap(self, bootstrap_id: str) -> None:
        self.pending_bootstraps.pop(bootstrap_id, None)
        if bootstrap_id not in self._retired_bootstrap_ids:
            self._retired_bootstrap_ids.append(bootstrap_id)

    def _prune_bootstraps(self, now: float | None = None) -> None:
        ts = time.time() if now is None else now
        for bid, entry in list(self.pending_bootstraps.items()):
            if entry.claimed or ts >= entry.expires_at:
                self._retire_bootstrap(bid)
        while len(self.pending_bootstraps) >= BOOTSTRAP_MAX_PENDING:
            oldest_id = next(iter(self.pending_bootstraps))
            self._retire_bootstrap(oldest_id)

    def _unique_pair_code(self) -> str:
        active_pending_codes = {e.pair_code for e in self.pending_bootstraps.values()}
        taken = set(self.bridges.keys()) | set(self.active_bridge_tokens.keys()) | active_pending_codes
        for _ in range(64):
            chars = "".join(secrets.choice(_PAIR_ALPHABET) for _ in range(6))
            candidate = f"{chars[:3]}-{chars[3:]}"
            if candidate not in taken:
                return candidate
        raise RuntimeError("Unable to allocate unique pair_code")

    def _mint_stateless_device_token(self, pair_code: str) -> str:
        secret = resolve_session_signing_secret()
        payload = {"p": normalize_pair_code(pair_code), "d": secrets.token_urlsafe(8)}
        payload_b64 = _b64u_encode(json.dumps(payload, separators=(",", ":")).encode("utf-8"))
        sig_b64 = _b64u_encode(
            hmac.new(secret, f"bridge:{payload_b64}".encode("ascii"), hashlib.sha256).digest()
        )
        return f"blt.{payload_b64}.{sig_b64}"

    def _verify_stateless_device_token(self, pair_code: str, token: str) -> bool:
        if not token.startswith("blt."):
            return False
        parts = token.split(".", 2)
        if len(parts) != 3:
            return False
        _, payload_b64, sig_b64 = parts
        try:
            secret = resolve_session_signing_secret()
            expected_sig = _b64u_encode(
                hmac.new(secret, f"bridge:{payload_b64}".encode("ascii"), hashlib.sha256).digest()
            )
            if not hmac.compare_digest(sig_b64, expected_sig):
                return False
            data = json.loads(_b64u_decode(payload_b64).decode("utf-8"))
            return normalize_pair_code(str(data.get("p") or "")) == normalize_pair_code(pair_code)
        except Exception:
            return False

    def create_bootstrap_session(self) -> BootstrapSession:
        now = time.time()
        self._prune_bootstraps(now)
        pair_code = self._unique_pair_code()
        expires_at = int(now) + BOOTSTRAP_TTL_SECONDS
        nonce = secrets.token_urlsafe(9)

        payload = {"p": pair_code, "e": expires_at, "n": nonce}
        payload_b64 = _b64u_encode(json.dumps(payload, separators=(",", ":")).encode("utf-8"))
        secret = resolve_session_signing_secret()
        sig_b64 = _b64u_encode(
            hmac.new(secret, payload_b64.encode("ascii"), hashlib.sha256).digest()
        )
        bootstrap_id = f"{payload_b64}.{sig_b64}"
        bridge_token = self._mint_stateless_device_token(pair_code)

        entry = BootstrapSession(
            bootstrap_id=bootstrap_id,
            pair_code=pair_code,
            bridge_token=bridge_token,
            created_at=now,
            expires_at=float(expires_at),
        )
        self.pending_bootstraps[bootstrap_id] = entry
        return entry

    def claim_bootstrap(self, bootstrap_id: str) -> tuple[BootstrapSession | None, int]:
        """Verify HMAC signature, expiry, and single-use nonce; works even across Render cold starts."""
        if not _BOOTSTRAP_ID_RE.match(bootstrap_id):
            return None, 400

        # Check legacy/test RAM overrides if manually mutated (e.g. expiry override in tests)
        ram_entry = self.pending_bootstraps.get(bootstrap_id)
        if ram_entry is not None and (ram_entry.claimed or time.time() >= ram_entry.expires_at):
            self._retire_bootstrap(bootstrap_id)
            return None, 410

        if "." not in bootstrap_id:
            if bootstrap_id in self._retired_bootstrap_ids:
                return None, 410
            return None, 404

        payload_b64, sig_b64 = bootstrap_id.split(".", 1)
        try:
            secret = resolve_session_signing_secret()
            expected_sig = _b64u_encode(
                hmac.new(secret, payload_b64.encode("ascii"), hashlib.sha256).digest()
            )
            if not hmac.compare_digest(sig_b64, expected_sig):
                return None, 404
            data = json.loads(_b64u_decode(payload_b64).decode("utf-8"))
            pair_code = normalize_pair_code(str(data.get("p") or ""))
            exp = float(data.get("e") or 0)
            nonce = str(data.get("n") or "")
        except Exception:
            return None, 400

        if not pair_code or not nonce:
            return None, 400
        if time.time() >= exp:
            self._retire_bootstrap(bootstrap_id)
            return None, 410
        if not self.nonce_store.consume_if_fresh(nonce, expires_at=exp):
            self._retire_bootstrap(bootstrap_id)
            return None, 410

        device_token = ram_entry.bridge_token if ram_entry else self._mint_stateless_device_token(pair_code)
        if ram_entry is not None:
            ram_entry.claimed = True
        self.active_bridge_tokens[pair_code] = _hash_token(device_token)
        self._retire_bootstrap(bootstrap_id)

        claimed = BootstrapSession(
            bootstrap_id=bootstrap_id,
            pair_code=pair_code,
            bridge_token=device_token,
            created_at=exp - BOOTSTRAP_TTL_SECONDS,
            expires_at=exp,
            claimed=True,
        )
        return claimed, 200

    def verify_bridge_auth(self, pair_code: str, provided_token: str) -> bool:
        """Accept admin BRIDGE_TOKEN, scoped device_token for matching pair_code, or bootstrap HMAC token."""
        norm = normalize_pair_code(pair_code)
        if not norm:
            return False
        token = provided_token.strip()
        if self.bridge_token and token and hmac.compare_digest(token, self.bridge_token):
            return True
        if token and _hash_token(token) in self.revoked_token_hashes:
            return False
        expected_hash = self.active_bridge_tokens.get(norm)
        if expected_hash is not None:
            if not token:
                return False
            return hmac.compare_digest(_hash_token(token), expected_hash)
        if token and self._verify_stateless_device_token(norm, token):
            return True
        # Reject any invalid/cross-code non-empty token even when admin BRIDGE_TOKEN is unset
        if token:
            return False
        pending_codes = {e.pair_code for e in self.pending_bootstraps.values()}
        if norm in pending_codes:
            return False
        return not bool(self.bridge_token)

    def is_connected(self, pair_code: str | None) -> bool:
        norm = normalize_pair_code(pair_code)
        return bool(norm and norm in self.bridges)

    def get_session(self, pair_code: str | None) -> BridgeSession | None:
        norm = normalize_pair_code(pair_code)
        return self._sessions.get(norm) if norm else None

    def add_status_listener(self, pair_code: str, cb: Any) -> None:
        norm = normalize_pair_code(pair_code)
        if not norm:
            return
        listeners = self._status_listeners.setdefault(norm, [])
        if cb not in listeners:
            listeners.append(cb)

    def remove_status_listener(self, pair_code: str, cb: Any) -> None:
        norm = normalize_pair_code(pair_code)
        if not norm:
            return
        listeners = self._status_listeners.get(norm, [])
        if cb in listeners:
            listeners.remove(cb)

    async def _notify_status(self, pair_code: str) -> None:
        norm = normalize_pair_code(pair_code)
        for cb in list(self._status_listeners.get(norm, [])):
            try:
                await cb(norm)
            except Exception:
                pass

    async def attach(self, pair_code: str, ws: WebSocket) -> BridgeSession:
        norm = normalize_pair_code(pair_code)
        old_session = self._sessions.get(norm)
        if old_session is not None and old_session.ws is not ws:
            for fut in list(old_session.pending.values()):
                if not fut.done():
                    fut.set_exception(RuntimeError("Replaced by a newer local bridge connection"))
            old_session.pending.clear()
            try:
                await old_session.ws.close(code=1000, reason="Replaced by new connection")
            except Exception:
                pass

        session = BridgeSession(pair_code=norm, ws=ws)
        self.bridges[norm] = ws
        self._sessions[norm] = session
        await self._notify_status(norm)
        return session

    async def detach(self, pair_code: str, ws: WebSocket) -> None:
        norm = normalize_pair_code(pair_code)
        if self.bridges.get(norm) is not ws:
            return
        self.bridges.pop(norm, None)
        session = self._sessions.pop(norm, None)
        if session is not None:
            for fut in list(session.pending.values()):
                if not fut.done():
                    fut.set_exception(RuntimeError(f"Laptop '{norm}' disconnected"))
            session.pending.clear()
        await self._notify_status(norm)

    def resolve_response(self, pair_code: str, exec_id: str, payload: dict[str, Any]) -> None:
        session = self.get_session(pair_code)
        if session is None:
            return
        fut = session.pending.pop(exec_id, None)
        if fut is not None and not fut.done():
            fut.set_result(payload)

    async def _send_bridge(self, session: BridgeSession, payload: dict[str, Any]) -> None:
        async with session.send_lock:
            await session.ws.send_text(json.dumps(payload))

    async def send_abort(self, pair_code: str | None, reason: str) -> None:
        session = self.get_session(pair_code)
        if session is None:
            return
        for fut in list(session.pending.values()):
            if not fut.done():
                fut.set_exception(OperationAbortedError(reason))
        session.pending.clear()
        try:
            await self._send_bridge(session, {"type": "BRIDGE_ABORT", "reason": reason})
        except Exception:
            pass

    async def send_abort_all(self, reason: str) -> None:
        for code in list(self._sessions.keys()):
            await self.send_abort(code, reason)

    async def get_foreground_context(self, pair_code: str | None) -> tuple[str, str]:
        session = self.get_session(pair_code)
        if session is None:
            return "", ""
        exec_id = f"fg-{uuid.uuid4().hex[:8]}"
        fut: asyncio.Future[dict[str, Any]] = asyncio.get_running_loop().create_future()
        session.pending[exec_id] = fut
        try:
            await self._send_bridge(session, {"type": "BRIDGE_GET_FOREGROUND", "exec_id": exec_id})
            resp = await asyncio.wait_for(fut, timeout=0.5)
            return str(resp.get("title") or ""), str(resp.get("process") or "")
        except Exception:
            session.pending.pop(exec_id, None)
            return "", ""

    async def execute_remote_step(
        self,
        pair_code: str | None,
        call: ToolCallRequest,
        *,
        interrupt_bus: InterruptBus,
        wait_for_window: str = "",
        timeout_s: float = 20.0,
    ) -> dict[str, Any]:
        norm = normalize_pair_code(pair_code)
        if not norm:
            raise RuntimeError(
                "No laptop paired yet. Enter your 6-character Pairing Code in the TelemetryBar first."
            )
        session = self.get_session(norm)
        if session is None:
            raise RuntimeError(
                f"Laptop '{norm}' is currently offline. Launch VoiceOS-Bridge on that laptop and retry."
            )

        exec_id = f"exec-{uuid.uuid4().hex[:10]}"
        fut: asyncio.Future[dict[str, Any]] = asyncio.get_running_loop().create_future()
        session.pending[exec_id] = fut

        def _on_abort(reason: str) -> None:
            if not fut.done():
                fut.set_exception(OperationAbortedError(reason))

        interrupt_bus.register_callback(_on_abort)
        try:
            await self._send_bridge(
                session,
                {
                    "type": "BRIDGE_EXECUTE_STEP",
                    "exec_id": exec_id,
                    "call": call.model_dump(),
                    "wait_for_window": wait_for_window,
                },
            )
            resp = await asyncio.wait_for(fut, timeout=timeout_s)
            if not resp.get("success", False):
                raise RuntimeError(str(resp.get("error") or "Remote execution failed"))
            return dict(resp.get("data") or {})
        finally:
            interrupt_bus.unregister_callback(_on_abort)
            session.pending.pop(exec_id, None)


class ClientLocalRelayBridge:
    """Routes step requests & aborts through the active browser tab when ws://127.0.0.1:8765 is connected."""

    def __init__(self, emit: EmitCallback) -> None:
        self.emit = emit
        self.connected: bool = False
        self.indexed_apps: int = 0
        self.client_platform: str = "win32"
        self.capabilities: dict[str, Any] = {}
        self.pending: dict[str, asyncio.Future[dict[str, Any]]] = {}

    def resolve_response(self, payload: dict[str, Any]) -> None:
        exec_id = str(payload.get("exec_id") or "")
        if not exec_id:
            return
        fut = self.pending.pop(exec_id, None)
        if fut is not None and not fut.done():
            fut.set_result(payload)

    def disconnect(self) -> None:
        self.connected = False
        for fut in list(self.pending.values()):
            if not fut.done():
                fut.set_exception(RuntimeError("Local loopback agent disconnected"))
        self.pending.clear()

    async def send_abort(self, reason: str) -> None:
        for fut in list(self.pending.values()):
            if not fut.done():
                fut.set_exception(OperationAbortedError(reason))
        self.pending.clear()
        if not self.connected:
            return
        try:
            await self.emit(
                OutboundMessage(
                    type=ServerMessageType.CLIENT_BRIDGE_REQUEST.value,
                    bridge_payload={"type": "BRIDGE_ABORT", "reason": reason},
                )
            )
        except Exception:
            pass

    async def get_foreground_context(self) -> tuple[str, str]:
        if not self.connected:
            return "", ""
        exec_id = f"lfg-{uuid.uuid4().hex[:8]}"
        fut: asyncio.Future[dict[str, Any]] = asyncio.get_running_loop().create_future()
        self.pending[exec_id] = fut
        try:
            await self.emit(
                OutboundMessage(
                    type=ServerMessageType.CLIENT_BRIDGE_REQUEST.value,
                    bridge_payload={"type": "BRIDGE_GET_FOREGROUND", "exec_id": exec_id},
                )
            )
            resp = await asyncio.wait_for(fut, timeout=0.6)
            return str(resp.get("title") or ""), str(resp.get("process") or "")
        except Exception:
            self.pending.pop(exec_id, None)
            return "", ""

    async def execute_remote_step(
        self,
        call: ToolCallRequest,
        *,
        interrupt_bus: InterruptBus,
        wait_for_window: str = "",
        timeout_s: float = 20.0,
    ) -> dict[str, Any]:
        if not self.connected:
            raise RuntimeError("Local loopback agent is not connected.")
        exec_id = f"lexec-{uuid.uuid4().hex[:10]}"
        fut: asyncio.Future[dict[str, Any]] = asyncio.get_running_loop().create_future()
        self.pending[exec_id] = fut

        def _on_abort(reason: str) -> None:
            if not fut.done():
                fut.set_exception(OperationAbortedError(reason))

        interrupt_bus.register_callback(_on_abort)
        try:
            await self.emit(
                OutboundMessage(
                    type=ServerMessageType.CLIENT_BRIDGE_REQUEST.value,
                    bridge_payload={
                        "type": "BRIDGE_EXECUTE_STEP",
                        "exec_id": exec_id,
                        "call": call.model_dump(),
                        "wait_for_window": wait_for_window,
                    },
                )
            )
            resp = await asyncio.wait_for(fut, timeout=timeout_s)
            if not resp.get("success", False):
                raise RuntimeError(str(resp.get("error") or "Local agent execution failed"))
            return dict(resp.get("data") or {})
        finally:
            interrupt_bus.unregister_callback(_on_abort)
            self.pending.pop(exec_id, None)


class CloudToolDispatcher:
    """Per-session multi-step dispatcher enforcing PermissionGate & routing to local_relay or bridges[pair_code]."""

    def __init__(
        self,
        interrupt_bus: InterruptBus,
        state_machine: AgentStateMachine,
        permission_gate: PermissionGate,
        bridge_hub: RemoteBridgeHub,
        pair_code: str = "",
        local_relay: ClientLocalRelayBridge | None = None,
        recent_context: RecentContext | None = None,
        active_tab_context: ActiveTabContext | None = None,
        app_tab_registry: AppTabRegistry | None = None,
    ) -> None:
        self.interrupt_bus = interrupt_bus
        self.state_machine = state_machine
        self.permission_gate = permission_gate
        self.bridge_hub = bridge_hub
        self.pair_code = normalize_pair_code(pair_code)
        self.local_relay = local_relay
        self.recent_context = recent_context or RecentContext()
        self.active_tab_context = active_tab_context or ActiveTabContext()
        self.app_tab_registry = app_tab_registry or AppTabRegistry()
        self._last_user_utterance: str = ""

    def set_last_user_utterance(self, text: str) -> None:
        self._last_user_utterance = str(text or "").strip()

    def set_pair_code(self, pair_code: str) -> str:
        self.pair_code = normalize_pair_code(pair_code)
        return self.pair_code

    def has_active_bridge(self) -> bool:
        if self.local_relay is not None and self.local_relay.connected:
            return True
        return bool(self.pair_code and self.bridge_hub.is_connected(self.pair_code))

    async def execute_sequence(
        self,
        goal: str,
        steps: list[TaskStep],
        *,
        emit: EmitCallback | None = None,
        workflow_id: str | None = None,
    ) -> list[ToolResult]:
        if not steps:
            return []

        wf_id = workflow_id or uuid.uuid4().hex[:10]
        total = len(steps)
        gen = self.interrupt_bus.generation

        if self.state_machine.mode != AgentMode.DICTATING:
            await self.state_machine.to_executing(command=goal)

        if emit is not None:
            await emit(
                OutboundMessage(
                    type=ServerMessageType.WORKFLOW_START.value,
                    workflow_id=wf_id,
                    goal=goal,
                    total_steps=total,
                    mode=AgentMode.EXECUTING,
                )
            )

        results: list[ToolResult] = []
        for idx, step in enumerate(steps, start=1):
            if self.interrupt_bus.is_aborted(gen):
                results.append(
                    ToolResult(
                        id=step.id or f"{wf_id}-{idx}",
                        name=step.tool,
                        success=False,
                        aborted=True,
                        message=f"Step {idx}/{total} aborted",
                        step_index=idx,
                        total_steps=total,
                        workflow_id=wf_id,
                    )
                )
                break

            call = ToolCallRequest(
                id=step.id or f"{wf_id}-{idx}",
                name=step.tool,
                args=dict(step.args),
                app_name=step.app_name,
                description=step.description,
            )
            barrier_hint = ""
            if idx < total and step.tool in {"launch_or_focus_app", "browser_task", "compose_email"}:
                next_step = steps[idx]
                barrier_hint = (
                    str(step.args.get("app_name") or step.args.get("site") or step.app_name or "").strip()
                    or str(next_step.app_name or next_step.args.get("app_name") or "").strip()
                )

            res = await self._execute_single_step(
                call,
                workflow_id=wf_id,
                goal=goal,
                step_index=idx,
                total_steps=total,
                wait_for_window=barrier_hint,
                emit=emit,
            )
            results.append(res)
            if res.aborted or res.denied or not res.success:
                break

        if emit is not None:
            all_ok = len(results) == total and all(r.success for r in results)
            await emit(
                OutboundMessage(
                    type=ServerMessageType.WORKFLOW_COMPLETE.value,
                    workflow_id=wf_id,
                    goal=goal,
                    total_steps=total,
                    detail="Workflow completed" if all_ok else "Workflow stopped",
                )
            )

        if (
            not self.interrupt_bus.is_aborted(gen)
            and self.state_machine.mode == AgentMode.EXECUTING
        ):
            await self.state_machine.to_listening("workflow_complete")

        return results

    async def _execute_single_step(
        self,
        call: ToolCallRequest,
        *,
        workflow_id: str,
        goal: str,
        step_index: int,
        total_steps: int,
        wait_for_window: str = "",
        emit: EmitCallback | None = None,
    ) -> ToolResult:
        t0 = time.perf_counter()
        gen = self.interrupt_bus.generation
        app_hint = call.app_name or str(call.args.get("app_name") or call.args.get("site") or "")
        local_active = self.local_relay is not None and self.local_relay.connected
        session = self.bridge_hub.get_session(self.pair_code) if self.pair_code else None
        active_caps = (
            self.local_relay.capabilities
            if local_active and self.local_relay is not None
            else (session.capabilities if session else None)
        )
        used_layer, _ = choose_execution_layer(call, active_caps)

        if emit is not None:
            await emit(
                OutboundMessage(
                    type=ServerMessageType.TOOL_CALL.value,
                    workflow_id=workflow_id,
                    goal=goal,
                    step_index=step_index,
                    total_steps=total_steps,
                    app_name=(
                        str(call.args["browser_name"])
                        if call.args.get("browser_name")
                        else (app_hint or None)
                    ),
                    tool_name=call.name,
                    tool_args=call.args,
                    args=call.args,
                    detail=call.description,
                    mode=AgentMode.EXECUTING,
                    layer=used_layer,
                )
            )

        with self.interrupt_bus.track_current_task():
            try:
                self.interrupt_bus.raise_if_aborted(gen)

                if self.local_relay is not None and self.local_relay.connected:
                    fg_title, _ = await self.local_relay.get_foreground_context()
                else:
                    fg_title, _ = await self.bridge_hub.get_foreground_context(self.pair_code)
                target_ctrl = str(
                    call.args.get("target_description")
                    or call.args.get("hotkey")
                    or call.args.get("shortcut")
                    or ""
                )
                approved, assessment = await self.permission_gate.verify_step(
                    tool_name=call.name,
                    args=call.args,
                    active_window_title=fg_title,
                    target_control_name=target_ctrl,
                    app_name=app_hint,
                    step_index=step_index,
                    total_steps=total_steps,
                    workflow_id=workflow_id,
                    emit=emit,
                )
                self.interrupt_bus.raise_if_aborted(gen)
                if not approved:
                    res = ToolResult(
                        id=call.id,
                        name=call.name,
                        success=False,
                        denied=True,
                        message=assessment.reason or f"Step {step_index} denied by user.",
                        duration_ms=(time.perf_counter() - t0) * 1000.0,
                        step_index=step_index,
                        total_steps=total_steps,
                        workflow_id=workflow_id,
                        layer=used_layer,
                        verified=False,
                    )
                elif self.local_relay is not None and self.local_relay.connected:
                    if call.name == "browser_task" and self._last_user_utterance and "raw_utterance" not in call.args:
                        call.args["raw_utterance"] = self._last_user_utterance
                    data = await self.local_relay.execute_remote_step(
                        call,
                        interrupt_bus=self.interrupt_bus,
                        wait_for_window=wait_for_window,
                    )
                    data_dict = data if isinstance(data, dict) else {}
                    explicit_status = str(data_dict.get("status") or "").strip().lower()
                    is_honest_failure = (
                        data_dict.get("ok") is False
                        or explicit_status in {"blocked", "not_found", "failed", "partial", "awaiting_confirmation", "unverified"}
                    )
                    step_msg = (
                        str(data_dict.get("detail") or data_dict.get("tab_action") or call.description or f"{call.name} completed")
                        if data_dict
                        else (call.description or f"{call.name} completed")
                    )
                    res = ToolResult(
                        id=call.id,
                        name=call.name,
                        success=not is_honest_failure,
                        message=step_msg,
                        data=data,
                        duration_ms=(time.perf_counter() - t0) * 1000.0,
                        step_index=step_index,
                        total_steps=total_steps,
                        workflow_id=workflow_id,
                        layer=used_layer,
                        verified=not is_honest_failure and bool(data_dict.get("verified", True)),
                    )
                elif self.pair_code and self.bridge_hub.is_connected(self.pair_code):
                    if call.name == "browser_task" and self._last_user_utterance and "raw_utterance" not in call.args:
                        call.args["raw_utterance"] = self._last_user_utterance
                    data = await self.bridge_hub.execute_remote_step(
                        self.pair_code,
                        call,
                        interrupt_bus=self.interrupt_bus,
                        wait_for_window=wait_for_window,
                    )
                    data_dict = data if isinstance(data, dict) else {}
                    explicit_status = str(data_dict.get("status") or "").strip().lower()
                    is_honest_failure = (
                        data_dict.get("ok") is False
                        or explicit_status in {"blocked", "not_found", "failed", "partial", "awaiting_confirmation", "unverified"}
                    )
                    step_msg = (
                        str(data_dict.get("detail") or data_dict.get("tab_action") or call.description or f"{call.name} completed")
                        if data_dict
                        else (call.description or f"{call.name} completed")
                    )
                    res = ToolResult(
                        id=call.id,
                        name=call.name,
                        success=not is_honest_failure,
                        message=step_msg,
                        data=data,
                        duration_ms=(time.perf_counter() - t0) * 1000.0,
                        step_index=step_index,
                        total_steps=total_steps,
                        workflow_id=workflow_id,
                        layer=used_layer,
                        verified=not is_honest_failure and bool(data_dict.get("verified", True)),
                    )
                else:
                    # Zero-Install Browser Fallback (Web Mode) when no desktop agent is paired
                    web_url = self._resolve_web_mode_url(call)
                    if web_url:
                        if emit is not None:
                            await emit(
                                OutboundMessage(
                                    type=ServerMessageType.CLIENT_WEB_ACTION.value,
                                    url=web_url,
                                    action_preview=call.description or f"Open {web_url}",
                                    detail=f"Opened in browser (Web Mode): {web_url}",
                                    workflow_id=workflow_id,
                                    step_index=step_index,
                                    total_steps=total_steps,
                                    layer="Browser DOM",
                                )
                            )
                        is_loop_web_only = call.name == "run_agent_loop"
                        res_msg = (
                            f"Opened search in browser (Web Mode): {web_url} — connect Desktop Agent to complete in-page steps."
                            if is_loop_web_only
                            else f"Opened in browser (Web Mode): {web_url}"
                        )
                        res = ToolResult(
                            id=call.id,
                            name=call.name,
                            success=not is_loop_web_only,
                            message=res_msg,
                            data={
                                "ok": not is_loop_web_only,
                                "status": "partial" if is_loop_web_only else "success",
                                "browser_or_app": "Browser",
                                "tab_decision": "opened_new",
                                "verified_url": web_url,
                                "mode": "web_mode",
                                "url": web_url,
                            },
                            duration_ms=(time.perf_counter() - t0) * 1000.0,
                            step_index=step_index,
                            total_steps=total_steps,
                            workflow_id=workflow_id,
                            layer="Browser DOM",
                            verified=not is_loop_web_only,
                        )
                    else:
                        target_label = app_hint or call.name
                        msg_err = (
                            f"Web Mode active: '{target_label}' requires the {APP_NAME} app "
                            f"(session {self.pair_code or 'unpaired'}). Connect your laptop for native OS & app control."
                        )
                        if emit is not None:
                            await emit(
                                OutboundMessage(
                                    type=ServerMessageType.TRANSCRIPT.value,
                                    speaker="assistant",
                                    text=msg_err,
                                    action_type="connect_desktop",
                                    action_label="Connect Desktop App",
                                )
                            )
                        raise RuntimeError(msg_err)
            except (OperationAbortedError, asyncio.CancelledError):
                res = ToolResult(
                    id=call.id,
                    name=call.name,
                    success=False,
                    aborted=True,
                    message=f"{call.name} aborted",
                    duration_ms=(time.perf_counter() - t0) * 1000.0,
                    step_index=step_index,
                    total_steps=total_steps,
                    workflow_id=workflow_id,
                    layer=used_layer,
                    verified=False,
                )
            except Exception as exc:
                res = ToolResult(
                    id=call.id,
                    name=call.name,
                    success=False,
                    message=str(exc),
                    duration_ms=(time.perf_counter() - t0) * 1000.0,
                    step_index=step_index,
                    total_steps=total_steps,
                    workflow_id=workflow_id,
                    layer=used_layer,
                    verified=False,
                )

        if res.success:
            d_ok = res.data if isinstance(res.data, dict) else {}
            if d_ok.get("tab_decision") == "closed":
                closed_dom = extract_domain(
                    str(d_ok.get("verified_url") or call.args.get("site") or call.args.get("url") or "")
                )
                if closed_dom:
                    self.app_tab_registry.remove_browser_tab(closed_dom)
                    if self.active_tab_context.last_domain == closed_dom:
                        self.active_tab_context.clear()
            else:
                fg_after = str(d_ok.get("verified_title") or d_ok.get("window_title") or d_ok.get("title") or "")
                self.recent_context.update_from_tool_result(
                    call.name,
                    call.args,
                    d_ok if d_ok else None,
                    window_title=fg_after,
                    app_hint=app_hint,
                )
                self.active_tab_context.update_from_tool_result(
                    call.name,
                    call.args,
                    d_ok if d_ok else None,
                    window_title=fg_after,
                    app_hint=app_hint,
                )
                if call.name in {"browser_task", "compose_email"}:
                    dom_val = extract_domain(
                        str(d_ok.get("verified_url") or d_ok.get("url") or call.args.get("site") or "")
                    )
                    if dom_val:
                        self.app_tab_registry.record_browser_tab(
                            dom_val,
                            browser_name=str(d_ok.get("browser_name") or d_ok.get("browser_or_app") or ""),
                            browser_process=str(d_ok.get("browser_process") or ""),
                            hwnd=d_ok.get("hwnd"),
                            tab_index=d_ok.get("tab_index"),
                            tab_title=str(d_ok.get("verified_title") or d_ok.get("tab_title") or ""),
                            last_url=str(d_ok.get("verified_url") or d_ok.get("url") or ""),
                            last_query=str(call.args.get("query") or ""),
                            cdp_target_id=str(d_ok.get("cdp_target_id") or ""),
                            opened_by_agent=(d_ok.get("tab_decision") == "opened_new")
                            if d_ok.get("tab_decision")
                            else None,
                        )
                elif call.name == "launch_or_focus_app" and d_ok.get("app"):
                    self.app_tab_registry.record_native_app(
                        str(d_ok.get("app") or app_hint),
                        exe=str(d_ok.get("exe") or ""),
                        hwnd=d_ok.get("hwnd"),
                        window_title=str(d_ok.get("window_title") or d_ok.get("verified_title") or ""),
                    )

        if emit is not None:
            await emit(
                OutboundMessage(
                    type=ServerMessageType.TOOL_RESULT.value,
                    workflow_id=workflow_id,
                    goal=goal,
                    step_index=step_index,
                    total_steps=total_steps,
                    app_name=(
                        str(res.data.get("browser_or_app") or res.data.get("browser_name"))
                        if isinstance(res.data, dict) and (res.data.get("browser_or_app") or res.data.get("browser_name"))
                        else (app_hint or None)
                    ),
                    tool_name=res.name,
                    result=res.model_dump(),
                    latency_ms=res.duration_ms,
                    detail=res.message,
                    layer=res.layer or used_layer,
                    verified=res.verified,
                )
            )
        return res

    def _resolve_web_mode_url(self, call: ToolCallRequest) -> str | None:
        """Resolve a browser-openable URL for Web Mode when no local bridge is online."""
        if call.name == "run_agent_loop":
            goal_str = str(call.args.get("goal") or "").strip()
            g_low = goal_str.lower()
            if any(tok in g_low for tok in ("flipkart", "flipcart", "fkrt.it")):
                from orchestrator.engine.agent_loop import extract_flipkart_query

                fk_q = extract_flipkart_query(goal_str)
                return build_navigation_url(site="flipkart", query=fk_q or goal_str)
            if "amazon" in g_low or "amzon" in g_low:
                return build_navigation_url(site="amazon", query=goal_str)
        if call.name == "browser_task":
            action = str(call.args.get("action") or "navigate").lower()
            if action in {"navigate", "search", "open_url"} or any(
                call.args.get(k) for k in ("url", "query", "site")
            ):
                return build_navigation_url(
                    url=call.args.get("url"),
                    query=call.args.get("query"),
                    site=call.args.get("site"),
                )
        if call.name == "compose_email":
            return build_gmail_compose_url(
                to=str(call.args.get("to") or ""),
                subject=str(call.args.get("subject") or ""),
                body=str(call.args.get("body") or ""),
            )
        return None

    async def execute_tool(
        self,
        call: ToolCallRequest,
        *,
        emit: EmitCallback | None = None,
    ) -> ToolResult:
        if call.name == "execute_task_sequence":
            parsed = ExecuteTaskSequenceParams.model_validate(call.args)
            step_results = await self.execute_sequence(
                goal=parsed.goal,
                steps=parsed.steps,
                emit=emit,
                workflow_id=call.id or None,
            )
            all_ok = len(step_results) == len(parsed.steps) and all(
                r.success and r.verified is not False for r in step_results
            )
            return ToolResult(
                id=call.id,
                name=call.name,
                success=all_ok,
                denied=any(r.denied for r in step_results),
                aborted=any(r.aborted for r in step_results),
                message=f"Workflow '{parsed.goal}' finished ({len(step_results)}/{len(parsed.steps)} steps).",
                data={"steps": [r.model_dump() for r in step_results]},
                duration_ms=sum(r.duration_ms for r in step_results),
            )

        wf_id = call.id or uuid.uuid4().hex[:10]
        return await self._execute_single_step(
            call,
            workflow_id=wf_id,
            goal=call.description or call.name,
            step_index=1,
            total_steps=1,
            emit=emit,
        )

    async def execute_chain(
        self,
        calls: list[ToolCallRequest],
        *,
        emit: EmitCallback | None = None,
        goal: str | None = None,
    ) -> list[ToolResult]:
        if not calls:
            return []
        if len(calls) == 1 and calls[0].name == "execute_task_sequence":
            return [await self.execute_tool(calls[0], emit=emit)]
        steps = [
            TaskStep(
                id=c.id or None,
                tool=c.name,
                args=c.args,
                app_name=c.app_name,
                description=c.description,
            )
            for c in calls
        ]
        return await self.execute_sequence(
            goal=goal or " -> ".join(c.name for c in calls),
            steps=steps,
            emit=emit,
        )


class CloudRuntime:
    """Shared multi-user registry holding BridgeHub, Settings, and FastPathRouter."""

    def __init__(self, settings: Settings | None = None) -> None:
        self.settings = settings or get_settings()
        self.bridge_hub = RemoteBridgeHub(
            bridge_token=os.environ.get("BRIDGE_TOKEN", ""),
        )
        self.fast_path_router = FastPathRouter()

    async def shutdown(self) -> None:
        await self.bridge_hub.send_abort_all("server_shutdown")


def create_cloud_app(settings: Settings | None = None) -> FastAPI:
    runtime = CloudRuntime(settings=settings)

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        logger.info("Multi-User Cloud Orchestrator started (Linux-safe mode)")
        try:
            yield
        finally:
            await runtime.shutdown()

    app = FastAPI(
        title="Voice Computer-Use Agent Cloud Server",
        lifespan=lifespan,
    )
    app.state.runtime = runtime
    app.add_middleware(
        CORSMiddleware,
        allow_origins=["*"],
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    @app.get("/health")
    async def health() -> dict[str, Any]:
        return {
            "status": "ok",
            "gemini_configured": bool(runtime.settings.effective_api_key),
            "active_bridges": len(runtime.bridge_hub.bridges),
            "local_bridge_connected": len(runtime.bridge_hub.bridges) > 0,
        }

    @app.post("/api/device/start")
    async def device_start(request: Request) -> JSONResponse:
        client_ip = resolve_client_ip(request)
        if not runtime.bridge_hub.device_start_limiter.record(client_ip):
            raise HTTPException(
                status_code=429,
                detail="Too many pairing requests from this IP. Please wait a minute and retry.",
            )
        rec = runtime.bridge_hub.create_device_authorization()
        api_base_url = resolve_api_base_url(request).rstrip("/")
        return JSONResponse(
            {
                "device_code": rec.device_code,
                "user_code": rec.user_code,
                "verification_uri": f"{api_base_url}/",
                "expires_in": DEVICE_CODE_TTL_SECONDS,
                "interval": rec.interval,
            }
        )

    @app.post("/api/device/approve")
    async def device_approve(request: Request) -> JSONResponse:
        client_ip = resolve_client_ip(request)
        try:
            body = await request.json()
        except Exception:
            raise HTTPException(status_code=400, detail="Invalid JSON payload.")

        raw_user_code = str(body.get("user_code") or "")
        raw_pair_code = str(body.get("pair_code") or "")
        norm_pair = normalize_pair_code(raw_pair_code)

        if runtime.bridge_hub.device_approve_ip_limiter.is_limited(client_ip) or (
            norm_pair and runtime.bridge_hub.device_approve_pair_limiter.is_limited(norm_pair)
        ):
            raise HTTPException(
                status_code=429,
                detail="Too many failed code attempts. Please wait a moment and try again.",
            )

        rec, status = runtime.bridge_hub.approve_device_code(raw_user_code, raw_pair_code)
        if rec is None:
            runtime.bridge_hub.device_approve_ip_limiter.record(client_ip)
            if norm_pair:
                runtime.bridge_hub.device_approve_pair_limiter.record(norm_pair)
            if status == "inactive_session":
                raise HTTPException(
                    status_code=400,
                    detail="Your browser session is not active yet. Wait for the session code or reload the tab.",
                )
            raise HTTPException(
                status_code=400,
                detail="Invalid, expired, or already used device code.",
            )

        return JSONResponse(
            {
                "status": "approved",
                "user_code": rec.user_code,
                "pair_code": rec.session_pair_code,
            }
        )

    @app.post("/api/device/poll")
    async def device_poll(request: Request) -> JSONResponse:
        try:
            body = await request.json()
        except Exception:
            return JSONResponse({"error": "expired_token"}, status_code=400)

        device_code = str(body.get("device_code") or "")
        payload, err_code, http_status = runtime.bridge_hub.poll_device_code(device_code)
        if payload is None:
            resp_body: dict[str, Any] = {"error": err_code}
            if err_code == "slow_down":
                resp_body["interval"] = DEVICE_POLL_INTERVAL_SECONDS + 5
            return JSONResponse(resp_body, status_code=http_status)

        ws_url = http_to_ws_bridge_url(resolve_api_base_url(request))
        return JSONResponse({**payload, "ws_url": ws_url})

    @app.post("/api/bootstrap-session")
    async def create_bootstrap_session(request: Request) -> JSONResponse:
        entry = runtime.bridge_hub.create_bootstrap_session()
        api_base_url = resolve_api_base_url(request)
        return JSONResponse(
            {
                "bootstrap_id": entry.bootstrap_id,
                "pair_code": entry.pair_code,
                "expires_in_seconds": BOOTSTRAP_TTL_SECONDS,
                "api_base_url": api_base_url,
            }
        )

    @app.post("/api/bootstrap-claim/{bootstrap_id}")
    async def claim_bootstrap_session(bootstrap_id: str, request: Request) -> JSONResponse:
        entry, status = runtime.bridge_hub.claim_bootstrap(bootstrap_id)
        if entry is None:
            detail = (
                "Invalid bootstrap_id format"
                if status == 400
                else "Bootstrap session expired or already claimed"
                if status == 410
                else "Unknown bootstrap_id"
            )
            raise HTTPException(status_code=status, detail=detail)
        api_base_url = resolve_api_base_url(request)
        return JSONResponse(
            {
                "cloud_ws_url": http_to_ws_bridge_url(api_base_url),
                "pair_code": entry.pair_code,
                "bridge_token": entry.bridge_token,
            }
        )

    _release_cache: dict[str, Any] = {"base": "", "checked_at": 0.0, "payload": None}

    @app.get("/api/release-status")
    async def release_status(refresh: str = "") -> JSONResponse:
        release_base = (
            os.environ.get("RELEASE_BASE_URL", "").strip() or DEFAULT_RELEASE_BASE_URL
        ).rstrip("/")
        force_refresh = refresh.strip().lower() in {"1", "true", "yes"}
        now = time.time()
        cached = _release_cache.get("payload")
        if (
            not force_refresh
            and cached is not None
            and _release_cache.get("base") == release_base
            and (now - float(_release_cache.get("checked_at") or 0.0)) < RELEASE_STATUS_CACHE_TTL_SECONDS
        ):
            return JSONResponse(cached)

        gh = _parse_github_owner_repo(release_base)
        if gh is not None:
            payload = await asyncio.to_thread(_fetch_github_release_status, gh[0], gh[1], release_base)
        else:
            windows_url = f"{release_base}/{APP_SLUG}-Setup-Windows.exe"
            macos_url = f"{release_base}/{APP_SLUG}-macOS-arm64.dmg"
            linux_appimage = f"{release_base}/{APP_SLUG}-Linux-x86_64.AppImage"
            linux_tar = f"{release_base}/{APP_SLUG}-Linux-x86_64.tar.gz"

            win_ok, mac_ok, lin_app_ok = await asyncio.gather(
                asyncio.to_thread(_check_non_github_asset, windows_url),
                asyncio.to_thread(_check_non_github_asset, macos_url),
                asyncio.to_thread(_check_non_github_asset, linux_appimage),
            )
            if lin_app_ok:
                lin_ok, linux_url = True, linux_appimage
            else:
                lin_tar_ok = await asyncio.to_thread(_check_non_github_asset, linux_tar)
                lin_ok = bool(lin_tar_ok)
                linux_url = linux_tar if lin_tar_ok else linux_appimage

            available = bool(win_ok or mac_ok or lin_ok)
            reason = "ok" if available else "missing_assets"
            payload = {
                "available": available,
                "status": reason,
                "reason": reason,
                "windows": {"url": windows_url, "available": bool(win_ok)},
                "macos": {"url": macos_url, "available": bool(mac_ok)},
                "linux": {"url": linux_url, "available": bool(lin_ok)},
            }

        _release_cache["base"] = release_base
        _release_cache["checked_at"] = now
        _release_cache["payload"] = payload
        return JSONResponse(payload)

    @app.get("/download/bridge.zip")
    async def download_bridge_zip() -> Response:
        zip_bytes = await asyncio.to_thread(build_bridge_zip_bytes)
        return Response(
            content=zip_bytes,
            media_type="application/zip",
            headers={
                "Content-Disposition": 'attachment; filename="bridge.zip"',
                "Cache-Control": "no-store",
            },
        )

    @app.get("/download/connect.cmd")
    async def download_connect_cmd(request: Request, bootstrap_id: str = "") -> Response:
        clean_bid = (bootstrap_id or "").strip()
        if not re.match(r"^[A-Za-z0-9._-]{16,512}$", clean_bid):
            raise HTTPException(status_code=400, detail="Invalid or missing bootstrap_id.")
        origin = resolve_api_base_url(request).rstrip("/")
        if not re.match(r"^https?://[A-Za-z0-9.:-]+$", origin):
            raise HTTPException(status_code=400, detail="Invalid origin header.")

        lines = [
            "@echo off",
            "setlocal",
            f'set "APPDIR=%LOCALAPPDATA%\\{APP_SLUG}"',
            "echo.",
            f"echo === {APP_NAME} 1-Click Connector ===",
            "python --version >nul 2>&1",
            "if errorlevel 1 (",
            "  echo [ERROR] Python 3.10+ was not found on PATH.",
            "  echo Install Python 3.13 automatically by running:",
            "  echo   winget install -e --id Python.Python.3.13",
            "  pause",
            "  exit /b 1",
            ")",
            'if not exist "%APPDIR%" mkdir "%APPDIR%"',
            f"echo [1/4] Downloading {APP_NAME} bridge...",
            f'curl.exe -fsSL "{origin}/download/bridge.zip" -o "%APPDIR%\\bridge.zip"',
            "if errorlevel 1 (",
            "  echo [ERROR] Failed to download bridge.zip.",
            "  pause",
            "  exit /b 1",
            ")",
            'tar -xf "%APPDIR%\\bridge.zip" -C "%APPDIR%"',
            "if errorlevel 1 (",
            "  echo [ERROR] Failed to extract bridge.zip.",
            "  pause",
            "  exit /b 1",
            ")",
            "echo [2/4] Installing Python dependencies...",
            'python -m pip install -r "%APPDIR%\\requirements-local.txt"',
            "if errorlevel 1 (",
            "  echo [ERROR] pip install failed.",
            "  pause",
            "  exit /b 1",
            ")",
            f"echo [3/4] Registering {APP_SLUG}:// protocol handler...",
            'python "%APPDIR%\\local_bridge.py" --register-protocol',
            "echo [4/4] Connecting your laptop cleanly...",
            f'python "%APPDIR%\\local_bridge.py" --bootstrap "{clean_bid}" --server "{origin}"',
        ]
        crlf_body = ("\r\n".join(lines) + "\r\n").encode("utf-8")
        return Response(
            content=crlf_body,
            media_type="text/plain; charset=utf-8",
            headers={
                "Content-Disposition": f'attachment; filename="{APP_SLUG}-Connect.cmd"',
                "Cache-Control": "no-store",
            },
        )

    @app.websocket("/ws/bridge")
    async def bridge_websocket(websocket: WebSocket) -> None:
        auth_header = (websocket.headers.get("authorization") or "").strip()
        bearer_token = auth_header[7:].strip() if auth_header.lower().startswith("bearer ") else ""
        query_token = websocket.query_params.get("token", "").strip()
        transport_token = bearer_token or query_token
        await websocket.accept()
        pair_code = ""
        authenticated = False
        try:
            while True:
                raw = await websocket.receive_text()
                data = json.loads(raw)
                msg_type = str(data.get("type") or "").upper()

                if msg_type == "BRIDGE_HELLO":
                    hello_token = str(data.get("token") or transport_token or "").strip()
                    candidate_code = normalize_pair_code(str(data.get("pair_code") or ""))
                    if not candidate_code:
                        await websocket.close(code=1008, reason="Missing pair_code in BRIDGE_HELLO")
                        return
                    if not runtime.bridge_hub.verify_bridge_auth(candidate_code, hello_token):
                        await websocket.close(code=1008, reason="Unauthorized bridge token")
                        return
                    pair_code = candidate_code
                    authenticated = True
                    session = await runtime.bridge_hub.attach(pair_code, websocket)
                    session.indexed_apps = int(data.get("indexed_apps") or 0)
                    session.client_platform = str(data.get("platform") or "win32")
                    caps = data.get("capabilities")
                    if isinstance(caps, dict):
                        session.capabilities = caps
                    await runtime.bridge_hub._notify_status(pair_code)
                    logger.info("Bridge attached for pair_code=%s (%d apps)", pair_code, session.indexed_apps)
                elif not authenticated:
                    await websocket.close(code=1008, reason="BRIDGE_HELLO required")
                    return
                elif msg_type in {"BRIDGE_STEP_RESULT", "BRIDGE_FOREGROUND"} and pair_code:
                    exec_id = str(data.get("exec_id") or "")
                    if exec_id:
                        runtime.bridge_hub.resolve_response(pair_code, exec_id, data)
        except WebSocketDisconnect:
            logger.info("Bridge disconnected for pair_code=%s", pair_code or "unpaired")
        finally:
            if pair_code:
                await runtime.bridge_hub.detach(pair_code, websocket)

    async def handle_client_ws(websocket: WebSocket) -> None:
        await websocket.accept()
        send_lock = asyncio.Lock()
        mic_session_active = False

        # Per-browser-session isolated brain & security context
        interrupt_bus = InterruptBus()
        state_machine = AgentStateMachine(AgentMode.IDLE)
        permission_gate = PermissionGate(
            interrupt_bus=interrupt_bus,
            state_machine=state_machine,
        )
        async def emit(message: OutboundMessage) -> None:
            async with send_lock:
                await websocket.send_text(message.model_dump_json())

        local_relay = ClientLocalRelayBridge(emit)
        recent_context = RecentContext()
        active_tab_context = ActiveTabContext()
        app_tab_registry = AppTabRegistry()
        dispatcher = CloudToolDispatcher(
            interrupt_bus=interrupt_bus,
            state_machine=state_machine,
            permission_gate=permission_gate,
            bridge_hub=runtime.bridge_hub,
            pair_code="",
            local_relay=local_relay,
            recent_context=recent_context,
            active_tab_context=active_tab_context,
            app_tab_registry=app_tab_registry,
        )

        async def emit_bridge_telemetry(code: str = "") -> None:
            if local_relay.connected:
                await emit(
                    OutboundMessage(
                        type=ServerMessageType.TELEMETRY.value,
                        telemetry={
                            "os_bridge": "local_connected",
                            "indexed_apps": local_relay.indexed_apps,
                            "pair_code": code or dispatcher.pair_code or "",
                            "capabilities": local_relay.capabilities or None,
                        },
                    )
                )
                return
            active_code = code or dispatcher.pair_code
            if not active_code:
                await emit(
                    OutboundMessage(
                        type=ServerMessageType.TELEMETRY.value,
                        telemetry={"os_bridge": "unpaired", "indexed_apps": 0, "pair_code": "", "capabilities": None},
                    )
                )
                return
            sess = runtime.bridge_hub.get_session(active_code)
            online = sess is not None
            await emit(
                OutboundMessage(
                    type=ServerMessageType.TELEMETRY.value,
                    telemetry={
                        "os_bridge": "connected" if online else "offline",
                        "indexed_apps": sess.indexed_apps if sess else 0,
                        "pair_code": active_code,
                        "capabilities": sess.capabilities if sess else None,
                    },
                )
            )

        async def on_state_change(_old: AgentMode, new_mode: AgentMode, reason: str | None) -> None:
            await emit(
                OutboundMessage(
                    type=ServerMessageType.STATE_CHANGE.value,
                    mode=new_mode,
                    detail=reason,
                )
            )

        async def on_bridge_status(updated_code: str) -> None:
            if updated_code == dispatcher.pair_code:
                await emit_bridge_telemetry(updated_code)

        state_machine.add_listener(on_state_change)

        def _build_session_context() -> str:
            parts: list[str] = []
            reg_summary = load_active_registry_summary(app_tab_registry)
            if reg_summary:
                parts.append(f"app_tab_registry=({reg_summary})")
            tab_summary = active_tab_context.format_summary()
            if tab_summary:
                parts.append(f"active_tab_context=({tab_summary})")
            rec_summary = recent_context.format_summary()
            if rec_summary:
                parts.append(rec_summary)
            return "; ".join(parts)

        gemini_client = GeminiLiveSessionManager(
            api_key=runtime.settings.effective_api_key,
            model=runtime.settings.gemini_live_model,
            text_model=runtime.settings.gemini_text_model,
            interrupt_bus=interrupt_bus,
            state_machine=state_machine,
            pipeline=dispatcher,  # type: ignore[arg-type]
            permission_gate=permission_gate,
            emit=emit,
            context_provider=_build_session_context,
        )

        async def handle_stop(reason: str) -> None:
            permission_gate.cancel_all(reason)
            if local_relay.connected:
                await local_relay.send_abort(reason)
            if dispatcher.pair_code:
                await runtime.bridge_hub.send_abort(dispatcher.pair_code, reason)
            latency_ms = await interrupt_bus.abort(reason)
            gemini_client.flush_outbound()
            await state_machine.to_stopped(reason)
            await emit(OutboundMessage(type=ServerMessageType.TTS_FLUSH.value))
            await emit(
                OutboundMessage(
                    type=ServerMessageType.ABORTED.value,
                    mode=AgentMode.STOPPED,
                    latency_ms=latency_ms,
                    detail=f"Aborted ({reason}) in {latency_ms:.2f} ms",
                )
            )
            interrupt_bus.reset()
            if mic_session_active:
                await state_machine.to_listening("reset_after_stop")
            else:
                await state_machine.to_idle("reset_after_stop")

        async def run_text_pipeline(raw_text_cmd: str) -> None:
            text = normalize_stt_text(raw_text_cmd)
            if not text:
                return
            dispatcher.set_last_user_utterance(raw_text_cmd)

            handled, approved = permission_gate.try_resolve_by_voice(text)
            if handled:
                await emit(
                    OutboundMessage(
                        type=ServerMessageType.TRANSCRIPT.value,
                        speaker="system",
                        text=f"Permission {'approved' if approved else 'denied'} via voice.",
                    )
                )
                return

            fast_match: FastPathMatch | None = runtime.fast_path_router.match(text)
            if fast_match is not None and fast_match.action == "stop":
                await handle_stop("transcript_stop")
                return

            if fast_match is not None:
                if not dispatcher.has_active_bridge():
                    await emit(
                        OutboundMessage(
                            type=ServerMessageType.TRANSCRIPT.value,
                            speaker="assistant",
                            text=(
                                f"Web Mode active: '{fast_match.raw_text}' requires the {APP_NAME} app."
                            ),
                            action_type="connect_desktop",
                            action_label="Connect Desktop App",
                        )
                    )
                    return

                interrupt_bus.reset()
                call = ToolCallRequest(
                    id=f"fp-{uuid.uuid4().hex[:8]}",
                    name="system_control" if fast_match.executor == "system" else "browser_task",
                    args={"action": fast_match.action, **fast_match.params},
                    app_name="System" if fast_match.executor == "system" else "Browser",
                    description=fast_match.raw_text,
                )

                async def _run_fast_path() -> None:
                    res = await dispatcher.execute_tool(call, emit=emit)
                    if res.success:
                        await emit(
                            OutboundMessage(
                                type=ServerMessageType.FAST_PATH_EXECUTED.value,
                                tool_name=fast_match.action,
                                result=res.model_dump(),
                                latency_ms=res.duration_ms,
                            )
                        )
                        await emit(
                            OutboundMessage(
                                type=ServerMessageType.TRANSCRIPT.value,
                                speaker="assistant",
                                text=f"Done: {fast_match.raw_text}.",
                            )
                        )

                interrupt_bus.register_task(asyncio.create_task(_run_fast_path()))
                return

            async def _run_gemini_or_fallback() -> None:
                handled_gemini, gemini_err = await gemini_client.process_text_turn(text)
                if handled_gemini:
                    if not interrupt_bus.is_aborted() and not state_machine.is_dictating:
                        if mic_session_active:
                            await state_machine.to_listening("turn_complete")
                        else:
                            await state_machine.to_idle("turn_complete")
                    return

                calls = fallback_plan_from_text(
                    text,
                    recent_context=recent_context,
                    active_tab_context=active_tab_context,
                )
                if calls:
                    results = await dispatcher.execute_chain(calls, emit=emit, goal=text)
                    if all(r.success for r in results):
                        await emit(
                            OutboundMessage(
                                type=ServerMessageType.TRANSCRIPT.value,
                                speaker="assistant",
                                text=f"Done: {text}.",
                            )
                        )
                    elif results and results[-1].message and f"requires the {APP_NAME}" not in results[-1].message:
                        await emit(
                            OutboundMessage(
                                type=ServerMessageType.TRANSCRIPT.value,
                                speaker="assistant",
                                text=results[-1].message,
                            )
                        )
                    if not interrupt_bus.is_aborted() and not state_machine.is_dictating:
                        if mic_session_active:
                            await state_machine.to_listening("fallback_complete")
                        else:
                            await state_machine.to_idle("fallback_complete")
                    return

                await emit(
                    OutboundMessage(
                        type=ServerMessageType.TRANSCRIPT.value,
                        speaker="assistant",
                        text=(
                            gemini_err
                            if gemini_err
                            else "Gemini API key is not configured. Click the Gemini Live badge to set it."
                        ),
                    )
                )

            interrupt_bus.register_task(asyncio.create_task(_run_gemini_or_fallback()))

        try:
            initial_gemini = "connected" if gemini_client.has_api_key else "offline_no_key"
            await emit(
                OutboundMessage(
                    type=ServerMessageType.STATE_CHANGE.value,
                    mode=state_machine.mode,
                    detail="Connected",
                )
            )
            await emit(
                OutboundMessage(
                    type=ServerMessageType.TELEMETRY.value,
                    telemetry={
                        "indexed_apps": 0,
                        "os_bridge": "unpaired",
                        "pair_code": "",
                        "gemini_live": initial_gemini,
                        "gemini_status": initial_gemini,
                    },
                )
            )
            await emit(
                OutboundMessage(
                    type=ServerMessageType.GUARDRAILS_STATE.value,
                    rules=permission_gate.get_custom_rules(),
                )
            )

            while True:
                raw_text = await websocket.receive_text()
                msg = InboundMessage.model_validate_json(raw_text)
                msg_type = msg.type.upper()

                if msg_type == ClientMessageType.PING.value:
                    await emit(OutboundMessage(type=ServerMessageType.PONG.value))
                    continue
                if msg_type == ClientMessageType.STOP.value:
                    await handle_stop(msg.reason or "ws_stop")
                    continue
                if msg_type == ClientMessageType.LOCAL_BRIDGE_STATUS.value:
                    was_connected = local_relay.connected
                    is_now = bool(msg.connected)
                    if is_now:
                        local_relay.connected = True
                        if msg.indexed_apps is not None:
                            local_relay.indexed_apps = int(msg.indexed_apps)
                        if msg.platform:
                            local_relay.client_platform = str(msg.platform)
                        if isinstance(msg.capabilities, dict):
                            local_relay.capabilities = dict(msg.capabilities)
                        if not was_connected:
                            await emit(
                                OutboundMessage(
                                    type=ServerMessageType.TRANSCRIPT.value,
                                    speaker="system",
                                    text=f"Local Agent connected directly on ws://127.0.0.1:8765 ({local_relay.indexed_apps} apps).",
                                )
                            )
                    else:
                        local_relay.disconnect()
                    await emit_bridge_telemetry()
                    continue
                if msg_type == ClientMessageType.LOCAL_BRIDGE_RESPONSE.value:
                    if isinstance(msg.bridge_payload, dict):
                        local_relay.resolve_response(msg.bridge_payload)
                    continue
                if msg_type == "PAIR_SESSION":
                    old_code = dispatcher.pair_code
                    if old_code:
                        runtime.bridge_hub.remove_status_listener(old_code, on_bridge_status)
                    new_code = dispatcher.set_pair_code(msg.pair_code or "")
                    if old_code and old_code != new_code:
                        runtime.bridge_hub.unregister_client_session(old_code)
                    if new_code and new_code != old_code:
                        runtime.bridge_hub.register_client_session(new_code)
                    if new_code:
                        runtime.bridge_hub.add_status_listener(new_code, on_bridge_status)
                    await emit_bridge_telemetry(new_code)
                    online = runtime.bridge_hub.is_connected(new_code)
                    if new_code:
                        await emit(
                            OutboundMessage(
                                type=ServerMessageType.TRANSCRIPT.value,
                                speaker="system",
                                text=(
                                    f"Connected to {APP_NAME} ({new_code})."
                                    if online
                                    else f"Web Mode ready (session {new_code}) — Voice & web actions are live; install {APP_NAME} for full OS control."
                                ),
                            )
                        )
                    continue
                if msg_type == "SET_API_KEY":
                    new_key = (msg.api_key or "").strip()
                    if not new_key:
                        await emit(OutboundMessage(type=ServerMessageType.ERROR.value, detail="API key cannot be empty."))
                        continue
                    persist_api_key(new_key)
                    runtime.settings = get_settings()
                    await gemini_client.set_api_key(new_key, restart_live=mic_session_active)
                    await emit(
                        OutboundMessage(
                            type=ServerMessageType.TRANSCRIPT.value,
                            speaker="system",
                            text="Gemini API key saved and hot-reloaded.",
                        )
                    )
                    continue
                if msg_type == "PERMISSION_RESPONSE":
                    permission_gate.resolve(
                        msg.request_id,
                        bool(msg.approved),
                        source="ui",
                        allow_for_session=bool(msg.allow_for_session),
                    )
                    continue
                if msg_type == "GUARDRAILS_UPDATE":
                    updated = permission_gate.set_custom_rules(msg.rules or [])
                    await emit(OutboundMessage(type=ServerMessageType.GUARDRAILS_STATE.value, rules=updated))
                    continue
                if msg_type == ClientMessageType.START_LISTENING.value:
                    mic_session_active = True
                    interrupt_bus.reset()
                    await state_machine.to_listening("client_start_listening")
                    await gemini_client.start()
                    continue
                if msg_type == ClientMessageType.STOP_LISTENING.value:
                    mic_session_active = False
                    await gemini_client.stop()
                    await state_machine.to_idle("client_stop_listening")
                    continue
                if msg_type == ClientMessageType.AUDIO_PCM.value and msg.pcm_b64:
                    if state_machine.mode == AgentMode.STOPPED:
                        interrupt_bus.reset()
                        await state_machine.to_listening("resume_on_audio")
                    await gemini_client.send_audio(base64.b64decode(msg.pcm_b64))
                    continue
                if msg_type == ClientMessageType.TEXT_COMMAND.value and msg.text:
                    await emit(
                        OutboundMessage(
                            type=ServerMessageType.TRANSCRIPT.value,
                            speaker="user",
                            text=msg.text,
                            is_final=True,
                        )
                    )
                    await run_text_pipeline(msg.text)
                    continue
                if msg_type in {
                    ClientMessageType.TRANSCRIPT_PARTIAL.value,
                    ClientMessageType.TRANSCRIPT_FINAL.value,
                } and msg.text:
                    is_final = msg_type == ClientMessageType.TRANSCRIPT_FINAL.value
                    if is_final:
                        await emit(
                            OutboundMessage(
                                type=ServerMessageType.TRANSCRIPT.value,
                                speaker="user",
                                text=msg.text,
                                is_final=True,
                            )
                        )
                        await run_text_pipeline(msg.text)
                    elif permission_gate.has_pending:
                        permission_gate.try_resolve_by_voice(msg.text)
                    else:
                        fm = runtime.fast_path_router.match(msg.text)
                        if fm is not None and fm.action == "stop":
                            await handle_stop("partial_stop")
        except WebSocketDisconnect:
            logger.info("Client WebSocket disconnected (pair_code=%s)", dispatcher.pair_code or "unpaired")
        finally:
            local_relay.disconnect()
            permission_gate.cancel_all("ws_disconnect")
            state_machine.remove_listener(on_state_change)
            if dispatcher.pair_code:
                runtime.bridge_hub.remove_status_listener(dispatcher.pair_code, on_bridge_status)
                runtime.bridge_hub.unregister_client_session(dispatcher.pair_code)
            await gemini_client.stop()

    @app.websocket("/ws/client")
    async def client_websocket_v2(websocket: WebSocket) -> None:
        await handle_client_ws(websocket)

    @app.websocket("/ws")
    async def client_websocket_compat(websocket: WebSocket) -> None:
        await handle_client_ws(websocket)

    client_dist = Path(__file__).resolve().parent.parent / "client" / "dist"
    if client_dist.is_dir():
        assets_dir = client_dist / "assets"
        if assets_dir.is_dir():
            app.mount("/assets", StaticFiles(directory=str(assets_dir)), name="assets")

        @app.get("/")
        async def serve_spa() -> FileResponse:
            return FileResponse(str(client_dist / "index.html"))

    from orchestrator.supervisor import Supervisor
    from orchestrator.supervisor.hud_routes import create_hud_router

    app.state.supervisor = Supervisor(log_startup=False)
    app.include_router(create_hud_router(app.state.supervisor))

    return app


app = create_cloud_app()


def main() -> None:
    port = int(os.environ.get("PORT", get_settings().orchestrator_port))
    logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")
    uvicorn.run("orchestrator.cloud_server:app", host="0.0.0.0", port=port)


if __name__ == "__main__":
    main()

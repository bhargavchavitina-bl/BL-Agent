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
import time
import uuid
import zipfile
from collections import deque
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import uvicorn
from fastapi import FastAPI, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles

from orchestrator.config import Settings, get_settings, persist_api_key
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
from orchestrator.core.interrupt_bus import InterruptBus, OperationAbortedError
from orchestrator.core.state_machine import AgentStateMachine
from orchestrator.security.permission_gate import EmitCallback, PermissionGate
from orchestrator.tools.dispatcher import ExecuteTaskSequenceParams
from orchestrator.voice.fast_path_router import FastPathRouter, fallback_plan_from_text
from orchestrator.voice.gemini_live_client import GeminiLiveSessionManager

logger = logging.getLogger(__name__)

_PAIR_CLEAN_RE = re.compile(r"[^A-Z0-9]")
_BOOTSTRAP_ID_RE = re.compile(r"^[A-Za-z0-9_-]{8,64}$")
_PAIR_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
BOOTSTRAP_TTL_SECONDS = 600
BOOTSTRAP_MAX_PENDING = 200
DEFAULT_PUBLIC_BASE_URL = "https://bl-agent.onrender.com"


def normalize_pair_code(raw: str | None) -> str:
    """Normalize pairing code to canonical XXX-XXX format when 6 chars."""
    cleaned = _PAIR_CLEAN_RE.sub("", (raw or "").strip().upper())
    if len(cleaned) == 6:
        return f"{cleaned[:3]}-{cleaned[3:]}"
    return cleaned


def _hash_token(raw_token: str) -> str:
    return hashlib.sha256(raw_token.encode("utf-8")).hexdigest()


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


def build_bootstrap_commands(api_base_url: str, bootstrap_id: str) -> dict[str, str]:
    base = api_base_url.rstrip("/")
    ps_cmd = f"irm {base}/c/{bootstrap_id} | iex"
    return {
        "windows_cmd_oneline": (
            f'powershell -NoProfile -ExecutionPolicy Bypass -Command "{ps_cmd}"'
        ),
        "windows_cmd_direct": (
            'if not exist "%LOCALAPPDATA%\\VoiceOS" mkdir "%LOCALAPPDATA%\\VoiceOS" && '
            f'curl.exe -fsSL {base}/download/bridge.zip -o "%LOCALAPPDATA%\\VoiceOS\\bridge.zip" && '
            'tar -xf "%LOCALAPPDATA%\\VoiceOS\\bridge.zip" -C "%LOCALAPPDATA%\\VoiceOS" && '
            'python -m pip install -q -r "%LOCALAPPDATA%\\VoiceOS\\requirements-local.txt" && '
            f'python "%LOCALAPPDATA%\\VoiceOS\\local_bridge.py" --bootstrap {bootstrap_id} --server {base}'
        ),
        "windows_cmd_reconnect": 'python "%LOCALAPPDATA%\\VoiceOS\\local_bridge.py"',
        "windows_powershell": ps_cmd,
        "windows_powershell_reconnect": 'python "$env:LOCALAPPDATA\\VoiceOS\\local_bridge.py"',
        "unix_oneline": f"curl -fsSL {base}/c/{bootstrap_id}.sh | sh",
        "unix_direct": (
            f"mkdir -p ~/.voiceos && curl -fsSL {base}/download/bridge.zip -o ~/.voiceos/bridge.zip && "
            "unzip -oq ~/.voiceos/bridge.zip -d ~/.voiceos && "
            "python3 -m pip install -q -r ~/.voiceos/requirements-local.txt && "
            f"python3 ~/.voiceos/local_bridge.py --bootstrap {bootstrap_id} --server {base}"
        ),
        "unix_reconnect": "python3 ~/.voiceos/local_bridge.py",
        "manual_cloned": f"python local_bridge.py --bootstrap {bootstrap_id} --server {base}",
    }


@dataclass
class BootstrapSession:
    bootstrap_id: str
    pair_code: str
    bridge_token: str
    created_at: float
    expires_at: float
    claimed: bool = False


@dataclass
class BridgeSession:
    pair_code: str
    ws: WebSocket
    send_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    pending: dict[str, asyncio.Future[dict[str, Any]]] = field(default_factory=dict)
    indexed_apps: int = 0
    client_platform: str = "win32"


class RemoteBridgeHub:
    """Multi-user registry mapping pair_code -> connected Windows local_bridge.py."""

    def __init__(self, bridge_token: str = "") -> None:
        self.bridge_token = bridge_token.strip()
        self.bridges: dict[str, WebSocket] = {}
        self._sessions: dict[str, BridgeSession] = {}
        self._status_listeners: dict[str, list[Any]] = {}
        self.pending_bootstraps: dict[str, BootstrapSession] = {}
        self._retired_bootstrap_ids: deque[str] = deque(maxlen=500)
        self.active_bridge_tokens: dict[str, str] = {}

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

    def create_bootstrap_session(self) -> BootstrapSession:
        now = time.time()
        self._prune_bootstraps(now)
        bootstrap_id = secrets.token_urlsafe(12)
        while bootstrap_id in self.pending_bootstraps or not _BOOTSTRAP_ID_RE.match(bootstrap_id):
            bootstrap_id = secrets.token_urlsafe(12)
        pair_code = self._unique_pair_code()
        bridge_token = secrets.token_urlsafe(32)
        entry = BootstrapSession(
            bootstrap_id=bootstrap_id,
            pair_code=pair_code,
            bridge_token=bridge_token,
            created_at=now,
            expires_at=now + BOOTSTRAP_TTL_SECONDS,
        )
        self.pending_bootstraps[bootstrap_id] = entry
        return entry

    def get_valid_bootstrap(self, bootstrap_id: str) -> tuple[BootstrapSession | None, int]:
        """Return (entry, 200) if active & unconsumed, else (None, 400|404|410)."""
        if not _BOOTSTRAP_ID_RE.match(bootstrap_id):
            return None, 400
        entry = self.pending_bootstraps.get(bootstrap_id)
        if entry is None:
            if bootstrap_id in self._retired_bootstrap_ids:
                return None, 410
            return None, 404
        if entry.claimed or time.time() >= entry.expires_at:
            self._retire_bootstrap(bootstrap_id)
            return None, 410
        return entry, 200

    def claim_bootstrap(self, bootstrap_id: str) -> tuple[BootstrapSession | None, int]:
        """Atomically consume a bootstrap session and register SHA-256 of its bridge_token."""
        entry, status = self.get_valid_bootstrap(bootstrap_id)
        if entry is None:
            return None, status
        entry.claimed = True
        self.active_bridge_tokens[entry.pair_code] = _hash_token(entry.bridge_token)
        self._retire_bootstrap(bootstrap_id)
        return entry, 200

    def verify_bridge_auth(self, pair_code: str, provided_token: str) -> bool:
        """Accept server admin BRIDGE_TOKEN OR claimed SHA-256 token matching pair_code."""
        norm = normalize_pair_code(pair_code)
        if not norm:
            return False
        token = provided_token.strip()
        if self.bridge_token and token and hmac.compare_digest(token, self.bridge_token):
            return True
        expected_hash = self.active_bridge_tokens.get(norm)
        if expected_hash is not None:
            if not token:
                return False
            return hmac.compare_digest(_hash_token(token), expected_hash)
        # Prevent cross-code token reuse even when server admin BRIDGE_TOKEN is unset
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


class CloudToolDispatcher:
    """Per-session multi-step dispatcher enforcing PermissionGate & routing strictly to bridges[pair_code]."""

    def __init__(
        self,
        interrupt_bus: InterruptBus,
        state_machine: AgentStateMachine,
        permission_gate: PermissionGate,
        bridge_hub: RemoteBridgeHub,
        pair_code: str = "",
    ) -> None:
        self.interrupt_bus = interrupt_bus
        self.state_machine = state_machine
        self.permission_gate = permission_gate
        self.bridge_hub = bridge_hub
        self.pair_code = normalize_pair_code(pair_code)

    def set_pair_code(self, pair_code: str) -> str:
        self.pair_code = normalize_pair_code(pair_code)
        return self.pair_code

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

        if emit is not None:
            await emit(
                OutboundMessage(
                    type=ServerMessageType.TOOL_CALL.value,
                    workflow_id=workflow_id,
                    goal=goal,
                    step_index=step_index,
                    total_steps=total_steps,
                    app_name=app_hint or None,
                    tool_name=call.name,
                    tool_args=call.args,
                    args=call.args,
                    detail=call.description,
                    mode=AgentMode.EXECUTING,
                )
            )

        with self.interrupt_bus.track_current_task():
            try:
                self.interrupt_bus.raise_if_aborted(gen)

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
                    )
                elif self.pair_code and self.bridge_hub.is_connected(self.pair_code):
                    data = await self.bridge_hub.execute_remote_step(
                        self.pair_code,
                        call,
                        interrupt_bus=self.interrupt_bus,
                        wait_for_window=wait_for_window,
                    )
                    res = ToolResult(
                        id=call.id,
                        name=call.name,
                        success=True,
                        message=call.description or f"{call.name} completed",
                        data=data,
                        duration_ms=(time.perf_counter() - t0) * 1000.0,
                        step_index=step_index,
                        total_steps=total_steps,
                        workflow_id=workflow_id,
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
                                )
                            )
                        res = ToolResult(
                            id=call.id,
                            name=call.name,
                            success=True,
                            message=f"Opened in browser (Web Mode): {web_url}",
                            data={"mode": "web_mode", "url": web_url},
                            duration_ms=(time.perf_counter() - t0) * 1000.0,
                            step_index=step_index,
                            total_steps=total_steps,
                            workflow_id=workflow_id,
                        )
                    else:
                        msg_err = (
                            f"Web Mode active: '{call.name}' requires the Desktop Agent. Click 'Connect This Laptop' above."
                            if not self.pair_code
                            else f"Paired laptop '{self.pair_code}' is offline. Click 'Connect This Laptop' or launch VoiceOS-Bridge."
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
                )

        if emit is not None:
            await emit(
                OutboundMessage(
                    type=ServerMessageType.TOOL_RESULT.value,
                    workflow_id=workflow_id,
                    goal=goal,
                    step_index=step_index,
                    total_steps=total_steps,
                    app_name=app_hint or None,
                    tool_name=res.name,
                    result=res.model_dump(),
                    latency_ms=res.duration_ms,
                    detail=res.message,
                )
            )
        return res

    def _resolve_web_mode_url(self, call: ToolCallRequest) -> str | None:
        """Resolve a browser-openable URL for Web Mode when no local bridge is online."""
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
            all_ok = len(step_results) == len(parsed.steps) and all(r.success for r in step_results)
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

    @app.get("/download/local_bridge.py", response_class=PlainTextResponse)
    async def download_local_bridge_script() -> PlainTextResponse:
        repo_root = Path(__file__).resolve().parent.parent
        bridge_path = repo_root / "local_bridge.py"
        if not bridge_path.is_file():
            return PlainTextResponse("# local_bridge.py not found", status_code=404)
        return PlainTextResponse(
            bridge_path.read_text(encoding="utf-8"),
            media_type="text/x-python; charset=utf-8",
            headers={"Content-Disposition": 'attachment; filename="local_bridge.py"'},
        )

    _zip_cache: dict[str, Any] = {"key": None, "bytes": b""}

    def _build_bridge_zip_bytes() -> bytes:
        repo_root = Path(__file__).resolve().parent.parent
        skip_parts = {
            "__pycache__",
            ".pytest_cache",
            ".venv",
            "dist",
            "build",
            "node_modules",
            ".git",
            "client",
            "tests",
        }
        skip_names = {".env", ".env.local", ".env.production", "credentials.json"}
        skip_suffixes = {".pyc", ".pyo", ".pem", ".key", ".sqlite", ".db"}

        files: list[tuple[str, Path]] = []
        for fname in ("local_bridge.py", "requirements-local.txt"):
            fpath = repo_root / fname
            if fpath.is_file():
                files.append((fname, fpath))

        orch_dir = repo_root / "orchestrator"
        if orch_dir.is_dir():
            for item in sorted(orch_dir.rglob("*.py")):
                if not item.is_file():
                    continue
                if any(p in skip_parts or p.endswith(".egg-info") or p.startswith(".env") for p in item.parts):
                    continue
                if item.name in skip_names or item.suffix in skip_suffixes:
                    continue
                rel = str(item.relative_to(repo_root)).replace("\\", "/")
                files.append((rel, item))

        cache_key = tuple(
            (rel, path.stat().st_mtime_ns, path.stat().st_size) for rel, path in files
        )
        if _zip_cache["key"] == cache_key and _zip_cache["bytes"]:
            return _zip_cache["bytes"]

        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            for rel, path in files:
                zf.write(path, arcname=rel)
        raw = buf.getvalue()
        _zip_cache["key"] = cache_key
        _zip_cache["bytes"] = raw
        return raw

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
                "commands": build_bootstrap_commands(api_base_url, entry.bootstrap_id),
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

    @app.get("/download/bridge.zip")
    async def download_bridge_bundle() -> StreamingResponse:
        payload = _build_bridge_zip_bytes()
        return StreamingResponse(
            io.BytesIO(payload),
            media_type="application/zip",
            headers={"Content-Disposition": 'attachment; filename="voiceos-bridge.zip"'},
        )

    @app.get("/c/{bootstrap_id}.sh", response_class=PlainTextResponse)
    async def bootstrap_shell_script(bootstrap_id: str, request: Request) -> PlainTextResponse:
        entry, status = runtime.bridge_hub.get_valid_bootstrap(bootstrap_id)
        if entry is None:
            raise HTTPException(
                status_code=status,
                detail="Invalid, expired, or already claimed bootstrap session",
            )
        api_base_url = resolve_api_base_url(request)
        sh_script = f"""#!/usr/bin/env sh
set -eu

if ! command -v python3 >/dev/null 2>&1 || ! python3 -c "import sys; sys.exit(0 if sys.version_info >= (3, 10) else 1)" >/dev/null 2>&1; then
  echo "Error: Python 3.10+ is required. Install Python 3.10 or newer and re-run." >&2
  exit 1
fi

DIR="$HOME/.voiceos"
mkdir -p "$DIR"
echo "Downloading VoiceOS local bridge..."
curl -fsSL "{api_base_url}/download/bridge.zip" -o "$DIR/bridge.zip"
unzip -oq "$DIR/bridge.zip" -d "$DIR"
python3 -m pip install -q -r "$DIR/requirements-local.txt"
echo "Connecting to Voice Command Center..."
exec python3 "$DIR/local_bridge.py" --bootstrap "{entry.bootstrap_id}" --server "{api_base_url}"
"""
        return PlainTextResponse(sh_script, media_type="text/plain; charset=utf-8")

    @app.get("/c/{bootstrap_id}", response_class=PlainTextResponse)
    async def bootstrap_powershell_script(bootstrap_id: str, request: Request) -> PlainTextResponse:
        entry, status = runtime.bridge_hub.get_valid_bootstrap(bootstrap_id)
        if entry is None:
            raise HTTPException(
                status_code=status,
                detail="Invalid, expired, or already claimed bootstrap session",
            )
        api_base_url = resolve_api_base_url(request)
        ps_script = f"""$ErrorActionPreference = "Stop"

$PyExe = $null
$PyPrefix = @()
if (Get-Command python -ErrorAction SilentlyContinue) {{
    & python -c "import sys; sys.exit(0 if sys.version_info >= (3, 10) else 1)" 2>$null
    if ($LASTEXITCODE -eq 0) {{ $PyExe = "python" }}
}}
if (-not $PyExe -and (Get-Command py -ErrorAction SilentlyContinue)) {{
    & py -3 -c "import sys; sys.exit(0 if sys.version_info >= (3, 10) else 1)" 2>$null
    if ($LASTEXITCODE -eq 0) {{
        $PyExe = "py"
        $PyPrefix = @("-3")
    }}
}}
if (-not $PyExe) {{
    Write-Host "Python 3.10+ is required. Install it from https://www.python.org/downloads/ (check 'Add python.exe to PATH') and re-run." -ForegroundColor Red
    exit 1
}}

$InstallDir = Join-Path $env:LOCALAPPDATA "VoiceOS"
$ZipPath = Join-Path $InstallDir "bridge.zip"
New-Item -ItemType Directory -Force -Path $InstallDir | Out-Null

Write-Host "Downloading VoiceOS local bridge from {api_base_url}..." -ForegroundColor Cyan
Invoke-WebRequest -Uri "{api_base_url}/download/bridge.zip" -OutFile $ZipPath -UseBasicParsing
Expand-Archive -Path $ZipPath -DestinationPath $InstallDir -Force

Write-Host "Installing dependencies..." -ForegroundColor Cyan
& $PyExe @PyPrefix -m pip install -q -r (Join-Path $InstallDir "requirements-local.txt")

Write-Host "Connecting your laptop (pair code: {entry.pair_code})..." -ForegroundColor Green
& $PyExe @PyPrefix (Join-Path $InstallDir "local_bridge.py") --bootstrap "{entry.bootstrap_id}" --server "{api_base_url}"
"""
        return PlainTextResponse(ps_script, media_type="text/plain; charset=utf-8")

    @app.get("/install.ps1", response_class=PlainTextResponse)
    async def install_powershell(request: Request, session: str = "") -> PlainTextResponse:
        base_http = resolve_api_base_url(request)
        cloud_ws = http_to_ws_bridge_url(base_http)
        clean_session = normalize_pair_code(session)
        session_arg = f' --session "{clean_session}"' if clean_session else ""

        ps_script = f"""$ErrorActionPreference = "Stop"
$InstallDir = Join-Path $env:LOCALAPPDATA "VoiceOS-Bridge"
$ZipPath = Join-Path $env:TEMP "voiceos-bridge.zip"
New-Item -ItemType Directory -Force -Path $InstallDir | Out-Null

Write-Host "[1/4] Downloading VoiceOS Desktop Agent from {base_http}..." -ForegroundColor Cyan
Invoke-WebRequest -Uri "{base_http}/download/bridge.zip" -OutFile $ZipPath -UseBasicParsing
Expand-Archive -Path $ZipPath -DestinationPath $InstallDir -Force
Remove-Item $ZipPath -Force -ErrorAction SilentlyContinue

Write-Host "[2/4] Setting up Python environment & local automation packages..." -ForegroundColor Cyan
$VenvDir = Join-Path $InstallDir ".venv"
$VenvPython = Join-Path $VenvDir "Scripts\\python.exe"
if (-not (Test-Path $VenvPython)) {{
    python -m venv $VenvDir
}}
& $VenvPython -m pip install --upgrade pip --quiet
& $VenvPython -m pip install -r (Join-Path $InstallDir "requirements-local.txt") --quiet

Write-Host "[3/4] Registering voiceos:// URL protocol handler..." -ForegroundColor Cyan
$RegBase = "HKCU:\\Software\\Classes\\voiceos"
New-Item -Path $RegBase -Force | Out-Null
Set-ItemProperty -Path $RegBase -Name "(Default)" -Value "URL:VoiceOS Bridge Protocol"
Set-ItemProperty -Path $RegBase -Name "URL Protocol" -Value ""
$CmdKey = "$RegBase\\shell\\open\\command"
New-Item -Path $CmdKey -Force | Out-Null
$BridgeScript = Join-Path $InstallDir "local_bridge.py"
Set-ItemProperty -Path $CmdKey -Name "(Default)" -Value "`"$VenvPython`" `"$BridgeScript`" --uri `"%1`""

Write-Host "[4/4] Starting VoiceOS Desktop Agent in background..." -ForegroundColor Green
$Args = "`"$BridgeScript`" --server `"{cloud_ws}`"{session_arg}"
Start-Process -FilePath $VenvPython -ArgumentList $Args -WorkingDirectory $InstallDir -WindowStyle Hidden
Write-Host "VoiceOS Desktop Agent is running and paired!" -ForegroundColor Green
"""
        return PlainTextResponse(ps_script, media_type="text/plain; charset=utf-8")

    @app.websocket("/ws/bridge")
    async def bridge_websocket(websocket: WebSocket) -> None:
        query_token = websocket.query_params.get("token", "").strip()
        await websocket.accept()
        pair_code = ""
        authenticated = False
        try:
            while True:
                raw = await websocket.receive_text()
                data = json.loads(raw)
                msg_type = str(data.get("type") or "").upper()

                if msg_type == "BRIDGE_HELLO":
                    hello_token = str(data.get("token") or query_token or "").strip()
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
        dispatcher = CloudToolDispatcher(
            interrupt_bus=interrupt_bus,
            state_machine=state_machine,
            permission_gate=permission_gate,
            bridge_hub=runtime.bridge_hub,
            pair_code="",
        )

        async def emit(message: OutboundMessage) -> None:
            async with send_lock:
                await websocket.send_text(message.model_dump_json())

        async def emit_bridge_telemetry(code: str = "") -> None:
            active_code = code or dispatcher.pair_code
            if not active_code:
                await emit(
                    OutboundMessage(
                        type=ServerMessageType.TELEMETRY.value,
                        telemetry={"os_bridge": "unpaired", "indexed_apps": 0, "pair_code": ""},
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

        gemini_client = GeminiLiveSessionManager(
            api_key=runtime.settings.effective_api_key,
            model=runtime.settings.gemini_live_model,
            text_model=runtime.settings.gemini_text_model,
            interrupt_bus=interrupt_bus,
            state_machine=state_machine,
            pipeline=dispatcher,  # type: ignore[arg-type]
            permission_gate=permission_gate,
            emit=emit,
        )

        async def handle_stop(reason: str) -> None:
            permission_gate.cancel_all(reason)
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
                if not dispatcher.pair_code or not runtime.bridge_hub.is_connected(dispatcher.pair_code):
                    await emit(
                        OutboundMessage(
                            type=ServerMessageType.TRANSCRIPT.value,
                            speaker="assistant",
                            text=(
                                f"Web Mode active: '{fast_match.raw_text}' requires the Desktop Agent. "
                                "Click 'Connect This Laptop' above for OS & hardware control."
                            ),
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

                calls = fallback_plan_from_text(text)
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
                    elif results and results[-1].message:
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
                            f"Gemini API error ({gemini_err})."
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
                if msg_type == "PAIR_SESSION":
                    if dispatcher.pair_code:
                        runtime.bridge_hub.remove_status_listener(dispatcher.pair_code, on_bridge_status)
                    new_code = dispatcher.set_pair_code(msg.pair_code or "")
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
                                    f"Paired with laptop {new_code} ({'online' if online else 'offline'})."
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
            permission_gate.cancel_all("ws_disconnect")
            state_machine.remove_listener(on_state_change)
            if dispatcher.pair_code:
                runtime.bridge_hub.remove_status_listener(dispatcher.pair_code, on_bridge_status)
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

    return app


app = create_cloud_app()


def main() -> None:
    port = int(os.environ.get("PORT", get_settings().orchestrator_port))
    logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")
    uvicorn.run("orchestrator.cloud_server:app", host="0.0.0.0", port=port)


if __name__ == "__main__":
    main()

"""Linux-compatible cloud orchestrator server for Render deployment.

Runs Gemini Live, FastPathRouter, and PermissionGate in the cloud while
forwarding OS/browser/UI actions over a reverse WebSocket to local_bridge.py.
Zero Windows-only modules are imported here.
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import os
import time
import uuid
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import uvicorn
from fastapi import FastAPI, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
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
    normalize_stt_text,
)
from orchestrator.core.interrupt_bus import InterruptBus, OperationAbortedError
from orchestrator.core.state_machine import AgentStateMachine
from orchestrator.security.permission_gate import EmitCallback, PermissionGate
from orchestrator.tools.dispatcher import ExecuteTaskSequenceParams
from orchestrator.voice.fast_path_router import FastPathRouter, fallback_plan_from_text
from orchestrator.voice.gemini_live_client import GeminiLiveSessionManager

logger = logging.getLogger(__name__)


class RemoteBridgeHub:
    """Manages the reverse WebSocket connection to the user's Windows local_bridge.py."""

    def __init__(self, interrupt_bus: InterruptBus, bridge_token: str = "") -> None:
        self.interrupt_bus = interrupt_bus
        self.bridge_token = bridge_token.strip()
        self._bridge_ws: WebSocket | None = None
        self._send_lock = asyncio.Lock()
        self._pending: dict[str, asyncio.Future[dict[str, Any]]] = {}
        self.indexed_apps: int = 0
        self.client_platform: str = "disconnected"
        self._listeners: list[Any] = []

    @property
    def is_connected(self) -> bool:
        return self._bridge_ws is not None

    def add_status_listener(self, cb: Any) -> None:
        if cb not in self._listeners:
            self._listeners.append(cb)

    def remove_status_listener(self, cb: Any) -> None:
        if cb in self._listeners:
            self._listeners.remove(cb)

    async def _notify_status(self) -> None:
        for cb in list(self._listeners):
            try:
                await cb()
            except Exception:
                pass

    async def attach(self, ws: WebSocket) -> None:
        self._bridge_ws = ws
        await self._notify_status()

    async def detach(self) -> None:
        self._bridge_ws = None
        self.client_platform = "disconnected"
        for fut in list(self._pending.values()):
            if not fut.done():
                fut.set_exception(RuntimeError("Local Windows bridge disconnected"))
        self._pending.clear()
        await self._notify_status()

    def resolve_response(self, exec_id: str, payload: dict[str, Any]) -> None:
        fut = self._pending.pop(exec_id, None)
        if fut is not None and not fut.done():
            fut.set_result(payload)

    async def _send_bridge(self, payload: dict[str, Any]) -> None:
        if self._bridge_ws is None:
            raise RuntimeError(
                "Local Windows bridge is not connected. Run `python local_bridge.py` on your Windows PC."
            )
        async with self._send_lock:
            await self._bridge_ws.send_text(json.dumps(payload))

    async def send_abort(self, reason: str) -> None:
        for fut in list(self._pending.values()):
            if not fut.done():
                fut.set_exception(OperationAbortedError(reason))
        self._pending.clear()
        if self._bridge_ws is not None:
            try:
                await self._send_bridge({"type": "BRIDGE_ABORT", "reason": reason})
            except Exception:
                pass

    async def get_foreground_context(self) -> tuple[str, str]:
        if self._bridge_ws is None:
            return "", ""
        exec_id = f"fg-{uuid.uuid4().hex[:8]}"
        fut: asyncio.Future[dict[str, Any]] = asyncio.get_running_loop().create_future()
        self._pending[exec_id] = fut
        try:
            await self._send_bridge({"type": "BRIDGE_GET_FOREGROUND", "exec_id": exec_id})
            resp = await asyncio.wait_for(fut, timeout=0.5)
            return str(resp.get("title") or ""), str(resp.get("process") or "")
        except Exception:
            self._pending.pop(exec_id, None)
            return "", ""

    async def execute_remote_step(
        self,
        call: ToolCallRequest,
        *,
        wait_for_window: str = "",
        timeout_s: float = 20.0,
    ) -> dict[str, Any]:
        if self._bridge_ws is None:
            raise RuntimeError(
                "Local Windows bridge is not connected. Run `python local_bridge.py --server <cloud_ws_url>` on your Windows PC."
            )
        exec_id = f"exec-{uuid.uuid4().hex[:10]}"
        fut: asyncio.Future[dict[str, Any]] = asyncio.get_running_loop().create_future()
        self._pending[exec_id] = fut

        def _on_abort(reason: str) -> None:
            if not fut.done():
                fut.set_exception(OperationAbortedError(reason))

        self.interrupt_bus.register_callback(_on_abort)
        try:
            await self._send_bridge(
                {
                    "type": "BRIDGE_EXECUTE_STEP",
                    "exec_id": exec_id,
                    "call": call.model_dump(),
                    "wait_for_window": wait_for_window,
                }
            )
            resp = await asyncio.wait_for(fut, timeout=timeout_s)
            if not resp.get("success", False):
                raise RuntimeError(str(resp.get("error") or "Remote execution failed"))
            return dict(resp.get("data") or {})
        finally:
            self.interrupt_bus.unregister_callback(_on_abort)
            self._pending.pop(exec_id, None)


class CloudToolDispatcher:
    """Cloud-side multi-step dispatcher enforcing PermissionGate and forwarding to RemoteBridgeHub."""

    def __init__(
        self,
        interrupt_bus: InterruptBus,
        state_machine: AgentStateMachine,
        permission_gate: PermissionGate,
        bridge_hub: RemoteBridgeHub,
    ) -> None:
        self.interrupt_bus = interrupt_bus
        self.state_machine = state_machine
        self.permission_gate = permission_gate
        self.bridge_hub = bridge_hub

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
                aborted = ToolResult(
                    id=step.id or f"{wf_id}-{idx}",
                    name=step.tool,
                    success=False,
                    aborted=True,
                    message=f"Step {idx}/{total} aborted",
                    step_index=idx,
                    total_steps=total,
                    workflow_id=wf_id,
                )
                results.append(aborted)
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
                fg_title, _ = await self.bridge_hub.get_foreground_context()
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
                else:
                    data = await self.bridge_hub.execute_remote_step(
                        call,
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
    """Linux-safe runtime holding Gemini Live, PermissionGate, FastPathRouter, and BridgeHub."""

    def __init__(self, settings: Settings | None = None) -> None:
        self.settings = settings or get_settings()
        self.interrupt_bus = InterruptBus()
        self.state_machine = AgentStateMachine(AgentMode.IDLE)
        self.permission_gate = PermissionGate(
            interrupt_bus=self.interrupt_bus,
            state_machine=self.state_machine,
        )
        self.bridge_hub = RemoteBridgeHub(
            interrupt_bus=self.interrupt_bus,
            bridge_token=os.environ.get("BRIDGE_TOKEN", ""),
        )
        self.dispatcher = CloudToolDispatcher(
            interrupt_bus=self.interrupt_bus,
            state_machine=self.state_machine,
            permission_gate=self.permission_gate,
            bridge_hub=self.bridge_hub,
        )
        self.fast_path_router = FastPathRouter()

    async def shutdown(self) -> None:
        self.permission_gate.cancel_all("server_shutdown")
        await self.bridge_hub.send_abort("server_shutdown")
        await self.interrupt_bus.abort("server_shutdown")


def create_cloud_app(settings: Settings | None = None) -> FastAPI:
    runtime = CloudRuntime(settings=settings)

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        logger.info("Cloud Orchestrator started (Linux-safe mode)")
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
            "mode": runtime.state_machine.mode.value,
            "gemini_configured": bool(runtime.settings.effective_api_key),
            "local_bridge_connected": runtime.bridge_hub.is_connected,
            "indexed_apps": runtime.bridge_hub.indexed_apps,
            "guardrails": runtime.permission_gate.get_custom_rules(),
        }

    @app.websocket("/ws/bridge")
    async def bridge_websocket(websocket: WebSocket) -> None:
        token = websocket.query_params.get("token", "")
        if runtime.bridge_hub.bridge_token and token != runtime.bridge_hub.bridge_token:
            await websocket.close(code=1008, reason="Unauthorized bridge token")
            return

        await websocket.accept()
        await runtime.bridge_hub.attach(websocket)
        try:
            while True:
                raw = await websocket.receive_text()
                data = json.loads(raw)
                msg_type = str(data.get("type") or "").upper()
                if msg_type == "BRIDGE_HELLO":
                    runtime.bridge_hub.indexed_apps = int(data.get("indexed_apps") or 0)
                    runtime.bridge_hub.client_platform = str(data.get("platform") or "win32")
                    await runtime.bridge_hub._notify_status()
                elif msg_type in {"BRIDGE_STEP_RESULT", "BRIDGE_FOREGROUND"}:
                    exec_id = str(data.get("exec_id") or "")
                    if exec_id:
                        runtime.bridge_hub.resolve_response(exec_id, data)
        except WebSocketDisconnect:
            logger.info("Local Windows bridge disconnected")
        finally:
            await runtime.bridge_hub.detach()

    @app.websocket("/ws")
    async def client_websocket(websocket: WebSocket) -> None:
        await websocket.accept()
        send_lock = asyncio.Lock()
        mic_session_active = False

        async def emit(message: OutboundMessage) -> None:
            async with send_lock:
                await websocket.send_text(message.model_dump_json())

        async def on_state_change(_old: AgentMode, new_mode: AgentMode, reason: str | None) -> None:
            await emit(
                OutboundMessage(
                    type=ServerMessageType.STATE_CHANGE.value,
                    mode=new_mode,
                    detail=reason,
                )
            )

        async def on_bridge_status() -> None:
            await emit(
                OutboundMessage(
                    type=ServerMessageType.TELEMETRY.value,
                    telemetry={
                        "os_bridge": "connected" if runtime.bridge_hub.is_connected else "awaiting_local_bridge",
                        "indexed_apps": runtime.bridge_hub.indexed_apps,
                    },
                )
            )

        runtime.state_machine.add_listener(on_state_change)
        runtime.bridge_hub.add_status_listener(on_bridge_status)

        gemini_client = GeminiLiveSessionManager(
            api_key=runtime.settings.effective_api_key,
            model=runtime.settings.gemini_live_model,
            text_model=runtime.settings.gemini_text_model,
            interrupt_bus=runtime.interrupt_bus,
            state_machine=runtime.state_machine,
            pipeline=runtime.dispatcher,  # type: ignore[arg-type]
            permission_gate=runtime.permission_gate,
            emit=emit,
        )

        async def handle_stop(reason: str) -> None:
            runtime.permission_gate.cancel_all(reason)
            await runtime.bridge_hub.send_abort(reason)
            latency_ms = await runtime.interrupt_bus.abort(reason)
            gemini_client.flush_outbound()
            await runtime.state_machine.to_stopped(reason)
            await emit(OutboundMessage(type=ServerMessageType.TTS_FLUSH.value))
            await emit(
                OutboundMessage(
                    type=ServerMessageType.ABORTED.value,
                    mode=AgentMode.STOPPED,
                    latency_ms=latency_ms,
                    detail=f"Aborted ({reason}) in {latency_ms:.2f} ms",
                )
            )
            runtime.interrupt_bus.reset()
            if mic_session_active:
                await runtime.state_machine.to_listening("reset_after_stop")
            else:
                await runtime.state_machine.to_idle("reset_after_stop")

        async def run_text_pipeline(raw_text_cmd: str) -> None:
            text = normalize_stt_text(raw_text_cmd)
            if not text:
                return

            handled, approved = runtime.permission_gate.try_resolve_by_voice(text)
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
                runtime.interrupt_bus.reset()
                call = ToolCallRequest(
                    id=f"fp-{uuid.uuid4().hex[:8]}",
                    name="system_control" if fast_match.executor == "system" else "browser_task",
                    args={"action": fast_match.action, **fast_match.params},
                    app_name="System" if fast_match.executor == "system" else "Browser",
                    description=fast_match.raw_text,
                )
                res = await runtime.dispatcher.execute_tool(call, emit=emit)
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
                    if not runtime.interrupt_bus.is_aborted() and not runtime.state_machine.is_dictating:
                        if mic_session_active:
                            await runtime.state_machine.to_listening("turn_complete")
                        else:
                            await runtime.state_machine.to_idle("turn_complete")
                    return

                calls = fallback_plan_from_text(text)
                if calls:
                    results = await runtime.dispatcher.execute_chain(calls, emit=emit, goal=text)
                    if all(r.success for r in results):
                        await emit(
                            OutboundMessage(
                                type=ServerMessageType.TRANSCRIPT.value,
                                speaker="assistant",
                                text=f"Done: {text}.",
                            )
                        )
                    if not runtime.interrupt_bus.is_aborted() and not runtime.state_machine.is_dictating:
                        if mic_session_active:
                            await runtime.state_machine.to_listening("fallback_complete")
                        else:
                            await runtime.state_machine.to_idle("fallback_complete")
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

            runtime.interrupt_bus.register_task(asyncio.create_task(_run_gemini_or_fallback()))

        try:
            initial_gemini = "connected" if gemini_client.has_api_key else "offline_no_key"
            await emit(
                OutboundMessage(
                    type=ServerMessageType.STATE_CHANGE.value,
                    mode=runtime.state_machine.mode,
                    detail="Connected",
                )
            )
            await emit(
                OutboundMessage(
                    type=ServerMessageType.TELEMETRY.value,
                    telemetry={
                        "indexed_apps": runtime.bridge_hub.indexed_apps,
                        "os_bridge": "connected" if runtime.bridge_hub.is_connected else "awaiting_local_bridge",
                        "gemini_live": initial_gemini,
                        "gemini_status": initial_gemini,
                    },
                )
            )
            await emit(
                OutboundMessage(
                    type=ServerMessageType.GUARDRAILS_STATE.value,
                    rules=runtime.permission_gate.get_custom_rules(),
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
                    runtime.permission_gate.resolve(
                        msg.request_id,
                        bool(msg.approved),
                        source="ui",
                        allow_for_session=bool(msg.allow_for_session),
                    )
                    continue
                if msg_type == "GUARDRAILS_UPDATE":
                    updated = runtime.permission_gate.set_custom_rules(msg.rules or [])
                    await emit(OutboundMessage(type=ServerMessageType.GUARDRAILS_STATE.value, rules=updated))
                    continue
                if msg_type == ClientMessageType.START_LISTENING.value:
                    mic_session_active = True
                    runtime.interrupt_bus.reset()
                    await runtime.state_machine.to_listening("client_start_listening")
                    await gemini_client.start()
                    continue
                if msg_type == ClientMessageType.STOP_LISTENING.value:
                    mic_session_active = False
                    await gemini_client.stop()
                    await runtime.state_machine.to_idle("client_stop_listening")
                    continue
                if msg_type == ClientMessageType.AUDIO_PCM.value and msg.pcm_b64:
                    if runtime.state_machine.mode == AgentMode.STOPPED:
                        runtime.interrupt_bus.reset()
                        await runtime.state_machine.to_listening("resume_on_audio")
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
                    elif runtime.permission_gate.has_pending:
                        runtime.permission_gate.try_resolve_by_voice(msg.text)
                    else:
                        fm = runtime.fast_path_router.match(msg.text)
                        if fm is not None and fm.action == "stop":
                            await handle_stop("partial_stop")
        except WebSocketDisconnect:
            logger.info("Client WebSocket disconnected")
        finally:
            runtime.permission_gate.cancel_all("ws_disconnect")
            runtime.state_machine.remove_listener(on_state_change)
            runtime.bridge_hub.remove_status_listener(on_bridge_status)
            await gemini_client.stop()

    # Serve built Vite client if present (single-service Render deployment)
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

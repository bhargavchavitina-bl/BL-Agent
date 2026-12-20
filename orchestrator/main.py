"""FastAPI/WebSocket server wiring audio, Gemini Live, Permission Gate, and ToolDispatcher."""

from __future__ import annotations

import asyncio
import base64
import logging
from contextlib import asynccontextmanager
from typing import Any

import uvicorn
from fastapi import FastAPI, WebSocket, WebSocketDisconnect

from orchestrator.config import Settings, get_settings, persist_api_key
from orchestrator.core.app_indexer import AppIndexer
from orchestrator.core.event_types import (
    AgentMode,
    ClientMessageType,
    InboundMessage,
    OutboundMessage,
    ServerMessageType,
)
from orchestrator.core.interrupt_bus import InterruptBus
from orchestrator.core.state_machine import AgentStateMachine
from orchestrator.core.workflow_memory import RecentContext
from orchestrator.executors.universal_executor import UniversalExecutor, normalize_stt_text
from orchestrator.security.permission_gate import PermissionGate
from orchestrator.skills.daily_tasks import load_active_registry_summary
from orchestrator.tools.dispatcher import ToolDispatcher
from orchestrator.voice.fast_path_router import FastPathRouter, fallback_plan_from_text
from orchestrator.voice.gemini_live_client import GeminiLiveSessionManager

logger = logging.getLogger(__name__)


class OrchestratorRuntime:
    """Wires together all orchestrator subsystems cleanly."""

    def __init__(self, settings: Settings | None = None) -> None:
        self.settings = settings or get_settings()
        self.interrupt_bus = InterruptBus()
        self.state_machine = AgentStateMachine(AgentMode.IDLE)
        self.app_indexer = AppIndexer(
            extra_dirs=self.settings.extra_app_dir_paths,
            match_threshold=self.settings.app_match_threshold,
        )
        self.permission_gate = PermissionGate(
            interrupt_bus=self.interrupt_bus,
            state_machine=self.state_machine,
        )
        self.executor = UniversalExecutor(
            interrupt_bus=self.interrupt_bus,
            state_machine=self.state_machine,
            app_indexer=self.app_indexer,
            permission_gate=self.permission_gate,
            cdp_endpoint=self.settings.cdp_endpoint,
            typing_chunk_size=self.settings.typing_chunk_size,
            typing_interval_ms=self.settings.typing_interval_ms,
        )
        self.pipeline = ToolDispatcher(
            interrupt_bus=self.interrupt_bus,
            state_machine=self.state_machine,
            executor=self.executor,
        )
        self.fast_path_router = FastPathRouter()

    async def startup(self, include_system_scan: bool = True) -> None:
        count = await self.app_indexer.build_index(include_system_scan=include_system_scan)
        logger.info("Orchestrator ready (%d indexed apps)", count)

    async def shutdown(self) -> None:
        self.permission_gate.cancel_all("server_shutdown")
        await self.interrupt_bus.abort("server_shutdown")
        await self.executor.close()


def create_app(settings: Settings | None = None) -> FastAPI:
    runtime = OrchestratorRuntime(settings=settings)

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        await runtime.startup()
        try:
            yield
        finally:
            await runtime.shutdown()

    app = FastAPI(title="Voice Computer-Use Agent Orchestrator", lifespan=lifespan)
    app.state.runtime = runtime

    @app.get("/health")
    async def health() -> dict[str, Any]:
        return {
            "status": "ok",
            "mode": runtime.state_machine.mode.value,
            "indexed_apps": runtime.app_indexer.count,
            "gemini_configured": bool(runtime.settings.effective_api_key),
            "guardrails": runtime.permission_gate.get_custom_rules(),
        }

    @app.websocket("/ws")
    async def websocket_endpoint(websocket: WebSocket) -> None:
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

        runtime.state_machine.add_listener(on_state_change)
        recent_context = RecentContext()
        active_tab_context = runtime.executor.active_tab_context

        def _build_local_context() -> str:
            parts: list[str] = []
            reg_summary = load_active_registry_summary(runtime.executor.app_tab_registry)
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
            interrupt_bus=runtime.interrupt_bus,
            state_machine=runtime.state_machine,
            pipeline=runtime.pipeline,
            permission_gate=runtime.permission_gate,
            emit=emit,
            context_provider=_build_local_context,
        )

        async def handle_stop(reason: str) -> None:
            runtime.permission_gate.cancel_all(reason)
            latency_ms = await runtime.interrupt_bus.abort(reason)
            gemini_client.flush_outbound()
            runtime.executor.reset_dictation_buffer()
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
            runtime.pipeline.set_last_user_utterance(raw_text_cmd)

            # 1. Pending permission confirmation by voice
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

            # 2. Fast-path sub-10ms local router
            fast_match = runtime.fast_path_router.match(text)
            if fast_match is not None and fast_match.action == "stop":
                await handle_stop("transcript_stop")
                return

            # 3. Live dictation mode
            if runtime.state_machine.is_dictating:
                await runtime.executor.stream_dictation(text, is_final=True)
                return

            if fast_match is not None:
                runtime.interrupt_bus.reset()
                await runtime.state_machine.to_executing(fast_match.raw_text)
                try:
                    res = await runtime.fast_path_router.execute_match(
                        fast_match,
                        runtime.executor,
                        emit=emit,
                    )
                    await emit(
                        OutboundMessage(
                            type=ServerMessageType.FAST_PATH_EXECUTED.value,
                            tool_name=fast_match.action,
                            result=res,
                            latency_ms=res.get("latency_ms"),
                        )
                    )
                    await emit(
                        OutboundMessage(
                            type=ServerMessageType.TRANSCRIPT.value,
                            speaker="assistant",
                            text=f"Done: {fast_match.raw_text}.",
                        )
                    )
                except Exception as exc:
                    await emit(
                        OutboundMessage(
                            type=ServerMessageType.ERROR.value,
                            detail=str(exc),
                        )
                    )
                finally:
                    if not runtime.interrupt_bus.is_aborted():
                        if mic_session_active:
                            await runtime.state_machine.to_listening("fast_path_complete")
                        else:
                            await runtime.state_machine.to_idle("fast_path_complete")
                return

            # 4. Route through Gemini (active Live session OR v1beta tool+chat loop)
            async def _run_gemini_or_fallback() -> None:
                handled_gemini, gemini_err = await gemini_client.process_text_turn(text)
                if handled_gemini:
                    if not runtime.interrupt_bus.is_aborted() and not runtime.state_machine.is_dictating:
                        if mic_session_active:
                            await runtime.state_machine.to_listening("turn_complete")
                        else:
                            await runtime.state_machine.to_idle("turn_complete")
                    return

                calls = fallback_plan_from_text(
                    text,
                    recent_context=recent_context,
                    active_tab_context=active_tab_context,
                )
                if calls:
                    results = await runtime.pipeline.execute_chain(calls, emit=emit, goal=text)
                    for req_item, res_item in zip(calls, results):
                        if res_item.success:
                            if req_item.name == "execute_task_sequence":
                                for st in req_item.args.get("steps") or []:
                                    if isinstance(st, dict):
                                        recent_context.update_from_tool_result(
                                            str(st.get("tool") or ""),
                                            st.get("args") if isinstance(st.get("args"), dict) else {},
                                            res_item.data if isinstance(res_item.data, dict) else None,
                                            app_hint=str(st.get("app_name") or ""),
                                        )
                            else:
                                recent_context.update_from_tool_result(
                                    req_item.name,
                                    req_item.args,
                                    res_item.data if isinstance(res_item.data, dict) else None,
                                    app_hint=req_item.app_name or "",
                                )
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

                if gemini_err:
                    await emit(
                        OutboundMessage(
                            type=ServerMessageType.TRANSCRIPT.value,
                            speaker="assistant",
                            text=gemini_err,
                        )
                    )
                else:
                    await emit(
                        OutboundMessage(
                            type=ServerMessageType.TRANSCRIPT.value,
                            speaker="assistant",
                            text="Gemini API key is not configured. Click the Gemini Live badge above to set your key for conversational replies and general tasks.",
                        )
                    )

            runtime.interrupt_bus.register_task(asyncio.create_task(_run_gemini_or_fallback()))

        try:
            initial_gemini_status = "connected" if gemini_client.has_api_key else "offline_no_key"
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
                        "indexed_apps": runtime.app_indexer.count,
                        "os_bridge": "ready",
                        "gemini_live": initial_gemini_status,
                        "gemini_status": initial_gemini_status,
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
                        await emit(
                            OutboundMessage(
                                type=ServerMessageType.ERROR.value,
                                detail="API key cannot be empty.",
                            )
                        )
                        continue
                    persist_api_key(new_key)
                    runtime.settings = get_settings()
                    await gemini_client.set_api_key(new_key, restart_live=mic_session_active)
                    await emit(
                        OutboundMessage(
                            type=ServerMessageType.TRANSCRIPT.value,
                            speaker="system",
                            text="Gemini API key saved to .env and hot-reloaded.",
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
                    await emit(
                        OutboundMessage(
                            type=ServerMessageType.GUARDRAILS_STATE.value,
                            rules=updated,
                        )
                    )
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
                    pcm_bytes = base64.b64decode(msg.pcm_b64)
                    await gemini_client.send_audio(pcm_bytes)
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
                    else:
                        if runtime.permission_gate.has_pending:
                            runtime.permission_gate.try_resolve_by_voice(msg.text)
                        else:
                            fm = runtime.fast_path_router.match(msg.text)
                            if fm is not None and fm.action == "stop":
                                await handle_stop("partial_stop")
                            elif runtime.state_machine.is_dictating:
                                await runtime.executor.stream_dictation(msg.text, is_final=False)

        except WebSocketDisconnect:
            logger.info("Client WebSocket disconnected")
        finally:
            runtime.permission_gate.cancel_all("ws_disconnect")
            runtime.state_machine.remove_listener(on_state_change)
            await gemini_client.stop()

    return app


app = create_app()


def main() -> None:
    settings = get_settings()
    logging.basicConfig(
        level=getattr(logging, settings.log_level.upper(), logging.INFO),
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )
    uvicorn.run(
        "orchestrator.main:app",
        host=settings.orchestrator_host,
        port=settings.orchestrator_port,
        log_level=settings.log_level.lower(),
    )


if __name__ == "__main__":
    main()

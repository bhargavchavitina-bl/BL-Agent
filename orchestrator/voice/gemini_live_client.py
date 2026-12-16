"""Stateful Gemini Live bidirectional session & text-turn tool/conversational manager."""

from __future__ import annotations

import asyncio
import base64
import logging
from typing import Any, Awaitable, Callable

from orchestrator.core.event_types import (
    AgentMode,
    OutboundMessage,
    ServerMessageType,
    ToolCallRequest,
    ToolResult,
)
from orchestrator.core.interrupt_bus import InterruptBus
from orchestrator.core.state_machine import AgentStateMachine
from orchestrator.security.permission_gate import PermissionGate
from orchestrator.tools.dispatcher import ToolDispatcher
from orchestrator.tools.registry import build_gemini_tools

logger = logging.getLogger(__name__)

SYSTEM_INSTRUCTION = """You are a low-latency, full-duplex Windows computer-use voice assistant.
Execute the user's spoken or typed requests using the composable tools provided, OR answer general knowledge / coding / conversational questions directly and concisely.

Available tools:
- execute_task_sequence(goal, steps): Use this for ANY multi-step request (2+ actions across apps/browser/files/system). Each step has {tool, args, app_name, description}.
- system_control: volume, mute, media playback, brightness, window management, lock screen, screenshots, settings.
- launch_or_focus_app: focus an existing desktop window or launch any installed Windows app or URI handler.
- browser_task: open websites, search YouTube/Google/GitHub/Gmail, play_first_video, switch/close tabs, scroll, or click page controls.
- app_ui_action: inspect native Windows UI Automation controls by Name/AutomationId, click controls, trigger hotkeys (ctrl+`, ctrl+enter, ctrl+c), or type chunked text.
- file_task: open Downloads/Documents/Desktop/paths in File Explorer, create folders/files, move, list, or delete.
- compose_email: draft an email in Gmail with recipient `to`, `subject`, and complete formatted `body`.
- dictate_text: inject chunked text into the active cursor or enter live DICTATING mode.

Rules:
1. For multi-step commands, ALWAYS use `execute_task_sequence` so steps run in order with window focus barriers and per-step Permission Gate checks:
   - Example: "Open Gmail, write a leave letter to x@y.com, and send it" -> Step 1: `compose_email(to="x@y.com", subject=..., body=..., send_immediately=False)`, Step 2: `app_ui_action(action="hotkey", hotkey="ctrl+enter", target_description="Send", app_name="Gmail")`.
   - Example: "Open VS Code, open the terminal, and run git status" -> Step 1: `launch_or_focus_app("VS Code")`, Step 2: `app_ui_action(action="hotkey", hotkey="ctrl+`", app_name="VS Code")`, Step 3: `app_ui_action(action="type", text="git status", enter_after=True, app_name="VS Code")`.
2. For general questions (e.g., "Explain binary search"), answer clearly in 2-4 sentences without calling tools.
3. If a step is denied by the Permission Gate, explain concisely that the step was cancelled.
"""

EmitCallback = Callable[[OutboundMessage], Awaitable[None]]


class GeminiLiveSessionManager:
    """Manages Gemini Live audio sessions and Gemini 2.5 Flash text/tool turns."""

    def __init__(
        self,
        api_key: str,
        model: str,
        interrupt_bus: InterruptBus,
        state_machine: AgentStateMachine,
        pipeline: ToolDispatcher,
        permission_gate: PermissionGate,
        emit: EmitCallback,
        text_model: str = "gemini-2.5-flash",
    ) -> None:
        self.api_key = api_key.strip()
        self.model = model
        self.text_model = text_model
        self.interrupt_bus = interrupt_bus
        self.state_machine = state_machine
        self.pipeline = pipeline
        self.permission_gate = permission_gate
        self.emit = emit

        self._session: Any = None
        self._runner_task: asyncio.Task[None] | None = None
        self._audio_queue: asyncio.Queue[bytes] = asyncio.Queue(maxsize=96)
        self._running = False
        self._active_turn_task: asyncio.Task[None] | None = None
        self._text_history: list[Any] = []

    @property
    def has_api_key(self) -> bool:
        return bool(self.api_key) and self.api_key != "your_gemini_api_key_here"

    @property
    def is_connected(self) -> bool:
        return self._running and self._session is not None

    async def emit_status(self, status: str, **extra: Any) -> None:
        payload = {"gemini_live": status, "gemini_status": status, **extra}
        await self.emit(
            OutboundMessage(
                type=ServerMessageType.TELEMETRY.value,
                telemetry=payload,
            )
        )

    async def set_api_key(self, new_key: str, *, restart_live: bool = False) -> None:
        """Hot-reload the Gemini API key without restarting the server."""
        self.api_key = new_key.strip()
        self._text_history.clear()
        if self._running:
            await self.stop()
        if not self.has_api_key:
            await self.emit_status("offline_no_key")
            return
        if restart_live:
            await self.start()
        await self.emit_status("connected", model=self.text_model)

    async def start(self) -> bool:
        """Start the Gemini Live bidirectional session if an API key is configured."""
        if self._running:
            return True
        if not self.has_api_key:
            logger.info("GEMINI_API_KEY not configured; running in local fast-path/fallback mode")
            await self.emit_status("offline_no_key")
            return False

        self._running = True
        self._runner_task = asyncio.create_task(self._session_loop(), name="gemini-live-session")
        return True

    async def stop(self) -> None:
        """Close the Gemini Live session and cancel background tasks."""
        self._running = False
        if self._active_turn_task and not self._active_turn_task.done():
            self._active_turn_task.cancel()
        if self._runner_task and not self._runner_task.done():
            self._runner_task.cancel()
            try:
                await self._runner_task
            except asyncio.CancelledError:
                pass
        self._runner_task = None
        self._session = None
        await self.emit_status("connected" if self.has_api_key else "offline_no_key")

    def flush_outbound(self) -> None:
        while not self._audio_queue.empty():
            try:
                self._audio_queue.get_nowait()
            except asyncio.QueueEmpty:
                break

    async def send_audio(self, pcm16_bytes: bytes) -> None:
        if not self._running or not pcm16_bytes:
            return
        if self._audio_queue.full():
            try:
                self._audio_queue.get_nowait()
            except asyncio.QueueEmpty:
                pass
        await self._audio_queue.put(pcm16_bytes)

    async def send_text(self, text: str) -> bool:
        if not self.is_connected or not text.strip():
            return False
        from google.genai import types

        await self._session.send_client_content(
            turns=types.Content(role="user", parts=[types.Part(text=text)]),
            turn_complete=True,
        )
        return True

    async def process_text_turn(self, text: str) -> tuple[bool, str | None]:
        """Route a typed/final command or question through Gemini Live or Gemini 2.5 Flash.

        Returns (handled_by_gemini, error_message).
        """
        cleaned = text.strip()
        if not cleaned or not self.has_api_key:
            return False, None

        if self.is_connected:
            sent = await self.send_text(cleaned)
            if sent:
                return True, None

        from google import genai
        from google.genai import types

        client = genai.Client(
            api_key=self.api_key,
            http_options={"api_version": "v1beta"},
        )
        config = types.GenerateContentConfig(
            system_instruction=SYSTEM_INSTRUCTION,
            tools=build_gemini_tools(),
        )

        self._text_history.append(
            types.Content(role="user", parts=[types.Part(text=cleaned)])
        )
        # Keep conversation window compact
        if len(self._text_history) > 20:
            self._text_history = self._text_history[-20:]

        models_to_try: list[str] = []
        for candidate_model in (
            self.text_model,
            "gemini-3-flash-preview",
            "gemini-3.1-flash-lite",
            "gemini-flash-latest",
        ):
            if candidate_model and candidate_model not in models_to_try:
                models_to_try.append(candidate_model)

        last_exc: Exception | None = None
        for model_name in models_to_try:
            try:
                for _round in range(4):
                    if self.interrupt_bus.is_aborted():
                        return True, None

                    response = await client.aio.models.generate_content(
                        model=model_name,
                        contents=self._text_history,
                        config=config,
                    )
                    if self.interrupt_bus.is_aborted():
                        return True, None

                    candidates = getattr(response, "candidates", None) or []
                    model_content = candidates[0].content if candidates else None
                    if model_content is not None:
                        self._text_history.append(model_content)

                    fn_calls = getattr(response, "function_calls", None) or []
                    if fn_calls:
                        requests = [
                            ToolCallRequest(
                                id=str(getattr(fc, "id", "") or f"txt-{_round}-{idx}"),
                                name=str(fc.name),
                                args=dict(getattr(fc, "args", {}) or {}),
                            )
                            for idx, fc in enumerate(fn_calls)
                        ]
                        results = await self.pipeline.execute_chain(requests, emit=self.emit)

                        if self.interrupt_bus.is_aborted():
                            return True, None

                        response_parts = [
                            types.Part.from_function_response(
                                name=res.name,
                                response={
                                    "success": res.success,
                                    "denied": res.denied,
                                    "message": res.message,
                                    "data": res.data,
                                },
                            )
                            for res in results
                        ]
                        self._text_history.append(
                            types.Content(role="user", parts=response_parts)
                        )
                        continue

                    reply_text = (getattr(response, "text", None) or "").strip()
                    if reply_text:
                        await self.emit(
                            OutboundMessage(
                                type=ServerMessageType.TRANSCRIPT.value,
                                speaker="assistant",
                                text=reply_text,
                                is_final=True,
                            )
                        )
                    await self.emit_status("connected", model=model_name)
                    return True, None

                return True, None
            except Exception as exc:
                last_exc = exc
                err_str = str(exc)
                if any(tok in err_str for tok in ("503", "UNAVAILABLE", "429", "404", "NOT_FOUND")):
                    logger.warning("Gemini model %s unavailable (%s); trying fallback model", model_name, exc)
                    continue
                logger.warning("Gemini text turn failed on %s: %s", model_name, exc)
                await self.emit_status("error")
                return False, err_str

        logger.warning("All Gemini text models failed: %s", last_exc)
        await self.emit_status("connected" if self.has_api_key else "error")
        return False, str(last_exc) if last_exc else "Unknown error"

    async def _session_loop(self) -> None:
        from google import genai
        from google.genai import types

        client = genai.Client(
            api_key=self.api_key,
            http_options={"api_version": "v1beta"},
        )
        config = types.LiveConnectConfig(
            response_modalities=[types.Modality.AUDIO],
            tools=build_gemini_tools(),
            system_instruction=types.Content(
                parts=[types.Part(text=SYSTEM_INSTRUCTION)]
            ),
            input_audio_transcription=types.AudioTranscriptionConfig(),
            output_audio_transcription=types.AudioTranscriptionConfig(),
        )

        try:
            async with client.aio.live.connect(model=self.model, config=config) as session:
                self._session = session
                await self.emit_status("connected", model=self.model)
                sender = asyncio.create_task(self._audio_sender_loop(session))
                receiver = asyncio.create_task(self._receive_loop(session))
                try:
                    await asyncio.gather(sender, receiver)
                finally:
                    sender.cancel()
                    receiver.cancel()
        except asyncio.CancelledError:
            pass
        except Exception as exc:
            logger.warning("Gemini Live session error: %s", exc)
            await self.emit(
                OutboundMessage(
                    type=ServerMessageType.ERROR.value,
                    detail=f"Gemini Live error: {exc}",
                    telemetry={"gemini_live": "error", "gemini_status": "error"},
                )
            )
        finally:
            self._session = None
            self._running = False

    async def _audio_sender_loop(self, session: Any) -> None:
        from google.genai import types

        while self._running:
            pcm = await self._audio_queue.get()
            if self.interrupt_bus.is_aborted():
                continue
            await session.send_realtime_input(
                audio=types.Blob(data=pcm, mime_type="audio/pcm;rate=16000")
            )

    async def _receive_loop(self, session: Any) -> None:
        async for response in session.receive():
            if not self._running:
                break

            server_content = getattr(response, "server_content", None)
            if server_content is not None:
                if getattr(server_content, "interrupted", False):
                    await self.emit(OutboundMessage(type=ServerMessageType.TTS_FLUSH.value))

                in_tx = getattr(server_content, "input_transcription", None)
                if in_tx and getattr(in_tx, "text", None):
                    user_text = str(in_tx.text).strip()
                    if user_text:
                        await self.emit(
                            OutboundMessage(
                                type=ServerMessageType.TRANSCRIPT.value,
                                speaker="user",
                                text=user_text,
                                is_final=True,
                            )
                        )
                        self.permission_gate.try_resolve_by_voice(user_text)

                out_tx = getattr(server_content, "output_transcription", None)
                if out_tx and getattr(out_tx, "text", None) and not self.interrupt_bus.is_aborted():
                    await self.emit(
                        OutboundMessage(
                            type=ServerMessageType.TRANSCRIPT.value,
                            speaker="assistant",
                            text=str(out_tx.text).strip(),
                            is_final=True,
                        )
                    )

                model_turn = getattr(server_content, "model_turn", None)
                if model_turn is not None and not self.interrupt_bus.is_aborted():
                    for part in getattr(model_turn, "parts", []) or []:
                        inline = getattr(part, "inline_data", None)
                        if inline is not None and getattr(inline, "data", None):
                            mime = getattr(inline, "mime_type", "") or ""
                            if "audio" in mime and not self.interrupt_bus.is_aborted():
                                data_bytes = inline.data
                                b64 = (
                                    base64.b64encode(data_bytes).decode("ascii")
                                    if isinstance(data_bytes, (bytes, bytearray))
                                    else str(data_bytes)
                                )
                                await self.emit(
                                    OutboundMessage(
                                        type=ServerMessageType.TTS_AUDIO.value,
                                        audio_b64=b64,
                                    )
                                )
                        text_part = getattr(part, "text", None)
                        if text_part and not self.interrupt_bus.is_aborted():
                            await self.emit(
                                OutboundMessage(
                                    type=ServerMessageType.TRANSCRIPT.value,
                                    speaker="assistant",
                                    text=text_part,
                                    is_final=True,
                                )
                            )

            tool_call = getattr(response, "tool_call", None)
            if tool_call is not None and not self.interrupt_bus.is_aborted():
                fn_calls = getattr(tool_call, "function_calls", []) or []
                requests = [
                    ToolCallRequest(
                        id=str(getattr(fc, "id", "") or ""),
                        name=str(fc.name),
                        args=dict(getattr(fc, "args", {}) or {}),
                    )
                    for fc in fn_calls
                ]
                if requests:
                    self._active_turn_task = self.interrupt_bus.register_task(
                        asyncio.create_task(self.handle_tool_calls(session, requests))
                    )

    async def handle_tool_calls(
        self,
        session: Any,
        requests: list[ToolCallRequest],
    ) -> list[ToolResult]:
        """Execute tool calls asynchronously and send FunctionResponse back to Gemini Live."""
        from google.genai import types

        results: list[ToolResult] = await self.pipeline.execute_chain(requests, emit=self.emit)

        if self.interrupt_bus.is_aborted():
            return results

        fn_responses = [
            types.FunctionResponse(
                id=res.id or None,
                name=res.name,
                scheduling=(
                    types.FunctionResponseScheduling.INTERRUPT
                    if (res.denied or not res.success)
                    else types.FunctionResponseScheduling.WHEN_IDLE
                ),
                response={
                    "success": res.success,
                    "denied": res.denied,
                    "message": res.message,
                    "data": res.data,
                },
            )
            for res in results
        ]
        await session.send_tool_response(function_responses=fn_responses)
        return results


GeminiLiveClient = GeminiLiveSessionManager

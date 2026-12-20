"""Unified 4-layer execution engine: API -> UI Tree/Browser DOM -> Multimodal Vision -> Script Runner."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import logging
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Literal

from pydantic import BaseModel, Field

from orchestrator.config import APP_NAME

from orchestrator.core.event_types import (
    AgentMode,
    OutboundMessage,
    ServerMessageType,
    ToolCallRequest,
    ToolResult,
)
from orchestrator.core.interrupt_bus import InterruptBus, OperationAbortedError
from orchestrator.core.state_machine import AgentStateMachine
from orchestrator.core.workflow_memory import WorkflowMemory
from orchestrator.security.permission_gate import EmitCallback, PermissionGate

logger = logging.getLogger(__name__)

EXECUTION_LAYERS: tuple[str, ...] = ("API", "UI Tree", "Browser DOM", "Vision", "Script")


class VisionAction(BaseModel):
    """Structured multimodal GUI step returned by Gemini Vision."""

    action: Literal[
        "click",
        "double_click",
        "right_click",
        "drag",
        "type_text",
        "hotkey",
        "scroll",
        "wait",
        "ask_user",
        "done",
        "abort",
    ]
    x: float | None = None
    y: float | None = None
    end_x: float | None = None
    end_y: float | None = None
    text: str | None = None
    hotkey: str | None = None
    delta: int | None = None
    question: str | None = None
    reason: str = ""
    expected_change: str = ""


@dataclass(slots=True)
class VisionObservation:
    """Captured OS state combining foreground metadata, compact UI tree, and compressed screen."""

    window_title: str = ""
    ui_elements: list[dict[str, Any]] = field(default_factory=list)
    image_b64: str = ""
    mime_type: str = "image/jpeg"
    width: int = 1280
    height: int = 720
    logical_width: int = 1920
    logical_height: int = 1080
    scale_x: float = 1.5
    scale_y: float = 1.5
    dpi_scale: float = 1.0
    screen_digest: str = ""

    def map_point(self, image_x: float, image_y: float) -> tuple[int, int]:
        return (round(image_x * self.scale_x), round(image_y * self.scale_y))

    @classmethod
    def from_capture(
        cls,
        capture: dict[str, Any],
        ui_tree: dict[str, Any] | None = None,
    ) -> "VisionObservation":
        img_b64 = str(capture.get("image_b64") or "")
        digest = hashlib.sha256(img_b64.encode("ascii", errors="ignore")).hexdigest()[:16] if img_b64 else ""
        return cls(
            window_title=str(capture.get("active_window_title") or (ui_tree or {}).get("window_title") or ""),
            ui_elements=list((ui_tree or {}).get("elements") or [])[:40],
            image_b64=img_b64,
            mime_type=str(capture.get("mime_type") or "image/jpeg"),
            width=int(capture.get("width") or 1280),
            height=int(capture.get("height") or 720),
            logical_width=int(capture.get("logical_width") or 1920),
            logical_height=int(capture.get("logical_height") or 1080),
            scale_x=float(capture.get("scale_x") or 1.0),
            scale_y=float(capture.get("scale_y") or 1.0),
            dpi_scale=float(capture.get("dpi_scale") or 1.0),
            screen_digest=digest,
        )


def choose_execution_layer(
    call: ToolCallRequest,
    capabilities: dict[str, Any] | None = None,
) -> tuple[str, list[str]]:
    """Select the fastest reliable primary layer and fallback chain for a step."""
    available = set((capabilities or {}).get("available_layers") or ["api", "ui_tree", "vision_gui", "script_runner"])
    name = call.name

    if name in {"run_approved_script", "run_script"}:
        return "Script", []

    if name in {"run_vision_task"}:
        return "Vision", []

    if name in {"system_control", "launch_or_focus_app", "compose_email", "file_task", "clipboard_task"}:
        return "API", ["UI Tree", "Vision"] if "vision_gui" in available else []

    if name == "browser_task":
        action = str(call.args.get("action") or "navigate").lower()
        if action in {
            "navigate",
            "search",
            "open_url",
            "focus_site",
            "play_first_video",
            "pause_video",
            "resume_video",
            "mute_video",
            "unmute_video",
            "next_video",
            "skip_forward",
            "skip_back",
            "fullscreen",
            "new_tab",
            "close_tab",
            "next_tab",
            "prev_tab",
        }:
            return "API", ["Browser DOM", "Vision"] if "vision_gui" in available else ["Browser DOM"]
        if "browser_dom" in available:
            return "Browser DOM", ["UI Tree", "Vision"]
        return "UI Tree", ["Vision"]

    if name in {"app_ui_action", "desktop_interact", "get_ui_tree", "dictate_text"}:
        if "ui_tree" in available:
            fallbacks = ["Vision"] if "vision_gui" in available else []
            return "UI Tree", fallbacks
        if "vision_gui" in available:
            return "Vision", []
        return "API", []

    return "API", ["UI Tree", "Vision"]


ObserveFn = Callable[[int], Awaitable[VisionObservation]]
PlanFn = Callable[[str, int, VisionObservation, list[dict[str, Any]]], Awaitable[VisionAction]]
ActFn = Callable[[VisionAction, VisionObservation], Awaitable[dict[str, Any]]]
VerifyFn = Callable[[VisionObservation, VisionAction, VisionObservation], bool]


class GeminiVisionPlanner:
    """Calls Gemini multimodal vision to propose the next structured GUI action."""

    def __init__(self, api_key: str, model: str = "gemini-2.5-flash") -> None:
        self.api_key = api_key.strip()
        self.model = model

    async def plan_next_action(
        self,
        goal: str,
        step_index: int,
        observation: VisionObservation,
        history: list[dict[str, Any]],
        *,
        recent_context: str | dict[str, Any] | None = None,
    ) -> VisionAction:
        if not self.api_key:
            return VisionAction(action="abort", reason="Gemini API key not configured for vision loop.")

        from google import genai
        from google.genai import types

        ctx_line = ""
        if isinstance(recent_context, str) and recent_context.strip():
            ctx_line = f"Recent Context: {recent_context.strip()}\n"
        elif isinstance(recent_context, dict) and recent_context:
            ctx_line = f"Recent Context: {json.dumps(recent_context)}\n"

        client = genai.Client(api_key=self.api_key)
        prompt = (
            f"You are the {APP_NAME} Vision GUI planner inside an Observe -> Plan -> Act -> Verify loop.\n"
            f"Goal: {goal}\n"
            f"{ctx_line}"
            f"Step: {step_index}\n"
            f"Active Window: {observation.window_title or 'Unknown'}\n"
            f"Image Size (coordinates in this pixel space): {observation.width}x{observation.height}\n"
            f"UI Elements (sample): {json.dumps(observation.ui_elements[:20])}\n"
            f"Previous History: {json.dumps(history[-6:])}\n\n"
            "Prefer reusing the single agent-managed browser tab (select its TabItem and use Ctrl+L to navigate in-place) "
            "instead of opening a new tab unless the user explicitly asks for a new tab. "
            "NEVER overwrite the Voice Command Center / bl-agent.onrender.com dashboard tab.\n"
            "Return ONLY valid JSON matching schema: "
            "{action: click|double_click|right_click|drag|type_text|hotkey|scroll|wait|ask_user|done|abort, "
            "x, y, end_x, end_y, text, hotkey, delta, question, reason, expected_change}."
        )
        parts: list[Any] = [types.Part.from_text(text=prompt)]
        if observation.image_b64:
            parts.append(
                types.Part.from_bytes(
                    data=base64.b64decode(observation.image_b64),
                    mime_type=observation.mime_type,
                )
            )

        resp = await client.aio.models.generate_content(
            model=self.model,
            contents=parts,
            config=types.GenerateContentConfig(
                response_mime_type="application/json",
                temperature=0.1,
            ),
        )
        raw_text = (getattr(resp, "text", None) or "").strip()
        return VisionAction.model_validate_json(raw_text)


def default_verify_observation_changed(
    before: VisionObservation,
    action: VisionAction,
    after: VisionObservation,
) -> bool:
    """Verify UI progressed after acting (window changed, tree changed, or screen pixels changed)."""
    if action.action in {"done", "abort", "wait", "ask_user"}:
        return True
    if before.window_title != after.window_title:
        return True
    if before.screen_digest and after.screen_digest and before.screen_digest != after.screen_digest:
        return True
    if before.ui_elements != after.ui_elements:
        return True
    # Allow typing/hotkey steps cleanly if no screen hash is supplied in headless mocks
    if not before.screen_digest and not after.screen_digest:
        return True
    return False


class FourLayerExecutionEngine:
    """Runs Observe -> Plan -> Act -> Verify loops, Layer 4 approved scripts, and workflow caching."""

    def __init__(
        self,
        interrupt_bus: InterruptBus,
        state_machine: AgentStateMachine,
        permission_gate: PermissionGate,
        *,
        workflow_memory: WorkflowMemory | None = None,
        max_steps: int = 20,
    ) -> None:
        self.interrupt_bus = interrupt_bus
        self.state_machine = state_machine
        self.permission_gate = permission_gate
        self.workflow_memory = workflow_memory or WorkflowMemory()
        self.max_steps = max_steps

    async def execute_vision_loop(
        self,
        goal: str,
        *,
        observe_fn: ObserveFn,
        plan_fn: PlanFn,
        act_fn: ActFn,
        verify_fn: VerifyFn | None = None,
        max_steps: int | None = None,
        emit: EmitCallback | None = None,
        workflow_id: str | None = None,
    ) -> ToolResult:
        """Execute Layer 3 Observe -> Plan -> Act -> Verify up to max_steps with instant abort & guardrails."""
        wf_id = workflow_id or f"vis-{uuid.uuid4().hex[:8]}"
        budget = max(1, min(int(max_steps or self.max_steps), 50))
        gen = self.interrupt_bus.generation
        verifier = verify_fn or default_verify_observation_changed
        history: list[dict[str, Any]] = []
        t_start = time.perf_counter()

        await self.state_machine.to_executing(command=goal, reason="vision_loop")
        if emit is not None:
            await emit(
                OutboundMessage(
                    type=ServerMessageType.WORKFLOW_START.value,
                    workflow_id=wf_id,
                    goal=goal,
                    total_steps=budget,
                    mode=AgentMode.EXECUTING,
                    layer="Vision",
                )
            )

        completed_ok = False
        final_message = f"Reached step budget ({budget}) without finishing."

        try:
            for step_idx in range(1, budget + 1):
                self.interrupt_bus.raise_if_aborted(gen)
                step_t0 = time.perf_counter()

                # Observe (with Sensitive Screen Protection check BEFORE vision planning)
                obs = await observe_fn(step_idx)
                self.interrupt_bus.raise_if_aborted(gen)

                shot_allowed, shot_assess = await self.permission_gate.verify_screenshot(
                    obs.window_title,
                    workflow_id=wf_id,
                    step_index=step_idx,
                    total_steps=budget,
                    emit=emit,
                )
                self.interrupt_bus.raise_if_aborted(gen)
                if not shot_allowed:
                    final_message = shot_assess.reason or "Sensitive screen protection blocked screenshot."
                    return ToolResult(
                        id=wf_id,
                        name="run_vision_task",
                        success=False,
                        denied=True,
                        message=final_message,
                        layer="Vision",
                        verified=False,
                        data={"history": history, "blocked_window": obs.window_title},
                        duration_ms=(time.perf_counter() - t_start) * 1000.0,
                        workflow_id=wf_id,
                    )

                # Plan
                plan = await plan_fn(goal, step_idx, obs, history)
                self.interrupt_bus.raise_if_aborted(gen)

                if plan.action == "done":
                    completed_ok = True
                    final_message = plan.reason or "Vision goal completed."
                    history.append(
                        {
                            "step_index": step_idx,
                            "layer": "Vision",
                            "action": "done",
                            "verified": True,
                            "duration_ms": (time.perf_counter() - step_t0) * 1000.0,
                            "outcome": final_message,
                        }
                    )
                    break

                if plan.action == "abort":
                    final_message = plan.reason or "Vision planner aborted goal."
                    history.append(
                        {
                            "step_index": step_idx,
                            "layer": "Vision",
                            "action": "abort",
                            "verified": False,
                            "duration_ms": (time.perf_counter() - step_t0) * 1000.0,
                            "outcome": final_message,
                        }
                    )
                    return ToolResult(
                        id=wf_id,
                        name="run_vision_task",
                        success=False,
                        aborted=True,
                        message=final_message,
                        layer="Vision",
                        verified=False,
                        data={"history": history},
                        duration_ms=(time.perf_counter() - t_start) * 1000.0,
                        workflow_id=wf_id,
                    )

                if plan.action == "ask_user":
                    approved, assess = await self.permission_gate.verify_step(
                        "vision_ask_user",
                        {"question": plan.question or plan.reason, "window": obs.window_title},
                        active_window_title=obs.window_title,
                        target_control_name=plan.question or plan.reason,
                        app_name=obs.window_title or "Desktop",
                        step_index=step_idx,
                        total_steps=budget,
                        workflow_id=wf_id,
                        emit=emit,
                    )
                    if not approved:
                        final_message = assess.reason or "User declined prompt during vision task."
                        return ToolResult(
                            id=wf_id,
                            name="run_vision_task",
                            success=False,
                            denied=True,
                            message=final_message,
                            layer="Vision",
                            verified=False,
                            data={"history": history},
                            duration_ms=(time.perf_counter() - t_start) * 1000.0,
                            workflow_id=wf_id,
                        )
                    history.append(
                        {
                            "step_index": step_idx,
                            "layer": "Vision",
                            "action": "ask_user",
                            "verified": True,
                            "duration_ms": (time.perf_counter() - step_t0) * 1000.0,
                            "outcome": "User approved",
                        }
                    )
                    continue

                # Hybrid guardrails gate before acting on UI commits/restricted targets
                approved, assess = await self.permission_gate.verify_step(
                    f"vision_{plan.action}",
                    {
                        "action": plan.action,
                        "text": plan.text or "",
                        "hotkey": plan.hotkey or "",
                        "reason": plan.reason,
                    },
                    active_window_title=obs.window_title,
                    target_control_name=plan.reason or plan.text or plan.hotkey or "",
                    app_name=obs.window_title or "Desktop",
                    step_index=step_idx,
                    total_steps=budget,
                    workflow_id=wf_id,
                    emit=emit,
                )
                self.interrupt_bus.raise_if_aborted(gen)
                if not approved:
                    final_message = assess.reason or f"Step {step_idx} denied by user."
                    return ToolResult(
                        id=wf_id,
                        name="run_vision_task",
                        success=False,
                        denied=True,
                        message=final_message,
                        layer="Vision",
                        verified=False,
                        data={"history": history},
                        duration_ms=(time.perf_counter() - t_start) * 1000.0,
                        workflow_id=wf_id,
                    )

                if emit is not None:
                    await emit(
                        OutboundMessage(
                            type=ServerMessageType.TOOL_CALL.value,
                            workflow_id=wf_id,
                            goal=goal,
                            step_index=step_idx,
                            total_steps=budget,
                            app_name=obs.window_title or "Desktop",
                            tool_name=f"vision:{plan.action}",
                            tool_args=plan.model_dump(exclude_none=True),
                            detail=plan.reason or plan.action,
                            layer="Vision",
                        )
                    )

                # Act & Verify
                act_res = await act_fn(plan, obs)
                self.interrupt_bus.raise_if_aborted(gen)
                post_obs = await observe_fn(step_idx)
                verified = bool(verifier(obs, plan, post_obs))
                step_dur = (time.perf_counter() - step_t0) * 1000.0

                record = {
                    "step_index": step_idx,
                    "layer": "Vision",
                    "action": plan.action,
                    "target": plan.reason or plan.text or plan.hotkey or f"({plan.x},{plan.y})",
                    "verified": verified,
                    "duration_ms": round(step_dur, 2),
                    "outcome": "Verified UI change" if verified else "No visual change detected; re-planning",
                    "result": act_res,
                }
                history.append(record)

                if emit is not None:
                    await emit(
                        OutboundMessage(
                            type=ServerMessageType.TOOL_RESULT.value,
                            workflow_id=wf_id,
                            goal=goal,
                            step_index=step_idx,
                            total_steps=budget,
                            app_name=obs.window_title or "Desktop",
                            tool_name=f"vision:{plan.action}",
                            layer="Vision",
                            verified=verified,
                            latency_ms=step_dur,
                            detail=record["outcome"],
                            result={"success": True, "message": record["outcome"], "data": act_res},
                        )
                    )

            if completed_ok and self.workflow_memory is not None and history:
                self.workflow_memory.save_workflow(
                    goal,
                    [{"tool": "run_vision_task", "args": {"goal": goal}}],
                    layers_used=["Vision"],
                )

            return ToolResult(
                id=wf_id,
                name="run_vision_task",
                success=completed_ok,
                message=final_message,
                layer="Vision",
                verified=completed_ok,
                data={"history": history, "steps_executed": len(history)},
                duration_ms=(time.perf_counter() - t_start) * 1000.0,
                workflow_id=wf_id,
            )
        except (OperationAbortedError, asyncio.CancelledError):
            return ToolResult(
                id=wf_id,
                name="run_vision_task",
                success=False,
                aborted=True,
                message="Vision task aborted.",
                layer="Vision",
                verified=False,
                data={"history": history},
                duration_ms=(time.perf_counter() - t_start) * 1000.0,
                workflow_id=wf_id,
            )
        finally:
            if emit is not None:
                await emit(
                    OutboundMessage(
                        type=ServerMessageType.WORKFLOW_COMPLETE.value,
                        workflow_id=wf_id,
                        goal=goal,
                        total_steps=budget,
                        detail=final_message,
                        execution_history=history,
                    )
                )
            if not self.interrupt_bus.is_aborted(gen) and self.state_machine.mode == AgentMode.EXECUTING:
                await self.state_machine.to_listening("vision_complete")

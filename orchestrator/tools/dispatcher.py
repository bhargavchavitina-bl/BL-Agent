"""Ordered, interruptible multi-step workflow dispatcher bound to InterruptBus & PermissionGate."""

from __future__ import annotations

import asyncio
import logging
import os
import time
import uuid
from typing import TYPE_CHECKING, Any

from pydantic import BaseModel, Field

from adapters.base import OSAdapter, execute_script_isolated
from adapters.factory import create_os_adapter
from orchestrator.core.event_types import (
    AgentMode,
    OutboundMessage,
    ServerMessageType,
    TaskStep,
    ToolCallRequest,
    ToolResult,
)
from orchestrator.core.interrupt_bus import InterruptBus, OperationAbortedError
from orchestrator.core.state_machine import AgentStateMachine
from orchestrator.core.workflow_memory import WorkflowMemory
from orchestrator.engine.agent_loop import build_runtime_agent_loop_runner
from orchestrator.engine.four_layer_engine import choose_execution_layer
from orchestrator.executors.base_executor import PermissionDeniedError
from orchestrator.security.permission_gate import EmitCallback
from orchestrator.supervisor import (
    CircuitBreaker,
    DAGPlanner,
    Supervisor,
    TaskEnvelope,
    Verifier,
    is_retryable_capability,
    should_use_dag_planner,
)
from orchestrator.supervisor.voice_bridge import format_reply

if TYPE_CHECKING:
    from orchestrator.executors.universal_executor import UniversalExecutor

logger = logging.getLogger(__name__)


def _env_flag(name: str, default: bool = True) -> bool:
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    return raw.strip().lower() not in {"0", "false", "no", "off"}


_TOOL_CAPABILITY_MAP: dict[str, str] = {
    "system_control": "os.system_control",
    "launch_or_focus_app": "os.launch_app",
    "browser_task": "browser.navigate",
    "file_task": "os.file_op",
    "social_message": "comms.send_message",
    "compose_email": "comms.email_send",
    "run_approved_script": "code.run_python",
    "run_script": "code.run_python",
    "run_agent_loop": "browser.run_loop",
    "get_ui_tree": "os.get_ui_tree",
}


class ExecuteTaskSequenceParams(BaseModel):
    goal: str = Field(description="Human-readable goal of the multi-step workflow.")
    steps: list[TaskStep] = Field(description="Ordered list of atomic steps to execute sequentially.")


class ToolDispatcher:
    """Executes atomic tools and multi-step workflows with per-step permission & focus barriers."""

    def __init__(
        self,
        interrupt_bus: InterruptBus,
        state_machine: AgentStateMachine,
        executor: UniversalExecutor,
        step_settle_s: float = 0.04,
        *,
        os_adapter: OSAdapter | None = None,
        workflow_memory: WorkflowMemory | None = None,
    ) -> None:
        self.interrupt_bus = interrupt_bus
        self.state_machine = state_machine
        self.executor = executor
        self.step_settle_s = step_settle_s
        self.os_adapter = os_adapter or create_os_adapter()
        self.workflow_memory = workflow_memory or WorkflowMemory()
        self.execution_log: list[dict[str, Any]] = []
        self.vision_runner: Any = None
        self.agent_loop_runner: Any = build_runtime_agent_loop_runner(self.executor)
        self.supervisor = Supervisor(
            executor=self.executor,
            agent_loop_runner=self.agent_loop_runner,
        )
        self.dag_enabled: bool = _env_flag("SUPERVISOR_ENABLE_DAG", True)
        self.recovery_enabled: bool = _env_flag("SUPERVISOR_ENABLE_RECOVERY", True)
        self.circuit_breaker: CircuitBreaker = getattr(self.supervisor, "circuit_breaker", CircuitBreaker())
        self.planner: DAGPlanner = getattr(
            self.supervisor,
            "planner",
            DAGPlanner(
                dispatch_fn=self.supervisor.dispatch,
                artifact_bus=self.supervisor.artifact_bus,
                job_queue=self.supervisor.job_queue,
            ),
        )
        self._last_user_utterance: str = ""

    def format_spoken_summary(self, result: Any) -> str:
        """Return a concise, truthful, secret-redacted spoken summary for any tool/envelope result."""
        return format_reply(result)

    def _refresh_runtime_flags(self) -> tuple[bool, bool]:
        dag_on = _env_flag("SUPERVISOR_ENABLE_DAG", self.dag_enabled)
        rec_on = _env_flag("SUPERVISOR_ENABLE_RECOVERY", self.recovery_enabled)
        return dag_on, rec_on

    def set_last_user_utterance(self, text: str) -> None:
        cleaned = str(text or "").strip()
        self._last_user_utterance = cleaned
        if hasattr(self.executor, "set_last_user_utterance"):
            self.executor.set_last_user_utterance(cleaned)

    async def execute_sequence(
        self,
        goal: str,
        steps: list[TaskStep],
        *,
        emit: EmitCallback | None = None,
        workflow_id: str | None = None,
    ) -> list[ToolResult]:
        """Execute an ordered list of TaskStep objects with per-step permission & window barriers."""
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
                aborted_res = ToolResult(
                    id=f"{wf_id}-{idx}",
                    name=step.tool,
                    success=False,
                    aborted=True,
                    message=f"Step {idx}/{total} aborted",
                    step_index=idx,
                    total_steps=total,
                    workflow_id=wf_id,
                )
                results.append(aborted_res)
                if emit is not None:
                    await emit(
                        OutboundMessage(
                            type=ServerMessageType.TOOL_RESULT.value,
                            workflow_id=wf_id,
                            goal=goal,
                            step_index=idx,
                            total_steps=total,
                            app_name=step.app_name,
                            tool_name=step.tool,
                            result=aborted_res.model_dump(),
                            detail=aborted_res.message,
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
            res = await self._execute_single_step(
                call,
                workflow_id=wf_id,
                goal=goal,
                step_index=idx,
                total_steps=total,
                emit=emit,
            )
            results.append(res)

            if res.aborted or res.denied or not res.success:
                break

            # Cross-app window readiness & focus barrier before Step i+1
            if idx < total:
                next_step = steps[idx]  # 0-based index for step idx+1
                barrier_hint = (
                    str(step.args.get("app_name") or step.args.get("site") or step.app_name or "").strip()
                    or str(next_step.app_name or next_step.args.get("app_name") or "").strip()
                )
                if step.tool in {"launch_or_focus_app", "browser_task", "compose_email"} and barrier_hint:
                    await self.executor.window_manager.wait_for_window_ready(
                        barrier_hint,
                        timeout_s=1.2,
                        poll_interval_s=0.06,
                    )
                elif self.step_settle_s > 0:
                    ok = await self.interrupt_bus.sleep_interruptible(
                        self.step_settle_s,
                        expected_generation=gen,
                    )
                    if not ok:
                        break

        if emit is not None:
            all_ok = len(results) == total and all(r.success for r in results)
            if all_ok and self.workflow_memory is not None and len(steps) >= 2:
                self.workflow_memory.save_workflow(
                    goal,
                    [s.model_dump() for s in steps],
                    layers_used=[r.layer or "API" for r in results],
                )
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
        emit: EmitCallback | None = None,
    ) -> ToolResult:
        t0 = time.perf_counter()
        gen = self.interrupt_bus.generation
        app_hint = call.app_name or str(call.args.get("app_name") or call.args.get("site") or "")
        used_layer, fallbacks = choose_execution_layer(call)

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

                # Per-step context-aware PermissionGate verification
                fg_title, _ = await self.executor.window_manager.get_foreground_context()
                target_ctrl = str(
                    call.args.get("target_description")
                    or call.args.get("hotkey")
                    or call.args.get("shortcut")
                    or ""
                )
                if self.executor.permission_gate is not None:
                    approved, assessment = await self.executor.permission_gate.verify_step(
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
                        raise PermissionDeniedError(
                            assessment.reason or f"Step {step_index} ({call.name}) denied by user."
                        )

                _dag_on, rec_on = self._refresh_runtime_flags()
                cap_key = _TOOL_CAPABILITY_MAP.get(call.name, call.name)
                used_fallback = False
                try:
                    if rec_on and self.circuit_breaker.is_open(cap_key):
                        data = {
                            "ok": False,
                            "status": "blocked",
                            "verified": False,
                            "circuit_open": True,
                            "detail": f"Temporarily paused '{call.name}' after repeated failures. Try again shortly.",
                        }
                    else:
                        max_attempts = 2 if (rec_on and is_retryable_capability(cap_key)) else 1
                        last_err: Exception | None = None
                        data = None
                        for attempt_idx in range(max_attempts):
                            try:
                                data = await self._dispatch_atomic(call, emit=emit)
                                last_err = None
                                if rec_on:
                                    self.circuit_breaker.record_success(cap_key)
                                break
                            except (PermissionDeniedError, OperationAbortedError, asyncio.CancelledError):
                                raise
                            except Exception as exc:
                                last_err = exc
                                if rec_on:
                                    self.circuit_breaker.record_failure(cap_key)
                                if attempt_idx + 1 < max_attempts:
                                    await asyncio.sleep(0.05 * (2 ** attempt_idx))
                        if last_err is not None:
                            raise last_err
                except Exception as primary_exc:
                    if "Vision" in fallbacks and self.vision_runner is not None:
                        used_layer = "Vision"
                        used_fallback = True
                        vis_res = await self.vision_runner(
                            call.description or f"{call.name}: {call.args}",
                            emit=emit,
                            workflow_id=workflow_id,
                        )
                        if not vis_res.success:
                            raise RuntimeError(vis_res.message) from primary_exc
                        data = (
                            {**vis_res.data, "used_fallback": True, "fallback_engine": "Vision"}
                            if isinstance(vis_res.data, dict)
                            else vis_res.data
                        )
                    else:
                        raise
                if used_fallback and hasattr(self.supervisor, "telemetry"):
                    self.supervisor.telemetry.record(
                        pack="vision_fallback_pack",
                        capability=cap_key,
                        status="success",
                        verified=True,
                        duration_ms=(time.perf_counter() - t0) * 1000.0,
                        used_fallback=True,
                    )

                data_dict = data if isinstance(data, dict) else {}
                explicit_status = str(data_dict.get("status") or "").strip().lower()
                is_honest_failure = (
                    data_dict.get("ok") is False
                    or explicit_status in {
                        "blocked",
                        "not_found",
                        "not_implemented",
                        "failed",
                        "partial",
                        "awaiting_confirmation",
                        "awaiting_approval",
                        "awaiting_user",
                        "cancelled",
                        "unverified",
                    }
                )
                step_verified = not is_honest_failure and bool(data_dict.get("verified", True))
                if data_dict and not is_honest_failure:
                    step_env = Verifier.verify_step(
                        TaskEnvelope.from_legacy_result(call.name, data_dict, job_id=call.id or None)
                    )
                    if step_env.status != "success" or not step_env.verified:
                        is_honest_failure = True
                        step_verified = False
                        data_dict = {
                            **data_dict,
                            "status": step_env.status,
                            "verified": step_env.verified,
                            "ok": False,
                        }
                        if step_env.error and not data_dict.get("detail"):
                            data_dict["detail"] = step_env.error
                        data = data_dict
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
                    verified=step_verified,
                )
            except PermissionDeniedError as exc:
                res = ToolResult(
                    id=call.id,
                    name=call.name,
                    success=False,
                    denied=True,
                    message=exc.reason,
                    duration_ms=(time.perf_counter() - t0) * 1000.0,
                    step_index=step_index,
                    total_steps=total_steps,
                    workflow_id=workflow_id,
                    layer=used_layer,
                    verified=False,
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
                    layer=used_layer,
                    verified=False,
                )
            except Exception as exc:
                logger.warning("Step %d (%s) failed: %s", step_index, call.name, exc)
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

        self.execution_log.append(
            {
                "workflow_id": workflow_id,
                "step_index": step_index,
                "tool": res.name,
                "layer": used_layer,
                "verified": bool(res.verified),
                "duration_ms": round(res.duration_ms, 2),
                "outcome": res.message,
                "success": res.success,
            }
        )
        if len(self.execution_log) > 200:
            self.execution_log = self.execution_log[-200:]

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
                    layer=used_layer,
                    verified=res.verified,
                )
            )
        return res

    async def execute_tool(
        self,
        call: ToolCallRequest,
        *,
        emit: EmitCallback | None = None,
    ) -> ToolResult:
        """Execute either an atomic tool or an execute_task_sequence workflow."""
        if call.name == "execute_task_sequence":
            parsed = ExecuteTaskSequenceParams.model_validate(call.args)
            step_results = await self.execute_sequence(
                goal=parsed.goal,
                steps=parsed.steps,
                emit=emit,
                workflow_id=call.id or None,
            )
            child_envelopes: list[TaskEnvelope] = []
            for r in step_results:
                raw_child: dict[str, Any] = dict(r.data) if isinstance(r.data, dict) else {}
                if r.aborted:
                    raw_child["status"] = "cancelled"
                    raw_child["ok"] = False
                    raw_child["verified"] = False
                elif r.denied:
                    raw_child["status"] = "blocked"
                    raw_child["ok"] = False
                    raw_child["verified"] = False
                else:
                    raw_child.setdefault("ok", r.success)
                    raw_child.setdefault("verified", bool(r.verified))
                raw_child.setdefault("detail", r.message)
                child_envelopes.append(
                    Verifier.verify_step(TaskEnvelope.from_legacy_result(r.name, raw_child, job_id=r.id or None))
                )
            rollup = Verifier.rollup_workflow(child_envelopes)
            all_ok = len(step_results) == len(parsed.steps) and rollup == "success"
            any_denied = any(r.denied for r in step_results)
            any_aborted = any(r.aborted for r in step_results)
            total_ms = sum(r.duration_ms for r in step_results)
            summary_msg = (
                f"Completed workflow '{parsed.goal}' ({len(step_results)}/{len(parsed.steps)} steps)."
                if all_ok
                else step_results[-1].message if step_results else "Workflow empty"
            )
            return ToolResult(
                id=call.id,
                name=call.name,
                success=all_ok,
                denied=any_denied,
                aborted=any_aborted,
                message=summary_msg,
                data={"status": rollup, "steps": [r.model_dump() for r in step_results]},
                duration_ms=total_ms,
                verified=all_ok,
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
        """Execute one or more ToolCallRequests sequentially."""
        if not calls:
            return []

        if len(calls) == 1 and calls[0].name == "execute_task_sequence":
            res = await self.execute_tool(calls[0], emit=emit)
            return [res]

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

    async def _dispatch_atomic(
        self,
        call: ToolCallRequest,
        *,
        emit: EmitCallback | None = None,
    ) -> dict[str, Any]:
        args = call.args
        name = call.name

        if name == "system_control":
            return await self.executor.system_control(
                action=str(args["action"]),
                value=args.get("value"),
                emit=emit,
                skip_permission=True,
            )

        if name == "launch_or_focus_app":
            return await self.executor.launch_or_focus_app(
                app_name=str(args["app_name"]),
                emit=emit,
                skip_permission=True,
            )

        if name == "browser_task":
            explicit_new_tab = bool(args.get("new_tab", False))
            reuse_flag = (
                bool(args["reuse_active_tab"])
                if "reuse_active_tab" in args and args["reuse_active_tab"] is not None
                else (not explicit_new_tab)
            )
            return await self.executor.browser_task(
                action=str(args.get("action") or "navigate"),
                url=args.get("url"),
                query=args.get("query"),
                site=args.get("site"),
                target_description=args.get("target_description"),
                text=args.get("text"),
                new_tab=not reuse_flag,
                reuse_active_tab=reuse_flag,
                auto_play=bool(args.get("auto_play", False)),
                enter_after=bool(args.get("enter_after", False)),
                action_intent=args.get("action_intent"),
                raw_utterance=args.get("raw_utterance") or self._last_user_utterance,
                emit=emit,
                skip_permission=True,
            )

        if name in {"app_ui_action", "desktop_interact"}:
            return await self.executor.app_ui_action(
                action=str(args["action"]),
                target_description=args.get("target_description"),
                text=args.get("text"),
                hotkey=args.get("hotkey") or args.get("shortcut"),
                enter_after=bool(args.get("enter_after", False)),
                app_name=args.get("app_name") or call.app_name,
                emit=emit,
                skip_permission=True,
            )

        if name == "file_task":
            return await self.executor.file_task(
                action=str(args["action"]),
                path=str(args["path"]),
                destination=args.get("destination"),
                emit=emit,
                skip_permission=True,
            )

        if name == "social_message":
            return await self.executor.social_message(
                platform=str(args.get("platform") or ""),
                action=str(args.get("action") or "send_text"),
                recipient=str(args.get("recipient") or ""),
                text=str(args.get("text") or ""),
                file_path=args.get("file_path"),
                caption=str(args.get("caption") or ""),
                confirmed=bool(args.get("confirmed", False)),
                emit=emit,
                skip_permission=True,
            )

        if name == "write_document_text":
            return await self.executor.write_document_text(
                app=str(args.get("app") or "notepad"),
                content=str(args.get("content") or ""),
                mode=str(args.get("mode") or "append"),
                target_file=args.get("target_file"),
                format_hints=args.get("format_hints") if isinstance(args.get("format_hints"), dict) else None,
                emit=emit,
                skip_permission=True,
            )

        if name == "compose_email":
            return await self.executor.compose_email(
                to=str(args.get("to") or ""),
                subject=str(args.get("subject") or ""),
                body=str(args.get("body") or ""),
                send_immediately=bool(args.get("send_immediately", False)),
                emit=emit,
                skip_permission=True,
            )

        if name in {"dictate_text", "start_dictation"}:
            return await self.executor.dictate_text(
                text=args.get("text"),
                enter_after=bool(args.get("enter_after", False)),
                emit=emit,
                skip_permission=True,
            )

        if name == "get_ui_tree":
            max_nodes = int(args.get("max_nodes") or 80)
            return await asyncio.to_thread(self.os_adapter.get_ui_tree, max_nodes)

        if name == "clipboard_task":
            act = str(args.get("action") or "read").lower()
            if act == "write":
                ok = await asyncio.to_thread(self.os_adapter.write_clipboard, str(args.get("text") or ""))
                return {"action": "write", "ok": ok}
            val = await asyncio.to_thread(self.os_adapter.read_clipboard)
            return {"action": "read", "text": val}

        if name in {"run_approved_script", "run_script"}:
            lang = str(args.get("language") or "python")
            code = str(args.get("code") or "")
            res = await asyncio.to_thread(execute_script_isolated, lang, code)
            if not res.success:
                raise RuntimeError(res.stderr or f"Script failed (code={res.returncode})")
            return res.to_dict()

        if name == "plan.resume":
            env = await self.planner.resume_pending(
                session_id=str(args.get("session_id") or "default"),
                plan_id=str(args.get("plan_id") or ""),
                step_id=str(args.get("step_id") or ""),
                decision=str(args.get("decision") or "approve"),
            )
            return {
                "ok": env.status == "success" and env.verified,
                "status": env.status,
                "verified": env.verified,
                "job_id": env.job_id,
                "capability": env.capability,
                "evidence": dict(env.evidence or {}),
                "detail": env.summary or env.error or "",
                "summary": env.summary,
            }

        if name == "plan.patch_step":
            patched = self.planner.patch_step(
                session_id=str(args.get("session_id") or "default"),
                plan_id=str(args.get("plan_id") or ""),
                step_id=str(args.get("step_id") or ""),
                param_updates=dict(args.get("param_updates") or {}),
            )
            if patched is None:
                return {"ok": False, "status": "not_found", "verified": False, "detail": "Plan or step not found."}
            return {
                "ok": True,
                "status": patched.status,
                "verified": False,
                "step": patched.to_dict(),
                "detail": patched.reason or f"Updated step '{patched.step_id}'.",
            }

        if name == "plan.cancel_remaining":
            count = self.planner.cancel_remaining(
                session_id=str(args.get("session_id") or "default"),
                plan_id=str(args.get("plan_id") or ""),
            )
            return {
                "ok": count > 0,
                "status": "cancelled" if count > 0 else "not_found",
                "verified": count > 0,
                "cancelled_count": count,
                "detail": f"Cancelled {count} remaining step(s)." if count > 0 else "No pending steps to cancel.",
            }

        if name == "run_agent_loop":
            runner = getattr(self, "agent_loop_runner", None)
            self.supervisor.attach_agent_loop_runner(runner)
            if runner is None:
                return {
                    "ok": False,
                    "status": "blocked",
                    "verified": False,
                    "browser_or_app": "Browser",
                    "tab_decision": "none",
                    "detail": "Multi-step agent loop runner is not attached in this runtime.",
                }
            goal_text = str(args.get("goal") or "")
            dag_on, _rec_on = self._refresh_runtime_flags()
            if dag_on and should_use_dag_planner(goal_text):
                plan = self.planner.plan_sync(
                    goal_text,
                    session_id=str(args.get("session_id") or "default"),
                )
                # Forward explicit user_reply / max_steps onto cohesive loop step when present
                if plan.steps and plan.steps[0].capability == "browser.run_loop":
                    if args.get("user_reply"):
                        plan.steps[0].params["user_reply"] = str(args.get("user_reply"))
                    if args.get("max_steps") is not None:
                        plan.steps[0].params["max_steps"] = args.get("max_steps")
                    if emit is not None:
                        plan.steps[0].params["emit"] = emit
                    if call.id:
                        plan.steps[0].params["workflow_id"] = call.id
                executed = await self.planner.execute_plan(plan)
                last_env = next((s.envelope for s in reversed(executed.steps) if s.envelope is not None), None)
                if last_env is not None:
                    ev = last_env.evidence or {}
                    out = {
                        "ok": executed.status == "success" and last_env.verified,
                        "status": executed.status,
                        "verified": last_env.verified,
                        "job_id": last_env.job_id,
                        "capability": last_env.capability,
                        "plan_id": executed.plan_id,
                        "evidence": dict(ev),
                        "artifacts": [dict(a) for a in last_env.artifacts],
                        "error": last_env.error,
                        "browser_or_app": str(ev.get("browser_or_app") or ev.get("browser_name") or "Browser"),
                        "tab_decision": str(ev.get("tab_decision") or "none"),
                        "verified_title": str(ev.get("verified_title") or ""),
                        "verified_url": str(ev.get("verified_url") or ""),
                        "detail": last_env.summary or last_env.error or "",
                        "summary": last_env.summary,
                    }
                    for extra_key in ("steps_taken", "extracted_options", "pending_state", "plan"):
                        if extra_key in ev:
                            out[extra_key] = ev[extra_key]
                    return out
            env = await self.supervisor.dispatch(
                "browser.run_loop",
                job_id=call.id or None,
                goal=goal_text,
                user_reply=str(args.get("user_reply") or ""),
                max_steps=args.get("max_steps"),
                emit=emit,
                workflow_id=call.id or None,
            )
            ev = env.evidence or {}
            out: dict[str, Any] = {
                "ok": env.status == "success" and env.verified,
                "status": env.status,
                "verified": env.verified,
                "job_id": env.job_id,
                "capability": env.capability,
                "evidence": dict(ev),
                "artifacts": [dict(a) for a in env.artifacts],
                "error": env.error,
                "browser_or_app": str(ev.get("browser_or_app") or ev.get("browser_name") or "Browser"),
                "tab_decision": str(ev.get("tab_decision") or "none"),
                "verified_title": str(ev.get("verified_title") or ""),
                "verified_url": str(ev.get("verified_url") or ""),
                "detail": env.summary or env.error or "",
                "summary": env.summary,
            }
            for extra_key in ("steps_taken", "extracted_options", "pending_state", "plan"):
                if extra_key in ev:
                    out[extra_key] = ev[extra_key]
            return out

        if name == "run_vision_task":
            if self.vision_runner is None:
                raise RuntimeError("Vision loop runner is not attached in this runtime.")
            vis_res = await self.vision_runner(
                str(args.get("goal") or ""),
                max_steps=int(args.get("max_steps") or 20),
                emit=emit,
                workflow_id=call.id or None,
            )
            if not vis_res.success:
                raise RuntimeError(vis_res.message)
            return vis_res.data

        raise ValueError(f"Unknown tool: {name}")

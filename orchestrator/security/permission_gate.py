"""Context-aware per-app & per-step Permission Gate (UI + Voice confirmation)."""

from __future__ import annotations

import asyncio
import logging
import re
import uuid
from dataclasses import dataclass
from typing import Any, Awaitable, Callable

from orchestrator.core.event_types import AgentMode, OutboundMessage, ServerMessageType
from orchestrator.core.interrupt_bus import InterruptBus
from orchestrator.core.state_machine import AgentStateMachine
from orchestrator.security.policies import ActionClass, AppPolicyTier, PolicyEngine

logger = logging.getLogger(__name__)

EmitCallback = Callable[[OutboundMessage], Awaitable[None]]

_VOICE_APPROVE_RE = re.compile(
    r"\b(?:approve|approved|allow|yes|confirm|proceed|continue|grant)\b",
    re.IGNORECASE,
)
_VOICE_DENY_RE = re.compile(
    r"\b(?:deny|denied|cancel|stop|no|block|reject|abort|decline)\b",
    re.IGNORECASE,
)


@dataclass(slots=True)
class RiskAssessment:
    requires_permission: bool
    category: str | None = None
    matched_keyword: str | None = None
    reason: str | None = None
    app_name: str = ""
    action_preview: str = ""
    tier: AppPolicyTier = AppPolicyTier.ASK_ON_COMMIT
    action_class: ActionClass = ActionClass.AUTO_ALLOW
    script_preview: str | None = None
    risk_summary: str | None = None


@dataclass
class PendingPermission:
    request_id: str
    app_name: str
    step_index: int
    total_steps: int
    category: str
    reason: str
    action_preview: str
    tool_name: str
    args: dict[str, Any]
    future: asyncio.Future[bool]
    workflow_id: str | None = None
    action_class: str = ActionClass.ASK_ON_COMMIT.value
    script_preview: str | None = None
    risk_summary: str | None = None


def _flatten_strings(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        return [value]
    if isinstance(value, dict):
        out: list[str] = []
        for k, v in value.items():
            out.append(str(k))
            out.extend(_flatten_strings(v))
        return out
    if isinstance(value, (list, tuple, set)):
        out = []
        for item in value:
            out.extend(_flatten_strings(item))
        return out
    return [str(value)]


def _infer_app_and_preview(
    tool_name: str,
    args: dict[str, Any],
    active_window_title: str = "",
    explicit_app_name: str = "",
    target_control_name: str = "",
) -> tuple[str, str]:
    app_name = (
        explicit_app_name
        or str(args.get("app_name") or args.get("site") or "").strip()
    )
    if not app_name:
        if tool_name == "compose_email":
            app_name = "Gmail"
        elif tool_name == "file_task":
            app_name = "File Explorer"
        elif tool_name == "browser_task":
            url = str(args.get("url") or "").strip()
            app_name = url or "Browser"
        elif active_window_title:
            app_name = active_window_title
        else:
            app_name = tool_name

    action = str(args.get("action") or "").strip()
    target = (
        target_control_name
        or str(args.get("target_description") or args.get("hotkey") or args.get("shortcut") or "").strip()
    )

    if tool_name == "compose_email":
        to = str(args.get("to") or "").strip()
        preview = f"Send email to {to}" if args.get("send_immediately") else f"Draft email to {to}"
    elif tool_name == "launch_or_focus_app":
        preview = f"Open {app_name}"
    elif tool_name == "file_task":
        preview = f"{action or 'access'} {args.get('path', '')}".strip()
    elif target:
        preview = f"{action or 'trigger'} '{target}' in {app_name}"
    else:
        preview = f"{tool_name} ({action})" if action else tool_name

    return app_name, preview


class PermissionGate:
    """Evaluates per-app & per-step risk and pauses execution until UI or voice confirmation."""

    def __init__(
        self,
        interrupt_bus: InterruptBus,
        state_machine: AgentStateMachine,
        custom_rules: list[Any] | None = None,
        policy_engine: PolicyEngine | None = None,
    ) -> None:
        self.interrupt_bus = interrupt_bus
        self.state_machine = state_machine
        self.policy_engine = policy_engine or PolicyEngine()
        if custom_rules:
            self.policy_engine.set_custom_policies(custom_rules)
        self._pending: dict[str, PendingPermission] = {}
        self._latest_request_id: str | None = None

    @property
    def has_pending(self) -> bool:
        return any(not p.future.done() for p in self._pending.values())

    def get_custom_rules(self) -> list[dict[str, str]]:
        return self.policy_engine.get_custom_policies()

    def set_custom_rules(self, rules: list[Any]) -> list[dict[str, str]]:
        return self.policy_engine.set_custom_policies(rules)

    def add_custom_rule(self, rule: str, policy: AppPolicyTier = AppPolicyTier.ALWAYS_ASK) -> list[dict[str, str]]:
        existing = self.policy_engine.get_custom_policies()
        filtered = [r for r in existing if r["keyword"].lower() != rule.strip().lower()]
        filtered.append({"keyword": rule.strip(), "policy": policy.value})
        return self.policy_engine.set_custom_policies(filtered)

    def remove_custom_rule(self, rule: str) -> list[dict[str, str]]:
        target = rule.strip().lower()
        existing = [r for r in self.policy_engine.get_custom_policies() if r["keyword"].lower() != target]
        return self.policy_engine.set_custom_policies(existing)

    def classify_risk(
        self,
        tool_name: str,
        args: dict[str, Any],
        active_window_title: str = "",
        *,
        target_control_name: str = "",
        app_name: str = "",
    ) -> RiskAssessment:
        """Inspect tool, args, active window title, URL, and target control name."""
        resolved_app, preview = _infer_app_and_preview(
            tool_name,
            args,
            active_window_title=active_window_title,
            explicit_app_name=app_name,
            target_control_name=target_control_name,
        )
        action = str(args.get("action") or "").strip().lower()
        app_context = " | ".join(
            p
            for p in (
                resolved_app,
                str(args.get("app_name") or ""),
                str(args.get("site") or ""),
                str(args.get("url") or ""),
                active_window_title,
            )
            if p
        )
        step_text = " | ".join(
            p
            for p in (
                tool_name,
                target_control_name,
                *_flatten_strings(args),
                active_window_title,
            )
            if p
        )
        is_commit_flag = bool(tool_name == "compose_email" and args.get("send_immediately"))

        decision = self.policy_engine.evaluate(
            tool_name=tool_name,
            action=action,
            app_context=app_context,
            step_text=step_text,
            is_commit_flag=is_commit_flag,
        )
        script_preview: str | None = None
        if tool_name in {"run_approved_script", "run_script"}:
            code = str(args.get("code") or "")
            lang = str(args.get("language") or "python")
            if code:
                script_preview = f"[{lang}]\n{code[:1500]}"
        risk_summary = str(args.get("risk_summary") or decision.reason or "") or None

        return RiskAssessment(
            requires_permission=decision.requires_permission,
            category=decision.category,
            matched_keyword=decision.matched_keyword,
            reason=decision.reason,
            app_name=resolved_app,
            action_preview=preview,
            tier=decision.tier,
            action_class=decision.action_class,
            script_preview=script_preview,
            risk_summary=risk_summary,
        )

    async def verify_screenshot(
        self,
        active_window_title: str,
        *,
        workflow_id: str | None = None,
        step_index: int = 1,
        total_steps: int = 1,
        emit: EmitCallback | None = None,
        timeout_s: float = 120.0,
    ) -> tuple[bool, RiskAssessment]:
        """Sensitive Screen Protection: block cloud-vision screenshots on Tier 1 apps unless single-approved."""
        needs_approval, matched = self.policy_engine.requires_screenshot_approval(active_window_title)
        if not needs_approval:
            return True, RiskAssessment(
                requires_permission=False,
                app_name=active_window_title or "Desktop",
                action_preview="Capture planning screenshot",
                tier=AppPolicyTier.AUTO_ALLOW,
                action_class=ActionClass.AUTO_ALLOW,
            )

        # Tier 1 sensitive window: require explicit approval unless currently interactively approved
        if emit is None or self.interrupt_bus.is_aborted():
            return False, RiskAssessment(
                requires_permission=True,
                category="Sensitive Screen Protection",
                matched_keyword=matched,
                reason=f"Blocked automatic vision screenshot while Tier 1 app '{matched}' is focused.",
                app_name=active_window_title or matched or "Restricted App",
                action_preview=f"Single-capture screenshot of {matched or active_window_title}",
                tier=AppPolicyTier.ALWAYS_ASK,
                action_class=ActionClass.ALWAYS_ASK,
            )

        return await self.verify_step(
            "vision_screenshot",
            {"window_title": active_window_title, "matched": matched or ""},
            active_window_title=active_window_title,
            app_name=matched or active_window_title,
            step_index=step_index,
            total_steps=total_steps,
            workflow_id=workflow_id,
            emit=emit,
            timeout_s=timeout_s,
        )

    async def verify_step(
        self,
        tool_name: str,
        args: dict[str, Any],
        *,
        active_window_title: str = "",
        target_control_name: str = "",
        app_name: str = "",
        step_index: int = 1,
        total_steps: int = 1,
        workflow_id: str | None = None,
        emit: EmitCallback | None = None,
        timeout_s: float = 120.0,
    ) -> tuple[bool, RiskAssessment]:
        """Verify an individual step before execution; pause for UI or voice approval if risky."""
        assessment = self.classify_risk(
            tool_name,
            args,
            active_window_title=active_window_title,
            target_control_name=target_control_name,
            app_name=app_name,
        )
        if not assessment.requires_permission:
            return True, assessment

        if self.interrupt_bus.is_aborted():
            return False, assessment

        loop = asyncio.get_running_loop()
        request_id = uuid.uuid4().hex[:12]
        future: asyncio.Future[bool] = loop.create_future()
        pending = PendingPermission(
            request_id=request_id,
            app_name=assessment.app_name,
            step_index=step_index,
            total_steps=total_steps,
            category=assessment.category or "Sensitive Action",
            reason=assessment.reason or "Sensitive step requires approval.",
            action_preview=assessment.action_preview,
            tool_name=tool_name,
            args=args,
            future=future,
            workflow_id=workflow_id,
            action_class=assessment.action_class.value,
            script_preview=assessment.script_preview,
            risk_summary=assessment.risk_summary,
        )
        self._pending[request_id] = pending
        self._latest_request_id = request_id

        await self.state_machine.to_awaiting_permission(
            request_id=request_id,
            reason=pending.reason,
        )

        if emit is not None:
            await emit(
                OutboundMessage(
                    type=ServerMessageType.PERMISSION_REQUIRED.value,
                    mode=AgentMode.AWAITING_PERMISSION,
                    request_id=request_id,
                    workflow_id=workflow_id,
                    app_name=pending.app_name,
                    step_index=step_index,
                    total_steps=total_steps,
                    category=pending.category,
                    reason=pending.reason,
                    action_preview=pending.action_preview,
                    tool_name=tool_name,
                    args=args,
                    tool_args=args,
                    action_class=pending.action_class,
                    script_preview=pending.script_preview,
                    risk_summary=pending.risk_summary,
                )
            )
            await emit(
                OutboundMessage(
                    type=ServerMessageType.TRANSCRIPT.value,
                    speaker="assistant",
                    text=(
                        f"Permission required to {pending.action_preview} in {pending.app_name}. "
                        "Say Approve to continue or Deny to cancel."
                    ),
                    is_final=True,
                )
            )

        def _on_abort(_reason: str) -> None:
            if not future.done():
                future.set_result(False)

        self.interrupt_bus.register_callback(_on_abort)
        try:
            approved = await asyncio.wait_for(future, timeout=timeout_s)
        except (asyncio.TimeoutError, asyncio.CancelledError):
            approved = False
        finally:
            self.interrupt_bus.unregister_callback(_on_abort)
            self._pending.pop(request_id, None)
            if self._latest_request_id == request_id:
                self._latest_request_id = None

        if emit is not None:
            await emit(
                OutboundMessage(
                    type=ServerMessageType.PERMISSION_RESOLVED.value,
                    request_id=request_id,
                    workflow_id=workflow_id,
                    step_index=step_index,
                    total_steps=total_steps,
                    app_name=pending.app_name,
                    approved=approved,
                    tool_name=tool_name,
                    detail="Approved" if approved else "Denied",
                )
            )

        if not self.interrupt_bus.is_aborted():
            if approved:
                await self.state_machine.to_executing(command=tool_name, reason="permission_approved")
            else:
                await self.state_machine.to_listening("permission_denied")

        return approved, assessment

    async def ensure_approved(
        self,
        tool_name: str,
        args: dict[str, Any],
        *,
        active_window_title: str = "",
        emit: EmitCallback | None = None,
        timeout_s: float = 120.0,
    ) -> tuple[bool, RiskAssessment]:
        """Backward-compatible wrapper around verify_step."""
        return await self.verify_step(
            tool_name,
            args,
            active_window_title=active_window_title,
            emit=emit,
            timeout_s=timeout_s,
        )

    def resolve(
        self,
        request_id: str | None,
        approved: bool,
        *,
        source: str = "ui",
        allow_for_session: bool = False,
    ) -> bool:
        """Resolve a pending permission future and optionally allow the app for this session."""
        target_id = request_id or self._latest_request_id
        if not target_id:
            return False
        pending = self._pending.get(target_id)
        if pending is None or pending.future.done():
            return False
        if approved and allow_for_session and pending.app_name:
            self.policy_engine.allow_app_for_session(pending.app_name)
        logger.info(
            "Permission %s resolved approved=%s allow_session=%s via %s",
            target_id,
            approved,
            allow_for_session,
            source,
        )
        pending.future.set_result(approved)
        return True

    def try_resolve_by_voice(self, transcript: str) -> tuple[bool, bool | None]:
        """Check whether spoken text approves or denies an active permission request."""
        if not self.has_pending:
            return False, None
        cleaned = transcript.strip()
        if not cleaned:
            return False, None
        if _VOICE_DENY_RE.search(cleaned):
            resolved = self.resolve(None, False, source="voice")
            return resolved, False if resolved else None
        if _VOICE_APPROVE_RE.search(cleaned):
            resolved = self.resolve(None, True, source="voice")
            return resolved, True if resolved else None
        return False, None

    def cancel_all(self, reason: str = "aborted") -> None:
        for pending in list(self._pending.values()):
            if not pending.future.done():
                pending.future.set_result(False)
        self._pending.clear()
        self._latest_request_id = None

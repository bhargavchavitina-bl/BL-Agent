"""Compound DAG planner with $ref artifact binding, approval boundaries, and mid-flight voice steering."""

from __future__ import annotations

import re
import time
import uuid
from collections import deque
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable

from orchestrator.supervisor.artifact_bus import ArtifactBus
from orchestrator.supervisor.envelope import TaskEnvelope
from orchestrator.supervisor.job_queue import AsyncJobQueue

_REF_RE = re.compile(r"^\$ref:([A-Za-z0-9_-]+)\.([A-Za-z0-9_/-]+)$")
_TERMINAL_FAIL_STATUSES = frozenset({"failed", "blocked", "not_found", "cancelled", "not_implemented"})
_PAUSE_STATUSES = frozenset({"awaiting_approval", "awaiting_user"})

_SIMPLE_SINGLE_PATTERNS: tuple[tuple[re.Pattern[str], str, Callable[[re.Match[str]], dict[str, Any]]], ...] = (
    (re.compile(r"^(?:open|go\s+to)\s+youtube$", re.IGNORECASE), "browser.navigate", lambda _m: {"site": "youtube", "action_intent": "open_only"}),
    (re.compile(r"^(?:open|launch)\s+(calculator|calc|notepad|whatsapp|vs\s*code|spotify)$", re.IGNORECASE), "os.launch_app", lambda m: {"app_name": m.group(1)}),
    (re.compile(r"^(?:check|list|show)\s+(?:my\s+)?unread\s+emails?$", re.IGNORECASE), "comms.email_list", lambda _m: {"query": "is:unread"}),
)


@dataclass(slots=True)
class PlanStep:
    step_id: str
    capability: str
    params: dict[str, Any] = field(default_factory=dict)
    depends_on: list[str] = field(default_factory=list)
    risk_tier: int = 3
    fallback_capabilities: list[str] = field(default_factory=list)
    status: str = "pending"  # pending | running | success | awaiting_approval | awaiting_user | partial | blocked | failed | cancelled | not_found
    envelope: TaskEnvelope | None = None
    reason: str = ""
    job_id: str | None = None
    recipient_verified: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "step_id": self.step_id,
            "capability": self.capability,
            "params": dict(self.params),
            "depends_on": list(self.depends_on),
            "risk_tier": self.risk_tier,
            "fallback_capabilities": list(self.fallback_capabilities),
            "status": self.status,
            "reason": self.reason,
            "job_id": self.job_id,
            "recipient_verified": self.recipient_verified,
        }


@dataclass(slots=True)
class ExecutionPlan:
    plan_id: str
    session_id: str
    goal: str
    steps: list[PlanStep] = field(default_factory=list)
    status: str = "pending"
    created_at: float = field(default_factory=time.time)
    updated_at: float = field(default_factory=time.time)

    def get_step(self, step_id: str) -> PlanStep | None:
        return next((s for s in self.steps if s.step_id == step_id), None)

    def rollup_status(self) -> str:
        if not self.steps:
            return "failed"
        statuses = {s.status for s in self.steps}
        if "awaiting_approval" in statuses:
            return "awaiting_approval"
        if "awaiting_user" in statuses:
            return "awaiting_user"
        if "running" in statuses:
            return "running"
        if "blocked" in statuses:
            return "blocked"
        if "failed" in statuses:
            return "failed"
        if "cancelled" in statuses:
            return "cancelled"
        if "partial" in statuses:
            return "partial"
        if all(s.status == "success" for s in self.steps):
            return "success"
        return "pending"


def validate_and_sort_dag(steps: list[PlanStep]) -> tuple[bool, list[PlanStep], str]:
    """Validate DAG acyclicity via Kahn's algorithm and return topological execution order."""
    by_id: dict[str, PlanStep] = {}
    for s in steps:
        if s.step_id in by_id:
            return False, [], f"Duplicate step_id '{s.step_id}' in ExecutionPlan."
        by_id[s.step_id] = s

    in_deg: dict[str, int] = {s.step_id: 0 for s in steps}
    adj: dict[str, list[str]] = {s.step_id: [] for s in steps}
    for s in steps:
        for dep in s.depends_on:
            if dep not in by_id:
                return False, [], f"Step '{s.step_id}' depends on unknown step '{dep}'."
            adj[dep].append(s.step_id)
            in_deg[s.step_id] += 1

    queue = deque([sid for sid, d in in_deg.items() if d == 0])
    ordered: list[PlanStep] = []
    while queue:
        cur = queue.popleft()
        ordered.append(by_id[cur])
        for nxt in adj[cur]:
            in_deg[nxt] -= 1
            if in_deg[nxt] == 0:
                queue.append(nxt)

    if len(ordered) != len(steps):
        return False, [], "ExecutionPlan contains a dependency cycle."
    return True, ordered, "ok"


def _resolve_ref_value(
    val: Any,
    *,
    session_id: str,
    step_artifacts: dict[str, list[dict[str, Any]]],
    artifact_bus: ArtifactBus,
) -> tuple[bool, Any, str]:
    """Resolve '$ref:<step_id>.<kind_or_index>' tokens strictly within session_id."""
    if isinstance(val, str):
        m = _REF_RE.match(val.strip())
        if not m:
            return True, val, ""
        src_step_id, selector = m.group(1), m.group(2)
        arts = step_artifacts.get(src_step_id) or []
        if not arts:
            return False, None, f"Missing upstream artifact for $ref:{src_step_id}.{selector}"
        chosen: dict[str, Any] | None = None
        if selector.isdigit():
            idx = int(selector)
            if 0 <= idx < len(arts):
                chosen = arts[idx]
        else:
            sel_low = selector.lower()
            for a in arts:
                if str(a.get("kind") or "").lower() == sel_low or sel_low in str(a.get("kind") or "").lower():
                    chosen = a
                    break
            if chosen is None:
                chosen = arts[0]
        if chosen is None:
            return False, None, f"Artifact selector '{selector}' not found on step '{src_step_id}'."
        aid = str(chosen.get("id") or "")
        # Strict session isolation check via ArtifactBus when registered
        if aid and artifact_bus.get(session_id, aid) is not None:
            return True, aid, ""
        if chosen.get("ref"):
            return True, str(chosen["ref"]), ""
        return False, None, f"Artifact '{aid}' is not accessible in session '{session_id}'."
    if isinstance(val, list):
        out: list[Any] = []
        for item in val:
            ok, resolved, err = _resolve_ref_value(
                item,
                session_id=session_id,
                step_artifacts=step_artifacts,
                artifact_bus=artifact_bus,
            )
            if not ok:
                return False, None, err
            out.append(resolved)
        return True, out, ""
    if isinstance(val, dict):
        out_d: dict[str, Any] = {}
        for k, v in val.items():
            ok, resolved, err = _resolve_ref_value(
                v,
                session_id=session_id,
                step_artifacts=step_artifacts,
                artifact_bus=artifact_bus,
            )
            if not ok:
                return False, None, err
            out_d[k] = resolved
        return True, out_d, ""
    return True, val, ""


class DAGPlanner:
    """Fast-path single-step & compound DAG execution engine layered on Supervisor."""

    def __init__(
        self,
        *,
        dispatch_fn: Callable[..., Awaitable[TaskEnvelope]],
        artifact_bus: ArtifactBus,
        job_queue: AsyncJobQueue | None = None,
        planner_fn: Callable[[str], Awaitable[list[PlanStep]]] | None = None,
    ) -> None:
        self._dispatch_fn = dispatch_fn
        self.artifact_bus = artifact_bus
        self.job_queue = job_queue
        self._planner_fn = planner_fn
        self._plans: dict[str, ExecutionPlan] = {}
        self._step_artifacts: dict[str, dict[str, list[dict[str, Any]]]] = {}

    def plan_sync(self, goal: str, *, session_id: str = "default") -> ExecutionPlan:
        """Build deterministic 1-step or cohesive shopping plan with zero LLM overhead."""
        cleaned = str(goal or "").strip()
        pid = f"plan_{uuid.uuid4().hex[:8]}"

        for pat, cap, param_fn in _SIMPLE_SINGLE_PATTERNS:
            m = pat.match(cleaned)
            if m:
                plan = ExecutionPlan(
                    plan_id=pid,
                    session_id=session_id,
                    goal=cleaned,
                    steps=[PlanStep(step_id="s1", capability=cap, params=param_fn(m))],
                )
                self._plans[pid] = plan
                return plan

        # Cohesive Flipkart/Amazon cart flow stays ONE single browser.run_loop step
        low = cleaned.lower()
        if any(tok in low for tok in ("flipkart", "flipcart", "amazon")) and any(tok in low for tok in ("cart", "buy", "order", "add")):
            plan = ExecutionPlan(
                plan_id=pid,
                session_id=session_id,
                goal=cleaned,
                steps=[PlanStep(step_id="s1", capability="browser.run_loop", params={"goal": cleaned})],
            )
            self._plans[pid] = plan
            return plan

        plan = ExecutionPlan(
            plan_id=pid,
            session_id=session_id,
            goal=cleaned,
            steps=[PlanStep(step_id="s1", capability="browser.run_loop", params={"goal": cleaned})],
        )
        self._plans[pid] = plan
        return plan

    def register_plan(self, plan: ExecutionPlan) -> ExecutionPlan:
        self._plans[plan.plan_id] = plan
        return plan

    async def execute_plan(self, plan: ExecutionPlan) -> ExecutionPlan:
        """Execute DAG steps in topological order, honoring $ref bindings & approval boundaries."""
        ok, ordered, err = validate_and_sort_dag(plan.steps)
        if not ok:
            plan.status = "failed"
            for s in plan.steps:
                s.status = "failed"
                s.reason = err
            plan.updated_at = time.time()
            return plan

        self._plans[plan.plan_id] = plan
        art_map = self._step_artifacts.setdefault(plan.plan_id, {})

        for step in ordered:
            if step.status in {"success", "cancelled"}:
                continue

            # Check upstream prerequisites first
            failed_dep = next(
                (d for d in step.depends_on if (ds := plan.get_step(d)) is not None and ds.status in _TERMINAL_FAIL_STATUSES),
                None,
            )
            if failed_dep is not None:
                step.status = "cancelled"
                step.reason = f"upstream_failed:{failed_dep}"
                continue

            paused_dep = next(
                (d for d in step.depends_on if (ds := plan.get_step(d)) is not None and ds.status in _PAUSE_STATUSES),
                None,
            )
            if paused_dep is not None:
                step.status = "blocked"
                step.reason = f"waiting_on:{paused_dep}"
                continue

            # Resolve $ref:<step_id>.<kind_or_index> strictly inside plan.session_id
            ref_ok, resolved_params, ref_err = _resolve_ref_value(
                step.params,
                session_id=plan.session_id,
                step_artifacts=art_map,
                artifact_bus=self.artifact_bus,
            )
            if not ref_ok:
                step.status = "blocked"
                step.reason = ref_err
                continue

            step.status = "running"
            env = await self._dispatch_fn(
                step.capability,
                session_id=plan.session_id,
                **resolved_params,
            )
            step.envelope = env
            step.status = env.status
            step.job_id = env.job_id
            step.reason = env.error or env.summary
            if env.evidence.get("recipient_verified"):
                step.recipient_verified = str(env.evidence["recipient_verified"])
            if env.artifacts:
                art_map[step.step_id] = list(env.artifacts)

        plan.status = plan.rollup_status()
        plan.updated_at = time.time()
        return plan

    async def resume_pending(
        self,
        session_id: str,
        plan_id: str,
        step_id: str,
        *,
        decision: str = "approve",
    ) -> TaskEnvelope:
        """Resume or discard a single staged step WITHOUT re-running completed upstream steps."""
        plan = self._plans.get(plan_id)
        if plan is None or plan.session_id != session_id:
            return TaskEnvelope(
                job_id=f"resume-{step_id}",
                capability="planner.resume_pending",
                status="not_found",
                verified=False,
                error="Plan not found for this session.",
                summary="Plan not found.",
            )
        step = plan.get_step(step_id)
        if step is None:
            return TaskEnvelope(
                job_id=f"resume-{step_id}",
                capability="planner.resume_pending",
                status="not_found",
                verified=False,
                error=f"Step '{step_id}' not found.",
                summary="Step not found.",
            )
        if decision == "cancel":
            step.status = "cancelled"
            step.reason = "Cancelled by user."
            plan.status = plan.rollup_status()
            return TaskEnvelope(
                job_id=step.job_id or step_id,
                capability=step.capability,
                status="cancelled",
                verified=True,
                summary=f"Cancelled step '{step_id}'.",
            )

        art_map = self._step_artifacts.get(plan_id, {})
        ref_ok, resolved_params, ref_err = _resolve_ref_value(
            step.params,
            session_id=session_id,
            step_artifacts=art_map,
            artifact_bus=self.artifact_bus,
        )
        if not ref_ok:
            step.status = "blocked"
            step.reason = ref_err
            return TaskEnvelope(job_id=step_id, capability=step.capability, status="blocked", verified=False, error=ref_err, summary=ref_err)

        resolved_params["confirmed"] = True
        env = await self._dispatch_fn(step.capability, session_id=session_id, **resolved_params)
        step.envelope = env
        step.status = env.status
        step.reason = env.error or env.summary
        plan.status = plan.rollup_status()
        plan.updated_at = time.time()
        return env

    def patch_step(
        self,
        session_id: str,
        plan_id: str,
        step_id: str,
        param_updates: dict[str, Any],
    ) -> PlanStep | None:
        """Apply voice correction to a step (invalidates recipient_verified & resets approval!)."""
        plan = self._plans.get(plan_id)
        if plan is None or plan.session_id != session_id:
            return None
        step = plan.get_step(step_id)
        if step is None:
            return None
        step.params.update(dict(param_updates))
        if any(k in param_updates for k in ("recipient", "to", "platform", "channel")):
            step.recipient_verified = None
            step.status = "awaiting_approval"
            step.params["confirmed"] = False
            step.reason = "Target changed by user; fresh verification and approval required."
        plan.status = plan.rollup_status()
        plan.updated_at = time.time()
        return step

    def cancel_remaining(self, session_id: str, plan_id: str) -> int:
        """Cancel all pending/paused steps and any active AsyncJobQueue jobs in this plan."""
        plan = self._plans.get(plan_id)
        if plan is None or plan.session_id != session_id:
            return 0
        cancelled = 0
        for step in plan.steps:
            if step.status in {"pending", "running", "awaiting_approval", "awaiting_user", "blocked"}:
                if step.job_id and self.job_queue is not None:
                    self.job_queue.cancel(step.job_id)
                step.status = "cancelled"
                step.reason = "Cancelled remaining plan steps."
                cancelled += 1
        plan.status = plan.rollup_status()
        plan.updated_at = time.time()
        return cancelled

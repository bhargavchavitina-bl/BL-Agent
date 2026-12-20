"""Structured multi-step Task Plan builder & Pause/Resume state for shopping, booking, and in-page tasks."""

from __future__ import annotations

import re
import time
from dataclasses import dataclass, field
from typing import Any, Literal

TaskDomain = Literal["shopping", "booking", "general_in_page"]
PlanStepStatus = Literal["pending", "running", "waiting_for_user", "done", "blocked", "skipped"]
AwaitingType = Literal["user_info", "option_pick", "confirmation", "manual_auth"]

_SHOPPING_RE = re.compile(
    r"\b(?:buy|order|shop|purchase|add\s+to\s+cart|checkout|find\s+.+?\s+under|compare\s+.+?\s+price)\b",
    re.IGNORECASE,
)
_BOOKING_RE = re.compile(
    r"\b(?:book|reserve|reservation|tickets?|flight|train|bus|hotel|movie|cab|table|appointment)\b",
    re.IGNORECASE,
)
_PRICE_CAP_RE = re.compile(
    r"\b(?:under|below|less\s+than|max(?:imum)?|budget(?:\s+of)?)\s*(?:rs\.?|inr|₹|\$|usd)?\s*(\d[\d,]*)",
    re.IGNORECASE,
)
_DATE_RE = re.compile(
    r"\b(?:today|tomorrow|tonight|this\s+weekend|next\s+\w+|on\s+\d{1,2}(?:st|nd|rd|th)?\s+\w+|\d{4}-\d{2}-\d{2}|\d{1,2}/\d{1,2})\b",
    re.IGNORECASE,
)
_TIME_RE = re.compile(r"\b(\d{1,2}(?::\d{2})?\s*(?:am|pm)|morning|afternoon|evening|night)\b", re.IGNORECASE)
_COUNT_RE = re.compile(r"\b(\d+)\s*(?:tickets?|seats?|guests?|passengers?|people|persons?|rooms?)\b", re.IGNORECASE)
_OPTION_PICK_RE = re.compile(r"\b(?:option|item|number|pick|choose|select)\s*(?:#?\s*)?(\d+)\b", re.IGNORECASE)
_CONFIRM_YES_RE = re.compile(r"^\s*(?:yes|confirm|approve|proceed|go ahead|place order|yes,?\s*confirm)\s*[.!]?\s*$", re.IGNORECASE)
_CANCEL_RE = re.compile(r"^\s*(?:cancel|abort|stop|no,?\s*cancel|never\s*mind)\s*[.!]?\s*$", re.IGNORECASE)
_MANUAL_DONE_RE = re.compile(r"\b(?:done|finished|logged\s+in|completed|continue)\b", re.IGNORECASE)


@dataclass(slots=True)
class PlanStepItem:
    index: int
    title: str
    status: PlanStepStatus = "pending"
    detail: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "index": self.index,
            "title": self.title,
            "status": self.status,
            "detail": self.detail,
        }


@dataclass(slots=True)
class TaskPlan:
    domain: TaskDomain
    goal: str
    steps: list[PlanStepItem] = field(default_factory=list)
    constraints: dict[str, Any] = field(default_factory=dict)
    missing_fields: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "domain": self.domain,
            "goal": self.goal,
            "steps": [s.to_dict() for s in self.steps],
            "constraints": dict(self.constraints),
            "missing_fields": list(self.missing_fields),
        }

    def format_for_prompt(self) -> str:
        lines = [f"TaskDomain={self.domain} | Goal={self.goal}"]
        if self.constraints:
            lines.append(f"Constraints={self.constraints}")
        if self.missing_fields:
            lines.append(f"MissingRequiredFields={self.missing_fields}")
        for st in self.steps:
            lines.append(f"  {st.index}. [{st.status}] {st.title}")
        return "\n".join(lines)


@dataclass(slots=True)
class PendingGoalState:
    """Per-session pause/resume snapshot keeping the exact pinned tab, plan, and awaiting prompt."""

    goal: str
    domain: TaskDomain
    plan_steps: list[PlanStepItem] = field(default_factory=list)
    current_step_idx: int = 0
    pinned_target: dict[str, Any] = field(default_factory=dict)
    extracted_options: list[dict[str, Any]] = field(default_factory=list)
    constraints: dict[str, Any] = field(default_factory=dict)
    awaiting_type: AwaitingType | None = None
    missing_fields: list[str] = field(default_factory=list)
    pending_question: str = ""
    pending_element_id: int | None = None
    pending_confirmation_summary: str = ""
    updated_at: float = field(default_factory=time.time)

    def to_dict(self) -> dict[str, Any]:
        return {
            "goal": self.goal,
            "domain": self.domain,
            "plan_steps": [s.to_dict() for s in self.plan_steps],
            "current_step_idx": self.current_step_idx,
            "pinned_target": dict(self.pinned_target),
            "extracted_options": list(self.extracted_options),
            "constraints": dict(self.constraints),
            "awaiting_type": self.awaiting_type,
            "missing_fields": list(self.missing_fields),
            "pending_question": self.pending_question,
            "pending_element_id": self.pending_element_id,
            "pending_confirmation_summary": self.pending_confirmation_summary,
            "updated_at": self.updated_at,
        }


def classify_task_domain(goal: str) -> TaskDomain:
    text = str(goal or "").strip()
    if _BOOKING_RE.search(text):
        return "booking"
    if _SHOPPING_RE.search(text):
        return "shopping"
    return "general_in_page"


def extract_constraints(goal: str, profile: dict[str, Any] | None = None) -> dict[str, Any]:
    """Extract budget, date, time, count, and city constraints from goal + non-sensitive profile."""
    text = str(goal or "").strip()
    constraints: dict[str, Any] = {}

    if m_price := _PRICE_CAP_RE.search(text):
        raw_num = m_price.group(1).replace(",", "")
        if raw_num.isdigit():
            constraints["max_price"] = int(raw_num)
    if m_date := _DATE_RE.search(text):
        constraints["date"] = m_date.group(0).strip()
    if m_time := _TIME_RE.search(text):
        constraints["time"] = m_time.group(0).strip()
    if m_cnt := _COUNT_RE.search(text):
        constraints["count"] = int(m_cnt.group(1))

    if profile:
        city = str(profile.get("default_city") or (profile.get("default_address") or {}).get("city") or "").strip()
        if city:
            constraints.setdefault("city", city)
        pincode = str((profile.get("default_address") or {}).get("pincode") or "").strip()
        if pincode:
            constraints.setdefault("pincode", pincode)
        prefs = profile.get("preferences") or {}
        if prefs.get("default_budget_currency"):
            constraints.setdefault("currency", prefs["default_budget_currency"])
        if prefs.get("clothing_size"):
            constraints.setdefault("size", prefs["clothing_size"])
        if prefs.get("seat_preference"):
            constraints.setdefault("seat_preference", prefs["seat_preference"])
    return constraints


def find_missing_booking_fields(goal: str, constraints: dict[str, Any]) -> list[str]:
    """Identify required booking slots missing from utterance + profile (NEVER invent fake dates/cities!)."""
    low = str(goal or "").lower()
    missing: list[str] = []
    if "date" not in constraints:
        missing.append("date")
    if re.search(r"\b(?:movie|show|table|appointment|cab)\b", low) and "time" not in constraints:
        missing.append("time")
    if re.search(r"\b(?:movie|hotel|table|appointment|cab)\b", low) and "city" not in constraints:
        missing.append("city")
    return missing


def build_task_plan(
    goal: str,
    profile: dict[str, Any] | None = None,
) -> TaskPlan:
    """Build a tailored multi-step execution plan for shopping, booking, or general in-page tasks."""
    domain = classify_task_domain(goal)
    constraints = extract_constraints(goal, profile)
    missing: list[str] = []

    if domain == "shopping":
        steps = [
            PlanStepItem(1, "Resolve pinned shopping tab/site"),
            PlanStepItem(2, "Search product inside current tab"),
            PlanStepItem(3, "Apply budget/brand/rating filters"),
            PlanStepItem(4, "Extract top 3-5 matching options for review"),
            PlanStepItem(5, "Open chosen item, select variant, and Add to Cart"),
            PlanStepItem(6, "Verify checkout total & pause for confirmation before Place Order"),
        ]
    elif domain == "booking":
        missing = find_missing_booking_fields(goal, constraints)
        steps = [
            PlanStepItem(1, "Verify required booking details (date, time, city, count)"),
            PlanStepItem(2, "Stay on pinned booking tab and fill search fields"),
            PlanStepItem(3, "Filter/sort results and extract top 3-5 options"),
            PlanStepItem(4, "Select chosen option, seat/room/showtime, and contact details"),
            PlanStepItem(5, "Pause for confirmation before Pay / Confirm Booking / OTP"),
        ]
    else:
        steps = [
            PlanStepItem(1, "Observe active pinned tab or app window"),
            PlanStepItem(2, "Execute requested in-page/in-app steps iteratively"),
            PlanStepItem(3, "Verify final state and report outcome honestly"),
        ]

    return TaskPlan(
        domain=domain,
        goal=goal,
        steps=steps,
        constraints=constraints,
        missing_fields=missing,
    )


def apply_steering_update(state: PendingGoalState, user_text: str) -> tuple[str, Any]:
    """Interpret user reply against a paused PendingGoalState.

    Returns (action_kind, value) where action_kind is one of:
      'cancel', 'confirm', 'option_pick', 'manual_auth_done', 'user_info', 'steer_constraint'
    """
    raw = str(user_text or "").strip()
    if _CANCEL_RE.match(raw):
        return "cancel", None

    if state.awaiting_type == "confirmation":
        if _CONFIRM_YES_RE.match(raw):
            return "confirm", True
        return "steer_constraint", raw

    if state.awaiting_type == "manual_auth":
        if _MANUAL_DONE_RE.search(raw):
            return "manual_auth_done", True
        return "steer_constraint", raw

    if state.awaiting_type == "option_pick":
        if m := _OPTION_PICK_RE.search(raw):
            idx = int(m.group(1))
            if 1 <= idx <= len(state.extracted_options):
                return "option_pick", idx - 1
            return "option_pick", idx - 1
        return "steer_constraint", raw

    # Update constraints (budget, date, time, city, count) for user_info OR mid-task steering!
    new_constraints = extract_constraints(raw)
    if new_constraints:
        state.constraints.update(new_constraints)
        state.missing_fields = [f for f in state.missing_fields if f not in state.constraints]
        if state.awaiting_type == "user_info":
            return "user_info", new_constraints
        return "steer_constraint", new_constraints

    if state.awaiting_type == "user_info":
        # Store free-form answer against first remaining missing field
        if state.missing_fields:
            key = state.missing_fields.pop(0)
            state.constraints[key] = raw
        return "user_info", raw

    return "steer_constraint", raw

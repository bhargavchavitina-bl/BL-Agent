"""Strictly opt-in visual computer_use fallback pack with foreground_guard & coordinate validation."""

from __future__ import annotations

import asyncio
import os
import re
import time
from typing import Any, Awaitable, Callable

from orchestrator.security.foreground_guard import assert_safe_keyboard_target
from orchestrator.supervisor.envelope import TaskEnvelope
from orchestrator.supervisor.router import CapabilityRouter
from orchestrator.supervisor.verifier import Verifier

_SENSITIVE_ACTION_RE = re.compile(
    r"\b(?:send|pay|place\s+order|buy\s+now|delete|submit|password|otp|card\s+number|cvv|upi)\b",
    re.IGNORECASE,
)


def is_vision_enabled() -> bool:
    return os.environ.get("ENABLE_VISION_COMPUTER_USE", "").strip().lower() in {"1", "true", "yes", "on"}


def map_normalized_point(norm_x: float, norm_y: float, width: int, height: int) -> tuple[int, int]:
    """Map normalized 0..999 coordinates to display pixels (reject out-of-range coords or negative sizes)."""
    w, h = int(width), int(height)
    if w <= 0 or h <= 0:
        raise ValueError(f"Invalid display dimensions: {width}x{height}")
    nx, ny = float(norm_x), float(norm_y)
    if not (0.0 <= nx <= 999.0 and 0.0 <= ny <= 999.0):
        raise ValueError(f"Normalized coordinates out of [0, 999] range: ({norm_x}, {norm_y})")
    px = min(w - 1, max(0, round(nx / 999.0 * (w - 1))))
    py = min(h - 1, max(0, round(ny / 999.0 * (h - 1))))
    return px, py


class VisionFallbackPack:
    """Opt-in visual loop for canvas/legacy UIs (disabled by default to avoid unexpected API costs)."""

    PACK_NAME = "vision_fallback_pack"

    def __init__(
        self,
        *,
        planner_fn: Callable[..., Awaitable[dict[str, Any]]] | None = None,
        screenshot_fn: Callable[[], Awaitable[dict[str, Any]]] | None = None,
        action_fn: Callable[[dict[str, Any]], Awaitable[None]] | None = None,
        platform_adapter: Any = None,
        extra_protected_hosts: set[str] | None = None,
    ) -> None:
        self._planner_fn = planner_fn
        self._screenshot_fn = screenshot_fn
        self._action_fn = action_fn
        self._platform_adapter = platform_adapter
        self._extra_protected_hosts = extra_protected_hosts

    def register(self, router: CapabilityRouter) -> None:
        router.register("vision.computer_use", self.PACK_NAME, self.run_visual_loop)

    async def run_visual_loop(
        self,
        *,
        job_id: str,
        goal: str,
        max_steps: int = 8,
        wall_time_s: float = 45.0,
        expected_app: str | None = None,
        expected_domains: set[str] | None = None,
        confirmed: bool = False,
        platform_adapter: Any = None,
        **_kw: Any,
    ) -> TaskEnvelope:
        # Opt-in gate: disabled by default!
        if not is_vision_enabled():
            return TaskEnvelope(
                job_id=job_id,
                capability="vision.computer_use",
                status="blocked",
                verified=False,
                error="Visual fallback is disabled. Set ENABLE_VISION_COMPUTER_USE=true and configure VISION_COMPUTER_USE_MODEL to enable.",
                summary="Visual computer_use fallback is disabled.",
            )

        model_id = os.environ.get("VISION_COMPUTER_USE_MODEL", "").strip()
        if self._planner_fn is None or self._screenshot_fn is None:
            return TaskEnvelope(
                job_id=job_id,
                capability="vision.computer_use",
                status="blocked",
                verified=False,
                evidence={"model": model_id},
                error="No visual planner/screenshot backend attached for vision.computer_use.",
                summary="Visual fallback backend not configured.",
            )

        adapter = platform_adapter if platform_adapter is not None else self._platform_adapter
        budget = max(1, min(15, int(max_steps or 8)))
        deadline = time.monotonic() + max(0.5, float(wall_time_s or 45.0))
        last_sig = ""
        repeat_count = 0

        for step in range(1, budget + 1):
            if time.monotonic() >= deadline:
                return TaskEnvelope(
                    job_id=job_id,
                    capability="vision.computer_use",
                    status="partial",
                    verified=False,
                    evidence={"steps_taken": step - 1, "model": model_id},
                    error=f"Visual loop reached wall-time cap ({wall_time_s:.1f}s).",
                    summary="Visual fallback timed out.",
                )

            # Mandatory fail-closed HUD/target check BEFORE any click/key action
            ok_fg, fg_reason, _snap = assert_safe_keyboard_target(
                expected_app=expected_app,
                expected_domains=expected_domains,
                extra_protected_hosts=self._extra_protected_hosts,
                platform_adapter=adapter,
            )
            if not ok_fg:
                return TaskEnvelope(
                    job_id=job_id,
                    capability="vision.computer_use",
                    status="blocked",
                    verified=False,
                    evidence={"steps_taken": step - 1},
                    error=fg_reason,
                    summary=fg_reason,
                )

            shot = await self._screenshot_fn()
            width = int(shot.get("width") or 0)
            height = int(shot.get("height") or 0)

            try:
                decision = await self._planner_fn(goal=goal, screenshot=shot, step=step, model=model_id)
            except Exception as exc:
                safe = Verifier.sanitize_error(exc)
                return TaskEnvelope(job_id=job_id, capability="vision.computer_use", status="failed", verified=False, error=safe, summary=safe)

            act = str(decision.get("action") or "").strip().lower()
            label = str(decision.get("label") or decision.get("reason") or "")
            if act == "finish":
                verified = bool(decision.get("verified", False))
                return TaskEnvelope(
                    job_id=job_id,
                    capability="vision.computer_use",
                    status="success" if verified else "partial",
                    verified=verified,
                    evidence={"steps_taken": step, "model": model_id},
                    summary=label or f"Completed visual task in {step} step(s).",
                )

            # Tier 1/2 sensitive-commit & prompt-injection pause
            if _SENSITIVE_ACTION_RE.search(f"{act} {label}") and not confirmed:
                return TaskEnvelope(
                    job_id=job_id,
                    capability="vision.computer_use",
                    status="awaiting_approval",
                    verified=False,
                    evidence={"steps_taken": step, "pending_action": act, "label": label},
                    error=f"Paused before sensitive visual action: '{label or act}'.",
                    summary=f"Awaiting approval before performing '{label or act}'.",
                )

            mapped_pt = None
            if decision.get("x") is not None and decision.get("y") is not None:
                try:
                    mapped_pt = map_normalized_point(decision["x"], decision["y"], width, height)
                except ValueError as exc:
                    return TaskEnvelope(
                        job_id=job_id,
                        capability="vision.computer_use",
                        status="failed",
                        verified=False,
                        error=str(exc),
                        summary=str(exc),
                    )

            sig = f"{act}:{mapped_pt}:{shot.get('hash', '')}"
            if sig == last_sig:
                repeat_count += 1
            else:
                last_sig = sig
                repeat_count = 1
            if repeat_count >= 3:
                return TaskEnvelope(
                    job_id=job_id,
                    capability="vision.computer_use",
                    status="partial",
                    verified=False,
                    evidence={"steps_taken": step, "reason": "stuck_loop"},
                    error="Stopped visual loop after 3 identical unchanged actions.",
                    summary="Visual fallback stopped (screen unchanged).",
                )

            if self._action_fn is not None:
                await self._action_fn({"action": act, "point": mapped_pt, "text": decision.get("text"), "label": label})
            await asyncio.sleep(0)

        return TaskEnvelope(
            job_id=job_id,
            capability="vision.computer_use",
            status="partial",
            verified=False,
            evidence={"steps_taken": budget, "reason": "max_steps"},
            error=f"Visual loop exhausted max_steps={budget}.",
            summary=f"Visual fallback reached step budget ({budget}).",
        )

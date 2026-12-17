"""Local sanitized workflow/skill memory stored in OS standard user data directory."""

from __future__ import annotations

import json
import os
import re
import sys
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from adapters.base import get_beamleap_paths

_SENSITIVE_ARG_KEYS = frozenset(
    {
        "password",
        "token",
        "bridge_token",
        "api_key",
        "secret",
        "otp",
        "image_b64",
        "content",
        "body",
    }
)
_GOAL_CLEAN_RE = re.compile(r"[^a-z0-9\s]+")


def _normalize_goal(goal: str) -> str:
    return " ".join(_GOAL_CLEAN_RE.sub(" ", goal.lower()).split())


def _sanitize_args(args: dict[str, Any]) -> dict[str, Any]:
    """Strip sensitive values and long raw contents before persisting workflow templates."""
    cleaned: dict[str, Any] = {}
    for k, v in args.items():
        if k.lower() in _SENSITIVE_ARG_KEYS:
            cleaned[k] = f"<{k}>"
        elif isinstance(v, str) and len(v) > 200:
            cleaned[k] = v[:120] + "..."
        elif isinstance(v, dict):
            cleaned[k] = _sanitize_args(v)
        else:
            cleaned[k] = v
    return cleaned


@dataclass(slots=True)
class SavedWorkflow:
    id: str
    goal: str
    normalized_goal: str
    steps: list[dict[str, Any]] = field(default_factory=list)
    layers_used: list[str] = field(default_factory=list)
    run_count: int = 1
    updated_at: float = field(default_factory=time.time)

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "goal": self.goal,
            "normalized_goal": self.normalized_goal,
            "steps": self.steps,
            "layers_used": self.layers_used,
            "run_count": self.run_count,
            "updated_at": self.updated_at,
        }


class WorkflowMemory:
    """Stores abstract successful multi-step workflows locally without sensitive payloads."""

    def __init__(self, storage_path: Path | None = None, *, max_entries: int = 100) -> None:
        self.storage_path = storage_path or get_beamleap_paths().workflows_file
        self.max_entries = max_entries

    def _load_raw(self) -> list[dict[str, Any]]:
        if not self.storage_path.is_file():
            return []
        try:
            data = json.loads(self.storage_path.read_text(encoding="utf-8"))
            return data if isinstance(data, list) else []
        except Exception:
            return []

    def _save_raw(self, entries: list[dict[str, Any]]) -> None:
        self.storage_path.parent.mkdir(parents=True, exist_ok=True)
        self.storage_path.write_text(json.dumps(entries[: self.max_entries], indent=2), encoding="utf-8")
        if sys.platform != "win32":
            try:
                os.chmod(self.storage_path, 0o600)
            except OSError:
                pass

    def list_workflows(self) -> list[dict[str, Any]]:
        return self._load_raw()

    def clear_workflows(self) -> None:
        self._save_raw([])

    def delete_workflow(self, workflow_id: str) -> bool:
        entries = self._load_raw()
        filtered = [e for e in entries if e.get("id") != workflow_id]
        if len(filtered) == len(entries):
            return False
        self._save_raw(filtered)
        return True

    def save_workflow(
        self,
        goal: str,
        steps: list[dict[str, Any]],
        layers_used: list[str] | None = None,
    ) -> dict[str, Any]:
        norm = _normalize_goal(goal)
        sanitized_steps = [
            {
                "tool": str(s.get("tool") or ""),
                "app_name": s.get("app_name"),
                "description": s.get("description"),
                "args": _sanitize_args(dict(s.get("args") or {})),
            }
            for s in steps
        ]
        entries = self._load_raw()
        for entry in entries:
            if entry.get("normalized_goal") == norm:
                entry["steps"] = sanitized_steps
                entry["layers_used"] = list(dict.fromkeys(layers_used or []))
                entry["run_count"] = int(entry.get("run_count") or 1) + 1
                entry["updated_at"] = time.time()
                self._save_raw(entries)
                return entry

        record = SavedWorkflow(
            id=uuid.uuid4().hex[:10],
            goal=goal,
            normalized_goal=norm,
            steps=sanitized_steps,
            layers_used=list(dict.fromkeys(layers_used or [])),
        ).to_dict()
        entries.insert(0, record)
        self._save_raw(entries)
        return record

    def find_matching(self, goal: str) -> dict[str, Any] | None:
        norm = _normalize_goal(goal)
        if not norm:
            return None
        for entry in self._load_raw():
            if entry.get("normalized_goal") == norm:
                return entry
        return None

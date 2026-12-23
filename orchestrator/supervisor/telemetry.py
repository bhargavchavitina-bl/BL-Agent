"""Privacy-first local-only telemetry JSONL recorder with bounded rotation & summary metrics."""

from __future__ import annotations

import json
import math
import os
import time
from pathlib import Path
from typing import Any

from orchestrator.supervisor.env_caps import get_app_data_dir

MAX_TELEMETRY_BYTES = 2 * 1024 * 1024  # ~2 MB rotation cap
MAX_KEEP_RECORDS = 2000


def is_telemetry_disabled() -> bool:
    return os.environ.get("DISABLE_TELEMETRY", "").strip().lower() in {"1", "true", "yes", "on"}


def classify_error_category(status: str, error: str | None) -> str:
    if status == "success":
        return "none"
    err_low = str(error or "").lower()
    if status == "blocked":
        if "not installed" in err_low or "missing" in err_low or "not found" in err_low and "pip install" in err_low:
            return "missing_dep"
        return "blocked_guard"
    if "timed out" in err_low or "timeout" in err_low:
        return "timeout"
    if status == "awaiting_user" or "sign in" in err_low or "qr" in err_low or "oauth" in err_low:
        return "auth_needed"
    if status == "awaiting_approval":
        return "awaiting_approval"
    if status == "not_implemented":
        return "not_implemented"
    if status == "cancelled":
        return "cancelled"
    return "error" if status == "failed" else "none"


def _p95(values: list[float]) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    idx = max(0, min(len(ordered) - 1, math.ceil(len(ordered) * 0.95) - 1))
    return round(ordered[idx], 2)


class LocalTelemetry:
    """Append-only local metrics recorder storing zero utterances, bodies, URLs, or secrets."""

    def __init__(self, file_path: Path | str | None = None, *, max_bytes: int = MAX_TELEMETRY_BYTES) -> None:
        self.file_path = Path(file_path).expanduser() if file_path else (get_app_data_dir() / "telemetry.jsonl")
        self.max_bytes = max(1024, int(max_bytes))

    def _rotate_if_needed(self) -> None:
        if not self.file_path.is_file():
            return
        try:
            if self.file_path.stat().st_size <= self.max_bytes:
                return
            lines = self.file_path.read_text(encoding="utf-8", errors="ignore").splitlines()
            keep = lines[-(MAX_KEEP_RECORDS // 2) :]
            self.file_path.write_text("\n".join(keep) + ("\n" if keep else ""), encoding="utf-8")
        except OSError:
            pass

    def record(
        self,
        *,
        pack: str,
        capability: str,
        status: str,
        verified: bool,
        duration_ms: float,
        used_fallback: bool = False,
        error: str | None = None,
    ) -> None:
        """Persist a single privacy-safe metric record (NO prompts, bodies, or secrets)."""
        if is_telemetry_disabled():
            return
        entry = {
            "timestamp": round(time.time(), 3),
            "pack": str(pack or "unknown"),
            "capability": str(capability or "unknown"),
            "status": str(status or "unknown"),
            "verified": bool(verified),
            "duration_ms": round(max(0.0, float(duration_ms)), 2),
            "used_fallback": bool(used_fallback),
            "error_category": classify_error_category(str(status or ""), error),
        }
        try:
            self.file_path.parent.mkdir(parents=True, exist_ok=True)
            self._rotate_if_needed()
            with self.file_path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(entry) + "\n")
        except OSError:
            pass

    def get_summary(self, *, window_hours: float = 24.0) -> dict[str, Any]:
        """Compute per-pack totals, status breakdown, fallback rate, avg & p95 latency."""
        cutoff = time.time() - max(0.0, float(window_hours)) * 3600.0
        records: list[dict[str, Any]] = []
        if self.file_path.is_file():
            for line in self.file_path.read_text(encoding="utf-8", errors="ignore").splitlines():
                if not line.strip():
                    continue
                try:
                    item = json.loads(line)
                    if float(item.get("timestamp") or 0.0) >= cutoff:
                        records.append(item)
                except Exception:
                    continue

        by_pack: dict[str, dict[str, Any]] = {}
        all_latencies: list[float] = []
        fallback_total = 0

        for r in records:
            pack = str(r.get("pack") or "unknown")
            st = str(r.get("status") or "unknown")
            dur = float(r.get("duration_ms") or 0.0)
            all_latencies.append(dur)
            if r.get("used_fallback"):
                fallback_total += 1
            bucket = by_pack.setdefault(
                pack,
                {
                    "total": 0,
                    "success": 0,
                    "verified": 0,
                    "partial": 0,
                    "blocked": 0,
                    "awaiting": 0,
                    "failed": 0,
                    "fallbacks": 0,
                    "_lat": [],
                },
            )
            bucket["total"] += 1
            bucket["_lat"].append(dur)
            if r.get("used_fallback"):
                bucket["fallbacks"] += 1
            if r.get("verified"):
                bucket["verified"] += 1
            if st == "success":
                bucket["success"] += 1
            elif st == "partial":
                bucket["partial"] += 1
            elif st == "blocked":
                bucket["blocked"] += 1
            elif st in {"awaiting_approval", "awaiting_user"}:
                bucket["awaiting"] += 1
            elif st == "failed":
                bucket["failed"] += 1

        clean_packs: dict[str, dict[str, Any]] = {}
        for pname, b in sorted(by_pack.items()):
            lats = b.pop("_lat")
            b["avg_ms"] = round(sum(lats) / len(lats), 2) if lats else 0.0
            b["p95_ms"] = _p95(lats)
            b["fallback_rate"] = round(b["fallbacks"] / b["total"], 3) if b["total"] else 0.0
            clean_packs[pname] = b

        total = len(records)
        return {
            "window_hours": window_hours,
            "total_calls": total,
            "fallback_rate": round(fallback_total / total, 3) if total else 0.0,
            "avg_ms": round(sum(all_latencies) / total, 2) if total else 0.0,
            "p95_ms": _p95(all_latencies),
            "packs": clean_packs,
        }

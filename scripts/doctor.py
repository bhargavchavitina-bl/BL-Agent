"""Portable zero-secret diagnostic CLI: python scripts/doctor.py [--json] [--smoke]."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sqlite3
import sys
import tempfile
from pathlib import Path
from typing import Any

# Ensure repo root is importable when run directly as `python scripts/doctor.py`
_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))


def _check_writable(directory: Path) -> bool:
    try:
        directory.mkdir(parents=True, exist_ok=True)
        probe = directory / ".doctor_write_test"
        probe.write_text("ok", encoding="utf-8")
        probe.unlink(missing_ok=True)
        return True
    except OSError:
        return False


def _install_hints(caps: dict[str, Any]) -> list[str]:
    hints: list[str] = []
    py = sys.executable
    if not caps.get("has_playwright"):
        hints.append(f"{py} -m pip install playwright")
    if not caps.get("has_docx") or not caps.get("has_openpyxl") or not caps.get("has_pptx"):
        hints.append(f"{py} -m pip install python-docx openpyxl python-pptx")
    if not caps.get("has_ffmpeg") or not caps.get("has_ffprobe"):
        if sys.platform == "win32":
            hints.append("winget install --id Gyan.FFmpeg -e")
        elif sys.platform == "darwin":
            hints.append("brew install ffmpeg")
        else:
            hints.append("sudo apt-get install -y ffmpeg")
    if not caps.get("has_faster_whisper"):
        hints.append(f"{py} -m pip install faster-whisper")
    return hints


def _check_mcp_config() -> dict[str, Any]:
    from orchestrator.packs.mcp_pack.config import default_mcp_config_path, load_mcp_servers

    cfg_path = default_mcp_config_path()
    if not cfg_path.is_file():
        return {"present": False, "server_count": 0, "server_names": [], "errors": []}
    servers, errs = load_mcp_servers(cfg_path)
    return {
        "present": True,
        "server_count": len(servers),
        "server_names": [s.name for s in servers],
        "errors": errs,
    }


def _check_scheduler_db(app_dir: Path) -> dict[str, Any]:
    db_path = app_dir / "scheduler.db"
    if not db_path.is_file():
        return {"present": False, "ok": True}
    try:
        with sqlite3.connect(str(db_path)) as conn:
            res = conn.execute("PRAGMA integrity_check").fetchone()
            return {"present": True, "ok": bool(res and res[0] == "ok")}
    except Exception as exc:
        return {"present": True, "ok": False, "error": str(exc)}


def _check_telemetry(app_dir: Path) -> dict[str, Any]:
    tel_path = app_dir / "telemetry.jsonl"
    if not tel_path.is_file():
        return {"present": False, "size_bytes": 0, "line_count": 0}
    try:
        size = tel_path.stat().st_size
        lines = sum(1 for ln in tel_path.read_text(encoding="utf-8", errors="ignore").splitlines() if ln.strip())
        return {"present": True, "size_bytes": size, "line_count": lines}
    except OSError:
        return {"present": True, "size_bytes": 0, "line_count": 0}


def _check_protected_files() -> dict[str, Any]:
    if not (_REPO_ROOT / ".git").exists():
        return {"status": "skipped", "reason": "not_a_git_repo"}
    try:
        from scripts.check_protected_files import classify_changes, collect_changed_files

        changed = collect_changed_files(cwd=_REPO_ROOT)
        frozen, warnings = classify_changes(changed)
        return {
            "status": "fail" if frozen else "ok",
            "frozen_hits": frozen,
            "warning_hits": warnings,
            "changed_count": len(changed),
        }
    except Exception as exc:
        return {"status": "skipped", "reason": str(exc)}


async def _run_smoke_checks() -> dict[str, Any]:
    from orchestrator.security.foreground_guard import ForegroundSnapshot, assert_safe_keyboard_target
    from orchestrator.supervisor import ArtifactBus, Supervisor, TaskEnvelope, Verifier
    from orchestrator.supervisor.voice_bridge import format_spoken_reply

    checks: dict[str, bool] = {}
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        td = Path(tmp)
        bus = ArtifactBus()
        sup = Supervisor(
            artifact_bus=bus,
            workspace_dir=td / "ws",
            scheduler_db_path=td / "sched.db",
            telemetry_path=td / "tel.jsonl",
            mcp_config_path=td / "no_mcp.json",
            log_startup=False,
        )
        checks["supervisor_init"] = len(sup.router.list_packs()) >= 7

        # ArtifactBus session isolation
        bus.register("s-a", "note", "test", "ref-1", artifact_id="art_1")
        checks["artifact_isolation"] = bus.get("s-a", "art_1") is not None and bus.get("s-b", "art_1") is None

        # Verifier fake-SUCCESS downgrade
        downgraded = Verifier.verify_step(TaskEnvelope(job_id="j1", capability="x", status="success", verified=False))
        checks["verifier_downgrade"] = downgraded.status == "partial"

        # foreground_guard HUD fail-closed
        hud_snap = ForegroundSnapshot(
            process_name="msedge.exe",
            window_title="Voice Computer Agent HUD",
            url="https://bl-agent.onrender.com/",
            tab_title="Voice Computer Agent HUD",
            is_browser=True,
            readable=True,
        )
        allowed, _, _ = assert_safe_keyboard_target(expected_app="whatsapp", snapshot=hud_snap)
        checks["foreground_guard_hud"] = allowed is False

        # Scheduler temp DB round-trip
        task = sup.scheduler.create(
            session_id="smoke",
            label="dry-run",
            capability="supervisor.capabilities",
            trigger_type="interval",
            interval_sec=60,
        )
        checks["scheduler_roundtrip"] = any(t["task_id"] == task["task_id"] for t in sup.scheduler.list_tasks("smoke"))

        # voice_bridge sanitization
        spoken = format_spoken_reply(
            TaskEnvelope(job_id="j2", capability="x", status="failed", verified=False, error="Key AIzaSyFAKEKEY1234567890abcdef")
        )
        checks["voice_redaction"] = "AIzaSyFAKEKEY" not in spoken
        await sup.close()

    return {"ok": all(checks.values()), "checks": checks}


def collect_report(*, run_smoke: bool = False) -> dict[str, Any]:
    from orchestrator.supervisor.env_caps import (
        get_app_data_dir,
        get_workspace_dir,
        probe_local_capabilities,
    )

    app_dir = get_app_data_dir()
    ws_dir = get_workspace_dir()
    caps = probe_local_capabilities(force_refresh=True, cdp_timeout_s=0.3)

    report: dict[str, Any] = {
        "python_executable": sys.executable,
        "python_version": sys.version.split()[0],
        "platform": sys.platform,
        "in_venv": sys.prefix != sys.base_prefix,
        "app_data_dir": str(app_dir),
        "app_data_writable": _check_writable(app_dir),
        "workspace_dir": str(ws_dir),
        "workspace_writable": _check_writable(ws_dir),
        "capabilities": caps,
        "env_flags": {
            "DISABLE_MANAGED_BROWSER": os.environ.get("DISABLE_MANAGED_BROWSER", "").lower() in {"1", "true", "yes"},
            "ENABLE_VISION_COMPUTER_USE": os.environ.get("ENABLE_VISION_COMPUTER_USE", "").lower() in {"1", "true", "yes"},
            "DISABLE_TELEMETRY": os.environ.get("DISABLE_TELEMETRY", "").lower() in {"1", "true", "yes"},
        },
        "mcp_config": _check_mcp_config(),
        "scheduler_db": _check_scheduler_db(app_dir),
        "telemetry": _check_telemetry(app_dir),
        "protected_files": _check_protected_files(),
        "install_hints": _install_hints(caps),
    }
    if run_smoke:
        report["smoke"] = asyncio.run(_run_smoke_checks())
    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Portable zero-secret diagnostic CLI for Voice Computer Agent.")
    parser.add_argument("--json", action="store_true", help="Emit JSON report.")
    parser.add_argument("--smoke", action="store_true", help="Run side-effect-free in-memory smoke checks.")
    args = parser.parse_args(argv)

    report = collect_report(run_smoke=args.smoke)
    if args.json:
        print(json.dumps(report, indent=2))
    else:
        caps = report["capabilities"]
        print(f"Python: {report['python_version']} ({report['python_executable']}) | venv={report['in_venv']}")
        print(f"Platform: {report['platform']} | browser={caps.get('default_browser')} | cdp={bool(caps.get('cdp_endpoint'))}")
        print(f"Dirs: app_data_writable={report['app_data_writable']} | workspace_writable={report['workspace_writable']}")
        print(
            "Libs: "
            f"playwright={caps.get('has_playwright')} | pywin32={caps.get('has_pywin32')} | "
            f"docx={caps.get('has_docx')} | openpyxl={caps.get('has_openpyxl')} | pptx={caps.get('has_pptx')} | "
            f"ffmpeg={caps.get('has_ffmpeg')} | whisper={caps.get('has_faster_whisper')} | wsl={caps.get('has_wsl')}"
        )
        print(
            f"Stores: mcp_servers={report['mcp_config']['server_count']} | "
            f"scheduler_ok={report['scheduler_db']['ok']} | "
            f"telemetry_lines={report['telemetry']['line_count']}"
        )
        print(f"Protected files: {report['protected_files']['status']}")
        if "smoke" in report:
            print(f"Smoke checks: ok={report['smoke']['ok']} {report['smoke']['checks']}")
        if report["install_hints"]:
            print("Optional install hints:")
            for h in report["install_hints"]:
                print(f"  - {h}")

    smoke_ok = report.get("smoke", {}).get("ok", True)
    prot_ok = report["protected_files"]["status"] != "fail"
    return 0 if (smoke_ok and prot_ok) else 1


if __name__ == "__main__":
    raise SystemExit(main())

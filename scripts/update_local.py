#!/usr/bin/env python3
"""Safe second-laptop update & preflight helper (stdlib-first, zero secret leaks).

Never reads, prints, overwrites, resets, or deletes:
  - device_session.json
  - user_profile.json
  - mcp_servers.json
  - scheduler.db
  - browser_profile/
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

PROTECTED_LOCAL_NAMES: tuple[str, ...] = (
    "device_session.json",
    "user_profile.json",
    "mcp_servers.json",
    "scheduler.db",
    "browser_profile",
)


def _get_app_data_dir() -> Path:
    """Resolve OS-appropriate app data dir via env_caps (fallback stdlib)."""
    try:
        from orchestrator.supervisor.env_caps import get_app_data_dir

        return get_app_data_dir()
    except Exception:
        if sys.platform == "win32":
            base = os.environ.get("LOCALAPPDATA", "").strip()
            return (Path(base) if base else Path.home() / "AppData" / "Local") / "bl-agent"
        if sys.platform == "darwin":
            return Path.home() / "Library" / "Application Support" / "bl-agent"
        xdg = os.environ.get("XDG_DATA_HOME", "").strip()
        return (Path(xdg) if xdg else Path.home() / ".local" / "share") / "bl-agent"


def _inspect_mcp_count(path: Path) -> int | None:
    """Count configured MCP servers without printing URLs, commands, or env names."""
    if not path.is_file():
        return None
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return None
    entries = raw.get("servers") if isinstance(raw, dict) else raw
    if not isinstance(entries, list):
        return None
    return len(entries)


def inspect_local_state(app_dir: Path | None = None) -> dict[str, Any]:
    target = Path(app_dir) if app_dir is not None else _get_app_data_dir()
    device_session = target / "device_session.json"
    user_profile = target / "user_profile.json"
    mcp_cfg = target / "mcp_servers.json"
    sched_db = target / "scheduler.db"
    browser_dir = target / "browser_profile"

    return {
        "platform": sys.platform,
        "python_executable": sys.executable,
        "app_data_dir_exists": target.is_dir(),
        "files": {
            "device_session.json": {
                "present": device_session.is_file(),
                "preserved": True,
            },
            "user_profile.json": {
                "present": user_profile.is_file(),
                "preserved": True,
            },
            "mcp_servers.json": {
                "present": mcp_cfg.is_file(),
                "server_count": _inspect_mcp_count(mcp_cfg),
                "preserved": True,
            },
            "scheduler.db": {
                "present": sched_db.is_file(),
                "preserved": True,
            },
            "browser_profile": {
                "present": browser_dir.is_dir(),
                "preserved": True,
            },
        },
    }


def _check_git_repo(repo_root: Path) -> dict[str, Any]:
    if not (repo_root / ".git").exists():
        return {"is_git_repo": False, "dirty_files": [], "protected_dirty": []}
    if shutil.which("git") is None:
        return {"is_git_repo": True, "git_missing": True, "dirty_files": [], "protected_dirty": []}

    proc = subprocess.run(
        ["git", "status", "--porcelain"],
        cwd=str(repo_root),
        shell=False,
        capture_output=True,
        text=True,
        check=False,
    )
    dirty: list[str] = []
    if proc.returncode == 0:
        for line in proc.stdout.splitlines():
            if len(line) >= 4:
                dirty.append(line[3:].strip())
    protected_hits = [
        f for f in dirty if any(name in f for name in (*PROTECTED_LOCAL_NAMES, "local_bridge.py", "requirements-local.txt"))
    ]
    return {
        "is_git_repo": True,
        "git_missing": False,
        "dirty_files": dirty,
        "protected_dirty": protected_hits,
    }


def _run_step(cmd: list[str], cwd: Path) -> dict[str, Any]:
    proc = subprocess.run(
        cmd,
        cwd=str(cwd),
        shell=False,
        capture_output=True,
        text=True,
        check=False,
    )
    return {
        "cmd": cmd,
        "returncode": proc.returncode,
        "ok": proc.returncode == 0,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Safely inspect or fast-forward update a local Desktop Agent install without touching pairing or profile data."
    )
    parser.add_argument(
        "--check",
        action="store_true",
        help="Read-only preflight check (default when --apply is not passed).",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Show planned update & verification commands without running them.",
    )
    parser.add_argument(
        "--apply",
        action="store_true",
        help="Run git pull --ff-only (when clean) followed by doctor.py --smoke and setup_optional.py --check.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit machine-readable JSON summary.",
    )
    args = parser.parse_args(argv)

    mode = "apply" if (args.apply and not args.dry_run and not args.check) else ("dry-run" if args.dry_run else "check")
    local_state = inspect_local_state()
    git_state = _check_git_repo(REPO_ROOT)

    planned_commands: list[list[str]] = []
    if git_state.get("is_git_repo") and not git_state.get("git_missing"):
        planned_commands.append(["git", "pull", "--ff-only"])
    planned_commands.append([sys.executable, str(REPO_ROOT / "scripts" / "doctor.py"), "--smoke"])
    planned_commands.append([sys.executable, str(REPO_ROOT / "scripts" / "setup_optional.py"), "--check"])

    report: dict[str, Any] = {
        "mode": mode,
        "local_state": local_state,
        "git_state": {
            "is_git_repo": git_state.get("is_git_repo", False),
            "dirty_count": len(git_state.get("dirty_files", [])),
            "protected_dirty": git_state.get("protected_dirty", []),
        },
        "planned_commands": planned_commands,
        "preserved_files": list(PROTECTED_LOCAL_NAMES),
    }

    exit_code = 0
    if mode == "apply":
        if git_state.get("protected_dirty"):
            report["blocked_reason"] = (
                "Refusing to apply update: uncommitted edits touch protected/user files."
            )
            exit_code = 1
        else:
            step_results: list[dict[str, Any]] = []
            for cmd in planned_commands:
                res = _run_step(cmd, REPO_ROOT)
                step_results.append(res)
                if not res["ok"]:
                    exit_code = 1
                    break
            report["results"] = step_results

    if args.json:
        print(json.dumps(report, indent=2))
        return exit_code

    print(f"Local Update Helper | os={local_state['platform']} | mode={mode}")
    print(f"Python: {local_state['python_executable']}")
    print("Preserved local state (never read for secrets, never modified):")
    for fname, info in local_state["files"].items():
        extra = ""
        if fname == "mcp_servers.json" and info.get("server_count") is not None:
            extra = f" (servers={info['server_count']})"
        print(f"  - {fname}: {'present' if info['present'] else 'absent'}{extra}")

    if report["git_state"]["is_git_repo"]:
        print(f"Git repo: dirty_files={report['git_state']['dirty_count']}")
        if report["git_state"]["protected_dirty"]:
            print(f"  WARN protected/user dirty: {', '.join(report['git_state']['protected_dirty'])}")
    else:
        print("Git repo: not a git checkout")

    if mode in {"check", "dry-run"}:
        print("Planned update commands:")
        for cmd in planned_commands:
            print(f"  {' '.join(cmd)}")
        if mode == "check":
            print("Read-only check complete. Pass --dry-run to preview or --apply to execute.")
    elif report.get("blocked_reason"):
        print(f"BLOCKED: {report['blocked_reason']}")
    else:
        print("Apply results:")
        for res in report.get("results", []):
            print(f"  [{'OK' if res['ok'] else 'FAIL'}] {' '.join(res['cmd'])}")

    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())

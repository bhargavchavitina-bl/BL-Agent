"""Standalone CI/local guard failing if any strictly frozen file is modified in git diff."""

from __future__ import annotations

import argparse
import subprocess
import sys
from pathlib import Path

FROZEN_EXACT: frozenset[str] = frozenset(
    {
        "local_bridge.py",
        "client/src/components/ConnectLaptopModal.tsx",
        "client/src/components/StartupLoader.tsx",
        "requirements-local.txt",
    }
)

FROZEN_PREFIXES: tuple[str, ...] = (
    "installer/",
    ".github/workflows/",
)

REVIEW_WARNING_EXACT: frozenset[str] = frozenset(
    {
        "orchestrator/cloud_server.py",
        "client/src/network/wsClient.ts",
        "client/src/App.tsx",
    }
)


def _normalize_path(raw: str) -> str:
    return raw.strip().replace("\\", "/")


def _git_diff_names(args: list[str], cwd: Path | None = None) -> set[str]:
    proc = subprocess.run(
        ["git", *args],
        cwd=str(cwd) if cwd else None,
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        raise RuntimeError(proc.stderr.strip() or f"git {' '.join(args)} failed (code={proc.returncode})")
    return {_normalize_path(line) for line in proc.stdout.splitlines() if line.strip()}


def collect_changed_files(*, base: str | None = None, cwd: Path | None = None) -> set[str]:
    changed = _git_diff_names(
        ["diff", "--name-only", base] if base else ["diff", "--name-only"],
        cwd=cwd,
    )
    changed |= _git_diff_names(["diff", "--cached", "--name-only"], cwd=cwd)
    return changed


def classify_changes(changed_files: set[str]) -> tuple[list[str], list[str]]:
    frozen_hits: list[str] = []
    warning_hits: list[str] = []
    for rel in sorted(changed_files):
        norm = _normalize_path(rel)
        if norm in FROZEN_EXACT or any(norm.startswith(prefix) for prefix in FROZEN_PREFIXES):
            frozen_hits.append(norm)
        elif norm in REVIEW_WARNING_EXACT:
            warning_hits.append(norm)
    return frozen_hits, warning_hits


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Verify that no frozen connection/pairing/installer files were modified."
    )
    parser.add_argument(
        "--base",
        default=None,
        help="Optional git ref to diff against (e.g. origin/main or HEAD~1).",
    )
    args = parser.parse_args(argv)

    try:
        changed = collect_changed_files(base=args.base)
    except RuntimeError as exc:
        print(f"ERROR: Could not inspect git diff: {exc}", file=sys.stderr)
        return 2

    frozen_hits, warning_hits = classify_changes(changed)

    if warning_hits:
        print("WARNING: Sensitive shared files changed — manually verify pairing/WS/auth code is untouched:")
        for path in warning_hits:
            print(f"  [WARN] {path}")

    if frozen_hits:
        print("ERROR: Strictly frozen files were modified:", file=sys.stderr)
        for path in frozen_hits:
            print(f"  [FROZEN] {path}", file=sys.stderr)
        return 1

    print(f"OK: No frozen files modified ({len(changed)} changed file(s) checked).")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

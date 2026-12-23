#!/usr/bin/env python3
"""Opt-in cross-OS optional-pack installer (stdlib-only, zero silent installs).

Usage:
    python scripts/setup_optional.py --check
    python scripts/setup_optional.py --pack office --dry-run
    python scripts/setup_optional.py --pack browser --yes
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import shutil
import subprocess
import sys
from typing import Any


def _ffmpeg_install_cmd(platform: str) -> list[str]:
    if platform == "win32":
        return ["winget", "install", "--id", "Gyan.FFmpeg", "-e"]
    if platform == "darwin":
        return ["brew", "install", "ffmpeg"]
    return ["sudo", "apt-get", "install", "-y", "ffmpeg"]


PACK_SPECS: dict[str, dict[str, Any]] = {
    "office": {
        "description": "Local Word (.docx), Excel (.xlsx), and PowerPoint (.pptx) editing",
        "pip_packages": ["python-docx", "openpyxl", "python-pptx"],
        "imports": ["docx", "openpyxl", "pptx"],
        "binaries": [],
        "notes": [],
    },
    "browser": {
        "description": "Playwright managed browser DOM automation",
        "pip_packages": ["playwright"],
        "imports": ["playwright"],
        "binaries": [],
        "notes": [
            f"Optional bundled Chromium (only if needed): {sys.executable} -m playwright install chromium"
        ],
    },
    "email": {
        "description": "Gmail API OAuth + OS keyring credential storage",
        "pip_packages": ["google-api-python-client", "google-auth-oauthlib", "keyring"],
        "imports": ["googleapiclient", "google_auth_oauthlib", "keyring"],
        "binaries": [],
        "notes": [],
    },
    "media": {
        "description": "FFmpeg/ffprobe video & audio editing (+ optional faster-whisper transcription)",
        "pip_packages": ["faster-whisper"],
        "imports": ["faster_whisper"],
        "binaries": ["ffmpeg", "ffprobe"],
        "notes": [
            "Pure FFmpeg editing works without faster-whisper; install faster-whisper only for offline transcription."
        ],
    },
    "mcp": {
        "description": "External Model Context Protocol (MCP) client bridge",
        "pip_packages": ["mcp"],
        "imports": ["mcp"],
        "binaries": [],
        "notes": [],
    },
}


def _has_module(name: str) -> bool:
    try:
        return importlib.util.find_spec(name) is not None
    except Exception:
        return False


def _has_binary(name: str) -> bool:
    return shutil.which(name) is not None


def inspect_pack(pack_name: str, *, platform: str | None = None) -> dict[str, Any]:
    plat = platform or sys.platform
    spec = PACK_SPECS[pack_name]
    mod_status = {m: _has_module(m) for m in spec["imports"]}
    bin_status = {b: _has_binary(b) for b in spec["binaries"]}
    commands: list[list[str]] = []

    if spec["pip_packages"]:
        commands.append([sys.executable, "-m", "pip", "install", *spec["pip_packages"]])
    if pack_name == "media" and any(not ok for ok in bin_status.values()):
        commands.insert(0, _ffmpeg_install_cmd(plat))

    missing_mods = [m for m, ok in mod_status.items() if not ok]
    missing_bins = [b for b, ok in bin_status.items() if not ok]
    ready = not missing_mods and not missing_bins
    return {
        "pack": pack_name,
        "description": spec["description"],
        "ready": ready,
        "imports": mod_status,
        "binaries": bin_status,
        "missing_imports": missing_mods,
        "missing_binaries": missing_bins,
        "commands": commands,
        "notes": list(spec["notes"]),
    }


def _selected_packs(arg_pack: str) -> list[str]:
    if arg_pack == "all":
        return list(PACK_SPECS.keys())
    return [arg_pack]


def _run_commands(commands: list[list[str]]) -> tuple[bool, list[dict[str, Any]]]:
    results: list[dict[str, Any]] = []
    all_ok = True
    for cmd in commands:
        # Strict shell=False execution with argument list only
        proc = subprocess.run(cmd, shell=False, check=False)
        ok = proc.returncode == 0
        results.append({"cmd": cmd, "returncode": proc.returncode, "ok": ok})
        if not ok:
            all_ok = False
    return all_ok, results


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Check or explicitly install optional Desktop Agent packs (never modifies requirements-local.txt)."
    )
    parser.add_argument(
        "--check",
        action="store_true",
        help="Read-only capability check (default when --yes is not passed).",
    )
    parser.add_argument(
        "--pack",
        choices=[*PACK_SPECS.keys(), "all"],
        default="all",
        help="Optional pack to inspect or install.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Print exact commands without executing them.",
    )
    parser.add_argument(
        "--yes",
        action="store_true",
        help="Explicit opt-in required to execute installation commands.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit machine-readable JSON output.",
    )
    args = parser.parse_args(argv)

    packs = _selected_packs(args.pack)
    report: dict[str, Any] = {
        "platform": sys.platform,
        "python_executable": sys.executable,
        "mode": "install" if (args.yes and not args.dry_run and not args.check) else ("dry-run" if args.dry_run else "check"),
        "packs": [inspect_pack(p) for p in packs],
    }

    do_install = bool(args.yes) and not bool(args.dry_run) and not bool(args.check)
    exit_code = 0

    if do_install:
        exec_results: dict[str, Any] = {}
        for item in report["packs"]:
            if item["ready"]:
                exec_results[item["pack"]] = {"skipped": True, "reason": "already_installed"}
                continue
            ok, cmd_res = _run_commands(item["commands"])
            post = inspect_pack(item["pack"])
            exec_results[item["pack"]] = {
                "skipped": False,
                "commands_ok": ok,
                "results": cmd_res,
                "post_ready": post["ready"],
                "post_missing_imports": post["missing_imports"],
                "post_missing_binaries": post["missing_binaries"],
            }
            if not ok:
                exit_code = 1
        report["install_results"] = exec_results

    if args.json:
        print(json.dumps(report, indent=2))
        return exit_code

    print(f"Optional Pack Setup | os={report['platform']} | python={report['python_executable']} | mode={report['mode']}")
    for item in report["packs"]:
        badge = "READY" if item["ready"] else "MISSING"
        print(f"\n[{badge}] {item['pack']} — {item['description']}")
        for m, ok in item["imports"].items():
            print(f"  module {m}: {'ok' if ok else 'missing'}")
        for b, ok in item["binaries"].items():
            print(f"  binary {b}: {'ok' if ok else 'missing'}")
        if not item["ready"] or args.dry_run:
            for cmd in item["commands"]:
                print(f"  cmd: {' '.join(cmd)}")
        for note in item["notes"]:
            print(f"  note: {note}")

    if not do_install and not args.dry_run:
        print("\nRead-only check complete. Pass --pack <name> --dry-run to preview or --pack <name> --yes to install.")
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())

"""Deterministic validation tests for v2.1 distribution scripts, MCP templates, and docs."""

from __future__ import annotations

import json
import re
import subprocess
import sys
from pathlib import Path
from typing import Any
from unittest.mock import patch

import orchestrator.supervisor  # noqa: F401
from orchestrator.packs.mcp_pack.config import load_mcp_servers
from scripts import update_local

REPO_ROOT = Path(__file__).resolve().parent.parent

_FORBIDDEN_PORTABILITY_TOKENS = (
    "C:\\Users\\",
    "bharg",
    "C:\\Python314",
)
_SECRET_PREFIX_RE = re.compile(
    r"(?:AIza[0-9A-Za-z_-]{16,}|AQ\.[0-9A-Za-z._-]{16,}|sk-[0-9A-Za-z_-]{20,}|ghp_[0-9A-Za-z]{20,})"
)


def test_mcp_example_template_valid_disabled_and_secret_free() -> None:
    tpl_path = REPO_ROOT / "docs" / "templates" / "mcp_servers.example.json"
    assert tpl_path.is_file()

    configs, errors = load_mcp_servers(tpl_path)
    assert errors == []
    assert len(configs) >= 2
    assert all(cfg.enabled is False for cfg in configs)
    transports = {cfg.transport for cfg in configs}
    assert transports == {"stdio", "http"}

    raw_text = tpl_path.read_text(encoding="utf-8")
    assert _SECRET_PREFIX_RE.search(raw_text) is None


def test_update_local_check_and_dry_run_preserve_files_and_hide_secrets(tmp_path: Path) -> None:
    dev_file = tmp_path / "device_session.json"
    prof_file = tmp_path / "user_profile.json"
    mcp_file = tmp_path / "mcp_servers.json"

    dev_bytes = b'{"bridge_token": "SUPER_SECRET_DEVICE_TOKEN_XYZ"}\n'
    prof_bytes = b'{"full_name": "Demo User", "secret_note": "PRIVATE_PROFILE_VAL_999"}\n'
    mcp_bytes = b'{"servers": [{"name": "s1", "transport": "stdio", "command": "echo", "args": [], "enabled": false}]}\n'

    dev_file.write_bytes(dev_bytes)
    prof_file.write_bytes(prof_bytes)
    mcp_file.write_bytes(mcp_bytes)

    with patch.object(update_local, "_get_app_data_dir", return_value=tmp_path):
        state = update_local.inspect_local_state()
        assert state["files"]["device_session.json"]["present"] is True
        assert state["files"]["user_profile.json"]["present"] is True
        assert state["files"]["mcp_servers.json"]["server_count"] == 1
        dumped = json.dumps(state)
        assert "SUPER_SECRET_DEVICE_TOKEN_XYZ" not in dumped
        assert "PRIVATE_PROFILE_VAL_999" not in dumped

    # Subprocess --check and --dry-run exit cleanly and never alter files
    for flag in ("--check", "--dry-run"):
        proc = subprocess.run(
            [sys.executable, str(REPO_ROOT / "scripts" / "update_local.py"), flag, "--json"],
            shell=False,
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 0
        assert "SUPER_SECRET_DEVICE_TOKEN_XYZ" not in proc.stdout
        assert "PRIVATE_PROFILE_VAL_999" not in proc.stdout
        payload = json.loads(proc.stdout)
        assert payload["mode"] == ("dry-run" if flag == "--dry-run" else "check")

    assert dev_file.read_bytes() == dev_bytes
    assert prof_file.read_bytes() == prof_bytes
    assert mcp_file.read_bytes() == mcp_bytes


def test_docs_and_update_script_portability_and_secret_hygiene() -> None:
    targets: list[Path] = [
        REPO_ROOT / "README.md",
        REPO_ROOT / "scripts" / "update_local.py",
    ]
    for p in (REPO_ROOT / "docs").rglob("*"):
        if p.is_file() and p.suffix in {".md", ".json"}:
            targets.append(p)

    for path in targets:
        text = path.read_text(encoding="utf-8")
        for tok in _FORBIDDEN_PORTABILITY_TOKENS:
            assert tok not in text, f"Hardcoded token '{tok}' found in {path}"
        assert _SECRET_PREFIX_RE.search(text) is None, f"Secret-like prefix found in {path}"


def test_update_local_cross_platform_mocked_check(tmp_path: Path) -> None:
    for plat in ("win32", "darwin", "linux"):
        with (
            patch.object(sys, "platform", plat),
            patch.object(update_local, "_get_app_data_dir", return_value=tmp_path),
            patch.object(update_local, "_check_git_repo", return_value={"is_git_repo": False, "dirty_files": [], "protected_dirty": []}),
        ):
            rc = update_local.main(["--check", "--json"])
            assert rc == 0

"""Tests for AppIndexer fuzzy matching and sub-10ms lookup latency."""

from __future__ import annotations

import time
from pathlib import Path

from orchestrator.core.app_indexer import AppIndexer, normalize_app_name
from orchestrator.core.event_types import AppEntry


def test_normalize_app_name() -> None:
    assert normalize_app_name("Visual Studio Code (User)") == "visual studio code user"
    assert normalize_app_name("Google-Chrome!!") == "google chrome"


def test_fuzzy_app_matching_under_10ms(tmp_path: Path) -> None:
    # Create mock shortcuts and skip-worthy files
    (tmp_path / "Visual Studio Code.lnk").write_text("", encoding="utf-8")
    (tmp_path / "Slack.lnk").write_text("", encoding="utf-8")
    (tmp_path / "Uninstall Slack.lnk").write_text("", encoding="utf-8")
    (tmp_path / "ReadMe.lnk").write_text("", encoding="utf-8")

    indexer = AppIndexer(extra_dirs=[tmp_path], include_builtins=True)
    count = indexer.build_index_sync(include_system_scan=False)
    assert count >= 15

    # Uninstaller / readme should be skipped from the index
    indexed_names = [e.normalized_name for e in indexer.list_entries()]
    assert all("uninstall" not in name for name in indexed_names)
    assert all("readme" not in name for name in indexed_names)
    assert indexer.resolve("ReadMe") is None

    # Queries should resolve accurately and in <10ms
    queries = [
        ("VS Code", "Visual Studio Code"),
        ("vscode", "Visual Studio Code"),
        ("visual studio code", "Visual Studio Code"),
        ("chrome", "Google Chrome"),
        ("notepad", "Notepad"),
        ("slak", "Slack"),
        ("mail", "Mail"),
    ]
    for query, expected_name in queries:
        t0 = time.perf_counter()
        match = indexer.resolve(query)
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        assert match is not None, f"Expected match for {query!r}"
        assert match.name == expected_name, f"{query!r} resolved to {match.name!r}, expected {expected_name!r}"
        assert elapsed_ms < 10.0, f"Lookup for {query!r} took {elapsed_ms:.2f}ms (>= 10ms)"


def test_register_custom_apps_and_search() -> None:
    indexer = AppIndexer(include_builtins=False)
    indexer.build_index_sync(include_system_scan=False)
    indexer.register_custom_apps(
        [
            AppEntry(
                name="Obsidian",
                normalized_name="obsidian",
                launch_target=r"C:\Apps\Obsidian.exe",
                launch_type="exe",
                aliases=["notes", "second brain"],
                process_hint="Obsidian.exe",
            )
        ]
    )

    hit = indexer.resolve("second brain")
    assert hit is not None
    assert hit.name == "Obsidian"
    assert hit.launch_target == r"C:\Apps\Obsidian.exe"

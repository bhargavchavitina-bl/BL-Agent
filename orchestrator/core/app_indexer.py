"""Installed desktop app, shortcut, and URI scheme indexer for <10ms fuzzy lookup."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import sys
import time
from pathlib import Path
from typing import Iterable

from rapidfuzz import fuzz, process

from orchestrator.core.event_types import AppEntry

logger = logging.getLogger(__name__)

_NON_ALNUM_RE = re.compile(r"[^a-z0-9\s]+")
_MULTI_SPACE_RE = re.compile(r"\s+")

# Common aliases & Windows URI handlers to guarantee reliable matching out of the box
BUILTIN_WINDOWS_APPS: list[tuple[str, str, str, list[str], str]] = [
    ("Notepad", "notepad.exe", "exe", ["note pad", "text editor"], "notepad.exe"),
    ("Calculator", "calc.exe", "exe", ["calc"], "CalculatorApp.exe"),
    ("Paint", "mspaint.exe", "exe", ["ms paint"], "mspaint.exe"),
    ("File Explorer", "explorer.exe", "exe", ["explorer", "files", "my computer"], "explorer.exe"),
    ("Command Prompt", "cmd.exe", "exe", ["cmd", "command line"], "cmd.exe"),
    ("Windows PowerShell", "powershell.exe", "exe", ["powershell"], "powershell.exe"),
    ("Windows Terminal", "wt.exe", "exe", ["terminal", "wt"], "WindowsTerminal.exe"),
    ("Task Manager", "taskmgr.exe", "exe", ["task manager"], "Taskmgr.exe"),
    ("Settings", "ms-settings:", "uri", ["windows settings", "system settings"], "SystemSettings.exe"),
    ("Microsoft Store", "ms-windows-store:", "uri", ["store", "windows store"], "WinStore.App.exe"),
    ("Mail", "mailto:", "uri", ["email", "mail app"], "olk.exe"),
    ("Visual Studio Code", "code", "exe", ["vs code", "vscode", "code"], "Code.exe"),
    ("Google Chrome", "chrome.exe", "exe", ["chrome", "browser"], "chrome.exe"),
    ("Microsoft Edge", "msedge.exe", "exe", ["edge"], "msedge.exe"),
    ("Microsoft Word", "winword.exe", "exe", ["word", "ms word"], "WINWORD.EXE"),
    ("Microsoft Excel", "excel.exe", "exe", ["excel", "ms excel"], "EXCEL.EXE"),
    ("Microsoft PowerPoint", "powerpnt.exe", "exe", ["powerpoint", "ms powerpoint"], "POWERPNT.EXE"),
    ("Outlook", "olk.exe", "exe", ["microsoft outlook", "mail"], "olk.exe"),
    ("Spotify", "spotify:", "uri", ["spotify", "music"], "Spotify.exe"),
    ("WhatsApp", "whatsapp:", "uri", ["whatsapp"], "WhatsApp.exe"),
    ("Google Pay", "https://pay.google.com", "uri", ["gpay", "google pay"], "chrome.exe"),
]

DYNAMIC_ALIASES: dict[str, list[str]] = {
    "visual studio code": ["vs code", "vscode", "code"],
    "google chrome": ["chrome", "browser"],
    "microsoft edge": ["edge"],
    "outlook": ["mail", "email", "outlook new", "outlook classic"],
    "outlook (new)": ["mail", "email", "outlook"],
    "windows terminal": ["terminal", "wt"],
    "mozilla firefox": ["firefox"],
    "slack": ["slack"],
    "discord": ["discord"],
    "zoom": ["zoom"],
    "obsidian": ["obsidian"],
    "notion": ["notion"],
    "vlc media player": ["vlc"],
    "spotify": ["spotify"],
    "whatsapp": ["whatsapp", "whats app", "what's app"],
    "instagram": ["insta", "ig", "instagram"],
    "facebook": ["fb", "messenger", "facebook"],
    "twitter": ["x", "twitter"],
    "x": ["twitter", "x"],
    "notepad": ["note pad"],
    "microsoft word": ["word", "ms word", "winword"],
}


def normalize_app_name(name: str) -> str:
    """Normalize app name for consistent fuzzy matching."""
    cleaned = _NON_ALNUM_RE.sub(" ", name.lower())
    return _MULTI_SPACE_RE.sub(" ", cleaned).strip()


class AppIndexer:
    """Indexes Start Menu shortcuts, Registry App Paths, UWP apps, URI handlers, and custom dirs."""

    def __init__(
        self,
        extra_dirs: Iterable[Path] | None = None,
        match_threshold: float = 62.0,
        include_builtins: bool = True,
        cache_ttl_s: float = 600.0,
    ) -> None:
        self._extra_dirs = list(extra_dirs or [])
        self._match_threshold = match_threshold
        self._include_builtins = include_builtins
        self._cache_ttl_s = max(10.0, float(cache_ttl_s))
        self._entries: dict[str, AppEntry] = {}
        self._search_corpus: list[tuple[str, str]] = []
        self._last_build_ms: float = 0.0
        self._last_built_at: float = 0.0

    def is_stale(self) -> bool:
        return self._last_built_at <= 0.0 or (time.time() - self._last_built_at) >= self._cache_ttl_s

    def ensure_fresh_sync(self, *, force: bool = False) -> int:
        if force or self.is_stale():
            return self.build_index_sync(include_system_scan=(sys.platform == "win32"))
        return len(self._entries)

    @property
    def count(self) -> int:
        return len(self._entries)

    @property
    def last_build_ms(self) -> float:
        return self._last_build_ms

    def list_entries(self) -> list[AppEntry]:
        return list(self._entries.values())

    def add_entry(self, entry: AppEntry) -> None:
        key = entry.normalized_name or normalize_app_name(entry.name)
        if not key:
            return

        existing = self._entries.get(key)
        if existing is not None:
            merged_aliases = sorted(set(existing.aliases + entry.aliases))
            if existing.source == "builtin" and entry.source != "builtin":
                entry.aliases = merged_aliases
                self._entries[key] = entry
            else:
                existing.aliases = merged_aliases
                if not existing.process_hint and entry.process_hint:
                    existing.process_hint = entry.process_hint
        else:
            self._entries[key] = entry

    def _rebuild_corpus(self) -> None:
        corpus: list[tuple[str, str]] = []
        for key, entry in self._entries.items():
            corpus.append((entry.normalized_name, key))
            for alias in entry.aliases:
                norm_alias = normalize_app_name(alias)
                if norm_alias and norm_alias != entry.normalized_name:
                    corpus.append((norm_alias, key))
        self._search_corpus = corpus

    def _default_shortcut_dirs(self) -> list[Path]:
        dirs: list[Path] = []
        appdata = os.environ.get("APPDATA")
        programdata = os.environ.get("ProgramData")
        userprofile = os.environ.get("USERPROFILE")
        if appdata:
            dirs.append(Path(appdata) / "Microsoft" / "Windows" / "Start Menu" / "Programs")
        if programdata:
            dirs.append(Path(programdata) / "Microsoft" / "Windows" / "Start Menu" / "Programs")
        if userprofile:
            dirs.append(Path(userprofile) / "Desktop")
        dirs.extend(self._extra_dirs)
        return [d for d in dirs if d.exists()]

    def _scan_shortcuts_sync(self, directories: list[Path]) -> list[AppEntry]:
        found: list[AppEntry] = []
        skip_terms = ("uninstall", "readme", "help", "documentation", "manual", "license", "website")
        for base_dir in directories:
            try:
                for path in base_dir.rglob("*"):
                    if not path.is_file():
                        continue
                    suffix = path.suffix.lower()
                    if suffix not in {".lnk", ".exe", ".url", ".appref-ms"}:
                        continue
                    stem = path.stem.strip()
                    norm = normalize_app_name(stem)
                    if not norm or any(term in norm for term in skip_terms):
                        continue
                    aliases = list(DYNAMIC_ALIASES.get(norm, []))
                    launch_type = "lnk" if suffix == ".lnk" else ("exe" if suffix == ".exe" else "custom")
                    process_hint = path.name if suffix == ".exe" else None
                    found.append(
                        AppEntry(
                            name=stem,
                            normalized_name=norm,
                            launch_target=str(path),
                            launch_type=launch_type,
                            source="start_menu",
                            aliases=aliases,
                            process_hint=process_hint,
                        )
                    )
            except OSError as exc:
                logger.debug("Skipping directory %s: %s", base_dir, exc)
        return found

    def _scan_registry_app_paths_sync(self) -> list[AppEntry]:
        if sys.platform != "win32":
            return []
        import winreg

        entries: list[AppEntry] = []
        roots = [
            (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths"),
            (winreg.HKEY_CURRENT_USER, r"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths"),
        ]
        for hive, subkey in roots:
            try:
                with winreg.OpenKey(hive, subkey) as key:
                    i = 0
                    while True:
                        try:
                            exe_name = winreg.EnumKey(key, i)
                            i += 1
                        except OSError:
                            break
                        try:
                            with winreg.OpenKey(key, exe_name) as app_key:
                                target, _ = winreg.QueryValueEx(app_key, "")
                        except OSError:
                            continue
                        if not target:
                            continue
                        target_clean = str(target).strip().strip('"')
                        stem = Path(exe_name).stem
                        norm = normalize_app_name(stem)
                        if not norm:
                            continue
                        entries.append(
                            AppEntry(
                                name=stem,
                                normalized_name=norm,
                                launch_target=target_clean,
                                launch_type="exe",
                                source="registry",
                                aliases=[exe_name.lower(), *DYNAMIC_ALIASES.get(norm, [])],
                                process_hint=exe_name,
                            )
                        )
            except OSError:
                continue
        return entries

    def _scan_uwp_apps_sync(self) -> list[AppEntry]:
        if sys.platform != "win32":
            return []
        import subprocess

        entries: list[AppEntry] = []
        try:
            proc = subprocess.run(
                [
                    "powershell",
                    "-NoProfile",
                    "-NonInteractive",
                    "-Command",
                    "Get-StartApps | Select-Object Name,AppID | ConvertTo-Json -Compress",
                ],
                capture_output=True,
                text=True,
                timeout=4.0,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            if proc.returncode != 0 or not proc.stdout.strip():
                return []
            raw = json.loads(proc.stdout)
            if isinstance(raw, dict):
                raw = [raw]
            for item in raw:
                name = str(item.get("Name") or "").strip()
                app_id = str(item.get("AppID") or "").strip()
                norm = normalize_app_name(name)
                if not norm or not app_id:
                    continue
                entries.append(
                    AppEntry(
                        name=name,
                        normalized_name=norm,
                        launch_target=f"shell:AppsFolder\\{app_id}",
                        launch_type="uwp",
                        source="start_apps",
                        aliases=list(DYNAMIC_ALIASES.get(norm, [])),
                    )
                )
        except Exception as exc:
            logger.debug("Get-StartApps skipped: %s", exc)
        return entries

    def build_index_sync(self, include_system_scan: bool = True) -> int:
        t0 = time.perf_counter()
        self._entries.clear()

        if self._include_builtins:
            for name, target, ltype, aliases, proc_hint in BUILTIN_WINDOWS_APPS:
                self.add_entry(
                    AppEntry(
                        name=name,
                        normalized_name=normalize_app_name(name),
                        launch_target=target,
                        launch_type=ltype,  # type: ignore[arg-type]
                        source="builtin",
                        aliases=aliases,
                        process_hint=proc_hint,
                    )
                )

        if include_system_scan:
            for entry in self._scan_registry_app_paths_sync():
                self.add_entry(entry)
            for entry in self._scan_shortcuts_sync(self._default_shortcut_dirs()):
                self.add_entry(entry)
            for entry in self._scan_uwp_apps_sync():
                self.add_entry(entry)
        elif self._extra_dirs:
            for entry in self._scan_shortcuts_sync(self._extra_dirs):
                self.add_entry(entry)

        self._rebuild_corpus()
        self._last_build_ms = (time.perf_counter() - t0) * 1000.0
        self._last_built_at = time.time()
        logger.info("Indexed %d apps in %.1f ms", len(self._entries), self._last_build_ms)
        return len(self._entries)

    async def build_index(self, include_system_scan: bool = True) -> int:
        return await asyncio.to_thread(self.build_index_sync, include_system_scan)

    def register_custom_apps(self, entries: Iterable[AppEntry]) -> None:
        for entry in entries:
            self.add_entry(entry)
        self._rebuild_corpus()

    def search(self, query: str, limit: int = 5) -> list[tuple[AppEntry, float]]:
        norm_query = normalize_app_name(query)
        if not norm_query or not self._search_corpus:
            return []

        if norm_query in self._entries:
            return [(self._entries[norm_query], 100.0)]

        exact_hits: list[tuple[AppEntry, float]] = []
        for term, key in self._search_corpus:
            if term == norm_query:
                exact_hits.append((self._entries[key], 100.0))
        if exact_hits:
            return exact_hits[:limit]

        choices = [term for term, _ in self._search_corpus]
        matches = process.extract(
            norm_query,
            choices,
            scorer=fuzz.WRatio,
            limit=max(limit * 3, 10),
        )

        best_by_key: dict[str, float] = {}
        for _, score, idx in matches:
            key = self._search_corpus[idx][1]
            term = self._search_corpus[idx][0]
            adjusted = float(score)
            if norm_query in term.split():
                adjusted = min(100.0, adjusted + 4.0)
            if key not in best_by_key or adjusted > best_by_key[key]:
                best_by_key[key] = adjusted

        ranked = sorted(best_by_key.items(), key=lambda kv: kv[1], reverse=True)
        return [
            (self._entries[key], score)
            for key, score in ranked[:limit]
            if score >= self._match_threshold
        ]

    def resolve(self, query: str) -> AppEntry | None:
        results = self.search(query, limit=1)
        return results[0][0] if results else None

"""Portable media resolver, binary discovery, security guards, and ffprobe wrapper."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

from orchestrator.supervisor.artifact_bus import ArtifactBus
from orchestrator.supervisor.env_caps import get_workspace_dir

_SENSITIVE_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"(?:^|[\\/])\.env(?:\.|$)", re.IGNORECASE),
    re.compile(r"(?:^|[\\/])\.ssh(?:[\\/]|$)", re.IGNORECASE),
    re.compile(r"device_session\.json", re.IGNORECASE),
    re.compile(r"user_profile\.json", re.IGNORECASE),
    re.compile(r"gmail_(?:client|token)\.json", re.IGNORECASE),
    re.compile(r"credentials.*\.json$", re.IGNORECASE),
    re.compile(r"login\s+data", re.IGNORECASE),
    re.compile(r"(?:^|[\\/])cookies(?:\.sqlite)?$", re.IGNORECASE),
    re.compile(r"\.(?:pem|key|p12|pfx)$", re.IGNORECASE),
)

_VIDEO_EXTS = {".mp4", ".mov", ".mkv", ".avi", ".webm", ".m4v", ".wmv"}
_AUDIO_EXTS = {".mp3", ".wav", ".m4a", ".aac", ".flac", ".ogg"}
_MEDIA_EXTS = _VIDEO_EXTS | _AUDIO_EXTS


def is_sensitive_media_path(raw: str | Path) -> bool:
    s = str(raw or "").strip()
    return any(p.search(s) for p in _SENSITIVE_PATTERNS)


def format_ffmpeg_install_hint() -> str:
    """Return OS-appropriate user-approved FFmpeg install command (never auto-run)."""
    if sys.platform == "win32":
        return "Install FFmpeg with: winget install --id Gyan.FFmpeg -e"
    if sys.platform == "darwin":
        return "Install FFmpeg with: brew install ffmpeg"
    return "Install FFmpeg with: sudo apt-get install -y ffmpeg"


def _common_binary_dirs() -> list[Path]:
    dirs: list[Path] = []
    if sys.platform == "win32":
        local_app = os.environ.get("LOCALAPPDATA", "").strip()
        if local_app:
            dirs.append(Path(local_app) / "Microsoft" / "WinGet" / "Links")
        pf = os.environ.get("PROGRAMFILES", "").strip()
        if pf:
            dirs.append(Path(pf) / "ffmpeg" / "bin")
    elif sys.platform == "darwin":
        dirs.extend([Path("/opt/homebrew/bin"), Path("/usr/local/bin")])
    else:
        dirs.extend([Path("/usr/bin"), Path("/usr/local/bin")])
    return dirs


def find_binary(name: str) -> str | None:
    """Resolve ffmpeg / ffprobe dynamically via env override, PATH, or common OS dirs."""
    env_key = f"{name.upper()}_PATH"
    override = os.environ.get(env_key, "").strip()
    if override and Path(override).is_file():
        return override
    found = shutil.which(name)
    if found:
        return found
    exe_name = f"{name}.exe" if sys.platform == "win32" else name
    for d in _common_binary_dirs():
        cand = d / exe_name
        if cand.is_file():
            return str(cand)
    return None


def approved_media_folders() -> dict[str, Path]:
    home = Path.home()
    return {
        "videos": home / "Videos",
        "downloads": home / "Downloads",
        "desktop": home / "Desktop",
        "pictures": home / "Pictures",
        "music": home / "Music",
        "workspace": get_workspace_dir(),
    }


def _latest_matching(folder: Path, *, exts: set[str], name_hint: str = "") -> Path | None:
    if not folder.is_dir():
        return None
    hint_low = name_hint.lower().strip()
    candidates = [
        p
        for p in folder.iterdir()
        if p.is_file()
        and p.suffix.lower() in exts
        and not is_sensitive_media_path(p)
        and (not hint_low or hint_low in p.name.lower())
    ]
    if not candidates:
        return None
    candidates.sort(key=lambda p: p.stat().st_mtime, reverse=True)
    return candidates[0]


def resolve_media(
    items: list[str] | tuple[str, ...] | None,
    *,
    session_id: str = "",
    artifact_bus: ArtifactBus | None = None,
    search_dirs: dict[str, Path] | None = None,
) -> tuple[str, list[Path], str]:
    """Resolve ArtifactBus IDs, explicit paths, and natural phrases safely.

    Returns (status, paths, error_message) where status is:
      "ok" | "blocked" | "not_found" | "awaiting_user"
    """
    if not items:
        return "not_found", [], "No input media specified."

    folders = search_dirs if search_dirs is not None else approved_media_folders()
    resolved: list[Path] = []

    for raw_item in items:
        token = str(raw_item or "").strip().strip('"')
        if not token:
            continue

        if is_sensitive_media_path(token):
            return "blocked", [], f"Refused to access sensitive path: '{token}'."
        if ".." in Path(token).parts:
            return "blocked", [], f"Blocked path traversal ('..'): '{token}'."

        low = token.lower()

        # 1. ArtifactBus ID (strictly session-isolated)
        if artifact_bus is not None and re.fullmatch(r"art_[A-Za-z0-9_-]+", token):
            if not session_id:
                return "blocked", [], f"Cannot resolve artifact '{token}' without session_id."
            ref = artifact_bus.resolve_ref(session_id, token)
            if not ref:
                return "not_found", [], f"Artifact '{token}' was not found in this session."
            if is_sensitive_media_path(ref):
                return "blocked", [], f"Refused sensitive artifact path: '{ref}'."
            p = Path(ref)
            if not p.is_file():
                return "not_found", [], f"Artifact '{token}' points to missing file: {ref}"
            resolved.append(p)
            continue

        # 2. Natural phrases
        if low in {"latest video", "last video", "recent video", "latest mp4"}:
            ext_filter = {".mp4"} if "mp4" in low else _VIDEO_EXTS
            found = None
            for key in ("videos", "downloads", "desktop", "workspace"):
                found = _latest_matching(folders.get(key, Path()), exts=ext_filter)
                if found is not None:
                    break
            if found is None:
                return "not_found", [], "No recent video found in Videos, Downloads, Desktop, or workspace."
            resolved.append(found)
            continue

        if low in {"latest screen recording", "last screen recording", "recent recording"}:
            found = None
            for key in ("videos", "downloads", "desktop", "pictures", "workspace"):
                found = _latest_matching(folders.get(key, Path()), exts=_VIDEO_EXTS, name_hint="record")
                if found is None:
                    found = _latest_matching(folders.get(key, Path()), exts=_VIDEO_EXTS, name_hint="screen")
                if found is not None:
                    break
            if found is None:
                return "not_found", [], "No recent screen recording found."
            resolved.append(found)
            continue

        m_latest_in = re.match(r"^(?:latest|last|recent)\s+(?:video|audio|media|file)\s+in\s+(videos|downloads|desktop|pictures|music|workspace)$", low)
        if m_latest_in:
            fk = m_latest_in.group(1)
            found = _latest_matching(folders.get(fk, Path()), exts=_MEDIA_EXTS)
            if found is None:
                return "not_found", [], f"No media file found in {fk}."
            resolved.append(found)
            continue

        m_in = re.match(r"^(.+?)\s+in\s+(videos|downloads|desktop|pictures|music|workspace)$", token, re.IGNORECASE)
        if m_in:
            fname = m_in.group(1).strip()
            fk = m_in.group(2).strip().lower()
            if is_sensitive_media_path(fname):
                return "blocked", [], f"Refused sensitive file: '{fname}'."
            base = folders.get(fk, Path())
            exact = base / fname
            if exact.is_file():
                resolved.append(exact)
                continue
            if base.is_dir():
                matches = [
                    p
                    for p in base.iterdir()
                    if p.is_file() and fname.lower() in p.name.lower() and not is_sensitive_media_path(p)
                ]
                if len(matches) == 1:
                    resolved.append(matches[0])
                    continue
                if len(matches) > 1:
                    return "awaiting_user", [], f"Multiple files match '{fname}' in {fk}: {', '.join(p.name for p in matches[:5])}."
            return "not_found", [], f"File '{fname}' not found in {fk}."

        # 3. Explicit path
        cand = Path(token).expanduser()
        if cand.is_file():
            if is_sensitive_media_path(cand.resolve()):
                return "blocked", [], f"Refused sensitive path: '{cand.name}'."
            resolved.append(cand.resolve())
            continue

        return "not_found", [], f"Media file not found: '{token}'."

    return "ok", resolved, ""


def _parse_fps(raw: str) -> float:
    s = str(raw or "").strip()
    if "/" in s:
        num, den = s.split("/", 1)
        try:
            d = float(den)
            return round(float(num) / d, 3) if d > 0 else 0.0
        except ValueError:
            return 0.0
    try:
        return round(float(s), 3)
    except ValueError:
        return 0.0


def parse_ffprobe_json(payload: dict[str, Any], *, size_bytes: int = 0) -> dict[str, Any]:
    """Normalize ffprobe JSON output into clean media metadata."""
    fmt = payload.get("format") or {}
    streams = list(payload.get("streams") or [])
    v_stream = next((s for s in streams if s.get("codec_type") == "video"), None)
    a_stream = next((s for s in streams if s.get("codec_type") == "audio"), None)

    dur_raw = fmt.get("duration") or (v_stream or {}).get("duration") or (a_stream or {}).get("duration") or 0.0
    try:
        duration_sec = round(float(dur_raw), 3)
    except (TypeError, ValueError):
        duration_sec = 0.0

    return {
        "duration_sec": duration_sec,
        "width": int((v_stream or {}).get("width") or 0),
        "height": int((v_stream or {}).get("height") or 0),
        "fps": _parse_fps(str((v_stream or {}).get("avg_frame_rate") or (v_stream or {}).get("r_frame_rate") or "0")),
        "video_codec": str((v_stream or {}).get("codec_name") or ""),
        "audio_codec": str((a_stream or {}).get("codec_name") or ""),
        "has_video": v_stream is not None,
        "has_audio": a_stream is not None,
        "size_bytes": int(size_bytes or fmt.get("size") or 0),
        "format_name": str(fmt.get("format_name") or ""),
    }


def probe_media(
    path: str | Path,
    *,
    ffprobe_path: str | None = None,
    timeout_s: float = 10.0,
    run_fn: Any = None,
) -> tuple[str, dict[str, Any], str]:
    """Run ffprobe strictly with shell=False arg list and return (status, info, error)."""
    p = Path(path)
    if not p.is_file():
        return "not_found", {}, f"File not found: {p}"
    size_bytes = p.stat().st_size
    if size_bytes <= 0:
        return "failed", {"size_bytes": 0}, f"File is empty (0 bytes): {p.name}"

    probe_bin = ffprobe_path or find_binary("ffprobe")
    if not probe_bin:
        return "blocked", {}, f"ffprobe not found. {format_ffmpeg_install_hint()}"

    cmd = [
        probe_bin,
        "-v",
        "quiet",
        "-print_format",
        "json",
        "-show_format",
        "-show_streams",
        str(p),
    ]
    runner = run_fn or subprocess.run
    try:
        proc = runner(cmd, capture_output=True, text=True, timeout=timeout_s, shell=False, check=False)
    except subprocess.TimeoutExpired:
        return "failed", {}, f"ffprobe timed out after {timeout_s:.1f}s."
    except Exception as exc:
        return "failed", {}, f"ffprobe execution failed: {exc}"

    if getattr(proc, "returncode", 1) != 0:
        return "failed", {"size_bytes": size_bytes}, f"Corrupt or non-media file: {p.name}"
    try:
        raw_json = json.loads(proc.stdout or "{}")
    except json.JSONDecodeError:
        return "failed", {"size_bytes": size_bytes}, f"Invalid ffprobe JSON for {p.name}"
    if not isinstance(raw_json, dict) or not (raw_json.get("streams") or raw_json.get("format")):
        return "failed", {"size_bytes": size_bytes}, f"No valid media streams found in {p.name}"
    return "ok", parse_ffprobe_json(raw_json, size_bytes=size_bytes), ""

"""Shared portable attachment resolver with ArtifactBus handoff & strict secret-file blocklist."""

from __future__ import annotations

import mimetypes
import os
import re
from pathlib import Path
from typing import Any

from orchestrator.supervisor.artifact_bus import ArtifactBus
from orchestrator.supervisor.env_caps import get_workspace_dir

_SENSITIVE_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"(?:^|[\\/])\.env(?:\.|$)", re.IGNORECASE),
    re.compile(r"(?:^|[\\/])\.ssh(?:[\\/]|$)", re.IGNORECASE),
    re.compile(r"device_session\.json", re.IGNORECASE),
    re.compile(r"user_profile\.json", re.IGNORECASE),
    re.compile(r"gmail_client\.json", re.IGNORECASE),
    re.compile(r"gmail_token\.json", re.IGNORECASE),
    re.compile(r"credentials.*\.json$", re.IGNORECASE),
    re.compile(r"token.*\.json$", re.IGNORECASE),
    re.compile(r"login\s+data", re.IGNORECASE),
    re.compile(r"(?:^|[\\/])cookies(?:\.sqlite)?$", re.IGNORECASE),
    re.compile(r"(?:id_rsa|id_ed25519|id_ecdsa|id_dsa)(?:\.|$)", re.IGNORECASE),
    re.compile(r"\.(?:pem|key|p12|pfx)$", re.IGNORECASE),
)

_IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp"}


def is_sensitive_attachment_path(raw_path: str | Path) -> bool:
    """Return True if path matches any secret/credential/cookie/private-key pattern."""
    s = str(raw_path or "").strip()
    return any(p.search(s) for p in _SENSITIVE_PATTERNS)


def _known_folders() -> dict[str, Path]:
    home = Path.home()
    return {
        "screenshots": home / "Pictures" / "Screenshots",
        "pictures": home / "Pictures",
        "downloads": home / "Downloads",
        "desktop": home / "Desktop",
        "documents": home / "Documents",
        "workspace": get_workspace_dir(),
    }


def _file_metadata(path: Path) -> dict[str, Any]:
    mime, _ = mimetypes.guess_type(str(path))
    return {
        "path": str(path),
        "filename": path.name,
        "size_bytes": path.stat().st_size if path.is_file() else 0,
        "mime_type": mime or "application/octet-stream",
    }


def _latest_file_in_dir(
    directory: Path,
    *,
    images_only: bool = False,
) -> Path | None:
    if not directory.is_dir():
        return None
    candidates = [
        p
        for p in directory.iterdir()
        if p.is_file()
        and not is_sensitive_attachment_path(p)
        and (not images_only or p.suffix.lower() in _IMAGE_EXTS)
    ]
    if not candidates:
        return None
    candidates.sort(key=lambda p: p.stat().st_mtime, reverse=True)
    return candidates[0]


def resolve_attachments(
    items: list[str] | tuple[str, ...] | None,
    *,
    session_id: str = "",
    artifact_bus: ArtifactBus | None = None,
    search_dirs: dict[str, Path] | None = None,
) -> tuple[str, list[dict[str, Any]], str]:
    """Resolve ArtifactBus IDs, explicit file paths, and natural phrases safely.

    Returns (status, resolved_list, error_message) where status is one of:
      "ok" | "blocked" | "not_found" | "awaiting_user"
    """
    if not items:
        return "ok", [], ""

    folders = search_dirs if search_dirs is not None else _known_folders()
    resolved: list[dict[str, Any]] = []

    for raw_item in items:
        token = str(raw_item or "").strip().strip('"')
        if not token:
            continue

        # 1. Security blocklist checked FIRST on raw token
        if is_sensitive_attachment_path(token):
            return "blocked", [], f"Refused to attach sensitive file: '{token}'."

        low = token.lower()

        # 2. ArtifactBus ID handoff (strictly scoped to caller's session_id!)
        if artifact_bus is not None and re.fullmatch(r"art_[A-Za-z0-9_-]+", token):
            if not session_id:
                return "blocked", [], f"Cannot resolve artifact '{token}' without a session_id."
            art_ref = artifact_bus.resolve_ref(session_id, token)
            if not art_ref:
                return "not_found", [], f"Artifact '{token}' was not found in this session."
            if is_sensitive_attachment_path(art_ref):
                return "blocked", [], f"Refused to attach sensitive artifact path: '{art_ref}'."
            art_path = Path(art_ref)
            if not art_path.is_file():
                return "not_found", [], f"Artifact '{token}' points to missing file: {art_ref}"
            meta = _file_metadata(art_path)
            meta["artifact_id"] = token
            resolved.append(meta)
            continue

        # 3. Natural phrases: "latest screenshot" / "last screenshot"
        if low in {"latest screenshot", "last screenshot", "recent screenshot"}:
            found = _latest_file_in_dir(folders.get("screenshots", Path.home() / "Pictures" / "Screenshots"), images_only=True)
            if found is None:
                found = _latest_file_in_dir(folders.get("pictures", Path.home() / "Pictures"), images_only=True)
            if found is None:
                return "not_found", [], "No screenshot found in Pictures/Screenshots."
            resolved.append(_file_metadata(found))
            continue

        # 4. "latest file in <folder>"
        m_latest = re.match(r"^(?:latest|last|recent)\s+file\s+in\s+(downloads|desktop|pictures|documents|screenshots|workspace)$", low)
        if m_latest:
            folder_key = m_latest.group(1)
            found = _latest_file_in_dir(folders.get(folder_key, Path.home() / folder_key.capitalize()))
            if found is None:
                return "not_found", [], f"No files found in {folder_key}."
            resolved.append(_file_metadata(found))
            continue

        # 5. "<name> in <folder>"
        m_in = re.match(r"^(.+?)\s+in\s+(downloads|desktop|pictures|documents|screenshots|workspace)$", token, re.IGNORECASE)
        if m_in:
            fname = m_in.group(1).strip()
            folder_key = m_in.group(2).strip().lower()
            if is_sensitive_attachment_path(fname):
                return "blocked", [], f"Refused to attach sensitive file: '{fname}'."
            base_dir = folders.get(folder_key, Path.home() / folder_key.capitalize())
            exact = base_dir / fname
            if exact.is_file():
                resolved.append(_file_metadata(exact))
                continue
            if base_dir.is_dir():
                matches = [
                    p
                    for p in base_dir.iterdir()
                    if p.is_file() and fname.lower() in p.name.lower() and not is_sensitive_attachment_path(p)
                ]
                if len(matches) == 1:
                    resolved.append(_file_metadata(matches[0]))
                    continue
                if len(matches) > 1:
                    names = ", ".join(p.name for p in matches[:5])
                    return "awaiting_user", [], f"Multiple files match '{fname}' in {folder_key}: {names}."
            return "not_found", [], f"File '{fname}' was not found in {folder_key}."

        # 6. Explicit file path
        explicit = Path(token).expanduser()
        if explicit.is_file():
            if is_sensitive_attachment_path(explicit.resolve()):
                return "blocked", [], f"Refused to attach sensitive file: '{explicit.name}'."
            resolved.append(_file_metadata(explicit.resolve()))
            continue

        return "not_found", [], f"Attachment file not found: '{token}'."

    return "ok", resolved, ""

"""Session-isolated versioned EDL JSON timeline store (non-destructive; supports undo)."""

from __future__ import annotations

import json
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from orchestrator.supervisor.env_caps import get_workspace_dir

SUPPORTED_EDL_OPS: frozenset[str] = frozenset(
    {
        "trim_range",
        "cut_range",
        "trim_silence",
        "concat",
        "reframe",
        "speed",
        "audio_mix",
        "burn_captions",
        "text_overlay",
        "watermark",
        "extract_audio",
        "convert_format",
    }
)


@dataclass(slots=True)
class EDLTimeline:
    project_id: str
    session_id: str
    version: int
    source_media: list[str]
    operations: list[dict[str, Any]] = field(default_factory=list)
    audio_tracks: list[dict[str, Any]] = field(default_factory=list)
    output: dict[str, Any] = field(default_factory=lambda: {"ext": "mp4", "codec": "libx264"})
    parent_version: int | None = None
    created_at: float = field(default_factory=time.time)

    def to_dict(self) -> dict[str, Any]:
        return {
            "project_id": self.project_id,
            "session_id": self.session_id,
            "version": self.version,
            "source_media": list(self.source_media),
            "audio_tracks": [dict(a) for a in self.audio_tracks],
            "operations": [dict(op) for op in self.operations],
            "output": dict(self.output),
            "parent_version": self.parent_version,
            "created_at": self.created_at,
        }

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "EDLTimeline":
        return cls(
            project_id=str(d["project_id"]),
            session_id=str(d["session_id"]),
            version=int(d["version"]),
            source_media=list(d.get("source_media") or []),
            audio_tracks=list(d.get("audio_tracks") or []),
            operations=list(d.get("operations") or []),
            output=dict(d.get("output") or {"ext": "mp4", "codec": "libx264"}),
            parent_version=d.get("parent_version"),
            created_at=float(d.get("created_at") or time.time()),
        )


def validate_edl_operations(operations: list[dict[str, Any]]) -> tuple[bool, str]:
    for op in operations:
        if not isinstance(op, dict):
            return False, "Each EDL operation must be a JSON object."
        kind = str(op.get("op") or op.get("type") or "").strip().lower()
        if kind not in SUPPORTED_EDL_OPS:
            return False, f"Unsupported EDL operation: '{kind}'."
    return True, "ok"


class EDLStore:
    """Stores declarative EDL JSON versions under <workspace>/media_projects/<project_id>/."""

    def __init__(self, workspace_dir: Path | None = None) -> None:
        self.workspace_dir = Path(workspace_dir) if workspace_dir else get_workspace_dir()

    def project_dir(self, project_id: str) -> Path:
        safe = "".join(c for c in str(project_id) if c.isalnum() or c in {"-", "_"}) or "proj"
        return self.workspace_dir / "media_projects" / safe

    def _version_file(self, project_id: str, version: int) -> Path:
        return self.project_dir(project_id) / f"edl_v{version}.json"

    def _pointer_file(self, project_id: str) -> Path:
        return self.project_dir(project_id) / "active_version.json"

    def _write_edl(self, edl: EDLTimeline) -> None:
        pdir = self.project_dir(edl.project_id)
        pdir.mkdir(parents=True, exist_ok=True)
        self._version_file(edl.project_id, edl.version).write_text(
            json.dumps(edl.to_dict(), indent=2),
            encoding="utf-8",
        )
        self._pointer_file(edl.project_id).write_text(
            json.dumps({"session_id": edl.session_id, "active_version": edl.version}),
            encoding="utf-8",
        )

    def create_project(
        self,
        *,
        session_id: str,
        source_media: list[str],
        operations: list[dict[str, Any]] | None = None,
        audio_tracks: list[dict[str, Any]] | None = None,
        output: dict[str, Any] | None = None,
        project_id: str | None = None,
    ) -> EDLTimeline:
        ops = list(operations or [])
        ok, err = validate_edl_operations(ops)
        if not ok:
            raise ValueError(err)
        pid = project_id or f"proj_{uuid.uuid4().hex[:8]}"
        edl = EDLTimeline(
            project_id=pid,
            session_id=str(session_id or "default"),
            version=1,
            source_media=[str(m) for m in source_media],
            operations=ops,
            audio_tracks=list(audio_tracks or []),
            output=dict(output or {"ext": "mp4", "codec": "libx264"}),
            parent_version=None,
        )
        self._write_edl(edl)
        return edl

    def list_versions(self, session_id: str, project_id: str) -> list[int]:
        pdir = self.project_dir(project_id)
        if not pdir.is_dir():
            return []
        versions: list[int] = []
        for f in pdir.glob("edl_v*.json"):
            try:
                data = json.loads(f.read_text(encoding="utf-8"))
                if data.get("session_id") == session_id:
                    versions.append(int(data["version"]))
            except Exception:
                continue
        return sorted(versions)

    def get_latest(self, session_id: str, project_id: str) -> EDLTimeline | None:
        ptr = self._pointer_file(project_id)
        if ptr.is_file():
            try:
                pdata = json.loads(ptr.read_text(encoding="utf-8"))
                if pdata.get("session_id") != session_id:
                    return None
                vfile = self._version_file(project_id, int(pdata["active_version"]))
                if vfile.is_file():
                    return EDLTimeline.from_dict(json.loads(vfile.read_text(encoding="utf-8")))
            except Exception:
                return None
        versions = self.list_versions(session_id, project_id)
        if not versions:
            return None
        vfile = self._version_file(project_id, versions[-1])
        return EDLTimeline.from_dict(json.loads(vfile.read_text(encoding="utf-8")))

    def patch_edl(
        self,
        *,
        session_id: str,
        project_id: str,
        add_operations: list[dict[str, Any]] | None = None,
        replace_operations: list[dict[str, Any]] | None = None,
        output: dict[str, Any] | None = None,
    ) -> EDLTimeline:
        cur = self.get_latest(session_id, project_id)
        if cur is None:
            raise FileNotFoundError(f"EDL project '{project_id}' not found for this session.")
        new_ops = list(replace_operations) if replace_operations is not None else list(cur.operations)
        if add_operations:
            ok, err = validate_edl_operations(add_operations)
            if not ok:
                raise ValueError(err)
            new_ops.extend(add_operations)
        elif replace_operations is not None:
            ok, err = validate_edl_operations(new_ops)
            if not ok:
                raise ValueError(err)

        all_versions = self.list_versions(session_id, project_id)
        next_v = (max(all_versions) if all_versions else cur.version) + 1
        updated = EDLTimeline(
            project_id=cur.project_id,
            session_id=cur.session_id,
            version=next_v,
            source_media=list(cur.source_media),
            operations=new_ops,
            audio_tracks=list(cur.audio_tracks),
            output=dict(output if output is not None else cur.output),
            parent_version=cur.version,
        )
        self._write_edl(updated)
        return updated

    def undo_edl(self, session_id: str, project_id: str) -> EDLTimeline | None:
        cur = self.get_latest(session_id, project_id)
        if cur is None or cur.parent_version is None:
            return None
        prev_file = self._version_file(project_id, cur.parent_version)
        if not prev_file.is_file():
            return None
        prev = EDLTimeline.from_dict(json.loads(prev_file.read_text(encoding="utf-8")))
        if prev.session_id != session_id:
            return None
        self._pointer_file(project_id).write_text(
            json.dumps({"session_id": session_id, "active_version": prev.version}),
            encoding="utf-8",
        )
        return prev

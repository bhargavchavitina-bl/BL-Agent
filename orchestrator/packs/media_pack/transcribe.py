"""Optional lazy faster-whisper transcription helper outputting SRT + JSON segments."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

from orchestrator.supervisor.artifact_bus import ArtifactBus
from orchestrator.supervisor.env_caps import format_install_hint
from orchestrator.supervisor.envelope import TaskEnvelope


def _fmt_srt_ts(sec: float) -> str:
    ms_total = max(0, int(round(sec * 1000)))
    hrs, rem = divmod(ms_total, 3_600_000)
    mins, rem = divmod(rem, 60_000)
    secs, ms = divmod(rem, 1000)
    return f"{hrs:02d}:{mins:02d}:{secs:02d},{ms:03d}"


def segments_to_srt(segments: list[dict[str, Any]]) -> str:
    blocks: list[str] = []
    for idx, seg in enumerate(segments, start=1):
        start_s = _fmt_srt_ts(float(seg.get("start") or 0.0))
        end_s = _fmt_srt_ts(float(seg.get("end") or 0.0))
        text = str(seg.get("text") or "").strip()
        blocks.append(f"{idx}\n{start_s} --> {end_s}\n{text}\n")
    return "\n".join(blocks)


async def transcribe_media(
    *,
    job_id: str,
    input_path: Path,
    output_dir: Path,
    session_id: str = "default",
    artifact_bus: ArtifactBus | None = None,
    model_size: str | None = None,
) -> TaskEnvelope:
    """Lazy-import faster_whisper, write .srt + .json, and register SRT in ArtifactBus."""
    try:
        from faster_whisper import WhisperModel  # type: ignore[import-not-found]
    except ImportError:
        hint = format_install_hint("faster-whisper")
        return TaskEnvelope(
            job_id=job_id,
            capability="media.transcribe",
            status="blocked",
            verified=False,
            error=f"Optional library 'faster-whisper' is not installed. Install with: {hint}",
            summary=f"Transcription unavailable — install with: {hint}",
        )

    size = model_size or os.environ.get("WHISPER_MODEL_SIZE", "base")
    model = WhisperModel(size)
    raw_segs, _info = model.transcribe(str(input_path))
    segments = [
        {"start": float(s.start), "end": float(s.end), "text": str(s.text).strip()}
        for s in raw_segs
    ]
    output_dir.mkdir(parents=True, exist_ok=True)
    srt_path = output_dir / f"{input_path.stem}.srt"
    json_path = output_dir / f"{input_path.stem}_transcript.json"
    srt_path.write_text(segments_to_srt(segments), encoding="utf-8")
    json_path.write_text(json.dumps(segments, indent=2), encoding="utf-8")

    artifacts: list[dict[str, Any]] = []
    if artifact_bus and session_id:
        art = artifact_bus.register(
            session_id,
            "text/srt",
            srt_path.name,
            str(srt_path),
            metadata={"segments": len(segments)},
        )
        artifacts.append({"id": art["id"], "kind": art["kind"], "label": art["label"], "ref": art["ref"]})

    return TaskEnvelope(
        job_id=job_id,
        capability="media.transcribe",
        status="success",
        verified=srt_path.is_file() and srt_path.stat().st_size > 0,
        evidence={"output_path": str(srt_path), "json_path": str(json_path), "segment_count": len(segments)},
        artifacts=artifacts,
        summary=f"Transcribed '{input_path.name}' ({len(segments)} segments).",
    )

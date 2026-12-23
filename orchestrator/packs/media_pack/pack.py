"""Phase 3 MediaPack registering all 9 media.* capabilities with AsyncJobQueue & ArtifactBus handoff."""

from __future__ import annotations

import asyncio
import logging
import subprocess
from pathlib import Path
from typing import Any

from orchestrator.packs.media_pack.edl_store import EDLStore
from orchestrator.packs.media_pack.ffmpeg_engine import (
    compile_ffmpeg_command,
    parse_ffmpeg_progress_line,
    parse_silencedetect_stderr,
    verify_rendered_output,
)
from orchestrator.packs.media_pack.media_resolver import (
    find_binary,
    format_ffmpeg_install_hint,
    probe_media,
    resolve_media,
)
from orchestrator.packs.media_pack.transcribe import transcribe_media
from orchestrator.supervisor.artifact_bus import ArtifactBus
from orchestrator.supervisor.envelope import TaskEnvelope
from orchestrator.supervisor.job_queue import AsyncJobQueue
from orchestrator.supervisor.router import CapabilityRouter

logger = logging.getLogger(__name__)


def _terminate_process_safely(proc: Any) -> None:
    if proc is None:
        return
    try:
        if proc.poll() is not None:
            return
        proc.terminate()
        try:
            proc.wait(timeout=1.5)
        except Exception:
            proc.kill()
    except Exception as exc:
        logger.debug("Subprocess terminate failed: %s", exc)


class MediaPack:
    """Portable non-destructive FFmpeg/ffprobe + lazy Whisper video/audio editing pack."""

    PACK_NAME = "media_pack"

    def __init__(
        self,
        *,
        artifact_bus: ArtifactBus | None = None,
        job_queue: AsyncJobQueue | None = None,
        workspace_dir: Path | str | None = None,
        probe_fn: Any = None,
        popen_fn: Any = None,
    ) -> None:
        self.artifact_bus = artifact_bus
        self.job_queue = job_queue or AsyncJobQueue()
        self.edl_store = EDLStore(Path(workspace_dir) if workspace_dir else None)
        self._probe_fn = probe_fn or probe_media
        self._popen_fn = popen_fn or subprocess.Popen
        self._active_procs: dict[str, Any] = {}

    def register(self, router: CapabilityRouter) -> None:
        router.register("media.probe", self.PACK_NAME, self.probe)
        router.register("media.transcribe", self.PACK_NAME, self.transcribe)
        router.register("media.detect_silence", self.PACK_NAME, self.detect_silence)
        router.register("media.edit_edl", self.PACK_NAME, self.edit_edl)
        router.register("media.undo_edit", self.PACK_NAME, self.undo_edit)
        router.register("media.render_preview", self.PACK_NAME, self.render_preview)
        router.register("media.export", self.PACK_NAME, self.export)
        router.register("media.job_status", self.PACK_NAME, self.job_status)
        router.register("media.cancel_job", self.PACK_NAME, self.cancel_job)

    async def probe(
        self,
        *,
        job_id: str,
        media: str | list[str],
        session_id: str = "default",
        **_kw: Any,
    ) -> TaskEnvelope:
        items = [media] if isinstance(media, str) else list(media)
        st, paths, err = resolve_media(items, session_id=session_id, artifact_bus=self.artifact_bus)
        if st != "ok":
            return TaskEnvelope(job_id=job_id, capability="media.probe", status=st, verified=False, error=err, summary=err)  # type: ignore[arg-type]
        pst, info, perr = self._probe_fn(paths[0])
        if pst != "ok":
            return TaskEnvelope(job_id=job_id, capability="media.probe", status=pst, verified=False, evidence=info, error=perr, summary=perr)  # type: ignore[arg-type]
        return TaskEnvelope(
            job_id=job_id,
            capability="media.probe",
            status="success",
            verified=True,
            evidence={"path": str(paths[0]), **info},
            summary=f"Probed '{paths[0].name}': {info.get('width')}x{info.get('height')}, {info.get('duration_sec')}s.",
        )

    async def transcribe(
        self,
        *,
        job_id: str,
        media: str | list[str],
        project_id: str | None = None,
        session_id: str = "default",
        model_size: str | None = None,
        **_kw: Any,
    ) -> TaskEnvelope:
        items = [media] if isinstance(media, str) else list(media)
        st, paths, err = resolve_media(items, session_id=session_id, artifact_bus=self.artifact_bus)
        if st != "ok":
            return TaskEnvelope(job_id=job_id, capability="media.transcribe", status=st, verified=False, error=err, summary=err)  # type: ignore[arg-type]
        out_dir = self.edl_store.project_dir(project_id or paths[0].stem)
        return await transcribe_media(
            job_id=job_id,
            input_path=paths[0],
            output_dir=out_dir,
            session_id=session_id,
            artifact_bus=self.artifact_bus,
            model_size=model_size,
        )

    async def detect_silence(
        self,
        *,
        job_id: str,
        media: str | list[str],
        threshold_db: float = -30.0,
        min_silence_sec: float = 0.5,
        padding_sec: float = 0.15,
        session_id: str = "default",
        run_fn: Any = None,
        **_kw: Any,
    ) -> TaskEnvelope:
        items = [media] if isinstance(media, str) else list(media)
        st, paths, err = resolve_media(items, session_id=session_id, artifact_bus=self.artifact_bus)
        if st != "ok":
            return TaskEnvelope(job_id=job_id, capability="media.detect_silence", status=st, verified=False, error=err, summary=err)  # type: ignore[arg-type]
        ffmpeg_bin = find_binary("ffmpeg")
        if not ffmpeg_bin and run_fn is None:
            hint = format_ffmpeg_install_hint()
            return TaskEnvelope(job_id=job_id, capability="media.detect_silence", status="blocked", verified=False, error=hint, summary=hint)
        pst, info, perr = self._probe_fn(paths[0])
        if pst != "ok":
            return TaskEnvelope(job_id=job_id, capability="media.detect_silence", status=pst, verified=False, error=perr, summary=perr)  # type: ignore[arg-type]
        if not info.get("has_audio"):
            return TaskEnvelope(
                job_id=job_id,
                capability="media.detect_silence",
                status="partial",
                verified=False,
                evidence={"keep_segments": [(0.0, float(info.get("duration_sec") or 0.0))]},
                summary="Input media has no audio stream; kept full duration.",
            )
        cmd = [
            ffmpeg_bin or "ffmpeg",
            "-i",
            str(paths[0]),
            "-af",
            f"silencedetect=noise={threshold_db:g}dB:d={min_silence_sec:g}",
            "-f",
            "null",
            "-",
        ]
        runner = run_fn or subprocess.run
        proc = runner(cmd, capture_output=True, text=True, shell=False, check=False, timeout=60)
        keep = parse_silencedetect_stderr(
            getattr(proc, "stderr", "") or "",
            float(info.get("duration_sec") or 0.0),
            padding_sec=padding_sec,
        )
        return TaskEnvelope(
            job_id=job_id,
            capability="media.detect_silence",
            status="success",
            verified=True,
            evidence={"keep_segments": keep, "duration_sec": info.get("duration_sec")},
            summary=f"Detected {len(keep)} non-silent segment(s) in '{paths[0].name}'.",
        )

    async def edit_edl(
        self,
        *,
        job_id: str,
        project_id: str | None = None,
        source_media: list[str] | str | None = None,
        operations: list[dict[str, Any]] | None = None,
        output: dict[str, Any] | None = None,
        overwrite_source: bool = False,
        approved: bool = False,
        session_id: str = "default",
        **_kw: Any,
    ) -> TaskEnvelope:
        if overwrite_source and not approved:
            return TaskEnvelope(
                job_id=job_id,
                capability="media.edit_edl",
                status="awaiting_approval",
                verified=False,
                error="Explicit approval required before overwriting source media.",
                summary="Awaiting approval before overwriting original media file.",
            )
        existing = self.edl_store.get_latest(session_id, project_id) if project_id else None
        try:
            if existing is None:
                items = [source_media] if isinstance(source_media, str) else list(source_media or [])
                st, paths, err = resolve_media(items, session_id=session_id, artifact_bus=self.artifact_bus)
                if st != "ok":
                    return TaskEnvelope(job_id=job_id, capability="media.edit_edl", status=st, verified=False, error=err, summary=err)  # type: ignore[arg-type]
                edl = self.edl_store.create_project(
                    session_id=session_id,
                    source_media=[str(p) for p in paths],
                    operations=operations,
                    output=output,
                    project_id=project_id,
                )
            else:
                edl = self.edl_store.patch_edl(
                    session_id=session_id,
                    project_id=existing.project_id,
                    add_operations=operations,
                    output=output,
                )
        except ValueError as exc:
            return TaskEnvelope(job_id=job_id, capability="media.edit_edl", status="failed", verified=False, error=str(exc), summary=str(exc))

        return TaskEnvelope(
            job_id=job_id,
            capability="media.edit_edl",
            status="success",
            verified=True,
            evidence={"project_id": edl.project_id, "version": edl.version, "operations": edl.operations},
            summary=f"Saved EDL '{edl.project_id}' v{edl.version} ({len(edl.operations)} operation(s)).",
        )

    async def undo_edit(
        self,
        *,
        job_id: str,
        project_id: str,
        session_id: str = "default",
        **_kw: Any,
    ) -> TaskEnvelope:
        prev = self.edl_store.undo_edl(session_id, project_id)
        if prev is None:
            return TaskEnvelope(
                job_id=job_id,
                capability="media.undo_edit",
                status="not_found",
                verified=False,
                error=f"No earlier version available to undo for '{project_id}'.",
                summary=f"Cannot undo '{project_id}' further.",
            )
        return TaskEnvelope(
            job_id=job_id,
            capability="media.undo_edit",
            status="success",
            verified=True,
            evidence={"project_id": prev.project_id, "version": prev.version, "operations": prev.operations},
            summary=f"Reverted '{prev.project_id}' to v{prev.version}.",
        )

    async def _submit_render(
        self,
        *,
        job_id: str,
        capability: str,
        project_id: str,
        proxy: bool,
        session_id: str,
        expected_duration_sec: float | None = None,
        overwrite_source: bool = False,
        approved: bool = False,
    ) -> TaskEnvelope:
        if overwrite_source and not approved:
            return TaskEnvelope(
                job_id=job_id,
                capability=capability,
                status="awaiting_approval",
                verified=False,
                error="Explicit approval required before overwriting source media.",
                summary="Awaiting approval before overwriting original media file.",
            )
        edl = self.edl_store.get_latest(session_id, project_id)
        if edl is None:
            return TaskEnvelope(
                job_id=job_id,
                capability=capability,
                status="not_found",
                verified=False,
                error=f"EDL project '{project_id}' not found for this session.",
                summary=f"Project '{project_id}' not found.",
            )
        ffmpeg_bin = find_binary("ffmpeg")
        if not ffmpeg_bin and self._popen_fn is subprocess.Popen:
            hint = format_ffmpeg_install_hint()
            return TaskEnvelope(job_id=job_id, capability=capability, status="blocked", verified=False, error=hint, summary=hint)

        pdir = self.edl_store.project_dir(edl.project_id)
        ext = str((edl.output or {}).get("ext") or "mp4").lstrip(".")
        stem = Path(edl.source_media[0]).stem if edl.source_media else edl.project_id
        suffix = "_proxy" if proxy else ""
        out_path = pdir / f"{stem}_v{edl.version}{suffix}.{ext}"
        cmd, meta = compile_ffmpeg_command(edl, out_path, pdir, ffmpeg_bin=ffmpeg_bin or "ffmpeg", proxy=proxy)
        src_dur = expected_duration_sec
        if src_dur is None and edl.source_media:
            pst, pinfo, _ = self._probe_fn(edl.source_media[0])
            if pst == "ok":
                src_dur = float(pinfo.get("duration_sec") or 0.0) or None

        async def _render_coro(bg_jid: str) -> dict[str, Any]:
            proc = self._popen_fn(
                cmd,
                cwd=str(pdir),
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                shell=False,
            )
            self._active_procs[bg_jid] = proc
            try:
                if proc.stdout is not None:
                    for raw_line in proc.stdout:
                        pct = parse_ffmpeg_progress_line(raw_line, src_dur or 0.0)
                        if pct is not None:
                            self.job_queue.update_progress(bg_jid, pct, f"Rendering {out_path.name}")
                        await asyncio.sleep(0)
                rc = proc.wait()
                if rc != 0:
                    raise RuntimeError(f"FFmpeg exited with code {rc}.")
                vst, vinfo, verr = verify_rendered_output(
                    out_path,
                    expected_duration_sec=src_dur,
                    expected_width=meta.get("expected_width"),
                    expected_height=meta.get("expected_height"),
                    probe_fn=self._probe_fn,
                )
                if vst != "ok":
                    raise RuntimeError(verr)
                art_id = None
                if self.artifact_bus and session_id:
                    art = self.artifact_bus.register(
                        session_id,
                        f"video/{ext}" if ext in {"mp4", "mov", "webm"} else f"audio/{ext}",
                        out_path.name,
                        str(out_path),
                        metadata={
                            "project_id": edl.project_id,
                            "version": edl.version,
                            "duration_sec": vinfo.get("duration_sec"),
                            "resolution": f"{vinfo.get('width', 0)}x{vinfo.get('height', 0)}",
                            "is_proxy": proxy,
                        },
                    )
                    art_id = art["id"]
                return {"output_path": str(out_path), "artifact_id": art_id, "probe": vinfo}
            except asyncio.CancelledError:
                _terminate_process_safely(proc)
                raise
            finally:
                self._active_procs.pop(bg_jid, None)

        bg_id = self.job_queue.submit(session_id, capability, _render_coro, job_id=job_id)
        return TaskEnvelope(
            job_id=bg_id,
            capability=capability,
            status="success",
            verified=True,
            evidence={"job_id": bg_id, "project_id": edl.project_id, "version": edl.version, "output_path": str(out_path), "is_proxy": proxy},
            summary=f"Queued {'proxy preview' if proxy else 'export'} render for '{edl.project_id}' v{edl.version} (job {bg_id}).",
        )

    async def render_preview(self, *, job_id: str, project_id: str, session_id: str = "default", **kw: Any) -> TaskEnvelope:
        return await self._submit_render(job_id=job_id, capability="media.render_preview", project_id=project_id, proxy=True, session_id=session_id, **kw)

    async def export(self, *, job_id: str, project_id: str, session_id: str = "default", **kw: Any) -> TaskEnvelope:
        return await self._submit_render(job_id=job_id, capability="media.export", project_id=project_id, proxy=False, session_id=session_id, **kw)

    async def job_status(self, *, job_id: str, target_job_id: str | None = None, **_kw: Any) -> TaskEnvelope:
        rec = self.job_queue.get_status(target_job_id or job_id)
        if rec is None:
            return TaskEnvelope(job_id=job_id, capability="media.job_status", status="not_found", verified=False, summary="Job not found.")
        return TaskEnvelope(
            job_id=job_id,
            capability="media.job_status",
            status="success",
            verified=True,
            evidence=rec,
            summary=f"Job {rec['job_id']}: {rec['status']} ({rec['percent']}%).",
        )

    async def cancel_job(self, *, job_id: str, target_job_id: str | None = None, **_kw: Any) -> TaskEnvelope:
        tid = target_job_id or job_id
        _terminate_process_safely(self._active_procs.pop(tid, None))
        ok = self.job_queue.cancel(tid)
        return TaskEnvelope(
            job_id=job_id,
            capability="media.cancel_job",
            status="cancelled" if ok else "not_found",
            verified=ok,
            evidence={"target_job_id": tid},
            summary=f"Cancelled render job {tid}." if ok else f"Job {tid} could not be cancelled.",
        )

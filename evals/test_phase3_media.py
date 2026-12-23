"""Phase 3 MediaPack 12-scenario deterministic eval suite (passes without FFmpeg/Whisper installed)."""

from __future__ import annotations

import asyncio
import builtins
import importlib
import json
import re
import sys
from pathlib import Path
from typing import Any

import pytest

from orchestrator.packs.comms_pack import resolve_attachments
from orchestrator.packs.media_pack import (
    EDLStore,
    MediaPack,
    build_atempo_chain,
    build_reframe_filter,
    compile_ffmpeg_command,
    format_ffmpeg_install_hint,
    parse_ffmpeg_progress_line,
    parse_ffprobe_json,
    parse_silencedetect_stderr,
    probe_media,
    resolve_media,
    verify_rendered_output,
)
from orchestrator.supervisor import ArtifactBus, AsyncJobQueue, Supervisor


# ---------------------------------------------------------------------------
# 1. Routing: all 9 media.* -> media_pack; Phase 4 stays not_implemented
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_01_routing_media_pack_and_phase4_unbuilt(tmp_path: Path) -> None:
    sup = Supervisor(workspace_dir=tmp_path / "ws", log_startup=False)
    for cap in (
        "media.probe",
        "media.transcribe",
        "media.detect_silence",
        "media.edit_edl",
        "media.undo_edit",
        "media.render_preview",
        "media.export",
        "media.job_status",
        "media.cancel_job",
    ):
        assert sup.router.has_capability(cap), f"Missing {cap}"

    for unk_cap in ("future.unbuilt_pack", "unknown.capability"):
        env = await sup.dispatch(unk_cap)
        assert env.status == "not_implemented"


# ---------------------------------------------------------------------------
# 2. ffprobe probing (valid mp4 JSON + 0-byte / corrupt handling)
# ---------------------------------------------------------------------------
def test_02_ffprobe_probing_valid_and_corrupt(tmp_path: Path) -> None:
    mp4 = tmp_path / "sample.mp4"
    mp4.write_bytes(b"FAKE_MP4_DATA" * 10)
    empty = tmp_path / "empty.mp4"
    empty.write_bytes(b"")

    valid_json = {
        "format": {"duration": "12.500", "size": "130", "format_name": "mov,mp4,m4a"},
        "streams": [
            {"codec_type": "video", "codec_name": "h264", "width": 1920, "height": 1080, "avg_frame_rate": "30/1"},
            {"codec_type": "audio", "codec_name": "aac"},
        ],
    }

    def _ok_run(cmd: list[str], **kw: Any) -> Any:
        assert kw.get("shell") is False
        return type("P", (), {"returncode": 0, "stdout": json.dumps(valid_json), "stderr": ""})()

    st, info, _ = probe_media(mp4, ffprobe_path="ffprobe", run_fn=_ok_run)
    assert st == "ok"
    assert info["duration_sec"] == 12.5
    assert (info["width"], info["height"]) == (1920, 1080)
    assert info["fps"] == 30.0
    assert info["has_video"] is True and info["has_audio"] is True

    st_empty, _, _ = probe_media(empty, ffprobe_path="ffprobe")
    assert st_empty == "failed"

    def _bad_run(_cmd: list[str], **_kw: Any) -> Any:
        return type("P", (), {"returncode": 1, "stdout": "", "stderr": "Invalid data"})()

    st_bad, _, _ = probe_media(mp4, ffprobe_path="ffprobe", run_fn=_bad_run)
    assert st_bad == "failed"


# ---------------------------------------------------------------------------
# 3. Command-injection & special-filename safety (shell=False, relative SRT & textfile)
# ---------------------------------------------------------------------------
def test_03_command_injection_and_special_filenames(tmp_path: Path) -> None:
    evil = tmp_path / "clip; rm -rf.mp4"
    evil.write_bytes(b"MP4")
    srt = tmp_path / "my reel (final) [1].srt"
    srt.write_text("1\n00:00:00,000 --> 00:00:02,000\nHello\n", encoding="utf-8")
    pdir = tmp_path / "proj"

    store = EDLStore(tmp_path / "ws")
    edl = store.create_project(
        session_id="s1",
        source_media=[str(evil)],
        operations=[
            {"op": "burn_captions", "source": str(srt), "style": "bottom_clean_white"},
            {"op": "text_overlay", "text": "Title: 100% 'safe'; echo hacked"},
        ],
        project_id="proj_safe",
    )
    cmd, meta = compile_ffmpeg_command(edl, pdir / "out.mp4", pdir, ffmpeg_bin="ffmpeg")
    assert isinstance(cmd, list)
    assert str(evil) in cmd  # passed as single literal argv item
    assert meta["srt_files"] and ":" not in meta["srt_files"][0]
    assert meta["textfiles"] and (pdir / meta["textfiles"][0]).is_file()
    cmd_str = " ".join(cmd)
    assert "echo hacked" not in cmd_str  # untrusted overlay text stayed in textfile!


# ---------------------------------------------------------------------------
# 4. EDL versioning & undo (non-destructive)
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_04_edl_versioning_and_undo(tmp_path: Path) -> None:
    src = tmp_path / "raw.mp4"
    src.write_bytes(b"ORIGINAL_SOURCE")
    pack = MediaPack(workspace_dir=tmp_path / "ws")

    e1 = await pack.edit_edl(
        job_id="e1",
        session_id="s1",
        project_id="reel1",
        source_media=[str(src)],
        operations=[{"op": "trim_range", "start": 0, "end": 10}],
    )
    assert e1.status == "success" and e1.evidence["version"] == 1

    e2 = await pack.edit_edl(
        job_id="e2",
        session_id="s1",
        project_id="reel1",
        operations=[{"op": "reframe", "aspect": "9:16"}],
    )
    assert e2.status == "success" and e2.evidence["version"] == 2

    e3 = await pack.edit_edl(
        job_id="e3",
        session_id="s1",
        project_id="reel1",
        operations=[{"op": "burn_captions", "style": "bottom_clean_white"}],
    )
    assert e3.status == "success" and e3.evidence["version"] == 3

    eu = await pack.undo_edit(job_id="u1", session_id="s1", project_id="reel1")
    assert eu.status == "success" and eu.evidence["version"] == 2
    assert src.read_bytes() == b"ORIGINAL_SOURCE"


# ---------------------------------------------------------------------------
# 5. Silence detection parser (padded keep-segments & edge cases)
# ---------------------------------------------------------------------------
def test_05_silencedetect_parser_edge_cases() -> None:
    stderr = (
        "[silencedetect] silence_start: 2.0\n"
        "[silencedetect] silence_end: 4.0 | silence_duration: 2.0\n"
    )
    segs = parse_silencedetect_stderr(stderr, 10.0, padding_sec=0.15)
    assert segs == [(0.0, 2.15), (3.85, 10.0)]

    assert parse_silencedetect_stderr("", 8.0) == [(0.0, 8.0)]
    all_silent = "[silencedetect] silence_start: 0.0\n[silencedetect] silence_end: 5.0\n"
    assert parse_silencedetect_stderr(all_silent, 5.0, padding_sec=0.0) == []


# ---------------------------------------------------------------------------
# 6. Speed chaining (atempo), audio ducking (sidechaincompress), 9:16 reframe
# ---------------------------------------------------------------------------
def test_06_speed_ducking_and_reframe_filters(tmp_path: Path) -> None:
    assert build_atempo_chain(3.0) == "atempo=2,atempo=1.5"
    vf, w, h = build_reframe_filter("9:16", mode="crop")
    assert (w, h) == (1080, 1920)
    assert "1080:1920" in vf

    store = EDLStore(tmp_path / "ws")
    edl = store.create_project(
        session_id="s1",
        source_media=["in.mp4"],
        operations=[{"op": "audio_mix", "file": "music.mp3", "gain_db": -10, "duck_under_speech": True}],
        project_id="duck1",
    )
    cmd, meta = compile_ffmpeg_command(edl, tmp_path / "out.mp4", tmp_path / "pdir")
    assert meta["has_sidechain"] is True
    assert "sidechaincompress" in " ".join(cmd)


# ---------------------------------------------------------------------------
# 7. AsyncJobQueue render progress parsing + clean cancel terminating subprocess
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_07_async_render_progress_and_cancel(tmp_path: Path) -> None:
    assert parse_ffmpeg_progress_line("out_time_us=5000000\n", 10.0) == 50.0
    assert parse_ffmpeg_progress_line("out_time_ms=2500000\n", 10.0) == 25.0

    src = tmp_path / "src.mp4"
    src.write_bytes(b"MP4")
    terminated = {"flag": False}

    class _FakeProc:
        stdout = iter(["out_time_us=2000000\n", "out_time_us=5000000\n"])

        def poll(self) -> int | None:
            return None

        def terminate(self) -> None:
            terminated["flag"] = True

        def wait(self, timeout: float | None = None) -> int:
            return -15

        def kill(self) -> None:
            terminated["flag"] = True

    jq = AsyncJobQueue()
    pack = MediaPack(
        workspace_dir=tmp_path / "ws",
        job_queue=jq,
        probe_fn=lambda _p: ("ok", {"duration_sec": 10.0, "width": 1920, "height": 1080, "has_video": True, "has_audio": True, "size_bytes": 100}, ""),
        popen_fn=lambda *_a, **_kw: _FakeProc(),
    )
    edl = pack.edl_store.create_project(session_id="s1", source_media=[str(src)], project_id="jproj")
    queued = await pack.render_preview(job_id="render-1", project_id=edl.project_id, session_id="s1")
    assert queued.status == "success" and queued.evidence["job_id"] == "render-1"

    cancelled = await pack.cancel_job(job_id="c1", target_job_id="render-1")
    assert cancelled.status == "cancelled"
    assert jq.get_status("render-1")["status"] == "cancelled"


# ---------------------------------------------------------------------------
# 8. Post-render ffprobe verification downgrades 0-byte / mismatched duration
# ---------------------------------------------------------------------------
def test_08_post_render_verification_and_downgrade(tmp_path: Path) -> None:
    out = tmp_path / "out.mp4"
    out.write_bytes(b"RENDERED")

    st_ok, _, _ = verify_rendered_output(
        out,
        expected_duration_sec=10.0,
        expected_width=1080,
        expected_height=1920,
        probe_fn=lambda _p: ("ok", {"size_bytes": 5000, "has_video": True, "duration_sec": 9.8, "width": 1080, "height": 1920}, ""),
    )
    assert st_ok == "ok"

    st_zero, _, _ = verify_rendered_output(
        out,
        probe_fn=lambda _p: ("ok", {"size_bytes": 0, "has_video": True, "duration_sec": 10.0}, ""),
    )
    assert st_zero == "failed"

    st_dur, _, _ = verify_rendered_output(
        out,
        expected_duration_sec=10.0,
        probe_fn=lambda _p: ("ok", {"size_bytes": 5000, "has_video": True, "duration_sec": 2.0, "width": 1080, "height": 1920}, ""),
    )
    assert st_dur == "partial"


# ---------------------------------------------------------------------------
# 9. Non-destructive overwrite guard & secret/traversal blocklist
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_09_non_destructive_and_security_guards(tmp_path: Path) -> None:
    pack = MediaPack(workspace_dir=tmp_path / "ws")
    e_ow = await pack.edit_edl(job_id="ow1", source_media=["raw.mp4"], overwrite_source=True, approved=False)
    assert e_ow.status == "awaiting_approval"

    for bad in (".env", "device_session.json", "user_profile.json", "../secret.mp4"):
        st, _, _ = resolve_media([bad])
        assert st == "blocked", f"Expected blocked for {bad}"


# ---------------------------------------------------------------------------
# 10. Missing ffmpeg/ffprobe OS-aware hints & missing faster-whisper
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_10_missing_tool_hints_across_os(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "platform", "win32")
    assert "winget install --id Gyan.FFmpeg -e" in format_ffmpeg_install_hint()
    monkeypatch.setattr(sys, "platform", "darwin")
    assert "brew install ffmpeg" in format_ffmpeg_install_hint()
    monkeypatch.setattr(sys, "platform", "linux")
    assert "apt-get install -y ffmpeg" in format_ffmpeg_install_hint()

    clip = tmp_path / "clip.mp4"
    clip.write_bytes(b"MP4")
    real_import = builtins.__import__

    def _block_whisper(name: str, *a: Any, **kw: Any) -> Any:
        if name == "faster_whisper":
            raise ImportError("No module named 'faster_whisper'")
        return real_import(name, *a, **kw)

    monkeypatch.setattr(builtins, "__import__", _block_whisper)
    pack = MediaPack(workspace_dir=tmp_path / "ws")
    env_tr = await pack.transcribe(job_id="tr1", media=str(clip), session_id="s1")
    assert env_tr.status == "blocked"
    assert f"{sys.executable} -m pip install faster-whisper" in (env_tr.error or "")
    assert "Python314" not in (env_tr.error or "")


# ---------------------------------------------------------------------------
# 11. Hardcoded path scan & cross-OS import safety
# ---------------------------------------------------------------------------
def test_11_no_hardcoded_paths_and_cross_os_imports(monkeypatch: pytest.MonkeyPatch) -> None:
    repo_root = Path(__file__).resolve().parent.parent
    for py_file in (repo_root / "orchestrator" / "packs" / "media_pack").rglob("*.py"):
        txt = py_file.read_text(encoding="utf-8")
        for pat in (r"C:\\Users\\", r"\bbharg\b", r"C:\\Python314"):
            assert not re.search(pat, txt, re.IGNORECASE), f"{py_file.name} matched {pat}"

    for os_name in ("darwin", "linux"):
        monkeypatch.setattr(sys, "platform", os_name)
        importlib.reload(importlib.import_module("orchestrator.packs.media_pack.media_resolver"))


# ---------------------------------------------------------------------------
# 12. End-to-end ArtifactBus handoff from media_pack -> comms_pack
# ---------------------------------------------------------------------------
def test_12_artifact_bus_handoff_media_to_comms(tmp_path: Path) -> None:
    reel = tmp_path / "reel_v2.mp4"
    reel.write_bytes(b"RENDERED_REEL")
    art_bus = ArtifactBus()
    art = art_bus.register("session-x", "video/mp4", reel.name, str(reel), artifact_id="art_reel_1")

    st_ok, resolved, _ = resolve_attachments([art["id"]], session_id="session-x", artifact_bus=art_bus)
    assert st_ok == "ok" and resolved[0]["filename"] == "reel_v2.mp4"

    st_cross, _, _ = resolve_attachments([art["id"]], session_id="session-other", artifact_bus=art_bus)
    assert st_cross == "not_found"

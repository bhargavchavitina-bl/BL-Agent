"""Phase 3 Media Pack (portable FFmpeg/ffprobe + lazy Whisper video/audio editing)."""

from orchestrator.packs.media_pack.edl_store import EDLStore, EDLTimeline, SUPPORTED_EDL_OPS
from orchestrator.packs.media_pack.ffmpeg_engine import (
    build_atempo_chain,
    build_reframe_filter,
    compile_ffmpeg_command,
    parse_ffmpeg_progress_line,
    parse_silencedetect_stderr,
    verify_rendered_output,
)
from orchestrator.packs.media_pack.media_resolver import (
    find_binary,
    format_ffmpeg_install_hint,
    parse_ffprobe_json,
    probe_media,
    resolve_media,
)
from orchestrator.packs.media_pack.pack import MediaPack
from orchestrator.packs.media_pack.transcribe import segments_to_srt, transcribe_media

__all__ = [
    "EDLStore",
    "EDLTimeline",
    "MediaPack",
    "SUPPORTED_EDL_OPS",
    "build_atempo_chain",
    "build_reframe_filter",
    "compile_ffmpeg_command",
    "find_binary",
    "format_ffmpeg_install_hint",
    "parse_ffmpeg_progress_line",
    "parse_ffprobe_json",
    "parse_silencedetect_stderr",
    "probe_media",
    "resolve_media",
    "segments_to_srt",
    "transcribe_media",
    "verify_rendered_output",
]

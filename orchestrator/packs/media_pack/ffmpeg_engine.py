"""Command-injection-safe FFmpeg filter compiler, silence parser, progress parser, and verifier."""

from __future__ import annotations

import re
import shutil
from pathlib import Path
from typing import Any

from orchestrator.packs.media_pack.edl_store import EDLTimeline
from orchestrator.packs.media_pack.media_resolver import probe_media

_SILENCE_START_RE = re.compile(r"silence_start:\s*([0-9]+(?:\.[0-9]+)?)")
_SILENCE_END_RE = re.compile(r"silence_end:\s*([0-9]+(?:\.[0-9]+)?)")
_OUT_TIME_US_RE = re.compile(r"out_time_us=\s*(\d+)")
_OUT_TIME_MS_RE = re.compile(r"out_time_ms=\s*(\d+)")

ASPECT_DIMENSIONS: dict[str, tuple[int, int]] = {
    "16:9": (1920, 1080),
    "9:16": (1080, 1920),
    "1:1": (1080, 1080),
    "4:5": (1080, 1350),
}

CAPTION_STYLES: dict[str, str] = {
    "bottom_clean_white": "FontSize=20,PrimaryColour=&H00FFFFFF,OutlineColour=&H00000000,BorderStyle=1,Outline=2,Alignment=2",
    "bottom_clean_yellow": "FontSize=20,PrimaryColour=&H0000FFFF,OutlineColour=&H00000000,BorderStyle=1,Outline=2,Alignment=2",
    "bold_reels": "FontSize=26,Bold=1,PrimaryColour=&H00FFFFFF,OutlineColour=&H00000000,BorderStyle=1,Outline=3,Alignment=2",
}


def build_atempo_chain(factor: float) -> str:
    """Chain atempo stages so every stage stays within FFmpeg's [0.5, 2.0] range."""
    clamped = max(0.25, min(4.0, float(factor)))
    stages: list[float] = []
    rem = clamped
    while rem > 2.0:
        stages.append(2.0)
        rem /= 2.0
    while rem < 0.5:
        stages.append(0.5)
        rem /= 0.5
    stages.append(round(rem, 4))
    return ",".join(f"atempo={s:g}" for s in stages)


def build_reframe_filter(
    aspect: str = "9:16",
    mode: str = "crop",
    width: int | None = None,
    height: int | None = None,
) -> tuple[str, int, int]:
    """Build safe crop/blur_pad scale filter and target (width, height)."""
    tw, th = ASPECT_DIMENSIONS.get(str(aspect).strip(), (1080, 1920))
    if width and height:
        tw, th = int(width), int(height)
    if str(mode).strip().lower() == "blur_pad":
        vf = f"scale={tw}:{th}:force_original_aspect_ratio=decrease,pad={tw}:{th}:(ow-iw)/2:(oh-ih)/2"
    else:
        vf = f"scale={tw}:{th}:force_original_aspect_ratio=increase,crop={tw}:{th}"
    return vf, tw, th


def parse_silencedetect_stderr(
    stderr_text: str,
    total_duration_sec: float,
    *,
    padding_sec: float = 0.15,
) -> list[tuple[float, float]]:
    """Parse FFmpeg silencedetect stderr and return padded non-silent keep-segments."""
    total = max(0.0, float(total_duration_sec))
    if total <= 0.0:
        return []
    pad = max(0.0, float(padding_sec))

    starts: list[float] = []
    silences: list[tuple[float, float]] = []
    for line in str(stderr_text or "").splitlines():
        m_s = _SILENCE_START_RE.search(line)
        if m_s:
            starts.append(float(m_s.group(1)))
            continue
        m_e = _SILENCE_END_RE.search(line)
        if m_e:
            end_t = float(m_e.group(1))
            start_t = starts.pop(0) if starts else 0.0
            silences.append((max(0.0, start_t), min(total, end_t)))
    for s in starts:
        silences.append((max(0.0, s), total))

    if not silences:
        return [(0.0, round(total, 3))]

    silences.sort()
    keep: list[tuple[float, float]] = []
    cursor = 0.0
    for s_start, s_end in silences:
        adj_start = max(cursor, s_start + pad)
        if adj_start - cursor > 0.05:
            keep.append((round(cursor, 3), round(adj_start, 3)))
        adj_end = max(cursor, s_end - pad)
        cursor = max(cursor, adj_end)
    if total - cursor > 0.05:
        keep.append((round(cursor, 3), round(total, 3)))
    return keep


def parse_ffmpeg_progress_line(line: str, total_duration_sec: float) -> float | None:
    """Parse -progress pipe:1 out_time_us / out_time_ms line into 0..100 percent."""
    total = float(total_duration_sec or 0.0)
    if total <= 0.0:
        return None
    m_us = _OUT_TIME_US_RE.search(line)
    if m_us:
        cur_sec = int(m_us.group(1)) / 1_000_000.0
        return round(max(0.0, min(100.0, cur_sec / total * 100.0)), 1)
    m_ms = _OUT_TIME_MS_RE.search(line)
    if m_ms:
        cur_sec = int(m_ms.group(1)) / 1_000_000.0  # FFmpeg writes microseconds in out_time_ms too
        return round(max(0.0, min(100.0, cur_sec / total * 100.0)), 1)
    return None


def compile_ffmpeg_command(
    edl: EDLTimeline,
    output_path: Path,
    project_dir: Path,
    *,
    ffmpeg_bin: str = "ffmpeg",
    proxy: bool = False,
) -> tuple[list[str], dict[str, Any]]:
    """Compile an EDLTimeline into a shell=False argument list (cwd=project_dir).

    Copies SRT captions and writes drawtext payloads as simple relative files inside
    project_dir so Windows drive-letter colon escaping & shell injection are avoided.
    """
    project_dir.mkdir(parents=True, exist_ok=True)
    cmd: list[str] = [ffmpeg_bin, "-y"]
    meta: dict[str, Any] = {"expected_width": None, "expected_height": None, "has_sidechain": False, "textfiles": [], "srt_files": []}

    primary_src = edl.source_media[0] if edl.source_media else ""
    extra_audio_inputs: list[tuple[int, dict[str, Any]]] = []
    v_filters: list[str] = []
    a_filters: list[str] = []
    trim_start: float | None = None
    trim_end: float | None = None
    extract_audio_only = False

    # Check trim_range first (fast input seeking)
    for op in edl.operations:
        kind = str(op.get("op") or op.get("type") or "").lower()
        if kind == "trim_range":
            if op.get("start") is not None:
                trim_start = float(op["start"])
            if op.get("end") is not None:
                trim_end = float(op["end"])
        elif kind == "extract_audio":
            extract_audio_only = True

    if trim_start is not None:
        cmd.extend(["-ss", f"{trim_start:g}"])
    if trim_end is not None:
        cmd.extend(["-to", f"{trim_end:g}"])
    if primary_src:
        cmd.extend(["-i", primary_src])

    next_input_idx = 1
    for idx, op in enumerate(edl.operations):
        kind = str(op.get("op") or op.get("type") or "").lower()
        if kind == "reframe":
            vf, tw, th = build_reframe_filter(
                aspect=str(op.get("aspect") or "9:16"),
                mode=str(op.get("mode") or "crop"),
                width=op.get("width"),
                height=op.get("height"),
            )
            v_filters.append(vf)
            meta["expected_width"] = tw
            meta["expected_height"] = th
        elif kind == "speed":
            factor = max(0.25, min(4.0, float(op.get("factor") or 1.0)))
            v_filters.append(f"setpts={round(1.0 / factor, 4):g}*PTS")
            a_filters.append(build_atempo_chain(factor))
        elif kind == "burn_captions":
            src_srt = str(op.get("source") or "").strip()
            preset = str(op.get("style") or "bottom_clean_white")
            style_str = CAPTION_STYLES.get(preset, CAPTION_STYLES["bottom_clean_white"])
            rel_srt = f"captions_v{edl.version}_{idx}.srt"
            dest_srt = project_dir / rel_srt
            if src_srt and Path(src_srt).is_file():
                shutil.copyfile(src_srt, dest_srt)
            elif not dest_srt.is_file():
                dest_srt.write_text("", encoding="utf-8")
            meta["srt_files"].append(rel_srt)
            v_filters.append(f"subtitles={rel_srt}:force_style='{style_str}'")
        elif kind == "text_overlay":
            rel_txt = f"overlay_v{edl.version}_{idx}.txt"
            (project_dir / rel_txt).write_text(str(op.get("text") or ""), encoding="utf-8")
            meta["textfiles"].append(rel_txt)
            fontsize = int(op.get("font_size") or 32)
            color = str(op.get("color") or "white")
            v_filters.append(f"drawtext=textfile={rel_txt}:fontsize={fontsize}:fontcolor={color}:x=(w-text_w)/2:y=h-th-40")
        elif kind == "audio_mix":
            aud_file = str(op.get("file") or "").strip()
            if aud_file:
                cmd.extend(["-i", aud_file])
                extra_audio_inputs.append((next_input_idx, op))
                next_input_idx += 1

    if proxy and not extract_audio_only:
        v_filters.append("scale='min(640,iw)':-2")

    # Audio mixing / ducking graph
    if extra_audio_inputs:
        in_idx, mix_op = extra_audio_inputs[0]
        gain_db = float(mix_op.get("gain_db") or -8.0)
        if mix_op.get("duck_under_speech"):
            meta["has_sidechain"] = True
            af = (
                f"[{in_idx}:a]volume={gain_db:g}dB[bg];"
                f"[bg][0:a]sidechaincompress=threshold=0.05:ratio=6:attack=20:release=250[ducked];"
                f"[0:a][ducked]amix=inputs=2:duration=first[aout]"
            )
            cmd.extend(["-filter_complex", af, "-map", "0:v?", "-map", "[aout]"])
        else:
            af = f"[{in_idx}:a]volume={gain_db:g}dB[bg];[0:a][bg]amix=inputs=2:duration=first[aout]"
            cmd.extend(["-filter_complex", af, "-map", "0:v?", "-map", "[aout]"])
    else:
        if v_filters and not extract_audio_only:
            cmd.extend(["-vf", ",".join(v_filters)])
        if a_filters:
            cmd.extend(["-af", ",".join(a_filters)])

    if extract_audio_only:
        cmd.extend(["-vn", str(output_path)])
    else:
        preset = "ultrafast" if proxy else "medium"
        cmd.extend(
            [
                "-c:v",
                "libx264",
                "-preset",
                preset,
                "-pix_fmt",
                "yuv420p",
                "-c:a",
                "aac",
                "-movflags",
                "+faststart",
                "-progress",
                "pipe:1",
                "-nostats",
                str(output_path),
            ]
        )
    return cmd, meta


def verify_rendered_output(
    output_path: Path,
    *,
    expected_duration_sec: float | None = None,
    expected_width: int | None = None,
    expected_height: int | None = None,
    expect_video: bool = True,
    probe_fn: Any = None,
) -> tuple[str, dict[str, Any], str]:
    """Post-render ffprobe verification (refuses 0-byte or mismatched duration/resolution)."""
    prober = probe_fn or probe_media
    st, info, err = prober(output_path)
    if st != "ok":
        return "failed", info, err or f"Rendered output failed probe: {output_path.name}"
    if int(info.get("size_bytes") or 0) <= 0:
        return "failed", info, "Rendered output is 0 bytes."
    if expect_video and not info.get("has_video"):
        return "partial", info, "Rendered output missing expected video stream."
    if expected_duration_sec is not None and expected_duration_sec > 0:
        actual = float(info.get("duration_sec") or 0.0)
        tol = max(1.5, expected_duration_sec * 0.10)
        if abs(actual - expected_duration_sec) > tol:
            return "partial", info, f"Duration mismatch: got {actual:.2f}s, expected ~{expected_duration_sec:.2f}s."
    if expected_width and expected_height:
        aw = int(info.get("width") or 0)
        ah = int(info.get("height") or 0)
        if aw and ah and (aw != expected_width or ah != expected_height):
            return "partial", info, f"Resolution mismatch: got {aw}x{ah}, expected {expected_width}x{expected_height}."
    return "ok", info, ""

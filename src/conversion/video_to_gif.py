"""Convert a local MP4, MOV, WebM, or MKV clip to a looping, palette-optimized GIF."""

import json
import math
import subprocess
import time
from collections.abc import Callable
from pathlib import Path
from tempfile import TemporaryFile
from threading import Event

from .output import check_cancelled, conversion_output

_DEMUXERS = {".mp4": "mov", ".mov": "mov", ".webm": "matroska", ".mkv": "matroska"}


def _probe_output(command: list[str], cancel: Event | None) -> bytes:
    check_cancelled(cancel)
    deadline = time.monotonic() + 20
    with subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                          creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)) as probe:
        try:
            while True:
                check_cancelled(cancel)
                if time.monotonic() >= deadline:
                    raise ValueError("Timed out reading the video duration.")
                try:
                    raw, _ = probe.communicate(timeout=0.2)
                    break
                except subprocess.TimeoutExpired:
                    pass
        finally:
            if probe.poll() is None:
                probe.kill()
                probe.communicate()
    if probe.returncode:
        raise ValueError("Could not read the selected video file.")
    return raw


def probe_duration(source: Path, *, cancel: Event | None = None) -> float:
    """Read the duration of the first video track, excluding album artwork."""
    source = Path(source).resolve()
    demuxer = _DEMUXERS.get(source.suffix.lower())
    if not demuxer or not source.is_file():
        raise ValueError("Choose a local MP4, MOV, WebM, or MKV video.")
    data = json.loads(_probe_output([
        "ffprobe", "-v", "error", "-f", demuxer, "-select_streams", "V:0",
        "-show_entries", "stream=duration:stream_tags=duration:format=duration", "-of", "json", str(source),
    ], cancel))
    if not data.get("streams"):
        raise ValueError("The selected file contains no video track.")
    track = data["streams"][0]
    candidates = [track.get("duration")]
    # Matroska muxers commonly store the track length as HH:MM:SS.fraction.
    # It can be shorter than the container when the audio extends past the video.
    parts = track.get("tags", {}).get("DURATION", "").split(":")
    if len(parts) == 3:
        try:
            hours, minutes, seconds = map(float, parts)
            candidates.append(hours * 3600 + minutes * 60 + seconds)
        except ValueError:
            pass
    candidates.append(data.get("format", {}).get("duration"))
    for candidate in candidates:
        try:
            duration = float(candidate)
        except (ValueError, TypeError):
            continue
        if math.isfinite(duration) and duration > 0:
            return duration
    if demuxer == "matroska":
        # Live WebM recorders can omit both duration fields. Measure the video
        # packets without decoding frames or saving an intermediate video.
        progress = _probe_output([
            "ffmpeg", "-v", "error", "-nostdin", "-progress", "pipe:1", "-f", demuxer, "-i", str(source),
            "-map", "0:V:0", "-c", "copy", "-f", "null", "-",
        ], cancel)
        for line in reversed(progress.splitlines()):
            key, _, value = line.partition(b"=")
            if key == b"out_time_us" and value.isdigit() and int(value) > 0:
                return int(value) / 1_000_000
    raise ValueError("The video duration could not be determined.")


def _encode_pass(command, scratch, cancel, on_time=None):
    # Separate handles let us poll progress and cancellation even while FFmpeg
    # is decoding a slow frame or producing its single palette image.
    log = scratch / "progress.txt"
    check_cancelled(cancel)
    with log.open("wb") as writer, log.open(encoding="utf-8") as reader, TemporaryFile(dir=scratch) as errors:
        with subprocess.Popen(
            command, stdin=subprocess.DEVNULL, stdout=writer, stderr=errors,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        ) as process:
            try:
                while process.poll() is None:
                    check_cancelled(cancel)
                    if on_time:
                        for line in reader:
                            if line.startswith("out_time_us="):
                                timestamp = line.partition("=")[2].strip()
                                if timestamp.isdecimal():
                                    on_time(int(timestamp) / 1_000_000)
                    try:
                        process.wait(timeout=0.15)
                    except subprocess.TimeoutExpired:
                        pass
            finally:
                if process.poll() is None:
                    process.kill()
        check_cancelled(cancel)
        if process.returncode:
            errors.seek(max(0, errors.tell() - 2000))
            detail = errors.read().decode("utf-8", "replace").strip()
            raise ValueError(detail or "FFmpeg could not convert this video.")


def convert_video_to_gif(
    source: Path, output_dir: Path, *, start: float = 0, end: float | None = None,
    width: int = 480, fps: int = 12, cancel: Event | None = None,
    progress: Callable[[int], None] | None = None,
) -> Path:
    """Export [start, end) in seconds. The width is a maximum, in pixels."""
    source = Path(source).resolve()
    check_cancelled(cancel)
    if type(width) is not int or not 1 <= width <= 8192:
        raise ValueError("Choose a width between 1 and 8192 pixels.")
    if type(fps) is not int or not 1 <= fps <= 50:
        raise ValueError("Choose a frame rate between 1 and 50 fps.")
    total = probe_duration(source, cancel=cancel)
    end = total if end is None else end
    if not all(type(v) in (int, float) and math.isfinite(v) for v in (start, end)):
        raise ValueError("Enter finite start and end times in seconds.")
    # Accommodate display rounding at the very end of a video.
    if not 0 <= start < min(end, total) or end > total + 0.05:
        raise ValueError(f"Choose a clip within the video's {total:.2f} seconds.")
    length = min(end, total) - start
    inputs = [
        "ffmpeg", "-hide_banner", "-v", "error", "-nostdin", "-nostats", "-progress", "pipe:1", "-y",
        "-ss", f"{start:.9f}", "-t", f"{length:.9f}", "-f", _DEMUXERS[source.suffix.lower()], "-i", str(source),
    ]
    # FFmpeg applies track rotation before this filter. DAR also accounts
    # for non-square source pixels; cap both axes before using square pixels.
    scale = f"scale=w='max(1,min({width},min(iw,ih*dar)))':h='max(1,round(ow/dar))':flags=lanczos"
    frames = f"[0:V:0]setpts=PTS-STARTPTS,fps={fps}:eof_action=pass,trim=duration={length:.9f},{scale},setsar=1"

    with conversion_output(source, output_dir, ".gif", cancel) as out:
        scratch = out.temporary.parent
        palette = scratch / "palette.png"
        # Two passes avoid buffering a whole clip's frames while its palette is generated.
        _encode_pass(inputs + [
            "-filter_complex", frames + ",palettegen[palette]", "-map", "[palette]",
            "-frames:v", "1", "-update", "1", str(palette),
        ], scratch, cancel)
        if not palette.is_file():
            raise ValueError("No frames could be decoded in that time range.")
        if progress:
            progress(35)

        def report_time(seconds):
            progress(35 + min(64, int(64 * seconds / length)))

        _encode_pass(inputs + [
            "-f", "image2pipe", "-c:v", "png", "-i", str(palette),
            "-filter_complex", frames + "[frames];[frames][1:v:0]paletteuse[gif]",
            "-map", "[gif]", "-loop", "0", str(out.temporary),
        ], scratch, cancel, report_time if progress else None)
        if not out.temporary.stat().st_size:
            raise ValueError("FFmpeg produced an empty GIF.")
        return out.publish()

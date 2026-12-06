"""Convert a local MP4, MOV, WebM, or MKV clip to a looping, palette-optimized GIF."""

import json
import math
from collections.abc import Callable
from pathlib import Path
from threading import Event

from .ffmpeg_tools import VIDEO_DEMUXERS, probe_output, run_ffmpeg
from .output import check_cancelled, conversion_output


GIF_DITHERS = ("none", "bayer", "floyd_steinberg", "sierra2", "sierra2_4a", "heckbert")


def probe_duration(source: Path, *, cancel: Event | None = None) -> float:
    """Read the duration of the first video track, excluding album artwork."""
    source = Path(source).resolve()
    demuxer = VIDEO_DEMUXERS.get(source.suffix.lower())
    if not demuxer or not source.is_file():
        raise ValueError("Choose a local MP4, MOV, WebM, or MKV video.")
    data = json.loads(probe_output([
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
        progress = probe_output([
            "ffmpeg", "-v", "error", "-nostdin", "-progress", "pipe:1", "-f", demuxer, "-i", str(source),
            "-map", "0:V:0", "-c", "copy", "-f", "null", "-",
        ], cancel)
        for line in reversed(progress.splitlines()):
            key, _, value = line.partition(b"=")
            if key == b"out_time_us" and value.isdigit() and int(value) > 0:
                return int(value) / 1_000_000
    raise ValueError("The video duration could not be determined.")


def clip_length(source, start, end, cancel):
    total = probe_duration(source, cancel=cancel)
    end = total if end is None else end
    if not all(type(v) in (int, float) and math.isfinite(v) for v in (start, end)):
        raise ValueError("Enter finite start and end times in seconds.")
    # Accommodate display rounding at the very end of a video.
    if not 0 <= start < min(end, total) or end > total + 0.05:
        raise ValueError(f"Choose a clip within the video's {total:.2f} seconds.")
    return min(end, total) - start


def scale_to_width(width):
    if type(width) is not int or not 1 <= width <= 8192:
        raise ValueError("Choose a width between 1 and 8192 pixels.")
    # FFmpeg applies track rotation before this filter. DAR also accounts
    # for non-square source pixels; cap both axes before using square pixels.
    return f"scale=w='max(1,min({width},min(iw,ih*dar)))':h='max(1,round(ow/dar))':flags=lanczos,setsar=1"


def convert_video_to_gif(
    source: Path, output_dir: Path, *, start: float = 0, end: float | None = None,
    width: int = 480, fps: int = 12, colors: int = 256, dither: str = "sierra2_4a",
    plays: int = 0, cancel: Event | None = None, progress: Callable[[int], None] | None = None,
) -> Path:
    """Export [start, end) in seconds with a capped width. Zero plays loops forever."""
    source = Path(source).resolve()
    check_cancelled(cancel)
    if type(fps) is not int or not 1 <= fps <= 50:
        raise ValueError("Choose a frame rate between 1 and 50 fps.")
    if type(colors) is not int or not 4 <= colors <= 256:
        raise ValueError("Choose a GIF palette size between 4 and 256 colors.")
    if dither not in GIF_DITHERS:
        raise ValueError("Choose a supported GIF dithering mode.")
    if type(plays) is not int or not 0 <= plays <= 65535:
        raise ValueError("Choose Loop forever, Play once, or up to 65535 total plays.")
    # The GIF loop field counts repeats after the first play. A missing field plays once.
    repeats = {0: 0, 1: -1}.get(plays, plays - 1)
    dither_value = "0" if dither == "none" else dither
    scale = scale_to_width(width)
    length = clip_length(source, start, end, cancel)
    inputs = [
        "ffmpeg", "-hide_banner", "-v", "error", "-nostdin", "-nostats", "-progress", "pipe:1", "-y",
        "-ss", f"{start:.9f}", "-t", f"{length:.9f}", "-f", VIDEO_DEMUXERS[source.suffix.lower()], "-i", str(source),
    ]
    frames = f"[0:V:0]setpts=PTS-STARTPTS,fps={fps}:eof_action=pass,trim=duration={length:.9f},{scale}"

    with conversion_output(source, output_dir, ".gif", cancel) as out:
        scratch = out.temporary.parent
        palette = scratch / "palette.png"
        # Two passes avoid buffering a whole clip's frames while its palette is generated.
        run_ffmpeg(inputs + [
            "-filter_complex", frames + f",palettegen=max_colors={colors}[palette]", "-map", "[palette]",
            "-frames:v", "1", "-update", "1", str(palette),
        ], scratch, cancel)
        if not palette.is_file():
            raise ValueError("No frames could be decoded in that time range.")
        if progress:
            progress(35)

        def report_time(seconds):
            progress(35 + min(64, int(64 * seconds / length)))

        run_ffmpeg(inputs + [
            "-f", "image2pipe", "-c:v", "png", "-i", str(palette),
            "-filter_complex", frames + f"[frames];[frames][1:v:0]paletteuse=dither={dither_value}[gif]",
            "-map", "[gif]", "-loop", str(repeats), str(out.temporary),
        ], scratch, cancel, report_time if progress else None)
        if not out.temporary.stat().st_size:
            raise ValueError("FFmpeg produced an empty GIF.")
        return out.publish()

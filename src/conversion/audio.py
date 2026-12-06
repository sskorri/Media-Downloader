"""Extract one selected audio stream from a local video, or convert it for playback/editing."""

import json
import math
from collections.abc import Callable
from pathlib import Path
from threading import Event

from .ffmpeg_tools import VIDEO_DEMUXERS, probe_output, run_ffmpeg
from .output import conversion_output


_COPY_SUFFIX = {
    "aac": ".m4a", "alac": ".m4a", "opus": ".opus", "vorbis": ".ogg",
    "mp3": ".mp3", "mp2": ".mp2", "flac": ".flac", "wavpack": ".wv",
    "ac3": ".ac3", "eac3": ".eac3", "dts": ".dts", "truehd": ".thd",
    "pcm_u8": ".wav", "pcm_s16le": ".wav", "pcm_s24le": ".wav",
    "pcm_s32le": ".wav", "pcm_f32le": ".wav", "pcm_f64le": ".wav",
    "pcm_alaw": ".wav", "pcm_mulaw": ".wav",
    "pcm_s16be": ".aiff", "pcm_s24be": ".aiff", "pcm_s32be": ".aiff",
}


def _probe(source: Path, cancel: Event | None) -> dict:
    demuxer = VIDEO_DEMUXERS.get(source.suffix.lower())
    if not demuxer or not source.is_file():
        raise ValueError("Choose a local MP4, MOV, WebM, or MKV file.")
    raw = probe_output([
        "ffprobe", "-v", "error", "-f", demuxer, "-select_streams", "a",
        "-show_entries", "stream=index,codec_name,channel_layout,duration:"
        "stream_disposition=default:stream_tags=language,title,handler_name:format=duration",
        "-of", "json", str(source),
    ], cancel)
    return json.loads(raw)


def probe_audio_tracks(source: Path, *, cancel: Event | None = None) -> list[dict]:
    """Return picker labels and global FFmpeg stream indices in the file's track order."""
    data = _probe(Path(source).resolve(), cancel)
    tracks = []
    for number, stream in enumerate(data.get("streams", []), start=1):
        tags = stream.get("tags", {})
        language = tags.get("language")
        title = tags.get("title") or tags.get("handler_name")
        details = [
            f"Track {number}",
            title if title != "SoundHandler" else None,
            language if language != "und" else None,
            stream.get("codec_name", "").upper(),
            stream.get("channel_layout"),
        ]
        tracks.append({
            "index": stream["index"],
            "label": " · ".join(detail for detail in details if detail),
            "default": bool(stream.get("disposition", {}).get("default")),
        })
    return tracks


def convert_video_to_audio(
    source: Path, output_dir: Path, format: str = "original", *,
    track: int | None = None, mp3_quality: int | None = None, wav_depth: int | None = None,
    cancel: Event | None = None, progress: Callable[[int], None] | None = None,
) -> Path:
    """Export a global audio stream index, or the default (otherwise first) audio track."""
    source = Path(source).resolve()
    if format not in ("original", "mp3", "wav"):
        raise ValueError("Choose Keep original audio, MP3, or WAV.")
    if mp3_quality is not None:
        if format != "mp3":
            raise ValueError("Choose MP3 output to set MP3 quality.")
        if type(mp3_quality) is not int or not 0 <= mp3_quality <= 9:
            raise ValueError("Choose an MP3 VBR quality from 0 (highest) to 9 (lowest).")
    if wav_depth is not None:
        if format != "wav":
            raise ValueError("Choose WAV output to set WAV bit depth.")
        if type(wav_depth) is not int or wav_depth not in (16, 24, 32):
            raise ValueError("Choose a WAV bit depth of 16, 24, or 32.")
    data = _probe(source, cancel)
    streams = data.get("streams", [])
    if not streams:
        raise ValueError("This file contains no audio tracks.")
    if track is None:
        selected = next((s for s in streams if s.get("disposition", {}).get("default")), streams[0])
    else:
        if type(track) is not int:
            raise ValueError("Choose an audio track from this file.")
        selected = next((s for s in streams if s["index"] == track), None)
        if selected is None:
            raise ValueError("The selected audio track does not exist in this file.")

    if format == "original":
        codec = selected.get("codec_name", "unknown")
        suffix = _COPY_SUFFIX.get(codec)
        if not suffix:
            raise ValueError(f"Keep original audio does not support copying {codec}. Choose MP3 or WAV.")
        encoder = ["-c:a", "copy"]
    elif format == "mp3":
        quality = 2 if mp3_quality is None else mp3_quality
        suffix, encoder = ".mp3", ["-c:a", "libmp3lame", "-q:a", str(quality)]
    else:
        depth = 24 if wav_depth is None else wav_depth
        suffix, encoder = ".wav", ["-c:a", f"pcm_s{depth}le"]
    if suffix == ".wav":
        encoder += ["-rf64", "auto"]  # Permit recordings larger than 4 GiB.

    # Some containers only store an overall duration. Use it as a progress estimate.
    try:
        duration = float(selected.get("duration") or data.get("format", {}).get("duration", 0))
    except (TypeError, ValueError):
        duration = 0

    def report(seconds):
        progress(min(99, int(seconds * 100 / duration)))

    with conversion_output(source, output_dir, suffix, cancel) as out:
        if progress:
            progress(0)
        run_ffmpeg([
            "ffmpeg", "-v", "error", "-nostdin", "-nostats", "-progress", "pipe:1", "-y",
            "-abort_on", "empty_output", "-f", VIDEO_DEMUXERS[source.suffix.lower()], "-i", str(source),
            "-map", f"0:{selected['index']}", "-map_chapters", "-1", *encoder, str(out.temporary),
        ], out.temporary.parent, cancel, report if progress and math.isfinite(duration) and duration > 0 else None)
        return out.publish()

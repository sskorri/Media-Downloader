"""Make animated WebP files from existing animations and local video clips."""

import json
from pathlib import Path
from shutil import copyfileobj

from PIL import Image, UnidentifiedImageError

from .ffmpeg_tools import VIDEO_DEMUXERS, probe_output, run_ffmpeg
from .images import resize_to_long_edge
from .output import check_cancelled, conversion_output
from .video_to_gif import clip_length, scale_to_width

VIDEO_SUFFIXES = frozenset(VIDEO_DEMUXERS)
ANIMATION_IMAGE_SUFFIXES = frozenset({".gif", ".png", ".apng", ".webp"})


def _animation_plays(image):
    plays = image.info.get("loop")
    if image.format == "GIF":
        # The Netscape extension counts repeats after the initial play.
        if plays is None:
            return 1
        return min(65535, plays + 1) if plays else 0
    return image.info.get("loop", 1)


def _image_input(source, scratch, max_long_edge, cancel, progress):
    try:
        image = Image.open(source, formats=("GIF", "PNG", "WEBP"))
    except UnidentifiedImageError as exc:
        raise ValueError("Choose an animated GIF, APNG or WebP file.") from exc
    with image:
        if not getattr(image, "is_animated", False):
            raise ValueError("This is a still image. Use the photo converter or choose an animation.")
        plays = _animation_plays(image)
        first = 1 if image.format == "PNG" and image.info.get("default_image") else 0
        count = image.n_frames - first
        # Stage compressed frames sequentially. Full-size RGBA batches can occupy
        # gigabytes if kept in memory. Pillow composites GIF/APNG disposal and
        # partial frames as it seeks; an APNG's optional poster is not a frame.
        stream = scratch / "frames.pngs"
        boundaries = [0]
        elapsed = 0.0
        with stream.open("wb") as writer:
            for index in range(first, image.n_frames):
                check_cancelled(cancel)
                image.seek(index)
                image.load()  # WebP sets each frame's duration when decoded.
                elapsed += image.info.get("duration", 0)
                boundaries.append(round(elapsed))
                with image.convert("RGBA") as pixels:
                    frame = resize_to_long_edge(pixels, max_long_edge)
                    if max(frame.size) > 16383:
                        raise ValueError("WebP allows up to 16383 pixels per side. Set a smaller maximum long edge.")
                    frame.save(writer, format="PNG", compress_level=1)
                if progress:
                    progress((index - first + 1) * 40 // count)
        # Give libwebp evenly spaced inputs while optimizing repeated frames.
        # Restore the original (potentially irregular or zero) delays afterward.
        inputs = ["-f", "image2pipe", "-framerate", "10", "-c:v", "png", "-i", str(stream)]
        return inputs, boundaries, plays, image.info.get("icc_profile")


def _riff_chunk(tag, data):
    return tag + len(data).to_bytes(4, "little") + data + (b"\0" if len(data) % 2 else b"")


def _webp_duration(ms):
    if not 0 <= ms <= 0xffffff:
        raise ValueError("A frame duration exceeds what animated WebP can store.")
    return ms.to_bytes(3, "little")


def _finish_animation(path, total_ms, plays, boundaries=None, profile=None):
    """Restore the final hold and the source image's frame delays and profile."""
    size = path.stat().st_size
    durations = []
    with path.open("r+b") as file:
        header = file.read(12)
        if header[:4] != b"RIFF" or header[8:] != b"WEBP":
            raise ValueError("FFmpeg did not produce a readable WebP.")
        while file.tell() < size:
            chunk = file.read(8)
            length = int.from_bytes(chunk[4:8], "little")
            start = file.tell()
            if len(chunk) != 8 or start + length > size:
                raise ValueError("FFmpeg produced an incomplete WebP.")
            if chunk[:4] == b"ANMF":
                if length < 16:
                    raise ValueError("FFmpeg produced an incomplete WebP frame.")
                file.seek(start + 12)
                durations.append((start + 12, int.from_bytes(file.read(3), "little")))
            file.seek(start + length + length % 2)

        played = encoded = 0
        for index, (offset, duration) in enumerate(durations):
            encoded += duration
            if index == len(durations) - 1:
                # libwebp_anim can estimate a final hold from earlier frames;
                # the intended end is known from the clip or source animation.
                end = total_ms
            elif boundaries is not None:
                # Frame merging is lossless in time: every input was 100 ms.
                end = boundaries[min(round(encoded / 100), len(boundaries) - 1)]
            else:
                end = encoded
            file.seek(offset)
            file.write(_webp_duration(end - played))
            played = end

    if not durations:
        # libwebp simplifies a visually constant clip to a still. Wrap its
        # existing image payload in one frame to retain its hold and play count.
        with Image.open(path) as still:
            width, height = still.size
            alpha = "A" in still.getbands()
        payload = path.read_bytes()
        chunks = bytearray()
        offset = 12
        while offset < len(payload):
            tag = payload[offset:offset + 4]
            length = int.from_bytes(payload[offset + 4:offset + 8], "little")
            end = offset + 8 + length + length % 2
            if tag in (b"VP8 ", b"VP8L", b"ALPH"):
                chunks.extend(payload[offset:end])
            offset = end
        dimensions = (width - 1).to_bytes(3, "little") + (height - 1).to_bytes(3, "little")
        extended = _riff_chunk(b"VP8X", bytes((2 | (16 if alpha else 0),)) + bytes(3) + dimensions)
        anim = _riff_chunk(b"ANIM", bytes(4) + plays.to_bytes(2, "little"))
        frame = _riff_chunk(b"ANMF", bytes(6) + dimensions + _webp_duration(total_ms) + b"\x02" + chunks)
        path.write_bytes(_riff_chunk(b"RIFF", b"WEBP" + extended + anim + frame))
    if profile:
        # The PNG pipe carries composited RGBA pixels. Carry over the input
        # ICC profile so wide-gamut artwork retains its appearance in a browser.
        replacement = path.with_suffix(".icc.webp")
        icc_chunk = _riff_chunk(b"ICCP", profile)
        with path.open("rb") as original, replacement.open("wb") as corrected:
            header = bytearray(original.read(30))  # RIFF header and extended WebP canvas
            if header[12:16] != b"VP8X":
                raise ValueError("The WebP canvas header is missing.")
            header[4:8] = (path.stat().st_size - 8 + len(icc_chunk)).to_bytes(4, "little")
            header[20] |= 32
            corrected.write(header)
            corrected.write(icc_chunk)
            copyfileobj(original, corrected)
        replacement.replace(path)


def _video_seek(source, start, cancel):
    """Find the frame already visible at a trim point inside a long frame hold."""
    if not start:
        return 0.0
    data = json.loads(probe_output([
        "ffprobe", "-v", "error", "-f", VIDEO_DEMUXERS[source.suffix.lower()], "-select_streams", "V:0",
        "-read_intervals", f"{start:.9f}%{start + 0.001:.9f}",
        "-show_entries", "frame=best_effort_timestamp_time:format=start_time", "-of", "json", str(source)
    ], cancel))
    origin = float(data.get("format", {}).get("start_time", 0))
    for frame in reversed(data.get("frames", [])):
        if stamp := frame.get("best_effort_timestamp_time"):
            relative = float(stamp) - origin
            if relative <= start + 0.000001:
                return max(0, relative - 0.000001)
    return start


def convert_animated_webp(
    source: Path, output_dir: Path, *, lossless: bool | None = None, quality: int = 80,
    max_long_edge: int | None = None, start: float = 0, end: float | None = None,
    width: int = 480, fps: int | None = 12, plays: int = 0, cancel=None, progress=None,
) -> Path:
    """Export GIF/APNG/WebP with its original timing, or a trimmed video."""
    source = Path(source).resolve()
    ext = source.suffix.lower()
    is_image = ext in ANIMATION_IMAGE_SUFFIXES
    if not is_image and ext not in VIDEO_SUFFIXES:
        raise ValueError("Choose an animated GIF, APNG, WebP, MP4, MOV, WebM or MKV.")
    if lossless is not None and type(lossless) is not bool:
        raise ValueError("Choose lossless or lossy WebP compression.")
    if type(quality) is not int or not 1 <= quality <= 100:
        raise ValueError("Choose a WebP quality between 1 and 100.")
    if is_image and max_long_edge is not None and (type(max_long_edge) is not int or max_long_edge < 1):
        raise ValueError("Maximum long edge must be a positive integer.")
    lossless = is_image if lossless is None else lossless
    check_cancelled(cancel)
    with conversion_output(source, output_dir, ".webp", cancel) as out:
        scratch = out.temporary.parent
        boundaries = profile = None
        if is_image:
            inputs, boundaries, plays, profile = _image_input(source, scratch, max_long_edge, cancel, progress)
            filters = "format=bgra"
            total_ms = boundaries[-1]
            encode_seconds = (len(boundaries) - 1) / 10
            initial_percent = 40
        else:
            if fps is not None and (type(fps) is not int or not 1 <= fps <= 120):
                raise ValueError("Choose Original frame rate or a value from 1 to 120 fps.")
            if type(plays) is not int or not 0 <= plays <= 65535:
                raise ValueError("Choose Loop forever, Play once, or up to 65535 total plays.")
            scale = scale_to_width(width)
            length = clip_length(source, start, end, cancel)
            seek = _video_seek(source, start, cancel)
            offset = start - seek
            inputs = ["-ss", f"{seek:.9f}", "-t", f"{length + offset:.9f}",
                      "-f", VIDEO_DEMUXERS[ext], "-i", str(source)]
            timing = ["settb=AVTB", f"setpts='max(0,PTS-STARTPTS-{offset:.9f}/TB)'"]
            if fps is not None:
                timing.append(f"fps={fps}:eof_action=pass")
            filters = ",".join([*timing, f"trim=duration={length:.9f}", scale, "format=bgra"])
            total_ms = round(length * 1000)
            encode_seconds = length
            initial_percent = 0

        def report_time(seconds):
            progress(initial_percent + min(99 - initial_percent, int(seconds / encode_seconds * (99 - initial_percent))))

        command = [
            "ffmpeg", "-hide_banner", "-v", "error", "-nostdin", "-nostats", "-progress", "pipe:1", "-y",
            *inputs, "-map", "0:V:0", "-vf", filters, "-fps_mode", "passthrough", "-enc_time_base", "1:1000",
            "-c:v", "libwebp_anim", "-lossless", str(int(lossless)), "-quality", str(quality),
            "-loop", str(plays), "-an", "-f", "webp", str(out.temporary),
        ]
        run_ffmpeg(command, scratch, cancel, report_time if progress else None)
        check_cancelled(cancel)
        _finish_animation(out.temporary, total_ms, plays, boundaries, profile)
        return out.publish()

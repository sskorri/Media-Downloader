#!/usr/bin/env python3
"""Download media from the command line, a batch file, or a synced queue."""

import argparse
import sys
from pathlib import Path

from src.runtime import use_project_python


if __name__ == "__main__":
    use_project_python(__file__)

try:
    from rich.console import Console
except ModuleNotFoundError as error:
    if error.name != "rich":
        raise
    raise SystemExit("Install requirements.txt into the project .venv using the command in README.md.") from error

from src import storage
from src.downloads import process_urls

console = Console(markup=False, highlight=False)


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description="Download media with yt-dlp or spotDL.",
                                     epilog="To convert local files, run cli.py convert --help.")
    parser.add_argument("urls", nargs="*", help="One or more URLs to download")
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("-b", "--batch", type=Path, help="Read URLs from a text file")
    modes.add_argument("--cron", action="store_true", help="Process the synced queue once")
    modes.add_argument("--history", action="store_true", help="Show the last 20 download and conversion attempts")
    modes.add_argument("--settings", action="store_true", help="Show the active paths")
    modes.add_argument("--set-download-dir", metavar="DIR", help="Save the destination for future downloads")
    parser.add_argument("-v", "--video", action="store_true", help="Keep video on yt-dlp downloads")
    parser.add_argument("--threads", type=int, default=4, help="Concurrent tracks per Spotify playlist")
    parser.add_argument("--parallel", type=int, default=1, help="Concurrent input URLs")
    parser.add_argument("--queue-file", type=Path, help="Queue file to use with --cron")
    args = parser.parse_intermixed_args(argv)
    if args.urls and (args.batch or args.cron or args.history or args.settings or args.set_download_dir is not None):
        parser.error("use direct URLs on their own or choose one of the file, history, or settings modes")
    if args.parallel < 1 or args.threads < 1:
        parser.error("--parallel and --threads must be positive")
    return args


def download(urls, *, video_mode=False, threads=4, parallel=1):
    destination = storage.read_download_dir()
    storage.initialize_state()
    results = process_urls(urls, destination, storage.STATE_DIR, video_mode, threads, parallel)
    exit_code = 0
    for result in results:
        status = "success" if result.success else "failed"
        if result.success:
            console.print(f"OK   {result.url}", style="green")
        else:
            console.print(f"FAIL {result.url} - {result.error[:160]}", style="red")
            exit_code = 1
        storage.log_download(result.url, status, result.tool, result.error)
    return exit_code


def convert_files(argv):
    from src.conversion.animated_webp import convert_animated_webp
    from src.conversion.audio import convert_video_to_audio, probe_audio_tracks
    from src.conversion.images import convert_image
    from src.conversion.video_to_gif import GIF_DITHERS, convert_video_to_gif

    parser = argparse.ArgumentParser(prog="cli.py convert", description="Convert local media files.")
    modes = parser.add_subparsers(dest="mode", required=True)
    photo = modes.add_parser("photo", help="Convert still photos")
    photo.add_argument("files", type=Path, nargs="+", help="JPG, PNG, static WebP or AVIF, BMP, or single-page TIFF")
    photo.add_argument("--to", dest="format", choices=("jpg", "png", "webp", "avif"), required=True)
    photo.add_argument("--quality", type=int, default=90)
    photo.add_argument("--png-compression", type=int, metavar="0-9",
                       help="Lossless PNG compression level (default 6, 0 fastest, 9 most compression)")
    photo.add_argument("--background", default="#ffffff", help="JPEG background color for transparent pixels")
    photo.add_argument("--lossless", action="store_true", help="Use lossless WebP encoding")
    photo.add_argument("--max-long-edge", type=int, help="Shrink images to this many pixels on their longest side")
    gif = modes.add_parser("gif", help="Convert a video clip to an animated GIF")
    gif.add_argument("files", type=Path, nargs="+", help="MP4, MOV, WebM or MKV video files")
    gif.add_argument("--fps", type=int, default=12)
    gif.add_argument("--colors", type=int, default=256, help="Maximum GIF palette size, 4 to 256 colors")
    gif.add_argument("--dither", choices=GIF_DITHERS, default="sierra2_4a", help="GIF dithering method")
    gif.add_argument("--plays", type=int, default=0, help="Total GIF plays, 1 to 65535, or 0 to loop forever")
    animation = modes.add_parser("webp", help="Export an animated WebP from an animation or video")
    animation.add_argument("files", type=Path, nargs="+", help="Animated GIF, PNG/APNG, WebP or video files")
    animation.add_argument("--max-long-edge", type=int, help="Optional pixel cap for animated image inputs")
    animation.add_argument("--fps", default="12", help="Video frame rate or 'original' for source timing")
    animation.add_argument("--plays", type=int, default=0, help="Video playback count (0 loops forever)")
    animation.add_argument("--quality", type=int, default=80, help="Lossy WebP quality (1–100)")
    compression = animation.add_mutually_exclusive_group()
    compression.add_argument("--lossless", dest="lossless", action="store_true")
    compression.add_argument("--lossy", dest="lossless", action="store_false")
    animation.set_defaults(lossless=None)
    for mode in (gif, animation):
        mode.add_argument("--start", type=float, default=0, help="Video start time in seconds")
        mode.add_argument("--end", type=float, help="Video end time in seconds (defaults to the end)")
        mode.add_argument("--width", type=int, default=480, help="Maximum video width in pixels")
    audio = modes.add_parser("audio", help="Extract one audio track from each local video")
    audio.add_argument("files", type=Path, nargs="+", help="MP4, MOV, WebM or MKV video files")
    audio.add_argument("--to", dest="format", choices=("original", "mp3", "wav"), default="original")
    audio.add_argument("--mp3-quality", type=int, metavar="0-9", help="MP3 VBR quality (0 highest, default 2)")
    audio.add_argument("--wav-depth", type=int, choices=(16, 24, 32), help="WAV PCM bit depth (default 24)")
    audio.add_argument("--list-tracks", action="store_true", help="Show stream indices and exit")
    audio.add_argument("--track", nargs=2, action="append", default=[], metavar=("FILE", "INDEX"),
                       help="Select a stream index for one input file (repeatable)")
    options = vars(parser.parse_args(argv))
    mode, files = options.pop("mode"), options.pop("files")
    if mode == "webp":
        try:
            options["fps"] = None if options["fps"].lower() == "original" else int(options["fps"])
        except ValueError:
            animation.error("--fps must be a whole number or 'original'")
    list_tracks = options.pop("list_tracks", False)
    tracks = {}
    for name, index in options.pop("track", []):
        path = Path(name).resolve()
        if path not in {file.resolve() for file in files} or not index.isascii() or not index.isdecimal():
            audio.error("--track requires an input filename and a nonnegative stream index")
        tracks[path] = int(index)
    converter = {"photo": convert_image, "gif": convert_video_to_gif, "webp": convert_animated_webp,
                 "audio": convert_video_to_audio}[mode]
    destination = storage.read_download_dir() / "Converted"
    failed = False
    for file in files:
        before = after = None
        error = ""
        try:
            if list_tracks:
                streams = probe_audio_tracks(file)
                console.print(f"{file} ({len(streams)} audio tracks)")
                for stream in streams:
                    marker = " (default)" if stream["default"] else ""
                    console.print(f"  [{stream['index']}] {stream['label']}{marker}", markup=False)
                continue
            kwargs = {**options, "track": tracks.get(file.resolve())} if mode == "audio" else options
            before = file.stat().st_size
            result = converter(file, destination, **kwargs)
            after = result.stat().st_size
            console.print(f"Saved {result} ({before:,} B -> {after:,} B)", markup=False)
        except (OSError, ValueError, RuntimeError) as exc:
            result = None
            error = str(exc) or type(exc).__name__
            console.print(f"{file}: {error}", style="red", markup=False)
            failed = True
            if list_tracks:
                continue
        try:
            storage.log_conversion(mode, file, result, input_bytes=before, output_bytes=after, error=error)
        except OSError as exc:
            console.print(f"Could not save this entry to History: {exc}", style="yellow", markup=False)
    return int(failed)


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    try:
        if argv[:1] == ["convert"]:
            return convert_files(argv[1:])
        args = parse_args(argv)
        if args.set_download_dir is not None:
            console.print(f"Download directory: {storage.set_download_dir(args.set_download_dir)}")
        elif args.settings:
            console.print(f"Download directory: {storage.read_download_dir()}")
            console.print(f"Settings file: {storage.SETTINGS_FILE}")
            console.print(f"Queue file: {storage.default_queue_path()}")
        elif args.history:
            entries = list(storage.recent_history())
            if not entries:
                console.print("No history yet.")
            for entry in entries:
                label = "OK  " if entry["status"] == "success" else "FAIL"
                if entry.get("kind") == "conversion":
                    detail = entry["path"] or entry["error"]
                    target = f"{entry['sourcePath']} -> {detail}"
                    before, after = entry.get("inputBytes"), entry.get("outputBytes")
                    if before is not None and after is not None:
                        target += f" ({before:,} B -> {after:,} B)"
                else:
                    target = entry["url"]
                console.print(f"{label} {entry['timestamp'][:19]} {entry['tool']:>8} {target}", markup=False)
        elif args.cron:
            queue = args.queue_file or storage.default_queue_path()
            with storage.claimed_queue(queue) as urls:
                if urls is None:
                    console.print(f"Queue file {queue} not found. Nothing to do.")
                elif urls:
                    console.print(f"Processing {len(urls)} links from queue...")
                    return download(urls)
                else:
                    console.print("Queue file contained no valid links.")
        else:
            urls = storage.read_urls(args.batch) if args.batch else args.urls
            if urls:
                return download(urls, video_mode=args.video, threads=args.threads, parallel=args.parallel)
            console.print("No URLs given. Use -h for help.")
    except (OSError, ValueError) as error:
        console.print(f"Error: {error}", style="red")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

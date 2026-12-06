"""Shared cancellable FFmpeg/ffprobe process helpers for local media conversions."""

import subprocess
import time
from tempfile import TemporaryFile
from threading import Event

from .output import check_cancelled

VIDEO_DEMUXERS = {".mp4": "mov", ".mov": "mov", ".webm": "matroska", ".mkv": "matroska"}


def probe_output(command: list[str], cancel: Event | None) -> bytes:
    check_cancelled(cancel)
    deadline = time.monotonic() + 20
    with subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                          creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)) as probe:
        try:
            while True:
                check_cancelled(cancel)
                if time.monotonic() >= deadline:
                    raise ValueError("Timed out reading the media file.")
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
        raise ValueError("Could not read the selected media file.")
    return raw


def run_ffmpeg(command, scratch, cancel, on_time=None):
    """Run a command using -progress pipe:1; report encoded time in seconds."""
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
            raise ValueError(detail or "FFmpeg could not convert this file.")

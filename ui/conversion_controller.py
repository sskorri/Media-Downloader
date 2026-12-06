"""Run a batch of local file conversions off the desktop UI thread."""

from concurrent.futures import CancelledError
from pathlib import Path
from threading import Event, RLock, Thread

from src import storage
from src.conversion.animated_webp import VIDEO_SUFFIXES, convert_animated_webp
from src.conversion.audio import convert_video_to_audio, probe_audio_tracks
from src.conversion.images import convert_image
from src.conversion.video_to_gif import convert_video_to_gif, probe_duration
from ui.explorer import reveal_in_folder


VIDEO_OPTIONS = {"start", "end", "width", "fps"}
OPTIONS = {
    "image": {"format", "quality", "lossless", "background", "max_long_edge", "png_compression"},
    "gif": VIDEO_OPTIONS | {"colors", "dither", "plays"},
    "webp": VIDEO_OPTIONS | {"quality", "lossless", "plays", "max_long_edge"},
    "audio": {"format", "tracks", "mp3_quality", "wav_depth"},
}


class ConversionController:
    def __init__(self):
        self._lock = RLock()
        self._cancel = Event()
        self._worker = None
        self._closed = False
        self._selected = {kind: set() for kind in OPTIONS}
        self._results = []
        self._result = None
        self._status = {"state": "idle", "progress": None, "message": ""}

    def selected(self, kind, paths):
        files = []
        for path in dict.fromkeys(Path(value).resolve() for value in paths):
            duration = None
            size = None
            tracks = []
            try:
                size = path.stat().st_size
                if kind == "gif" or (kind == "webp" and path.suffix.lower() in VIDEO_SUFFIXES):
                    duration = probe_duration(path)
                elif kind == "audio":
                    tracks = probe_audio_tracks(path)
            except (OSError, ValueError, RuntimeError):
                pass  # The worker reports individual file errors and continues the batch.
            preferred = next((item for item in tracks if item["default"]), tracks[0] if tracks else None)
            files.append({"name": path.name, "path": str(path), "size": size, "duration": duration,
                          "tracks": tracks, "selectedTrack": preferred["index"] if preferred else None})
        with self._lock:
            self._selected[kind] = {file["path"] for file in files}
        return files

    def snapshot(self):
        with self._lock:
            return {**self._status, "canReveal": self._result is not None, "results": list(self._results)}

    def start(self, kind, paths, options):
        with self._lock:
            if self._closed or self._status["state"] == "running":
                raise ValueError("A conversion is already running or the window is closing.")
            if (kind not in self._selected or not isinstance(paths, list) or not paths
                    or any(path not in self._selected[kind] for path in paths)):
                raise ValueError("Choose the source files in the file picker first.")
            if not isinstance(options, dict) or options.keys() - OPTIONS[kind]:
                raise ValueError("Unknown conversion option.")
            options = dict(options)
            tracks = options.pop("tracks", {})
            if (not isinstance(tracks, dict) or tracks.keys() - set(paths)
                    or any(type(index) is not int or index < 0 for index in tracks.values())):
                raise ValueError("Choose an audio track from the selected file.")
            output_dir = storage.read_download_dir() / "Converted"
            self._cancel.clear()
            self._result = None
            self._results.clear()
            self._status = {"state": "running", "progress": 0, "message": "Starting conversion…"}
            self._worker = Thread(target=self._run, args=(kind, list(map(Path, paths)), options, tracks, output_dir),
                                  name="local-conversion", daemon=True)
            self._worker.start()
            return self.snapshot()

    def _run(self, kind, paths, options, tracks, output_dir):
        saved = []
        errors = []
        history_warning = ""
        for index, path in enumerate(paths):
            if self._cancel.is_set():
                break

            def progress(value):
                with self._lock:
                    if not self._cancel.is_set():
                        self._status.update(progress=(100 * index + value) // len(paths),
                                            message=f"{index + 1}/{len(paths)} · {path.name}")

            progress(0)
            source_bytes = output_bytes = None
            error = ""
            try:
                source_bytes = path.stat().st_size
                if kind == "image":
                    result = convert_image(path, output_dir, cancel=self._cancel, **options)
                elif kind == "gif":
                    result = convert_video_to_gif(path, output_dir, cancel=self._cancel, progress=progress, **options)
                elif kind == "webp":
                    result = convert_animated_webp(path, output_dir, cancel=self._cancel, progress=progress, **options)
                else:
                    result = convert_video_to_audio(path, output_dir, track=tracks.get(str(path)),
                                                    cancel=self._cancel, progress=progress, **options)
                output_bytes = result.stat().st_size
                row = {"name": result.name, "path": str(result), "sourcePath": str(path),
                       "inputBytes": source_bytes, "outputBytes": output_bytes}
                saved.append(result)
                with self._lock:
                    self._results.append(row)
            except CancelledError:
                break
            except Exception as exc:
                result = None
                error = str(exc) or type(exc).__name__
                errors.append(f"{path.name}: {error}")
            try:
                storage.log_conversion(kind, path, result, input_bytes=source_bytes, output_bytes=output_bytes,
                                       error=error)
            except OSError as exc:
                history_warning = f" Some entries could not be saved to History: {exc}"

        with self._lock:
            self._result = saved[0] if len(saved) == 1 else output_dir if saved else None
            message = f"Saved {len(saved)} of {len(paths)}."
            if errors:
                message += " " + " · ".join(errors)
            if self._cancel.is_set() and len(saved) + len(errors) < len(paths):
                state, message = "cancelled", "Cancelled. " + message
            else:
                state = "error" if errors else "done"
            if state == "done" and len(saved) == 1:
                message = f"Saved {saved[0].name}"
            self._status.update(state=state, message=message + history_warning,
                                progress=self._status["progress"] if state == "cancelled" else 100)

    def action(self, action):
        with self._lock:
            if action == "cancel" and self._status["state"] == "running":
                self._cancel.set()
                self._status["message"] = "Cancelling…"
            elif action == "reveal" and self._result is not None:
                reveal_in_folder(self._result)
            else:
                raise ValueError("This conversion action is unavailable.")
            return self.snapshot()

    def shutdown(self):
        with self._lock:
            self._closed = True
            self._cancel.set()
            worker = self._worker
        if worker is not None:
            worker.join()


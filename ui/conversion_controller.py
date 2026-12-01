"""Run a batch of local file conversions off the desktop UI thread."""

from concurrent.futures import CancelledError
from pathlib import Path
from threading import Event, RLock, Thread

from src import storage
from src.conversion.images import convert_image
from src.conversion.video_to_gif import convert_video_to_gif, probe_duration
from ui.explorer import reveal_in_folder


class ConversionController:
    def __init__(self):
        self._lock = RLock()
        self._cancel = Event()
        self._worker = None
        self._closed = False
        self._selected = {"image": set(), "gif": set()}
        self._result = None
        self._status = {"state": "idle", "progress": None, "message": ""}

    def selected(self, kind, paths):
        files = []
        for path in dict.fromkeys(Path(value).resolve() for value in paths):
            duration = None
            if kind == "gif":
                try:
                    duration = probe_duration(path)
                except (OSError, ValueError, RuntimeError):
                    pass  # The conversion reports the individual file error.
            files.append({"name": path.name, "path": str(path), "duration": duration})
        with self._lock:
            self._selected[kind] = {file["path"] for file in files}
        return files

    def snapshot(self):
        with self._lock:
            return {**self._status, "canReveal": self._result is not None}

    def start(self, kind, paths, options):
        with self._lock:
            if self._closed or self._status["state"] == "running":
                raise ValueError("A conversion is already running or the window is closing.")
            if (kind not in self._selected or not isinstance(paths, list) or not paths
                    or any(path not in self._selected[kind] for path in paths)):
                raise ValueError("Choose the source files in the file picker first.")
            keys = {"format", "quality", "background", "lossless"} if kind == "image" else {"start", "end", "width", "fps"}
            if not isinstance(options, dict) or options.keys() - keys:
                raise ValueError("Unknown conversion option.")
            output_dir = storage.read_download_dir() / "Converted"
            self._cancel.clear()
            self._result = None
            self._status = {"state": "running", "progress": 0, "message": "Starting conversion…"}
            self._worker = Thread(target=self._run, args=(kind, list(map(Path, paths)), options, output_dir),
                                  name="local-conversion", daemon=True)
            self._worker.start()
            return self.snapshot()

    def _run(self, kind, paths, options, output_dir):
        saved = []
        errors = []
        for index, path in enumerate(paths):
            if self._cancel.is_set():
                break

            def progress(value):
                with self._lock:
                    if not self._cancel.is_set():
                        self._status.update(progress=(100 * index + value) // len(paths),
                                            message=f"{index + 1}/{len(paths)} · {path.name}")

            progress(0)
            try:
                if kind == "image":
                    result = convert_image(path, output_dir, cancel=self._cancel, **options)
                else:
                    result = convert_video_to_gif(path, output_dir, cancel=self._cancel, progress=progress, **options)
                saved.append(result)
            except CancelledError:
                break
            except Exception as exc:
                errors.append(f"{path.name}: {exc}")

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
            self._status.update(state=state, message=message,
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


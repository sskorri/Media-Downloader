import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from concurrent.futures import CancelledError
from pathlib import Path
from threading import Event
from unittest.mock import Mock, patch
from zipfile import ZipFile

from PIL import Image

import cli
from src import storage
from ui.gui import DownloadApi
from ui.gui_controller import GuiController
from ui.windows.package_release import package_release


class ConversionPackageTests(unittest.TestCase):
    def test_extracted_light_package_imports_the_native_controller_and_nested_modules(self):
        source = Path(__file__).resolve().parents[1]
        work = Path(self.enterContext(tempfile.TemporaryDirectory()))
        project = work / "build"
        project.mkdir()
        for folder in ("src", "ui"):
            shutil.copytree(source / folder, project / folder, ignore=shutil.ignore_patterns("__pycache__"))
        for name in ("cli.py", "README.md", "LICENSE", "requirements.txt"):
            shutil.copyfile(source / name, project / name)
        (project / "Media Downloader.exe").touch()

        archive = package_release(project / "dist")
        extracted = work / "unpacked" / "Media Downloader"
        with ZipFile(archive) as package:
            package.extractall(extracted.parent)
        # A fresh, isolated interpreter prevents the checkout from supplying missing modules.
        check = subprocess.run(
            [sys.executable, "-I", "-B", "-c",
             "import sys; from pathlib import Path; sys.path.insert(0, str(Path.cwd())); "
             "from ui.gui_controller import GuiController; from src.conversion import images, video_to_gif; "
             "print(Path(images.__file__).resolve()); print(Path(video_to_gif.__file__).resolve())"],
            cwd=extracted, capture_output=True, text=True, timeout=20,
        )
        self.assertEqual(check.returncode, 0, check.stderr)
        self.assertEqual(list(map(Path, check.stdout.splitlines())), [
            extracted / "src" / "conversion" / filename for filename in ("images.py", "video_to_gif.py")
        ])


class ConversionBridgeTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(patch.dict(os.environ, {"HOME": str(self.root), "USERPROFILE": str(self.root)}))
        self.enterContext(patch.multiple(storage, PROJECT_DIR=self.root, STATE_DIR=self.root / "data",
                                        SETTINGS_FILE=self.root / "data" / "settings.json"))
        self.enterContext(patch.dict(sys.modules, {"webview": Mock()}))
        gui = GuiController()
        self.addCleanup(gui.shutdown)
        self.api = DownloadApi(gui)
        self.api._window = Mock()
        self.api.save_dir("my downloads")
        self.output = self.root / "my downloads" / "Converted"
        self.photo = self.root / "sample.png"
        Image.new("RGB", (4, 3), "blue").save(self.photo)

    def pick(self, *paths):
        self.api._window.create_file_dialog.return_value = [str(path) for path in paths]
        return [item["path"] for item in self.api.pick_conversion_files("image")]

    def finished(self):
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            status = self.api.snapshot()["conversion"]
            if status["state"] != "running":
                return status
            time.sleep(0.01)
        self.fail("The conversion worker did not finish.")

    def test_picker_to_finished_file_and_reveal(self):
        with self.assertRaises(ValueError):
            self.api.start_conversion("image", [str(self.photo)], {"format": "jpg"})
        paths = self.pick(self.photo, self.photo)
        self.assertEqual(paths, [str(self.photo)])
        self.assertTrue(self.api._window.create_file_dialog.call_args.kwargs["allow_multiple"])
        self.api.start_conversion("image", paths, {"format": "jpg"})
        status = self.finished()
        self.assertEqual((status["state"], status["progress"], status["canReveal"]), ("done", 100, True))
        converted = self.output / "sample.jpg"
        self.assertEqual(status["results"], [{
            "name": converted.name, "path": str(converted), "sourcePath": str(self.photo),
            "inputBytes": self.photo.stat().st_size, "outputBytes": converted.stat().st_size,
        }])
        with Image.open(converted) as result:
            self.assertEqual((result.format, result.size), ("JPEG", (4, 3)))
        with patch("ui.conversion_controller.reveal_in_folder") as reveal:
            self.api.conversion_action("reveal")
            reveal.assert_called_once_with(converted)

    def test_audio_track_override_is_scoped_to_one_file_and_sizes_match(self):
        first, second = self.root / "one.mkv", self.root / "two.mkv"
        first.write_bytes(b"first source")
        second.write_bytes(b"second source")
        choices = [{"index": 1, "label": "Main", "default": False},
                   {"index": 2, "label": "Commentary", "default": True}]
        self.api._window.create_file_dialog.return_value = [str(first), str(second)]
        with patch("ui.conversion_controller.probe_audio_tracks", return_value=choices):
            selected = self.api.pick_conversion_files("audio")
        self.assertEqual([file["selectedTrack"] for file in selected], [2, 2])
        self.assertEqual([file["size"] for file in selected], [first.stat().st_size, second.stat().st_size])
        seen = {}

        def export(path, output, *, track, **kwargs):
            seen[path] = track
            output.mkdir(parents=True, exist_ok=True)
            dest = output / (path.stem + ".mp3")
            dest.write_bytes(b"audio")
            return dest

        with patch("ui.conversion_controller.convert_video_to_audio", side_effect=export):
            self.api.start_conversion("audio", [file["path"] for file in selected],
                                      {"format": "mp3", "tracks": {str(first): 1, str(second): 2}})
            status = self.finished()
        self.assertEqual(seen, {first: 1, second: 2})
        self.assertEqual(status["state"], "done")
        self.assertEqual([row["outputBytes"] for row in status["results"]], [5, 5])
        history = self.api.snapshot()["hist"]
        self.assertEqual([(row["tool"], row["sourcePath"]) for row in history],
                         [("Audio", str(second)), ("Audio", str(first))])

    def test_bad_input_does_not_stop_later_files(self):
        invalid = self.root / "broken.jpg"
        invalid.write_bytes(b"invalid JPEG")
        self.api.start_conversion("image", self.pick(invalid, self.photo), {"format": "webp"})
        status = self.finished()
        self.assertEqual(status["state"], "error")
        self.assertIn(invalid.name, status["message"])
        self.assertTrue(status["canReveal"])
        self.assertEqual(list(self.output.iterdir()), [self.output / "sample.webp"])
        self.assertEqual([row["name"] for row in status["results"]], ["sample.webp"])
        history = self.api.snapshot()["hist"]
        self.assertEqual([(row["ok"], row["sourcePath"]) for row in history],
                         [(True, str(self.photo)), (False, str(invalid))])
        self.assertEqual(history[0]["outputBytes"], (self.output / "sample.webp").stat().st_size)
        self.assertEqual(history[1]["inputBytes"], invalid.stat().st_size)
        self.assertTrue(history[1]["error"])
        self.assertFalse(history[1]["path"])

    def test_cancel_reaches_worker_and_clears_reveal(self):
        entered = Event()

        def wait_for_cancel(path, destination, *, cancel, **options):
            entered.set()
            if not cancel.wait(5):
                raise TimeoutError("The GUI did not signal cancellation.")
            raise CancelledError()

        with patch("ui.conversion_controller.convert_image", side_effect=wait_for_cancel):
            self.api.start_conversion("image", self.pick(self.photo), {"format": "jpg"})
            self.assertTrue(entered.wait(5))
            self.api.conversion_action("cancel")
            status = self.finished()
        self.assertEqual((status["state"], status["canReveal"]), ("cancelled", False))
        self.assertEqual(status["results"], [])
        self.assertFalse(self.output.exists())
        self.assertEqual(self.api.snapshot()["hist"], [])

    def test_cli_and_desktop_share_persisted_history_with_legacy_downloads(self):
        legacy = {"url": "https://example.org/clip", "status": "success", "tool": "yt-dlp",
                  "timestamp": "2025-01-01T12:34:56", "extra": ""}
        log = storage.STATE_DIR / storage.HISTORY_NAME
        log.write_text(json.dumps(legacy), encoding="utf-8")
        missing = self.root / "missing.png"
        with patch.object(cli.console, "print"):
            result = cli.main(["convert", "photo", str(missing), str(self.photo), "--to", "jpg"])
        self.assertEqual(result, 1)
        output = self.output / "sample.jpg"
        history = self.api.snapshot()["hist"]
        self.assertEqual(len(history), 3)
        converted, failed, downloaded = history
        self.assertEqual((converted["kind"], converted["ok"], converted["sourcePath"], converted["path"]),
                         ("conversion", True, str(self.photo), str(output)))
        self.assertEqual((converted["inputBytes"], converted["outputBytes"]),
                         (self.photo.stat().st_size, output.stat().st_size))
        self.assertEqual((failed["ok"], failed["sourcePath"]), (False, str(missing)))
        self.assertEqual((downloaded["ok"], downloaded["url"]), (True, legacy["url"]))
        record = storage.recent_history()[-1]
        self.assertFalse(Path(record["path"]).is_absolute())
        self.assertFalse(Path(record["sourcePath"]).is_absolute())

        self.api.start_conversion("image", self.pick(self.photo), {"format": "jpg"})
        status = self.finished()
        second_output = Path(status["results"][0]["path"])
        self.assertNotEqual(second_output, output)
        after = self.api.snapshot()["hist"]
        self.assertEqual(after[0]["path"], str(second_output))
        self.assertEqual(after[1:], history)
        reopened = GuiController()
        self.addCleanup(reopened.shutdown)
        self.assertEqual(reopened.snapshot()["hist"], after)
        with patch.object(cli.console, "print") as display:
            self.assertEqual(cli.main(["--history"]), 0)
        listing = "\n".join(str(call.args[0]) for call in display.call_args_list)
        for name in (legacy["url"], output.name, second_output.name, missing.name):
            self.assertIn(name, listing)

    def test_inspecting_audio_tracks_does_not_create_conversion_history(self):
        source = self.root / "tracks.mkv"
        source.write_bytes(b"fixture")
        with patch("src.conversion.audio.probe_audio_tracks", return_value=[]), patch.object(cli.console, "print"):
            self.assertEqual(cli.main(["convert", "audio", str(source), "--list-tracks"]), 0)
        self.assertEqual(self.api.snapshot()["hist"], [])

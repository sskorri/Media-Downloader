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
        with Image.open(converted) as result:
            self.assertEqual((result.format, result.size), ("JPEG", (4, 3)))
        with patch("ui.conversion_controller.reveal_in_folder") as reveal:
            self.api.conversion_action("reveal")
            reveal.assert_called_once_with(converted)

    def test_bad_input_does_not_stop_later_files(self):
        invalid = self.root / "broken.jpg"
        invalid.write_bytes(b"invalid JPEG")
        self.api.start_conversion("image", self.pick(invalid, self.photo), {"format": "webp"})
        status = self.finished()
        self.assertEqual(status["state"], "error")
        self.assertIn(invalid.name, status["message"])
        self.assertTrue(status["canReveal"])
        self.assertEqual(list(self.output.iterdir()), [self.output / "sample.webp"])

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
        self.assertFalse(self.output.exists())

import shutil
import subprocess
import tempfile
import unittest
from concurrent.futures import CancelledError
from pathlib import Path
from threading import Event

from PIL import Image

from src.conversion.video_to_gif import convert_video_to_gif, probe_duration


@unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "requires FFmpeg and ffprobe")
class GifConversionTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.source = self.root / "example clip.mp4"
        self.destination = self.root / "Converted 100% %03d"
        self.ffmpeg("-f", "lavfi", "-i", "testsrc2=size=96x48:rate=12:duration=2",
                    "-c:v", "mpeg4", str(self.source))

    @staticmethod
    def ffmpeg(*args):
        subprocess.run(["ffmpeg", "-nostdin", "-v", "error", *args], check=True)

    def test_trimmed_gif_preserves_aspect_timing_and_previous_result(self):
        self.assertAlmostEqual(probe_duration(self.source), 2.0, places=2)
        self.destination.mkdir()
        existing = self.destination / "example clip.gif"
        existing.write_bytes(b"previous output")
        result = convert_video_to_gif(self.source, self.destination, start=0.5, end=1.25, width=36, fps=8)
        self.assertNotEqual(result, existing)
        self.assertEqual(existing.read_bytes(), b"previous output")
        with Image.open(result) as gif:
            self.assertEqual(gif.size, (36, 18))
            self.assertEqual(gif.info["loop"], 0)
            self.assertEqual(gif.n_frames, 6)
            total_ms = 0
            for i in range(gif.n_frames):
                gif.seek(i)
                total_ms += gif.info["duration"]
            self.assertAlmostEqual(total_ms, 750, delta=15)

    def test_rotated_mov_is_upright_without_upscaling(self):
        portrait = self.root / "phone.mov"
        self.ffmpeg("-display_rotation:v:0", "90", "-i", str(self.source), "-c", "copy", str(portrait))
        result = convert_video_to_gif(portrait, self.destination)
        with Image.open(result) as gif:
            self.assertEqual(gif.size, (48, 96))

    def test_palette_dithering_and_total_plays_affect_the_saved_gif(self):
        options = {"end": 0.5, "fps": 8, "colors": 8}
        plain = convert_video_to_gif(self.source, self.destination, dither="none", plays=1, **options)
        ordered = convert_video_to_gif(self.source, self.destination, dither="bayer", plays=3, **options)
        with Image.open(plain) as once, Image.open(ordered) as three:
            self.assertNotIn("loop", once.info)
            self.assertEqual(three.info["loop"], 2)
            first, second = once.convert("RGB"), three.convert("RGB")
            self.assertLessEqual(len(first.getcolors()), 8)
            self.assertLessEqual(len(second.getcolors()), 8)
            self.assertNotEqual(first.tobytes(), second.tobytes())

    def test_invalid_gif_settings_leave_no_output(self):
        for options in ({"colors": 3}, {"colors": 257}, {"colors": True}, {"dither": "unknown"},
                        {"plays": -1}, {"plays": 65536}, {"plays": True}):
            with self.subTest(options=options), self.assertRaises(ValueError):
                convert_video_to_gif(self.source, self.destination, **options)
        self.assertFalse(self.destination.exists())

    def test_trimmed_webm_mkv_and_unindexed_webm_select_the_video_track(self):
        for suffix, codec, live in ((".webm", "libvpx-vp9", False), (".MKV", "ffv1", False),
                                    (".webm", "libvpx-vp9", True)):
            with self.subTest(suffix=suffix, live=live):
                clip = self.root / f"clip-{live}{suffix}"
                # Three seconds of audio first, two seconds of changing video second.
                self.ffmpeg("-f", "lavfi", "-i", "sine=duration=3",
                            "-f", "lavfi", "-i", "testsrc2=size=96x48:rate=8:duration=2",
                            "-map", "0:a", "-map", "1:v",
                            "-vf", "drawbox=w=32:h=32:c=red:t=fill,drawbox=w=32:h=32:c=blue:t=fill:enable='gte(t,1)'",
                            "-c:a", "libopus", "-c:v", codec, "-live", str(int(live)), str(clip))
                self.assertAlmostEqual(probe_duration(clip), 2, delta=0.025)
                result = convert_video_to_gif(clip, self.destination, start=1, end=1.75, width=48, fps=8)
                with Image.open(result) as gif:
                    self.assertEqual((gif.size, gif.n_frames, gif.info["loop"]), ((48, 24), 6, 0))
                    red, _, blue = gif.convert("RGB").getpixel((3, 3))
                    self.assertGreater(blue, red + 100)

    def test_invalid_trim_and_cancel_leave_no_output(self):
        with self.assertRaises(ValueError):
            convert_video_to_gif(self.source, self.destination, start=1, end=0.5)
        cancel = Event()
        with self.assertRaises(CancelledError):
            convert_video_to_gif(self.source, self.destination, cancel=cancel, progress=lambda value: cancel.set())
        self.assertEqual(list(self.destination.iterdir()), [])

    def test_rejects_audio_only_containers(self):
        for suffix, codec in ((".mp4", "aac"), (".mkv", "aac"), (".webm", "libopus")):
            with self.subTest(suffix=suffix):
                audio = self.root / ("audio only" + suffix)
                self.ffmpeg("-f", "lavfi", "-i", "sine=duration=0.2", "-c:a", codec, str(audio))
                with self.assertRaisesRegex(ValueError, "no video track"):
                    convert_video_to_gif(audio, self.destination)
        self.assertFalse(self.destination.exists())

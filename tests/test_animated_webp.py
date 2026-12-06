import shutil
import subprocess
import tempfile
import unittest
from concurrent.futures import CancelledError
from pathlib import Path
from threading import Event

from PIL import Image, ImageCms, ImageDraw

from src.conversion.animated_webp import convert_animated_webp


def frames(path):
    with Image.open(path) as image:
        played = []
        pixels = []
        for i in range(image.n_frames):
            image.seek(i)
            image.load()
            played.append(image.info["duration"])
            pixels.append(image.convert("RGBA"))
        return image.info["loop"], played, pixels


@unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "requires FFmpeg and ffprobe")
class AnimatedWebpTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.output = self.root / "exports %03d"
        self.art = []
        for x in (1, 11, 4):
            layer = Image.new("RGBA", (32, 16))
            ImageDraw.Draw(layer).rectangle((x, 4, x + 4, 9), fill=(83, 148, 229, 255))
            self.art.append(layer)

    def video(self, *args):
        subprocess.run(["ffmpeg", "-hide_banner", "-v", "error", "-nostdin", *args], check=True)

    def test_gif_disposal_and_frame_delays_with_all_loop_conventions(self):
        for label, options, expected in (("once", {}, 1), ("twice", {"loop": 1}, 2), ("forever", {"loop": 0}, 0)):
            with self.subTest(label=label):
                path = self.root / (label + ".gif")
                self.art[0].save(path, save_all=True, append_images=self.art[1:], disposal=2,
                                 duration=[40, 500, 130], **options)
                converted = convert_animated_webp(path, self.output)
                loop, delays, actual = frames(converted)
                self.assertEqual((loop, delays), (expected, [40, 500, 130]))
                with Image.open(path) as src:
                    for i, output in enumerate(actual):
                        src.seek(i)
                        self.assertEqual(output.tobytes(), src.convert("RGBA").tobytes())

    def test_apng_poster_excluded_webp_roundtrip_and_long_edge(self):
        source = self.root / "poster.png"
        profile = ImageCms.ImageCmsProfile(ImageCms.createProfile("sRGB")).tobytes()
        Image.new("RGBA", (32, 16), "red").save(source, save_all=True, append_images=self.art,
            default_image=True, loop=3, duration=[50, 750, 250], icc_profile=profile)
        first = convert_animated_webp(source, self.output)
        with Image.open(first) as image:
            self.assertEqual(image.info.get("icc_profile"), profile)
        loop, delays, decoded = frames(first)
        self.assertEqual((loop, delays), (3, [50, 750, 250]))
        for a, b in zip(self.art, decoded, strict=True):
            self.assertEqual(a.tobytes(), b.tobytes())
        smaller = convert_animated_webp(first, self.output, lossless=False, quality=72, max_long_edge=16)
        loop, durations, pixels = frames(smaller)
        self.assertEqual((loop, durations, pixels[0].size), (3, delays, (16, 8)))
        self.assertNotEqual(first, smaller)

    def test_animation_rejects_still_inputs_and_cancels_cleanly(self):
        path = self.root / "still.webp"
        self.art[0].save(path)
        with self.assertRaisesRegex(ValueError, "still image"):
            convert_animated_webp(path, self.output)
        source = self.root / "clip.gif"
        self.art[0].save(source, save_all=True, append_images=self.art[1:], duration=80)
        cancel = Event()
        with self.assertRaises(CancelledError):
            convert_animated_webp(source, self.output, cancel=cancel, progress=lambda _: cancel.set())
        self.assertFalse(list(self.output.iterdir()))

    def test_video_custom_source_and_default_fps_and_loops(self):
        source = self.root / "animation.mp4"
        self.video("-f", "lavfi", "-i", "testsrc=size=64x32:rate=60:duration=1", "-c:v", "mpeg4", str(source))
        for opts, n, loops in (({}, 12, 0), ({"fps": 24, "plays": 1}, 24, 1), ({"fps": None, "plays": 3}, 60, 3)):
            with self.subTest(opts=opts):
                result = convert_animated_webp(source, self.output, width=48, lossless=True, **opts)
                loop, durations, images = frames(result)
                self.assertEqual((len(images), loop, sum(durations), images[0].size), (n, loops, 1000, (48, 24)))

    def test_vfr_trimmed_final_frame_duration(self):
        # Input presents four distinct frames at 0, 40, 200 and 240 ms.
        source = self.root / "vfr.mkv"
        self.video("-f", "lavfi", "-i", "testsrc=size=48x32:rate=25:duration=0.16", "-vf",
                   "setpts='if(lt(N,2),N,N+3)'", "-fps_mode", "vfr", "-c:v", "ffv1", str(source))
        for start, end, expected in ((0, None, [40, 160, 40, 40]), (0, 0.257, [40, 160, 40, 17]),
                                     (0.1, 0.257, [100, 40, 17])):
            with self.subTest(start=start, end=end):
                path = convert_animated_webp(source, self.output, start=start, end=end, fps=None, lossless=True)
                self.assertEqual(frames(path)[1], expected)

    def test_visually_constant_video_retains_declared_duration(self):
        source = self.root / "constant.mov"
        self.video("-f", "lavfi", "-i", "color=red:size=48x32:rate=12:duration=1", "-c:v", "mpeg4", str(source))
        loop, durations, _ = frames(convert_animated_webp(source, self.output, plays=3))
        self.assertEqual((loop, sum(durations)), (3, 1000))

import tempfile
import unittest
from concurrent.futures import CancelledError, ThreadPoolExecutor
from pathlib import Path
from threading import Event

from PIL import Image, ImageCms

from src.conversion.images import convert_image


class PhotoConversionTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.output = self.root / "converted"

    def test_supported_formats_round_trip_and_preserve_orientation_and_profile(self):
        source = self.root / "portrait.jpg"
        exif = Image.Exif()
        exif[274] = 6
        profile = ImageCms.ImageCmsProfile(ImageCms.createProfile("sRGB")).tobytes()
        Image.new("RGB", (20, 32), "#126244").save(source, exif=exif, icc_profile=profile)
        for target in ("png", "webp", "avif", "jpg"):
            with self.subTest(target=target):
                source = convert_image(source, self.output, target)
                with Image.open(source) as result:
                    self.assertEqual(result.format, "JPEG" if target == "jpg" else target.upper())
                    self.assertEqual(result.size, (32, 20))
                    self.assertIsNone(result.getexif().get(274))
                    self.assertEqual(result.info.get("icc_profile"), profile)

    def test_alpha_and_jpeg_background(self):
        source = self.root / "transparent.png"
        Image.new("RGBA", (24, 24), (255, 0, 0, 128)).save(source)
        for target in ("png", "webp", "avif"):
            with self.subTest(target=target):
                path = convert_image(source, self.output, target, lossless=target == "webp")
                with Image.open(path) as result:
                    self.assertAlmostEqual(result.convert("RGBA").getpixel((12, 12))[3], 128, delta=1)
        path = convert_image(source, self.output, "jpg", background="#0000ff")
        with Image.open(path) as result:
            pixel = result.getpixel((12, 12))
            for actual, expected in zip(pixel, (128, 0, 127)):
                self.assertAlmostEqual(actual, expected, delta=3)

    def test_png_compression_changes_file_size_and_keeps_pixels(self):
        source = self.root / "solid.png"
        image = Image.new("RGBA", (240, 180), (10, 20, 30, 70))
        image.save(source)
        fast = convert_image(source, self.output, "png", png_compression=0)
        small = convert_image(source, self.output, "png", png_compression=9)
        self.assertLess(small.stat().st_size, fast.stat().st_size)
        for path in (fast, small):
            with Image.open(path) as result:
                self.assertEqual(result.tobytes(), image.tobytes())
        with self.assertRaisesRegex(ValueError, "0 to 9"):
            convert_image(source, self.output, "png", png_compression=10)
        with self.assertRaisesRegex(ValueError, "only to PNG"):
            convert_image(source, self.output, "jpg", png_compression=3)

    def test_bmp_and_tiff_are_inputs_only(self):
        photo = Image.new("RGB", (3, 2), "#ff0000")
        photo.putpixel((0, 0), (0, 0, 255))
        for suffix in (".bmp", ".tif", ".tiff"):
            with self.subTest(suffix=suffix):
                source = self.root / ("photo" + suffix)
                if suffix == ".bmp":
                    photo.save(source)
                    expected = photo
                else:
                    photo.save(source, tiffinfo={274: 6}, compression="tiff_lzw")
                    expected = photo.transpose(Image.Transpose.ROTATE_270)
                path = convert_image(source, self.output, "png")
                with Image.open(path) as result:
                    self.assertEqual(result.size, expected.size)
                    self.assertEqual(result.tobytes(), expected.tobytes())
                    self.assertIsNone(result.getexif().get(274))
                with self.assertRaisesRegex(ValueError, "output format"):
                    convert_image(source, self.output, suffix[1:])

    def test_scanned_gray16_and_print_cmyk_tiffs(self):
        source = self.root / "gray16.tif"
        pixels = Image.new("I;16B", (1, 1), 40960)
        pixels.save(source)
        path = convert_image(source, self.output, "png")
        with Image.open(path) as result:
            self.assertEqual(result.getpixel((0, 0)), 40960)
        path = convert_image(source, self.output, "webp", lossless=True)
        with Image.open(path) as result:
            self.assertEqual(result.getpixel((0, 0)), (159, 159, 159))
        source = self.root / "print.tiff"
        Image.new("CMYK", (8, 8), (255, 0, 0, 0)).save(source)
        path = convert_image(source, self.output, "png")
        with Image.open(path) as result:
            self.assertEqual(result.getpixel((0, 0)), (0, 255, 255))

    def test_rejects_multiframe_or_unsupported_content_without_output(self):
        source = self.root / "animation.webp"
        frame = Image.new("RGB", (8, 8), "red")
        frame.save(source, save_all=True, append_images=[Image.new("RGB", (8, 8), "blue")], duration=100)
        with self.assertRaisesRegex(ValueError, "multiple frames"):
            convert_image(source, self.output, "jpg")
        # Detect a multipage TIFF by its content even with a misleading suffix.
        frame.save(source, format="TIFF", save_all=True, append_images=[frame])
        with self.assertRaisesRegex(ValueError, "multiple pages"):
            convert_image(source, self.output, "jpg")
        frame.save(source, format="GIF")
        with self.assertRaisesRegex(ValueError, "readable"):
            convert_image(source, self.output, "png")
        self.assertFalse(self.output.exists())

    def test_16_bit_grayscale_preserves_tones_and_transparent_sample(self):
        source = self.root / "gray.png"
        pixels = Image.new("I;16", (2, 1), 32768)
        pixels.putpixel((1, 0), 32896)
        pixels.save(source, transparency=32768)
        path = convert_image(source, self.output, "webp", lossless=True)
        with Image.open(path) as result:
            self.assertEqual(result.getpixel((0, 0))[3], 0)
            self.assertEqual(result.getpixel((1, 0)), (128, 128, 128, 255))

    def test_max_long_edge_preserves_orientation_depth_and_small_images(self):
        source = self.root / "portrait.tiff"
        Image.new("I;16B", (60, 30), 40960).save(source, tiffinfo={274: 6})
        for cap, size in ((None, (30, 60)), (20, (10, 20)), (100, (30, 60))):
            with self.subTest(cap=cap):
                out = convert_image(source, self.output, "png", max_long_edge=cap)
                with Image.open(out) as result:
                    self.assertEqual(result.size, size)
                    self.assertEqual(result.getpixel((0, 0)), 40960)
        with self.assertRaisesRegex(ValueError, "positive"):
            convert_image(source, self.output, "png", max_long_edge=0)

    def test_resized_palette_preserves_transparent_edges(self):
        source = self.root / "palette.png"
        frame = Image.new("P", (24, 12), 0)
        frame.putpalette([0, 0, 0, 255, 0, 0])
        frame.paste(1, (8, 0, 24, 12))
        frame.save(source, transparency=0)
        out = convert_image(source, self.output, "png", max_long_edge=12)
        with Image.open(out) as result:
            rgba = result.convert("RGBA")
            self.assertEqual(rgba.getpixel((0, 3))[3], 0)
            self.assertEqual(rgba.getpixel((10, 3)), (255, 0, 0, 255))
            self.assertTrue(any(0 < rgba.getpixel((x, 3))[3] < 255 for x in range(12)))

    def test_concurrent_names_preserve_source_and_cancel_leaves_no_partials(self):
        source = self.root / "image.png"
        Image.new("RGB", (8, 8), "blue").save(source)
        original = source.read_bytes()
        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(convert_image, source, self.root, "png") for _ in range(2)]
            names = {future.result().name for future in futures}
        self.assertEqual(names, {"image (2).png", "image (3).png"})
        self.assertEqual(source.read_bytes(), original)
        cancel = Event()
        cancel.set()
        with self.assertRaises(CancelledError):
            convert_image(source, self.output, "png", cancel=cancel)
        self.assertFalse(self.output.exists())
        self.assertEqual(sorted(p.name for p in self.root.iterdir()), sorted(names | {source.name}))


if __name__ == "__main__":
    unittest.main()

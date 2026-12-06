"""Convert a still photo, honoring its display orientation and transparency."""

import io
import re
from contextlib import ExitStack
from pathlib import Path
from threading import Event

from PIL import Image, ImageCms, ImageMath, ImageOps, UnidentifiedImageError

from .output import check_cancelled, conversion_output

INPUT_FORMATS = ("JPEG", "PNG", "WEBP", "AVIF", "BMP", "TIFF")
OUTPUT_SUFFIXES = {"JPEG": ".jpg", "PNG": ".png", "WEBP": ".webp", "AVIF": ".avif"}


def _prepare_pixels(image: Image.Image, target: str, background: str) -> Image.Image:
    if image.mode in ("CMYK", "LAB"):
        if profile := image.info.get("icc_profile"):
            return ImageCms.profileToProfile(
                image, io.BytesIO(profile), ImageCms.createProfile("sRGB"), outputMode="RGB"
            )
        return image.convert("RGB")

    if image.mode in ("I", "F"):
        raise ValueError("Choose an unsigned 8-bit or 16-bit grayscale TIFF, or a color photo.")
    if image.mode in ("YCbCr", "RGBX"):
        image = image.convert("RGB")
    elif image.mode == "PA":
        image = image.convert("RGBA")

    if target == "PNG":
        return image
    if image.mode.startswith("I;16"):
        # Pillow's ordinary 16-bit -> RGB conversion clips values above 255.
        full = image.convert("I")
        image = full.point(lambda value: (value + 128) / 257).convert("L")
        if (key := image.info.pop("transparency", None)) is not None:
            # Match the original sample before neighboring shades are rounded together.
            alpha = ImageMath.lambda_eval(lambda args: (args["gray"] != key) * 255, gray=full)
            image.putalpha(alpha.convert("L"))

    if not image.has_transparency_data and target == "JPEG" and image.mode == "L":
        return image
    if image.mode in ("L", "LA") and (profile := image.info.get("icc_profile")):
        # A grayscale profile cannot be attached to RGB pixels after conversion.
        rgb = ImageCms.profileToProfile(
            image.convert("L"), io.BytesIO(profile), ImageCms.createProfile("sRGB"), outputMode="RGB"
        )
        if image.has_transparency_data:
            rgb.putalpha(image.convert("RGBA").getchannel("A"))
        image = rgb
    if image.has_transparency_data:
        rgba = image.convert("RGBA")
        if target != "JPEG":
            return rgba
        matte = Image.new("RGB", rgba.size, background)
        matte.paste(rgba, mask=rgba.getchannel("A"))
        if profile := rgba.info.get("icc_profile"):
            matte.info["icc_profile"] = profile
        return matte
    return image.convert("RGB")


def resize_to_long_edge(image: Image.Image, max_long_edge: int | None) -> Image.Image:
    if max_long_edge is None:
        return image
    if type(max_long_edge) is not int or max_long_edge < 1:
        raise ValueError("The maximum long edge must be a positive whole number of pixels.")
    if max(image.size) <= max_long_edge:
        return image

    resample = Image.Resampling.LANCZOS
    if image.mode.startswith("I;16") and image.has_transparency_data:
        # A keyed 16-bit PNG can store one transparent shade. Preserve the exact
        # sample values so resampling cannot turn a transparent pixel opaque.
        resample = Image.Resampling.NEAREST
    elif image.mode in ("1", "P") or "transparency" in image.info:
        image = image.convert("RGBA" if image.has_transparency_data else "RGB")
        image.info.pop("transparency", None)

    width, height = image.size
    longest = max(width, height)
    size = (max(1, round(width * max_long_edge / longest)), max(1, round(height * max_long_edge / longest)))
    return image.resize(size, resample)


def convert_image(
    source: Path, output_dir: Path, format: str, *, quality: int = 90,
    lossless: bool = False, background: str = "#ffffff",
    max_long_edge: int | None = None, png_compression: int | None = None, cancel: Event | None = None,
) -> Path:
    source = Path(source)
    target = format.upper()
    if target == "JPG":
        target = "JPEG"
    if target not in OUTPUT_SUFFIXES:
        raise ValueError("Choose JPG, PNG, WebP, or AVIF as the output format.")
    if type(quality) is not int or not 1 <= quality <= 100:
        raise ValueError("Image quality must be an integer between 1 and 100.")
    if png_compression is not None:
        if target != "PNG":
            raise ValueError("PNG compression applies only to PNG output.")
        if type(png_compression) is not int or not 0 <= png_compression <= 9:
            raise ValueError("Choose a PNG compression level from 0 to 9.")
    if target == "JPEG" and not re.fullmatch(r"#[0-9a-fA-F]{6}", background):
        raise ValueError("Choose a JPEG background color in #RRGGBB format.")

    check_cancelled(cancel)
    with ExitStack() as files:
        # Supplying a stream avoids TIFF's path-based memory mapper, which can
        # interpret oriented 16-bit scans with their axes swapped before decoding.
        stream = files.enter_context(source.open("rb"))
        try:
            opened = files.enter_context(Image.open(stream, formats=INPUT_FORMATS))
        except UnidentifiedImageError as error:
            raise ValueError("Choose a readable JPG, PNG, static WebP, static AVIF, BMP, or single-page TIFF.") from error
        if getattr(opened, "is_animated", False):
            if opened.format == "TIFF":
                raise ValueError("This TIFF contains multiple pages. Choose a single-page TIFF.")
            raise ValueError("This file contains multiple frames. Choose a still photo.")
        with ImageOps.exif_transpose(opened) as oriented:
            pixels = _prepare_pixels(oriented, target, background)
            pixels = resize_to_long_edge(pixels, max_long_edge)
            options = {}
            if png_compression is not None:
                options["compress_level"] = png_compression
            if target != "PNG":
                options["quality"] = quality
            if target == "WEBP":
                options["lossless"] = lossless
            if profile := pixels.info.get("icc_profile"):
                options["icc_profile"] = profile
            with conversion_output(source, output_dir, OUTPUT_SUFFIXES[target], cancel) as out:
                pixels.save(out.temporary, format=target, **options)
                return out.publish()

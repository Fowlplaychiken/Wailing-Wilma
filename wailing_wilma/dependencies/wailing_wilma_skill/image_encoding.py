"""Optional higher-detail image encoding for Wailing Wilma."""

from __future__ import annotations

import base64
import io
import math
import zlib
from collections.abc import Callable
from typing import TYPE_CHECKING

from .reader import MAX_REQUEST_BYTES

if TYPE_CHECKING:
    from PIL import Image

# Haiku 5.5's documented high-resolution tier: 4,784 patches of 28x28 pixels.
# These are an optional profile bound, not universal model limits.
HIGH_DETAIL_MAX_LONG_EDGE = 2576
HIGH_DETAIL_MAX_PIXELS = 4_784 * 28 * 28
HIGH_DETAIL_JPEG_QUALITY = 90
# Keep room for the data URL, JSON and prompt after the 4:3 Base64 expansion.
_FAST_PNG_LIMIT = (MAX_REQUEST_BYTES - 128 * 1024) // 4 * 3


def _target_size(width: int, height: int) -> tuple[int, int]:
    scale = min(
        1.0,
        HIGH_DETAIL_MAX_LONG_EDGE / max(width, height),
        math.sqrt(HIGH_DETAIL_MAX_PIXELS / (width * height)),
    )
    return max(1, math.floor(width * scale)), max(1, math.floor(height * scale))


def encode_cockpit_verification(image: Image.Image) -> str | None:
    """Stack the whole view and its central HUD without acquiring another frame."""
    from PIL import Image

    width, height = image.size
    crop = (round(.34 * width), round(.19 * height), round(.66 * width), round(.36 * height))
    if width <= 0 or height <= 0 or crop[0] >= crop[2] or crop[1] >= crop[3]:
        return None
    whole_width = min(768, width)
    whole_size = (whole_width, max(1, round(height * whole_width / width)))
    with (image.crop(crop) as detail, image.resize(whole_size, Image.Resampling.LANCZOS) as whole,
          Image.new("RGB", (max(whole.width, detail.width), whole.height + detail.height + 10)) as joined,
          io.BytesIO() as stream):
        joined.paste(whole, (0, 0))
        joined.paste(detail, (0, whole.height + 10))
        joined.save(stream, format="PNG", compress_level=1)
        if stream.tell() > _FAST_PNG_LIMIT:
            return None
        return base64.b64encode(stream.getvalue()).decode("ascii")


def encode_capture(
    image: Image.Image,
    detail: str,
    stock_encoder: Callable[[Image.Image], str],
) -> str:
    """Encode one capture for the selected reader.

    The stock profile delegates the original object and encoder unchanged. The
    other profiles borrow the capture and own only conversion or resize results.
    """
    if detail == "stock":
        return stock_encoder(image)
    if detail not in ("high", "lossless"):
        raise ValueError("unknown Wilma image detail profile")

    from PIL import Image

    owned: list[Image.Image] = []
    stream = io.BytesIO()
    try:
        working = image
        if working.mode != "RGB":
            working = working.convert("RGB")
            owned.append(working)
        if detail == "lossless":
            png_options = {"format": "PNG", "compress_level": 3, "icc_profile": None, "exif": b""}
            working.save(stream, compress_type=zlib.Z_RLE, **png_options)
            if stream.tell() > _FAST_PNG_LIMIT:
                stream.seek(0)
                stream.truncate()
                working.save(stream, **png_options)
        else:
            target = _target_size(*working.size)
            if target != working.size:
                working = working.resize(target, Image.Resampling.LANCZOS)
                owned.append(working)
            working.save(stream, format="JPEG", quality=HIGH_DETAIL_JPEG_QUALITY)
        return base64.b64encode(stream.getvalue()).decode("ascii")
    finally:
        stream.close()
        for owned_image in reversed(owned):
            owned_image.close()

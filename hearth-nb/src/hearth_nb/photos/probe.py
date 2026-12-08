"""Probe image dimensions before OCR (no full decode)."""

from __future__ import annotations

import logging
import warnings
from pathlib import Path

from hearth_nb.photos.limits import (
    PHOTO_DIMENSIONS_REPLY,
    PHOTO_UNSUPPORTED_IMAGE_REPLY,
    max_photo_height,
    max_photo_megapixels,
    max_photo_width,
)

logger = logging.getLogger(__name__)

def image_probe_reject_reason(path: Path) -> str | None:
    """Return a fixed user reply when the image must not be decoded, else None."""
    if not path.is_file():
        return PHOTO_UNSUPPORTED_IMAGE_REPLY
    try:
        from PIL import Image
    except ImportError:
        logger.warning("Pillow missing; skipping image dimension probe")
        return None

    max_pixels = max_photo_megapixels() * 1_000_000
    prev_max = Image.MAX_IMAGE_PIXELS
    Image.MAX_IMAGE_PIXELS = max_pixels
    width = height = 0
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            try:
                with Image.open(path) as image:
                    width, height = image.size
            except (Image.DecompressionBombError, Image.DecompressionBombWarning):
                return PHOTO_DIMENSIONS_REPLY
    except OSError:
        return PHOTO_UNSUPPORTED_IMAGE_REPLY
    finally:
        Image.MAX_IMAGE_PIXELS = prev_max

    if width > max_photo_width() or height > max_photo_height():
        return PHOTO_DIMENSIONS_REPLY
    if width * height > max_pixels:
        return PHOTO_DIMENSIONS_REPLY
    return None
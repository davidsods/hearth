"""Read, crop, resize and re-save pictures on this Mac, without their hidden details (HEA-545).

A copy is always built from the pixels alone, into a new picture, and then checked. Nothing is copied across from the
original file, so no location, camera detail, thumbnail, caption or attached video can come along. macOS ``sips`` opens HEIC.
"""

from __future__ import annotations

import io
import re
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from PIL import Image

MAX_PIXELS = 64_000_000
MIN_SIDE = 16
SIPS = Path("/usr/bin/sips")
_SIPS_TIMEOUT_S = 60
_READ = ("JPEG", "PNG", "WEBP")
SUFFIXES = {"JPEG": ".jpg", "PNG": ".png", "WEBP": ".webp"}
# What a decoder reports about the pixels themselves. Anything else in a file is a hidden detail.
_PLAIN_INFO = frozenset("""jfif jfif_version jfif_unit jfif_density dpi adobe adobe_transform progressive progression icc_profile srgb gamma
chromaticity transparency interlace loop background duration timestamp default_image""".split())
_MARKS = (b"Exif\x00\x00", b"eXIf", b"http://ns.adobe.com/", b"<x:xmpmeta", b"Photoshop 3.0", b"GPSLatitude")


class ImageToolError(Exception):
    """The message is safe to show the person."""


@dataclass(frozen=True)
class ImageInfo:
    format: str  # JPEG, PNG, WEBP or HEIC
    size: tuple[int, int]  # as shown, after the rotation tag
    location: bool
    camera: str
    taken: str
    hidden: bool  # anything besides the picture


@dataclass(frozen=True)
class Edit:
    """Applied in this order. ``crop`` is a (kind, numbers) pair; sizes never enlarge a picture."""

    crop: tuple[str, tuple[int, ...]] | None = None
    fit: tuple[int, int] | None = None  # largest width and height; 0 means no limit
    percent: int | None = None
    max_bytes: int | None = None
    format: str | None = None


@dataclass(frozen=True)
class Made:
    data: bytes
    format: str
    size: tuple[int, int]
    filled: bool = False  # clear areas became white


def _open(path: Path, folder: Path) -> tuple[Image.Image, str]:
    from PIL import Image

    with path.open("rb") as handle:
        head = handle.read(32)
    is_heic = head[4:8] == b"ftyp" and re.search(rb"hei[cxms]|hev[cx]|mif1|msf1", head[8:]) is not None
    source = _from_heic(path, folder) if is_heic else path
    Image.init()  # without it, asking for WebP by name fails
    try:
        image = Image.open(source, formats=_READ)
    except Image.DecompressionBombError:
        raise ImageToolError(f"{path.name} is too large to work on. I can handle up to {MAX_PIXELS // 1_000_000} megapixels.") from None
    except (OSError, ValueError, SyntaxError):
        raise ImageToolError(f"I couldn't read {path.name}. I can open JPEG, PNG, WebP and HEIC pictures.") from None
    if image.width * image.height > MAX_PIXELS:
        image.close()
        raise ImageToolError(f"{path.name} is too large to work on. I can handle up to {MAX_PIXELS // 1_000_000} megapixels.")
    # A phone's JPEG can carry a second, helper picture (MPO). An animation has frames the person would lose.
    if image.format != "MPO" and getattr(image, "n_frames", 1) > 1:
        image.close()
        raise ImageToolError(f"{path.name} is animated. I can only work on still pictures.")
    return image, "HEIC" if is_heic else "JPEG" if image.format == "MPO" else str(image.format)


def _from_heic(path: Path, folder: Path) -> Path:
    if not SIPS.is_file():
        raise ImageToolError(f"I can't open {path.name}, because HEIC pictures need macOS.")
    size = [int(n) for n in re.findall(rb"pixel(?:Width|Height): (\d+)", _sips(path, "-g", "pixelWidth", "-g", "pixelHeight"))]
    if len(size) != 2 or size[0] * size[1] > MAX_PIXELS:
        raise ImageToolError(f"{path.name} is too large to work on, or I couldn't read it.")
    target = Path(tempfile.mkdtemp(dir=folder)) / "picture.png"
    _sips(path, "-s", "format", "png", "--out", str(target))
    if not target.is_file():
        raise ImageToolError(f"I couldn't read {path.name}.")
    return target


def _sips(path: Path, *args: str) -> bytes:
    try:
        done = subprocess.run([str(SIPS), *args, str(path)], capture_output=True, timeout=_SIPS_TIMEOUT_S, check=True)
    except (OSError, subprocess.SubprocessError):
        raise ImageToolError(f"I couldn't read {path.name}.") from None
    return done.stdout


def _clean(value: Any) -> str:
    text = value.decode("latin-1") if isinstance(value, bytes) else str(value or "")
    return re.sub(r"[^\w .:/+-]", "", text.replace("\x00", "")).strip()[:60]


def _trailing(data: bytes) -> bool:
    """Bytes after the picture ends, such as the video in a motion photo."""
    if data[:2] == b"\xff\xd8":
        return not data.rstrip(b"\x00").endswith(b"\xff\xd9")
    if data[:4] == b"\x89PNG":
        return not data.endswith(b"IEND\xaeB`\x82")
    return data[:4] == b"RIFF" and len(data) > int.from_bytes(data[4:8], "little") + 8 + 1


def inspect(path: Path) -> ImageInfo:
    with tempfile.TemporaryDirectory(dir=path.parent) as folder:
        image, kind = _open(path, Path(folder))
        with image:
            exif = image.getexif()
            details = exif.get_ifd(0x8769)
            width, height = image.size
            if exif.get(0x0112) in (5, 6, 7, 8):
                width, height = height, width
            maker, model = _clean(exif.get(0x010F)), _clean(exif.get(0x0110))
            camera = model if maker and model.casefold().startswith(maker.casefold()) else f"{maker} {model}".strip()
            data = path.read_bytes()
            location = bool(exif.get_ifd(0x8825)) or any(b"GPSLatitude" in _bytes(v) for v in image.info.values())
            taken = _clean(details.get(0x9003) or exif.get(0x0132))
            # sips adds notes of its own to what it converts, so for HEIC only the real details count.
            other = kind != "HEIC" and (bool(set(exif) - {0x0112}) or bool(set(image.info) - _PLAIN_INFO - {"exif"})
                                        or image.format == "MPO" or _trailing(data))
            return ImageInfo(kind, (width, height), location, camera, taken, bool(location or camera or taken or other))


def _bytes(value: Any) -> bytes:
    return value if isinstance(value, bytes) else str(value).encode("utf-8", "replace")


def make(path: Path, edit: Edit) -> Made:
    """The new picture's bytes. The file at ``path`` is only read."""
    from PIL import ImageOps

    with tempfile.TemporaryDirectory(dir=path.parent) as folder:
        image, kind = _open(path, Path(folder))
        with image:
            try:
                image.load()
                picture = ImageOps.exif_transpose(image)
                picture = _plain_pixels(picture)
            except (OSError, ValueError, SyntaxError):
                raise ImageToolError(f"{path.name} is damaged, so I couldn't read all of it.") from None
    target = edit.format or ("JPEG" if kind == "HEIC" else kind)
    if edit.crop:
        picture = _crop(picture, *edit.crop)
    if edit.percent:
        picture = _scaled(picture, edit.percent / 100)
    if edit.fit:
        limits = [limit / side for limit, side in zip(edit.fit, picture.size, strict=True) if limit]
        picture = _scaled(picture, min(1.0, *limits))
    filled = target == "JPEG" and picture.mode == "RGBA"
    if filled:
        from PIL import Image

        white = Image.new("RGB", picture.size, "white")
        white.paste(picture, mask=picture.getchannel("A"))
        picture = white
    data, picture = _encode(picture, target, edit.max_bytes)
    check_clean(data)
    return Made(data, target, picture.size, filled)


def _plain_pixels(image: Image.Image) -> Image.Image:
    """The same colors as RGB, RGBA or gray, in a picture that holds nothing else."""
    from PIL import Image, ImageCms

    profile = image.info.get("icc_profile")
    clear = "transparency" in image.info or image.mode in ("RGBA", "LA", "PA", "La", "RGBa")
    if image.mode.startswith("I") or image.mode == "F":
        image = image.convert("I").point(lambda value: value / 256).convert("L")
        profile = None
    if profile and image.mode in ("RGB", "RGBA", "CMYK", "L"):
        try:
            alpha = image.getchannel("A") if image.mode == "RGBA" else None
            base = image.convert("RGB") if alpha else image
            # Phones save wide colors. Without this, dropping the color profile would change how the picture looks.
            image = ImageCms.profileToProfile(base, ImageCms.ImageCmsProfile(io.BytesIO(profile)), ImageCms.createProfile("sRGB"), outputMode="RGB")
            if alpha:
                image.putalpha(alpha)
        except (ImageCms.PyCMSError, OSError, ValueError):
            pass
    mode = "RGBA" if clear else "L" if image.mode in ("L", "1") else "RGB"
    image = image.convert(mode)
    if mode == "RGBA" and image.getchannel("A").getextrema()[0] == 255:
        image = image.convert("RGB")
    return Image.frombytes(image.mode, image.size, image.tobytes())


def _scaled(image: Image.Image, factor: float) -> Image.Image:
    from PIL import Image

    if factor >= 1:
        return image
    size = (max(1, round(image.width * factor)), max(1, round(image.height * factor)))
    if min(size) < MIN_SIDE:
        raise ImageToolError("That would make the picture too small to see.")
    return image.resize(size, Image.Resampling.LANCZOS)


def _crop(image: Image.Image, kind: str, numbers: tuple[int, ...]) -> Image.Image:
    from PIL import Image

    width, height = image.size
    if kind in ("edges_px", "edges_percent"):
        top, right, bottom, left = numbers
        if kind == "edges_percent":
            top, bottom = round(height * top / 100), round(height * bottom / 100)
            left, right = round(width * left / 100), round(width * right / 100)
        box = (left, top, width - right, height - bottom)
    else:
        across, down = numbers
        if kind == "size" and (across > width or down > height):
            raise ImageToolError(f"The picture is {width} x {height} px, so I can't crop it to {across} x {down} px.")
        scale = min(width / across, height / down)
        cut = (max(1, round(across * scale)), max(1, round(down * scale)))
        left, top = (width - cut[0]) // 2, (height - cut[1]) // 2
        box = (left, top, left + cut[0], top + cut[1])
    if box[2] - box[0] < MIN_SIDE or box[3] - box[1] < MIN_SIDE:
        raise ImageToolError("That would cut away the whole picture, or nearly all of it.")
    image = image.crop(box)
    return image.resize(numbers, Image.Resampling.LANCZOS) if kind == "size" and image.size != numbers else image


def _save(image: Image.Image, target: str, quality: int) -> bytes:
    out = io.BytesIO()
    if target == "JPEG":
        image.save(out, "JPEG", quality=quality, subsampling=0 if quality > 90 else 2, optimize=True)
    elif target == "WEBP":
        image.save(out, "WEBP", quality=quality)
    else:
        image.save(out, "PNG", optimize=True)
    return out.getvalue()


def _encode(image: Image.Image, target: str, max_bytes: int | None) -> tuple[bytes, Image.Image]:
    data = _save(image, target, 95)
    if max_bytes is None or len(data) <= max_bytes:
        return data, image
    for _round in range(16):
        for quality in (88, 78, 68) if target != "PNG" else (95,):
            data = _save(image, target, quality)
            if len(data) <= max_bytes:
                return data, image
        factor = min(0.9, max(0.3, (max_bytes / len(data)) ** 0.5 * 0.97))
        if min(image.size) * factor < MIN_SIDE:
            break
        image = _scaled(image, factor)
    raise ImageToolError("I couldn't make the picture that small.")


def check_clean(data: bytes) -> None:
    """Read the new file back. It must hold one picture and nothing else."""
    from PIL import Image

    with Image.open(io.BytesIO(data), formats=("JPEG", "PNG", "WEBP")) as image:
        left = set(image.info) - _PLAIN_INFO | set(image.getexif())
        if left or "icc_profile" in image.info or getattr(image, "n_frames", 1) != 1:
            raise ImageToolError("The new copy still had hidden details, so I didn't keep it.")
    if _trailing(data) or any(mark in data for mark in _MARKS):
        raise ImageToolError("The new copy still had hidden details, so I didn't keep it.")

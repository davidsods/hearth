"""HEA-11 offline asset acceptance. No installed application is needed."""

import json
import re
from itertools import product
from pathlib import Path

import pytest
import yaml
from PIL import Image, ImageColor

ROOT = Path(__file__).resolve().parents[1]
CASE = yaml.safe_load((ROOT / "evals/features/hea11-mac-icon.yaml").read_text())
CATALOG = ROOT / CASE["catalog"]
IMAGES = json.loads((CATALOG / "Contents.json").read_text())["images"]
SLOTS = list(product(CASE["points"], CASE["scales"]))


def test_selected_master_and_target():
    source = (ROOT / CASE["master"]).read_text()
    assert CASE["mark"] == "Flame Keyhole" and CASE["mark"] in source
    assert set(re.findall(r"#[0-9A-F]{6}", source)) == set(CASE["palette"].values())
    project = (ROOT / "HearthApp/Hearth.xcodeproj/project.pbxproj").read_text()
    assert project.count("ASSETCATALOG_COMPILER_APPICON_NAME = AppIcon;") == 2
    assert len(IMAGES) == len(SLOTS) == 10
    assert {p.name for p in CATALOG.glob("*.png")} == {row["filename"] for row in IMAGES}


@pytest.mark.parametrize("points,scale", SLOTS)
def test_icon_rendition(points, scale):
    row, = (entry for entry in IMAGES if entry["size"] == f"{points}x{points}"
            and entry["scale"] == f"{scale}x" and entry["idiom"] == "mac")
    size = points * scale
    with Image.open(CATALOG / row["filename"]) as image:
        assert image.format == "PNG" and image.mode == "RGBA"
        assert image.size == (size, size)
        assert image.getpixel((0, 0))[3] == 0
        colors = {color: count for count, color in image.getcolors(size * size)}

    salt, cobalt, ink = (ImageColor.getrgb(CASE["palette"][key]) for key in ("salt", "cobalt", "ink"))
    assert colors[(*cobalt, 255)] > size * size // 3
    assert colors[(*salt, 255)] > 0
    # At 16 px most edges are antialiased. Count fractional Salt coverage
    # rather than discarding pixels blended with Cobalt on the opaque tile.
    coverage = sum(count * max(0, r - cobalt[0]) / (salt[0] - cobalt[0])
                   for (r, _, _, a), count in colors.items() if a == 255)
    assert coverage > size * size / 25
    # All colors must lie on the plane of the three palette colors. Allow
    # quantization in premultiplied space, including the faint Ink shadow.
    dr, dg, db = (x - y for x, y in zip(salt, ink))
    cr, cg, cb = (x - y for x, y in zip(cobalt, ink))
    normal = (dg * cb - db * cg, db * cr - dr * cb, dr * cg - dg * cr)
    for *rgb, alpha in colors:
        deviation = sum(n * (v - base) for n, v, base in zip(normal, rgb, ink))
        assert abs(deviation) * alpha <= 2 * 255 * sum(map(abs, normal))
        for component, low, high in zip(rgb, ink, salt):
            assert (low - component) * alpha <= 255
            assert (component - high) * alpha <= 255

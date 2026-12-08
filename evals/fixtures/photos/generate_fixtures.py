#!/usr/bin/env python3
"""Generate committed PNG fixtures for HEA-87 photo OCR evals (PIL only)."""

from __future__ import annotations

from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

OUT = Path(__file__).resolve().parent

CASES: list[tuple[str, str]] = [
    ("receipt.png", "COFFEE SHOP RECEIPT\nSubtotal 18.00\nTax 2.50\nTOTAL 42.50 USD"),
    ("screenshot.png", "Settings\nWi-Fi: HearthNet\nBattery 87%\nHEARTH-SCREEN-TOKEN"),
    ("sign.png", "NO PARKING\nAFTER 6 PM\nZONE HEARTH-07"),
    ("printed_page.png", "Chapter 3\nThe needle phrase is HEARTH-PRINT-42.\nEnd of page."),
    ("memo.png", "Meeting notes\nAction: ship HEA-87\nOwner: David"),
    ("label.png", "SKU HEARTH-SKU-991\nQty 3\nFragile"),
    ("invoice.png", "Invoice #8842\nAmount due: 1200.00\nPay by Friday"),
    ("hours.png", "OPEN DAILY\n9 AM - 5 PM\nCLOSED SUNDAY"),
    ("ticket.png", "ADMIT ONE\nSEAT B12\nEVENT HEARTH-LIVE"),
    ("blank.png", ""),
]


def _font(size: int = 22) -> ImageFont.ImageFont:
    for name in ("DejaVuSans.ttf", "Arial.ttf", "Helvetica.ttf"):
        try:
            return ImageFont.truetype(name, size=size)
        except OSError:
            continue
    return ImageFont.load_default()


def write_fixture(name: str, text: str) -> None:
    image = Image.new("RGB", (640, 400), color=(250, 250, 248))
    draw = ImageDraw.Draw(image)
    font = _font()
    y = 24
    for line in (text.split("\n") if text else []):
        draw.text((24, y), line, fill=(20, 20, 20), font=font)
        y += 34
    path = OUT / name
    image.save(path, format="PNG", optimize=True)
    print("wrote", path)


def main() -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    for filename, body in CASES:
        write_fixture(filename, body)


if __name__ == "__main__":
    main()
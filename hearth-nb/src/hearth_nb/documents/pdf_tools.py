"""Inspect, merge, split and redact PDFs on this Mac (HEA-533).

Every result is new bytes; the source files are only read. Redaction does not try to edit text out of a page. It
draws each page as a picture, paints over the matches, and builds a new PDF from the pictures alone, so no text, hidden
layer, form value, comment, attachment or metadata from the original can be left behind it.
PDFium does the page work: its page import does not follow links into pages that were left out, which pypdf's does.
"""

from __future__ import annotations

import io
import re
import threading
import unicodedata
from collections import Counter
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

MAX_FILE_BYTES = 50 * 1024 * 1024
MAX_PAGES = 2000
MAX_REDACT_PAGES = 100
MAX_PAGE_CHARS = 200_000
_DPI, _MAX_SIDE_PX = 200, 5000
_LOCK = threading.Lock()  # PDFium is not thread-safe
_WAIT_S = 60

KINDS = {"ssn": "Social Security number", "account": "account or card number", "email": "email address", "phone": "phone number"}
_SEP = r"[-\s.]{0,3}"
_PATTERNS = {
    # Nine digits with or without separators. A plain nine-digit number is covered too: missing one is worse.
    "ssn": (re.compile(rf"(?<!\d)\d{{3}}{_SEP}\d{{2}}{_SEP}\d{{4}}(?!\d)"),
            re.compile(rf"(?<![A-Za-z0-9])[X*•]{{3}}{_SEP}[X*•]{{2}}{_SEP}\d{{4}}(?!\d)", re.I)),
    "account": (
        re.compile(r"(?<!\d)\d{8,19}(?!\d)"),
        re.compile(r"(?<!\d)\d{4}(?:[-\s]{1,2}\d{4}){2,3}(?:[-\s]{1,2}\d{1,4})?(?!\d)"),
        re.compile(r"(?<!\d)\d{4}[-\s]{1,2}\d{6}[-\s]{1,2}\d{5}(?!\d)"),
        re.compile(r"(?<![A-Za-z0-9])[A-Z]{2}\d{2}(?:\s?[A-Z0-9]{4}){2,7}(?:\s?[A-Z0-9]{1,3})?(?![A-Za-z0-9])"),
        re.compile(r"\b(?:account|acct|a/c|card|routing|iban|sort\s+code|member|policy)\b\.?\s*(?:(?:number|num|no|id|ending(?:\s+in)?)\b\.?\s*)?"
                   r"[#:]*\s*(?P<value>(?=(?:[A-Z*•-]*\d){3})[A-Z0-9*•]+(?:-[A-Z0-9*•]+)*)", re.I),
    ),
    "email": (re.compile(r"[\w.+%'-]{1,64}\s?@\s?[\w-]{1,63}(?:\.[\w-]{1,63}){1,8}"),),
    "phone": (re.compile(r"(?<![\d.-])(?:\+?\d{1,3}[-\s.]{0,2})?(?:\(\d{3}\)|\d{3})[-\s.]{0,2}\d{3}[-\s.]{0,2}\d{4}(?!\d)"),
              re.compile(r"\+\d(?:[-\s.()]{0,2}\d){7,14}(?!\d)")),
}


class PdfToolError(Exception):
    """The message is safe to show the person."""


@dataclass(frozen=True)
class PdfInfo:
    pages: int
    size: tuple[float, float]  # first page, in points
    metadata: dict[str, str]


@dataclass(frozen=True)
class Targets:
    kinds: tuple[str, ...] = ()
    terms: tuple[str, ...] = ()


@dataclass
class Findings:
    pages: int = 0
    counts: Counter[str] = field(default_factory=Counter)  # by kind, or by the user's own text
    seen: set[str] = field(default_factory=set)  # everything that matched, also where two kinds fit the same text
    on_pages: list[int] = field(default_factory=list)
    unreadable: list[int] = field(default_factory=list)  # pages with little or no text to search
    pictures: list[int] = field(default_factory=list)  # pages with pictures, whose words can't be searched


@contextmanager
def _pdfium() -> Iterator[None]:
    if not _LOCK.acquire(timeout=_WAIT_S):
        raise PdfToolError("I'm still working on another PDF. Try again in a minute.")
    try:
        yield
    finally:
        _LOCK.release()


@contextmanager
def _open(path: Path) -> Iterator[Any]:
    import pypdfium2 as pdfium

    try:
        if path.stat().st_size > MAX_FILE_BYTES:
            raise PdfToolError(f"{path.name} is over {MAX_FILE_BYTES // (1024 * 1024)} MB, which is more than I can work on.")
        document = pdfium.PdfDocument(path)
    except pdfium.PdfiumError as exc:
        locked = "password" in str(exc).lower() or "security" in str(exc).lower()
        raise PdfToolError(
            f"{path.name} is protected with a password, so I can't open it." if locked else f"{path.name} isn't a PDF I can read."
        ) from None
    try:
        if not 0 < len(document) <= MAX_PAGES:
            raise PdfToolError(f"{path.name} has {len(document):,} pages. I can work on 1 to {MAX_PAGES:,}.")
        yield document
    except pdfium.PdfiumError:
        raise PdfToolError(f"I couldn't read every page of {path.name}, so I stopped.") from None
    finally:
        document.close()


def inspect(path: Path) -> PdfInfo:
    with _pdfium(), _open(path) as document:
        metadata = {key: " ".join(str(value).split())[:200] for key, value in document.get_metadata_dict(skip_empty=True).items()}
        return PdfInfo(len(document), document.get_page_size(0), metadata)


def assemble(parts: Sequence[tuple[Path, Sequence[int] | None]]) -> bytes:
    """A new PDF from pages (counted from 0) of each file, in order. ``None`` means every page."""
    import pypdfium2 as pdfium

    with _pdfium():
        new, expected = pdfium.PdfDocument.new(), 0
        try:
            for path, pages in parts:
                with _open(path) as source:
                    chosen = list(range(len(source))) if pages is None else list(pages)
                    if not chosen or min(chosen) < 0 or max(chosen) >= len(source):
                        raise PdfToolError(f"{path.name} has {_pages(len(source))}, so I can't take those pages.")
                    expected += len(chosen)
                    if expected > MAX_PAGES:
                        raise PdfToolError(f"That would be more than {MAX_PAGES:,} pages.")
                    new.import_pages(source, chosen)
            out = io.BytesIO()
            new.save(out)
        finally:
            new.close()
        _check(out.getvalue(), expected)
    return out.getvalue()


def _check(data: bytes, pages: int) -> None:
    import pypdfium2 as pdfium

    try:
        document = pdfium.PdfDocument(data)
        found = len(document)
        document.close()
    except pdfium.PdfiumError:
        found = 0
    if found != pages:
        raise PdfToolError("The new PDF didn't come out right, so I didn't save it.")


def _pages(count: int) -> str:
    return f"{count:,} page{'' if count == 1 else 's'}"


# ---------------------------------------------------------------- redaction


def scan(path: Path, targets: Targets) -> Findings:
    """What a redaction would cover, without making one."""
    findings = Findings()
    with _pdfium(), _open(path) as document:
        for number, page in _flat_pages(document, path.name):
            _find(page, number, targets, findings)
    return findings


def redact(path: Path, targets: Targets) -> tuple[bytes, Findings]:
    from pypdf import PdfWriter

    findings, writer = Findings(), PdfWriter()
    with _pdfium(), _open(path) as document:
        for number, page in _flat_pages(document, path.name):
            boxes = _find(page, number, targets, findings)
            _add_picture_page(writer, page, boxes)
        if not findings.counts:
            raise PdfToolError("I didn't find any of that text, so I didn't make a new PDF.")
        out = io.BytesIO()
        writer.write(out)
        _check(out.getvalue(), findings.pages)
        _check_no_text(out.getvalue())
    return out.getvalue(), findings


def _flat_pages(document: Any, name: str) -> Iterator[tuple[int, Any]]:
    """Each page with form values and comments turned into ordinary page content, so they are searched and covered too."""
    import pypdfium2.raw as raw

    if len(document) > MAX_REDACT_PAGES:
        raise PdfToolError(f"{name} has {_pages(len(document))}. I can redact up to {MAX_REDACT_PAGES} at a time.")
    document.init_forms()
    for index in range(len(document)):
        page = document[index]
        flattened = raw.FPDFPage_Flatten(page, raw.FLAT_NORMALDISPLAY)
        page.close()
        if flattened == raw.FLATTEN_FAIL:
            raise PdfToolError(f"I couldn't read the form fields or comments on page {index + 1}, so I stopped.")
        page = document[index]
        try:
            yield index + 1, page
        finally:
            page.close()


def _find(page: Any, number: int, targets: Targets, findings: Findings) -> list[tuple[float, float, float, float]]:
    import pypdfium2.raw as raw

    textpage = page.get_textpage()
    try:
        text, places, broken, letters = _page_text(textpage)
        findings.pages += 1
        if letters < 3 or broken * 10 > letters:
            findings.unreadable.append(number)
        elif any(True for _ in page.get_objects(filter=[raw.FPDF_PAGEOBJ_IMAGE])):
            findings.pictures.append(number)
        boxes, covered = [], set()
        # Twice: in the order the file draws the text, then in the order it is seen on the page.
        for searched, sources in ((text, places), _as_seen(textpage, text, places)):
            for start, end, label in _matches(searched, targets, findings.seen):
                indexes = [i for i in dict.fromkeys(sources[start:end]) if i >= 0]
                if covered.issuperset(indexes):
                    continue
                findings.counts[label] += covered.isdisjoint(indexes)
                covered.update(indexes)
                boxes += _boxes(textpage, indexes, searched[start:end], number)
        if boxes:
            findings.on_pages.append(number)
        return boxes
    finally:
        textpage.close()


def _page_text(textpage: Any) -> tuple[str, list[int], int, int]:
    """The page's text in a plain form, with the character each letter came from."""
    import pypdfium2.raw as raw

    text, places, broken, letters = [], [], 0, 0
    if textpage.count_chars() > MAX_PAGE_CHARS:
        raise PdfToolError("One page has far more text than a normal page, so I stopped.")
    for index in range(textpage.count_chars()):
        code = raw.FPDFText_GetUnicode(textpage, index)
        broken += raw.FPDFText_HasUnicodeMapError(textpage, index) == 1 or code in (0, 0xFFFD) or 0xE000 <= code <= 0xF8FF
        for char in _plain(code):
            text.append(char)
            places.append(index)
            letters += not char.isspace()
    return "".join(text), places, broken, letters


def _as_seen(textpage: Any, text: str, places: list[int]) -> tuple[str, list[int]]:
    """The same letters line by line and left to right. Some files draw them in another order."""
    letters = []
    for char, index in zip(text, places, strict=True):
        if not char.isspace():
            left, bottom, right, top = textpage.get_charbox(index, loose=True)
            letters.append(((bottom + top) / 2, left, right, max(top - bottom, 0.1), char, index))
    letters.sort(key=lambda letter: -letter[0])
    lines: list[list[Any]] = []
    for letter in letters:
        if lines and lines[-1][0][0] - letter[0] < min(lines[-1][0][3], letter[3]) / 2:
            lines[-1].append(letter)
        else:
            lines.append([letter])
    seen, sources = [], []
    for line in lines:
        end = None
        for _, left, right, height, char, index in sorted(line, key=lambda letter: letter[1]):
            gap = 0 if end is None or left - end < height / 5 else 1 if left - end < height else 4  # 4: another column
            seen += [*(" " * gap), char]
            sources += [*([-1] * gap), index]
            end = right
        seen.append("\n")
        sources.append(-1)
    return "".join(seen), sources


def _plain(code: int) -> str:
    if code == 2:  # PDFium's mark for a hyphen at the end of a line
        return "-"
    if code == 0 or 0xD800 <= code <= 0xDFFF:
        return ""
    char = chr(code)
    if char.isspace():
        return " "
    if unicodedata.category(char) in ("Cf", "Cc"):
        return ""
    if unicodedata.category(char) == "Pd" or char == "−":
        return "-"
    return {"’": "'", "‘": "'", "“": '"', "”": '"'}.get(char) or unicodedata.normalize("NFKC", char)


def plain_text(text: str) -> str:
    return "".join(_plain(ord(char)) for char in unicodedata.normalize("NFC", text))


def term_pattern(term: str) -> re.Pattern[str]:
    """The user's own text, however it is spaced or wrapped. A long number also matches with other separators."""
    plain = " ".join(plain_text(term).split())
    digits = re.sub(r"[-\s.()]", "", plain)
    if digits.isdigit() and len(digits) >= 7:
        return re.compile(r"[-\s.()]{0,3}".join(digits))
    words = [r"(?:-\s+)?".join(re.escape(char) for char in word) for word in plain.split()]
    return re.compile(r"\s*".join(words), re.I)


def _matches(text: str, targets: Targets, seen: set[str] | None = None) -> list[tuple[int, int, str]]:
    found: list[tuple[int, int, str]] = []
    for label, patterns in [*((term, (term_pattern(term),)) for term in targets.terms), *((k, _PATTERNS[k]) for k in targets.kinds)]:
        for pattern in patterns:
            for match in pattern.finditer(text):
                start, end = match.span("value") if "value" in pattern.groupindex else match.span()
                if end > start:
                    found.append((start, end, label))
                    if seen is not None:
                        seen.add(label)
    kept: list[tuple[int, int, str]] = []
    for start, end, label in sorted(found, key=lambda m: (m[0], -m[1])):
        if kept and start < kept[-1][1]:  # one number can fit two patterns: cover it all, count it once
            kept[-1] = (kept[-1][0], max(end, kept[-1][1]), kept[-1][2])
        else:
            kept.append((start, end, label))
    return kept


def _boxes(textpage: Any, indexes: list[int], matched: str, number: int) -> list[tuple[float, float, float, float]]:
    import pypdfium2.raw as raw

    boxes: list[tuple[float, float, float, float]] = []
    last = None
    for index in indexes:
        if chr(raw.FPDFText_GetUnicode(textpage, index)).isspace():
            continue
        tight, loose = textpage.get_charbox(index), textpage.get_charbox(index, loose=True)
        box = (min(tight[0], loose[0]), min(tight[1], loose[1]), max(tight[2], loose[2]), max(tight[3], loose[3]))
        size = max(box[2] - box[0], box[3] - box[1])
        if size <= 0.1:
            raise PdfToolError(f"I found a match on page {number} but couldn't tell where it is on the page, so I stopped.")
        pad = min(max(size * 0.12, 1.0), 6.0)
        box = (box[0] - pad, box[1] - pad, box[2] + pad, box[3] + pad)
        boxes.append(box)
        if last and max(box[0] - last[2], last[0] - box[2], box[1] - last[3], last[1] - box[3]) < size and (
                min(box[2], last[2]) - max(box[0], last[0]) > size / 2 or min(box[3], last[3]) - max(box[1], last[1]) > size / 2):
            boxes.append((min(box[0], last[0]), min(box[1], last[1]), max(box[2], last[2]), max(box[3], last[3])))
        last = box
    if not boxes and matched.strip():
        raise PdfToolError(f"I found a match on page {number} but couldn't tell where it is on the page, so I stopped.")
    return boxes


def _add_picture_page(writer: Any, page: Any, boxes: list[tuple[float, float, float, float]]) -> None:
    from PIL import ImageDraw
    from pypdf.generic import DictionaryObject, NameObject, NumberObject, StreamObject

    width, height = page.get_size()
    scale = min(_DPI / 72, _MAX_SIDE_PX / max(width, height, 1))
    bitmap = page.render(scale=scale, may_draw_forms=False, draw_annots=False)
    try:
        place = bitmap.get_posconv(page)
        picture = bitmap.to_pil().convert("RGB")
        draw = ImageDraw.Draw(picture)
        for left, bottom, right, top in boxes:
            corners = [place.to_bitmap(x, y) for x in (left, right) for y in (bottom, top)]
            xs, ys = [c[0] for c in corners], [c[1] for c in corners]
            draw.rectangle((min(xs) - 1, min(ys) - 1, max(xs) + 1, max(ys) + 1), fill=(0, 0, 0))
        encoded = io.BytesIO()
        picture.save(encoded, "JPEG", quality=85)
    finally:
        bitmap.close()
    image, content = StreamObject(), StreamObject()
    image.set_data(encoded.getvalue())
    image.update({
        NameObject("/Type"): NameObject("/XObject"), NameObject("/Subtype"): NameObject("/Image"),
        NameObject("/Width"): NumberObject(picture.width), NameObject("/Height"): NumberObject(picture.height),
        NameObject("/ColorSpace"): NameObject("/DeviceRGB"), NameObject("/BitsPerComponent"): NumberObject(8),
        NameObject("/Filter"): NameObject("/DCTDecode"),
    })
    content.set_data(f"q {width:.3f} 0 0 {height:.3f} 0 0 cm /Im0 Do Q".encode())
    new = writer.add_blank_page(width, height)
    new[NameObject("/Resources")] = DictionaryObject(
        {NameObject("/XObject"): DictionaryObject({NameObject("/Im0"): writer._add_object(image)})})
    new[NameObject("/Contents")] = writer._add_object(content)


def _check_no_text(data: bytes) -> None:
    """Read the new file back: a redacted PDF must hold no text at all."""
    import pypdfium2 as pdfium
    from pypdf import PdfReader

    document = pdfium.PdfDocument(data)
    try:
        left = any(document[i].get_textpage().count_chars() for i in range(len(document)))
    finally:
        document.close()
    if left or any(page.extract_text().strip() for page in PdfReader(io.BytesIO(data)).pages):
        raise PdfToolError("Some text was still in the new PDF, so I didn't save it.")

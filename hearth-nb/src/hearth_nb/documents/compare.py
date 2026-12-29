"""Read-only comparison of two explicitly named local files (HEA-532)."""

from __future__ import annotations

import re
import tempfile
from dataclasses import dataclass
from difflib import SequenceMatcher
from pathlib import Path

from hearth_nb.documents.extract import extract_local_document, safe_display_name
from hearth_nb.documents.limits import COULD_NOT_READ
from hearth_nb.reply_sanitize import sanitize_assistant_reply

# No fuzzy matches or single-file fallback. Require quotes around names with spaces.
_FILE = r'(?:"[^"\n]+\.(?:pdf|docx|md|txt)"|[\w./~()-]+\.(?:pdf|docx|md|txt))'
_REQUEST = re.compile(
    rf'(?:please )?compare (?:local (?:files|documents) )?({_FILE}) (?:and|with|to|vs\.?) ({_FILE})[.?!]?',
    re.IGNORECASE,
)
_HEADING = re.compile(r"^(?:#{1,6}\s+|section\s+\d|§\s*\d)", re.I)
_LIMIT = "I couldn't compare both documents in full. Please try shorter, text-only versions."


def requested_pair(text: str) -> tuple[str, str] | None:
    match = _REQUEST.fullmatch(text.strip())
    if not match:
        return None
    return match[1].strip('"'), match[2].strip('"')


@dataclass(frozen=True)
class Line:
    text: str
    reference: str


def _read(path: Path, roots: list[Path], settings) -> list[Line] | str:
    from hearth_nb.file_read_turn import _copy_local_file

    if path.suffix.lower() not in {".pdf", ".docx", ".md", ".txt"}:
        return COULD_NOT_READ
    pages: list[int] = []
    with tempfile.TemporaryDirectory(prefix="hearth-compare-") as work:
        copy = Path(work) / path.name
        if error := _copy_local_file(path, copy, roots, settings.document_max_bytes):
            return error
        result = extract_local_document(
            copy, filename=path.name, mime_type=None, declared_bytes=None,
            max_bytes=settings.document_max_bytes, max_pages=settings.document_max_pages,
            max_stored_chars=settings.document_max_stored_chars, pdf_page_numbers=pages,
        )
    name = safe_display_name(path.name)
    if not result.ok:
        if result.reason in {"image_only", "empty"}:
            return f"{name} has no extractable text. Please provide a text version."
        return result.user_message or COULD_NOT_READ
    if result.chars_total >= settings.document_max_stored_chars:
        return _LIMIT
    if result.kind == "pdf" and len(pages) != result.pages_total:
        return _LIMIT
    # Plain text and Office segments can split a line at the character budget.
    parts = result.segments if pages else ("".join(result.segments),)
    lines = []
    for i, part in enumerate(parts):
        section = ""
        for number, raw in enumerate(part.splitlines(), 1):
            text = raw.strip()
            if not text:
                continue
            if _HEADING.match(text):
                section = text.lstrip("# ").strip() if len(text) <= 100 else ""
            where = f"page {pages[i]}" if pages else f"line {number}"
            if section and not pages:
                where = f"{section}, {where}"
            if len(lines) >= 10_000:
                return _LIMIT
            lines.append(Line(text, f"{name}, {where}"))
    return lines or COULD_NOT_READ


def _summary(old: list[Line], new: list[Line]) -> str:
    first = [line.text for line in old]
    second = [line.text for line in new]
    if first == second:
        return "No material differences in the extracted text."
    # Bound quadratic work on repetitive documents and never silently cut a result.
    if len(old) * len(new) > 4_000_000:
        return _LIMIT
    diff = SequenceMatcher(None, first, second, autojunk=False)
    changes = []
    for kind, start, end, left, right in diff.get_opcodes():
        if kind == "equal":
            continue
        # Pair only matching field labels, never infer a relationship between
        # an unrelated removed clause and a new one in the same block.
        if end - start == right - left == 1:
            before, after = old[start], new[left]
            label, _, prior = before.text.partition(":")
            other, _, current = after.text.partition(":")
            if label and label == other and prior.strip() and current.strip():
                changes.append(f"{label} changed from “{prior.strip()}” ({before.reference}) "
                               f"to “{current.strip()}” ({after.reference}).")
                continue
        for line in old[start:end]:
            changes.append(f"Removed ({line.reference}): “{line.text}”")
        for line in new[left:right]:
            changes.append(f"Added ({line.reference}): “{line.text}”")
    # ThreadHistory treats replies headed "Content from " as untrusted source text.
    # Keep that header separate from the sanitized excerpts so it always survives.
    header = (
        "Content from the two local documents\n"
        "Changes from the first document to the second. Line numbers refer to the extracted text.\n"
    )
    body = "\n".join(changes)
    return header + sanitize_assistant_reply(body) if len(header) + len(body) <= 3500 else _LIMIT


def compare_local_files(pair: tuple[str, str], settings) -> str:
    from hearth_nb.file_read_turn import _locate

    try:
        paths = []
        for name in pair:
            match = _locate(name, explicit=True, drafting=True)
            if not isinstance(match, tuple):
                return match if isinstance(match, str) else "Please give the exact path for each file."
            paths.append(match)
        old = _read(*paths[0], settings)
        if isinstance(old, str):
            return old
        new = _read(*paths[1], settings)
        return new if isinstance(new, str) else _summary(old, new)
    except (OSError, ValueError):
        return COULD_NOT_READ

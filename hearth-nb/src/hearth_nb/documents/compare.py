"""Read-only comparison of two explicitly named local files (HEA-532)."""

from __future__ import annotations

import re
import tempfile
from collections import Counter, defaultdict
from dataclasses import dataclass, replace
from difflib import SequenceMatcher
from pathlib import Path

from hearth_nb.documents.extract import extract_local_document, safe_display_name
from hearth_nb.documents.limits import COULD_NOT_READ
from hearth_nb.reply_sanitize import sanitize_assistant_reply
from hearth_nb.secret_redaction import redact_reply

# No fuzzy matches or single-file fallback. Require quotes around names with spaces.
_FILE = r'(?:"[^"\n]+\.(?:pdf|docx|md|txt)"|[\w./~()-]+\.(?:pdf|docx|md|txt))'
_REQUEST = re.compile(
    rf'(?:please )?compare (?:local (?:files|documents) )?({_FILE}) (?:and|with|to|vs\.?) ({_FILE})[.?!]?',
    re.IGNORECASE,
)
_HEADING = re.compile(r"^(?:#{1,6}\s+|section\s+\d|§\s*\d)", re.I)
_VALUE = re.compile(
    r"\b(?:January|February|March|April|May|June|July|August|September|October|November|December)"
    r"\s+\d{1,2}(?:,\s*\d{4})?\b|[$€£]?\d+(?:[.,]\d+)*%?",
    re.IGNORECASE,
)
_FIELD_SEPARATOR = re.compile(r"(?<!\d):")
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
    section: str


def _read(path: Path, roots: list[Path], settings) -> list[Line] | str:
    from hearth_nb.file_read_turn import _copy_local_file

    if path.suffix.lower() not in {".pdf", ".docx", ".md", ".txt"}:
        return COULD_NOT_READ
    with tempfile.TemporaryDirectory(prefix="hearth-compare-") as work:
        copy = Path(work) / path.name
        if error := _copy_local_file(path, copy, roots, settings.document_max_bytes):
            return error
        result = extract_local_document(
            copy, filename=path.name, mime_type=None, declared_bytes=None,
            max_bytes=settings.document_max_bytes, max_pages=settings.document_max_pages,
            max_stored_chars=settings.document_max_stored_chars,
        )
    name = safe_display_name(path.name)
    is_pdf = result.kind == "pdf"
    if is_pdf and result.pages_total > max(1, settings.document_max_pages):
        return _LIMIT
    if not result.ok:
        if result.reason in {"image_only", "empty"}:
            return redact_reply(f"{name} has no extractable text. Please provide a text version.")
        return result.user_message or COULD_NOT_READ
    if result.chars_total >= settings.document_max_stored_chars:
        return _LIMIT
    # Without the citation filter, the extractor keeps empty page segments.
    if is_pdf and len(result.segments) != result.pages_total:
        return _LIMIT
    # Plain text and Office segments can split a line at the character budget.
    parts = result.segments if is_pdf else ("".join(result.segments),)
    lines = []
    section = ""
    for i, part in enumerate(parts):
        for number, raw in enumerate(part.splitlines(), 1):
            text = raw.strip()
            if not text:
                continue
            if _HEADING.match(text):
                section = text.lstrip("# ").strip()
            where = f"page {i + 1}" if is_pdf else f"line {number}"
            if section and len(section) <= 100 and not is_pdf:
                where = f"{section}, {where}"
            if len(lines) >= 10_000:
                return _LIMIT
            lines.append(Line(text, f"{name}, {where}", section))
    return lines or COULD_NOT_READ


def _change_value(text: str) -> tuple[tuple[str, str, str] | None, str]:
    parts = _FIELD_SEPARATOR.split(text, maxsplit=1)
    if len(parts) == 2 and all(part.strip() for part in parts):
        label, value = (part.strip() for part in parts)
        template, count = _VALUE.subn("#", value)
        return (("field", label, template), value) if count else (None, text)
    template, count = _VALUE.subn("#", text)
    if count and any(char.isalpha() for char in template):
        return ("prose", "", template), text
    return None, text


def _block_changes(old: list[Line], new: list[Line]) -> list[str]:
    # Keep credential labels attached during redaction, before extracting field values.
    old_quotes = [redact_reply(line.text) for line in old]
    new_quotes = [redact_reply(line.text) for line in new]
    old_values = [_change_value(quote) for quote in old_quotes]
    new_values = [_change_value(quote) for quote in new_quotes]
    old_counts = Counter((line.section, key) for line, (key, _) in zip(old, old_values))
    new_counts = Counter((line.section, key) for line, (key, _) in zip(new, new_values))
    # Pair only keys that identify exactly one line on each side of this block.
    matches = {
        (line.section, key): (index, value)
        for index, (line, (key, value)) in enumerate(zip(new, new_values))
        if key is not None and old_counts[line.section, key] == new_counts[line.section, key] == 1
    }
    changes = []
    paired = set()
    for before, quote, (key, prior) in zip(old, old_quotes, old_values):
        match = matches.get((before.section, key))
        if match is None or key is None or prior == match[1]:
            changes.append(f"Removed ({before.reference}): “{quote}”")
            continue
        index, current = match
        paired.add(index)
        label = f"{key[1]} changed" if key[0] == "field" else "Changed"
        changes.append(
            f"{label} from “{prior}” ({before.reference}) to “{current}” ({new[index].reference})."
        )
    for index, (line, quote) in enumerate(zip(new, new_quotes)):
        if index not in paired:
            changes.append(f"Added ({line.reference}): “{quote}”")
    return changes


def _line_changes(old: list[Line], new: list[Line]) -> list[str]:
    diff = SequenceMatcher(
        None,
        [(line.section, line.text) for line in old],
        [(line.section, line.text) for line in new],
        autojunk=False,
    )
    changes = []
    for kind, start, end, left, right in diff.get_opcodes():
        if kind == "equal":
            continue
        changes.extend(_block_changes(old[start:end], new[left:right]))
    return changes


def _rename_candidates(lines: list[Line], shared_headings: set[str]):
    starts = [i for i, line in enumerate(lines) if _HEADING.match(line.text)]
    candidates = defaultdict(list)
    for start, end in zip(starts, starts[1:] + [len(lines)]):
        if lines[start].section in shared_headings or start + 1 == end:
            continue
        # Require the entire ordered body to agree, allowing only the same
        # numeric/date edits that the line diff already knows how to explain.
        signature = tuple(_change_value(line.text)[0] or line.text for line in lines[start + 1:end])
        candidates[signature].append(range(start, end))
    return candidates


def _summary(old: list[Line], new: list[Line]) -> str:
    if [line.text for line in old] == [line.text for line in new]:
        return "No material differences in the extracted text."
    # Bound quadratic work on repetitive documents and never silently cut a result.
    if len(old) * len(new) > 4_000_000:
        return _LIMIT
    # Existing headings take precedence over body matches, including repeats.
    shared_headings = {line.section for line in old} & {line.section for line in new}
    old_candidates = _rename_candidates(old, shared_headings)
    new_candidates = _rename_candidates(new, shared_headings)
    changes = []
    renamed_old, renamed_new = set(), set()
    for signature, prior in old_candidates.items():
        current = new_candidates.get(signature, ())
        if len(prior) != 1 or len(current) != 1:
            continue
        before, after = prior[0], current[0]
        # A unique signature still needs unchanged prose. Short placeholders and
        # field lines cannot establish that two sections are the same.
        old_body = old[before.start + 1:before.stop]
        new_body = new[after.start + 1:after.stop]
        if not any(
            left.text == right.text
            and not _FIELD_SEPARATOR.search(left.text)
            and len(re.findall(r"[^\W\d_]+", left.text)) >= 4
            for left, right in zip(old_body, new_body)
        ):
            continue
        old_heading, new_heading = old[before.start], new[after.start]
        changes.append(
            f"Renamed “{redact_reply(old_heading.section)}” ({old_heading.reference}) "
            f"to “{redact_reply(new_heading.section)}” ({new_heading.reference})."
        )
        # The paired bodies share a diff context while keeping their original citations.
        changes.extend(_line_changes(
            old_body,
            [replace(line, section=old_heading.section) for line in new_body],
        ))
        renamed_old.update(before)
        renamed_new.update(after)
    changes.extend(_line_changes(
        [line for i, line in enumerate(old) if i not in renamed_old],
        [line for i, line in enumerate(new) if i not in renamed_new],
    ))
    # ThreadHistory treats replies headed "Content from " as untrusted source text.
    # Keep that header separate from the sanitized excerpts so it always survives.
    header = (
        "Content from the two local documents\n"
        "Changes from the first document to the second. Line numbers refer to the extracted text.\n"
    )
    body = "\n".join(changes)
    return header + redact_reply(sanitize_assistant_reply(body)) if len(header) + len(body) <= 3500 else _LIMIT


def compare_local_files(pair: tuple[str, str], settings) -> str:
    from hearth_nb.file_read_turn import _locate

    try:
        paths = []
        for name in pair:
            match = _locate(name, explicit=True, drafting=True)
            if not isinstance(match, tuple):
                return redact_reply(match) if isinstance(match, str) else "Please give the exact path for each file."
            paths.append(match)
        old = _read(*paths[0], settings)
        if isinstance(old, str):
            return old
        new = _read(*paths[1], settings)
        return new if isinstance(new, str) else _summary(old, new)
    except (OSError, ValueError):
        return COULD_NOT_READ

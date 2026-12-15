"""Extract text from a local PDF, Office Open XML, or plain-text file.

PDF: pypdf (BSD-3-Clause). Word, Excel, and PowerPoint: nanobot's bundled
``open_document_line_source`` readers (python-docx, openpyxl, python-pptx).
Text and Markdown: stdlib. Scanned PDFs with no text layer are refused.
"""

from __future__ import annotations

import re
from pathlib import Path

from hearth_nb.documents.limits import (
    DOCUMENT_SEGMENT_CHARS,
    SHEETS_EXTENSIONS,
    SHEETS_MIME_TYPES,
    SUPPORTED_EXTENSIONS,
    SUPPORTED_MIME_TYPES,
    user_message_for_reason,
)
from hearth_nb.documents.sheets_flag import sheets_enabled_from_env
from hearth_nb.documents.sanitize import sanitize_document_text
from hearth_nb.documents.types import ExtractResult

_HYPHEN_LINE_BREAK = re.compile(r"-\s*\n\s*")
_MULTI_SPACE = re.compile(r"[ \t]+")
_MULTI_NEWLINE = re.compile(r"\n{3,}")


def normalize_pdf_page_text(text: str) -> str:
    """Collapse PDF layout quirks so needles stay contiguous (pypdf BSD; stdlib re only)."""
    if not text:
        return ""
    cleaned = (
        text.replace("\xa0", " ")
        .replace("\ufeff", "")
        .replace("\u200b", "")
        .replace("\x00", "")
    )
    cleaned = _HYPHEN_LINE_BREAK.sub("", cleaned)
    cleaned = _MULTI_SPACE.sub(" ", cleaned)
    cleaned = _MULTI_NEWLINE.sub("\n\n", cleaned)
    return cleaned.strip()


_MIME_EXTENSION = {
    "application/pdf": ".pdf",
    "text/plain": ".txt",
    "text/markdown": ".md",
    "text/x-markdown": ".md",
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document": ".docx",
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet": ".xlsx",
    "application/vnd.openxmlformats-officedocument.presentationml.presentation": ".pptx",
}


def fallback_filename(file_name: str | None, mime_type: str | None) -> str:
    name = (file_name or "").strip()
    if name:
        return name
    mime = (mime_type or "").split(";", 1)[0].strip().lower()
    return f"document{_MIME_EXTENSION.get(mime, '')}"


def safe_display_name(filename: str) -> str:
    name = Path(filename or "").name.replace("\x00", "")
    name = " ".join(name.replace("\r", " ").replace("\n", " ").split())
    for token in ("DOCUMENT_START", "DOCUMENT_END"):
        name = name.replace(token, "")
    name = name.strip(" .")
    if not name or name in {".", ".."}:
        return "document"
    return name[:120]


def _extension_map() -> dict[str, str]:
    if sheets_enabled_from_env():
        return {**SUPPORTED_EXTENSIONS, **SHEETS_EXTENSIONS}
    return dict(SUPPORTED_EXTENSIONS)


def _mime_map() -> dict[str, str]:
    if sheets_enabled_from_env():
        return {**SUPPORTED_MIME_TYPES, **SHEETS_MIME_TYPES}
    return dict(SUPPORTED_MIME_TYPES)


def classify_document(filename: str, mime_type: str | None) -> str | None:
    """Return pdf, text, docx, xlsx, pptx, or csv (csv when sheets flag is on)."""
    suffix = Path(filename or "").suffix.lower()
    if suffix:
        return _extension_map().get(suffix)
    mime = (mime_type or "").split(";", 1)[0].strip().lower()
    if not mime:
        return None
    return _mime_map().get(mime)


def _page_indices_for_char_budget(page_texts: list[str], max_chars: int) -> list[int]:
    """Choose page indices when the full PDF exceeds the stored-char cap (last page prioritized)."""
    count = len(page_texts)
    if count == 0:
        return []
    lengths = [len(part) for part in page_texts]
    if sum(lengths) <= max(max_chars, 1):
        return list(range(count))

    order: list[int] = []
    if count > 1:
        order.append(count - 1)
    order.append(0)
    middle = sorted(
        (index for index in range(1, count - 1)),
        key=lambda index: min(index, count - 1 - index),
    )
    for index in middle:
        if index not in order:
            order.append(index)

    selected: list[int] = []
    used = 0
    for index in order:
        if selected and used + lengths[index] > max_chars:
            continue
        if index in selected:
            continue
        selected.append(index)
        used += lengths[index]
        if used >= max_chars:
            break
    if not selected:
        return [count - 1]
    return sorted(selected)


def split_segments(text: str, size: int = DOCUMENT_SEGMENT_CHARS) -> list[str]:
    if size < 1:
        size = DOCUMENT_SEGMENT_CHARS
    if not text:
        return []
    return [text[i : i + size] for i in range(0, len(text), size)]


def _fail(
    reason: str,
    filename: str,
    *,
    max_bytes: int,
    kind: str = "",
    error_type: str = "",
    pages_total: int = 0,
) -> ExtractResult:
    return ExtractResult(
        ok=False,
        kind=kind,
        filename=filename,
        segments=(),
        chars_total=0,
        pages_total=pages_total,
        reason=reason,
        user_message=user_message_for_reason(reason, max_bytes=max_bytes),
        error_type=error_type,
    )


def extract_local_document(
    path: Path | None,
    *,
    filename: str,
    mime_type: str | None,
    declared_bytes: int | None,
    max_bytes: int,
    max_pages: int,
    max_stored_chars: int,
    pdf_page_numbers: list[int] | None = None,
) -> ExtractResult:
    """Validate arguments, then extract. Never raises. Does not log file contents."""
    display = safe_display_name(filename)
    if declared_bytes is not None and declared_bytes < 0:
        return _fail("corrupt", display, max_bytes=max_bytes)
    if declared_bytes is not None and declared_bytes > max_bytes:
        return _fail("oversize", display, max_bytes=max_bytes)
    kind = classify_document(filename, mime_type)
    if kind is None:
        return _fail("unsupported", display, max_bytes=max_bytes)
    if path is None or not path.is_file():
        return _fail("corrupt", display, max_bytes=max_bytes, kind=kind)
    try:
        size = path.stat().st_size
    except OSError as exc:
        return _fail(
            "corrupt", display, max_bytes=max_bytes, kind=kind, error_type=type(exc).__name__
        )
    if size > max_bytes:
        return _fail("oversize", display, max_bytes=max_bytes, kind=kind)
    office_chars_total: int | None = None
    if kind == "pdf":
        segments, pages_total, reason, error_type = _read_pdf(
            path, max_pages=max_pages, max_stored_chars=max_stored_chars, page_numbers=pdf_page_numbers
        )
    elif kind == "csv":
        if sheets_enabled_from_env():
            segments, pages_total, reason, error_type = _read_tabular_sheets_extract(
                path, kind=kind, max_bytes=max_bytes
            )
        else:
            segments, pages_total, reason, error_type = _read_csv_text(
                path, max_stored_chars=max_stored_chars
            )
    elif kind == "xlsx" and sheets_enabled_from_env():
        segments, pages_total, reason, error_type = _read_tabular_sheets_extract(
            path, kind=kind, max_bytes=max_bytes
        )
    elif kind in ("docx", "xlsx", "pptx"):
        segments, pages_total, reason, error_type, office_chars_total = _read_office_nanobot(
            path,
            suffix=f".{kind}",
            max_stored_chars=max_stored_chars,
        )
    else:
        segments, pages_total, reason, error_type = _read_text(
            path, max_stored_chars=max_stored_chars
        )
    if reason != "ok":
        return _fail(
            reason,
            display,
            max_bytes=max_bytes,
            kind=kind,
            error_type=error_type,
            pages_total=pages_total,
        )
    # Preserve Office's pre-cap length in document memory so clipped text can be
    # distinguished from a complete document that fits in the same segment count.
    chars_total = (
        office_chars_total if office_chars_total is not None else sum(len(part) for part in segments)
    )
    return ExtractResult(
        ok=True,
        kind=kind,
        filename=display,
        segments=tuple(segments),
        chars_total=chars_total,
        pages_total=pages_total,
        reason="ok",
        user_message="",
        error_type="",
    )


def _read_pdf(
    path: Path, *, max_pages: int, max_stored_chars: int, page_numbers: list[int] | None = None
) -> tuple[list[str], int, str, str]:
    try:
        from pypdf import PdfReader
    except ImportError as exc:
        return [], 0, "corrupt", type(exc).__name__
    try:
        reader = PdfReader(str(path))
    except Exception as exc:
        return [], 0, "corrupt", type(exc).__name__
    if reader.is_encrypted:
        try:
            outcome = reader.decrypt("")
        except Exception as exc:
            return [], 0, "encrypted", type(exc).__name__
        if int(outcome) == 0:
            return [], 0, "encrypted", ""
    try:
        total = len(reader.pages)
    except Exception as exc:
        return [], 0, "corrupt", type(exc).__name__
    page_cap = max(1, max_pages)
    all_raw: list[str] = []
    for index, page in enumerate(reader.pages):
        if index >= page_cap:
            break
        try:
            raw = normalize_pdf_page_text(page.extract_text() or "")
        except Exception as exc:
            return [], total, "corrupt", type(exc).__name__
        all_raw.append(raw)
    if not "".join(all_raw).strip():
        return [], total, "image_only", ""
    pick = _page_indices_for_char_budget(all_raw, max_stored_chars)
    raw_pages = [all_raw[i] for i in pick]
    if not "".join(raw_pages).strip():
        return [], total, "image_only", ""
    cleaned, reason = _clean_parts(raw_pages, max_stored_chars=max_stored_chars)
    if reason != "ok":
        return [], total, reason, ""
    segments_list = [part for part in cleaned]
    joined = "\n\n".join(part for part in segments_list if part.strip())
    if not joined.strip():
        return [], total, "empty", ""
    if page_numbers is not None:
        # Pair each kept segment with the page that actually produced it; blank or
        # unextractable pages are dropped from both so citations stay aligned.
        kept = [(i + 1, part) for i, part in zip(pick, cleaned) if part.strip()]
        page_numbers.extend(number for number, _ in kept)
        segments_list = [part for _, part in kept]
    segments = tuple(segments_list)
    return list(segments), total, "ok", ""


def _read_tabular_sheets_extract(
    path: Path, *, kind: str, max_bytes: int
) -> tuple[list[str], int, str, str]:
    """Metadata-only tabular ingest: no row text in segments (grid parsed in ingest)."""
    from hearth_nb.documents.sheets import SHEET_MAX_ROWS, csv_data_row_count

    try:
        size = path.stat().st_size
    except OSError as exc:
        return [], 0, "corrupt", type(exc).__name__
    if size > max_bytes:
        return [], 0, "oversize", ""
    if kind == "csv":
        try:
            rows = csv_data_row_count(path)
        except OSError as exc:
            return [], 0, "corrupt", type(exc).__name__
        if rows < 1:
            return [], 0, "empty", ""
        if rows > SHEET_MAX_ROWS:
            return [], 0, "sheet_grid_oversize", ""
    # Placeholder segment; ingest replaces with handle text when parse succeeds.
    return ["(spreadsheet)"], 1, "ok", ""


def _read_csv_text(path: Path, *, max_stored_chars: int) -> tuple[list[str], int, str, str]:
    try:
        data = path.read_bytes()
    except OSError as exc:
        return [], 0, "corrupt", type(exc).__name__
    if b"\x00" in data:
        return [], 0, "corrupt", ""
    text = data.decode("utf-8", errors="replace")
    if not text.strip():
        return [], 0, "empty", ""
    cleaned = sanitize_document_text(text)
    if not cleaned.strip():
        return [], 0, "injection", ""
    clipped = cleaned[: max(1, max_stored_chars)]
    segments = split_segments(clipped)
    return segments, len(segments), "ok", ""


def _read_text(path: Path, *, max_stored_chars: int) -> tuple[list[str], int, str, str]:
    try:
        data = path.read_bytes()
    except OSError as exc:
        return [], 0, "corrupt", type(exc).__name__
    if b"\x00" in data:
        return [], 0, "corrupt", ""
    text = data.decode("utf-8", errors="replace")
    if not text.strip():
        return [], 0, "empty", ""
    cleaned = sanitize_document_text(text)
    if not cleaned.strip():
        return [], 0, "injection", ""
    clipped = cleaned[: max(1, max_stored_chars)]
    segments = split_segments(clipped)
    return segments, len(segments), "ok", ""


def _read_office_nanobot(
    path: Path,
    *,
    suffix: str,
    max_stored_chars: int,
) -> tuple[list[str], int, str, str, int]:
    """Use nanobot's incremental Office readers; apply Hearth sanitize and segment limits."""
    try:
        from nanobot.utils.document import DocumentExtractionError, open_document_line_source
    except ImportError as exc:
        return [], 0, "corrupt", type(exc).__name__, 0
    try:
        source = open_document_line_source(path, suffix=suffix)
    except DocumentExtractionError as exc:
        message = str(exc).lower()
        if "encrypted" in message:
            return [], 0, "encrypted", type(exc).__name__, 0
        return [], 0, "corrupt", type(exc).__name__, 0
    except Exception as exc:
        return [], 0, "corrupt", type(exc).__name__, 0
    if source is None:
        return [], 0, "unsupported", "", 0
    parts: list[str] = []
    unit_markers = 0
    try:
        for line in source.lines:
            text = line.text
            if not text.strip():
                continue
            if text.startswith("--- Sheet:") or text.startswith("--- Slide "):
                unit_markers += 1
            parts.append(text)
    finally:
        source.close()
    if not parts:
        return [], 0, "empty", "", 0
    raw = "\n".join(parts)
    cleaned = sanitize_document_text(raw)
    if not cleaned.strip():
        return [], unit_markers, "injection", "", 0
    clipped = cleaned[: max(1, max_stored_chars)]
    segments = split_segments(clipped)
    pages_total = unit_markers if unit_markers else max(1, len(segments))
    return segments, pages_total, "ok", "", len(cleaned)


def _clean_parts(raw_parts: list[str], *, max_stored_chars: int) -> tuple[list[str], str]:
    had_text = any(part.strip() for part in raw_parts)
    cleaned: list[str] = []
    running = 0
    for raw in raw_parts:
        text = sanitize_document_text(raw)
        room = max_stored_chars - running
        if room <= 0:
            break
        if len(text) > room:
            text = text[:room]
        cleaned.append(text)
        running += len(text)
    if not "".join(cleaned).strip():
        return [], "injection" if had_text else "empty"
    return cleaned, "ok"

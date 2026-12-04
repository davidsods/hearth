"""Extract text from a local PDF, Word, or plain-text file.

PDF: pypdf (BSD-3-Clause). Word: python-docx (MIT). Text and Markdown: stdlib.
Scanned pages with no text layer are refused (OCR is out of scope).
"""

from __future__ import annotations

from pathlib import Path

from hearth_daemon.documents.limits import (
    DOCUMENT_SEGMENT_CHARS,
    SUPPORTED_EXTENSIONS,
    SUPPORTED_MIME_TYPES,
    user_message_for_reason,
)
from hearth_daemon.documents.sanitize import sanitize_document_text
from hearth_daemon.documents.types import ExtractResult

_MIME_EXTENSION = {
    "application/pdf": ".pdf",
    "text/plain": ".txt",
    "text/markdown": ".md",
    "text/x-markdown": ".md",
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document": ".docx",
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


def classify_document(filename: str, mime_type: str | None) -> str | None:
    """Return pdf, text, or docx. A known-bad extension is refused even if MIME says otherwise."""
    suffix = Path(filename or "").suffix.lower()
    if suffix:
        return SUPPORTED_EXTENSIONS.get(suffix)
    mime = (mime_type or "").split(";", 1)[0].strip().lower()
    if not mime:
        return None
    return SUPPORTED_MIME_TYPES.get(mime)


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
    if kind == "pdf":
        segments, pages_total, reason, error_type = _read_pdf(
            path, max_pages=max_pages, max_stored_chars=max_stored_chars
        )
    elif kind == "docx":
        segments, pages_total, reason, error_type = _read_docx(
            path, max_stored_chars=max_stored_chars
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
    chars_total = sum(len(part) for part in segments)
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
    path: Path, *, max_pages: int, max_stored_chars: int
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
    raw_pages: list[str] = []
    chars = 0
    page_cap = max(1, max_pages)
    for index, page in enumerate(reader.pages):
        if index >= page_cap or chars >= max_stored_chars:
            break
        try:
            raw = page.extract_text() or ""
        except Exception as exc:
            return [], total, "corrupt", type(exc).__name__
        raw_pages.append(raw)
        chars += len(raw)
    if not "".join(raw_pages).strip():
        return [], total, "image_only", ""
    cleaned, reason = _clean_parts(raw_pages, max_stored_chars=max_stored_chars)
    if reason != "ok":
        return [], total, reason, ""
    return cleaned, total, "ok", ""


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


def _read_docx(path: Path, *, max_stored_chars: int) -> tuple[list[str], int, str, str]:
    try:
        from docx import Document
    except ImportError as exc:
        return [], 0, "corrupt", type(exc).__name__
    try:
        document = Document(str(path))
        parts: list[str] = []
        for paragraph in document.paragraphs:
            if paragraph.text.strip():
                parts.append(paragraph.text)
        for table in document.tables:
            for row in table.rows:
                cells = [cell.text.strip() for cell in row.cells if cell.text.strip()]
                if cells:
                    parts.append(" | ".join(cells))
    except Exception as exc:
        return [], 0, "corrupt", type(exc).__name__
    raw = "\n".join(parts)
    if not raw.strip():
        return [], 0, "empty", ""
    cleaned = sanitize_document_text(raw)
    if not cleaned.strip():
        return [], 0, "injection", ""
    clipped = cleaned[: max(1, max_stored_chars)]
    segments = split_segments(clipped)
    return segments, len(segments), "ok", ""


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

"""Filename and MIME allowlist (``hearth_daemon.documents.extract`` subset)."""

from __future__ import annotations

from pathlib import Path

from hearth_nb.documents.limits import (
    SHEETS_EXTENSIONS,
    SHEETS_MIME_TYPES,
    SUPPORTED_EXTENSIONS,
    SUPPORTED_MIME_TYPES,
)
from hearth_nb.documents.sheets_flag import sheets_enabled_from_env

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
    suffix = Path(filename or "").suffix.lower()
    if suffix:
        return _extension_map().get(suffix)
    mime = (mime_type or "").split(";", 1)[0].strip().lower()
    if not mime:
        return None
    return _mime_map().get(mime)
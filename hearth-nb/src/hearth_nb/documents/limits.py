"""Size and type limits for inbound documents (ported from ``hearth_daemon.documents.limits``)."""

from __future__ import annotations

DOCUMENT_MAX_BYTES_DEFAULT = 8 * 1024 * 1024
DOCUMENT_MAX_PAGES_DEFAULT = 40
DOCUMENT_MAX_STORED_CHARS_DEFAULT = 200_000
DOCUMENT_EXTRACT_TIMEOUT_SEC_DEFAULT = 20.0
DOCUMENT_SEGMENT_CHARS = 4_000
DOCUMENT_ANSWER_TEMPERATURE = 0.2

SUPPORTED_EXTENSIONS = {
    ".pdf": "pdf",
    ".txt": "text",
    ".md": "text",
    ".markdown": "text",
    ".docx": "docx",
    ".xlsx": "xlsx",
    ".pptx": "pptx",
}

# Added at runtime when HEARTH_NB_SHEETS_ENABLED is on (HEA-89).
SHEETS_EXTENSIONS = {
    ".csv": "csv",
}

SUPPORTED_MIME_TYPES = {
    "application/pdf": "pdf",
    "text/plain": "text",
    "text/markdown": "text",
    "text/x-markdown": "text",
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document": "docx",
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet": "xlsx",
    "application/vnd.openxmlformats-officedocument.presentationml.presentation": "pptx",
}

SHEETS_MIME_TYPES = {
    "text/csv": "csv",
    "application/csv": "csv",
}

COULD_NOT_READ = "I couldn't read that."
TIMEOUT_REPLY = "I couldn't read that — it took too long."


def oversize_reply(max_bytes: int) -> str:
    mb = max(1, max_bytes // (1024 * 1024))
    return f"That file is too large for me to read (limit is {mb} MB)."


def user_message_for_reason(reason: str, *, max_bytes: int) -> str:
    if reason == "oversize":
        return oversize_reply(max_bytes)
    if reason == "sheet_grid_oversize":
        return "That spreadsheet is too large to read."
    if reason == "timeout":
        return TIMEOUT_REPLY
    return COULD_NOT_READ
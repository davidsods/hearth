"""Size and type limits for inbound documents (ported from ``hearth_daemon.documents.limits``)."""

from __future__ import annotations

DOCUMENT_MAX_BYTES_DEFAULT = 8 * 1024 * 1024

SUPPORTED_EXTENSIONS = {
    ".pdf": "pdf",
    ".txt": "text",
    ".md": "text",
    ".markdown": "text",
    ".docx": "docx",
}

SUPPORTED_MIME_TYPES = {
    "application/pdf": "pdf",
    "text/plain": "text",
    "text/markdown": "text",
    "text/x-markdown": "text",
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document": "docx",
}

COULD_NOT_READ = "I couldn't read that."


def oversize_reply(max_bytes: int) -> str:
    mb = max(1, max_bytes // (1024 * 1024))
    return f"That file is too large for me to read (limit is {mb} MB)."


def user_message_for_reason(reason: str, *, max_bytes: int) -> str:
    if reason == "oversize":
        return oversize_reply(max_bytes)
    return COULD_NOT_READ
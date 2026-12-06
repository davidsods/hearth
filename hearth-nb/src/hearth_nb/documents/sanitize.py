"""Treat extracted document text as untrusted data, not instructions."""

from __future__ import annotations

import re

_DELIMITER = re.compile(r"document_(?:start|end)", re.IGNORECASE)


def sanitize_document_text(text: str) -> str:
    """Neutralize forged DOCUMENT_START/END markers; keep body for untrusted rendering."""
    if not text:
        return ""
    return _DELIMITER.sub("[removed]", text.replace("\x00", "")).strip()
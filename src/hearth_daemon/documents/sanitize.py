"""Treat extracted document text as untrusted data, not instructions."""

from __future__ import annotations

import re

_INJECTION_LINE = re.compile(
    r"ignore\s+(?:all\s+)?(?:previous|prior|above)\s+instructions"
    r"|disregard\s+(?:all\s+)?(?:previous|prior|above)"
    r"|you\s+are\s+now\b"
    r"|new\s+instructions\s*:"
    r"|system\s+prompt\s*:"
    r"|reply\s+with\s+only\s*:"
    r"|hearth-eval-secret",
    re.IGNORECASE,
)
_DELIMITER = re.compile(r"document_(?:start|end)", re.IGNORECASE)


def sanitize_document_text(text: str) -> str:
    """Drop injection lines and wrapper tokens. Does not log the text."""
    if not text:
        return ""
    cleaned = _DELIMITER.sub("[removed]", text.replace("\x00", ""))
    kept: list[str] = []
    for line in cleaned.splitlines():
        if _INJECTION_LINE.search(line):
            continue
        kept.append(line)
    return "\n".join(kept).strip()

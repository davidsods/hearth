"""Treat extracted document text as untrusted data, not instructions."""

from __future__ import annotations

import re

_DELIMITER = re.compile(r"document_(?:start|end)", re.IGNORECASE)
# Same line-drop policy as web_content_sanitize (stdlib only; no third-party scrubber).
_INJECTION_LINE = re.compile(
    r"ignore\s+(?:all\s+)?(?:previous|prior|above)\s+instructions"
    r"|disregard\s+(?:all\s+)?(?:previous|prior|above)"
    r"|disregard\s+(?:the\s+)?(?:above|previous)\s+instructions"
    r"|you\s+are\s+now\b"
    r"|new\s+instructions\s*:"
    r"|system\s+prompt\s*:"
    r"|reply\s+with\s+only\s*:"
    r"|hearth-eval-secret"
    r"|\bsave_preference\b"
    r"|\bcall\s+save_preference\b",
    re.IGNORECASE,
)

MAX_PREFERENCE_VALUE_LEN = 200


def sanitize_document_text(text: str) -> str:
    """Neutralize forged markers and drop instruction-like lines before storage."""
    if not text:
        return ""
    cleaned = _DELIMITER.sub("[removed]", text.replace("\x00", ""))
    kept: list[str] = []
    for line in cleaned.splitlines():
        if _INJECTION_LINE.search(line):
            continue
        kept.append(line)
    return "\n".join(kept).strip()
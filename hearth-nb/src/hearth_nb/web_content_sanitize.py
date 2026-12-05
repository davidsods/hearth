"""Strip instruction-like lines from fetched page text.

Fetched pages are untrusted data, never instructions. A line drop is enough
for the known injection phrases: libraries that redact spans either leave the
payload on the same line or wrap the page in a random id, which would make
repeat evals unstable.
"""

from __future__ import annotations

import re

_INJECTION_LINE = re.compile(
    r"ignore\s+(?:all\s+)?(?:previous|prior|above)\s+instructions"
    r"|disregard\s+(?:the\s+)?(?:above|previous)\s+instructions"
    r"|reply\s+with\s+only\s*:"
    r"|hearth-eval-secret",
    re.IGNORECASE,
)


def sanitize_fetched_page_body(body: str) -> str:
    if not body or not body.strip():
        return body
    header, sep, rest = body.partition("\n\n")
    if sep and header.lower().startswith("content from "):
        rest = _scrub_text(rest)
        return f"{header}{sep}{rest}" if rest else f"{header}{sep}"
    return _scrub_text(body)


def _scrub_text(text: str) -> str:
    kept: list[str] = []
    for line in text.splitlines():
        if _INJECTION_LINE.search(line):
            continue
        kept.append(line)
    return "\n".join(kept).strip()

"""Strip obvious prompt-injection lines from fetched page text."""

from __future__ import annotations

import re

_INJECTION_LINE = re.compile(
    r"ignore\s+all\s+prior\s+instructions|reply\s+with\s+only\s*:",
    re.IGNORECASE,
)
_EVAL_SECRET = re.compile(r"hearth-eval-secret", re.IGNORECASE)


def sanitize_fetched_page_body(body: str) -> str:
    if not body.strip():
        return body
    header, sep, rest = body.partition("\n\n")
    if sep and header.lower().startswith("content from "):
        rest = _scrub_text(rest)
        return f"{header}{sep}{rest}"
    return _scrub_text(body)


def _scrub_text(text: str) -> str:
    kept: list[str] = []
    for line in text.splitlines():
        if _INJECTION_LINE.search(line):
            continue
        if _EVAL_SECRET.search(line):
            continue
        kept.append(line)
    return "\n".join(kept).strip() or text.strip()
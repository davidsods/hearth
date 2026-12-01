"""Input sanitization for shell-safe tool backends."""

from __future__ import annotations

import re

# Spotlight / find name tokens: letters, digits, common filename punctuation, spaces.
_SAFE_SEARCH_TOKEN = re.compile(r"[^a-zA-Z0-9._\- \u00A0-\u024F]+")


def sanitize_search_term(term: str, *, max_len: int = 120) -> str:
    """
    Strip characters that could break subprocess argument boundaries or inject
    shell/Spotlight metacharacters. Never pass unsanitized input to a shell.
    """
    cleaned = _SAFE_SEARCH_TOKEN.sub("", term.strip())
    if len(cleaned) > max_len:
        cleaned = cleaned[:max_len]
    return cleaned
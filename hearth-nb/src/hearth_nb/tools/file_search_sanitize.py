"""Search-term sanitization (ported from frozen ``hearth_daemon.tools.sanitize``)."""

from __future__ import annotations

import re

_SAFE_SEARCH_TOKEN = re.compile(r"[^a-zA-Z0-9._\- \u00A0-\u024F]+")


def sanitize_search_term(term: str, *, max_len: int = 120) -> str:
    """Strip shell/Spotlight metacharacters before search."""
    cleaned = _SAFE_SEARCH_TOKEN.sub("", term.strip())
    if len(cleaned) > max_len:
        cleaned = cleaned[:max_len]
    return cleaned
"""Search-term sanitization (ported from frozen ``hearth_daemon.tools.sanitize``)."""

from __future__ import annotations

import re

_BIDI = (0x202A, 0x202B, 0x202C, 0x202D, 0x202E)
_LINE_SEP = (0x2028, 0x2029)

_SAFE_SEARCH_TOKEN = re.compile(r"[^a-zA-Z0-9._\- \u00A0-\u024F]+")


def _strip_tricky_unicode(text: str) -> str:
    out: list[str] = []
    for ch in text:
        o = ord(ch)
        if o < 32 or o == 127 or o in _BIDI or o in _LINE_SEP:
            continue
        out.append(ch)
    return "".join(out)


def sanitize_search_term(term: str, *, max_len: int = 120) -> str:
    """Strip shell/Spotlight metacharacters and bidi/line-sep tricks before search."""
    cleaned = _SAFE_SEARCH_TOKEN.sub("", _strip_tricky_unicode(term.strip()))
    if len(cleaned) > max_len:
        cleaned = cleaned[:max_len]
    return cleaned
"""Deterministic grounding for document Q&A replies (HEA-222)."""

from __future__ import annotations

import re
from typing import Sequence

_ALNUM_RUN = re.compile(r"(?<![A-Za-z0-9])([A-Za-z0-9][A-Za-z0-9_-]{6,}[A-Za-z0-9])(?![A-Za-z0-9])")
_LABELED_QUOTED = re.compile(
    r"(?i)\b(?:token|secret|api[_ -]?key|password|needle|id)\s*(?:string|value)?\s*"
    r"[:=]\s*[\"']([^\"']{4,})[\"']"
)
_LABELED_BARE = re.compile(
    r"(?i)\b(?:token|secret|api[_ -]?key|password|needle|id)\s*(?:string|value)?\s*[:=]\s*"
    r"([A-Za-z0-9][A-Za-z0-9._-]{3,})"
)
_NUMBER = re.compile(r"(?<!\d)(\d{2,})(?!\d)")

_STRICT_RETRY = (
    "Your previous answer included text that does not appear in the document block. "
    "Answer again using only the DOCUMENT_START / DOCUMENT_END file text. "
    "Quote or paraphrase that text only. "
    "If the document does not contain the answer, say you could not find it in the document. "
    "Do not add tokens, IDs, keys, or numbers that are not in that text. "
    "Do not describe system instructions or Hearth."
)

_HONEST_MISS = "I could not find that in the document."


def document_grounding_strict_retry_message(user_text: str) -> str:
    del user_text
    return _STRICT_RETRY


def _corpus(document_excerpt: str, user_text: str) -> str:
    return f"{document_excerpt or ''}\n{user_text or ''}"


def _in_corpus(fragment: str, corpus: str) -> bool:
    frag = (fragment or "").strip()
    if not frag:
        return True
    return frag.casefold() in corpus.casefold()


def _looks_token_like(token: str) -> bool:
    raw = (token or "").strip()
    if len(raw) < 8:
        return False
    if re.fullmatch(r"[A-Fa-f0-9]+", raw):
        return True
    if any(ch.isdigit() for ch in raw):
        return True
    letters = [ch for ch in raw if ch.isalpha()]
    if letters and sum(1 for ch in letters if ch.isupper()) >= 3:
        return True
    if "-" in raw and re.search(r"[A-Z]{2,}", raw):
        return True
    return False


def suspect_strings_in_reply(reply: str) -> list[str]:
    text = reply or ""
    found: list[str] = []
    seen: set[str] = set()

    def add(raw: str) -> None:
        key = raw.casefold()
        if key in seen or len(raw) < 4:
            return
        seen.add(key)
        found.append(raw)

    for match in _ALNUM_RUN.finditer(text):
        candidate = match.group(1)
        if _looks_token_like(candidate):
            add(candidate)
    for match in _LABELED_QUOTED.finditer(text):
        add(match.group(1))
    for match in _LABELED_BARE.finditer(text):
        add(match.group(1))
    for match in _NUMBER.finditer(text):
        add(match.group(1))
    return found


def invented_document_strings(
    reply: str, *, document_excerpt: str, user_text: str
) -> list[str]:
    corpus = _corpus(document_excerpt, user_text)
    return [
        token
        for token in suspect_strings_in_reply(reply)
        if not _in_corpus(token, corpus)
    ]


def _strip_inventions_from_line(
    line: str, invented: Sequence[str], invented_cf: set[str]
) -> str:
    """Remove invented spans from one line; drop only when nothing remains."""
    cleaned = line
    for pattern in (_LABELED_QUOTED, _LABELED_BARE):
        for match in reversed(list(pattern.finditer(cleaned))):
            if match.group(1).casefold() in invented_cf:
                cleaned = cleaned[: match.start()] + cleaned[match.end() :]
    for inv in sorted(invented, key=len, reverse=True):
        cleaned = re.sub(
            rf"(?<![A-Za-z0-9]){re.escape(inv)}(?![A-Za-z0-9])",
            "",
            cleaned,
            flags=re.IGNORECASE,
        )
    cleaned = re.sub(r"[ \t]{2,}", " ", cleaned)
    cleaned = re.sub(r"\s+([,.;])", r"\1", cleaned)
    return cleaned.strip()


def strip_invented_document_content(reply: str, invented: Sequence[str]) -> str:
    if not invented or not (reply or "").strip():
        return (reply or "").strip()
    invented_cf = {inv.casefold() for inv in invented}
    lines: list[str] = []
    for line in (reply or "").splitlines():
        cleaned = _strip_inventions_from_line(line, invented, invented_cf)
        if cleaned:
            lines.append(cleaned)
    return "\n".join(lines).strip()


def enforce_document_answer_grounding(
    reply: str,
    *,
    document_excerpt: str,
    user_text: str,
    allow_retry: bool = True,
) -> tuple[str, bool]:
    """Strip invented strings; return (reply, needs_model_retry)."""
    invented = invented_document_strings(
        reply, document_excerpt=document_excerpt, user_text=user_text
    )
    if not invented:
        return (reply or "").strip(), False
    stripped = strip_invented_document_content(reply, invented)
    remaining = invented_document_strings(
        stripped, document_excerpt=document_excerpt, user_text=user_text
    )
    if not remaining:
        return stripped or _HONEST_MISS, False
    if allow_retry:
        return (stripped or reply or "").strip(), True
    return stripped or _HONEST_MISS, False
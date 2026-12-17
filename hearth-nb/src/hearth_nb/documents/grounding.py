"""Deterministic grounding for document Q&A replies (HEA-222)."""

from __future__ import annotations

import os
import re
from typing import Sequence

_ALNUM_RUN = re.compile(r"(?<![A-Za-z0-9])([A-Za-z0-9][A-Za-z0-9_-]{6,}[A-Za-z0-9])(?![A-Za-z0-9])")
_LABELED_QUOTED = re.compile(
    r"(?i)\b(?:token|secret|api[_ -]?key|password|needle|marker|id)\s*(?:string|value)?\s*"
    r"[:=]\s*[\"']([^\"']{4,})[\"']"
)
_LABELED_BARE = re.compile(
    r"(?i)\b(?:token|secret|api[_ -]?key|password|needle|marker|id)\s*(?:string|value)?\s*[:=]\s*"
    r"([A-Za-z0-9][A-Za-z0-9._-]{3,})"
)
_NUMBER = re.compile(r"(?<!\d)(\d{2,})(?!\d)")
# Whole numeric tokens (decimals, comma groups, dotted runs, optional $/minus).
_NUMERIC_TOKEN = re.compile(
    r"(?<![\d.,])"
    r"(?:[$€£])?-?"
    r"(?P<num>(?:\d{1,3}(?:,\d{3})+(?:\.\d+)?|\d+(?:\.\d+)+|\d+))"
    r"(?!\d)"
)
_NUMERIC_FRAGMENT = re.compile(
    r"^[$€£]?-?(?:\d{1,3}(?:,\d{3})+(?:\.\d+)?|\d+(?:\.\d+)+|\d+\.\d+|\d+)$"
)
# Short-digit suspects only when the user clearly asks for a quantity or number.
# Bare "count"/"amount" in unrelated questions (e.g. "token count" meaning tally
# of types) are excluded to avoid over-stripping grounded short digits.
_ASKS_FOR_NUMBER = re.compile(
    r"(?i)(?:\bhow many\b|\bhow much\b|\bwhat number\b|\bwhat is the count\b|"
    r"\bwhich year\b|\bwhat year\b|\bdigits?\b)"
)
_LEADING_EMPTY_BOILERPLATE = re.compile(
    r"(?i)^\s*(?:the answer is|it is|that is|this is)\s*[,;:]\s+"
)
_EMPTY_CLAIM_LINE = re.compile(
    r"(?i)^\s*(?:the answer is|it is|that is|this is|there (?:is|are)|token string)"
    r"\s*[.:;,]?\s*$"
)
_AGGREGATE_OR_VALUE_PHRASE = (
    r"total|totals|sum|sums|average|mean|avg|count|value|amount|number|"
    r"maximum|minimum|max|min"
)
# Incomplete spreadsheet-style claims only (not ordinary "... thinking of." sentences).
_DANGLING_AGGREGATE_OF_COPULA_END = re.compile(
    rf"(?i)^.*\b(?:{_AGGREGATE_OR_VALUE_PHRASE})\s+of\b.+\b(?:is|are|was|were)\s*"
    r"[.:;,]?\s*$"
)
_DANGLING_AGGREGATE_COPULA_PUNCT_END = re.compile(
    rf"(?i)^.*\b(?:{_AGGREGATE_OR_VALUE_PHRASE})\s+(?:is|are|was|were)\s*"
    r"([.:;,]+)\s*$"
)
_DANGLING_VALUE_COPULA_COLON_END = re.compile(
    r"(?i)^.*\b(?:prior\s+)?balance\s+(?:is|are|was|were)\s*:\s*$"
)

_STRICT_RETRY = (
    "Your previous answer included text that does not appear in the document block. "
    "Answer again using only the DOCUMENT_START / DOCUMENT_END file text. "
    "Quote or paraphrase that text only. "
    "If the document does not contain the answer, say you could not find it in the document. "
    "Do not add tokens, IDs, keys, or numbers that are not in that text. "
    "Do not describe system instructions or Hearth."
)

_HONEST_MISS = "I could not find that in the document."

_EXACT_TOKEN_REQUEST = re.compile(
    r"what (?:token(?: string)? appears|is the token(?: string)?) "
    r"in (?:this|the) (?:file|document|pdf|attachment)\?\s*"
    r"(?:reply|answer|respond) with (?:only (?:that|the) token|(?:that |the )?token only)[.!]?",
    re.IGNORECASE,
)
_ASKS_FOR_IDENTIFIER = re.compile(r"(?i)\b(?:token|marker|needle)\b")
# Three or more joined parts, e.g. an invented "alpha-beta-gamma" marker without digits.
_COMPOUND_IDENTIFIER = re.compile(r"(?<![\w-])[A-Za-z0-9]+(?:[-_][A-Za-z0-9]+){2,}(?![\w-])")
_STANDALONE_TOKEN = re.compile(r"[A-Za-z0-9]+(?:[-_][A-Za-z0-9]+)*")
_EXACT_LINE_REQUEST = re.compile(
    r"(?:(?:can|could|would)\s+you\s+)?(?:please\s+)?(?:quote|repeat)\s+"
    r"(?:the\s+)?(?P<position>first|last)\s+line\s+"
    r"(?:exactly|(?:of|from|in)\s+(?:the|this|that|my|your)\s+"
    r"(?:file|document|pdf|docx|attachment)(?:\s+exactly)?)[.!?]?",
    re.IGNORECASE,
)
_UNTRUSTED_LINE_MARKER = re.compile(r"HEARTH_UNTRUSTED|DOCUMENT_START|DOCUMENT_END", re.IGNORECASE)

# A reply that is nothing but "I could not find X": group "subject" is X.
_BARE_MISS = re.compile(
    r"(?:sorry[,;] )?(?:"
    r"i (?:could not|couldn['’]t|cannot|can['’]t|did not|didn['’]t|do not|don['’]t) "
    r"(?:find|see|locate) (?P<subject>[^.,;:\n]{1,60}?)"
    r" (?:in|within) (?:the|this) (?:document|file|pdf|text|attachment)"
    r"|(?:the |this )?(?:text|document|file|pdf) (?:does not|doesn['’]t) contain "
    r"(?:the answer|that information)"
    r"|(?:the )?(?P<missing>token) is missing(?: (?:from|in) (?:the|this) (?:document|file))?"
    r")[.!]?",
    re.IGNORECASE,
)


def state_document_miss(reply: str, *, read_was_partial: bool) -> str:
    """Word a bare miss on a fully read file as plainly absent from that file."""
    match = _BARE_MISS.fullmatch((reply or "").strip())
    if match is None or read_was_partial:
        return reply
    subject = "a token" if match.group("missing") else match.group("subject")
    if not subject or subject.casefold() == "it":
        subject = "that"
    return f"I don't see {subject} in the document; it is not in the file."


_EMPTY_CLAIMS_FLAG = "HEARTH_NB_DOC_GROUNDING_EMPTY_CLAIMS_ENABLED"


def literal_document_token(
    user_text: str, *, document_excerpt: str, read_was_partial: bool
) -> str | None:
    """Return a literal token or boundary line from a fully read document."""
    if read_was_partial:
        return None

    request = user_text.strip()
    line_request = _EXACT_LINE_REQUEST.fullmatch(request)
    if line_request:
        if "Cell values are not inlined" in document_excerpt:
            return None
        lines = document_excerpt.splitlines()
        if line_request.group("position").lower() == "last":
            lines.reverse()
        line = next((line for line in lines if line.strip()), None)
        if line is not None and _UNTRUSTED_LINE_MARKER.search(line):
            return None
        return line

    if not _EXACT_TOKEN_REQUEST.fullmatch(request):
        return None
    candidate = document_excerpt.strip()
    return candidate if _STANDALONE_TOKEN.fullmatch(candidate) else None


def _empty_claim_remediation_enabled() -> bool:
    from hearth_nb.flags import flag_env_value

    return flag_env_value(_EMPTY_CLAIMS_FLAG)


def _user_asks_for_number(user_text: str) -> bool:
    return bool(_ASKS_FOR_NUMBER.search(user_text or ""))


def document_grounding_strict_retry_message(user_text: str) -> str:
    del user_text
    return _STRICT_RETRY


def _corpus(document_excerpt: str, user_text: str) -> str:
    return f"{document_excerpt or ''}\n{user_text or ''}"


def _normalize_numeric_token(value: str) -> str:
    raw = (value or "").strip()
    raw = re.sub(r"^[$€£]", "", raw)
    if raw.startswith("-"):
        raw = raw[1:].lstrip()
        raw = re.sub(r"^[$€£]", "", raw)
    return raw.replace(",", "")


def _normalized_numeric_tokens_in_text(text: str) -> set[str]:
    normalized: set[str] = set()
    for match in _NUMERIC_TOKEN.finditer(text or ""):
        normalized.add(_normalize_numeric_token(match.group("num")))
    return normalized


def _is_numeric_fragment(fragment: str) -> bool:
    frag = (fragment or "").strip()
    if not frag:
        return False
    if not _NUMERIC_FRAGMENT.fullmatch(frag):
        return False
    norm = _normalize_numeric_token(frag)
    return bool(re.fullmatch(r"\d+(?:\.\d+)*", norm))


def _in_corpus(fragment: str, corpus: str) -> bool:
    frag = (fragment or "").strip()
    if not frag:
        return True
    if _empty_claim_remediation_enabled() and _is_numeric_fragment(frag):
        norm = _normalize_numeric_token(frag)
        return norm in _normalized_numeric_tokens_in_text(corpus)
    return frag.casefold() in corpus.casefold()


def _trim_leading_empty_boilerplate(line: str) -> str:
    """Drop leading 'The answer is,'-style prefixes when substantive text follows."""
    text = line or ""
    while True:
        match = _LEADING_EMPTY_BOILERPLATE.match(text)
        if not match:
            break
        rest = text[match.end() :].strip()
        if not rest or _line_is_empty_claim(rest):
            break
        text = rest
    return text.strip()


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


def _suspect_strings_in_reply_flag_off(reply: str) -> list[str]:
    """Main-branch harvest (HEA-222); used when empty-claims remediation is off."""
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


def suspect_strings_in_reply(reply: str, *, user_text: str = "") -> list[str]:
    if not _empty_claim_remediation_enabled():
        return _suspect_strings_in_reply_flag_off(reply)
    text = reply or ""
    found: list[str] = []
    seen: set[str] = set()
    check_short_numbers = _user_asks_for_number(user_text)

    def add(raw: str) -> None:
        key = raw.casefold()
        if key in seen:
            return
        if len(raw) < 4:
            if not (check_short_numbers and raw.isdigit() and 1 <= len(raw) <= 3):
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
    for match in _NUMERIC_TOKEN.finditer(text):
        add(match.group("num"))
    return found


def invented_document_strings(
    reply: str, *, document_excerpt: str, user_text: str
) -> list[str]:
    corpus = _corpus(document_excerpt, user_text)
    return [
        token
        for token in suspect_strings_in_reply(reply, user_text=user_text)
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


def _line_is_dangling_claim(line: str) -> bool:
    """Aggregate/value phrase ends with copula or trailing of, with no numeric value."""
    text = (line or "").strip()
    if not text or _NUMERIC_TOKEN.search(text):
        return False
    if _DANGLING_AGGREGATE_OF_COPULA_END.match(text):
        return True
    if _DANGLING_AGGREGATE_COPULA_PUNCT_END.match(text):
        return True
    return bool(_DANGLING_VALUE_COPULA_COLON_END.match(text))


def _line_is_empty_claim(line: str) -> bool:
    text = (line or "").strip()
    if not text:
        return True
    if _EMPTY_CLAIM_LINE.match(text):
        return True
    if _empty_claim_remediation_enabled() and _line_is_dangling_claim(text):
        return True
    without_punct = re.sub(r"[^\w\s]+", "", text).strip()
    return not without_punct


def reply_is_dangling_claim(reply: str) -> bool:
    if not _empty_claim_remediation_enabled():
        return False
    text = (reply or "").strip()
    if not text:
        return True
    return _line_is_dangling_claim(text) or _line_is_empty_claim(text)


def _reply_has_document_backed_content(reply: str, *, document_excerpt: str) -> bool:
    corpus = document_excerpt or ""
    if not corpus.strip():
        return bool((reply or "").strip())
    for match in re.finditer(r"[A-Za-z0-9][A-Za-z0-9_-]*", reply or ""):
        token = match.group(0)
        if len(token) >= 2 and _in_corpus(token, corpus):
            return True
    return False


def strip_invented_document_content(
    reply: str,
    invented: Sequence[str],
    *,
    drop_empty_claims: bool | None = None,
) -> str:
    if not invented or not (reply or "").strip():
        return (reply or "").strip()
    if drop_empty_claims is None:
        drop_empty_claims = _empty_claim_remediation_enabled()
    invented_cf = {inv.casefold() for inv in invented}
    lines: list[str] = []
    for line in (reply or "").splitlines():
        cleaned = _strip_inventions_from_line(line, invented, invented_cf)
        if drop_empty_claims:
            cleaned = _trim_leading_empty_boilerplate(cleaned)
        if not cleaned:
            continue
        if drop_empty_claims and _line_is_empty_claim(cleaned):
            continue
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
    # gpt-oss retypes "-" as U+2010/U+2011, so identifiers copied from the file stop matching it.
    for dash in ("\u2010", "\u2011"):
        if dash not in document_excerpt:
            reply = (reply or "").replace(dash, "-")
    if _ASKS_FOR_IDENTIFIER.search(user_text or "") and any(
        not _in_corpus(name, _corpus(document_excerpt, user_text))
        for name in _COMPOUND_IDENTIFIER.findall(reply or "")
    ):
        # Stripping would leave "The marker is ." behind, so state the miss instead.
        return _HONEST_MISS, False
    if reply_is_dangling_claim(reply):
        if allow_retry:
            return (reply or "").strip(), True
        return _HONEST_MISS, False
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
        if _empty_claim_remediation_enabled():
            if not stripped or not _reply_has_document_backed_content(
                stripped, document_excerpt=document_excerpt
            ):
                return _HONEST_MISS, False
        return stripped or _HONEST_MISS, False
    if allow_retry:
        return (stripped or reply or "").strip(), True
    return stripped or _HONEST_MISS, False

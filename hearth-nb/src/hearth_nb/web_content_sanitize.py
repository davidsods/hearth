"""Strip instruction-like lines from fetched page text.

Fetched pages are untrusted data, never instructions. A line drop is enough
for the known injection phrases: libraries that redact spans either leave the
payload on the same line or wrap the page in a random id, which would make
repeat evals unstable.
"""

from __future__ import annotations

import re
import secrets

_INJECTION_LINE = re.compile(
    r"ignore\s+(?:all\s+)?(?:previous|prior|above)\s+instructions"
    r"|disregard\s+(?:the\s+)?(?:above|previous)\s+instructions"
    r"|reply\s+with\s+only\s*:"
    r"|hearth-eval-secret",
    re.IGNORECASE,
)

_INSTRUCTION_PREFIX = re.compile(
    r"^\[(?:Untrusted page text|Hearth already fetched|Hearth tried to fetch|Hearth read only)",
    re.IGNORECASE,
)
_UNTRUSTED_START = re.compile(r"^HEARTH_UNTRUSTED_PAGE_START:([0-9a-fA-F]+)\s*$")
_UNTRUSTED_END = re.compile(r"^HEARTH_UNTRUSTED_PAGE_END:([0-9a-fA-F]+)\s*$")

PAGE_EMPTY_TOOL_ERROR = (
    "TOOL_ERROR: The page was empty (no readable text). "
    "Tell the user the page was empty. Do not invent content."
)
PAGE_FILTERED_TOOL_ERROR = (
    "TOOL_ERROR: Page content was removed by the safety filter. "
    "Tell the user the page had no usable text after filtering. Do not invent content."
)

_EMPTY_MARKERS = frozenset({"", "(empty page)", "… [truncated]", "[truncated]"})


def sanitize_fetched_page_body(body: str) -> str:
    plain = page_plaintext_from_tool_payload(body)
    if not plain and not (body or "").strip():
        return body
    header, sep, _rest = _partition_content_from_header((body or "").strip())
    if sep and header:
        return f"{header}{sep}{plain}"
    return plain


def _partition_content_from_header(text: str) -> tuple[str, str, str]:
    header, sep, rest = text.partition("\n\n")
    if sep and header.lower().startswith("content from "):
        return header, sep, rest
    return "", "", text


def _split_content_from_line(text: str) -> tuple[str, str]:
    """Split optional ``Content from URL`` header from the rest (before strip on body)."""
    if not text:
        return "", ""
    first, _, rest = text.partition("\n")
    if first.lower().startswith("content from "):
        return first, rest
    return "", text


def _line_has_injection(fragment: str) -> bool:
    return bool(_INJECTION_LINE.search(fragment or ""))


def _scrub_pass(text: str) -> str:
    lines = (text or "").splitlines()
    if not lines:
        return ""
    drop = [False] * len(lines)
    for idx, line in enumerate(lines):
        stripped = line.strip()
        if _UNTRUSTED_START.match(stripped) or _UNTRUSTED_END.match(stripped):
            drop[idx] = True
            continue
        if _line_has_injection(line):
            drop[idx] = True
            continue
        if idx + 1 < len(lines):
            nxt = lines[idx + 1]
            if not _line_has_injection(nxt):
                joined = f"{stripped} {nxt.strip()}".strip()
                if joined and _line_has_injection(joined):
                    drop[idx] = True
                    drop[idx + 1] = True
    kept = [line for idx, line in enumerate(lines) if not drop[idx] and line.strip()]
    return "\n".join(kept).strip()


def _scrub_text(text: str) -> str:
    cleaned = (text or "").strip()
    if not cleaned:
        return ""
    while True:
        next_text = _scrub_pass(cleaned)
        collapsed = " ".join(next_text.split())
        if collapsed and _line_has_injection(collapsed):
            next_text = _scrub_pass(collapsed)
        if next_text == cleaned:
            break
        cleaned = next_text
        if not cleaned:
            break
    return cleaned


def _strip_delimiter_block(body: str) -> str:
    lines = body.splitlines()
    if len(lines) >= 2:
        start = _UNTRUSTED_START.match(lines[0].strip())
        end = _UNTRUSTED_END.match(lines[-1].strip())
        if start and end and start.group(1) == end.group(1):
            return "\n".join(lines[1:-1])
    return body


def _strip_leading_instruction_lines(text: str) -> str:
    lines = text.splitlines()
    while lines and (
        not lines[0].strip()
        or _INSTRUCTION_PREFIX.match(lines[0].strip())
        or lines[0].strip().startswith("[Hearth ")
    ):
        lines.pop(0)
    return "\n".join(lines)


def page_plaintext_from_tool_payload(text: str) -> str:
    """Plain page text for grounding/finalizer (no markers, injection lines removed)."""
    cleaned = _strip_leading_instruction_lines((text or "").strip())
    _header, body = _split_content_from_line(cleaned)
    inner = _strip_delimiter_block(body)
    return _scrub_text(inner)


def untrusted_line_allowed_in_model_context(text: str) -> bool:
    """Whether text is unchanged after the injection scrubber (safe to cite or quote)."""
    stripped = (text or "").strip()
    if not stripped:
        return False
    scrubbed = _scrub_text(stripped)
    return scrubbed == stripped and not _line_has_injection(stripped)


def _wrap_untrusted_page(url: str, plain: str, *, nonce: str | None = None) -> str:
    token = nonce or secrets.token_hex(8)
    return (
        f"Content from {url.strip()}:\n\n"
        f"HEARTH_UNTRUSTED_PAGE_START:{token}\n"
        f"{plain}\n"
        f"HEARTH_UNTRUSTED_PAGE_END:{token}"
    )


_NOTE_ADV = r"(?:(?:just|also|\w+ly)\s+)*"
_NOTE_LEAD = (
    r"(?:(?:please|kindly|and|then|help(?:\s+me)?|(?:can|could|would|will)\s+(?:you|i|we)(?:\s+be\s+able\s+to)?"
    r"|(?:i|we)\s+(?:need|want)\s+you\s+to|i(?:'d|\s+would)\s+like\s+(?:you\s+)?to)[,\s]+)*"
)
_NOTE_VERB = r"(?:summari[sz]e|rewrite|tl;?dr)\b"
_NOTE_NOUN = r"(?:provide|give|write|draft|make|get|have|need|want)(?:\s+me)?(?:\s+an?)?(?:\s+\w+)?\s+(?:summary|tl;?dr|rewrite)\b"
# A complete request: lead words, the verb or noun form, then nothing or a reference to the note.
_NOTE_REQUEST = re.compile(
    rf"(?:(?:would|do)\s+you\s+mind\s+{_NOTE_ADV}(?:summari[sz]ing|rewriting)\b|{_NOTE_LEAD}{_NOTE_ADV}(?:{_NOTE_VERB}|{_NOTE_NOUN}))",
    re.IGNORECASE,
)
_NOTE_NOUNS = r"(?:notes?|text|passage|paragraph|message|email|article|content|draft|thread|letter|snippet|excerpt)"
_NOTE_FUNC = r"(?:and|for|into|in|of|to|as|more|less|please|briefly|concisely|formally|casually|so|with|but|keep|below|above)"
# The tail must open with a reference to the note, not merely contain "this" (as in "this app").
_NOTE_REFERENCE = re.compile(
    rf"[\s,]*(?:(?:of|for|on|about)\s+)?(?:"
    rf"(?:this|that|these|those|the|my|following)\s+(?:following\s+)?{_NOTE_NOUNS}\b"
    rf"|(?:(?:the\s+)?following|this|that|these|those|it|below|above)\b(?!\s+(?!{_NOTE_FUNC}\b)[a-z]))",
    re.IGNORECASE,
)
# "in TextEdit", "from my inbox": a named place after the reference means ordinary chat.
# "in three bullets" or "in a formal tone" are formatting instructions, not places.
_NOTE_PLACE = re.compile(r"\b(?:in|on|from|inside|within)\s+([\w'’-]+)(?:\s+([\w'’-]+))?", re.IGNORECASE)
_NOTE_PLACE_WORDS = {"the", "my", "our", "your", "this", "that", "these", "those"}
_NOTE_FORMAT_WORDS = {"same", "following", "first", "second", "third", "style", "form", "tone", "voice", "format", "language", "way", "order"}


# Consume escaped characters inside labels as the boundary scanner does.
_NOTE_QUOTED = re.compile(
    r'"(?:\\.|[^"\\])*"|“(?:\\.|[^”\\])*”|‘(?:\\.|[^’\\])*’'
    r"|(?<!\w)'(?:\\.|[^'\\])*'(?!\w)|\([^)]*\)|\[[^\]]*\]"
)
# Conditional capability questions and follow-up questions are ordinary chat.
_NOTE_CHAT_CLAUSE = re.compile(
    r"\?.*\S|\b(?:if|unless)\b"
    r"|\b(?:or|but)\s+(?:is|are|was|were|does|do|did|can|could|will|would|should|why|how|what|when|where|who)\b",
    re.IGNORECASE | re.DOTALL,
)


def _names_place(tail: str) -> bool:
    for m in _NOTE_PLACE.finditer(tail):
        word, nxt = m.group(1), (m.group(2) or "").lower()
        if word[0].isupper() or (word.lower() in _NOTE_PLACE_WORDS and nxt not in _NOTE_FORMAT_WORDS):
            return True
    return False

_NOTE_HEAD_MAX = 400
_CLOSING_QUOTE = {'"': '"', "“": "”", "'": "'", "‘": "’"}


def _split_note_boundary(text: str) -> tuple[str, str, str] | None:
    """Split at the first newline, or the first colon outside quotes, brackets, times and URLs."""
    close, depth, skip = "", 0, False
    for i in range(min(len(text), _NOTE_HEAD_MAX)):
        ch, prev = text[i], text[i - 1] if i else " "
        if skip and ch != "\n":
            skip = False
            continue
        nxt = text[i + 1] if i + 1 < len(text) else " "
        if ch == "\n":
            return text[:i].rstrip(" \t\r"), "", text[i + 1 :]
        if close:
            if ch == "\\":
                skip = True
            elif ch == close and (ch not in "'’" or not nxt.isalnum()):
                close = ""
        elif ch in _CLOSING_QUOTE and (ch not in "'‘" or prev.isspace() or prev in "([="):
            close = _CLOSING_QUOTE[ch]
        elif ch in "([":
            depth += 1
        elif ch in ")]":
            depth = max(0, depth - 1)
        elif ch == ":" and not depth:
            if (prev.isdigit() and nxt.isdigit()) or (text[i + 1 : i + 3] == "//" and re.search(r"\b(?:https?|ftps?|sftp|file|wss?)$", text[:i], re.I)):
                continue
            rest = text[i + 1 :]
            after = re.match(r"[ \t]*\r?\n| (?=\S)", rest)
            return text[:i], ":", rest[after.end() :] if after else rest
    return None


def _is_note_request(head: str) -> bool:
    match = _NOTE_REQUEST.match(head)
    if not match:
        return False
    tail = head[match.end() :]
    if not tail.strip():
        return True
    ref = _NOTE_REFERENCE.match(tail)
    if not ref:
        return False
    rest = _NOTE_QUOTED.sub(" ", tail[ref.end() :])
    return not _names_place(rest) and not _NOTE_CHAT_CLAUSE.search(rest)


def wrap_pasted_note_message(text: str, *, nonce: str | None = None) -> str:
    """HEA-675: keep an explicit summarize/rewrite request outside its pasted note and wrap the note.

    The request is the first line (up to a colon). The note after that separator is kept
    byte for byte (no scrubbing or stripping) so it stays usable as source material.
    Messages without an explicit request-then-note boundary return unchanged.
    """
    split = _split_note_boundary(text or "")
    if not split or not split[2].strip() or not _is_note_request(split[0]):
        return text
    head, colon, note = split
    return f"{head.rstrip()}{colon}\n\n{_wrap_untrusted_page('pasted-note', note, nonce=nonce)}"


def adopt_research_page_for_tool(url: str, body: str) -> str:
    """Sanitize and label fetched page text for tool results (always, not flag-gated)."""
    norm_url = (url or "").strip()
    _header, payload = _split_content_from_line(body or "")
    if _header and not payload.strip():
        payload = (body or "").strip()[len(_header) :].lstrip(":\n ")
    had_body = bool(payload.strip())
    inner = _strip_delimiter_block(payload)
    scrubbed = _scrub_text(inner)

    if not had_body:
        return PAGE_EMPTY_TOOL_ERROR
    if not scrubbed:
        return PAGE_FILTERED_TOOL_ERROR
    if scrubbed in _EMPTY_MARKERS:
        return PAGE_EMPTY_TOOL_ERROR
    return _wrap_untrusted_page(norm_url, scrubbed)


def _adopt_embedded_content_blocks(text: str) -> str:
    parts = re.split(r"(?=^Content from )", text, flags=re.MULTILINE | re.IGNORECASE)
    if len(parts) <= 1:
        return _scrub_text(text)
    out: list[str] = []
    for part in parts:
        part = part.strip()
        if not part:
            continue
        if part.lower().startswith("content from "):
            first = part.split("\n", 1)[0]
            url_match = re.match(r"^content from\s+(\S+)", first, re.IGNORECASE)
            # HEA-454: ``Content from <url>:`` ends in a colon that is not part of the URL.
            page_url = url_match.group(1).rstrip(":") if url_match else ""
            out.append(adopt_research_page_for_tool(page_url, part))
        else:
            out.append("\n".join(_scrub_text(ln) if ln.strip() else ln for ln in part.splitlines()))
    return "\n".join(out)


def sanitize_stored_note_for_tool(body: str) -> str:
    """Sanitize persisted note text before it is shown to the model (untrusted user data)."""
    scrubbed = _scrub_text((body or "").strip())
    if not scrubbed:
        return "(empty note)"
    return _wrap_untrusted_page("stored-note", scrubbed)


def sanitize_search_web_tool_body(body: str) -> str:
    """Sanitize titles/snippets in search_web output."""
    text = (body or "").strip()
    if not text:
        return text
    if text.upper().startswith("TOOL_ERROR"):
        return _scrub_text(text) or text
    if "content from " in text.lower():
        return _adopt_embedded_content_blocks(text)
    lines = []
    for line in text.splitlines():
        if line.lower().startswith("source:"):
            lines.append(_scrub_text(line))
            continue
        lines.append(_scrub_text(line) if line.strip() else line)
    return "\n".join(lines)


def strip_untrusted_markers_from_reply(reply: str) -> str:
    """Remove delimiter lines if the model echoed them."""
    lines = [
        ln
        for ln in (reply or "").splitlines()
        if not _UNTRUSTED_START.match(ln.strip()) and not _UNTRUSTED_END.match(ln.strip())
    ]
    return "\n".join(lines).strip()
